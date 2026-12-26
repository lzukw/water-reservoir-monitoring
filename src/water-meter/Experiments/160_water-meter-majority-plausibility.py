#!/usr/bin/env python3
"""Read every image unbiased into a 6-digit number, then check plausibility
by majority vote against the last N valid values. Simple = robust.

Strategy:
  1. Every image is recognized FREE (all 10 digit templates over the whole
     digit row, no learned positions, no candidate sets) into a 6-digit
     number. Quality gates only: 6 matches found, minimum per-digit
     confidence, robust y-spread of the digit boxes.
  2. Plausibility vote: the new value v at time t is compared with each of
     the last --history-size accepted values (t_i, v_i). A predecessor
     casts a plausible vote if 0 <= v - v_i <= K(t - t_i) with
     K(dt) = max(1, ceil(rate * dt_days * safety) + margin).
     The new value is ACCEPTED if at most --max-dissent predecessors vote
     implausible (default 2, i.e. 8 of 10 must be plausible at full
     history; required votes = max(1, n - max_dissent) for n predecessors).
     Otherwise REJECTED.
  3. Accepted values are appended to the history (oldest dropped beyond
     --history-size). A single misread value is outvoted by the remaining
     predecessors and ages out of the window after --history-size newly
     accepted values -- no lock-in, no waiting for a higher value.
  4. Bootstrap handshake: while the history is empty, a readable value is
     only PENDING. When the next readable value is plausible against the
     pending one (0 <= dv <= K(dt)), both enter the history (ACCEPTED);
     otherwise the new value replaces the pending one. Garbage seed values
     are thus replaced automatically until two consecutive readable values
     agree.
  5. If --max-rejections consecutive images are REJECTED (or replace the
     pending seed), the state is cleared and bootstrap restarts. UNREADABLE
     images do not count towards the reset counter.

There are no modes, no anchors, no learned positions and no candidate sets.
The only state is the history window (plus the pending seed).

Usage:
    python 160_water-meter-majority-plausibility.py <templates-folder> \
        <image-folder> <results>.csv [options]

Options (all with defaults):
    --min-confidence PERCENT   minimum per-digit match confidence for a
                               readable image (default 70).
    --max-y-offset PIXELS      robust y-spread tolerance of the digit boxes
                               (single worst outlier dropped; default 15).
    --rate N                   average increase per day in meter counts,
                               bounds K(dt) (default 200).
    --safety F                 multiplier on rate*dt for K(dt) (default 2.0).
    --margin N                 additive margin on K(dt) (default 1).
    --history-size N           number of last accepted values kept for the
                               vote (default 10).
    --max-dissent N            maximum number of implausible predecessor
                               votes still accepted (default 2 -> 8 of 10
                               must be plausible at full history).
    --max-rejections N         consecutive REJECTED images (or pending-seed
                               replacements) before the state is cleared
                               (default 30).

CSV columns:
    Filename, Timestamp, Value, Confidence, Result, Votes, Required,
    History, Conf1..Conf6
    Result is ACCEPTED, REJECTED, PENDING (bootstrap seed candidate) or
    UNREADABLE. Votes/Required show the plausibility vote; History is the
    history size after the image.

Recognition (preprocessing + free template matching) is copied from
150_water-meter-observe-increase.py - keep it in sync when that script
changes.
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
# Preprocessing, copied from 150_water-meter-observe-increase.py.
# Keep in sync when that script changes. 255 = ink, 0 = background.
# ---------------------------------------------------------------------------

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
# Template matching, copied from 150_water-meter-observe-increase.py.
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
# this threshold.
NMS_IOU_THRESHOLD: float = 0.3


class Match(NamedTuple):
    digit: int
    score: float  # raw TM_CCOEFF_NORMED score (-1..1)
    x: int  # top-left corner in scaled_inner_ROI coordinates
    y: int


def match_confidence(score: float) -> float:
    """Map a TM_CCOEFF_NORMED score (-1..1) to a confidence between 0 and 100."""
    return float(np.clip(score, 0.0, 1.0) * 100.0)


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
    """Greedy non-maximum-suppressed template matching (free recognition).

    Slides every digit template over the scaled inner_ROI and repeatedly
    selects the globally best-scoring candidate, suppressing all overlapping
    candidates (of every digit) around it, until n_matches matches are found
    or no valid candidates remain.
    """
    img_h, img_w = scaled_inner_ROI.shape
    th, tw = next(iter(templates.values())).shape
    if img_h < th or img_w < tw:
        raise ValueError(
            f"scaled inner_ROI ({img_w}x{img_h}) is smaller than the "
            f"templates ({tw}x{th})"
        )

    results: dict[int, np.ndarray] = {}
    for digit, tmpl in templates.items():
        results[digit] = cv2.matchTemplate(scaled_inner_ROI, tmpl, cv2.TM_CCOEFF_NORMED)

    # Exclude patches with too little / too much ink (zero-variance patches).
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


def parse_timestamp(path: Path) -> datetime:
    """Extract the image timestamp from the filename (ISO 8601 or
    IMG_YYYYMMDD_HHMMSS), falling back to the file modification time.
    Aware datetimes are converted to naive UTC."""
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


# ---------------------------------------------------------------------------
# Unbiased recognition + majority plausibility (the strategy of this script)
# ---------------------------------------------------------------------------


def max_increase(dt_seconds: float, rate: float, safety: float, margin: int) -> int:
    """Upper bound of the value increase over dt_seconds, from the average
    rate: ceil(rate * dt_days * safety) + margin, at least 1."""
    days = max(0.0, dt_seconds) / 86400.0
    return max(1, math.ceil(rate * days * safety) + margin)


def robust_y_spread(ys: list[int]) -> int:
    """y-spread (max - min) after dropping the single worst outlier relative
    to the median. Tolerates one misplaced match (e.g. the known rightmost
    digit outlier on camera-2) while still catching misalignment of several
    digits. Plain spread for fewer than 4 values."""
    if len(ys) < 4:
        return (max(ys) - min(ys)) if ys else 0
    med = float(np.median(ys))
    worst = max(range(len(ys)), key=lambda i: abs(ys[i] - med))
    rest = ys[:worst] + ys[worst + 1 :]
    return max(rest) - min(rest)


def recognize(
    scaled_inner_ROI: np.ndarray,
    templates: dict[int, np.ndarray],
    min_confidence: float,
    max_y_offset: int,
) -> tuple[int, float, list[Match]] | None:
    """Unbiased free recognition: all 10 templates over the whole digit row,
    no learned positions, no candidate sets. Returns (value, worst_confidence,
    matches sorted by x) or None if the image is not readable (wrong match
    count, low confidence, y-misaligned)."""
    matches = find_best_matches(scaled_inner_ROI, templates)
    if len(matches) != N_MATCHES:
        return None
    ordered = sorted(matches, key=lambda m: m.x)
    confs = [match_confidence(m.score) for m in ordered]
    if min(confs) < min_confidence:
        return None
    if robust_y_spread([m.y for m in ordered]) > max_y_offset:
        return None
    word = "".join(str(m.digit) for m in ordered)
    return int(word), min(confs), ordered


def count_plausible_votes(
    history: list[tuple[datetime, int]],
    t: datetime,
    v: int,
    rate: float,
    safety: float,
    margin: int,
) -> int:
    """Count how many history predecessors cast a plausible vote for the new
    value v at time t: 0 <= v - v_i <= K(t - t_i)."""
    votes = 0
    for t_i, v_i in history:
        k = max_increase((t - t_i).total_seconds(), rate, safety, margin)
        if 0 <= v - v_i <= k:
            votes += 1
    return votes


def required_votes(n_predecessors: int, max_dissent: int) -> int:
    """Required plausible votes for n predecessors: at most max_dissent
    predecessors may vote implausible, at least 1 vote is always required
    (for n >= 1). With history-size 10 and max_dissent 2 this means 8 of 10.
    """
    if n_predecessors <= 0:
        return 0
    return max(1, n_predecessors - max_dissent)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read every image unbiased into a 6-digit number, then "
        "check plausibility by majority vote against the last N valid values."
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
        help="CSV output file",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=70.0,
        metavar="PERCENT",
        help="minimum per-digit match confidence for a readable image (default 70)",
    )
    parser.add_argument(
        "--max-y-offset",
        type=int,
        default=15,
        metavar="PIXELS",
        help="robust y-spread tolerance of the digit boxes (default 15)",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=200.0,
        metavar="N/DAY",
        help="average increase per day in meter counts, bounds K(dt) (default 200)",
    )
    parser.add_argument(
        "--safety",
        type=float,
        default=2.0,
        metavar="F",
        help="multiplier on rate*dt for K(dt) (default 2.0)",
    )
    parser.add_argument(
        "--margin",
        type=int,
        default=1,
        metavar="N",
        help="additive margin on K(dt) (default 1)",
    )
    parser.add_argument(
        "--history-size",
        type=int,
        default=10,
        metavar="N",
        help="number of last accepted values kept for the vote (default 10)",
    )
    parser.add_argument(
        "--max-dissent",
        type=int,
        default=2,
        metavar="N",
        help="maximum number of implausible predecessor votes still accepted "
        "(default 2 -> 8 of 10 must be plausible at full history)",
    )
    parser.add_argument(
        "--max-rejections",
        type=int,
        default=30,
        metavar="N",
        help="consecutive REJECTED images (or pending-seed replacements) "
        "before the state is cleared (default 30)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.min_confidence <= 100:
        parser.error("--min-confidence must be between 0 and 100")
    if args.max_y_offset < 0:
        parser.error("--max-y-offset must be >= 0")
    if args.rate < 0:
        parser.error("--rate must be >= 0")
    if args.safety < 0:
        parser.error("--safety must be >= 0")
    if args.margin < 0:
        parser.error("--margin must be >= 0")
    if args.history_size < 1:
        parser.error("--history-size must be >= 1")
    if args.max_dissent < 0:
        parser.error("--max-dissent must be >= 0")
    if args.max_rejections < 1:
        parser.error("--max-rejections must be >= 1")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    templates_folder: Path = args.templates_folder
    image_folder: Path = args.image_folder
    csv_path: Path = args.csv_path
    min_confidence: float = args.min_confidence
    max_y_offset: int = args.max_y_offset
    rate: float = args.rate
    safety: float = args.safety
    margin: int = args.margin
    history_size: int = args.history_size
    max_dissent: int = args.max_dissent
    max_rejections: int = args.max_rejections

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
    print(
        f"min-confidence={min_confidence} %, max-y-offset={max_y_offset} px, "
        f"rate={rate}/day, safety={safety}, margin={margin}"
    )
    print(
        f"vote: history-size={history_size}, max-dissent={max_dissent} "
        f"(8 of 10 at full history), max-rejections={max_rejections}"
    )

    header = [
        "Filename",
        "Timestamp",
        "Value",
        "Confidence",
        "Result",
        "Votes",
        "Required",
        "History",
    ] + [f"Conf{i + 1}" for i in range(N_MATCHES)]
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0

    # state: the history window plus the pending bootstrap seed
    history: list[tuple[datetime, int]] = []
    pending: tuple[datetime, int] | None = None
    rejections = 0
    resets = 0
    counts = {"ACCEPTED": 0, "REJECTED": 0, "PENDING": 0, "UNREADABLE": 0, "ERROR": 0}
    first_accepted: tuple[datetime, int] | None = None
    last_accepted: tuple[datetime, int] | None = None

    def clear_state() -> None:
        nonlocal history, pending, rejections, resets
        print(f"  -> state cleared after {rejections} consecutive rejections (re-seed)")
        history = []
        pending = None
        rejections = 0
        resets += 1

    try:
        with open(csv_path, "a", newline="", encoding="utf-8") as csv_file:
            writer = csv.writer(csv_file)
            if write_header:
                writer.writerow(header)
                csv_file.flush()

            for t, path in images:
                print(f"=== {path.name} ===")
                img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
                if img is None:
                    print(f"  could not read image: {path}", file=sys.stderr)
                    counts["ERROR"] += 1
                    writer.writerow(
                        [
                            path.name,
                            t.isoformat(),
                            "",
                            "",
                            "ERROR",
                            "",
                            "",
                            len(history),
                        ]
                        + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                try:
                    _all_ok, _binary, scaled_inner_ROI, _checks, _angle = preprocess(
                        img
                    )
                except Exception as exc:
                    print(f"  preprocessing failed: {exc}", file=sys.stderr)
                    counts["ERROR"] += 1
                    writer.writerow(
                        [
                            path.name,
                            t.isoformat(),
                            "",
                            "",
                            "ERROR",
                            "",
                            "",
                            len(history),
                        ]
                        + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                rec = recognize(
                    scaled_inner_ROI, templates, min_confidence, max_y_offset
                )
                votes: int | str = ""
                required: int | str = ""
                if rec is None:
                    result = "UNREADABLE"
                    value: int | None = None
                    confidence: float | None = None
                    matches: list[Match] = []
                else:
                    value, confidence, matches = rec
                    if history:
                        n = len(history)
                        votes = count_plausible_votes(
                            history, t, value, rate, safety, margin
                        )
                        required = required_votes(n, max_dissent)
                        if votes >= required:
                            result = "ACCEPTED"
                            history.append((t, value))
                            if len(history) > history_size:
                                history.pop(0)
                            rejections = 0
                            if first_accepted is None:
                                first_accepted = (t, value)
                            last_accepted = (t, value)
                        else:
                            result = "REJECTED"
                            rejections += 1
                            if rejections >= max_rejections:
                                clear_state()
                    elif pending is None:
                        # bootstrap: first readable value becomes pending seed
                        pending = (t, value)
                        result = "PENDING"
                    else:
                        pt, pv = pending
                        k = max_increase((t - pt).total_seconds(), rate, safety, margin)
                        if 0 <= value - pv <= k:
                            # handshake confirmed: both values enter history
                            history = [(pt, pv), (t, value)]
                            if len(history) > history_size:
                                history = history[-history_size:]
                            pending = None
                            rejections = 0
                            result = "ACCEPTED"
                            if first_accepted is None:
                                first_accepted = (pt, pv)
                            last_accepted = (t, value)
                        else:
                            # seed replaced by the new value
                            pending = (t, value)
                            result = "PENDING"
                            rejections += 1
                            if rejections >= max_rejections:
                                clear_state()
                                pending = (t, value)
                                result = "PENDING"

                counts[result] += 1
                confs = [match_confidence(m.score) for m in matches]
                print(
                    f"  value={value} "
                    f"conf={f'{confidence:.0f}%' if confidence is not None else 'n/a'} "
                    f"result={result} votes={votes}/{required} "
                    f"history={len(history)} rejections={rejections}"
                )
                row: list = [
                    path.name,
                    t.isoformat(),
                    value if value is not None else "",
                    round(confidence, 1) if confidence is not None else "",
                    result,
                    votes,
                    required,
                    len(history),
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
    print(f"state resets: {resets}")
    if first_accepted is not None and last_accepted is not None:
        dt_hours = (last_accepted[0] - first_accepted[0]).total_seconds() / 3600.0
        increase = last_accepted[1] - first_accepted[1]
        print(
            f"observed: {first_accepted[1]} -> {last_accepted[1]} "
            f"(+{increase} over {dt_hours:.1f} h"
            + (
                f" = {increase / dt_hours * 24:.0f} counts/day)"
                if dt_hours > 0
                else ")"
            )
        )
    else:
        print("WARNING: no value could be accepted")
    print(f"results in {csv_path}")


if __name__ == "__main__":
    main()
