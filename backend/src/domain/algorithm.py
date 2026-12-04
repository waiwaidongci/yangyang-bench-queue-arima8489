"""Forecast practice-bench waiting time independently for each bench."""

from collections import defaultdict

import numpy as np
from scipy.optimize import least_squares

from src.domain.numeric import number


HOLDOUT_BLOCK = 4
HOLDOUT_FOLDS = 4
MAX_FORECAST_WINDOWS = 16


def grouped_periods(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["bench"]].append(row)
    if len(groups) > 12:
        raise ValueError("Run the model with no more than twelve independently logged benches.")
    for bench, series in sorted(groups.items()):
        ordered = sorted(series, key=lambda row: row["window_index"])
        positions = [row["window_index"] for row in ordered]
        if any(right != left + 1 for left, right in zip(positions, positions[1:])):
            raise ValueError(f"Bench {bench} must have exactly one record per consecutive window.")
        observed = [row for row in ordered if row["observed"]]
        future = [row for row in ordered if not row["observed"]]
        if len(observed) < 44 or (future and future[0]["window_index"] < observed[-1]["window_index"]):
            raise ValueError(f"Bench {bench} needs at least 44 observed windows before all future windows.")
        if len(future) > MAX_FORECAST_WINDOWS or any(row["wait_minutes"] for row in future):
            raise ValueError("Supply at most sixteen future windows per bench, with zero for wait_minutes.")
        yield bench, observed, future


def coefficients(parameters):
    """Map bounded partial autocorrelations to stationary AR coefficients."""
    autoregression = np.empty(0)
    for partial in np.tanh(parameters[:-1]):
        autoregression = np.append(autoregression - partial * autoregression[::-1], partial)
    return autoregression, np.tanh(parameters[-1])


def errors(deltas, parameters):
    phi, theta = coefficients(parameters)
    error = np.zeros_like(deltas)
    order = len(phi)
    for t in range(order, len(deltas)):
        prior = np.sum(phi * deltas[t - order:t][::-1])
        error[t] = deltas[t] - prior - theta * error[t - 1]
    return error


def forecast(actual, steps, order):
    log_minutes = np.log1p(actual)
    deltas = np.diff(log_minutes)
    if np.ptp(deltas) < 1e-9:
        transformed = log_minutes[-1] + deltas[-1] * np.arange(1, steps + 1)
        # A constant zero series and a perfectly smooth trend need no fitted ARMA innovations.
        return np.maximum(0, np.expm1(transformed))
    fit = least_squares(
        lambda v: errors(deltas, v)[order:],
        np.zeros(order + 1), bounds=(-2.0, 2.0), max_nfev=220,
    )
    if not fit.success:
        raise ValueError("ARIMA fitting did not converge for the source bench log.")
    phi, theta = coefficients(fit.x)
    latest_error = errors(deltas, fit.x)[-1]
    changes = list(deltas[-order:])
    level = log_minutes[-1]
    levels = []
    for step in range(steps):
        next_change = np.sum(phi * changes[::-1])
        if step == 0:
            next_change += theta * latest_error
        level += next_change
        changes = [*changes[1:], next_change]
        levels.append(level)
    return np.maximum(0, np.expm1(levels))


def evaluate(rows, params):
    all_errors, all_baselines = [], []
    details, records = {}, []
    for bench, observed, future in grouped_periods(rows):
        actual = np.asarray([row["wait_minutes"] for row in observed])
        width = HOLDOUT_BLOCK * HOLDOUT_FOLDS
        errors_for_bench = []
        for origin in range(len(actual) - width, len(actual), HOLDOUT_BLOCK):
            held = actual[origin:origin + HOLDOUT_BLOCK]
            estimate = forecast(actual[:origin], HOLDOUT_BLOCK, params.ar_order)
            errors_for_bench.extend(held - estimate)
            all_baselines.extend(np.abs(held - actual[origin - 1]))
        all_errors.extend(np.abs(errors_for_bench))
        margin = max(0, float(np.quantile(errors_for_bench, .8)))
        targets = future or observed[-HOLDOUT_BLOCK:]
        history = actual if future else actual[:-HOLDOUT_BLOCK]
        estimates = forecast(history, len(targets), params.ar_order)
        details[bench] = {"observed_windows": len(actual), "buffer_minutes": number(margin),
                          "release_source": "planned" if future else "held-out-replay"}
        for position, (row, expected) in enumerate(zip(targets, estimates), start=1):
            upper = expected + margin
            records.append({
                "id": row["id"], "bench": row["bench"], "window_index": row["window_index"],
                "wait_horizon_windows": position, "expected_wait_minutes": number(expected),
                "buffered_wait_minutes": number(upper), "helper_available": bool(row["helper_available"]),
                "review": bool(not row["helper_available"] or position > 12),
            })
    return {
        "metrics": {"rolling_wait_mae_minutes": number(np.mean(all_errors)),
                    "rolling_last_value_mae_minutes": number(np.mean(all_baselines))},
        "diagnostics": {"arima_order": [params.ar_order, 1, 1], "folds_per_bench": HOLDOUT_FOLDS,
                        "validation_windows_per_fold": HOLDOUT_BLOCK, "bench_coverage": details},
        "records": records,
    }
