"""Unit test for the Kalman filter (src/water-meter/water_meter/kalman_filter.py).

Covers the bootstrap state machine and the NIS gate with synthetic
measurements (no camera, no Redis needed):
- bootstrap with 3 pairwise K(dt)-plausible readings (dv = 0 allowed)
- acceptance of plausible measurements in "tracking" (filtered value returned)
- rejection of gross misreads by the NIS gate (nothing returned)
- reset after max_rejections consecutive rejections (prior level kept)
- prior-level check refusing a wrong-level re-bootstrap
- gap reset (> max_gap_minutes) re-seeding the bootstrap window
- wrap-aware bootstrap across the meter wrap-around
- implausible bootstrap reading restarting the bootstrap window
- damping of a small misread inside the gate

Run with the project virtualenv from the repository root, e.g.:
    .venv/bin/python src/tests/045_test_kalman_filter.py
"""

import math
import sys
from datetime import datetime, timedelta
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parents[0]
WATER_METER_DIR = TESTS_DIR.parent / "water-meter"
sys.path.insert(0, str(WATER_METER_DIR))

from water_meter.kalman_filter import SECONDS_PER_DAY, KalmanFilter  # noqa: E402

T0 = datetime(2026, 1, 1, 12, 0, 0)


def mins(n: int) -> datetime:
    return T0 + timedelta(minutes=n)


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        status = "PASS" if cond else "FAIL"
        print(f"[{status}] {name} {detail}")
        if not cond:
            failures.append(name)

    # A: bootstrap with dv=0 allowed (3 identical readings)
    f = KalmanFilter(log_level=60)  # CRITICAL: silent
    r1 = f.step(mins(0), 1000.0)
    check("A1 first reading pending", r1 is None and f.state == "bootstrapping", f"state={f.state}")
    r2 = f.step(mins(1), 1000.0)
    check("A2 second reading pending", r2 is None and f.state == "bootstrapping", f"state={f.state}")
    r3 = f.step(mins(2), 1000.0)
    check("A3 third reading bootstraps (dv=0 allowed)", r3 == 1000.0 and f.state == "tracking", f"got {r3}")

    # B: tracking accept of a plausible reading
    r4 = f.step(mins(3), 1000.0)
    check("B1 plausible reading accepted", r4 is not None and f.state == "tracking", f"got {r4}")
    check("B2 filtered value near measurement", r4 is not None and abs(r4 - 1000.0) < 5.0, f"got {r4}")

    # C: gross misread rejected by the NIS gate
    r5 = f.step(mins(4), 2000.0)
    check("C1 gross misread rejected", r5 is None and f.state == "tracking")
    check("C2 rejection counted", f._rejections == 1, f"got {f._rejections}")

    # D: max_rejections consecutive rejections -> reset to uninitialized
    for i in range(5, 19):
        f.step(mins(i), 2000.0)
    check("D1 reset after max_rejections", f.state == "uninitialized", f"state={f.state}")
    check("D2 prior level kept", f._prior_level is not None)

    # E: prior check refuses wrong-level re-bootstrap (readings at 5000 vs prior ~1000)
    f2 = KalmanFilter(log_level=60)
    for i in range(3):
        f2.step(mins(i), 1000.0)
    f2.step(mins(3), 1000.0)  # accepted, prior = (mins(3), 1000)
    r = f2.step(mins(200), 5000.0)  # gap 197 min > 60 -> gap reset, seeds window
    check("E0 gap reset seeds new window", r is None and f2.state == "bootstrapping")
    r = f2.step(mins(201), 5000.0)  # pairwise ok, prior check: dv=4000 >> K -> refuse
    check(
        "E1 prior check refuses wrong level",
        r is None and f2.state == "bootstrapping" and f2._rejections >= 1,
        f"rejections={f2._rejections}",
    )
    r = f2.step(mins(202), 5000.0)
    check("E2 still refused", r is None and f2.state == "bootstrapping", f"rejections={f2._rejections}")

    # F: gap reset while tracking -> current reading starts new bootstrap window
    f3 = KalmanFilter(log_level=60)
    for i in range(3):
        f3.step(mins(i), 1000.0)
    f3.step(mins(3), 1000.0)
    r = f3.step(mins(200), 1010.0)  # gap 197 min > 60
    check("F1 gap reset returns None", r is None)
    check("F2 state bootstrapping with new seed", f3.state == "bootstrapping" and len(f3._bootstrap_window) == 1)
    f3.step(mins(201), 1010.0)
    r = f3.step(mins(202), 1010.0)
    check("F3 re-bootstrap completes", r == 1010.0 and f3.state == "tracking", f"got {r}")

    # G: wrap-aware bootstrap across 9999999 -> 0 (wrap = 10^7)
    f4 = KalmanFilter(log_level=60)
    f4.step(mins(0), 9999998.0)
    f4.step(mins(1), 9999999.0)
    r = f4.step(mins(2), 0.0)
    check("G1 wrap-aware bootstrap completes", r == 0.0 and f4.state == "tracking", f"got {r}, state={f4.state}")

    # H: implausible bootstrap reading restarts the window
    f5 = KalmanFilter(log_level=60)
    f5.step(mins(0), 1000.0)
    f5.step(mins(1), 1000.0)
    r = f5.step(mins(2), 5000.0)  # dv=4000 >> K(2min) -> implausible
    check("H1 implausible reading rejected", r is None and f5.state == "bootstrapping")
    check("H2 window restarted with new reading", f5._bootstrap_window == [(mins(2), 5000.0)] and f5._rejections == 1)
    f5.step(mins(3), 5000.0)
    r = f5.step(mins(4), 5000.0)
    check("H3 window re-completes at new level", r == 5000.0 and f5.state == "tracking", f"got {r}")

    # I: small misread inside the gate is accepted and damped
    f6 = KalmanFilter(log_level=60)
    for i in range(3):
        f6.step(mins(i), 1000.0)
    for i in range(3, 10):
        f6.step(mins(i), 1000.0)  # let covariance settle
    r = f6.step(mins(10), 1002.0)  # +2 counts misread (least-significant digit)
    check("I1 small misread accepted (inside gate)", r is not None, f"got {r}")
    check("I2 filtered value damped vs raw", r is not None and 1000.0 < r < 1002.0, f"filtered={r}")

    # J: rate converges toward zero for constant measurements (long period)
    f7 = KalmanFilter(log_level=60)
    period_s = 300
    for i in range(3):
        f7.step(T0 + timedelta(seconds=i * period_s), 843346.0)
    rates = []
    for i in range(3, 33):
        r = f7.step(T0 + timedelta(seconds=i * period_s), 843346.0)
        if r is not None:
            rates.append(f7._x[1] * SECONDS_PER_DAY)
    check("J1 constant measurements accepted in tracking", len(rates) == 30, f"accepted={len(rates)}")
    check(
        "J2 rate converges toward zero",
        rates and abs(rates[-1]) < abs(rates[0]) and abs(rates[-1]) < 50.0,
        f"rate first={rates[0]:.1f} last={rates[-1]:.1f} counts/day" if rates else "no accepts",
    )
    if f7._x is not None and f7._P is not None:
        value_sigma = math.sqrt(float(f7._P[0, 0]))
        rate_sigma = math.sqrt(float(f7._P[1, 1])) * SECONDS_PER_DAY
        print(
            f"[INFO] final state: value={f7._x[0]:.2f} +/- {value_sigma:.2f} counts, "
            f"rate={f7._x[1] * SECONDS_PER_DAY:.2f} +/- {rate_sigma:.2f} counts/day"
        )

    print()
    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
