#!/usr/bin/env python3
"""Test the water-meter OCR pipeline on a folder of images.

Usage:
    python 110_water-meter-ocr-test.py <image-folder> <results.csv> [--min-confidence PERCENT]

Options:
    --min-confidence PERCENT   only present images where EVERY recognized digit's
                               confidence is at or above this level (0-100). Images
                               below the level are not presented and get
                               Result=SKIPPED in the CSV. Default 0: present all
                               images.

For every image in <image-folder> (jpg, jpeg, png, bmp, tif, tiff; sorted by name):
  1. Preprocessing (functions copied from 100_preparing-for-ocr.ipynb - keep them
     in sync when the notebook changes):
     contrast_normalization -> estimate_skew_angle -> deskew -> adaptive threshold
     (BLOCK_SIZE, THRESHOLD_CONSTANT) -> countour_check_and_get_inner_ROI_and.
  2. Per-digit OCR ("OCR with more information" from the notebook): per-digit
     confidences (hOCR) + per-digit bounding boxes (JSON), rendered as an image
     with red rectangles and every digit's confidence value as text.
  3. A window shows the original image, the recognized value (digits joined) +
     worst digit confidence in the title, and the info-OCR image. Click PASS,
     FAIL, or UNREADABLE (rollers between valid positions, image not readable).
     The QUIT button (or Ctrl+C in the terminal) stops the test early -
     results obtained so far are already written to the CSV. Closing the
     window without clicking skips the image (no CSV row).
  4. The result is appended to <results.csv> with the columns:
     Filename, Value, Confidence, Result
     Value is the recognized digits joined as an integer; Confidence is the
     worst (minimum) per-digit confidence.
     Result is PASS, FAIL, UNREADABLE, SKIPPED (a digit confidence below
     --min-confidence), or ERROR (if processing failed).
     The CSV is appended to; a header is written only for a new/empty file.

Requires an interactive matplotlib backend (e.g. TkAgg) for the PASS/FAIL
buttons, and the tesseract binary on PATH.
"""

import argparse
import csv
import math
import re
import sys
from pathlib import Path

import cv2
import matplotlib
import numpy as np
import pytesseract
from matplotlib import pyplot as plt
from matplotlib.backend_bases import Event
from matplotlib.widgets import Button

IMAGE_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
OCR_CONFIG: str = "--oem 3 --psm 7 -c tessedit_char_whitelist=0123456789"

# ---------------------------------------------------------------------------
# Preprocessing, copied from 100_preparing-for-ocr.ipynb.
# Keep in sync with the notebook when it changes.
# ---------------------------------------------------------------------------

# Binarization cell of the notebook (adaptive threshold)
BLOCK_SIZE: int = 75  # local neighborhood window size (must be odd)
THRESHOLD_CONSTANT: int = (
    15  # C subtracted from the local mean; lower C -> more pixels become ink
)


def contrast_normalization(img: np.ndarray) -> np.ndarray:
    sigma = max(1.0, min(img.shape[:2]) * 0.02)
    blurred = cv2.GaussianBlur(img, (0, 0), sigma)
    blurred_min = np.min(blurred)
    blurred_max = np.max(blurred)
    normalized_float = (img.astype(np.float32) - blurred_min) / (
        blurred_max - blurred_min
    )
    normalized = np.clip(normalized_float * 255, 0, 255).astype(np.uint8)
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
    enhanced = clahe.apply(normalized)
    return enhanced


def estimate_skew_angle(
    binary_ink: np.ndarray,
    angle_range: tuple[float, float] = (-10, 10),
    step: float = 0.1,
) -> float:
    """Estimate skew by projection profile: the correct angle maximizes
    the variance of the per-row ink counts (sharp text lines)."""
    h, w = binary_ink.shape
    best_angle, best_score = 0.0, -1.0
    for a in np.arange(angle_range[0], angle_range[1] + step, step):
        M = cv2.getRotationMatrix2D((w / 2, h / 2), a, 1.0)
        rot = cv2.warpAffine(
            binary_ink, M, (w, h), flags=cv2.INTER_LINEAR, borderValue=0
        )
        score = rot.sum(axis=1).astype(np.float64).var()
        if score > best_score:
            best_angle, best_score = a, score
    return best_angle


def deskew(img: np.ndarray, angle: float, crop: bool = True) -> np.ndarray:
    """Rotate img by angle (getRotationMatrix2D convention) and, if crop=True,
    cut away the empty border areas introduced by the rotation."""
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    border = 255 if img.ndim == 2 else (255, 255, 255)
    rot = cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_CUBIC, borderValue=border)
    if not crop:
        return rot
    # Largest axis-aligned rectangle fully inside the rotated image,
    # centered at the image center (valid while |angle| < atan(h/w) etc.):
    a = math.radians(abs(angle))
    sin_a, cos_a = math.sin(a), math.cos(a)
    cw = w * cos_a - h * sin_a
    ch = h * cos_a - w * sin_a
    x0 = round((w - cw) / 2)
    y0 = round((h - ch) / 2)
    return rot[y0 : y0 + round(ch), x0 : x0 + round(cw)]


def countour_check_and_get_inner_ROI_and(
    deskewed_tresh: np.ndarray, visualize: bool = False
) -> tuple[bool, np.ndarray, dict[str, tuple[bool, str]]]:
    """Plausibility check before running tesseract:
    The digits should form ONE wide, horizontal, rectangle-like region.
    Build the convex hull over ALL ink contours (the out-most convex contour)
    and compare its shape and size to a wide horizontal rectangle.
    """

    MIN_CONTOUR_AREA = 100  # ignore speckle noise when building the outer hull
    MIN_ASPECT_RATIO = 3.0  # width/height: a digit row is clearly wider than tall
    MAX_ASPECT_RATIO = 12.0  # ... but not an arbitrarily thin stripe (noise)
    MIN_EXTENT = 0.70  # hull area / bounding-rect area; 1.0 == perfect rectangle
    MIN_WIDTH_PX = 100  # absolute minimum width for meaningful OCR
    MIN_HEIGHT_PX = 20  # absolute minimum digit height for meaningful OCR
    MIN_WIDTH_FRACTION = 0.5  # the digit row should fill most of the ROI width
    MIN_HEIGHT_FRACTION = 0.1  # ... and a reasonable part of the ROI height
    MIN_INK_FRACTION = 0.02  # at least some ink must be present
    MAX_INK_FRACTION = (
        0.45  # a digit row never fills most of the image (noise/inverted)
    )

    # digits are DARK on a bright background, so in `deskewed_tresh` ink = 0 (black).
    # findContours needs ink = 255, therefore the image is inverted first.
    ink = cv2.bitwise_not(deskewed_tresh)  # ink = 255 for findContours

    # Find all countours with minimum area MIN_CONTOUR_AREA
    contours, _ = cv2.findContours(ink, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = [c for c in contours if cv2.contourArea(c) >= MIN_CONTOUR_AREA]
    if not contours:
        return (
            False,
            deskewed_tresh,
            {"no ink contours found": (False, "binarization produced no digits")},
        )

    # Out-most convex hull of remaining contour-points
    outer_hull = cv2.convexHull(np.vstack([c.reshape(-1, 2) for c in contours]))
    # Bounding rectangle of outer hull
    x, y, w, h = cv2.boundingRect(outer_hull)
    img_h, img_w = ink.shape

    aspect_ratio = w / h
    extent = cv2.contourArea(outer_hull) / (w * h)  # rectangle-similarity of the hull
    ink_fraction = (ink == 255).mean()

    check_results: dict[str, tuple[bool, str]] = {}
    all_ok = True
    for name, ok, detail in [
        (
            "wide horizontal shape",
            MIN_ASPECT_RATIO <= aspect_ratio <= MAX_ASPECT_RATIO,
            f"aspect ratio w/h = {aspect_ratio:.2f} (expected {MIN_ASPECT_RATIO}..{MAX_ASPECT_RATIO})",
        ),
        (
            "rectangle-like shape",
            extent >= MIN_EXTENT,
            f"extent = {extent:.2f} (expected >= {MIN_EXTENT})",
        ),
        (
            "plausible width",
            w >= MIN_WIDTH_PX and w >= MIN_WIDTH_FRACTION * img_w,
            f"w = {w}px ({w / img_w:.0%} of image width; expected >= {MIN_WIDTH_PX}px and >= {MIN_WIDTH_FRACTION:.0%})",
        ),
        (
            "plausible height",
            h >= MIN_HEIGHT_PX and h >= MIN_HEIGHT_FRACTION * img_h,
            f"h = {h}px ({h / img_h:.0%} of image height; expected >= {MIN_HEIGHT_PX}px and >= {MIN_HEIGHT_FRACTION:.0%})",
        ),
        (
            "plausible ink amount",
            MIN_INK_FRACTION <= ink_fraction <= MAX_INK_FRACTION,
            f"ink = {ink_fraction:.1%} of all pixels (expected {MIN_INK_FRACTION:.0%}..{MAX_INK_FRACTION:.0%})",
        ),
    ]:
        check_results[name] = (ok, detail)
        if not ok:
            all_ok = False

    if visualize:
        # visualize: outer hull (green) + bounding rect (red) on the binarized image
        vis = cv2.cvtColor(deskewed_tresh, cv2.COLOR_GRAY2BGR)
        cv2.drawContours(vis, contours, -1, (255, 0, 0), 2)
        cv2.polylines(vis, [outer_hull], isClosed=True, color=(0, 255, 0), thickness=2)
        cv2.rectangle(vis, (x, y), (x + w, y + h), (0, 0, 255), 2)
        plt.imshow(vis)
        plt.show()

    inner_ROI = deskewed_tresh[y : y + h, x : x + w]

    return all_ok, inner_ROI, check_results


def preprocess(
    img: np.ndarray,
) -> tuple[bool, np.ndarray, dict[str, tuple[bool, str]], float]:
    """All preprocessing steps of 100_preparing-for-ocr.ipynb, in notebook order."""
    contrast_enhanced = contrast_normalization(img)
    angle = estimate_skew_angle(np.bitwise_not(contrast_enhanced))
    deskewed = deskew(contrast_enhanced, angle)
    deskewed_tresh = cv2.adaptiveThreshold(
        deskewed,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY,
        BLOCK_SIZE,
        THRESHOLD_CONSTANT,
    )
    all_ok, inner_ROI, check_results = countour_check_and_get_inner_ROI_and(
        deskewed_tresh, visualize=False
    )
    return all_ok, inner_ROI, check_results, angle


def ocr_with_info(
    inner_ROI: np.ndarray,
) -> tuple[list[tuple[str, float, tuple[int, int, int, int]]], np.ndarray]:
    """'OCR with more information' (notebook cell af1db15d).

    Per-digit confidence from hOCR (lstm_choice_mode=2) + per-digit bounding
    boxes from image_to_boxes (JSON dict). Returns (digits, vis_rgb) where
    digits is a list of (char, confidence, (x, y, w, h)) and vis_rgb is the
    visualization image (red rectangles + labels, RGB for matplotlib).
    """
    hocr = pytesseract.image_to_pdf_or_hocr(
        inner_ROI, extension="hocr", config=OCR_CONFIG + " -c lstm_choice_mode=2"
    )
    if isinstance(hocr, bytes):
        hocr = hocr.decode("utf-8")
    matches = re.findall(
        r"id='lstm_choices_[^']*'>(.*?)title='x_confs ([0-9.]+)'>(.)</span>",
        hocr,
        re.DOTALL,
    )
    confs = [(char, float(conf)) for _, conf, char in matches]

    boxes = pytesseract.image_to_boxes(
        inner_ROI, config=OCR_CONFIG, output_type=pytesseract.Output.DICT
    )
    # tesseract can recognize nothing at all -> empty dict; use safe access
    box_chars = boxes.get("char", [])
    if [c for c, _ in confs] != box_chars:
        print(
            f"  warning: hOCR chars {[c for c, _ in confs]} != box chars {box_chars}; "
            "aligning by position",
            file=sys.stderr,
        )

    img_h, _ = inner_ROI.shape
    digits: list[tuple[str, float, tuple[int, int, int, int]]] = []
    for i in range(min(len(confs), len(box_chars))):
        char, conf = confs[i]
        left, bottom = boxes["left"][i], boxes["bottom"][i]
        right, top = boxes["right"][i], boxes["top"][i]
        box = (left, img_h - top, right - left, top - bottom)  # (x, y, w, h)
        digits.append((char, conf, box))

    # visualization, mirrors the notebook cell (cv2 draws BGR)
    vis = cv2.cvtColor(inner_ROI, cv2.COLOR_GRAY2BGR)
    for char, conf, (x, y, w, h) in digits:
        cv2.rectangle(vis, (x, y), (x + w, y + h), (0, 0, 255), 2)
        cv2.putText(
            vis,
            f"{char} {conf:.0f}%",
            (x + 2, y + 16),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.6,
            (0, 0, 255),
            2,
        )
    if not digits:
        cv2.putText(
            vis,
            "no digits recognized",
            (5, 25),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (0, 0, 255),
            2,
        )
    return digits, cv2.cvtColor(vis, cv2.COLOR_BGR2RGB)


def ask_pass_fail(
    original_img: np.ndarray, vis_rgb: np.ndarray, title: str
) -> str | None:
    """Show original image + info-OCR image and wait for a button click.

    Returns 'PASS', 'FAIL', 'UNREADABLE' (rollers between valid positions),
    'QUIT' (stop the whole test early), or None if the window was closed
    without a choice (skip this image, continue).
    """
    fig, axes = plt.subplots(1, 2, figsize=(14, 5))
    fig.suptitle(title)
    axes[0].imshow(original_img, cmap="gray", vmin=0, vmax=255)
    axes[0].set_title("original image")
    axes[0].axis("off")
    axes[1].imshow(vis_rgb)
    axes[1].set_title("OCR with more information (per-digit boxes + confidence)")
    axes[1].axis("off")
    fig.subplots_adjust(bottom=0.22, top=0.82, wspace=0.05)

    result: dict[str, str | None] = {"choice": None}
    ax_pass = fig.add_axes((0.14, 0.06, 0.15, 0.09))
    ax_fail = fig.add_axes((0.33, 0.06, 0.15, 0.09))
    ax_unreadable = fig.add_axes((0.52, 0.06, 0.15, 0.09))
    ax_quit = fig.add_axes((0.71, 0.06, 0.15, 0.09))
    button_pass = Button(ax_pass, "PASS", color="lightgreen", hovercolor="green")
    button_fail = Button(ax_fail, "FAIL", color="salmon", hovercolor="red")
    button_unreadable = Button(
        ax_unreadable, "UNREADABLE", color="orange", hovercolor="darkorange"
    )
    button_quit = Button(ax_quit, "QUIT", color="lightgray", hovercolor="gray")

    def on_pass(event: Event) -> None:
        result["choice"] = "PASS"
        plt.close(fig)

    def on_fail(event: Event) -> None:
        result["choice"] = "FAIL"
        plt.close(fig)

    def on_unreadable(event: Event) -> None:
        result["choice"] = "UNREADABLE"
        plt.close(fig)

    def on_quit(event: Event) -> None:
        result["choice"] = "QUIT"
        plt.close(fig)

    button_pass.on_clicked(on_pass)
    button_fail.on_clicked(on_fail)
    button_unreadable.on_clicked(on_unreadable)
    button_quit.on_clicked(on_quit)
    plt.show()  # blocks until the window is closed
    return result["choice"]


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Parse the command-line arguments."""
    parser = argparse.ArgumentParser(
        description="Test the water-meter OCR pipeline on a folder of images."
    )
    parser.add_argument("image_folder", type=Path, help="folder with images to process")
    parser.add_argument("csv_path", type=Path, help="CSV file to append the results to")
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=0.0,
        metavar="PERCENT",
        help="only present images where every recognized digit's confidence is "
        "at or above this level (0-100); images below it are not presented and "
        "get Result=SKIPPED in the CSV (default 0: present all images)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.min_confidence <= 100:
        parser.error("--min-confidence must be between 0 and 100")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    image_folder: Path = args.image_folder
    csv_path: Path = args.csv_path
    min_confidence: float = args.min_confidence

    if matplotlib.get_backend().lower() == "agg":
        print(
            'WARNING: matplotlib backend is "agg" (non-interactive); the PASS/FAIL '
            "buttons will not work. Run with a display, e.g. MPLBACKEND=TkAgg.",
            file=sys.stderr,
        )

    if not image_folder.is_dir():
        sys.exit(f"image folder not found: {image_folder}")

    image_paths: list[Path] = sorted(
        p
        for p in image_folder.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )
    if not image_paths:
        sys.exit(f"no images found in {image_folder}")
    print(f"{len(image_paths)} image(s) to process")
    print(
        f"binarization: BLOCK_SIZE={BLOCK_SIZE}, THRESHOLD_CONSTANT={THRESHOLD_CONSTANT}"
    )

    write_header = not csv_path.exists() or csv_path.stat().st_size == 0
    stopped_early: bool = False
    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            if write_header:
                writer.writerow(["Filename", "Value", "Confidence", "Result"])
                csv_file.flush()

            for path in image_paths:
                print(f"=== {path.name} ===")
                img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    print(f"  could not read image: {path}", file=sys.stderr)
                    writer.writerow([path.name, "", "", "ERROR"])
                    csv_file.flush()
                    continue

                try:
                    all_ok, inner_ROI, check_results, angle = preprocess(img)
                    digits, vis_rgb = ocr_with_info(inner_ROI)
                except Exception as exc:
                    print(f"  processing failed: {exc}", file=sys.stderr)
                    writer.writerow([path.name, "", "", "ERROR"])
                    csv_file.flush()
                    continue

                print(f"  estimated skew: {angle:.2f} deg")
                for name, (ok, detail) in check_results.items():
                    if not ok:
                        print(f"  plausibility check FAILED: {name}: {detail}")
                print(f"  plausibility: {'PASS' if all_ok else 'FAIL'}")

                word = "".join(c for c, _, _ in digits)
                value: int | str = (
                    int(word) if word.isdigit() else word
                )  # digits joined, converted to integer
                value_text = str(value) if word else "(nothing recognized)"
                confs = [conf for _, conf, _ in digits]
                min_conf = min(confs) if confs else None  # worst digit confidence
                conf_text = f"{min_conf:.0f} %" if min_conf is not None else "n/a"
                print(
                    f"  per-digit OCR: {word!r} -> value={value!r}, "
                    f"worst digit confidence={conf_text}"
                )
                print(
                    "  per-digit: "
                    + (", ".join(f"{c} {conf:.0f}%" for c, conf, _ in digits) or "none")
                )

                if min_confidence > 0 and (
                    min_conf is None or min_conf < min_confidence
                ):
                    print(
                        f"  worst digit confidence {conf_text} below threshold "
                        f"{min_confidence} % - not presented"
                    )
                    writer.writerow(
                        [
                            path.name,
                            value,
                            min_conf if min_conf is not None else "",
                            "SKIPPED",
                        ]
                    )
                    csv_file.flush()
                    continue

                title = (
                    f"{path.name}    value={value_text}   "
                    f"worst digit confidence={conf_text}"
                )
                if not all_ok:
                    title = "IMPLAUSIBLE ROI - " + title
                choice: str | None = ask_pass_fail(img, vis_rgb, title)
                if choice == "QUIT":
                    print("  QUIT pressed - stopping early")
                    stopped_early = True
                    break
                if choice is None:
                    print("  skipped (window closed without PASS/FAIL)")
                    continue

                writer.writerow(
                    [
                        path.name,
                        value,
                        min_conf if min_conf is not None else "",
                        choice,
                    ]
                )
                csv_file.flush()
                print(f"  stored in CSV: {path.name}, {value}, {conf_text}, {choice}")
    except KeyboardInterrupt:
        print(
            f"\ninterrupted (Ctrl+C) - results so far are saved in {csv_path}",
            file=sys.stderr,
        )
        return

    if stopped_early:
        print(f"stopped early - results so far are in {csv_path}")
    else:
        print(f"done. results in {csv_path}")


if __name__ == "__main__":
    main()
