"""Customizations in the Code view and the gallery: scripts import a library by its name (server/kits.py)."""

import base64
import io
import os
import tarfile
import zipfile

from fastapi.testclient import TestClient

from manimator.export import imported_packages
from manimator.server.api import create_app
from manimator.server.github import read_archive
from manimator.server.kits import KitStore
from manimator.server.web import WebConfig
from tests.TestKits import REPO, SEND, files_of, manifest, package

HEADERS = {"X-Manimator": "1"}


def test_the_packages_a_script_imports():
    code = ("from manim import *\nfrom rings import *\nimport numpy as np, rings.Shapes as s\n"
            "  import os.path\nx = 'import nope'\n")
    assert imported_packages(code) == ["manim", "rings", "numpy", "os"]


def test_the_store_offers_scripts_the_newest_own_then_library_ones(tmp_path):
    store = KitStore(tmp_path)
    kid = store.add("owner-1", "Ada", package(), 5)["id"]
    store.add("owner-1", "Ada", package(manifest_json=manifest(version="1.1", edit=lambda m: m["library"].update(
        requires=[]))), 5, kid)
    assert store.libraries("owner-1") == {"rings": {"id": kid, "version": 2, "name": "Rings", "package": "rings",
                                                    "requires": [], "author": "Ada", "mine": True}}
    assert store.libraries("owner-2") == {}
    files = store.library_files(kid, 2)
    assert files["rings/Shapes.py"] == files_of()["rings/Shapes.py"] and files["rings/LICENSE.md"].startswith("MIT")
    assert "README.md" not in files and "manifest.json" not in files
    store.close()


def test_the_gallery_reads_libraries_from_the_repository(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        entries = {f"ManimKit-abc/Libraries/Rings/{k}": v for k, v in files_of().items()}
        entries["ManimKit-abc/Kits/Battery/kit.js"] = "export class Battery {}"  # the old kind: not read
        for name, text in entries.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    found = read_archive(buf.getvalue())
    assert list(found) == ["Rings"] and set(found["Rings"]) == set(files_of())
    store = KitStore(tmp_path)
    assert store.from_repo(REPO, "Rings", found["Rings"], "1" * 40) == "added"
    kit = store.gallery()[0]
    assert kit["kind"] == "library" and store.libraries("owner-1") == {}
    store.set_library("owner-1", kit["id"], True)
    assert store.libraries("owner-1")["rings"]["mine"] is False
    assert [s.kit["class"] for s in store.usable("owner-1")] == ["Ring", "Badge", "Pulse", "Wobble"]
    assert store.source(kit["id"], 1)["url"].endswith(f"/tree/{'1' * 40}/Libraries/Rings")
    assert store.from_repo(REPO, "Rings", found["Rings"], "2" * 40) == ""  # unchanged
    store.close()


def test_the_code_view_gets_the_libraries_its_script_imports(tmp_path):
    app = create_app(web=WebConfig(data_dir=tmp_path))
    client, other = TestClient(app, base_url="http://localhost"), TestClient(app, base_url="http://localhost")
    kit = client.post("/api/kits", content=package(), headers=SEND).json()["kit"]
    got = client.get(f"/api/libraries/{kit['id']}/1")
    assert got.status_code == 200 and "immutable" in got.headers["cache-control"]
    assert got.json()["package"] == "rings" and "rings/Shapes.py" in got.json()["files"]
    assert other.get(f"/api/libraries/{kit['id']}/1").status_code == 404  # someone else's private one

    def typed(code):
        return client.post("/api/code/kits", json={"code": code}, headers=HEADERS).json()

    assert typed("from manim import *\n") == {"libraries": [], "others": []}
    assert typed("from manim import *\nfrom rings import Ring\n")["libraries"] == [
        {"id": kit["id"], "version": 1, "package": "rings", "requires": ["networkx"]}]
    assert other.post("/api/code/kits", json={"code": "import rings"}, headers=HEADERS).json()["libraries"] == []
    code = "from manim import *\nfrom rings import *\n\nclass A(Scene):\n    def construct(self):\n        self.add(Ring())\n"
    assert client.post("/api/op", json={"op": "set_code", "args": {"text": code}}, headers=HEADERS).status_code == 200
    with zipfile.ZipFile(io.BytesIO(client.get("/api/file/code.zip").content)) as z:
        assert {"scene.py", "rings/__init__.py", "rings/Shapes.py", "rings/LICENSE.md", "requirements.txt"} \
            <= set(z.namelist())
        assert z.read("requirements.txt").decode() == "manim\nnetworkx\n"


def test_an_upload_may_be_larger_than_a_project(tmp_path):
    """The server refuses bodies over a project's size before reading them; a customization may be up to 4 MB."""
    client = TestClient(create_app(web=WebConfig(data_dir=tmp_path)), base_url="http://localhost")
    noise = lambda: base64.b64encode(os.urandom(1_400_000)).decode()  # noqa: E731 - text that hardly zips
    data = package(**{"rings/Data/One.txt": noise(), "rings/Data/Two.txt": noise()})
    assert 2 * 1024 * 1024 < len(data) < 4 * 1024 * 1024
    res = client.post("/api/kits", content=data, headers=SEND)
    assert res.status_code == 200, res.text
