"""The Code view is gone: the editor is visual only, and people who want to program download the project as Python.
Projects that have a script from when it existed keep it, and it comes along in their Python download, with its data
files and the customizations it imports."""

import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from manimator import export
from manimator.model.project import Project
from manimator.server.api import create_app
from manimator.server.session import OpError, Session
from manimator.server.web import WebConfig
from tests.TestKits import from_github

HEADERS = {"X-Manimator": "1"}
SCRIPT = "from manim import *\nfrom rings import Ring\n\n\nclass Rings(Scene):\n    def construct(self):\n" \
         "        self.add(Ring())\n"


@pytest.fixture
def cfg(tmp_path):
    return WebConfig(data_dir=tmp_path, max_upload_bytes=200_000, max_assets=5, asset_quota=1_000_000)


@pytest.fixture
def client(cfg):
    return TestClient(create_app(web=cfg), base_url="http://localhost")


def upload(client, name, data):
    return client.post(f"/api/upload?name={name}", content=data,
                       headers={**HEADERS, "Content-Type": "application/octet-stream"})


def unzip(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}


def test_the_code_view_and_its_requests_are_gone(client):
    for url in ("/api/code", "/api/code/kits", "/api/file/code.zip", "/api/file/export.py",
                "/static/sandbox/code.html", "/static/js/codeview.js", "/static/js/code/Recorder.js"):
        assert client.get(url).status_code == 404, url
    assert client.post("/api/code/kits", json={"code": "import rings"}, headers=HEADERS).status_code in (404, 405)
    for name, args in (("set_code", {"text": "x"}), ("add_code_file", {"name": "a.csv", "asset": "a-12345678.csv"}),
                       ("remove_code_file", {"name": "a.csv"}), ("rename_code_file", {"name": "a", "new_name": "b"})):
        res = client.post("/api/op", json={"op": name, "args": args}, headers=HEADERS)
        assert res.status_code == 400 and "Unknown operation" in res.json()["error"], name
    with pytest.raises(OpError):
        Session().apply("set_code", {"text": "x"})


def test_data_files_can_no_longer_be_uploaded(client):
    for name in ("points.csv", "data.json", "caffeine.mol", "tree.xml"):  # (uploads are rate limited)
        res = upload(client, name, b"x,y\n1,2\n")
        assert res.status_code == 400 and "PNG" in res.json()["error"], name
    assert client.get("/api/storage").json()["files"] == []


def test_a_project_keeps_its_script_as_it_was():
    assert "code" not in Project.new().to_dict()  # project files without a script look as before
    data = {**Project.new().to_dict(), "code": {"text": SCRIPT, "files": [{"name": "p.csv", "asset": "p-12345678.csv"},
                                                                      {"name": "", "asset": "x"}, "junk"]}}
    again = Project.from_dict(data)
    assert again.code == {"text": SCRIPT, "files": [{"name": "p.csv", "asset": "p-12345678.csv"}]}
    assert Project.from_dict(again.to_dict()).code == again.code
    assert export.script(again) == again.code
    assert export.script(Project.from_dict({**data, "code": {"text": "  \n", "files": []}})) is None  # empty: none


def test_the_python_download_brings_a_projects_script_with_its_data_files_and_libraries(cfg, tmp_path):
    app = create_app(web=cfg)
    c = TestClient(app, base_url="http://localhost")
    from_github(app.state.kits)  # the Rings library (package "rings")
    first = c.get("/api/state").json()["id"]
    # a data file kept from when the Code view let people upload them, and the script that reads it
    workspace = next((tmp_path / "workspaces").iterdir())
    (workspace / "assets").mkdir(exist_ok=True)
    (workspace / "assets" / "points-12345678.csv").write_bytes(b"x,y\n1,2\n")
    assert c.post("/api/file/new", headers=HEADERS).status_code == 200  # the first project is written to its file
    path = workspace / "projects" / f"{first}.manimator"
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["code"] = {"text": SCRIPT, "files": [{"name": "points.csv", "asset": "points-12345678.csv"},
                                               {"name": "../escape.csv", "asset": "points-12345678.csv"},
                                               {"name": "gone.csv", "asset": "gone-87654321.csv"}]}
    path.write_text(json.dumps(saved), encoding="utf-8")
    assert c.post("/api/projects/open", json={"id": first}, headers=HEADERS).status_code == 200

    files = unzip(c.get("/api/file/export.zip").content)
    root = "UntitledProject/"
    assert files[root + "CodeView/Script.py"].decode() == SCRIPT
    assert files[root + "CodeView/points.csv"] == b"x,y\n1,2\n"  # under the name the script opens it by
    assert {root + "CodeView/rings/__init__.py", root + "CodeView/rings/Shapes.py",
            root + "CodeView/rings/LICENSE.md"} <= set(files)
    assert not any("escape" in f or "gone" in f for f in files)  # only plain names, only files that exist
    assert not any(f.startswith(root + "rings/") for f in files)  # the scenes don't use it
    assert files[root + "requirements.txt"].decode() == f"{export.MANIM_REQUIREMENT}\nnetworkx\n"
    readme = files[root + "ReadMe.txt"].decode()
    assert "CodeView/          the script you wrote in the Code view, with its data files and libraries" in readme
    assert "cd CodeView" in readme and "Script.py" in readme
    assert "rings/             Rings 1.0 by SavithOnline (MIT)" in readme  # credited to its manifest's author

    # the kept data file is still listed in the storage and can be deleted
    storage = c.get("/api/storage").json()
    assert [(f["name"], f["kind"]) for f in storage["files"]] == [("points-12345678.csv", "data")]
    got = c.get("/api/assets/points-12345678.csv")
    assert got.status_code == 200 and got.headers["content-disposition"] == "attachment"
    assert c.post("/api/storage/delete", json={"name": "points-12345678.csv"}, headers=HEADERS).json()["files"] == []
    assert "UntitledProject/CodeView/points.csv" not in unzip(c.get("/api/file/export.zip").content)
