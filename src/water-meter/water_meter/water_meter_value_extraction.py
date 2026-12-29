import json
import logging
import math
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple

import cv2
import numpy as np

from .kalman_filter import KalmanFilter
from .redis_client import RedisClient, RedisHash

__all__ = [
    "WaterMeterValueExtraction",
    "WaterMeterValueExtractionState",
]

JSON_KEY_PRESELECT_IMAGE_FILEPATH = "preselect_image_filepath"
JSON_KEY_REF_IMAGE_FILEPATH = "reference_image_filepath"
JSON_KEY_ROI = "roi"

MIN_KEYPOINTS = 15
MIN_MATCHES = 10
MIN_MATCH_RATIO = 0.75
DEFAULT_RANSAC_REPROJ_THRESHOLD = 5.0

DIGITS_IMAGE_WIDTH = 800

CLAHE_CLIP_LIMIT: float = 2.0
CLAHE_TILE_GRID_SIZE: tuple[int, int] = (8, 8)
SKEW_ANGLE_RANGE: float = 10.0
SKEW_ANGLE_STEP: float = 0.1
ADAPTIVE_THRESH_BLOCK_SIZE: int = 75
ADAPTIVE_THRESH_CONSTANT: int = 15

INNER_ROI_MIN_CONTOUR_AREA = 100  # ignore speckle noise when building the outer hull
INNER_ROI_MIN_ASPECT_RATIO = 3.0  # width/height: a digit row is clearly wider than tall
INNER_ROI_MAX_ASPECT_RATIO = 12.0  # ... but not an arbitrarily thin stripe (noise)
INNER_ROI_MIN_EXTENT = 0.70  # hull area / bounding-rect area; 1.0 == perfect rectangle
INNER_ROI_MIN_WIDTH_PX = 100  # absolute minimum width for meaningful OCR
INNER_ROI_MIN_HEIGHT_PX = 20  # absolute minimum digit height for meaningful OCR
INNER_ROI_MIN_WIDTH_FRACTION = 0.5  # the digit row should fill most of the ROI width
INNER_ROI_MIN_HEIGHT_FRACTION = 0.1  # ... and a reasonable part of the ROI height
INNER_ROI_MIN_INK_FRACTION = 0.02  # at least some ink must be present
INNER_ROI_MAX_INK_FRACTION = (
    0.45  # a digit row never fills most of the image (noise/inverted)
)


# Fixed height for the scaled inner_ROI (must match the digit-templates,
# otherwise the templates do not fit the scaled inner_ROIs).
INNER_ROI_TARGET_HEIGHT: int = 128

# Default folder with the digit-templates (one binary image per digit 0-9,
# named <digit>.png or template-<digit>.png): the "digit-templates" folder
# inside this module.
DEFAULT_DIGIT_TEMPLATES_FOLDER: Path = (
    Path(__file__).resolve().parent / "digit-templates"
)

# Default minimum confidence (0-100) a template match must reach for the
# extracted value to be accepted.
DEFAULT_MIN_CONFIDENCE: float = 70.0

# Default maximum allowed spread (max y - min y) of the match y-positions, in
# percent of the digit-template height; a larger spread means rollers between
# valid positions. 8.0% corresponds to 6 px at a template height of 77 px.
DEFAULT_MAX_Y_OFFSET_PERCENT: float = 8.0

# A candidate patch must contain at least this fraction of ink pixels (and at
# most MAX_PATCH_INK_FRACTION) to be considered as a digit match. This
# excludes background patches, which would otherwise produce meaningless
# TM_CCOEFF_NORMED scores (zero-variance patches).
MIN_PATCH_INK_FRACTION: float = 0.02
MAX_PATCH_INK_FRACTION: float = 0.90

# Non-maximum suppression: a candidate is suppressed when its rectangle
# overlaps an already accepted match with an IoU (intersection over union)
# above this threshold. Overlapping detections of the same physical digit
# have a high IoU; adjacent digits hardly overlap at all.
NMS_IOU_THRESHOLD: float = 0.3

# Reference images are downscaled on load so that their largest side is at most
# this many pixels. The camera images are typically 640x480, so a much larger
# reference image only wastes CPU and memory during SIFT feature extraction
# (on a memory-limited Raspberry Pi the OOM-killer otherwise kills the process).
MAX_REFERENCE_IMAGE_DIMENSION = 800

# Maximum number of SIFT features kept per image (strongest ones first).
DEFAULT_MAX_FEATURES = 2000

WaterMeterValueExtractionState = Literal["open", "error"]


class DigitMatch(NamedTuple):
    """A single digit-template match in the binary digits-ROI."""

    digit: int
    score: float  # raw TM_CCOEFF_NORMED score (-1..1)
    x: int  # top-left corner in digits-ROI coordinates
    y: int


class WaterMeterValueExtraction:
    def __init__(
        self,
        redis_client: RedisClient,
        redis_key_cam: str,
        redis_key_meter: str,
        meter_digits_count: int,
        ref_image_json_path: Path,
        store_redis_key_cam: str | None = None,
        digit_templates_folder: Path | None = None,
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        max_y_offset_percent: float = DEFAULT_MAX_Y_OFFSET_PERCENT,
        kalman_filter: KalmanFilter | None = None,
        log_level: int = logging.INFO,
    ):
        self._redis_client: RedisClient = redis_client
        self._redis_key_cam: str = redis_key_cam
        self._redis_key_meter: str = redis_key_meter

        self._meter_digits_count: int = meter_digits_count

        self._logger: logging.Logger = logging.getLogger(
            f"{__name__}.WaterMeterValueExtraction"
        )
        self._logger.setLevel(log_level)

        with open(ref_image_json_path, "r") as f:
            ref_image_dict: dict[str, Any] = json.load(f)

        ref_image_path = ref_image_dict.get(JSON_KEY_REF_IMAGE_FILEPATH)
        assert ref_image_path is not None
        rv = cv2.imread(ref_image_path, cv2.IMREAD_UNCHANGED)
        assert rv is not None, f"Cannot open Reference-Image '{ref_image_path}'"
        assert rv.ndim == 3 and rv.shape[2] in (3, 4), (
            "Reference image must be a color image."
        )
        self._ref_img = rv

        preselect_image_path = ref_image_dict.get(JSON_KEY_PRESELECT_IMAGE_FILEPATH)
        assert preselect_image_path is not None
        rv = cv2.imread(preselect_image_path, cv2.IMREAD_UNCHANGED)
        assert rv is not None, f"Cannot open Preselect-Image '{preselect_image_path}'"
        assert rv.ndim == 3 and rv.shape[2] in (3, 4), (
            "Preselect image must be a color image."
        )
        self._preselect_img = rv

        rv = ref_image_dict.get(JSON_KEY_ROI)
        assert isinstance(rv, list)
        assert len(rv) == 4
        assert all(isinstance(val, int) for val in rv)
        self._roi: tuple[int, int, int, int] = tuple(rv)

        # SIFT feature extraction is expensive in CPU and memory. The reference
        # images never change, so their features are extracted only once here
        # and reused for every camera frame.
        self._feature_extractor = cv2.SIFT.create(nfeatures=DEFAULT_MAX_FEATURES)

        ref_kp, ref_desc = self._detect_features(self._ref_img)
        assert (
            ref_desc is not None and ref_kp is not None and len(ref_kp) >= MIN_KEYPOINTS
        ), (
            f"Not enough keypoints detected in Reference-Image '{ref_image_path}': "
            f"{len(ref_kp) if ref_kp else None}"
        )
        self._ref_kp: Sequence[cv2.KeyPoint] = ref_kp
        self._ref_desc: np.ndarray = ref_desc

        preselect_kp, preselect_desc = self._detect_features(self._preselect_img)
        assert (
            preselect_desc is not None
            and preselect_kp is not None
            and len(preselect_kp) >= MIN_KEYPOINTS
        ), (
            f"Not enough keypoints detected in Preselect-Image '{preselect_image_path}': "
            f"{len(preselect_kp) if preselect_kp else None}"
        )
        self._preselect_kp: Sequence[cv2.KeyPoint] = preselect_kp
        self._preselect_desc: np.ndarray = preselect_desc

        self._logger.info(
            f"Cached SIFT features: {len(self._ref_kp)} keypoints in reference-image, "
            f"{len(self._preselect_kp)} keypoints in preselect-image"
        )

        # Used to store the ROI extracted from the Redis-Camera-Image
        # as another camera-image to Redis.
        self._store_redis_key_cam: str | None = store_redis_key_cam

        # Kalman filter for plausibility-checking and smoothing the extracted
        # values
        self._kalman_filter: KalmanFilter | None = kalman_filter

        # Digit-templates for the template-matching OCR. They never change,
        # so they are loaded once here and reused for every camera frame.
        if digit_templates_folder is None:
            digit_templates_folder = DEFAULT_DIGIT_TEMPLATES_FOLDER
        assert 0.0 <= min_confidence <= 100.0, (
            f"min_confidence must be between 0 and 100, got {min_confidence}"
        )
        assert 0.0 <= max_y_offset_percent <= 100.0, (
            f"max_y_offset_percent must be between 0 and 100, "
            f"got {max_y_offset_percent}"
        )
        self._min_confidence: float = min_confidence
        self._max_y_offset_percent: float = max_y_offset_percent
        self._templates: dict[int, np.ndarray] = self._load_digit_templates(
            digit_templates_folder
        )
        template_h, template_w = next(iter(self._templates.values())).shape
        self._template_height: int = template_h
        self._template_width: int = template_w
        # Convert the percentage to pixels using the actual template height.
        self._max_y_offset_px: int = round(
            self._max_y_offset_percent / 100.0 * template_h
        )
        self._logger.info(
            f"Loaded {len(self._templates)} digit-templates from "
            f"'{digit_templates_folder}' (size {template_w}x{template_h} px), "
            f"min-confidence: {self._min_confidence}, "
            f"max-y-offset: {self._max_y_offset_percent}% "
            f"({self._max_y_offset_px} px)"
        )

        self._last_meter_value: RedisHash = RedisHash(
            datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            0.0,
        )
        # Timestamp of the last frame that was taken into processing
        self._last_processed_frame_timestamp: str | None = None

    @property
    def status(self) -> WaterMeterValueExtractionState:
        """Return the current status of the WaterMeterValueExtraction."""
        if self._redis_client.status == "connected":
            return "open"
        else:
            return "error"

    def _get_cam_frame_from_redis(self) -> tuple[str, np.ndarray] | None:
        if self._redis_client.status != "connected":
            self._logger.debug(
                "Cannot retrieve frame from Redis: Redis client is not connected."
            )
            return None
        result = self._redis_client.retrieve_hash(self._redis_key_cam)
        if result is None:
            self._logger.debug("Cannot retrieve frame from Redis. No frame data found.")
            return None
        frame_timestamp, frame_bytes = result
        assert isinstance(frame_timestamp, str)
        frame_np = cv2.imdecode(
            np.frombuffer(frame_bytes, dtype=np.uint8), cv2.IMREAD_UNCHANGED
        )
        if frame_np is None:
            return None
        return frame_timestamp, frame_np

    def _store_meter_value_to_redis(self, water_meter_value: RedisHash) -> None:
        if self._redis_client.status == "connected":
            self._redis_client.store_hash(
                self._redis_key_meter,
                water_meter_value.timestamp,
                water_meter_value.value,
            )
            self._logger.debug(
                f"Stored meter value {water_meter_value.value} to Redis with timestamp {water_meter_value.timestamp}"
            )
        else:
            self._logger.debug(
                "Cannot store meter value to Redis: Redis client is not connected."
            )

    def _store_visualized_image_as_camimage_to_redis(
        self, frame_timestamp: str, visualized_image: np.ndarray
    ) -> None:
        if self._store_redis_key_cam is None:
            return
        if self._redis_client.status == "connected":
            _, encoded = cv2.imencode(".jpg", visualized_image)
            self._redis_client.store_hash(
                self._store_redis_key_cam, frame_timestamp, encoded.tobytes()
            )
        else:
            self._logger.debug(
                "Cannot store ROI-image to Redis: Redis client is not connected."
            )

    def _extract_roi_from_frame(
        self, camera_img: np.ndarray
    ) -> tuple[np.ndarray | None, np.ndarray]:
        """Extract the ROI containing the digits of the water-meter from the
        camera-image. Details to this Image-Processing-Step can be found in
        `Experiments/040_feature-matching_filter-matches-to-same-points.ipynb`
        and in `Experiments/170_water-meter-kalman.py`
        Returns the the ROI as binaray image (or None if extracting fails) and
        an image that can be stored in Redis for debugging.
        """
        self._logger.debug("Projecting camera-image onto preselect-image")
        preselect_img = self._project_image(
            camera_img,
            self._preselect_img,
            self._preselect_kp,
            self._preselect_desc,
            DEFAULT_RANSAC_REPROJ_THRESHOLD,
        )
        if preselect_img is None:
            return None, camera_img
        self._logger.debug(
            "Projecting preselect-image onto reference-image (meter-dial-image)"
        )
        meter_dial_img = self._project_image(
            preselect_img, self._ref_img, self._ref_kp, self._ref_desc, 3.0
        )
        if meter_dial_img is None:
            return None, preselect_img

        # Cut out outer roi, resize to desired size.
        roi_x, roi_y, roi_w, roi_h = self._roi
        x2, y2 = roi_x + roi_w, roi_y + roi_h
        digits_img = meter_dial_img[roi_y : y2 + 1, roi_x : x2 + 1]
        # The following image-processing steps require a single-channel
        # (grayscale) image.
        if digits_img.ndim == 3:
            conversion_code = (
                cv2.COLOR_BGRA2GRAY if digits_img.shape[2] == 4 else cv2.COLOR_BGR2GRAY
            )
            digits_img = cv2.cvtColor(digits_img, conversion_code)
        new_size = (DIGITS_IMAGE_WIDTH, round(DIGITS_IMAGE_WIDTH / roi_w * roi_h))
        resized_digits_img = cv2.resize(digits_img, new_size)

        # Contrast normalization
        sigma = max(1.0, min(resized_digits_img.shape[:2]) * 0.02)
        blurred = cv2.GaussianBlur(resized_digits_img, (0, 0), sigma)
        blurred_min = np.min(blurred)
        blurred_max = np.max(blurred)
        normalized_float = (resized_digits_img.astype(np.float32) - blurred_min) / (
            blurred_max - blurred_min
        )
        normalized = np.clip(normalized_float * 255, 0, 255).astype(np.uint8)
        # CLAHE Histogram-Normalization on small Tiles
        clahe = cv2.createCLAHE(
            clipLimit=CLAHE_CLIP_LIMIT, tileGridSize=CLAHE_TILE_GRID_SIZE
        )
        contrast_enhanced = clahe.apply(normalized)

        # Skew-angle-estimation
        reversed = np.bitwise_not(contrast_enhanced)
        reversed_h, reversed_w = reversed.shape
        best_angle, best_score = 0.0, -1.0
        for angle in np.arange(
            -SKEW_ANGLE_RANGE, SKEW_ANGLE_RANGE + SKEW_ANGLE_STEP, SKEW_ANGLE_STEP
        ):
            M = cv2.getRotationMatrix2D((reversed_w / 2, reversed_h / 2), angle, 1.0)
            rot = cv2.warpAffine(
                reversed,
                M,
                (reversed_w, reversed_h),
                flags=cv2.INTER_LINEAR,
                borderValue=0,
            )
            # Biggest variance in pixel-row-sums means horizontally aligned digit-image
            score = rot.sum(axis=1).astype(np.float64).var()
            if score > best_score:
                best_score = score
                best_angle = angle

        # Rotate with this skew-angle
        enhanced_h, enhanced_w = contrast_enhanced.shape[:2]
        M = cv2.getRotationMatrix2D((enhanced_w / 2, enhanced_h / 2), best_angle, 1.0)
        border = 255 if contrast_enhanced.ndim == 2 else (255, 255, 255)
        rot = cv2.warpAffine(
            contrast_enhanced,
            M,
            (enhanced_w, enhanced_h),
            flags=cv2.INTER_CUBIC,
            borderValue=border,
        )
        angle_rad = math.radians(abs(best_angle))
        sin_a, cos_a = math.sin(angle_rad), math.cos(angle_rad)
        cw = enhanced_w * cos_a - enhanced_h * sin_a
        ch = enhanced_h * cos_a - enhanced_w * sin_a
        x0 = round((enhanced_w - cw) / 2)
        y0 = round((enhanced_h - ch) / 2)
        deskewed = rot[y0 : y0 + round(ch), x0 : x0 + round(cw)]

        # Binarization:
        # THRESH_BINARY_INV: pixels<=threshold become 255 (ink = dark digits),
        # pixels > threshold become 0 (background).
        deskewed_binary = cv2.adaptiveThreshold(
            deskewed,
            255,
            cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY_INV,
            ADAPTIVE_THRESH_BLOCK_SIZE,
            ADAPTIVE_THRESH_CONSTANT,
        )

        # Inner-ROI-Extraction using contours
        # 1. Find contours in binary image
        contours, _ = cv2.findContours(
            deskewed_binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        contours = [
            c for c in contours if cv2.contourArea(c) >= INNER_ROI_MIN_CONTOUR_AREA
        ]
        if not contours:
            self._logger.debug("Could not find Contours in extracted outer ROI.")
            return None, deskewed_binary

        visualization_img: np.ndarray = cv2.cvtColor(
            deskewed_binary, cv2.COLOR_GRAY2BGR
        )
        cv2.drawContours(visualization_img, contours, -1, (255, 0, 0), 2)

        # 2. Find convex hull around contours
        outer_hull = cv2.convexHull(np.vstack([c.reshape(-1, 2) for c in contours]))
        cv2.polylines(
            visualization_img,
            [outer_hull],
            isClosed=True,
            color=(0, 255, 0),
            thickness=2,
        )

        # 3. Bounding rectangle of outer hull
        inner_x, inner_y, inner_w, inner_h = cv2.boundingRect(outer_hull)
        cv2.rectangle(
            visualization_img,
            (inner_x, inner_y),
            (inner_x + inner_w, inner_y + inner_h),
            (0, 0, 255),
            2,
        )

        aspect_ratio = inner_w / inner_h
        extent = cv2.contourArea(outer_hull) / (
            inner_w * inner_h
        )  # rectangle-similarity of the hull
        ink_fraction = (deskewed_binary == 255).mean()
        binary_h, binary_w = deskewed_binary.shape

        if not (
            INNER_ROI_MIN_ASPECT_RATIO <= aspect_ratio <= INNER_ROI_MAX_ASPECT_RATIO
        ):
            self._logger.debug(
                f"Inner-Roi-Extraction: aspect ratio w/h = {aspect_ratio:.2f} "
                f"(expected {INNER_ROI_MIN_ASPECT_RATIO}..{INNER_ROI_MAX_ASPECT_RATIO})"
            )
            return None, visualization_img

        if extent < INNER_ROI_MIN_EXTENT:
            self._logger.debug(
                "Inner-Roi-Extraction: Ratio between convex-hull-area and "
                "convex-hull-bounding-rectangle too small: "
                f"extent = {extent:.2f} (expected >= {INNER_ROI_MIN_EXTENT})"
            )
            return None, visualization_img

        if not (
            inner_w >= INNER_ROI_MIN_WIDTH_PX
            and inner_w >= INNER_ROI_MIN_WIDTH_FRACTION * binary_w
        ):
            self._logger.debug(
                "Inner-Roi-Extraction: Width of inner ROI not plausible: "
                f"w = {inner_w}px ({inner_w / binary_w:.0%} of image width; expected >= "
                f"{INNER_ROI_MIN_WIDTH_PX}px and >= {INNER_ROI_MIN_WIDTH_FRACTION:.0%})"
            )
            return None, visualization_img

        if not (
            inner_h >= INNER_ROI_MIN_HEIGHT_PX
            and inner_h >= INNER_ROI_MIN_HEIGHT_FRACTION * binary_h
        ):
            self._logger.debug(
                "Inner-Roi-Extraction: Height of inner ROI not plausible: "
                f"h = {inner_h}px ({inner_h / binary_h:.0%} of image height; expected >= "
                f"{INNER_ROI_MIN_HEIGHT_PX}px and >= {INNER_ROI_MIN_HEIGHT_FRACTION:.0%})"
            )
            return None, visualization_img

        if not (
            INNER_ROI_MIN_INK_FRACTION <= ink_fraction <= INNER_ROI_MAX_INK_FRACTION
        ):
            self._logger.debug(
                "Inner-Roi-Extraction: Ink fraction not plausible: "
                f"ink = {ink_fraction:.1%} of all pixels (expected "
                f"{INNER_ROI_MIN_INK_FRACTION:.0%}..{INNER_ROI_MAX_INK_FRACTION:.0%})"
            )
            return None, visualization_img

        # Now cut inner ROI
        inner_ROI = deskewed_binary[
            inner_y : inner_y + inner_h, inner_x : inner_x + inner_w
        ]
        visualization_img = visualization_img[
            inner_y : inner_y + inner_h, inner_x : inner_x + inner_w
        ]

        # Scale to the height the digit-templates were created with, preserving
        # aspect ratio. INTER_AREA avoids aliasing when downscaling, INTER_CUBIC
        # is used when upscaling.
        if inner_h != INNER_ROI_TARGET_HEIGHT:
            scale = INNER_ROI_TARGET_HEIGHT / inner_h
            scaled_w = max(1, round(inner_w * scale))
            interpolation = cv2.INTER_AREA if scale < 1.0 else cv2.INTER_CUBIC
            inner_ROI = cv2.resize(
                inner_ROI,
                (scaled_w, INNER_ROI_TARGET_HEIGHT),
                interpolation=interpolation,
            )
            visualization_img = cv2.resize(
                visualization_img,
                (scaled_w, INNER_ROI_TARGET_HEIGHT),
                interpolation=interpolation,
            )
            # re-binarize: interpolation introduces gray values, threshold back to 0/255
            _, inner_ROI = cv2.threshold(inner_ROI, 127, 255, cv2.THRESH_BINARY)
        return inner_ROI, visualization_img

    def _load_digit_templates(self, templates_folder: Path) -> dict[int, np.ndarray]:
        """Load the digit templates 0-9 from templates_folder. Accepts
        template-<digit>.png (as written by
        Experiments/120_create-digit-templates.py) or <digit>.png. All
        templates must have the same size. Templates are loaded as grayscale
        and re-binarized at 127 on load."""
        templates: dict[int, np.ndarray] = {}
        for digit in range(10):
            path: Path | None = None
            for name in (f"{digit}.png", f"template-{digit}.png"):
                candidate = templates_folder / name
                if candidate.is_file():
                    path = candidate
                    break
            assert path is not None, (
                f"Template for digit {digit} not found in '{templates_folder}' "
                f"(expected {digit}.png or template-{digit}.png)"
            )
            img = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
            assert img is not None, f"Cannot open digit-template '{path}'"
            _, img = cv2.threshold(img, 127, 255, cv2.THRESH_BINARY)
            templates[digit] = img
        sizes = {t.shape for t in templates.values()}
        assert len(sizes) == 1, (
            "Digit-templates have different sizes ("
            + ", ".join(
                f"{d}: {t.shape[1]}x{t.shape[0]}" for d, t in sorted(templates.items())
            )
            + ") - all templates must have the same size"
        )
        return templates

    def _find_best_matches(self, binary_digits_roi: np.ndarray) -> list[DigitMatch]:
        """Greedy non-maximum-suppressed template matching (free recognition).

        Slides every digit template over the binary digits-ROI and repeatedly
        selects the globally best-scoring candidate, suppressing all
        overlapping candidates (of every digit) around it, until
        self._meter_digits_count matches are found or no valid candidates remain.
        Details: Experiments/130_water-meter-value-with-template-matching.py

        Returns the matches in selection order (best score first), NOT sorted
        by x. (x, y) is the top-left corner of the match in digits-ROI
        coordinates.
        """
        assert binary_digits_roi.ndim == 2, "Digits-ROI must be a grayscale image."
        img_h, img_w = binary_digits_roi.shape
        th, tw = self._template_height, self._template_width
        if img_h < th or img_w < tw:
            self._logger.debug(
                f"Digits-ROI ({img_w}x{img_h}) is smaller than the "
                f"templates ({tw}x{th})"
            )
            return []

        # One match-result matrix per digit; entry (y, x) = score of the
        # template placed with its top-left corner at (x, y).
        results: dict[int, np.ndarray] = {}
        for digit, tmpl in self._templates.items():
            results[digit] = cv2.matchTemplate(
                binary_digits_roi, tmpl, cv2.TM_CCOEFF_NORMED
            )

        # Exclude patches with too little / too much ink (a digit patch always
        # contains ink; this also avoids zero-variance patches in
        # TM_CCOEFF_NORMED). Patch ink sums are computed with the same
        # sliding-window geometry via TM_CCORR with an all-ones template.
        ink = (binary_digits_roi == 255).astype(np.float32)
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

        matches: list[DigitMatch] = []
        for _ in range(self._meter_digits_count):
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
            matches.append(DigitMatch(best_digit, best_score, best_x, best_y))

            # Suppress all candidates (of every digit) whose rectangle
            # overlaps the accepted rectangle too much (IoU > NMS_IOU_THRESHOLD).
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

    def _extract_value_from_roi(
        self, binary_digits_roi: np.ndarray, visualization_image: np.ndarray
    ) -> tuple[float, float, float]:
        """Extracts the water meter value from the given frame. Returns a tuple of:
        - extracted_value,
        - confidence for the extracted value in percent
        - y-offset between digits as percentage of digits-height

        Raw template matching (no plausibility- or Kalman-filter yet): the
        best self._meter_digits_count non-overlapping digit-template matches are
        selected greedily over the whole digits-ROI. The value is the matched
        digits joined in order of their x-position, the confidence is the
        worst (minimum) per-match confidence and the y-offset is the spread
        (max y - min y) of the match y-positions, relative to the
        digit-template height.

        If fewer than self._meter_digits_count digits could be matched, returns
        (0.0, -1.0, 100.0); the negative confidence marks the result as
        invalid.

        Bounding-Boxes for the found best matches are drawn onto the
        visualization.image."""

        assert binary_digits_roi.shape[:2] == visualization_image.shape[:2]

        matches = self._find_best_matches(binary_digits_roi)

        # Draw bounding-rectangles for found digit-matches onto the
        # visualization_image
        for match in matches:
            cv2.rectangle(
                visualization_image,
                (match.x, match.y),
                (match.x + self._template_width, match.y + self._template_height),
                (0, 0, 255),  # red (BGR)
                1,
            )

        if len(matches) < self._meter_digits_count:
            self._logger.debug(
                f"Could only match {len(matches)} of {self._meter_digits_count} digits"
            )
            return 0.0, -1.0, 100.0

        # Order matches by x-position -> digit order of the value
        ordered = sorted(matches, key=lambda m: m.x)
        digits_word = "".join(str(m.digit) for m in ordered)
        # Per-match confidence: TM_CCOEFF_NORMED score (-1..1) clipped to
        # [0, 1] and scaled to 0..100 percent.
        confidences = [float(np.clip(m.score, 0.0, 1.0) * 100.0) for m in ordered]
        confidence = min(confidences)
        y_spread_px = max(m.y for m in ordered) - min(m.y for m in ordered)
        y_offset_percent = y_spread_px / self._template_height * 100.0
        value = float(int(digits_word))
        self._logger.debug(
            f"Extracted value {value:.0f} from digits '{digits_word}': "
            f"confidence {confidence:.1f}%, y-offset {y_offset_percent:.1f}% "
            f"({y_spread_px}px)"
        )
        return value, confidence, y_offset_percent

    def extract_and_store_value(self):
        """Reads the latest frame from Redis, extracts the water meter value, and stores it back to Redis.
        This is only done, if the extracted value is accurate, plausible, and the frame was not already processed."""
        result = self._get_cam_frame_from_redis()
        if result is None:
            return
        frame_timestamp, camera_image = result

        # Has this frame already been processed? If so, skip extraction to avoid
        # duplicates. Marked as processed immediately, so that frames which
        # yield no storable value are not processed again either.
        if self._last_processed_frame_timestamp == frame_timestamp:
            self._logger.debug(
                f"Duplicate frame timestamp {frame_timestamp}. Skipping extraction."
            )
            return
        self._last_processed_frame_timestamp = frame_timestamp

        # Extract ROI with digits from the image
        binary_digits_roi, visualization_image = self._extract_roi_from_frame(
            camera_image
        )

        if binary_digits_roi is None:
            self._logger.debug("Could not extract digits-ROI from camera-image")
            return

        # Get Meter-Value as float from the digits-image
        # visualization_image gets bounding-rectabgles for matches.
        extracted_value, confidence, y_offset_percent = self._extract_value_from_roi(
            binary_digits_roi, visualization_image
        )

        # Store the digits-image as new "Camera"-Image, if desired.
        self._store_visualized_image_as_camimage_to_redis(
            frame_timestamp, visualization_image
        )

        # A negative confidence marks an unreadable ROI (fewer than
        # self._meter_digits_count digits could be matched); there is no usable
        # value to store
        proceed: bool = True
        if confidence < 0.0:
            self._logger.debug(
                f"Extracted value not stored: digits-ROI unreadable (not enough digits found: )"
                f"(confidence {confidence:.1f}%, y-offset {y_offset_percent:.1f}%)"
            )
            proceed = False

        if confidence < self._min_confidence:
            self._logger.debug(
                "Extracted value not stored: Confidence not good enough:"
                f"(confidence {confidence:.1f}% is smaller than {self._min_confidence:.1f}"
            )
            proceed = False

        if y_offset_percent > self._max_y_offset_percent:
            self._logger.debug(
                f"Extracted value not stored: y-offset of digits too large: "
                f"(y-offset is {y_offset_percent:.1f}% is greater than {self._max_y_offset_percent:.1f}%)"
            )
            proceed = False

        if not proceed:
            return

        # Kalman filter: bootstrap state machine, NIS plausibility gate and
        # smoothing. step() returns the filtered value, or None while
        # bootstrapping, on rejection, or on a state reset -- then nothing
        # is stored.
        value_to_store = extracted_value
        if self._kalman_filter is not None:
            measurement_time = datetime.fromisoformat( frame_timestamp)
            filtered_value = self._kalman_filter.step(
                measurement_time, extracted_value
            )
            if filtered_value is None:
                self._logger.debug(
                    f"Extracted value {extracted_value:.0f} not stored: Kalman "
                    f"filter state '{self._kalman_filter.state}' returned no "
                    f"value (bootstrap pending, NIS rejection, or reset)"
                )
                return
            value_to_store = filtered_value

        # store the new value in Redis and update the last stored value
        new_water_meter_value = RedisHash(frame_timestamp, value_to_store)
        self._last_meter_value = new_water_meter_value
        self._store_meter_value_to_redis(new_water_meter_value)

    def _detect_features(
        self, img: np.ndarray
    ) -> tuple[Sequence[cv2.KeyPoint], np.ndarray | None]:
        """Detect SIFT keypoints and descriptors in img. If the image has an
        alpha channel, it is used as a mask restricting the keypoint centers
        (not the surrounding descriptor region)."""
        # if alpha-channel is present: Use it as mask
        mask = img[:, :, 3] if img.ndim == 3 and img.shape[2] == 4 else None
        return self._feature_extractor.detectAndCompute(img, mask=mask)

    def _project_image(
        self,
        cur_img: np.ndarray,
        ref_img: np.ndarray,
        ref_kp: Sequence[cv2.KeyPoint],
        ref_desc: np.ndarray,
        ransac_reproj_threshold: float = DEFAULT_RANSAC_REPROJ_THRESHOLD,
    ) -> np.ndarray | None:
        """Compute the homography between the current image and a reference image
        whose SIFT features (ref_kp, ref_desc) were precomputed (cached at startup),
        warp the current image into the reference image's frame and return it.
        If the homography cannot be computed, returns None."""
        assert cur_img.ndim == 3 and cur_img.shape[2] in (3, 4), (
            "Current image must be a color image."
        )
        assert ref_img.ndim == 3 and ref_img.shape[2] in (3, 4), (
            "Reference image must be a color image."
        )

        # Find features (keypoints and their descriptors) in the current image;
        # the reference features are passed in (cached at startup).
        cur_kp, cur_desc = self._detect_features(cur_img)
        if cur_desc is None or len(cur_kp) < MIN_KEYPOINTS:
            self._logger.debug(
                f"Not enough keypoints detected in Current Camera Image: {len(cur_kp) if cur_kp else None}"
            )
            return None

        # Match features between the two images
        norm = cv2.NORM_L2 if ref_desc.dtype == np.float32 else cv2.NORM_HAMMING
        brute_force_mathcher = cv2.BFMatcher(norm, crossCheck=False)
        raw: Sequence[Sequence[cv2.DMatch]] = brute_force_mathcher.knnMatch(
            queryDescriptors=ref_desc, trainDescriptors=cur_desc, k=2
        )

        # Apply ratio test to filter good matches in 2 steps
        # first select canditates based on the ratio test.
        candidates = []
        for m, n in raw:
            if m.distance < MIN_MATCH_RATIO * n.distance:
                candidates.append(m)
        candidates.sort(key=lambda m: m.distance)

        # Filter out matches that share the same keypoint in either image to ensure distinct matches
        good_matches = []
        used_ref_points_indices = set()
        used_cur_points_indices = set()
        for match in candidates:
            if (
                match.queryIdx in used_ref_points_indices
                or match.trainIdx in used_cur_points_indices
            ):
                continue
            good_matches.append(match)
            used_ref_points_indices.add(match.queryIdx)
            used_cur_points_indices.add(match.trainIdx)
        if len(good_matches) < max(4, MIN_MATCHES):
            self._logger.debug(
                f"Not enough distinct good matches found: Just found {len(good_matches)}, need at least {MIN_MATCHES}"
            )
            return None

        # Compute homography matrix with detected good matches
        ref_pts = np.zeros((len(good_matches), 1, 2), dtype=np.float32)
        cur_pts = np.zeros((len(good_matches), 1, 2), dtype=np.float32)
        for i, match in enumerate(good_matches):
            ref_pts[i, 0] = ref_kp[match.queryIdx].pt
            cur_pts[i, 0] = cur_kp[match.trainIdx].pt

        H, inliers = cv2.findHomography(
            ref_pts, cur_pts, cv2.RANSAC, ransac_reproj_threshold
        )
        if H is None or H.shape != (3, 3):
            self._logger.debug("Homography could not be computed.")
            return None
        if inliers is None or np.count_nonzero(inliers) < max(4, MIN_MATCHES):
            self._logger.debug(
                f"Not enough inliers after RANSAC: Only found {np.count_nonzero(inliers)}, need at least {MIN_MATCHES}"
            )
            return None

        inverse_H = np.linalg.inv(H)

        ref_height, ref_width = ref_img.shape[:2]
        projected_image = cv2.warpPerspective(
            cur_img, inverse_H, (ref_width, ref_height)
        )

        return projected_image
