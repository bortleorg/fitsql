import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

APP_MODULES = ("config", "database", "main", "public_api", "login", "mcp_auth", "mcp_cimd", "mcp_pages", "mcp_tools", "mcp_server")


@pytest.fixture(autouse=True)
def _fresh_mcp_modules():
    """Tests re-import `main` against their own DATA_DIR; the MCP modules hold on to the
    database they were imported with, so they have to be imported again too."""
    for m in APP_MODULES:
        if m.startswith("mcp_") or m == "login":
            sys.modules.pop(m, None)
    yield


FRAMES = [
    # id, object, filter, night, hour, exposure, hfr, ecc, stars, quality, rejected, type, camera
    (1, "M 31", "L", "2026-05-13", 1, 300, 2.0, 0.40, 1800, 80, None, "Light Frame", "ZWO ASI2600MM Pro"),
    (2, "M 31", "L", "2026-05-13", 2, 300, 2.2, 0.42, 1750, 75, 0, "Light Frame", "ZWO ASI2600MM Pro"),
    (3, "M 31", "L", "2026-05-13", 3, 300, 5.0, 0.80, 400, 20, None, "Light Frame", "ZWO ASI2600MM Pro"),
    (4, "M 31", "Ha", "2026-05-14", 1, 600, 2.1, 0.45, 900, 70, 1, "Light Frame", "ZWO ASI2600MM Pro"),
    (5, "M 33", "Ha", "2026-05-14", 2, 600, 2.4, 0.50, 800, 65, None, "Light Frame", "QHY268M"),
    (6, "NGC7023 panel 1", "L", "2026-06-01", 1, 180, None, None, None, None, None, "Light Frame", "QHY268M"),
    (7, None, None, "2026-05-14", 5, 300, None, None, None, None, None, "Dark Frame", "ZWO ASI2600MM Pro"),
]


@pytest.fixture
def app(tmp_path, monkeypatch):
    """The real app on an empty data directory with a few frames; `app.main`, `app.auth`, …"""
    from types import SimpleNamespace
    for name in ("MCP_TOKENS", "MCP_READ_TOKENS", "MCP_PUBLIC_URL", "MCP_PASSWORD", "MCP_UI_URL", "MCP_PUBLIC_UI",
                 "MCP_READ_ONLY", "MCP_ENABLED", "PUBLIC_API_KEYS", "WATCH_PATHS", "MCP_ALLOWED_ORIGINS", "APP_URL", "OIDC_ISSUER",
                 "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_ALLOWED_GROUPS", "OIDC_NAME", "OIDC_SCOPES",
                 "OIDC_SESSION_DAYS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("BROWSE_ROOTS", str(tmp_path))
    monkeypatch.setenv("STATIC_DIR", str(tmp_path / "static"))
    monkeypatch.setenv("MCP_TOKENS", "write-token-0123456789")
    monkeypatch.setenv("MCP_READ_TOKENS", "read-token-0123456789")
    (tmp_path / "static").mkdir()
    (tmp_path / "static" / "index.html").write_text("<html>UI</html>")
    for m in APP_MODULES:
        sys.modules.pop(m, None)
    import config
    import database
    import jobqueue
    import login
    import main
    import mcp_auth
    import mcp_cimd
    import mcp_server
    import mcp_tools

    jobs = []
    monkeypatch.setattr(jobqueue, "available", lambda: True)
    monkeypatch.setattr(jobqueue, "enqueue", lambda batch: jobs.extend(batch) or len(batch))
    monkeypatch.setattr(jobqueue, "status", lambda: {"available": True, "pending": len(jobs), "workers": 1})
    monkeypatch.setattr(jobqueue, "peek", lambda n: jobs[:n])

    database.create_tables()
    lib = tmp_path / "astro"
    lib.mkdir()
    db = database.SessionLocal()
    db.add(database.WatchedPath(id=1, path=str(lib)))
    for (i, obj, flt, night, hour, exp, hfr, ecc, stars, quality, rejected, kind, camera) in FRAMES:
        db.add(database.FitsFile(
            id=i, path=str(lib / f"frame_{i}.fits"), filename=f"frame_{i}.fits", watched_path_id=1, object=obj, filter=flt,
            imagetyp=kind, date_obs=f"{night}T{hour:02d}:00:00", exptime=exp, median_hfr=hfr, eccentricity=ecc,
            star_count=stars, quality_score=quality, rejected=rejected, instrume=camera, telescop="GT71", gain=100,
            naxis1=600, naxis2=400, wcs_ra=10.68 if obj == "M 31" else None, wcs_dec=41.27 if obj == "M 31" else None,
            wcs_scale=20.0 if obj == "M 31" else None, solved=1 if obj == "M 31" else None,
            header_json=json.dumps({"OBJECT": obj, "GAIN": 100, "BAD": float("nan")})))
    db.commit()
    db.close()
    return SimpleNamespace(main=main, auth=mcp_auth, cimd=mcp_cimd, login=login, server=mcp_server, tools=mcp_tools, config=config,
                           database=database, jobs=jobs, tmp=tmp_path, lib=lib, monkeypatch=monkeypatch)


@pytest.fixture
def client(app):
    from starlette.testclient import TestClient
    with TestClient(app.main.app, base_url="http://localhost:8000", follow_redirects=False) as c:
        yield c


WRITE = {"Authorization": "Bearer write-token-0123456789"}
READ = {"Authorization": "Bearer read-token-0123456789"}


def rpc(client, method, params=None, headers=WRITE, path="/mcp"):
    return client.post(path, headers={"Accept": "application/json, text/event-stream", **headers},
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


@pytest.fixture
def call(client):
    """call(tool, headers=…, **arguments) -> structured result; call.error(…) -> the error text."""
    def raw(tool, headers=WRITE, **arguments):
        r = rpc(client, "tools/call", {"name": tool, "arguments": arguments}, headers)
        assert r.status_code == 200, r.text
        return r.json()["result"]

    def run(tool, headers=WRITE, **arguments):
        result = raw(tool, headers, **arguments)
        assert not result.get("isError"), result["content"][0]["text"]
        structured = result.get("structuredContent")
        if structured is not None:           # clients that only read text get the same data
            assert json.loads(result["content"][0]["text"]) == structured
        return structured if structured is not None else [c["text"] for c in result["content"]]

    def error(tool, headers=WRITE, **arguments):
        result = raw(tool, headers, **arguments)
        assert result.get("isError"), result
        return result["content"][0]["text"]

    run.raw, run.error = raw, error
    return run
