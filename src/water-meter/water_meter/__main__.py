"""Read Image from the camera filming the water meter (from the
Redis-Database), extract the meter reading and store it into the
REDIS-Database."""

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .kalman_filter import KalmanFilter
from .redis_client import RedisClient
from .water_meter_value_extraction import WaterMeterValueExtraction


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Read meter value from camera image stored in Redis and write result to Redis."
    )
    parser.add_argument(
        "--period",
        type=float,
        default=20.0,
        help="Delay between read attempts in seconds. (Default: 20.0)",
    )
    parser.add_argument(
        "--redis-server",
        type=str,
        default="127.0.0.1",
        help="DNS-Name or IP of Redis-Server. (Default: '127.0.0.1')",
    )
    parser.add_argument(
        "--redis-port",
        type=int,
        default=6379,
        help="Port-Number of Redis-Server. (Default: 6379)",
    )
    parser.add_argument(
        "--redis-key-camera",
        type=str,
        default="cam",
        help="First part of Redis camera key, camera number will be appended with ':'. (Default: 'cam', whole key will be e.g. 'cam:0' for camera 0)",
    )
    parser.add_argument(
        "--camera-number",
        type=int,
        default=0,
        help="Global camera number. (Default: 0)",
    )
    parser.add_argument(
        "--store-camera-number",
        type=int,
        default=2,
        help="The extracted ROI with digits is stored as camera-image with this camer-number (Default: 2)",
    )
    parser.add_argument(
        "--redis-key-water-meter",
        type=str,
        default="water-meter",
        help="Redis key for water meter. (Default: 'water-meter')",
    )
    parser.add_argument(
        "--redis-hashkey-timestamp",
        type=str,
        default="timestamp",
        help="Hash(Dicctionary)Key for timestamps. (Default: 'timestamp')",
    )
    parser.add_argument(
        "--redis-hashkey-value",
        type=str,
        default="value",
        help="Hash(Dicctionary)Key for values. (Default: 'value')",
    )
    parser.add_argument(
        "--reference-image-jsonfile",
        type=str,
        default="./water_meter/reference_images.json",
        help="Filepath to json-File describing the Reference-Image (Filepath to image and ROI)",
    )
    parser.add_argument(
        "--meter-number-of-digits",
        type=int,
        default=6,
        help="Number of digits of the water meter digit row; the wrap-around "
        "value is 10^n (maximum meter value 10^n - 1). "
        "(Default: 6 -> wrap-around at 1000000, maximum value 999999)",
    )
    parser.add_argument(
        "--nominal-consume-per-day",
        type=float,
        default=200.0,
        metavar="counts/day",
        help="Approximate daily consumption (increase of the meter value), used "
        "by the Kalman filter for the bootstrap handshake bound and the "
        "initial rate uncertainty. (Default: 200.0)",
    )
    parser.add_argument(
        "--digit-templates-folder",
        type=Path,
        default=None,
        help="Folder with the digit-templates (one image per digit 0-9, named "
        "<digit>.png or template-<digit>.png). (Default: the 'digit-templates' "
        "folder inside the water_meter module)",
    )
    parser.add_argument(
        "--min-confidence",
        type=float,
        default=70.0,
        metavar="PERCENT",
        help="Minimum confidence (0-100) every template match must reach for "
        "the extracted value to be accepted. (Default: 70.0)",
    )
    parser.add_argument(
        "--max-y-offset",
        type=float,
        default=10.0,
        metavar="PERCENT",
        help="Maximum allowed spread (max y - min y) of the match y-positions, "
        "in percent of the digit-template height; a larger spread means "
        "rollers between valid positions. (Default: 10.0)",
    )
    parser.add_argument(
        "--log-level",
        type=str,
        default="INFO",
        help="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )
    args = parser.parse_args()
    if not 0.0 <= args.min_confidence <= 100.0:
        parser.error("--min-confidence must be between 0 and 100")
    if not 0.0 <= args.max_y_offset <= 100.0:
        parser.error("--max-y-offset must be between 0 and 100")
    if args.meter_number_of_digits < 1:
        parser.error("--meter-number-of-digits must be >= 1")
    if args.nominal_consume_per_day < 0.0:
        parser.error("--nominal-consume-per-day must be >= 0")
    return args


ARGS = parse_args()

# The wrap-around value follows from the number of meter digits: 10^digits.
WRAP_AROUND_VALUE: int = 10**ARGS.meter_number_of_digits

logging.basicConfig(
    stream=sys.stdout,
    level=ARGS.log_level.upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)

logger.info(
    f"Parameters for Water Meter Value Extraction: Period: {ARGS.period:.2f} seconds, "
    f"meter digits: {ARGS.meter_number_of_digits} (wrap-around value: {WRAP_AROUND_VALUE}), "
    f"nominal consumption: {ARGS.nominal_consume_per_day:.1f}/day"
)
logger.info(f"Redis-Server and -port: {ARGS.redis_server}:{ARGS.redis_port}")
logger.info(
    f"Water-Meter-Camera-Redis-Key: '{ARGS.redis_key_camera}:{ARGS.camera_number}' with hash keys '{ARGS.redis_hashkey_timestamp}' and '{ARGS.redis_hashkey_value}'"
)
logger.info(
    f"Water-Meter-Store-Camera-Redis-Key: '{ARGS.redis_key_camera}:{ARGS.store_camera_number}' with hash keys '{ARGS.redis_hashkey_timestamp}' and '{ARGS.redis_hashkey_value}'"
)
logger.info(
    f"Redis-Key for Water-Meter-Value: '{ARGS.redis_key_water_meter}' with hash keys '{ARGS.redis_hashkey_timestamp}' and '{ARGS.redis_hashkey_value}'"
)


async def connect_redis_forever(redis_client: RedisClient):
    """Connect to the Redis server and keep it connected. If the connection is lost, try to reconnect."""
    while True:
        redis_client.connect()
        await asyncio.sleep(5)


### Main Program
async def main():
    """Main function to read images from the camera and store them in Redis."""
    # Initialize Redis client
    redis_client = RedisClient(
        server=ARGS.redis_server,
        port=ARGS.redis_port,
        hashkey_timestamp=ARGS.redis_hashkey_timestamp,
        hashkey_value=ARGS.redis_hashkey_value,
        log_level=ARGS.log_level.upper(),
    )

    # Initialize the Kalman filter for plausibility-checking and smoothing
    # the extracted values
    kalman_filter = KalmanFilter(
        wrap_around_value=WRAP_AROUND_VALUE,
        nominal_consume_per_day=ARGS.nominal_consume_per_day,
        log_level=ARGS.log_level.upper(),
    )

    water_meter_value_extractor = WaterMeterValueExtraction(
        redis_client=redis_client,
        redis_key_cam=f"{ARGS.redis_key_camera}:{ARGS.camera_number}",
        redis_key_meter=ARGS.redis_key_water_meter,
        meter_digits_count=ARGS.meter_number_of_digits,
        ref_image_json_path=ARGS.reference_image_jsonfile,
        store_redis_key_cam=f"{ARGS.redis_key_camera}:{ARGS.store_camera_number}",
        digit_templates_folder=ARGS.digit_templates_folder,
        min_confidence=ARGS.min_confidence,
        max_y_offset_percent=ARGS.max_y_offset,
        kalman_filter=kalman_filter,
        log_level=ARGS.log_level.upper(),
    )

    asyncio.create_task(connect_redis_forever(redis_client))
    # Give the Redis client a moment to connect before starting the extraction loop
    await asyncio.sleep(1)

    try:
        while True:
            water_meter_value_extractor.extract_and_store_value()
            await asyncio.sleep(ARGS.period)

    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down...")
    finally:
        redis_client.disconnect()


asyncio.run(main())
