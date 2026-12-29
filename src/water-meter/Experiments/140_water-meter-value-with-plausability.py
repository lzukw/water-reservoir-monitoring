#!/usr/bin/env python3
"""Recognize water-meter values and check them for temporal plausibility.

Usage:
    python 140_water-meter-value-with-plausability.py <templates-folder> <image-folder> [results.csv] [options]

Arguments:
    templates-folder   folder with the digit templates, one binary image per
                       digit 0-9, named template-<digit>.png (as written by
                       120_create-digit-templates.py) or <digit>.png. All
                       templates must have the same size.
    image-folder       folder with the water-meter images to process
                       (jpg, jpeg, png, bmp, tif, tiff). Images are sorted by
                       their timestamp (see below), not by name.
    results.csv        optional CSV output path (default:
                       <image-folder>/plausability-results.csv). The CSV is
                       appended to; a header is written only for a new/empty
                       file.

Options (all with sensible defaults):
    --min-confidence PERCENT    recognition check: images whose worst match
                                confidence is below this level are SKIPPED
                                (default 50; 0 disables the check).
    --max-y-offset PIXELS       recognition check: images whose match
                                y-positions spread more than this many pixels
                                are SKIPPED (half digits, default 7).
    --rate M3/DAY               expected average increase of the meter value
                                per day (default 200).
    --rel-tolerance FRACTION    allowed deviation as a fraction of the
                                expected increase (default 0.5).
    --abs-tolerance M3          minimum allowed deviation in meter units;
                                covers short-term variation around the mean
                                rate (default 30).
    --min-start-images N        number of mutually consistent images needed
                                at the beginning to complete the bootstrap
                                (default 5, must be >= 2).
    --max-bootstrap-skips N     consecutive inconsistent images during
                                bootstrap after which the anchor image is
                                replaced (default 10).

Timestamps:
    The timestamp is parsed from the filename: ISO 8601 (e.g.
    2026-11-29T17:50:03.542Z.jpg) or IMG_YYYYMMDD_HHMMSS (e.g.
    IMG_20261029_121519.jpg). If neither matches, the file modification time
    is used (a warning is printed). Aware datetimes are converted to naive
    UTC; naive datetimes are used as-is.

Plausibility model:
    A reading (t2, v2) is plausible against a reference reading (t1, v1) if
        |v2 - (v1 + rate * (t2 - t1 in days))|
            <= max(abs-tolerance, rel-tolerance * rate * (t2 - t1 in days))
    The absolute tolerance covers short-term variation around the mean rate,
    the relative tolerance scales with the length of the time interval.

Procedure (automatic, no user dialog):
  1. Bootstrap: starting at the beginning, collect recognized readings that
     are consistent with the rate knowledge against the last trusted reading.
     The first recognized image is the candidate anchor. Once --min-start-images
     trusted readings are collected, the bootstrap is complete. If an image is
     inconsistent during bootstrap, it is skipped; after --max-bootstrap-skips
     consecutive inconsistent images the anchor is probably wrong and the
     bootstrap restarts with the current image as new anchor.
  2. Main phase: every further recognized reading is checked against the last
     trusted reading. Plausible readings become the new reference; implausible
     ones do NOT (so a misrecognition does not corrupt the reference).
  3. Every image gets a row in the CSV with the columns:
     Filename, Timestamp, Value, Confidence, Expected, Deviation, Result,
     Conf1..Conf6
     Result is PLAUSIBLE, IMPLAUSIBLE (recognized but does not fit the rate
     knowledge), SKIPPED (recognition checks failed), or ERROR (processing
     failed). Expected/Deviation are relative to the last trusted reading and
     empty when there is no reference (anchor, SKIPPED, ERROR).

Recognition (preprocessing + template matching) is copied from
130_water-meter-value-with-template-matching.py - keep it in sync when that
script changes. This script has no GUI, so the visualize parameter of
countour_check_and_get_inner_ROI_and is removed here.
"""

import argparse
import csv
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import cv2
import numpy as np

IMAGE_EXTENSIONS: set[str] = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}

# ---------------------------------------------------------------------------
# Preprocessing, copied from 130_water-meter-value-with-template-matching.py.
# Keep in sync when that script changes.
# 255 = ink, 0 = background (THRESH_BINARY_INV).
# ---------------------------------------------------------------------------

# Binarization cell of the notebook (adaptive threshold)
BLOCK_SIZE: int = 75  # local neighborhood window size (must be odd)
THRESHOLD_CONSTANT: int = (
    15  # C subtracted from the local mean; lower C -> more pixels become ink
)

# Fixed height for the scaled inner_ROI (must match 120_create-digit-templates.py,
# otherwise the templates do not fit the scaled inner_ROIs).
TARGET_HEIGHT: int = 128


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
    deskewed_tresh: np.ndarray,
) -> tuple[bool, np.ndarray, dict[str, tuple[bool, str]]]:
    """Plausibility check and inner ROI extraction.

    The input `deskewed_tresh` has 255 = ink, 0 = background
    (THRESH_BINARY_INV), so it is used directly as the ink image.
    (The visualize parameter of the 130 version is removed here; this script
    has no GUI.)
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
    binary_img and scaled_inner_ROI have 255 = ink (digits) and 0 = background.
    scaled_inner_ROI is the inner ROI scaled to TARGET_HEIGHT px height,
    aspect ratio preserved, re-binarized.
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
# Template matching, copied from 130_water-meter-value-with-template-matching.py.
# Keep in sync when that script changes.
# ---------------------------------------------------------------------------

N_MATCHES: int = 6  # a water-meter row has six digits

# A candidate patch must contain at least this fraction of ink pixels (and at
# most MAX_PATCH_INK_FRACTION) to be considered. This excludes background
# patches, which would otherwise produce meaningless TM_CCOEFF_NORMED scores
# (zero-variance patches).
MIN_PATCH_INK_FRACTION: float = 0.02
MAX_PATCH_INK_FRACTION: float = 0.90

# Non-maximum suppression: a candidate is suppressed when its rectangle
# overlaps an already accepted match with IoU (intersection over union) above
# this threshold. Overlapping detections of the SAME physical digit have a
# high IoU; adjacent digits hardly overlap at all.
NMS_IOU_THRESHOLD: float = 0.3


class Match(NamedTuple):
    digit: int
    score: float  # raw TM_CCOEFF_NORMED score (-1..1)
    x: int  # top-left corner in scaled_inner_ROI coordinates
    y: int


def match_confidence(score: float) -> float:
    """Map a TM_CCOEFF_NORMED score (-1..1) to a confidence between 0 and 100."""
    return float(np.clip(score, 0.0, 1.0) * 100.0)


def match_y_spread(matches: list[Match]) -> int:
    """Spread (max y - min y) of the match top-left y-positions in pixels.

    Rollers between valid positions leave half digits at clearly different
    heights, so a large spread indicates an unreadable image. Returns 0 for
    fewer than two matches.
    """
    if len(matches) < 2:
        return 0
    ys = [m.y for m in matches]
    return max(ys) - min(ys)


def load_templates(templates_folder: Path) -> dict[int, np.ndarray]:
    """Load the digit templates 0-9. Accepts template-<digit>.png (as written
    by 120_create-digit-templates.py) or <digit>.png. All templates must have
    the same size. Templates are re-binarized at 127 on load."""
    templates: dict[int, np.ndarray] = {}
    for digit in range(10):
        path = None
        for name in (f"{digit}.png", f"template-{digit}.png"):
            candidate = templates_folder / name
            if candidate.is_file():
                path = candidate
                break
        if path is None:
            sys.exit(
                f"template for digit {digit} not found in {templates_folder} "
                f"(expected template-{digit}.png or {digit}.png)"
            )
        img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
        if img is None:
            sys.exit(f"could not read template image: {path}")
        _, img = cv2.threshold(img, 127, 255, cv2.THRESH_BINARY)
        templates[digit] = img
    sizes = {t.shape for t in templates.values()}
    if len(sizes) != 1:
        detail = ", ".join(
            f"{d}: {t.shape[1]}x{t.shape[0]}" for d, t in sorted(templates.items())
        )
        sys.exit(
            f"templates have different sizes ({detail}) - "
            "all templates must have the same size"
        )
    return templates


def find_best_matches(
    scaled_inner_ROI: np.ndarray,
    templates: dict[int, np.ndarray],
    n_matches: int = N_MATCHES,
) -> list[Match]:
    """Greedy non-maximum-suppressed template matching.

    Slides every digit template over the scaled inner_ROI and repeatedly
    selects the globally best-scoring candidate, suppressing all overlapping
    candidates (of every digit) around it, until n_matches matches are found
    or no valid candidates remain.

    Returns the matches in selection order (best score first), NOT sorted by
    x. (x, y) is the top-left corner of the match in scaled_inner_ROI
    coordinates.
    """
    img_h, img_w = scaled_inner_ROI.shape
    th, tw = next(iter(templates.values())).shape
    if img_h < th or img_w < tw:
        raise ValueError(
            f"scaled inner_ROI ({img_w}x{img_h}) is smaller than the "
            f"templates ({tw}x{th})"
        )

    # One match-result matrix per digit; entry (y, x) = score of the template
    # placed with its top-left corner at (x, y).
    results: dict[int, np.ndarray] = {}
    for digit, tmpl in templates.items():
        results[digit] = cv2.matchTemplate(scaled_inner_ROI, tmpl, cv2.TM_CCOEFF_NORMED)

    # Exclude patches with too little / too much ink. Patch ink sums are
    # computed with the same sliding-window geometry via TM_CCORR with an
    # all-ones template.
    ink = (scaled_inner_ROI == 255).astype(np.float32)
    ones = np.ones((th, tw), np.float32)
    patch_ink_fraction = cv2.matchTemplate(ink, ones, cv2.TM_CCORR) / float(tw * th)
    valid = (patch_ink_fraction >= MIN_PATCH_INK_FRACTION) & (
        patch_ink_fraction <= MAX_PATCH_INK_FRACTION
    )
    for r in results.values():
        r[~valid] = -np.inf
        r[~np.isfinite(r)] = -np.inf  # NaN/inf -> invalid

    out_h, out_w = next(iter(results.values())).shape
    ys, xs = np.mgrid[0:out_h, 0:out_w].astype(np.float64)

    matches: list[Match] = []
    for _ in range(n_matches):
        best_score = -np.inf
        best_digit = -1
        best_x = best_y = 0
        for digit, r in results.items():
            flat = int(np.argmax(r))
            score = float(r.flat[flat])
            if score > best_score:
                best_score = score
                best_digit = digit
                best_y, best_x = divmod(flat, out_w)
        if not np.isfinite(best_score):
            break  # no valid candidates left
        matches.append(Match(best_digit, best_score, best_x, best_y))

        # Suppress all candidates (of every digit) whose rectangle overlaps
        # the accepted rectangle too much (IoU > NMS_IOU_THRESHOLD).
        for r in results.values():
            inter_w = np.clip(
                np.minimum(xs + tw, best_x + tw) - np.maximum(xs, best_x), 0, None
            )
            inter_h = np.clip(
                np.minimum(ys + th, best_y + th) - np.maximum(ys, best_y), 0, None
            )
            inter = inter_w * inter_h
            union = 2.0 * tw * th - inter
            iou = inter / union
            r[iou > NMS_IOU_THRESHOLD] = -np.inf

    return matches


# ---------------------------------------------------------------------------
# Temporal plausibility (the new part of this script)
# ---------------------------------------------------------------------------


class Reading(NamedTuple):
    timestamp: datetime
    value: int


def parse_timestamp(path: Path) -> datetime:
    """Extract the image timestamp from the filename.

    Accepts ISO 8601 (e.g. 2026-11-29T17:50:03.542Z) and
    IMG_YYYYMMDD_HHMMSS (e.g. IMG_20261029_121519). Falls back to the file
    modification time with a warning. Aware datetimes are converted to naive
    UTC; naive datetimes are returned as-is.
    """
    stem = path.stem
    dt: datetime | None = None
    candidate = stem
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError:
        dt = None
    if dt is None:
        m = re.match(r"IMG_(\d{8})_(\d{6})", stem)
        if m:
            try:
                dt = datetime.strptime("".join(m.groups()), "%Y%m%d%H%M%S")
            except ValueError:
                dt = None
    if dt is None:
        print(
            f"  warning: no timestamp in filename {path.name!r}, "
            "using file modification time",
            file=sys.stderr,
        )
        dt = datetime.fromtimestamp(path.stat().st_mtime)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def check_plausibility(
    ref: Reading,
    ts: datetime,
    value: int,
    rate: float,
    rel_tolerance: float,
    abs_tolerance: float,
) -> tuple[float, float, bool]:
    """Check a reading against a trusted reference reading.

    Returns (expected_value, deviation, is_plausible). The reading is
    plausible if
        |value - (ref.value + rate * dt_days)|
            <= max(abs_tolerance, rel_tolerance * rate * dt_days)
    where dt_days is the time between the readings in days.
    """
    dt_days = (ts - ref.timestamp).total_seconds() / 86400.0
    expected_increase = rate * dt_days
    expected = ref.value + expected_increase
    deviation = value - expected
    tolerance = max(abs_tolerance, rel_tolerance * abs(expected_increase))
    return expected, deviation, abs(deviation) <= tolerance


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Recognize water-meter values and check them for temporal "
        "plausibility (average increase per day)."
    )
    parser.add_argument(
        "templates_folder",
        type=Path,
        help="folder with digit templates (template-<digit>.png or <digit>.png)",
    )
    parser.add_argument("image_folder", type=Path, help="folder with images to process")
    parser.add_argument(
        "csv_path",
        type=Path,
        nargs="?",
        default=None,
        help="CSV output file (default: <image-folder>/plausability-results.csv)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=50.0,
        metavar="PERCENT",
        help="images whose worst match confidence is below this level are "
        "SKIPPED (default 50; 0 disables the check)",
    )
    parser.add_argument(
        "--max-y-offset",
        type=int,
        default=7,
        metavar="PIXELS",
        help="images whose match y-positions spread more than this many pixels "
        "are SKIPPED (half digits, default 7)",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=200.0,
        metavar="M3/DAY",
        help="expected average increase of the meter value per day (default 200)",
    )
    parser.add_argument(
        "--rel-tolerance",
        type=float,
        default=0.5,
        metavar="FRACTION",
        help="allowed deviation as a fraction of the expected increase "
        "(default 0.5)",
    )
    parser.add_argument(
        "--abs-tolerance",
        type=float,
        default=30.0,
        metavar="M3",
        help="minimum allowed deviation in meter units; covers short-term "
        "variation around the mean rate (default 30)",
    )
    parser.add_argument(
        "--min-start-images",
        type=int,
        default=5,
        metavar="N",
        help="number of mutually consistent images needed at the beginning to "
        "complete the bootstrap (default 5, must be >= 2)",
    )
    parser.add_argument(
        "--max-bootstrap-skips",
        type=int,
        default=10,
        metavar="N",
        help="consecutive inconsistent images during bootstrap after which the "
        "anchor image is replaced (default 10)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.min_confidence <= 100:
        parser.error("--min-confidence must be between 0 and 100")
    if args.max_y_offset < 0:
        parser.error("--max-y-offset must be >= 0")
    if args.rate < 0:
        parser.error("--rate must be >= 0")
    if args.rel_tolerance < 0:
        parser.error("--rel-tolerance must be >= 0")
    if args.abs_tolerance < 0:
        parser.error("--abs-tolerance must be >= 0")
    if args.min_start_images < 2:
        parser.error("--min-start-images must be >= 2")
    if args.max_bootstrap_skips < 1:
        parser.error("--max-bootstrap-skips must be >= 1")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    templates_folder: Path = args.templates_folder
    image_folder: Path = args.image_folder
    csv_path: Path = args.csv_path or (image_folder / "plausability-results.csv")
    min_confidence: float = args.min_confidence
    max_y_offset: int = args.max_y_offset
    rate: float = args.rate
    rel_tolerance: float = args.rel_tolerance
    abs_tolerance: float = args.abs_tolerance
    min_start_images: int = args.min_start_images
    max_bootstrap_skips: int = args.max_bootstrap_skips

    if not templates_folder.is_dir():
        sys.exit(f"templates folder not found: {templates_folder}")
    if not image_folder.is_dir():
        sys.exit(f"image folder not found: {image_folder}")

    templates = load_templates(templates_folder)
    template_size = next(iter(templates.values())).shape  # (h, w)
    print(
        f"loaded {len(templates)} templates, size "
        f"{template_size[1]}x{template_size[0]} px"
    )

    images: list[tuple[datetime, Path]] = []
    for p in image_folder.iterdir():
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS:
            images.append((parse_timestamp(p), p))
    images.sort(key=lambda item: (item[0], item[1].name))
    if not images:
        sys.exit(f"no images found in {image_folder}")
    print(f"{len(images)} image(s) to process (sorted by timestamp)")
    print(f"results: {csv_path}")
    print(f"recognition checks: min-confidence={min_confidence} %, max-y-offset={max_y_offset} px")
    print(
        f"plausibility: rate={rate} counts/day, rel-tolerance={rel_tolerance}, "
        f"abs-tolerance={abs_tolerance} counts"
    )
    print(
        f"bootstrap: {min_start_images} consistent images needed, "
        f"anchor restart after {max_bootstrap_skips} inconsistent images"
    )

    header = ["Filename", "Timestamp", "Value", "Confidence", "Expected", "Deviation", "Result"] + [
        f"Conf{i + 1}" for i in range(N_MATCHES)
    ]
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0

    trusted: list[Reading] = []
    bootstrapping = True
    bootstrap_skips = 0
    counts = {"PLAUSIBLE": 0, "IMPLAUSIBLE": 0, "SKIPPED": 0, "ERROR": 0}

    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            if write_header:
                writer.writerow(header)
                csv_file.flush()

            for ts, path in images:
                print(f"=== {path.name} ===")
                img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    print(f"  could not read image: {path}", file=sys.stderr)
                    counts["ERROR"] += 1
                    writer.writerow(
                        [path.name, ts.isoformat(), "", "", "", "", "ERROR"]
                        + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                try:
                    all_ok, _binary, scaled_inner_ROI, check_results, angle = (
                        preprocess(img)
                    )
                    matches = find_best_matches(scaled_inner_ROI, templates)
                except Exception as exc:
                    print(f"  processing failed: {exc}", file=sys.stderr)
                    counts["ERROR"] += 1
                    writer.writerow(
                        [path.name, ts.isoformat(), "", "", "", "", "ERROR"]
                        + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                # order matches by x-position -> digit order of the value
                ordered = sorted(matches, key=lambda m: m.x)
                word = "".join(str(m.digit) for m in ordered)
                value: int | None = int(word) if word else None
                confs = [match_confidence(m.score) for m in ordered]
                min_conf = min(confs) if confs else None
                y_spread = match_y_spread(matches)
                conf_text = f"{min_conf:.0f} %" if min_conf is not None else "n/a"
                print(
                    f"  value={value}, worst confidence={conf_text}, "
                    f"y-spread={y_spread} px"
                )
                for name, (ok, detail) in check_results.items():
                    if not ok:
                        print(f"  contour check FAILED: {name}: {detail}")

                # recognition checks (same as 130): failures are SKIPPED
                skip_reason = None
                if value is None:
                    skip_reason = "no digits recognized"
                elif min_confidence > 0 and (
                    min_conf is None or min_conf < min_confidence
                ):
                    skip_reason = (
                        f"worst confidence {conf_text} below threshold "
                        f"{min_confidence} %"
                    )
                elif y_spread > max_y_offset:
                    skip_reason = (
                        f"y-positions spread over {y_spread} px "
                        f"(max {max_y_offset} px) - half digits suspected"
                    )

                expected_text = ""
                deviation_text = ""
                if skip_reason is not None:
                    result = "SKIPPED"
                    print(f"  {skip_reason} - skipped")
                elif not trusted:
                    # first recognized image: candidate anchor for the bootstrap
                    trusted.append(Reading(ts, value))
                    result = "PLAUSIBLE"
                    print("  candidate anchor for bootstrap")
                else:
                    ref = trusted[-1]
                    expected, deviation, ok = check_plausibility(
                        ref, ts, value, rate, rel_tolerance, abs_tolerance
                    )
                    expected_text = f"{expected:.1f}"
                    deviation_text = f"{deviation:+.1f}"
                    if ok:
                        trusted.append(Reading(ts, value))
                        result = "PLAUSIBLE"
                        bootstrap_skips = 0
                        print(
                            f"  expected={expected:.1f}, deviation={deviation:+.1f}"
                            " -> plausible"
                        )
                        if bootstrapping and len(trusted) >= min_start_images:
                            bootstrapping = False
                            print(
                                f"  bootstrap complete: {len(trusted)} trusted images"
                            )
                    else:
                        result = "IMPLAUSIBLE"
                        print(
                            f"  expected={expected:.1f}, deviation={deviation:+.1f}"
                            " -> IMPLAUSIBLE"
                        )
                        if bootstrapping:
                            bootstrap_skips += 1
                            if bootstrap_skips >= max_bootstrap_skips:
                                print(
                                    f"  {bootstrap_skips} inconsistent images in a row"
                                    " - anchor probably wrong, restarting bootstrap"
                                    " with this image as new anchor"
                                )
                                trusted = [Reading(ts, value)]
                                bootstrap_skips = 0
                                result = "PLAUSIBLE"
                                expected_text = ""
                                deviation_text = ""

                counts[result] += 1
                row: list = [
                    path.name,
                    ts.isoformat(),
                    value if value is not None else "",
                    round(min_conf, 1) if min_conf is not None else "",
                    expected_text,
                    deviation_text,
                    result,
                ]
                row += [round(c, 1) for c in confs] + [""] * (N_MATCHES - len(confs))
                writer.writerow(row)
                csv_file.flush()
    except KeyboardInterrupt:
        print(
            f"\ninterrupted (Ctrl+C) - results so far are saved in {csv_path}",
            file=sys.stderr,
        )
        return

    print()
    print("summary: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    if bootstrapping:
        print(
            f"WARNING: bootstrap incomplete - only {len(trusted)} trusted image(s),"
            f" needed {min_start_images}"
        )
    else:
        print(f"bootstrap complete: {len(trusted)} trusted images")
    print(f"results in {csv_path}")


if __name__ == "__main__":
    main()
