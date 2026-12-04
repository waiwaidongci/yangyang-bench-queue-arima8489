"""Place shared helper time in eligible, non-overlapping half-hour windows."""

from collections import Counter


def plan(records, capacity: int) -> dict:
    candidates = sorted(
        (row for row in records if not row["review"]),
        key=lambda row: (-row["buffered_wait_minutes"], row["window_index"], row["id"]),
    )
    taken, items = set(), []
    deferred = []
    for row in candidates:
        window = row["window_index"]
        if window in taken or len(items) >= capacity:
            deferred.append(row["id"])
            continue
        taken.add(window)
        items.append(row)
    return {
        "capacity_unit": "half_hour_roving_helper_slots", "items": items,
        "slots_by_bench": dict(sorted(Counter(row["bench"] for row in items).items())),
        "scheduled_helper_minutes": 30 * len(items),
        "unscheduled_windows": deferred,
        "review_before_booking_ids": sorted(row["id"] for row in records if row["review"]),
    }
