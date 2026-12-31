"""`select VALUE from (CONDITION)`: the frames it picks and the histogram of their values."""
import numpy as np
import pytest

import expression as ex
from charts import MAX_BINS, MAX_POINTS, histogram, series


@pytest.mark.parametrize("text,expected", [
    ("hfr < 3", (None, "hfr < 3")), ("", (None, "")), ("selected == 1", (None, "selected == 1")),
    ("select background from (hfr < 3)", ("background", "(hfr < 3)")),
    ("  SELECT fwhm/hfr\nFROM(object == 'from me')\n", ("fwhm/hfr", "(object == 'from me')")),
    ("select hfr from (a) && b", ("hfr", "(a) && b")),                 # what the preset buttons append
    ("select hfr", ("hfr", "")), ("select hfr from", ("hfr", ""))])
def test_split_select(text, expected):
    assert ex.split_select(text) == (*expected, None, False)


@pytest.mark.parametrize("text,expected", [
    ("select hfr from (a) order by date", ("hfr", "(a)", "date", False)),
    ("select hfr from (a) ORDER  BY hfr / fwhm DESC ", ("hfr", "(a)", "hfr / fwhm", True)),
    ("select hfr order by date asc", ("hfr", "", "date", False)), ("order by date", (None, "", "date", False)),
    ("hfr < 3 order by descent", (None, "hfr < 3", "descent", False)),
    ("select hfr from (object == 'a order by b from c') order by date", ("hfr", "(object == 'a order by b from c')", "date", False)),
    ("path like '%/order by/%'", (None, "path like '%/order by/%'", None, False))])
def test_split_order(text, expected):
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
    assert q(client, "select hfr from (object == 'nothing')").json()["chart"]["count"] == 0
    assert q(client, "select hfr from (object == 'nothing') order by date").json()["chart"]["count"] == 0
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
    ("hfr > 0 order by", "order by needs a value"), ("hfr > 0 order by date, hfr", "one value"),
    ("select hfr from (hfr > 0) order by object", "number or a date"), ("hfr > 0 order by nope", "Unknown variable: nope"),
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
    assert [int(((v >= a) & (v < b)).sum()) for a, b in zip(e, e[1:])] == n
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


# ── order by ──────────────────────────────────────────────────────────────────
@pytest.fixture
def nights(app, client):
    """Two nights of five frames, stored out of order, one without HFR; and one frame without a date."""
    db = app.database.SessionLocal()
    times = [f"2026-05-{day}T0{h}:30:00" for day in (14, 13) for h in range(1, 6)]
    for i, t in enumerate([*times, None]):
        db.add(app.database.FitsFile(path=f"/n{i}.fits", filename=f"n{i}", imagetyp="Light Frame", object="N", date_obs=t,
                                     exptime=60.0, median_hfr=None if i == 2 else 2 + i / 10, altitude=80.0 - i,
                                     filter="Ha" if i % 2 else "OIII"))
    db.commit()
    db.close()
    return client


def names(r):
    assert r.status_code == 200, r.text
    return [int(i["filename"][1:]) for i in r.json()["items"]]


def test_order_by_sorts_the_frames(nights):
    by_date = [5, 6, 7, 8, 9, 0, 1, 2, 3, 4]
    assert names(q(nights, "object == 'n' order by date")) == [*by_date, 10]
    assert names(q(nights, "object == 'n' order by date desc")) == [*by_date[::-1], 10]
    assert names(q(nights, "object == 'n' order by hfr desc")) == [10, 9, 8, 7, 6, 5, 4, 3, 1, 0, 2]
    assert names(q(nights, "object == 'n' order by filter")) == [1, 3, 5, 7, 9, 0, 2, 4, 6, 8, 10]
    assert names(q(nights, "object == 'n' order by date", per_page=4, page=2)) == [9, 0, 1, 2]


def test_date_ranges_with_times(nights):
    e = "object == 'n' && date between '2026-05-13 02:00' and '2026-05-14 01:30' order by date"
    assert names(q(nights, e)) == [6, 7, 8, 9, 0]
    assert names(q(nights, f"select hfr from ({e.replace(' order', ') order')}")) == [6, 7, 8, 9, 0]
    assert names(q(nights, "object == 'n' && date >= '2026-05-14T04:30:00'")) == [3, 4]


def test_chart_over_time(nights):
    c = q(nights, "select hfr from (object == 'n') order by date").json()["chart"]
    assert c["x_kind"] == "date" and c["count"] == 9 and c["missing"] == 2          # no HFR, no date
    assert c["points"]["x"] == list(range(9)) and c["points"]["y"] == [2.5, 2.6, 2.7, 2.8, 2.9, 2.0, 2.1, 2.3, 2.4]
    assert c["sessions"] == [{"at": 0, "count": 5, "date": "2026-05-13", "median": 2.7, "min": 2.5, "max": 2.9},
                             {"at": 5, "count": 4, "date": "2026-05-14", "median": 2.2, "min": 2.0, "max": 2.4}]
    assert c["points"]["t"][0] == 1778635800000 and c["term"] == "hfr" and c["order_term"] == "date"
    d = q(nights, "select hfr from (object == 'n') order by date desc").json()["chart"]
    assert d["points"]["y"] == c["points"]["y"][::-1] and [s["at"] for s in d["sessions"]] == [0, 4]


def test_chart_over_a_number(nights):
    c = q(nights, "select hfr / median(hfr) from (object == 'n') order by altitude").json()["chart"]
    assert c["x_kind"] == "number" and c["points"]["x"] == [70, 71, 72, 73, 74, 75, 76, 77, 79, 80] and "sessions" not in c
    assert c["term"] is None and c["order_term"] == "altitude"


@pytest.mark.parametrize("text,clause,narrowed", [
    ("select hfr", "hfr < 3", "select hfr from (hfr < 3)"),
    ("select HFR from (Filter == 'Ha')", "HFR < 3", "select HFR from (Filter == 'Ha' && HFR < 3)"),
    ("select hfr from hfr > 1 order by date desc", "hfr < 3", "select hfr from (hfr > 1 && hfr < 3) order by date desc"),
    ("select hfr from (hfr > 5 || filter == 'Ha')", "hfr < 3", "select hfr from ((hfr > 5 || filter == 'Ha') && hfr < 3)"),
    ("select hfr from (hfr > 1) && (hfr > 2)", "hfr < 3", "select hfr from ((hfr > 1) && (hfr > 2) && hfr < 3)"),
    ("select hfr from (object != ')')", "hfr < 3", "select hfr from (object != ')' && hfr < 3)")])
def test_narrowing(text, clause, narrowed):
    before, after = ex.narrowing(ex.split_select(text))
    assert before + clause + after == narrowed


def test_a_cutoff_keeps_what_the_chart_counts(nights):
    for value in ("hfr", "hfr > 2.45", "hfr / 7", "altitude - hfr"):
        c = q(nights, f"select {value} from (object == 'n' || object == 'x')").json()["chart"]
        (before, after), kept = c["narrow"], c["below"]
        for edge, n in zip(c["edges"][1:], c["counts"]):
            kept += n
            r = q(nights, f"{before}{c['term']} < {edge}{after}")
            assert r.status_code == 200 and r.json()["approved"] == kept, (value, edge)
    assert ex.cutoff_term("hfr > 2") == "(hfr > 2)" and ex.cutoff_term("Median(hfr)") is None


def test_many_points_are_thinned_but_keep_the_outliers():
    v = np.random.default_rng(3).normal(0, 1, 60_000)
    v[12_345], v[50_000] = 99, -99
    c = series(v, np.arange(v.size, dtype=float), False, 3)
    p = c["points"]
    assert c["count"] == 60_000 and 2500 < len(p["y"]) == len(p["x"]) <= MAX_POINTS
    assert max(p["y"]) == 99 and min(p["y"]) == -99 and p["x"] == sorted(p["x"])
