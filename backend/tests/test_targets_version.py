"""Targets opened as Selector expressions, and the version shown in the UI."""
import json
import subprocess
import sys

import pytest

import version

SHA, OTHER = "94f21a0" + "0" * 33, "b" * 40


def query(client, expression):
    r = client.post("/api/query", json={"expression": expression, "per_page": 100})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.mark.parametrize("name", ["M 31", "Barnard's Loop", 'The "Eye"', """B'33" x""", "a\\b", "Sh2-101 && !x", "100%", "Größe (1/2)"])
def test_an_object_target_opens_as_its_frames(app, client, name):
    db = app.database.SessionLocal()
    for i, obj in enumerate([name, name, name + " panel 2", "x " + name]):
        db.add(app.database.FitsFile(path=f"/t{i}.fits", filename=f"t{i}", imagetyp="Light Frame", object=obj, exptime=60.0))
    db.add(app.database.FitsFile(path="/dark.fits", filename="dark", imagetyp="Dark Frame", object=name))
    db.commit()
    db.close()
    target = next(t for t in client.get("/api/targets").json()["targets"] if t["object"] == name)
    assert query(client, target["expression"])["approved"] == target["frames"]


@pytest.mark.parametrize("radius", [None, 2.5])
@pytest.mark.parametrize("ra", [0.1, 314.0])
def test_a_custom_target_opens_as_its_frames(app, client, ra, radius):
    db = app.database.SessionLocal()
    for i in range(12):                     # a row of frames; some solved and rotated, some with header coordinates only
        where = {"wcs_ra": (ra + i / 2) % 360, "wcs_dec": -44.0, "wcs_rotation": 30.0 * i} if i % 2 else \
            {"ra": (ra + i / 2) % 360, "dec": -44.0}
        db.add(app.database.FitsFile(path=f"/c{i}.fits", filename=f"c{i}", imagetyp="Light Frame", object="x", exptime=60.0,
                                     fov_w=2.0, fov_h=1.0, **where))
    db.commit()
    db.close()
    client.post("/api/user-targets", json={"name": "T", "ra": ra, "dec": -44.1, "radius_deg": radius})
    t = client.get("/api/user-targets").json()["targets"][0]
    assert 0 < t["frames"] == query(client, t["expression"])["approved"] < 12
    assert query(client, t["expression"] + " && object == 'nothing'")["approved"] == 0         # can be refined


def test_expressions_stay_out_of_the_public_api(client):
    assert "expression" not in client.get("/api/v1/targets").json()["targets"][0]


def git_dir(tmp_path, head, **files):
    git = tmp_path / ".git"
    for name, text in {"HEAD": head, **files}.items():
        (git / name).parent.mkdir(parents=True, exist_ok=True)
        (git / name).write_text(text + "\n")
    return git


@pytest.mark.parametrize("head,files,expected", [
    (SHA, {}, SHA),                                                                              # CI checks out a commit
    ("ref: refs/heads/main", {"refs/heads/main": SHA, "packed-refs": f"{OTHER} refs/heads/main"}, SHA),
    ("ref: refs/heads/main", {"packed-refs": f"# pack-refs\n{OTHER} refs/heads/main2\n{SHA} refs/heads/main\n^{OTHER}"}, SHA),
    ("ref: refs/heads/new", {}, None), ("ref: refs/heads/new", {"packed-refs": ""}, None), ("nonsense", {}, None)])
def test_commit(tmp_path, head, files, expected):
    assert version.commit(git_dir(tmp_path, head, **files)) == expected
    assert version.commit(tmp_path / "none") is None


def test_the_docker_build_saves_the_commit(tmp_path):
    script = tmp_path / "app" / "version.py"
    script.parent.mkdir()
    script.write_text(open(version.__file__, encoding="utf-8").read(), encoding="utf-8")
    show = [sys.executable, "-c", "import json, version; print(json.dumps(version.load()))"]
    assert json.loads(subprocess.check_output(show, cwd=script.parent))["url"] is None
    subprocess.check_call([sys.executable, str(script), str(git_dir(tmp_path / "src", SHA))])
    v = json.loads(subprocess.check_output(show, cwd=script.parent))
    assert v["short"] == "94f21a0" and v["url"].endswith("/bortleorg/fitsql/commit/" + SHA) and v["built"]


def test_version_route(client):
    assert set(client.get("/api/version").json()) == {"commit", "short", "url", "built"}
