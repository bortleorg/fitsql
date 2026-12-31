"""`select VALUE from (CONDITION)`: the frames it picks and the histogram of their values."""
import numpy as np
import pytest

import expression as ex
from histogram import MAX_BINS, histogram


@pytest.mark.parametrize("text,expected", [
    ("hfr < 3", (None, "hfr < 3")), ("", (None, "")), ("selected == 1", (None, "selected == 1")),
    ("select background from (hfr < 3)", ("background", "(hfr < 3)")),
    ("  SELECT fwhm/hfr\nFROM(object == 'from me')\n", ("fwhm/hfr", "(object == 'from me')")),
    ("select hfr from (a) && b", ("hfr", "(a) && b")),                 # what the preset buttons append
    ("select hfr", ("hfr", "")), ("select hfr from", ("hfr", ""))])
def test_split_select(text, expected):
    assert ex.split_select(text) == expected


def q(client, expression, **body):
    return client.post("/api/query", json={"expression": expression, "per_page": 100, **body})


def test_select_approves_and_charts(app, client):
    condition = "object == 'M 31' && hfr > 0"
    plain, r = q(client, condition).json(), q(client, f"select HFR * 2 from ({condition})").json()
    assert plain["chart"] is None and r["approved"] == plain["approved"] > 1
    assert [i["id"] for i in r["items"]] == [i["id"] for i in plain["items"]]
    values = [i["median_hfr"] * 2 for i in plain["items"]]
    c = r["chart"]
    assert c["value"] == "HFR * 2" and c["count"] == len(values) and c["median"] == pytest.approx(np.median(values), rel=1e-5)
    assert q(client, "select hfr").json()["approved"] == q(client, "").json()["approved"]
    assert q(client, "select hfr from (object == 'nothing')").json()["chart"] == {"value": "hfr", "count": 0, "missing": 0}
    for path in ("/api/export", "/api/export/xpsm"):                    # the rest of the app sees the condition
        a, b = (client.post(path, json={"expression": e}) for e in (condition, f"select hfr from ({condition})"))
        assert a.status_code == b.status_code == 200 and a.text == b.text
    state = {"expression": f"select hfr from ({condition})", "imagetyp": "Light Frame"}
    sid = client.post("/api/queries", json={"name": "Q", "query": state}).json()["id"]
    assert client.get(f"/api/v1/queries/{sid}/frames").status_code == 200


def test_aggregates_are_those_of_the_picked_frames(app, client):
    r = q(client, "select hfr / median(hfr) from (object == 'M 31' && hfr > 0)").json()
    assert r["chart"]["median"] == pytest.approx(1)
    r = q(client, "select star_drop from (object == 'M 31')")           # compares with the frames around it
    assert r.status_code == 200
    r = q(client, "select angsep(10.68, 41.27) from (object == 'M 31')").json()
    assert r["chart"]["max"] == pytest.approx(0, abs=1e-6)


@pytest.mark.parametrize("text,message", [
    ("select filter from (hfr > 0)", "numbers"), ("select date from (hfr > 0)", "numbers"), ("select from (hfr > 0)", "needs a value"),
    ("select hfr, fwhm from (hfr > 0)", "one value"), ("select nope from (hfr > 0)", "Unknown variable: nope"),
    ("select hfr from (hfr >", "Syntax error"), ("select hfr + from (hfr > 0)", "Syntax error")])
def test_errors_explain_themselves(client, text, message):
    r = q(client, text)
    assert r.status_code == 400 and message in r.json()["detail"], r.text


# ── Bins ──────────────────────────────────────────────────────────────────────
def check(values):
    h = histogram(values)
    v = np.asarray(values, float)
    v = v[np.isfinite(v)]
    e, n = np.array(h["edges"]), h["counts"]
    assert len(n) == len(e) - 1 <= MAX_BINS + 2 and sum(n) + h["below"] + h["above"] == h["count"] == v.size
    assert np.allclose(np.diff(e), e[1] - e[0]) and n[0] and n[-1]
    tol = 1e-6 * (e[1] - e[0])
    assert [int(((v >= a - tol) & (v < b - tol)).sum()) for a, b in zip(e, e[1:])] == n
    return h


def test_bins():
    rng = np.random.default_rng(1)
    for scale in (1e-6, 0.01, 1, 300, 1e7):
        for size in (2, 5, 40, 3000):
            check(rng.normal(3 * scale, scale, size))
            check(-rng.exponential(scale, size))
    check(np.arange(1, 40) / 10)                                        # values exactly on the edges
    h = check(rng.integers(0, 6, 200))
    assert h["edges"] == [0, 1, 2, 3, 4, 5, 6] and h["decimals"] == 0   # whole numbers get a bar each


def test_outliers_dont_squeeze_the_rest():
    v = np.r_[np.random.default_rng(2).normal(400, 30, 500), 9000, 12000, np.nan, np.inf]
    h = check(v)
    assert h["above"] == 2 and h["below"] == 0 and h["edges"][-1] < 700 and len(h["counts"]) > 8
    assert h["max"] == 12000 and h["missing"] == 2


def test_nothing_to_bin():
    assert histogram([]) == {"count": 0, "missing": 0} and histogram([np.nan]) == {"count": 0, "missing": 1}
    assert "edges" not in histogram([5, 5, 5]) and histogram([5])["median"] == 5
