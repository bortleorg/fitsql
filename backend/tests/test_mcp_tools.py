"""The MCP tools, called over HTTP on the real app."""
import base64
import io
import json

import pytest
from PIL import Image

from conftest import READ, WRITE, rpc

ALL_READ = {"get_overview", "get_reference", "search_frames", "summarize_frames", "get_frame", "view_frames",
            "view_frame_detail", "list_targets", "get_target", "list_sessions", "get_calibration_report",
            "list_saved_queries", "list_folders", "get_system_status", "export_frames", "search", "fetch"}


def ids(result):
    return sorted(f["id"] for f in result["frames"])


# ── Tool list ─────────────────────────────────────────────────────────────────
def test_tools_are_described_for_every_client(client):
    tools = rpc(client, "tools/list").json()["result"]["tools"]
    assert ALL_READ < {t["name"] for t in tools}
    for t in tools:
        text = json.dumps(t["inputSchema"])
        assert "$ref" not in text and '"null"' not in text, t["name"]
        assert t["inputSchema"]["type"] == "object" and t["inputSchema"]["additionalProperties"] is False
        assert t["title"] and 40 < len(t["description"]) < 1000
        assert {"readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"} <= set(t["annotations"])
        assert t["annotations"]["readOnlyHint"] is (t["name"] in ALL_READ)
        assert t["_meta"]["securitySchemes"][0]["scopes"] == ["fitsql:read" if t["name"] in ALL_READ else "fitsql:write"]
        assert len(text) < 6000
    assert len(json.dumps(tools)) < 60_000


def test_read_only_callers_neither_see_nor_run_write_tools(client, call):
    names = {t["name"] for t in rpc(client, "tools/list", headers=READ).json()["result"]["tools"]}
    assert names == ALL_READ
    assert "read-only" in call.error("grade_frames", READ, filters={"frame_ids": [1]}, grade="rejected")
    assert call("search_frames", READ, filters={"grade": "rejected"})["total"] == 1
    assert call("get_overview", READ)["can_write"] is False and call("get_overview")["can_write"] is True


def test_read_only_server_overrides_write_tokens(app, client, call):
    app.monkeypatch.setattr(app.config, "MCP_READ_ONLY", True)
    assert "MCP_READ_ONLY" in call.error("delete_target", target_id=1)
    assert {t["name"] for t in rpc(client, "tools/list").json()["result"]["tools"]} == ALL_READ


def test_unknown_arguments_are_refused(call):
    assert "filtre" in call.error("search_frames", filtre={"object": "M31"})
    assert "objekt" in call.error("search_frames", filters={"objekt": "M31"})
    assert "Unknown tool" in call.error("nope")


# ── Selecting ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("filters, expected", [
    (None, [1, 2, 3, 4, 5, 6]),
    ({}, [1, 2, 3, 4, 5, 6]),
    ({"image_type": "any"}, [1, 2, 3, 4, 5, 6, 7]),
    ({"image_type": "dark"}, [7]),
    ({"frame_ids": [1, 7, 99]}, [1, 7]),
    ({"frame_ids": "1, 2"}, [1, 2]),
    ({"object": ["m31"]}, [1, 2, 3, 4]),
    ({"object": "M31, M33"}, [1, 2, 3, 4, 5]),
    ({"object": ["NGC 7023*"]}, [6]),
    ({"camera": ["asi2600"], "filter": ["h-alpha"]}, [4]),
    ({"date_from": "2026-05-14", "date_to": "2026-05-14"}, [4, 5]),
    ({"grade": "not_rejected", "object": ["M31"]}, [1, 2, 3]),
    ({"grade": "unmarked", "object": ["M31"]}, [1, 3]),
    ({"path": "frame_5"}, [5]),
    ({"solved": True}, [1, 2, 3, 4]),
    ({"ra_deg": 10.7, "dec_deg": 41.3}, [1, 2, 3, 4]),
    ({"ra_deg": 12.0, "dec_deg": 41.3, "radius_deg": 0.5}, []),
    ({"where": "hfr < median(hfr) + 2*mad(hfr) && eccentricity < 0.6"}, [1, 2, 4, 5]),
    ({"object": ["M31"], "where": "hfr > 3 || quality > 78"}, [1, 3]),
    ({"where": "hfr < 3\n  && stars > 1000\n"}, [1, 2]),
    ({"where": "missing(object)", "image_type": "any"}, [7]),
    ({"where": "hfr < max(hfr)", "ra_deg": 200, "dec_deg": -50}, []),
    ({"failed": True}, []),
])
def test_filters(call, filters, expected):
    r = call("search_frames", filters=filters)
    assert ids(r) == expected and r["total"] == len(expected)


@pytest.mark.parametrize("nothing", [[], "", " , "])
def test_an_empty_list_is_not_everything(app, call, nothing):
    for filters in ({"frame_ids": nothing}, {"object": nothing}, {"camera": nothing}):
        call.error("search_frames", filters=filters)
        call.error("grade_frames", filters=filters, grade="rejected")
        call.error("reanalyze_frames", scope="selection", filters=filters)
    assert ids(call("search_frames", filters={"grade": "rejected"})) == [4] and not app.jobs


@pytest.mark.parametrize("date, ok", [("2026", True), ("2026-05", True), ("2026-05-14", True), ("2026-05-14 01:30", True),
                                      ("2026-05-14T01:30:00Z", True), ("14.05.2026", False), ("May 2026", False),
                                      ("2026-13-01", False), ("2026-5-1", False), ("yesterday", False)])
def test_dates(call, date, ok):
    for run in (lambda **k: call.raw("search_frames", filters=k), lambda **k: call.raw("list_sessions", **k),
                lambda **k: call.raw("save_query", name="x", **k)):
        for key in ("date_from", "date_to"):
            r = run(**{key: date})
            assert bool(r.get("isError")) is not ok and (ok or "YYYY-MM-DD" in r["content"][0]["text"])


def test_medians_are_those_of_the_target(app, call):
    """`where` applies after every other filter, positions included."""
    db = app.database.SessionLocal()
    db.query(app.database.FitsFile).filter(app.database.FitsFile.id.in_([5, 6])).update({"median_hfr": 20.0})
    db.commit()
    db.close()
    t = call("save_target", from_object="M 31")["id"]
    for filters in ({"object": ["M31"]}, {"target_id": t}, {"ra_deg": 10.68, "dec_deg": 41.27}):
        assert ids(call("search_frames", filters={**filters, "where": "hfr < median(hfr)"})) == [1, 4], filters


def test_returned_names_work_in_expressions(call):
    where = "camera like '%2600%' && exposure_s >= 300 && star_count > 500 && gain == 100 && night == '2026-05-13'"
    assert ids(call("search_frames", filters={"where": where})) == [1, 2]
    assert "filters.grade" in call.error("search_frames", filters={"where": "grade == 'rejected'"})


def test_every_alias_names_a_variable(app):
    variables = app.main._Variables([])
    assert all(name in variables for name in app.main.VAR_ALIASES.values())
    assert set(app.main.MEASURED) <= set(app.main.QUERY_VARS)


@pytest.mark.parametrize("where", ["path + path == ''", "'%99999999d' % 1 == ''", "path * 3 == ''", "sum(path) == ''",
                                   "mean(path) == ''", "median(object) == ''"])
def test_text_cant_be_computed_with(call, where):
    """These could build gigabytes of text."""
    assert "numbers only" in call.error("search_frames", filters={"where": where})


def test_filters_on_unmeasured_metrics_say_so(app, call):
    for tool in ("search_frames", "summarize_frames"):
        assert "streaks isn't measured for 6 of the 6" in call(tool, filters={"where": "satellite"})["note"]
        assert "note" not in call(tool, filters={"object": ["M31"], "where": "hfr < 3"})
    assert "streaks" in call.error("grade_frames", filters={"where": "!satellite"}, grade="accepted")
    assert call("get_overview")["site"] == "not set"


def test_wildcards_cant_stall_the_server(app, call):
    import time
    start = time.monotonic()
    call.error("search_frames", filters={"object": ["*a" * 200 + "!"]})
    call("search_frames", filters={"where": "path like '" + "%_" * 60 + "%~'"})
    assert time.monotonic() - start < 5
    from expression import _like_regex
    for pattern, text, ok in (("%reject%", "a/reject/b", True), ("m31_%", "M31_x", True), ("m31_%", "M31", False),
                              ("%a%b%b", "aXbb", True), ("%a%b%b", "aXb", False), ("%", "", True), ("a", "ab", False),
                              ("%.fit", "x.fit.fit", True), ("a%a", "a", False)):
        assert bool(_like_regex(pattern).fullmatch(text)) is ok, (pattern, text)


def test_filters_sent_as_json_text(call):
    assert ids(call("search_frames", filters='{"object": ["M33"]}')) == [5]


def test_unknown_names_say_what_exists(call):
    assert "M 31" in call.error("search_frames", filters={"object": ["M 3"]})
    assert "QHY268M" in call.error("search_frames", filters={"camera": ["ASI6200"]})
    assert "get_reference" in call.error("search_frames", filters={"where": "hfr <"})
    assert "together" in call.error("search_frames", filters={"ra_deg": 10})


def test_paging_sorting_and_fields(call):
    r = call("search_frames", sort=["-hfr"], limit=2, fields=["hfr", "capture.object"])
    assert r["frames"] == [{"id": 3, "capture": {"object": "M 31"}, "quality": {"hfr_px": 5}},
                           {"id": 5, "capture": {"object": "M 33"}, "quality": {"hfr_px": 2.4}}]
    assert (r["total"], r["returned"], r["next_offset"]) == (6, 2, 2)
    last = call("search_frames", sort="-hfr", limit=2, offset=4, fields=["hfr"])
    assert last["frames"][-1] == {"id": 6} and "next_offset" not in last       # unknown values are left out
    assert call("search_frames", offset=100)["frames"] == []
    assert "get_reference" in call.error("search_frames", fields=["nonsense"])
    assert call("search_frames", filters={"frame_ids": [1]}, fields=["header.GAIN"])["frames"][0]["header"] == {"GAIN": 100}


def test_long_results_are_cut_to_size(app, call):
    app.monkeypatch.setattr(app.tools, "MAX_CHARS", 500)
    r = call("search_frames")
    assert 0 < r["returned"] < 6 and r["next_offset"] == r["returned"]
    assert call("search_frames", offset=r["next_offset"])["frames"][0]["id"] not in ids(r)


# ── Reading ───────────────────────────────────────────────────────────────────
def test_overview(call):
    r = call("get_overview")
    assert r["frames"] == 7 and r["lights"]["frames"] == 6 and r["lights"]["analyzed"] == 5
    assert r["lights"]["first"] == "2026-05-13" and r["integration_hours"] == round(2280 / 3600, 2)
    assert r["top_targets"][0] == {"name": "M 31", "frames": 4, "integration_hours": 0.42}


def test_overview_of_an_empty_catalog(app, call):
    db = app.database.SessionLocal()
    db.query(app.database.FitsFile).delete()
    db.commit()
    r = call("get_overview")
    assert r["frames"] == 0 and r["integration_hours"] == 0
    assert call("summarize_frames", group_by=["night"])["groups"] == []


def test_summaries(call):
    r = call("summarize_frames", filters={"object": ["M31"]}, group_by=["filter"])
    assert [(g["filter"], g["frames"], g["nights"], g["hfr"]) for g in r["groups"]] == [("L", 3, 1, 2.2), ("Ha", 1, 1, 2.1)]
    assert r["overall"]["frames"] == 4 and r["overall"]["rejected"] == 1
    assert r["overall"]["rejected_integration_hours"] == 0.17
    assert "hfr" not in call("summarize_frames", metrics=[])["overall"]
    r = call("summarize_frames", group_by=["filter"], metrics=[], sort="altitude")
    assert "altitude" in r["note"] and "altitude" not in r["groups"][0]
    assert "quality" in call("summarize_frames", group_by=["filter"], metrics=[], sort="quality")["groups"][0]
    assert "note" not in call("summarize_frames", group_by=["filter"], sort="quality")
    r = call("summarize_frames", group_by=["night"], sort="hfr", metrics=["hfr"], spread=True)
    assert [g["night"] for g in r["groups"]] == ["2026-05-13", "2026-05-14", "2026-06-01"]
    assert r["groups"][0]["hfr"] == {"median": 2.2, "mad": 0.2, "min": 2, "max": 5, "measured": 3}
    r = call("summarize_frames", filters={"image_type": "any"}, group_by=["object", "gain"], sort="group")
    assert [g.get("object") for g in r["groups"]] == ["M 31", "M 33", "NGC7023 panel 1", None]
    assert "Can't sort" in call.error("summarize_frames", sort="nope")


def test_every_group_and_metric_works(app, call):
    for g in app.tools.GROUPS:
        assert call("summarize_frames", group_by=[g], metrics=list(app.tools.METRICS))["groups"], g


def test_frame_details(call):
    r = call("get_frame", frame_id=1, include=["header", "session"])
    assert r["quality"]["hfr_px"] == 2 and r["header"] == {"OBJECT": "M 31", "GAIN": 100} and r["sequence"]["judged"] is True
    assert "thumbnail" not in r
    assert "not found" in call.error("get_frame", frame_id=99)
    assert "note" in call("get_frame", frame_id=1, include=["diagnostics"])


def _picture(result):
    blocks = [c for c in result["content"] if c["type"] == "image"]
    return [Image.open(io.BytesIO(base64.b64decode(b["data"]))) for b in blocks]


def test_images(app, call):
    app.config.THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)
    Image.new("L", (512, 340), 90).save(app.config.THUMBNAILS_DIR / "t1.jpg")
    db = app.database.SessionLocal()
    db.get(app.database.FitsFile, 1).thumbnail = "t1.jpg"
    db.commit()
    r = call.raw("view_frames", frame_ids=[1, 2, 99])
    assert [im.size for im in _picture(r)] == [(512, 340)]
    assert [f["has_image"] for f in r["structuredContent"]["frames"]] == [True, False]
    assert r["structuredContent"]["not_found"] == [99]
    r = call.raw("view_frames", frame_ids=[1, 2, 3], size="contact_sheet")
    assert len(_picture(r)) == 1
    r = call.raw("view_frames", frame_ids=[1], size="preview")           # file offline: thumbnail and a note
    assert len(_picture(r)) == 1 and "thumbnail" in r["structuredContent"]["frames"][0]["note"]
    assert "contact_sheet" in call.error("view_frames", frame_ids=list(range(1, 10)))


def test_pixels(app, call):
    import numpy as np
    from astropy.io import fits
    fits.PrimaryHDU(np.random.default_rng(1).integers(0, 4000, (400, 600), dtype=np.uint16)).writeto(app.lib / "frame_1.fits")
    r = call.raw("view_frame_detail", frame_id=1, size=256)
    assert _picture(r)[0].size == (256, 256) and r["structuredContent"]["frames"][0]["box"] == [172, 72, 428, 328]
    r = call.raw("view_frame_detail", frame_id=1, x=0, y=399, size=200)
    assert r["structuredContent"]["frames"][0]["box"] == [0, 200, 200, 400]
    assert _picture(call.raw("view_frame_detail", frame_id=1, corners=True))[0].size == (411, 411)
    assert "600 × 400" in call.error("view_frame_detail", frame_id=1, x=5000)
    assert _picture(call.raw("view_frames", frame_ids=[1], size="preview"))[0].size == (600, 400)


def test_targets_sessions_and_calibration(call):
    r = call("list_targets")
    assert [t["object"] for t in r["targets"]] == ["M 31", "M 33", "NGC7023 panel 1"]
    assert r["targets"][0]["integration_hours"] == 0.42
    assert call("list_targets", query="m3", limit=1)["next_offset"] == 1
    assert call("list_targets", detail="hours", limit=1)["targets"] == [
        {"object": "M 31", "integration_hours": 0.42, "hours_by_filter": {"L": 0.25, "Ha": 0.17}, "rejected": 1}]
    assert len(call("list_sessions", date_from="2026-05", date_to="2026-05")["sessions"]) == 3
    r = call("get_target", object="M31")
    assert r["objects"] == ["M 31"] and [n["night"] for n in r["nights"]] == ["2026-05-14", "2026-05-13"]
    assert r["overall"]["night_count"] == 2
    assert "either" in call.error("get_target")
    r = call("list_sessions", date_from="2026-05-14", date_to="2026-05-31")
    assert {s["object"] for s in r["sessions"]} == {"M 31", "M 33"}
    r = call("get_calibration_report", problems_only=True, camera="2600")
    assert r["setups"] and all("2600" in s["camera"] for s in r["setups"])
    assert r["summary"]["setups"] == 2 and call("get_calibration_report")["summary"]["setups"] == 4


def test_reference_status_and_folders(app, call):
    assert "percentile" in call("get_reference", topic="expressions")[0]
    assert "quality.hfr_px" in call("get_reference", topic="fields")[0]
    r = call("get_system_status")
    assert r["queue"]["available"] is True and r["plate_solver"]["ready"] is False
    (app.tmp / "more").mkdir()
    r = call("list_folders", browse=str(app.tmp))
    assert r["folders"][0]["frames"] == 7 and r["folders"][0]["reachable"] is True
    assert any(d.endswith("more") for d in r["browse"]["dirs"])
    assert "outside" in call.error("list_folders", browse=str(app.tmp.parent))


def test_exports(app, call):
    call("update_settings", export_path_from=str(app.lib), export_path_to="P:\\astro")
    head, body = call("export_frames", filters={"object": ["M31"]}, sort=["id"])
    assert body.splitlines() == [f"P:\\astro\\frame_{i}.fits" for i in (1, 2, 3)] and head.startswith("3 of 3")   # 4 is rejected
    head, body = call("export_frames", format="csv", fields=["filename", "hfr"], sort=["id"], limit=2)
    assert body.splitlines() == ["id,file.filename,quality.hfr_px", "1,frame_1.fits,2", "2,frame_2.fits,2.2"]
    assert "offset=2" in head
    _, xml = call("export_frames", filters={"object": ["M31"]}, format="xpsm")
    assert xml.startswith("<?xml") and "frame_3.fits" in xml
    head, xml = call("export_frames", filters={"object": ["M31"]}, format="xpsm", sort=["-quality"], limit=2)
    assert head.startswith("FastIntegration.xpsm for 2 of 3") and "frame_3.fits" not in xml
    # Every column asked for is there, whether or not this page has a value for it
    _, body = call("export_frames", format="csv", fields=["altitude", "hfr", "header.gain"], sort=["id"], offset=5)
    assert body.splitlines() == ["id,quality.hfr_px,conditions.altitude_deg,header.GAIN", "6,,,100"]
    assert "rejected" in call.error("export_frames", filters={"frame_ids": [4]})


def test_downloads(app, client, call):
    app.monkeypatch.setattr(app.tools, "MAX_CHARS", 60)
    head, shown = call("export_frames", format="csv", fields=["filename"], sort=["id"])
    assert "Too long" in head and len(shown.splitlines()) < 7
    url = next(w for w in head.split() if w.startswith("http"))
    r = client.get(url)                                  # opened in a browser: no token
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert r.text.splitlines() == ["id,file.filename"] + [f"{i},frame_{i}.fits" for i in range(1, 7)]
    assert client.get(url[:-4] + ".txt").status_code == 404 and client.get(url.replace("/frames.csv", "x/frames.csv")).status_code == 404
    client.put("/api/mcp/settings", json={"public_url": "https://fits.example.com"})
    assert client.get(url, headers={"Host": "fits.example.com"}).status_code == 200
    head, _ = rpc(client, "tools/call", {"name": "export_frames", "arguments": {}},
                  {**WRITE, "Host": "fits.example.com"}).json()["result"]["content"]
    assert "https://fits.example.com/mcp/exports/" in head["text"]
    app.monkeypatch.setattr(app.tools.Downloads, "MINUTES", -1)
    head = call("export_frames")[0]
    assert client.get(next(w for w in head.split() if w.startswith("http"))).status_code == 404       # expired


def test_search_and_fetch(call):
    r = call("search", query="M 31")["results"]
    assert r[0]["id"] == "object:M 31" and r[0]["url"] == "http://localhost:8000/#/targets"
    doc = call("fetch", id="object:M 31")
    assert doc["title"] == "M 31" and json.loads(doc["text"])["overall"]["frames"] == 4
    assert {x["id"] for x in call("search", query="frame_5")["results"]} == {"frame:5"}
    assert json.loads(call("fetch", id="frame:5")["text"])["id"] == 5
    assert json.loads(call("fetch", id=call("search", query="2026-05-14")["results"][0]["id"])["text"])["total"] == 2
    assert "Unknown id" in call.error("fetch", id="frame:x")
    assert call("search", query="zzzz")["results"] == []
    assert call("search", query="5")["results"][0]["id"] == "frame:5"
    call.error("fetch", id="frame:99999999999999999999")


def test_search_puts_the_exact_name_first(app, call):
    db = app.database.SessionLocal()
    for i, name in ((1, "M 3"), (2, "M 3"), (3, "Melotte 131"), (4, "V* RR Lyr"), (5, "M 31")):
        db.get(app.database.FitsFile, i).object = name
    db.commit()
    db.close()
    found = [r["id"] for r in call("search", query="m31")["results"]]
    assert found[0] == "object:M 31" and "object:M 3" not in found
    for query in ("M 31", "M 31 Ha", "M31 2024-05-13", "my M 31 data"):
        assert [r["id"] for r in call("search", query=query)["results"]][0] == "object:M 31", query
        assert "Melotte" not in str(call("search", query=query)), query
    assert call("fetch", id="object:V* RR Lyr")["title"] == "V* RR Lyr"


# ── Changing ──────────────────────────────────────────────────────────────────
def test_grading(call):
    r = call("grade_frames", filters={"frame_ids": [1, 2, 99]}, grade="rejected")
    assert (r["matched"], r["changed"], r["not_found"]) == (2, 2, [99])
    assert r["previous_grades"] == {"unmarked": [1], "accepted": [2]}
    assert ids(call("search_frames", filters={"grade": "rejected"})) == [1, 2, 4]
    assert call("grade_frames", filters={"frame_ids": [1]}, grade="rejected")["changed"] == 0
    assert call("grade_frames", filters={"frame_ids": [1]}, grade="unmarked")["changed"] == 1


def test_a_big_change_can_be_undone(app, call):
    db = app.database.SessionLocal()
    db.add_all([app.database.FitsFile(id=i, path=f"/x/{i}.fits", filename=f"{i}.fits", imagetyp="Light Frame",
                                      object="Big") for i in range(1000, 1600)])
    db.commit()
    db.close()
    r = call("grade_frames", filters={"object": ["Big"]}, grade="rejected", expected_count=600)
    assert r["previous_grades"] == {"unmarked": list(range(1000, 1600))}
    call("grade_frames", filters={"frame_ids": r["previous_grades"]["unmarked"]}, grade="unmarked")
    assert ids(call("search_frames", filters={"grade": "rejected"})) == [4]


def test_grading_a_selection_needs_the_right_count(call):
    bad = {"object": ["M31"], "where": "hfr > 3"}
    assert "expected_count=1" in call.error("grade_frames", filters=bad, grade="rejected")
    assert "not 7" in call.error("grade_frames", filters=bad, grade="rejected", expected_count=7)
    assert ids(call("search_frames", filters={"grade": "rejected"})) == [4]
    assert call("grade_frames", filters=bad, grade="rejected", expected_count=1)["previous_grades"] == {"unmarked": [3]}


def test_frame_ids_with_another_filter_still_need_a_count(call):
    assert "expected_count" in call.error("grade_frames", filters={"frame_ids": [1, 2], "where": "hfr > 0"}, grade="rejected")


def test_saved_queries(call):
    r = call("save_query", name="Good M31", folder="Mono/", expression="hfr < 3", object="M 31")
    assert r["folder"] == "Mono" and r["approved_frames"] == 2                 # the rejected frame 4 doesn't count
    q = r["id"]
    assert ids(call("search_frames", filters={"saved_query_id": q})) == [1, 2]
    assert "combined" in call.error("search_frames", filters={"saved_query_id": q, "object": ["M31"]})
    r = call("save_query", query_id=q, expression="hfr < 2.1")
    assert r["name"] == "Good M31" and r["query"]["object"] == "M 31" and r["approved_frames"] == 1
    assert "expression" in call.error("save_query", query_id=q, expression="hfr <").lower()
    assert "Expression" in call.error("save_query", query_id=q, expression="filter > 3")
    r = call("save_query", name="Loose names", object="m31", filter="h-alpha", camera="2600")
    assert (r["query"]["object"], r["query"]["filter"], r["query"]["instrume"]) == ("M 31", "Ha", "ZWO ASI2600MM Pro")
    assert r["approved_frames"] == 0 and "no frame matches" in r["note"]       # its only frame is rejected
    assert "M 31" in call.error("save_query", name="x", object="M 32")
    assert "one camera" in call.error("save_query", name="x", camera="M")       # both have an M
    call("delete_saved_query", query_id=r["id"])
    assert call("list_saved_queries")["queries"][0]["query"]["expression"] == "hfr < 2.1"
    assert call("fetch", id=f"query:{q}")["title"] == "Saved query Good M31"
    assert call("delete_saved_query", query_id=q)["deleted"] == "Good M31"
    assert "not found" in call.error("delete_saved_query", query_id=q)


def test_saved_queries_mean_the_target_that_was_asked_for(app, call):
    db = app.database.SessionLocal()
    for i, name, camera in ((1, "M 3", "Cam A"), (2, "M 31", "CamA"), (3, "NGC7023 panel 2", "Cam A"), (5, "M31 mosaic", "CamA")):
        db.get(app.database.FitsFile, i).object = name
        db.get(app.database.FitsFile, i).instrume = camera
    db.commit()
    db.close()
    r = call("save_query", name="a", object="M3")
    assert r["query"]["object"] == "M 3" and "2 targets: M 3, M 31" in r["note"]
    assert call("save_query", name="b", object="ngc7023")["approved_frames"] == 2
    assert "panel 1, NGC7023 panel 2" in call.error("save_query", name="c", object="NGC7023*")
    assert call("save_query", name="d", object="M31")["query"]["object"] == "M 31"
    assert call("save_query", name="e", camera="Cam A")["query"]["instrume"] == "Cam A"


def test_custom_targets(call):
    r = call("save_target", from_object="m31", notes="Andromeda")
    assert r["name"] == "m31" and r["ra"] == 10.68 and r["covered_by"]["frames"] == 4
    t = r["id"]
    r = call("save_target", target_id=t, name="Andromeda", radius_deg=2)
    assert (r["name"], r["ra"], r["radius_deg"], r["notes"]) == ("Andromeda", 10.68, 2, "Andromeda")
    assert ids(call("search_frames", filters={"target_id": t})) == [1, 2, 3, 4]
    assert call("get_target", target_id=t)["target"]["name"] == "Andromeda"
    assert call("list_targets", kind="custom")["targets"][0]["frames"] == 4
    assert "radius_deg" not in call("save_target", target_id=t, radius_deg=0)
    assert "coordinates" in call.error("save_target", from_object="M33")
    assert "needs a name" in call.error("save_target", name="X")
    call("delete_target", target_id=t)
    assert "no custom target" in call.error("search_frames", filters={"target_id": t})


def test_target_position_across_ra_zero(app, call):
    db = app.database.SessionLocal()
    for i, ra in ((1, 359.9), (2, 0.1), (3, 0.3)):
        db.get(app.database.FitsFile, i).wcs_ra = ra
        db.get(app.database.FitsFile, i).object = "Edge"
    db.commit()
    assert call("save_target", from_object="Edge")["ra"] == pytest.approx(0.1, abs=0.001)


def test_folders(app, call):
    new = app.tmp / "new"
    assert call.error("add_folder", path=str(new))
    new.mkdir()
    r = call("add_folder", path=str(new))
    assert r["scan"] == "queued" and app.jobs == [{"op": "scan", "path": str(new), "watched_path_id": r["id"]}]
    (app.lib / "sub").mkdir()
    assert "already covered" in call.error("add_folder", path=str(app.lib / "sub"))
    assert "outside" in call.error("add_folder", path=str(app.tmp.parent))
    assert call("remove_folder", folder_id=r["id"])["frames_forgotten"] == 0
    assert "expected_count=7" in call.error("remove_folder", folder_id=1)
    assert call("remove_folder", folder_id=1, expected_count=7)["frames_forgotten"] == 7
    assert call("get_overview")["frames"] == 0


def test_prune_spares_unreachable_folders(app, call):
    # Every file is missing, but so is everything else in the folder: an unmounted share
    r = call("prune_missing_files")
    assert r["missing"] == 0 and list(r["skipped_unreachable"].values()) == [7]
    (app.lib / "frame_1.fits").write_bytes(b"x")
    assert call("prune_missing_files")["missing"] == 6
    assert "expected_count=6" in call.error("prune_missing_files", dry_run=False)
    assert call("prune_missing_files", dry_run=False, expected_count=6)["removed"] == 6
    assert ids(call("search_frames", filters={"image_type": "any"})) == [1]


def test_jobs(app, call):
    call("scan_folders")
    call("reanalyze_frames")
    r = call("reanalyze_frames", scope="selection", filters={"object": ["M33"]})
    assert r["frames"] == 1
    assert [j["op"] for j in app.jobs] == ["scan", "reanalyze_all", "reanalyze"] and app.jobs[-1]["id"] == 5
    assert "scope='selection'" in call.error("reanalyze_frames", filters={"object": ["M33"]})
    assert "solver" in call.error("plate_solve_frames")
    app.monkeypatch.setattr(app.main, "_require_solver", lambda db: None)
    assert call("plate_solve_frames", scope="selection", filters={"frame_ids": [5, 6]})["frames"] == 2
    import jobqueue
    app.monkeypatch.setattr(jobqueue, "available", lambda: False)
    assert "Redis" in call.error("scan_folders")


def test_settings(call):
    assert "latitude" in call.error("update_settings", elevation_m=100)
    r = call("update_settings", latitude=48.1, longitude=11.5)
    assert r["site"] == {"lat": 48.1, "lon": 11.5, "elev": 0}
    assert call("update_settings", elevation_m=500)["site"] == {"lat": 48.1, "lon": 11.5, "elev": 500}


# ── Resources and prompts ─────────────────────────────────────────────────────
def test_resources_and_prompts(client):
    names = {r["uri"] for r in rpc(client, "resources/list").json()["result"]["resources"]}
    assert names == {"fitsql://reference/expressions", "fitsql://reference/fields"}
    read = lambda uri: rpc(client, "resources/read", {"uri": uri}).json()
    assert "median" in read("fitsql://reference/expressions")["result"]["contents"][0]["text"]
    assert json.loads(read("fitsql://frames/1")["result"]["contents"][0]["text"])["header"]["GAIN"] == 100
    assert "error" in read("fitsql://frames/99") and "error" in read("fitsql://frames/1/thumbnail")
    prompts = rpc(client, "prompts/list").json()["result"]["prompts"]
    assert {p["name"] for p in prompts} == {"review_session", "cull_frames", "plan_imaging"}
    r = rpc(client, "prompts/get", {"name": "cull_frames", "arguments": {"target": "M 31"}}).json()
    assert "M 31" in r["result"]["messages"][0]["content"]["text"]
