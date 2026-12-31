"""Distribution of one value over the selected frames, for `select … from (…)` in the Selector."""
import math

import numpy as np

MAX_BINS = 50


def _index(values, width):
    return np.floor(np.asarray(values) / width + 1e-9).astype(np.int64)      # 0.3 / 0.1 is a bit under 3


def _short(x) -> float:
    return float(f"{float(x):.6g}")


def histogram(values) -> dict:
    """Round-numbered bins and summary statistics. Frames without a value only count as
    `missing`. A few far outliers would squeeze all others into one bar: `below` and `above`
    count those outside the bins."""
    values = np.asarray(values, dtype=float)
    v = values[np.isfinite(values)]
    out = {"count": int(v.size), "missing": int(values.size - v.size)}
    if not v.size:
        return out
    q1, median, q3 = np.percentile(v, [25, 50, 75])
    out |= {"median": _short(median), "mad": _short(np.median(np.abs(v - median))), "mean": _short(v.mean()),
            "std": _short(v.std()), "min": _short(v.min()), "max": _short(v.max())}

    lo, hi, iqr = v.min(), v.max(), q3 - q1
    if iqr > 0:
        inner = v[(v >= q1 - 4 * iqr) & (v <= q3 + 4 * iqr)]
        if hi - lo > 1.5 * (inner.max() - inner.min()):
            lo, hi = inner.min(), inner.max()
    if hi == lo:                                                  # one bar would say less than the number does
        return out

    # Freedman-Diaconis width within limits, rounded up to 1, 2 or 5 times a power of ten
    width = min(max(2 * iqr / v.size ** (1 / 3), (hi - lo) / MAX_BINS), (hi - lo) / 12)
    power = 10.0 ** math.floor(math.log10(width))
    width = next(m * power for m in (1, 2, 5, 10) if m * power >= width * (1 - 1e-9))
    if width < 1 and np.all(v == np.round(v)):
        width = 1.0
    decimals = max(0, -math.floor(math.log10(width) + 1e-9))

    first, last = (int(i) for i in _index([lo, hi], width))
    index = _index(v, width)
    inside = index[(index >= first) & (index <= last)] - first
    return out | {"edges": [round(k * width, decimals) for k in range(first, last + 2)], "decimals": decimals,
                  "counts": np.bincount(inside, minlength=last - first + 1).tolist(),
                  "below": int((index < first).sum()), "above": int((index > last).sum())}
