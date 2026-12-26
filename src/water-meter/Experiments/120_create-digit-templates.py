#!/usr/bin/env python3
"""Create digit templates (0-9) for template-matching OCR.

Usage:
    python 120_create-digit-templates.py <image-folder> <templates-folder>

For every image in <image-folder> (jpg, jpeg, png, bmp, tif, tiff; sorted by name):
  1. Preprocessing (functions copied from 110_water-meter-ocr-test.py, but with
     INVERTED binarization: 255 = ink, 0 = background):
     contrast_normalization -> estimate_skew_angle -> deskew -> adaptive threshold
     (THRESH_BINARY_INV, BLOCK_SIZE, THRESHOLD_CONSTANT)
     -> countour_check_and_get_inner_ROI_and -> scale inner_ROI to fixed height
     (TARGET_HEIGHT, aspect ratio preserved).
  2. A window shows the original image (left) and the scaled inner_ROI (right).
     Buttons: SKIP (next image), SELECT ROI (position a fixed-size rectangle
     around one digit on the scaled inner_ROI), QUIT (stop the program).
     Closing the window without clicking skips the image.
  3. If SELECT ROI was clicked: a second window shows the scaled inner_ROI
     with a fixed-size rectangle (TEMPLATE_WIDTH x TEMPLATE_HEIGHT) that
     follows the mouse cursor. Move the mouse to position the rectangle over
     a single digit, click to confirm. Then enter the digit (0-9) in the
     terminal.
  4. The selected region is cut from the SCALED inner_ROI and saved as
     <templates-folder>/template-<digit>.png. If the file already exists, the
     user is asked whether to overwrite it.

All templates have the same fixed size (TEMPLATE_WIDTH x TEMPLATE_HEIGHT) and
are created at the same scale (TARGET_HEIGHT px digit-row height), so they can
be directly compared against inner_ROIs scaled the same way during recognition.

Requires an interactive matplotlib backend (e.g. TkAgg).
"""

import argparse
import math
import sys
from pathlib import Path

import cv2
import matplotlib
import numpy as np
from matplotlib import pyplot as plt
from matplotlib.backend_bases import Event
from matplotlib.widgets import Button

IMAGE_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}

# ---------------------------------------------------------------------------
# Preprocessing, copied from 110_water-meter-ocr-test.py.
# CHANGED: binarization uses THRESH_BINARY_INV -> 255 = ink, 0 = background.
# NEW: inner_ROI is scaled to TARGET_HEIGHT px (aspect ratio preserved).
# ---------------------------------------------------------------------------

# Binarization cell of the notebook (adaptive threshold)
BLOCK_SIZE: int = 75  # local neighborhood window size (must be odd)
THRESHOLD_CONSTANT: int = (
    15  # C subtracted from the local mean; lower C -> more pixels become ink
)

# Fixed height for the scaled inner_ROI. Computed from the median height of
# plausible digit-row inner_ROIs in the test images (median was 143 px;
# 128 is a round power of two close to it). All templates and all recognition
# inputs are scaled to this height so that digit sizes are comparable.
TARGET_HEIGHT: int = 128

# Fixed template size in pixels (width x height) within the scaled inner_ROI.
# Every template-<digit>.png has exactly this size, so templates can be
# directly compared with cv2.matchTemplate during recognition.
TEMPLATE_WIDTH: int = 66
TEMPLATE_HEIGHT: int = 77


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
            best_score = score
            best_angle = a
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
    """Plausibility check and inner ROI extraction.

    CHANGED vs 110_water-meter-ocr-test.py: the input `deskewed_tresh` already
    has 255 = ink, 0 = background (THRESH_BINARY_INV), so no bitwise_not is
    needed -- `deskewed_tresh` is used directly as the ink image.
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

    # 255 = ink, 0 = background -- findContours needs ink = 255, which we have.
    ink = deskewed_tresh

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
        vis = cv2.cvtColor(deskewed_tresh, cv2.COLOR_GRAY2BGR)
        cv2.drawContours(vis, contours, -1, (255, 0, 0), 2)
        cv2.polylines(vis, [outer_hull], isClosed=True, color=(0, 255, 0), thickness=2)
        cv2.rectangle(vis, (x, y), (x + w, y + h), (0, 0, 255), 2)
        plt.imshow(vis)
        plt.show()

    inner_ROI = deskewed_tresh[y : y + h, x : x + w]

    return all_ok, inner_ROI, check_results


def scale_to_target_height(img: np.ndarray, target_height: int) -> np.ndarray:
    """Scale img to the given height, preserving aspect ratio.

    Uses INTER_AREA when downscaling (avoids aliasing) and INTER_CUBIC when
    upscaling. After scaling, the image is re-binarized with a simple threshold
    at 127 to keep it strictly binary (interpolation introduces gray values).
    """
    h, w = img.shape
    if h == target_height:
        return img
    scale = target_height / h
    new_w = max(1, round(w * scale))
    interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
    scaled = cv2.resize(img, (new_w, target_height), interpolation=interpolation)
    # re-binarize: interpolation introduces gray values, threshold back to 0/255
    _, scaled = cv2.threshold(scaled, 127, 255, cv2.THRESH_BINARY)
    return scaled


def preprocess(
    img: np.ndarray,
) -> tuple[bool, np.ndarray, np.ndarray, dict[str, tuple[bool, str]], float]:
    """All preprocessing steps, in notebook order.

    Returns (all_ok, binary_img, scaled_inner_ROI, check_results, skew_angle).

    binary_img has 255 = ink (digits) and 0 = background -- the INVERTED
    convention compared to 110_water-meter-ocr-test.py (THRESH_BINARY_INV
    instead of THRESH_BINARY).

    scaled_inner_ROI is the inner ROI (bounding rect around all digit contours)
    scaled to TARGET_HEIGHT px height, aspect ratio preserved, re-binarized.
    If no plausible inner ROI was found, scaled_inner_ROI is the full binary
    image scaled to TARGET_HEIGHT.
    """
    contrast_enhanced = contrast_normalization(img)
    angle = estimate_skew_angle(np.bitwise_not(contrast_enhanced))
    deskewed = deskew(contrast_enhanced, angle)
    # THRESH_BINARY_INV: pixels <= threshold become 255 (ink = dark digits),
    # pixels > threshold become 0 (background).
    binary_img = cv2.adaptiveThreshold(
        deskewed,
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        BLOCK_SIZE,
        THRESHOLD_CONSTANT,
    )
    all_ok, inner_ROI, check_results = countour_check_and_get_inner_ROI_and(binary_img)
    scaled_inner_ROI = scale_to_target_height(inner_ROI, TARGET_HEIGHT)
    return all_ok, binary_img, scaled_inner_ROI, check_results, angle


# ---------------------------------------------------------------------------
# Interactive UI
# ---------------------------------------------------------------------------


def ask_action(
    original_img: np.ndarray, scaled_inner_ROI: np.ndarray, title: str
) -> str | None:
    """Show original + scaled inner_ROI with SKIP / SELECT ROI / QUIT buttons.

    Returns 'SKIP', 'ROI', 'QUIT', or None if the window was closed without
    clicking a button.
    """
    fig, axes = plt.subplots(1, 2, figsize=(14, 6))
    fig.suptitle(title)
    axes[0].imshow(original_img, cmap="gray", vmin=0, vmax=255)
    axes[0].set_title("original image")
    axes[0].axis("off")
    axes[1].imshow(scaled_inner_ROI, cmap="gray", vmin=0, vmax=255)
    axes[1].set_title(
        f"scaled inner_ROI (h={TARGET_HEIGHT}px, 255=ink, 0=bg)"
    )
    axes[1].axis("off")
    fig.subplots_adjust(bottom=0.20, top=0.85, wspace=0.05)

    result: dict[str, str | None] = {"action": None}

    ax_skip = fig.add_axes((0.10, 0.05, 0.15, 0.08))
    ax_roi = fig.add_axes((0.35, 0.05, 0.22, 0.08))
    ax_quit = fig.add_axes((0.68, 0.05, 0.15, 0.08))
    button_skip = Button(ax_skip, "SKIP", color="lightgray", hovercolor="gray")
    button_roi = Button(
        ax_roi, "SELECT ROI", color="lightblue", hovercolor="steelblue"
    )
    button_quit = Button(ax_quit, "QUIT", color="salmon", hovercolor="red")

    def on_skip(event: Event) -> None:
        result["action"] = "SKIP"
        plt.close(fig)

    def on_roi(event: Event) -> None:
        result["action"] = "ROI"
        plt.close(fig)

    def on_quit(event: Event) -> None:
        result["action"] = "QUIT"
        plt.close(fig)

    button_skip.on_clicked(on_skip)
    button_roi.on_clicked(on_roi)
    button_quit.on_clicked(on_quit)
    plt.show()  # blocks until the window is closed
    return result["action"]


def select_roi(
    scaled_inner_ROI: np.ndarray, title: str
) -> tuple[int, int, int, int] | None:
    """Show the scaled inner_ROI with a fixed-size rectangle
    (TEMPLATE_WIDTH x TEMPLATE_HEIGHT) that follows the mouse cursor.

    The user moves the mouse to position the rectangle over one digit and
    clicks to confirm. Returns (x, y, TEMPLATE_WIDTH, TEMPLATE_HEIGHT) in
    image coordinates, or None if the window was closed without clicking.
    """
    from matplotlib.patches import Rectangle

    img_h, img_w = scaled_inner_ROI.shape
    if img_w < TEMPLATE_WIDTH or img_h < TEMPLATE_HEIGHT:
        print(
            f"  image too small ({img_w}x{img_h}) for template "
            f"{TEMPLATE_WIDTH}x{TEMPLATE_HEIGHT}",
            file=sys.stderr,
        )
        return None

    fig, ax = plt.subplots(1, 1, figsize=(12, 4))
    fig.suptitle(title)
    ax.imshow(scaled_inner_ROI, cmap="gray", vmin=0, vmax=255)
    ax.set_title(
        f"move mouse to position the {TEMPLATE_WIDTH}x{TEMPLATE_HEIGHT} "
        "rectangle over ONE digit, click to confirm"
    )

    result: dict[str, tuple[int, int, int, int] | None] = {"roi": None}

    rect = Rectangle(
        (0, 0),
        TEMPLATE_WIDTH,
        TEMPLATE_HEIGHT,
        fill=False,
        edgecolor="red",
        linewidth=2,
    )
    ax.add_patch(rect)

    def clamped_position(xdata: float, ydata: float) -> tuple[int, int]:
        """Top-left corner of the rectangle centered on the cursor, clamped
        to image bounds."""
        x = xdata - TEMPLATE_WIDTH / 2
        y = ydata - TEMPLATE_HEIGHT / 2
        x = max(0, min(x, img_w - TEMPLATE_WIDTH))
        y = max(0, min(y, img_h - TEMPLATE_HEIGHT))
        return int(round(x)), int(round(y))

    def on_move(event: Event) -> None:
        if event.xdata is None or event.ydata is None:
            return
        x, y = clamped_position(event.xdata, event.ydata)
        rect.set_xy((x, y))
        fig.canvas.draw_idle()

    def on_click(event: Event) -> None:
        if event.xdata is None or event.ydata is None:
            return
        x, y = clamped_position(event.xdata, event.ydata)
        result["roi"] = (x, y, TEMPLATE_WIDTH, TEMPLATE_HEIGHT)
        plt.close(fig)

    fig.canvas.mpl_connect("motion_notify_event", on_move)
    fig.canvas.mpl_connect("button_press_event", on_click)
    plt.show()  # blocks until the window is closed
    return result["roi"]


def ask_digit() -> int | None:
    """Ask for a digit (0-9) in the terminal. Returns the digit or None if
    the user aborts (Ctrl+C / Ctrl+D)."""
    while True:
        try:
            s = input("Enter digit (0-9): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        try:
            d = int(s)
        except ValueError:
            print("  please enter a number between 0 and 9")
            continue
        if 0 <= d <= 9:
            return d
        print("  please enter a number between 0 and 9")


def ask_overwrite(path: Path) -> bool:
    """Ask in the terminal whether an existing template file may be overwritten."""
    while True:
        try:
            s = input(f"  {path.name} exists. Overwrite? [y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if s in ("y", "yes"):
            return True
        if s in ("n", "no"):
            return False
        print("  please answer y or n")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create digit templates (0-9) for template-matching OCR."
    )
    parser.add_argument(
        "image_folder", type=Path, help="folder with original images to process"
    )
    parser.add_argument(
        "templates_folder", type=Path, help="folder where template-<digit>.png is saved"
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    image_folder: Path = args.image_folder
    templates_folder: Path = args.templates_folder

    if matplotlib.get_backend().lower() == "agg":
        print(
            'WARNING: matplotlib backend is "agg" (non-interactive); the buttons '
            "and ROI selector will not work. Run with a display, e.g. MPLBACKEND=TkAgg.",
            file=sys.stderr,
        )

    if not image_folder.is_dir():
        sys.exit(f"image folder not found: {image_folder}")

    templates_folder.mkdir(parents=True, exist_ok=True)

    image_paths: list[Path] = sorted(
        p
        for p in image_folder.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )
    if not image_paths:
        sys.exit(f"no images found in {image_folder}")
    print(f"{len(image_paths)} image(s) to process")
    print(f"templates will be saved to: {templates_folder}")
    print(
        f"binarization: BLOCK_SIZE={BLOCK_SIZE}, THRESHOLD_CONSTANT={THRESHOLD_CONSTANT}"
        " (THRESH_BINARY_INV: 255=ink, 0=background)"
    )
    print(f"inner_ROI scaled to height: {TARGET_HEIGHT}px (aspect ratio preserved)")
    print(f"template size: {TEMPLATE_WIDTH}x{TEMPLATE_HEIGHT}px (fixed)")

    stopped_early = False
    try:
        for path in image_paths:
            print(f"=== {path.name} ===")
            img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            if img is None:
                print(f"  could not read image: {path}", file=sys.stderr)
                continue

            try:
                all_ok, binary_img, scaled_inner_ROI, check_results, angle = preprocess(
                    img
                )
            except Exception as exc:
                print(f"  preprocessing failed: {exc}", file=sys.stderr)
                continue

            print(f"  estimated skew: {angle:.2f} deg")
            for name, (ok, detail) in check_results.items():
                if not ok:
                    print(f"  plausibility FAILED: {name}: {detail}")
            print(f"  plausibility: {'PASS' if all_ok else 'FAIL'}")
            h, w = scaled_inner_ROI.shape
            print(f"  scaled inner_ROI: {w}x{h} px")

            title = (
                f"{path.name}    skew={angle:.2f} deg    "
                f"plausibility={'PASS' if all_ok else 'FAIL'}"
            )
            action = ask_action(img, scaled_inner_ROI, title)

            if action == "QUIT":
                print("  QUIT pressed - stopping early")
                stopped_early = True
                break
            if action is None:
                print("  skipped (window closed without choice)")
                continue
            if action == "SKIP":
                print("  skipped")
                continue

            # action == "ROI": position the fixed-size rectangle on the scaled inner_ROI
            roi = select_roi(scaled_inner_ROI, f"{path.name} - position template rectangle")
            if roi is None:
                print("  no ROI selected - skipped")
                continue
            x, y, w, h = roi
            print(f"  ROI: x={x} y={y} w={w} h={h}")

            digit = ask_digit()
            if digit is None:
                print("  no digit entered - skipped")
                continue

            template_path = templates_folder / f"template-{digit}.png"
            if template_path.exists() and not ask_overwrite(template_path):
                print(f"  not overwritten: {template_path}")
                continue

            template_img = scaled_inner_ROI[y : y + h, x : x + w]
            cv2.imwrite(str(template_path), template_img)
            print(f"  saved: {template_path}  ({w}x{h} px, digit={digit})")
    except KeyboardInterrupt:
        print(f"\ninterrupted (Ctrl+C) - stopping", file=sys.stderr)
        return

    if stopped_early:
        print("stopped early")
    else:
        print("done.")


if __name__ == "__main__":
    main()
