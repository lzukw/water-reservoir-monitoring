#!/usr/bin/env python3
"""Observe the water-meter value increase by tracking with a known prior.

Usage:
    python 150_water-meter-observe-increase.py <templates-folder> <image-folder> [results.csv] [options]

Idea:
    Once a trusted value V is known, an image can only show V or a slightly
    increased value (the meter never decreases, and the increase per image is
    bounded by the average rate). Recognition is therefore CONSTRAINED to the
    candidate values V..V+K(dt): per digit position only the digits occurring
    in the candidate values are matched, in a narrow window around the learned
    position. This makes misreadings (e.g. first digit 6 instead of 8)
    structurally impossible -- an image that fits no candidate is simply
    unusable, never a wrong value.

State machine (automatic, no user dialog):
  - FREE mode (bootstrap / re-bootstrap): free recognition (all 10 templates
    per position, as in 130/140). Usable images build a RUN: consecutive
    images whose values are pairwise plausible (increase 0..K(dt) between
    neighbours). When the run reaches --chain-length images, its last value
    becomes the trusted anchor V and the digit positions (median x/y per
    position over the run images) are learned. Mode switches to TRACK.
  - TRACK mode: constrained recognition against candidates V..V+K(dt).
    Usable images extend the run (pairwise plausible, first run image
    plausible vs. the anchor). When the run reaches --chain-length, the
    anchor advances to the run end. Images whose digit boxes are displaced
    in y -- a roller between two digits (half digit), detected via the
    y-positions of the digit boxes within the wider --win-y search window --
    are TRANSITION: they touch neither the run nor the lost counter. Images
    that fit no candidate, have dead digit boxes, or contradict anchor and
    run are UNUSABLE or CONTRADICTION and increment the lost counter.
  - Restart: when the lost counter reaches --max-lost (too many unusable or
    contradicting images -- camera failure, wrong anchor, value jumped out of
    the candidate range), the script switches back to FREE mode and
    re-bootstraps from the next readable images. A time gap larger than
    --max-gap-minutes also forces FREE mode directly, as do more than
    --max-transitions consecutive TRANSITION images (safety valve against a
    wrong anchor producing permanent pseudo-transitions).

This works for sparse series (5 min, value changes nearly every image, gaps
of V+2) and for dense series (10 s, value constant for many images): in both
cases a consistent run of readable images validates the anchor.

Options (all with defaults):
    --min-confidence PERCENT   minimum per-digit match confidence for a usable
                               image (default 50).
    --max-y-offset PIXELS      y acceptance tolerance: robust y-spread in
                               FREE mode, per-position deviation from the
                               learned y in TRACK mode (default 15). The TRACK
                               search window is wider (--win-y), so displaced
                               digit boxes become visible.
    --chain-length N           readable images in a consistent run needed to
                               set/advance the anchor (default 3, >= 2).
    --max-lost N               unusable/contradicting images in a row before
                               re-bootstrap (default 15). TRANSITION images
                               (half digits) do not count.
    --rate M3/DAY              average increase per day, used to bound the
                               candidate range (default 200).
    --safety F                 multiplier on rate*dt for the candidate bound
                               (default 2.0).
    --margin N                 additive margin on the candidate bound
                               (default 1).
    --max-gap-minutes MIN      gap after which TRACK is abandoned and FREE
                               re-bootstrap starts (default 60; 0 disables).
    --win-x PIXELS             half-width of the TRACK search window in x
                               around the learned position (default 20).
    --win-y PIXELS             half-height of the TRACK search window in y;
                               must exceed --max-y-offset for transition
                               detection (default 45).
    --transition-min-confidence PERCENT
                               minimum match confidence for a digit box to
                               count as a real (partial) match in transition
                               detection (default 25).
    --max-transitions N        consecutive TRANSITION images in TRACK mode
                               before a forced re-bootstrap (default 15).

CSV columns:
    Filename, Timestamp, Mode, Value, Confidence, Result, Anchor, Run, Lost,
    Conf1..Conf6
    Mode is FREE or TRACK (recognition mode used for the image), Result is
    USABLE, ANCHOR (run completed, anchor set/advanced), TRANSITION (roller
    between two digits, detected via displaced digit boxes; does not increment
    the lost counter), UNUSABLE, CONTRADICTION, or ERROR. Anchor is the
    trusted value after the image.

Recognition (preprocessing + free template matching) is copied from
140_water-meter-value-with-plausability.py - keep it in sync when that script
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
# Preprocessing, copied from 140_water-meter-value-with-plausability.py.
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
# Template matching, copied from 140_water-meter-value-with-plausability.py.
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


class Recognition(NamedTuple):
    """Result of a recognition attempt.

    status "OK": a value was recognized. "TRANSITION": the digit boxes are
    displaced in y -- a roller is between two digits (half digit); this does
    NOT increment the lost counter. "UNUSABLE": genuinely implausible image
    (counts as lost in TRACK mode).
    """
    status: str
    value: int | None
    confidence: float | None
    matches: list[Match]


def match_confidence(score: float) -> float:
    """Map a TM_CCOEFF_NORMED score (-1..1) to a confidence between 0 and 100."""
    return float(np.clip(score, 0.0, 1.0) * 100.0)


def match_y_spread(matches: list[Match]) -> int:
    """Spread (max y - min y) of the match top-left y-positions in pixels.
    Returns 0 for fewer than two matches."""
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
# Tracking with prior (the new part of this script)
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


def free_recognize(
    scaled_inner_ROI: np.ndarray,
    templates: dict[int, np.ndarray],
    min_confidence: float,
    max_y_offset: int,
    win_y: int,
    transition_min_confidence: float,
) -> Recognition:
    """Free recognition (all 10 templates per position).

    Status "OK": value recognized. "TRANSITION": several digit boxes
    displaced in y (robust y-spread above max_y_offset but within win_y)
    while all matches have at least transition_min_confidence. "UNUSABLE":
    anything else. In FREE mode neither TRANSITION nor UNUSABLE affects the
    lost counter.
    """
    matches = find_best_matches(scaled_inner_ROI, templates)
    if len(matches) != N_MATCHES:
        return Recognition("UNUSABLE", None, None, [])
    ordered = sorted(matches, key=lambda m: m.x)
    confs = [match_confidence(m.score) for m in ordered]
    worst = min(confs)
    if worst < transition_min_confidence:
        return Recognition("UNUSABLE", None, worst, [])
    spread = robust_y_spread([m.y for m in ordered])
    if spread > max_y_offset:
        if spread <= win_y:
            return Recognition("TRANSITION", None, worst, [])
        return Recognition("UNUSABLE", None, worst, [])
    if worst < min_confidence:
        return Recognition("UNUSABLE", None, worst, [])
    word = "".join(str(m.digit) for m in ordered)
    return Recognition("OK", int(word), worst, ordered)


def track_recognize(
    scaled_inner_ROI: np.ndarray,
    templates: dict[int, np.ndarray],
    candidate_values: list[int],
    positions: list[tuple[float, float]],
    min_confidence: float,
    max_y_offset: int,
    win_x: int,
    win_y: int,
    transition_min_confidence: float,
) -> Recognition:
    """Constrained recognition: match only the digits occurring in the
    candidate values, per position in a window around the learned position.

    The y search window (--win-y) is deliberately wider than the acceptance
    tolerance (--max-y-offset), so a vertically displaced digit box becomes
    visible. Status:
    - "OK": the best candidate value fits with sufficient confidence and all
      its digit boxes are within max_y_offset of the learned y positions.
    - "TRANSITION": 1-2 digit boxes of the best value are displaced in y
      (roller between two digits) with at least transition_min_confidence,
      the remaining boxes sit aligned with good scores, and no box is dead.
      Does NOT increment the lost counter.
    - "UNUSABLE": anything else (dead boxes, more than 2 displaced boxes,
      too few aligned good boxes, or confidence below min_confidence).
    """
    img_h, img_w = scaled_inner_ROI.shape
    th, tw = next(iter(templates.values())).shape
    n = len(positions)
    min_score = min_confidence / 100.0
    partial_score = transition_min_confidence / 100.0

    # candidate digits per position
    cand_digits: list[set[int]] = [set() for _ in range(n)]
    for c in candidate_values:
        s = str(c).zfill(n)
        for i, ch in enumerate(s):
            cand_digits[i].add(int(ch))

    # per position: best match (score, x, y) for each candidate digit
    pos_best: list[dict[int, tuple[float, int, int]]] = []
    for i, (px, py) in enumerate(positions):
        x0 = max(0, int(px) - win_x)
        y0 = max(0, int(py) - win_y)
        x1 = min(img_w, int(px) + win_x + tw)
        y1 = min(img_h, int(py) + win_y + th)
        region = scaled_inner_ROI[y0:y1, x0:x1]
        if region.shape[0] < th or region.shape[1] < tw:
            return Recognition("UNUSABLE", None, None, [])
        # ink-fraction mask, as in find_best_matches
        ink = (region == 255).astype(np.float32)
        ones = np.ones((th, tw), np.float32)
        patch_ink = cv2.matchTemplate(ink, ones, cv2.TM_CCORR) / float(tw * th)
        valid = (patch_ink >= MIN_PATCH_INK_FRACTION) & (
            patch_ink <= MAX_PATCH_INK_FRACTION
        )
        best: dict[int, tuple[float, int, int]] = {}
        for d in cand_digits[i]:
            r = cv2.matchTemplate(region, templates[d], cv2.TM_CCOEFF_NORMED)
            r[~valid] = -np.inf
            r[~np.isfinite(r)] = -np.inf
            flat = int(np.argmax(r))
            score = float(r.flat[flat])
            ly, lx = divmod(flat, r.shape[1])
            best[d] = (score, x0 + lx, y0 + ly)
        pos_best.append(best)

    # score each candidate value: minimum per-position score of its digits
    best_value: int | None = None
    best_score = -np.inf
    for c in candidate_values:
        s = str(c).zfill(n)
        score = min(pos_best[i][int(s[i])][0] for i in range(n))
        if score > best_score:
            best_score = score
            best_value = c
    if best_value is None:
        return Recognition("UNUSABLE", None, None, [])
    confidence = match_confidence(best_score)

    # digit boxes of the winning value: y-displacement and alignment
    s = str(best_value).zfill(n)
    matches: list[Match] = []
    far = 0
    aligned_good = 0
    for i in range(n):
        d = int(s[i])
        score, x, y = pos_best[i][d]
        if abs(y - positions[i][1]) > max_y_offset:
            far += 1
        elif score >= min_score:
            aligned_good += 1
        matches.append(Match(d, score, x, y))

    # dead boxes: no candidate digit matches with at least partial confidence
    dead = sum(
        1
        for i in range(n)
        if max(sc for sc, _, _ in pos_best[i].values()) < partial_score
    )

    if dead >= 1 or far > 2:
        return Recognition("UNUSABLE", None, confidence, [])
    if 1 <= far <= 2 and aligned_good >= n - 2:
        # roller between two digits: displaced box(es), rest aligned and good
        return Recognition("TRANSITION", None, confidence, [])
    if far >= 1:
        return Recognition("UNUSABLE", None, confidence, [])
    if confidence < min_confidence:
        return Recognition("UNUSABLE", None, confidence, [])
    return Recognition("OK", best_value, confidence, matches)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Observe the water-meter value increase by tracking with a "
        "known prior (constrained recognition + run validation + re-bootstrap)."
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
        help="CSV output file (default: <image-folder>/increase-results.csv)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=50.0,
        metavar="PERCENT",
        help="minimum per-digit match confidence for a usable image (default 50)",
    )
    parser.add_argument(
        "--max-y-offset",
        type=int,
        default=15,
        metavar="PIXELS",
        help="y tolerance: robust y-spread in FREE mode, per-position deviation "
        "in TRACK mode (default 15)",
    )
    parser.add_argument(
        "--chain-length",
        type=int,
        default=3,
        metavar="N",
        help="readable images in a consistent run needed to set/advance the "
        "anchor (default 3, >= 2)",
    )
    parser.add_argument(
        "--max-lost",
        type=int,
        default=15,
        metavar="N",
        help="unusable/contradicting images before re-bootstrap (default 15)",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=200.0,
        metavar="M3/DAY",
        help="average increase per day, bounds the candidate range (default 200)",
    )
    parser.add_argument(
        "--safety",
        type=float,
        default=2.0,
        metavar="F",
        help="multiplier on rate*dt for the candidate bound (default 2.0)",
    )
    parser.add_argument(
        "--margin",
        type=int,
        default=1,
        metavar="N",
        help="additive margin on the candidate bound (default 1)",
    )
    parser.add_argument(
        "--max-gap-minutes",
        type=float,
        default=60.0,
        metavar="MIN",
        help="gap after which TRACK is abandoned for FREE re-bootstrap "
        "(default 60; 0 disables)",
    )
    parser.add_argument(
        "--win-x",
        type=int,
        default=20,
        metavar="PIXELS",
        help="half-width of the TRACK search window in x (default 20)",
    )
    parser.add_argument(
        "--win-y",
        type=int,
        default=45,
        metavar="PIXELS",
        help="half-height of the TRACK search window in y; must exceed "
        "--max-y-offset for transition (half digit) detection (default 45)",
    )
    parser.add_argument(
        "--transition-min-confidence",
        type=float,
        default=25.0,
        metavar="PERCENT",
        help="minimum match confidence for a digit box to count as a real "
        "(partial) match in transition detection (default 25)",
    )
    parser.add_argument(
        "--max-transitions",
        type=int,
        default=15,
        metavar="N",
        help="consecutive TRANSITION images in TRACK mode before a forced "
        "re-bootstrap (default 15)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.min_confidence <= 100:
        parser.error("--min-confidence must be between 0 and 100")
    if args.max_y_offset < 0:
        parser.error("--max-y-offset must be >= 0")
    if args.chain_length < 2:
        parser.error("--chain-length must be >= 2")
    if args.max_lost < 1:
        parser.error("--max-lost must be >= 1")
    if args.rate < 0:
        parser.error("--rate must be >= 0")
    if args.safety < 0:
        parser.error("--safety must be >= 0")
    if args.margin < 0:
        parser.error("--margin must be >= 0")
    if args.max_gap_minutes < 0:
        parser.error("--max-gap-minutes must be >= 0")
    if args.win_x < 1:
        parser.error("--win-x must be >= 1")
    if args.win_y < 1:
        parser.error("--win-y must be >= 1")
    if not 0 <= args.transition_min_confidence <= 100:
        parser.error("--transition-min-confidence must be between 0 and 100")
    if args.max_transitions < 1:
        parser.error("--max-transitions must be >= 1")
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    templates_folder: Path = args.templates_folder
    image_folder: Path = args.image_folder
    csv_path: Path = args.csv_path or (image_folder / "increase-results.csv")
    min_confidence: float = args.min_confidence
    max_y_offset: int = args.max_y_offset
    chain_length: int = args.chain_length
    max_lost: int = args.max_lost
    rate: float = args.rate
    safety: float = args.safety
    margin: int = args.margin
    max_gap_minutes: float = args.max_gap_minutes
    win_x: int = args.win_x
    win_y: int = args.win_y
    transition_min_confidence: float = args.transition_min_confidence
    max_transitions: int = args.max_transitions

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
        f"chain-length={chain_length}, max-lost={max_lost}"
    )
    print(
        f"candidate bound: rate={rate} counts/day, safety={safety}, margin={margin}; "
        f"max-gap={max_gap_minutes} min, win-x={win_x} px, win-y={win_y} px"
    )
    print(
        f"transitions: min-confidence={transition_min_confidence} %, "
        f"max-consecutive={max_transitions}"
    )
    if win_y <= max_y_offset:
        print(
            f"WARNING: --win-y ({win_y}) <= --max-y-offset ({max_y_offset}) -- "
            "transition (half digit) detection is disabled",
            file=sys.stderr,
        )

    header = [
        "Filename",
        "Timestamp",
        "Mode",
        "Value",
        "Confidence",
        "Result",
        "Anchor",
        "Run",
        "Lost",
    ] + [f"Conf{i + 1}" for i in range(N_MATCHES)]
    write_header = not csv_path.exists() or csv_path.stat().st_size == 0

    # state
    mode = "FREE"
    anchor_value: int | None = None
    anchor_time: datetime | None = None
    run: list[tuple[datetime, int]] = []
    lost = 0
    transitions = 0
    positions: list[tuple[float, float]] | None = None
    samples_x: list[list[int]] = [[] for _ in range(N_MATCHES)]
    samples_y: list[list[int]] = [[] for _ in range(N_MATCHES)]
    counts = {
        "USABLE": 0,
        "ANCHOR": 0,
        "UNUSABLE": 0,
        "CONTRADICTION": 0,
        "TRANSITION": 0,
        "ERROR": 0,
    }
    first_anchor: tuple[datetime, int] | None = None
    free_switches = 0

    def enter_free(reason: str) -> None:
        nonlocal mode, run, lost, transitions, positions, samples_x, samples_y, free_switches
        if mode != "FREE":
            free_switches += 1
            print(f"  -> FREE re-bootstrap ({reason})")
        mode = "FREE"
        run = []
        lost = 0
        transitions = 0
        positions = None
        samples_x = [[] for _ in range(N_MATCHES)]
        samples_y = [[] for _ in range(N_MATCHES)]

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
                    if mode == "TRACK":
                        lost += 1
                        if lost >= max_lost:
                            enter_free(f"{max_lost} lost images")
                    writer.writerow(
                        [path.name, t.isoformat(), mode, "", "", "ERROR",
                         anchor_value if anchor_value is not None else "",
                         len(run), lost] + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                try:
                    all_ok, _binary, scaled_inner_ROI, check_results, angle = (
                        preprocess(img)
                    )
                except Exception as exc:
                    print(f"  preprocessing failed: {exc}", file=sys.stderr)
                    counts["ERROR"] += 1
                    if mode == "TRACK":
                        lost += 1
                        if lost >= max_lost:
                            enter_free(f"{max_lost} lost images")
                    writer.writerow(
                        [path.name, t.isoformat(), mode, "", "", "ERROR",
                         anchor_value if anchor_value is not None else "",
                         len(run), lost] + [""] * N_MATCHES
                    )
                    csv_file.flush()
                    continue

                # decide the recognition mode; TRACK may force a FREE
                # re-bootstrap on a too-large gap or missing positions
                if mode == "TRACK":
                    ref_time, ref_value = (
                        run[-1] if run else (anchor_time, anchor_value)
                    )
                    dt = (t - ref_time).total_seconds()
                    if positions is None:
                        enter_free("positions not learned")
                    elif max_gap_minutes > 0 and dt > max_gap_minutes * 60:
                        enter_free(
                            f"gap of {dt / 60:.0f} min > {max_gap_minutes} min"
                        )
                rec_mode = mode
                value: int | None = None
                confidence: float | None = None
                matches: list[Match] = []
                result = "UNUSABLE"

                if rec_mode == "TRACK":
                    k = max_increase(dt, rate, safety, margin)
                    candidates = list(range(ref_value, ref_value + k + 1))
                    rec = track_recognize(
                        scaled_inner_ROI, templates, candidates, positions,
                        min_confidence, max_y_offset, win_x, win_y,
                        transition_min_confidence,
                    )
                else:
                    rec = free_recognize(
                        scaled_inner_ROI, templates, min_confidence,
                        max_y_offset, win_y, transition_min_confidence,
                    )
                confidence = rec.confidence
                if rec.status == "OK":
                    value, matches = rec.value, rec.matches

                if rec.status == "TRANSITION":
                    # roller between two digits: neither run nor lost touched
                    result = "TRANSITION"
                    if rec_mode == "TRACK":
                        transitions += 1
                        if transitions >= max_transitions:
                            enter_free(
                                f"{max_transitions} consecutive transitions"
                            )
                else:
                    transitions = 0

                if rec.status == "OK":
                    if rec_mode == "FREE":
                        # pairwise-plausible run building
                        if run:
                            pt, pv = run[-1]
                            k = max_increase(
                                (t - pt).total_seconds(), rate, safety, margin
                            )
                            if not 0 <= value - pv <= k:
                                run = []
                        run.append((t, value))
                        for i, mt in enumerate(matches):
                            samples_x[i].append(mt.x)
                            samples_y[i].append(mt.y)
                        lost = 0
                        result = "USABLE"
                        if len(run) >= chain_length:
                            anchor_time, anchor_value = run[-1]
                            positions = [
                                (
                                    float(np.median(samples_x[i])),
                                    float(np.median(samples_y[i])),
                                )
                                for i in range(N_MATCHES)
                            ]
                            mode = "TRACK"
                            run = []
                            samples_x = [[] for _ in range(N_MATCHES)]
                            samples_y = [[] for _ in range(N_MATCHES)]
                            result = "ANCHOR"
                            counts["ANCHOR"] += 1
                            if first_anchor is None:
                                first_anchor = (anchor_time, anchor_value)
                                print(f"  anchor set to {anchor_value}")
                            else:
                                print(f"  anchor re-set to {anchor_value}")
                    else:  # TRACK
                        if not run:
                            k = max_increase(
                                (t - anchor_time).total_seconds(), rate, safety, margin
                            )
                            if 0 <= value - anchor_value <= k:
                                run = [(t, value)]
                                lost = 0
                                result = "USABLE"
                            else:
                                lost += 1
                                result = "CONTRADICTION"
                        else:
                            pt, pv = run[-1]
                            k = max_increase(
                                (t - pt).total_seconds(), rate, safety, margin
                            )
                            if 0 <= value - pv <= k:
                                run.append((t, value))
                                lost = 0
                                result = "USABLE"
                                if len(run) >= chain_length:
                                    anchor_time, anchor_value = run[-1]
                                    run = []
                                    result = "ANCHOR"
                                    counts["ANCHOR"] += 1
                                    print(f"  anchor advanced to {anchor_value}")
                            else:
                                k2 = max_increase(
                                    (t - anchor_time).total_seconds(),
                                    rate, safety, margin,
                                )
                                if 0 <= value - anchor_value <= k2:
                                    run = [(t, value)]
                                    result = "USABLE"
                                else:
                                    lost += 1
                                    run = []
                                    result = "CONTRADICTION"
                        if lost >= max_lost:
                            enter_free(f"{max_lost} lost images")
                elif rec.status == "UNUSABLE":
                    result = "UNUSABLE"
                    if rec_mode == "TRACK":
                        lost += 1
                        if lost >= max_lost:
                            enter_free(f"{max_lost} unusable images")

                if result != "ANCHOR":
                    counts[result] += 1
                confs = [match_confidence(m.score) for m in matches]
                print(
                    f"  mode={rec_mode} value={value} "
                    f"conf={f'{confidence:.0f}%' if confidence is not None else 'n/a'} "
                    f"result={result} anchor={anchor_value} run={len(run)} "
                    f"lost={lost} trans={transitions}"
                )
                row: list = [
                    path.name,
                    t.isoformat(),
                    rec_mode,
                    value if value is not None else "",
                    round(confidence, 1) if confidence is not None else "",
                    result,
                    anchor_value if anchor_value is not None else "",
                    len(run),
                    lost,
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
    print(f"FREE re-bootstraps: {free_switches}")
    if anchor_value is not None and first_anchor is not None:
        dt_hours = (anchor_time - first_anchor[0]).total_seconds() / 3600.0
        increase = anchor_value - first_anchor[1]
        print(
            f"observed: {first_anchor[1]} -> {anchor_value} "
            f"(+{increase} over {dt_hours:.1f} h"
            + (f" = {increase / dt_hours * 24:.0f} counts/day)" if dt_hours > 0 else ")")
        )
    else:
        print("WARNING: no anchor could be established")
    print(f"results in {csv_path}")


if __name__ == "__main__":
    main()
