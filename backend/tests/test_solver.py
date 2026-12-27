"""
Plate-solver chain (seiza first, ASTAP behind it), seiza result handling and the
catalog download. Solvers are stubbed: no star catalogs, binaries or network needed.
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import seiza_catalog           # noqa: E402
import solver                  # noqa: E402

WCS = {"solved": 1, "wcs_ra": 10.0}


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """solve_frame with stubbed solvers; `run(...)` returns (result, solvers called)."""
    frame = tmp_path / "f.fits"
    frame.write_bytes(b"x")

    def run(seiza=None, astap=None, **kw):
        """None = not set up, True = solves, False = fails."""
        calls = []

        def stub(name, outcome):
            def f(*_a, **_k):
                calls.append(name)
                return {"ok": True, "wcs": WCS} if outcome else {"ok": False, "error": "no solution"}
            return f
        monkeypatch.setattr(solver, "seiza_ready", lambda _d: seiza is not None)
        monkeypatch.setattr(solver, "astap_ready", lambda _p, _d: astap is not None)
        monkeypatch.setattr(solver, "solve_seiza", stub("seiza", seiza))
        monkeypatch.setattr(solver, "solve", stub("astap", astap))
        return solver.solve_frame(str(frame), seiza_dir=str(tmp_path), **kw), calls
    return run


def test_seiza_goes_first_and_astap_is_not_called_when_it_solves(chain):
    res, calls = chain(seiza=True, astap=True)
    assert res["ok"] and res["solver"] == "seiza" and res["wcs"] == WCS and calls == ["seiza"]


def test_astap_takes_over_when_seiza_fails(chain):
    res, calls = chain(seiza=False, astap=True)
    assert res["ok"] and res["solver"] == "astap" and calls == ["seiza", "astap"]


def test_both_failures_are_reported(chain):
    res, _ = chain(seiza=False, astap=False)
    assert not res["ok"] and "seiza:" in res["error"] and "ASTAP:" in res["error"]


def test_either_solver_works_alone(chain):
    assert chain(seiza=True)[0]["solver"] == "seiza"
    assert chain(astap=True)[0]["solver"] == "astap"
    res, calls = chain()
    assert not res["ok"] and "no plate solver" in res["error"] and calls == []


def test_snapshots_skip_seiza_only_when_astap_can_take_them(chain):
    assert chain(seiza=True, astap=False, exptime=0.0001)[1] == ["astap"]
    assert chain(seiza=True, exptime=0.0001)[1] == ["seiza"]
    assert chain(seiza=True, astap=True, exptime=1.0)[1] == ["seiza"]
    assert chain(seiza=True, astap=True, exptime=None)[1] == ["seiza"]


def test_missing_file(tmp_path):
    assert solver.solve_frame(str(tmp_path / "gone.fits"))["error"] == "file missing"


@pytest.mark.parametrize("hint", [{"ra_deg": 150.0, "dec_deg": -30.0}, {}])
def test_astap_searches_the_whole_sky_from_the_hint(tmp_path, monkeypatch, hint):
    frame, exe = tmp_path / "f.fits", tmp_path / "astap"
    frame.write_bytes(b"x")
    exe.write_bytes(b"x")
    seen = []

    def fake_run(args, **_k):
        seen.extend(args)
        return types.SimpleNamespace(stdout="", stderr="")
    monkeypatch.setattr(solver.subprocess, "run", fake_run)
    assert not solver.solve(str(exe), str(frame), **hint)["ok"]
    assert seen[seen.index("-r") + 1] == "180"
    if hint:
        assert float(seen[seen.index("-ra") + 1]) == 10.0      # hours
        assert float(seen[seen.index("-spd") + 1]) == 60.0     # south polar distance
    else:
        assert "-ra" not in seen


# ── seiza results ─────────────────────────────────────────────────────────────
CARDS = {"CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN", "CRVAL1": 83.8, "CRVAL2": -5.4,
         "CRPIX1": 500.5, "CRPIX2": 400.5, "CUNIT1": "deg", "CUNIT2": "deg",
         "CD1_1": -5e-4, "CD1_2": 0.0, "CD2_1": 0.0, "CD2_2": 5e-4}


def _fake_seiza(monkeypatch, solve_image, **attrs):
    monkeypatch.setitem(sys.modules, "seiza", types.SimpleNamespace(solve_image=solve_image, **attrs))


def _solution(source):
    return types.SimpleNamespace(source=source, fits_header_cards=lambda: dict(CARDS))


def test_seiza_solution_becomes_wcs_fields(monkeypatch):
    got = {}
    _fake_seiza(monkeypatch, lambda path, **k: got.update(k) or _solution("header-hint"))
    res = solver.solve_seiza("f.fits", "/cat", 1000, 800, time_limit=7)
    assert res["ok"] and got == {"catalog_dir": "/cat", "time_limit": 7}
    assert res["wcs"]["solved"] == 1
    assert res["wcs"]["wcs_ra"] == pytest.approx(83.8, abs=1e-3) and res["wcs"]["wcs_dec"] == pytest.approx(-5.4, abs=1e-3)
    assert res["wcs"]["wcs_scale"] == pytest.approx(1.8) and res["wcs"]["fov_w"] == pytest.approx(0.5)


def test_seiza_reads_missing_dimensions_from_the_file(monkeypatch):
    _fake_seiza(monkeypatch, lambda *_a, **_k: _solution("blind"),
                read_image_header=lambda _p: {"headers": {"NAXIS1": 1000, "NAXIS2": 800}})
    assert solver.solve_seiza("f.fits", "/cat")["wcs"]["fov_h"] == pytest.approx(0.4)


def test_seiza_unchecked_header_wcs_is_not_a_solve(monkeypatch):
    _fake_seiza(monkeypatch, lambda *_a, **_k: _solution("header-unchecked"))
    assert not solver.solve_seiza("f.fits", "/cat", 1000, 800)["ok"]


def test_seiza_errors_and_timeouts_are_failures(monkeypatch):
    def boom(exc):
        def f(*_a, **_k):
            raise exc
        return f
    _fake_seiza(monkeypatch, boom(TimeoutError("limit")))
    assert "within 30 s" in solver.solve_seiza("f.fits", "/cat", 10, 10)["error"]
    _fake_seiza(monkeypatch, boom(ValueError("only 0 stars")))
    assert solver.solve_seiza("f.fits", "/cat", 10, 10) == {"ok": False, "error": "only 0 stars"}


# ── catalog download ──────────────────────────────────────────────────────────
@pytest.fixture
def fake_fetch(monkeypatch):
    def install(fetch, free_gb=100):
        monkeypatch.setattr(seiza_catalog, "package_version", lambda: "0.0")
        monkeypatch.setattr(seiza_catalog, "_job", None)
        monkeypatch.setattr(seiza_catalog.shutil, "disk_usage",
                            lambda _p: types.SimpleNamespace(free=free_gb * 1024 ** 3))
        monkeypatch.setitem(sys.modules, "seiza", types.SimpleNamespace(fetch_catalogs=fetch))
    return install


def _fetch(names, cache_dir):
    out = {}
    for n in names:      # one directory per file, like the real cache
        d = os.path.join(cache_dir, "objects", n)
        os.makedirs(d, exist_ok=True)
        out[n] = os.path.join(d, n)
        with open(out[n], "wb") as fh:
            fh.write(b"cat")
    return out


def test_download_puts_both_catalogs_side_by_side(tmp_path, fake_fetch):
    fake_fetch(_fetch)
    assert not seiza_catalog.catalog_ready(tmp_path)
    events = list(seiza_catalog.download_stream(tmp_path, poll_s=0.01))
    assert events[0]["type"] == "start" and events[-1] == {"type": "done", "ready": True}
    assert sorted(os.listdir(tmp_path)) == sorted(seiza_catalog.CATALOG_FILES)
    assert seiza_catalog.status(tmp_path)["available"]


def test_download_failures_are_reported(tmp_path, fake_fetch):
    def fail(*_a, **_k):
        raise OSError("no route")
    fake_fetch(fail)
    assert list(seiza_catalog.download_stream(tmp_path, poll_s=0.01))[-1] == {"type": "error", "message": "no route"}
    fake_fetch(_fetch, free_gb=1)
    assert "GB free" in list(seiza_catalog.download_stream(tmp_path, poll_s=0.01))[-1]["message"]
    assert not seiza_catalog.catalog_ready(tmp_path)


def test_one_catalog_file_is_not_enough(tmp_path):
    (tmp_path / seiza_catalog.CATALOG_FILES[0]).write_bytes(b"x")
    assert not seiza_catalog.catalog_ready(tmp_path)


# ── API ───────────────────────────────────────────────────────────────────────
def test_solver_status_and_gate(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ASTAP_PATH", raising=False)
    for m in ("config", "database", "main", "public_api"):
        sys.modules.pop(m, None)
    import config
    import database
    import main
    database.create_tables()
    monkeypatch.setattr(main, "_require_queue", lambda: None)
    queued = []
    monkeypatch.setattr(main.jobqueue, "enqueue_one", queued.append)
    monkeypatch.setattr(main.jobqueue, "status", lambda: {})
    client = TestClient(main.app)

    s = client.get("/api/config/solver").json()
    assert not s["available"] and not s["seiza"]["catalog_ready"] and not s["astap"]["available"]
    r = client.post("/api/platesolve")
    assert r.status_code == 400 and "No plate solver" in r.json()["detail"] and queued == []

    config.SEIZA_DIR.mkdir()
    for f in seiza_catalog.CATALOG_FILES:
        (config.SEIZA_DIR / f).write_bytes(b"x")
    monkeypatch.setattr(seiza_catalog, "package_version", lambda: "0.0")
    assert client.get("/api/config/solver").json()["available"]      # seiza alone is enough
    assert client.post("/api/platesolve").status_code == 200 and queued[0]["op"] == "solve_all"
