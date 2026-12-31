"""What `select … from (…)` shows in the Selector: the distribution of a value over the
selected frames, or with `order by` the value against time or another number."""
import math

import numpy as np

MAX_BINS = 50


MAX_POINTS = 5000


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

    # Compared with the rounded edges as `value < edge` would: 2.8 / 7 is a bit under 0.4
    first, last = (math.floor(x / width + 1e-9) for x in (lo, hi))
    first -= bool(lo < round(first * width, decimals))
    last += bool(hi >= round((last + 1) * width, decimals))
    edges = [round(k * width, decimals) for k in range(first, last + 2)]
    index = np.searchsorted(edges, v, side="right")
    counts = np.bincount(index, minlength=len(edges) + 1).tolist()
    return out | {"edges": edges, "decimals": decimals, "counts": counts[1:-1], "below": counts[0], "above": counts[-1]}


def series(values, x, descending: bool, gap_hours: float) -> dict:
    """The histogram's numbers plus `points` along `x` (numbers or datetimes, sorted already).

    Nights are far apart, so on a true time axis each would be a thin stripe. Frames ordered by
    date are spaced evenly instead: `x` is then their place in the order, `t` their time in ms,
    and `sessions` tells where a new night begins."""
    values = np.asarray(values, dtype=float)
    dated = np.issubdtype(x.dtype, np.datetime64)
    known = np.isfinite(values) & (~np.isnat(x) if dated else np.isfinite(x))
    values, x = values[known], x[known]
    out = histogram(values) | {"missing": int(known.size - values.size), "x_kind": "date" if dated else "number",
                               "descending": descending}
    place = np.arange(values.size)
    keep = _thin(values)
    points = {"y": [_short(v) for v in values[keep]]}
    if dated:
        t = x.astype("datetime64[ms]").astype(np.int64)
        starts = np.flatnonzero(np.r_[True, np.abs(np.diff(t)) > gap_hours * 3.6e6][:t.size])
        out["sessions"] = [
            {"at": int(i), "count": s.size, "date": str(x[i].astype("datetime64[D]")), "median": _short(np.median(s)),
             "min": _short(s.min()), "max": _short(s.max())} for i, s in zip(starts, np.split(values, starts[1:]))]
        points |= {"x": place[keep].tolist(), "t": t[keep].tolist()}
    else:
        points["x"] = [_short(v) for v in x[keep]]
    return out | {"points": points}


def _thin(values) -> np.ndarray:
    """Which points to draw. Of too many, the lowest and highest of each stretch, so that no
    outlier goes missing."""
    n = values.size
    if n <= MAX_POINTS:
        return np.arange(n)
    parts = np.array_split(np.arange(n), MAX_POINTS // 2)
    return np.unique([i for p in parts for i in (p[values[p].argmin()], p[values[p].argmax()])])
