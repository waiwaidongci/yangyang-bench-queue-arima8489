"""Synthetic waiting times with different dynamics at two practice benches."""

import numpy as np


def sample_rows():
    rng = np.random.default_rng(3207)
    rows = []
    for bench, (initial, phi) in {"copper": (22, .46), "tin": (15, -.36)}.items():
        level = np.log1p(initial)
        previous_error = difference = 0.0
        for window in range(90):
            innovation = float(rng.normal(0, .027 if bench == "copper" else .045))
            difference = phi * difference + innovation + .45 * previous_error
            previous_error = innovation
            level += difference
            measured = min(180, max(0, round(float(np.expm1(level)), 2)))
            observed = window < 78
            rows.append({
                "id": f"{bench}-{window + 1:03d}", "bench": bench, "window_index": window,
                "helper_available": int(window % 5 != 1),
                "wait_minutes": measured if observed else 0.0, "observed": int(observed),
            })
    return rows
