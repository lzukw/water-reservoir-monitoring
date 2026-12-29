"""Constant-velocity Kalman filter with bootstrap state machine for the
water-meter value.

Based on the experiments in Experiments/170_water-meter-kalman.py.
"""

import logging
import math
from datetime import datetime
from typing import Literal

import numpy as np

__all__ = [
    "KalmanFilter",
    "KalmanFilterState",
]

SECONDS_PER_DAY: float = 86400.0

DEFAULT_METER_WRAP_AROUND = 10000000.0

# Default parameters for the KalmanFilter, taken from the experiments in
# Experiments/170_water-meter-kalman.py.
DEFAULT_KALMAN_NOMINAL_CONSUME_PER_DAY: float = 200.0  # counts/day
DEFAULT_KALMAN_HANDSHAKE_SAFETY: float = 5.0  # multiplier on rate*dt
DEFAULT_KALMAN_HANDSHAKE_MARGIN: float = 1.0  # additive counts
DEFAULT_KALMAN_MEASUREMENT_SIGMA: float = 2.0  # 1-sigma measurement noise, counts
DEFAULT_KALMAN_RATE_DRIFT_PER_DAY: float = 1000.0  # counts/day per day
DEFAULT_KALMAN_GATE_SIGMA: float = 3.0  # NIS <= gate_sigma^2 (~99.7%)
DEFAULT_KALMAN_MAX_REJECTIONS: int = 15
DEFAULT_KALMAN_MAX_GAP_MINUTES: float = 60.0  # 0 disables the gap reset
DEFAULT_KALMAN_BOOTSTRAP_READINGS: int = 3  # plausible readings to bootstrap

KalmanFilterState = Literal["uninitialized", "bootstrapping", "tracking"]


class KalmanFilter:
    """Constant-velocity Kalman filter for the water-meter value, including
    the bootstrap state machine (see Experiments/170_water-meter-kalman.py).

    Filter state x = [value (counts), rate (counts/s)]: the value integrates
    the rate, the rate does a random walk. A measurement (extracted meter
    value) is gated by its normalized innovation squared (NIS); only
    measurements inside the gate update the filter, a single gross misread
    thus costs nothing.

    States:
    - "uninitialized": no filter and no collected readings. The first
      readable measurement starts the bootstrap window.
    - "bootstrapping": readings are collected in a window. A new reading
      joins the window when its wrap-aware increase since every window
      reading (and since the prior level, if any) is plausible
      (0 <= dv <= K(dt), dv = 0 allowed). At bootstrap_readings (default
      3) consecutive plausible readings the filter is initialized. An
      implausible reading restarts the window with that reading and counts
      as a rejection; max_rejections consecutive failures reset to
      "uninitialized" and forget the prior level (escape hatch against
      permanent lock-in).
    - "tracking": the filter gates each measurement by NIS and updates on
      acceptance. After max_rejections consecutive rejections (or a gap
      since the last accepted value > max_gap_minutes) the state is cleared
      back to "uninitialized"; the last accepted level is kept as prior
      level for the next bootstrap."""

    def __init__(
        self,
        wrap_around_value: float = DEFAULT_METER_WRAP_AROUND,
        nominal_consume_per_day: float = DEFAULT_KALMAN_NOMINAL_CONSUME_PER_DAY,
        handshake_safety: float = DEFAULT_KALMAN_HANDSHAKE_SAFETY,
        handshake_margin: float = DEFAULT_KALMAN_HANDSHAKE_MARGIN,
        measurement_sigma: float = DEFAULT_KALMAN_MEASUREMENT_SIGMA,
        rate_drift_per_day: float = DEFAULT_KALMAN_RATE_DRIFT_PER_DAY,
        gate_sigma: float = DEFAULT_KALMAN_GATE_SIGMA,
        max_rejections: int = DEFAULT_KALMAN_MAX_REJECTIONS,
        max_gap_minutes: float = DEFAULT_KALMAN_MAX_GAP_MINUTES,
        bootstrap_readings: int = DEFAULT_KALMAN_BOOTSTRAP_READINGS,
        log_level: int = logging.INFO,
    ):
        """Initialize the filter in the "uninitialized" state.

        Parameters:
        - wrap_around_value: value at which the meter digit row wraps around
          to 0 (10 ^ number-of-digits, e.g. 10^6 for a 6-digit meter).
        - nominal_consume_per_day: expected average daily consumption
          (increase of the meter value) in counts/day.
        - handshake_safety: multiplier on nominal_consume_per_day * dt in the
          handshake bound K(dt) = ceil(rate * dt_days * safety) + margin;
          how much faster than nominal the meter may run and still confirm
          a bootstrap seed.
        - handshake_margin: additive margin (counts) on the handshake bound,
          so K(dt) >= 1 even for very small dt.
        - measurement_sigma: 1-sigma noise of a single extracted meter value
          in counts (R = sigma^2). Also floors the acceptance gate at
          +/- gate_sigma * sigma.
        - rate_drift_per_day: 1-sigma random-walk drift of the daily rate
          per day (counts/day per day); controls how fast the prediction
          uncertainty grows between updates. Larger values track consumption
          bursts faster, but widen the acceptance gate faster too.
        - gate_sigma: acceptance threshold; a measurement is accepted when
          its normalized innovation squared satisfies
          NIS <= gate_sigma^2 (3.0 -> ~99.7% for a correct model).
        - max_rejections: consecutive rejected measurements (or failed
          bootstrap confirmations) after which the state is cleared and the
          bootstrap restarts.
        - max_gap_minutes: gap since the last accepted value after which the
          state is cleared (only while "tracking"); 0 disables the gap reset.
          After a gap reset the current reading starts a new bootstrap
          window.
        - bootstrap_readings: number of consecutive pairwise K(dt)-plausible
          readings (dv = 0 allowed) required before the filter is
          initialized and the state changes to "tracking".
        - log_level: logging level for this instance's logger."""
        self._logger: logging.Logger = logging.getLogger(f"{__name__}.KalmanFilter")
        self._logger.setLevel(log_level)

        assert wrap_around_value >= 0.0, (
            f"wrap_around_value must be >= 0, got {wrap_around_value}"
        )
        assert nominal_consume_per_day >= 0.0, (
            f"nominal_consume_per_day must be >= 0, got {nominal_consume_per_day}"
        )
        assert handshake_safety >= 0.0, (
            f"handshake_safety must be >= 0, got {handshake_safety}"
        )
        assert handshake_margin >= 0.0, (
            f"handshake_margin must be >= 0, got {handshake_margin}"
        )
        assert measurement_sigma > 0.0, (
            f"measurement_sigma must be > 0, got {measurement_sigma}"
        )
        assert rate_drift_per_day >= 0.0, (
            f"rate_drift_per_day must be >= 0, got {rate_drift_per_day}"
        )
        assert gate_sigma > 0.0, f"gate_sigma must be > 0, got {gate_sigma}"
        assert max_rejections >= 1, f"max_rejections must be >= 1, got {max_rejections}"
        assert max_gap_minutes >= 0.0, (
            f"max_gap_minutes must be >= 0, got {max_gap_minutes}"
        )
        assert bootstrap_readings >= 2, (
            f"bootstrap_readings must be >= 2, got {bootstrap_readings}"
        )

        self._wrap_around_value: float = wrap_around_value
        self._nominal_consume_per_day: float = nominal_consume_per_day
        self._handshake_safety: float = handshake_safety
        self._handshake_margin: float = handshake_margin
        self._max_rejections: int = max_rejections
        self._max_gap_minutes: float = max_gap_minutes
        self._bootstrap_readings: int = bootstrap_readings

        # Kalman filter constants derived from the parameters above.
        self._measurement_var: float = measurement_sigma**2  # R
        # Random walk on the rate: the variance of the daily rate grows with
        # rate_drift_per_day^2 per day -> q in (counts/s)^2 per second.
        self._q: float = (rate_drift_per_day / SECONDS_PER_DAY) ** 2 / SECONDS_PER_DAY
        # Acceptance threshold: a measurement is accepted when
        # NIS <= gate_sigma^2.
        self._gate_threshold: float = gate_sigma**2
        # Initial rate uncertainty when the filter is bootstrapped: 100% of
        # the nominal consumption.
        self._p11_init: float = (
            max(nominal_consume_per_day, 1.0) / SECONDS_PER_DAY
        ) ** 2

        # State machine.
        self._state: KalmanFilterState = "uninitialized"
        # Filter state x = [value (counts), rate (counts/s)] and its
        # covariance P as numpy arrays; None while no filter exists.
        self._x: np.ndarray | None = None
        self._P: np.ndarray | None = None
        self._t: datetime | None = None  # timestamp of the last filter step
        # Readings collected while bootstrapping: (timestamp, value) pairs.
        # A new reading is appended when it is pairwise K(dt)-plausible
        # against all readings in the window (and against the prior level);
        # at self._bootstrap_readings readings the filter is initialized.
        self._bootstrap_window: list[tuple[datetime, float]] = []
        # Last accepted value of the previous filter run; used by the prior
        # check during bootstrapping, forgotten by a pending-mode reset.
        # Updated on every accepted measurement while tracking.
        self._prior_level: tuple[datetime, float] | None = None
        # Last accepted measurement (timestamp, value) of the current run;
        # used for the gap check while tracking.
        self._last_accepted: tuple[datetime, float] | None = None
        # Consecutive rejections / failed bootstrap confirmations.
        self._rejections: int = 0

    @property
    def state(self) -> KalmanFilterState:
        """Return the current state of the filter state machine."""
        return self._state

    def step(self, timestamp: datetime, value: float) -> float | None:
        """Process a new readable measurement and advance the state machine.

        Returns the filtered meter value if the measurement was accepted
        (including the confirming reading that completes the bootstrap), or
        None while the bootstrap is still pending, when the measurement is
        rejected by the NIS gate, or when it caused a state reset. In all
        None cases nothing should be stored.

        - "uninitialized": the first readable measurement starts the
          bootstrap window, returns None.
        - "bootstrapping": a new reading is appended to the window when it
          is pairwise K(dt)-plausible (wrap-aware, 0 <= dv <= K(dt), dv = 0
          allowed) against every reading in the window and against the
          prior level (if any). At self._bootstrap_readings consecutive
          plausible readings the filter is initialized and the reading is
          returned. An implausible reading restarts the window with that
          reading and counts as a rejection; max_rejections consecutive
          failures reset to "uninitialized", forget the prior level, and
          re-seed the window with the current reading.
        - "tracking": the measurement is gated by NIS <= gate_sigma^2.
          Accepted: Kalman update, filtered value returned. Rejected: no
          update, rejection counted; max_rejections consecutive rejections
          reset to "uninitialized". A gap since the last accepted value >
          max_gap_minutes also resets; the current reading then starts a
          new bootstrap window. The prior level is kept on tracking
          resets."""
        t = timestamp
        z = float(value)

        if self._state == "tracking":
            assert self._x is not None and self._P is not None and self._t is not None

            # Gap since the last accepted value -> reset (only while
            # tracking). The current reading starts a new bootstrap window;
            # the prior level is kept for the prior check.
            if self._max_gap_minutes > 0 and self._last_accepted is not None:
                gap_s = (t - self._last_accepted[0]).total_seconds()
                if gap_s > self._max_gap_minutes * 60.0:
                    self._logger.info(
                        f"Gap of {gap_s / 60.0:.0f} min since the last accepted "
                        f"value > {self._max_gap_minutes} min: resetting to "
                        f"uninitialized"
                    )
                    self._reset(forget_prior=False)
                    self._state = "bootstrapping"
                    self._bootstrap_window = [(t, z)]
                    return None

            dt = max(0.0, (t - self._t).total_seconds())
            self._predict(dt)
            self._t = t
            nis = self._nis(z)
            if nis <= self._gate_threshold:
                self._update(z)
                self._rejections = 0
                self._last_accepted = (t, z)
                self._prior_level = (t, z)
                assert self._x is not None
                self._log_filter_state(
                    f"Accepted measurement {z:.0f} (NIS={nis:.2f})"
                )
                return float(self._x[0])

            self._rejections += 1
            self._logger.debug(
                f"Rejected measurement {z:.0f} (NIS={nis:.2f} > "
                f"{self._gate_threshold:.2f}), rejections={self._rejections}"
            )
            if self._rejections >= self._max_rejections:
                self._logger.info(
                    f"{self._rejections} consecutive rejections: resetting to "
                    f"uninitialized"
                )
                self._reset(forget_prior=False)
            return None

        if self._state == "uninitialized":
            # First readable measurement starts the bootstrap window.
            self._state = "bootstrapping"
            self._bootstrap_window = [(t, z)]
            self._rejections = 0
            self._logger.debug(f"Bootstrap started with seed {z:.0f}")
            return None

        # "bootstrapping": the new reading must be pairwise K(dt)-plausible
        # against every reading in the window (wrap-aware, dv = 0 allowed)
        # and against the prior level of the previous filter run (if any).
        plausible = all(
            self._is_plausible_increase(z, t, v, tv) for tv, v in self._bootstrap_window
        )
        if plausible and self._prior_level is not None:
            prior_t, prior_v = self._prior_level
            plausible = self._is_plausible_increase(z, t, prior_v, prior_t)

        if plausible:
            self._bootstrap_window.append((t, z))
            if len(self._bootstrap_window) < self._bootstrap_readings:
                self._logger.debug(
                    f"Bootstrap reading {len(self._bootstrap_window)}/"
                    f"{self._bootstrap_readings}: {z:.0f}"
                )
                return None
            # Bootstrap complete: initialize the filter with the nominal
            # rate and its large initial uncertainty.
            self._x = np.array([z, self._nominal_consume_per_day / SECONDS_PER_DAY])
            self._P = np.array([[self._measurement_var, 0.0], [0.0, self._p11_init]])
            self._t = t
            self._state = "tracking"
            self._bootstrap_window = []
            self._rejections = 0
            self._last_accepted = (t, z)
            self._prior_level = (t, z)
            self._logger.info(
                f"Bootstrap complete after {self._bootstrap_readings} plausible "
                f"readings: filter initialized at {z:.0f} counts"
            )
            self._log_filter_state("Filter initialized")
            return z

        # Implausible reading: restart the window with this reading and
        # count a rejection. After max_rejections consecutive failures the
        # prior level is forgotten (escape hatch against permanent lock-in)
        # and the current reading re-seeds the bootstrap.
        self._bootstrap_window = [(t, z)]
        self._rejections += 1
        self._logger.debug(
            f"Implausible bootstrap reading {z:.0f}, rejections={self._rejections}"
        )
        if self._rejections >= self._max_rejections:
            self._logger.info(
                f"{self._rejections} consecutive failed bootstrap confirmations: "
                f"resetting and forgetting the prior level"
            )
            self._reset(forget_prior=True)
            self._state = "bootstrapping"
            self._bootstrap_window = [(t, z)]
        return None

    def _reset(self, forget_prior: bool) -> None:
        """Clear the filter and bootstrap state back to "uninitialized"."""
        self._state = "uninitialized"
        self._x = None
        self._P = None
        self._t = None
        self._bootstrap_window = []
        self._last_accepted = None
        self._rejections = 0
        if forget_prior:
            self._prior_level = None

    def _log_filter_state(self, message: str) -> None:
        """Debug-log the current filter state: filtered value and rate with
        their 1-sigma uncertainties (rate converted to counts/day)."""
        if self._x is None or self._P is None:
            return
        value_sigma = math.sqrt(max(float(self._P[0, 0]), 0.0))
        rate_per_day = float(self._x[1]) * SECONDS_PER_DAY
        rate_sigma_per_day = (
            math.sqrt(max(float(self._P[1, 1]), 0.0)) * SECONDS_PER_DAY
        )
        self._logger.debug(
            f"{message}: value={float(self._x[0]):.2f} +/- {value_sigma:.2f} counts, "
            f"rate={rate_per_day:.2f} +/- {rate_sigma_per_day:.2f} counts/day"
        )

    def _handshake_bound(self, dt_seconds: float) -> float:
        """Upper bound K(dt) of the plausible value increase over dt_seconds:
        ceil(nominal_rate * dt_days * safety) + margin, at least 1 count."""
        dt_days = max(0.0, dt_seconds) / SECONDS_PER_DAY
        return max(
            1.0,
            math.ceil(self._nominal_consume_per_day * dt_days * self._handshake_safety)
            + self._handshake_margin,
        )

    def _wrap_diff(self, z: float, v: float) -> float:
        """Wrap-aware difference z - v (in [0, wrap_around) if wrapping is
        enabled, raw difference otherwise)."""
        if self._wrap_around_value > 0.0:
            return (z - v) % self._wrap_around_value
        return z - v

    def _is_plausible_increase(
        self, z: float, t: datetime, v: float, tv: datetime
    ) -> bool:
        """True when the wrap-aware increase from (tv, v) to (t, z) satisfies
        0 <= dv <= K(dt)."""
        dv = self._wrap_diff(z, v)
        dt = (t - tv).total_seconds()
        return 0.0 <= dv <= self._handshake_bound(dt)

    def _predict(self, dt: float) -> None:
        """Prediction step: advance the state by dt seconds (constant
        velocity, random walk on the rate)."""
        assert self._x is not None and self._P is not None
        F = np.array([[1.0, dt], [0.0, 1.0]])
        q = self._q
        # Wiener Model for Process noise
        Q = q * np.array([[dt**3 / 3.0, dt**2 / 2.0], [dt**2 / 2.0, dt]])
        self._x = F @ self._x
        self._P = F @ self._P @ F.T + Q

    def _nis(self, z: float) -> float:
        """Normalized innovation squared of measurement z:
        (z - predicted)^2 / (P00 + R)."""
        assert self._x is not None and self._P is not None
        s = self._P[0, 0] + self._measurement_var
        y = z - self._x[0]
        return float(y * y / s)

    def _update(self, z: float) -> None:
        """Kalman measurement update with measurement z."""
        assert self._x is not None and self._P is not None
        s = self._P[0, 0] + self._measurement_var
        K = self._P[:, 0] / s
        y = z - self._x[0]
        self._x = self._x + K * y
        self._P = self._P - np.outer(K, self._P[0, :])
