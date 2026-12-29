# Water-Meter-Observing process

One of the cameras films the water-meter, which meters the amount of water flowing from the reservoir to all consumers. The Water-Meter-Observing process (`water_meter` module) works in a loop:

1. Reads the latest camera-image (JPEG bytes) from the Redis RAM database (key `cam:<camera-number>`).
2. Extracts the ROI with the digits of the meter: SIFT feature-matching against a reference image, filtering to distinct matches, homography via RANSAC, perspective-warp of the camera image and cutting out the ROI defined in the reference-image JSON.
3. Stores the extracted digits-image as a new "camera-image" in Redis (key `cam:<store-camera-number>`), so it can be viewed like any other camera stream.
4. Extracts the meter-value from the digits-image by template matching (one binary template per digit 0-9, greedy non-maximum-suppressed matching over the whole digits-ROI).
5. Applies quality gates (minimum per-digit match confidence, maximum y-spread of the digit positions) and passes readable values to the Kalman filter (see below), which bootstraps itself, gates each measurement by plausibility (NIS) and smooths the value. Only the filtered value of an accepted measurement is stored in Redis (key `water-meter`) together with the frame timestamp; while bootstrapping, on rejection, or after a reset nothing is stored.

## Running

Run from this directory (`src/water-meter/`) with the project virtualenv active (or any Python with `opencv`, `numpy` and `redis` installed):

```bash
cd path/to/water-reservoir-monitoring/src/water-meter

python3 -m water_meter --redis-server=main-raspberry-pi --log-level=INFO
```

The current working directory must be `src/water-meter/`, because the reference-image JSON (`--reference-image-jsonfile`, default `./water_meter/reference_images.json`) and the reference-image path inside it (`./water_meter/water-meter-dial-image.jpg`) are relative to it.

All options can be listed with `python3 -m water_meter --help`.

## Most important command-line arguments

| Argument | Default | Meaning |
|---|---|---|
| `--redis-server` | `127.0.0.1` | DNS name or IP of the Redis server |
| `--redis-port` | `6379` | Port of the Redis server |
| `--period` | `20.0` | Delay between read attempts in seconds |
| `--redis-key-camera` | `cam` | First part of the input camera key; the full key is `<redis-key-camera>:<camera-number>` (e.g. `cam:0`) |
| `--camera-number` | `0` | Camera number of the water-meter camera |
| `--store-camera-number` | `2` | Camera number under which the extracted digits-image is stored (e.g. `cam:2`) |
| `--redis-key-water-meter` | `water-meter` | Redis key under which the extracted meter-value is stored |
| `--redis-hashkey-timestamp` | `timestamp` | Hash field for the timestamp (used for all keys) |
| `--redis-hashkey-value` | `value` | Hash field for the value (JPEG bytes for camera keys, float for the meter key) |
| `--reference-image-jsonfile` | `./water_meter/reference_images.json` | JSON file describing the reference image (see below) |
| `--meter-number-of-digits` | `6` | Number of digits of the meter digit row; the wrap-around value is 10^n (max value 10^n - 1) |
| `--nominal-consume-per-day` | `200.0` | Approximate daily consumption in counts/day, used by the Kalman filter for the bootstrap bound and the initial rate uncertainty |
| `--digit-templates-folder` | module `digit-templates/` | Folder with the digit-templates (one image per digit 0-9, named `<digit>.png` or `template-<digit>.png`) |
| `--min-confidence` | `65.0` | Minimum confidence (0-100) every template match must reach for the extracted value to be accepted |
| `--max-y-offset` | `15.0` | Maximum allowed spread (max y - min y) of the match y-positions, in percent of the digit-template height |
| `--log-level` | `INFO` | Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL) |

## Kalman filter (plausibility check and smoothing)

Readable values are passed to a constant-velocity Kalman filter (`water_meter/kalman_filter.py`, state `x = [value, rate]` in counts and counts/s; the rate does a random walk). The filter runs a bootstrap state machine:

- **uninitialized**: the first readable value starts the bootstrap window.
- **bootstrapping**: a new reading joins the window when its wrap-aware increase since every window reading (and since the prior level of a previous filter run, if any) is plausible: `0 <= dv <= K(dt)` with `K(dt) = ceil(nominal_consume_per_day * dt_days * handshake_safety) + handshake_margin` (`dv = 0` allowed, so a steady meter bootstraps fine). After `bootstrap_readings` (default 3) consecutive plausible readings the filter is initialized (value = latest reading, rate = nominal consumption with large initial uncertainty). An implausible reading restarts the window with that reading and counts as a rejection.
- **tracking**: each measurement is gated by its normalized innovation squared (`NIS <= gate_sigma^2`, default 3.0² ≈ 99.7%). Accepted measurements update the filter and their filtered value is stored; rejected measurements are not stored and count as rejections. A single gross misread thus costs nothing; small misreads inside the gate are damped by the Kalman gain.

After `max_rejections` (default 15) consecutive rejections, or a gap since the last accepted value > `max_gap_minutes` (default 60 min), the state resets to `uninitialized` and the bootstrap restarts. The last accepted level is kept as prior level for the next bootstrap (a pending-mode reset forgets it as escape hatch against permanent lock-in). The meter wrap-around is handled wrap-aware during bootstrap; in tracking, post-wrap values are rejected until the reset re-seeds with the small values.

Only `--meter-number-of-digits` (wrap-around = 10^digits) and `--nominal-consume-per-day` are exposed as command-line arguments; the remaining filter parameters use the defaults in `kalman_filter.py` (`handshake_safety=5.0`, `handshake_margin=1.0`, `measurement_sigma=2.0` counts, `rate_drift_per_day=1000.0`, `gate_sigma=3.0`, `max_rejections=15`, `max_gap_minutes=60.0`, `bootstrap_readings=3`).

All values are in **counts** (on this meter 1 count = 1 m³, but the module is kept unit-agnostic).

## Redis data layout

Each key is a Redis hash with two fields (`timestamp`, `value` by default):

- `cam:0` — input: latest camera-image of the water-meter as JPEG bytes (written by the camera process)
- `cam:2` — output: extracted digits-ROI as JPEG bytes (written by this module)
- `water-meter` — output: Kalman-filtered meter-value as float (only accepted measurements are stored; gaps during bootstrap, rejection or reset are expected)

## Reference image

`water_meter/reference_images.json` describes the reference images used for feature matching:

```json
{
    "preselect_image_filepath" : "./water_meter/preselect-image.jpg",
    "reference_image_filepath" : "./water_meter/water-meter-dial-image.jpg",
    "roi" : [120, 159, 471, 131]
}
```

- `preselect_image_filepath`: path to the preselect image (relative to the working directory). This image is used to preselect the region of interest before feature matching.
- `reference_image_filepath`: path to the reference image (relative to the working directory). If the image has an alpha channel (4 channels, e.g. PNG), the alpha channel is thresholded and used as feature-search mask.
- `roi`: `[x, y, width, height]` of the digits region in the reference image.

### Note on preselect and reference images

These images should be taken with a good camera (mobile phone). The preselect images shows the whole water-meter with the surrounding scres, which are good features for the SIFT feature-matching. The reference image shows only the dial with the digits, which is the region of interest (ROI) to be extracted from the camera images.

Both images were extracted from a single image, taken with a mobile phone camrea, under good lightnig conditions from the side (The LED strips for lighting were in the same position as in the final arrangement). No shadows or reflections must be present in the final lighting conditions in the dial-region.

The image was then processed with GIMP to extract the two reference-images.

Not stable regions in both images are masked out (digits region, since the digits change over time and the needles). To prevent SIFT from finding cornsers (as keypoints) on the borders of the masked out regions, the masked out regions are dilated by a few pixels: in GIMP a value of 30 was used when blurring borders of the rectangle- and lasso-selection. 

Both images were then resized to a width of **800 pixels**, because SIFT uses too much memory otherwise (On first tests with the original images, the water_meter-process died with a linux-kernel-OOM / Out of Memory error).

The ROI with the digits (top left corner x, y, width, height) was measured in GIMP with the rectangle selection tool and is stored in the reference-images JSON. The ROI is used to cut out the digits from the warped camera image.

This ROI is a bit bigger than the digits: On a first intent only the box containing the digits was used, but this was not stable enough: Sometimes the digits were not fully contained in the ROI, so the extracted digits-image was incomplete and the OCR failed. The ROI was then enlarged on all sides, so that the digits are always fully contained in the ROI.


## systemd service

`water-reservoir-water-meter.service` starts the process automatically on system startup. Adjust `WorkingDirectory` and the arguments in `ExecStart` to your setup (note: the shipped example still contains arguments like `--rois` that this module does not accept — remove them).

## Tests

- `src/tests/045_test_kalman_filter.py` — unit test of the Kalman filter state machine (bootstrap, NIS gate, resets, wrap-around, rate convergence) with synthetic measurements; no Redis or camera needed:

  ```bash
  .venv/bin/python src/tests/045_test_kalman_filter.py
  ```

- `src/tests/040_test_water_meter_module.py` — integration test of the whole chain: starts its own redis-server on localhost (via `010_start_test-redis-server.sh` with the `no-dummy` flag, so the script's dummy data does not pollute the observations), stores a noisy water-meter photo as `cam:0`, starts the module as a subprocess, displays the resulting `cam:2` digits-image, prints the `water-meter` values from Redis, verifies from the module log that the Kalman filter reached `tracking`, and prints the logged filter states (filtered value and rate with their 1-sigma uncertainties). The default duration (180 s) is chosen so the 3-reading bootstrap completes and several measurements are accepted:

  ```bash
  cd path/to/water-reservoir-monitoring
  .venv/bin/python src/tests/040_test_water_meter_module.py
  ```

## Experiments

The `Experiments/` folder contains the Jupyter notebooks (`010_`–`050_`, `180_`) and scripts (`100_`–`170_`) used to develop the feature-matching / ROI-extraction pipeline, the template-matching OCR (`130_`) and the Kalman filter (`170_`), plus `200_Experiments-for-lightning` with photos for lighting experiments.
