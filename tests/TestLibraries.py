"""Libraries (server/kits.py): read from the repository, the files the editor's sandbox loads, and the libraries a
script from the old Code view gets in its Python download."""

import io
import tarfile

import pytest

from fastapi.testclient import TestClient

from manimator.export import imported_packages
from manimator.server.api import create_app
from manimator.server.github import read_archive
from manimator.server.kits import KitError, KitStore
from manimator.server.web import WebConfig
from tests.TestKits import REPO, files_of, from_github, manifest, raw


def test_the_packages_a_script_imports():
    code = ("from manim import *\nfrom rings import *\nimport numpy as np, rings.Shapes as s\n"
            "  import os.path\nx = 'import nope'\n")
    assert imported_packages(code) == ["manim", "rings", "numpy", "os"]


def test_the_store_offers_scripts_each_librarys_newest_version(tmp_path):
    store = KitStore(tmp_path)
    kid = from_github(store)
    from_github(store, commit="2" * 40, manifest_json=manifest(version="1.1", edit=lambda m: m["library"].update(
        requires=[])))
    assert store.libraries() == {"rings": {"id": kid, "version": 2, "name": "Rings", "package": "rings",
                                           "requires": [], "author": "SavithOnline"}}
    files = store.library_files(kid, 2)
    assert files["rings/Shapes.py"] == files_of()["rings/Shapes.py"] and files["rings/LICENSE.md"].startswith("MIT")
    assert "README.md" not in files and "manifest.json" not in files
    store.close()


def test_libraries_are_read_from_the_repository(tmp_path):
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
    kit = store.listed()[0]
    assert kit["kind"] == "library" and list(store.libraries()) == ["rings"]
    assert [s.kit["class"] for s in store.usable()] == ["Ring", "Badge", "Pulse", "Wobble"]
    assert store.from_repo(REPO, "Rings", found["Rings"], "2" * 40) == ""  # unchanged
    store.close()


def test_the_editors_sandbox_gets_a_librarys_files(tmp_path):
    app = create_app(web=WebConfig(data_dir=tmp_path))
    client, other = TestClient(app, base_url="http://localhost"), TestClient(app, base_url="http://localhost")
    kid = from_github(app.state.kits)
    got = client.get(f"/api/libraries/{kid}/1")
    assert got.status_code == 200 and "immutable" in got.headers["cache-control"]
    assert got.json()["package"] == "rings" and "rings/Shapes.py" in got.json()["files"]
    assert got.json()["requires"] == ["networkx"]
    assert other.get(f"/api/libraries/{kid}/1").json() == got.json()  # everyone's


def test_a_library_can_give_its_objects_icons(tmp_path):
    store = KitStore(tmp_path)
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 96 96"><circle cx="48" cy="48" r="30"/></svg>'
    kid = from_github(store, **{"Icons/Ring.svg": svg})
    icons = {s.kit["class"]: s.kit.get("icon") for s in store.usable()}
    assert icons["Ring"].startswith("data:image/svg+xml;base64,") and icons["Badge"] is None
    assert "Icons/Ring.svg" not in store.library_files(kid, 1)  # not part of the package
    with pytest.raises(KitError, match="object class"):  # named after no object
        store.from_repo(REPO, "Rings", raw(**{"Icons/Pulse.svg": svg}), "2" * 40)
    with pytest.raises(KitError, match="SVG"):
        store.from_repo(REPO, "Rings", raw(**{"Icons/Badge.svg": "hello"}), "3" * 40)
    store.close()
