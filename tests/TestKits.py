"""Customizations (server/kits.py): Python libraries whose objects and animations the editor offers."""

import io
import json
import os
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from manimator import codegen, export
from manimator.model import ops
from manimator.model.project import Project
from manimator.plan import scene_plan
from manimator.registry import ANIMATIONS, MOBJECTS
from manimator.registry.custom import UNAVAILABLE, kit_type
from manimator.server.api import create_app
from manimator.server.catalog import catalog
from manimator.server.kits import (
    KitError, KitStore, check_package, demo_project, object_name, read_manifest, read_package,
)
from manimator.server.session import OpError, Session
from manimator.server.web import WebConfig, WorkspaceStore
from tests.TestWeb import HEADERS

LIBRARIES = Path(__file__).resolve().parent / "Libraries"  # small libraries for the tests (Rings)
SEND = {**HEADERS, "Content-Type": "application/octet-stream"}
REPO = "ManimatorTechnologies/ManimKit"


def files_of(folder="Rings") -> dict[str, str]:
    root = folder if isinstance(folder, Path) else LIBRARIES / folder
    return {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8") for p in sorted(root.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts}


def manifest(folder="Rings", edit=None, **changes) -> str:
    """A library's manifest.json with top-level fields changed, then `edit(manifest)` (for the nested ones)."""
    m = json.loads(files_of(folder)["manifest.json"])
    m.update(changes)
    if edit is not None:
        edit(m)
    return json.dumps(m)


def package(folder="Rings", **changes) -> bytes:
    """A library as a .manimkit, with some files replaced (by path; None drops one). manifest_json: its manifest."""
    files = files_of(folder)
    for name, text in changes.items():
        name = "manifest.json" if name == "manifest_json" else name
        if text is None:
            files.pop(name, None)
        else:
            files[name] = text
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def renamed(package_name: str, *classes: str):
    """An edit giving the library another package name, and its classes (objects, then animations) other names."""
    def edit(m):
        m["library"]["package"] = m["name"] = package_name
        parts = [*m["objects"], *m["animations"]]
        old = [p["class"] for p in parts]
        for p, name in zip(parts, classes):
            p["class"] = name
        for a in m["animations"]:
            a["only"] = [dict(zip(old, [p["class"] for p in parts])).get(c, c) for c in a.get("only", [])]
    return edit


def renamed_package(package_name: str, *classes: str) -> bytes:
    """The Rings library under another package name, its classes renamed in the code too."""
    m = json.loads(manifest(edit=renamed(package_name, *classes)))
    files = {f"{package_name}/{k.split('/', 1)[1]}" if k.startswith("rings/") else k: v for k, v in files_of().items()}
    for old, new in zip(["Ring", "Badge", "Pulse", "Wobble"], classes):
        files = {k: re.sub(rf"\b{old}\b", new, v) if k.endswith(".py") else v for k, v in files.items()}
    files["manifest.json"] = json.dumps(m)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


def unzip(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n) for n in z.namelist()}


def from_github(store, folder="Rings", commit="1" * 40, **changes) -> str:
    """A library in the gallery, as if merged into its GitHub repository (server/github.py); returns its id."""
    files = {k: v.encode() for k, v in files_of(folder).items()}
    files.update({("manifest.json" if k == "manifest_json" else k): v.encode() for k, v in changes.items()})
    store.from_repo(REPO, folder if isinstance(folder, str) else folder.name, files, commit)
    package_name = json.loads(files["manifest.json"])["library"]["package"]
    return next(k["id"] for k in store.gallery() if k["class"] == package_name)


def types(kid, version=1):
    """The Rings library version's types: (Ring, Badge, Pulse, Wobble)."""
    return tuple(kit_type(kid, version, c) for c in ("Ring", "Badge", "Pulse", "Wobble"))


def store_with_rings(tmp_path):
    store = KitStore(tmp_path)
    kid = store.add("owner-1", "Ada", package(), 5)["id"]
    return store, kid


# ---------------------------------------------------------------------- the package format


def test_the_test_library_is_a_valid_package():
    files = read_package(package())
    m = read_manifest(files["manifest.json"])
    check_package(files, m)
    assert m["library"] == {"package": "rings", "requires": ["networkx"]}
    assert m["classes"] == ["Ring", "Badge", "Pulse", "Wobble"]
    assert [o["name"] for o in m["objects"]] == ["Ring", "Badge"]
    pulse, wobble = m["animations"]
    assert (pulse["only"], pulse["introducer"], pulse["run_time"]) == (["Ring"], True, 0.8)
    assert (wobble["only"], wobble["name"], wobble["run_time"]) == ([], "Wobble", 1.0)
    assert object_name("Molecule2D") == "molecule_2d" and object_name("BohrAtom") == "bohr_atom"


@pytest.mark.parametrize("data, message", [
    (b"", "empty"),
    (b"not a zip at all", "zip"),
    (b"x" * (4 * 1024 * 1024 + 1), "up to 4 MB"),
], ids=["empty", "not-zip", "too-big"])
def test_files_that_arent_packages_are_refused(data, message):
    with pytest.raises(KitError, match=message):
        read_package(data)


def _set(path, value):
    def edit(m):
        target = m
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return edit


@pytest.mark.parametrize("changes, edit, message", [
    ({"manimkit": 2}, None, "a customization is a Python library"),
    ({"library": None}, None, "a customization is a Python library"),
    ({"name": ""}, None, "give a name"),
    ({"extra": 1}, None, "unknown fields extra"),
    ({"description": "word " * 26}, None, "up to 25 words"),
    ({}, _set(("library", "package"), "numpy"), "can't be 'numpy'"),
    ({}, _set(("library", "package"), "os"), "can't be 'os'"),
    ({}, _set(("library", "package"), "two words"), "the name scripts import it by"),
    ({}, _set(("library", "requires"), ["tensorflow"]), "can name only"),
    ({}, _set(("objects", 0, "class"), "Circle"), "already a Manim or Manimator name"),
    ({}, _set(("objects", 1, "class"), "Ring"), "already a Manim or Manimator name"),
    ({}, _set(("objects", 0, "params", 0, "name"), "name"), "lowercase Python name"),
    ({}, _set(("animations", 0, "only"), ["Nope"]), "must list classes from \"objects\""),
    ({}, _set(("animations", 0, "remover"), True), "can't both bring in and take away"),
], ids=["format", "no-library", "name", "extra", "long", "numpy", "os", "spaces", "requires", "manim-name",
        "twice", "reserved-param", "only", "in-and-out"])
def test_manifest_mistakes_are_explained(changes, edit, message):
    with pytest.raises(KitError, match=message):
        read_manifest(manifest(edit=edit, **changes))


@pytest.mark.parametrize("changes, message", [
    ({"rings/__init__.py": None}, "rings/__init__.py"),
    ({"other/x.py": ""}, "one package folder"),
    ({"rings/x.exe": ""}, "Python and text data files"),
    ({"rings/.hidden.py": ""}, "plain file and folder names"),
    ({"rings/../x.py": ""}, "plain file and folder names"),
    ({"setup.py": ""}, "next to manifest.json"),
    ({"rings/Broken.py": "def ("}, "syntax error"),
    ({"rings/Shapes.py": "from manim import *\n\nclass Ring(VGroup):\n    pass\n"}, "must define class Badge"),
])
def test_a_package_must_be_a_plain_python_package_with_its_classes(changes, message):
    with pytest.raises(KitError, match=message):
        files = read_package(package(**changes))
        check_package(files, read_manifest(files["manifest.json"]))


def test_a_package_zipped_as_one_folder_reads_the_same():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files_of().items():
            z.writestr(f"Rings/{name}", text)
    assert read_package(buf.getvalue()) == read_package(package())


def test_a_package_may_be_up_to_four_megabytes():
    noise = __import__("base64").b64encode(os.urandom(1_400_000)).decode()
    files = read_package(package(**{"rings/Data/One.txt": noise}))
    assert "rings/Data/One.txt" in files
    with pytest.raises(KitError, match="too large"):
        read_package(package(**{"rings/Data/Big.csv": "1," * (1024 * 1024 + 1)}))


# ---------------------------------------------------------------------- the store and the editor


def test_custom_types_are_found_but_not_listed(tmp_path):
    before = (len(MOBJECTS), len(ANIMATIONS), json.dumps(catalog(), sort_keys=True))
    store, kid = store_with_rings(tmp_path)
    ring, badge, pulse, wobble = types(kid)
    assert MOBJECTS[ring].kit["class"] == "Ring" and MOBJECTS[ring].kit["package"] == "rings"
    assert MOBJECTS[badge].kit["title"] == "Badge" and MOBJECTS[ring].name == "ring"
    assert ANIMATIONS[pulse].call_name == "Pulse" and ANIMATIONS[pulse].introducer and ANIMATIONS[pulse].only == (ring,)
    assert ANIMATIONS[wobble].only == () and not ANIMATIONS[wobble].introducer
    assert all(p.emit_default for p in MOBJECTS[ring].params)  # the library's own defaults may differ
    assert [s.key for s in store.specs(kid, 1)] == [ring, badge, pulse, wobble]
    assert (len(MOBJECTS), len(ANIMATIONS), json.dumps(catalog(), sort_keys=True)) == before
    unknown = kit_type("0" * 12, 1, "Ring")
    assert unknown in MOBJECTS and MOBJECTS[unknown].blocked
    store.close()
    MOBJECTS.custom.pop(ring)
    KitStore(tmp_path).close()  # a server restart finds them again
    assert MOBJECTS[ring].kit["name"] == "Rings"


def test_older_formats_are_deleted_when_the_store_opens(tmp_path):
    store, kid = store_with_rings(tmp_path)
    old = "a1b2c3d4e5f6"
    store._q("INSERT INTO kits (id, owner, owner_name, kind, class, name, created) VALUES (?, 'o', 'O', 'object', "
             "'Battery', 'Battery', 0)", (old,))
    store._q("INSERT INTO versions (kit_id, version, manifest, status, created) VALUES (?, 1, ?, 'public', 0)",
             (old, json.dumps({"manimkit": 2, "name": "Battery", "object": {"class": "Battery"}})))
    store._q("INSERT INTO library (user, kit_id, added) VALUES ('owner-1', ?, 0)", (old,))
    (tmp_path / old / "1").mkdir(parents=True)
    (tmp_path / old / "1" / "kit.js").write_text("export class Battery {}")
    store.close()
    again = KitStore(tmp_path)
    assert again.kit(old) is None and not (tmp_path / old).exists() and again.library("owner-1") == []
    assert again.kit(kid)["class"] == "rings"
    again.close()


def test_code_plans_and_the_zip_use_the_package(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, badge, pulse, wobble = types(kid)
    s = Session(kits=lambda key: store.check_use("owner-1", 10, key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    s.apply("set_param", {"scene_id": sid, "mob_id": r, "name": "radius", "value": 2})
    b = s.apply("add_mobject", {"scene_id": sid, "type": badge})
    s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r})
    s.apply("add_play_step", {"scene_id": sid, "anim": wobble, "target_id": b})
    source = codegen.project_source(s.project)
    assert "from rings import Ring, Badge, Pulse, Wobble" in source
    assert 'ring = Ring(radius=2, tint=BLUE)' in source and 'badge = Badge(word="Hi")' in source
    assert "Pulse(ring, bounce=1.5)" in source and "Wobble(badge)" in source
    plan = scene_plan(s.project.scenes[0], s.project)
    assert plan["kits"][0] == {"type": ring, "class": "Ring", "kind": "object", "library": kid, "version": 1,
                               "package": "rings"}
    assert [k["class"] for k in plan["kits"]] == ["Ring", "Badge", "Pulse", "Wobble"]
    assert plan["objects"][0]["call"]["call"] == "Ring" and not plan["objects"][0]["error"]
    assert ops.screen_states(s.project.scenes[0])[0] == {b}  # Pulse brings the ring in, as declared
    name, data = export.export_zip(s.project, "Rings demo", lambda _n: None, store.library_files)
    files = unzip(data)
    assert {"Rings demo/rings/__init__.py", "Rings demo/rings/Shapes.py", "Rings demo/rings/LICENSE.md"} <= set(files)
    assert files["Rings demo/requirements.txt"].decode().splitlines()[1:] == ["networkx"]
    readme = files["Rings demo/README.txt"].decode()
    assert "rings/             Rings 1.0 by Ada (MIT)" in readme and "read their folders" in readme


def test_animations_play_only_on_the_objects_they_name(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, badge, pulse, wobble = types(kid)
    s = Session(kits=lambda key: store.check_use("owner-1", 10, key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    square = s.apply("add_mobject", {"scene_id": sid, "type": "Square"})
    with pytest.raises(OpError, match="Pulse plays only on Rings"):
        s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": square})
    s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r})
    s.apply("add_play_step", {"scene_id": sid, "anim": wobble, "target_id": square})  # any object


def test_only_the_owner_may_add_their_packages(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring = types(kid)[0]
    s = Session(kits=lambda key: store.check_use("someone-else", 10, key))
    with pytest.raises(OpError, match="isn't yours"):
        s.apply("add_mobject", {"scene_id": s.project.scenes[0].id, "type": ring})
    none = Session(kits=lambda key: store.check_use("owner-1", 0, key))
    with pytest.raises(OpError, match="aren't part of this plan"):
        none.apply("add_mobject", {"scene_id": none.project.scenes[0].id, "type": ring})
    plain = Session()
    with pytest.raises(OpError, match="aren't available"):
        plain.apply("add_mobject", {"scene_id": plain.project.scenes[0].id, "type": ring})
    with pytest.raises(OpError, match="doesn't exist"):
        store.check_use("owner-1", 10, kit_type(kid, 1, "Nope"))


def test_an_unavailable_package_never_empties_a_project(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, _badge, pulse, _wobble = types(kid)
    s = Session(kits=lambda key: store.check_use("owner-1", 10, key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    s.apply("set_param", {"scene_id": sid, "mob_id": r, "name": "radius", "value": 2})
    s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r, "index": 0})
    data = s.project.to_dict()
    MOBJECTS.custom.pop(ring)
    ANIMATIONS.custom.pop(pulse)
    try:
        loaded = Session()
        loaded.load(Project.from_dict(json.loads(json.dumps(data))))
        item = loaded.project.scenes[0].mobjects[0]
        assert item.type == ring and item.params["radius"] == 2
        plan = scene_plan(loaded.project.scenes[0], loaded.project)
        assert plan["objects"][0]["error"] == UNAVAILABLE and "kits" not in plan
        assert "VMobject()" in codegen.project_source(loaded.project)
    finally:
        KitStore(tmp_path).close()


def test_two_packages_with_one_class_or_package_cant_share_a_project(tmp_path):
    store, kid = store_with_rings(tmp_path)
    other = store.add("owner-2", "Bo", package(), 5)["id"]  # another author's rings
    loops = store.add("owner-3", "Cy", renamed_package("loops", "Loop", "Tag", "Grow", "Shake"), 5)["id"]
    s = Session(kits=lambda key: None)
    sid = s.project.scenes[0].id
    s.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    with pytest.raises(OpError, match="another customization called"):
        s.apply("add_mobject", {"scene_id": sid, "type": types(other)[0]})
    s.apply("add_mobject", {"scene_id": sid, "type": types(kid)[1]})  # the same library's other object is fine
    s.apply("add_mobject", {"scene_id": sid, "type": kit_type(loops, 1, "Loop")})


def test_versions_and_deleting(tmp_path):
    store, kid = store_with_rings(tmp_path)
    store.add("owner-1", "Ada", package(manifest_json=manifest(version="1.1", description="Now rounder")), 5, kid)
    assert [v["label"] for v in store.summary(store.kit(kid))["versions"]] == ["1.0", "1.1"]
    assert {s.key for s in store.usable("owner-1")} == set(types(kid, 2))
    assert ANIMATIONS[kit_type(kid, 2, "Pulse")].only == (kit_type(kid, 2, "Ring"),)
    with pytest.raises(KitError, match="another of your customizations' classes"):
        store.add("owner-1", "Ada", package(manifest_json=manifest(edit=renamed("loops"))), 5)
    with pytest.raises(KitError, match="customization called rings already"):
        store.add("owner-1", "Ada", package(manifest_json=manifest(edit=renamed("rings", "Loop", "Tag", "Grow", "Shake"))), 5)
    with pytest.raises(KitError, match="keep the package name rings"):
        store.add("owner-1", "Ada", renamed_package("loops", "Loop", "Tag", "Grow", "Shake"), 5, kid)
    with pytest.raises(KitError, match="isn't yours"):
        store.add("owner-2", "Bo", package(), 5, kid)
    with pytest.raises(KitError, match="up to 1 customization. "):
        store.add("owner-1", "Ada", renamed_package("loops", "Loop", "Tag", "Grow", "Shake"), 1)
    store.unlist("owner-1", kid)
    assert kid not in {k["id"] for k in store.owned("owner-1")}
    assert MOBJECTS[types(kid)[0]].kit["class"] == "Ring"  # projects keep working


def test_the_summary_lists_the_objects_and_animations(tmp_path):
    store, kid = store_with_rings(tmp_path)
    s = store.summary(store.kit(kid), "owner-1")
    assert (s["kind"], s["package"], s["requires"], s["type"], s["mine"]) == ("library", "rings", ["networkx"],
                                                                           types(kid)[0], True)
    assert [(o["class"], o["name"]) for o in s["objects"]] == [("Ring", "Ring"), ("Badge", "Badge")]
    assert [a["name"] for a in s["animations"]] == ["Pulse", "Wobble"]
    assert store.spec(kid, 1).key == types(kid)[0]


def test_demo_scenes_show_an_object_or_an_animation_on_it(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, _badge, pulse, wobble = types(kid)
    scene = demo_project(ring).scenes[0]
    assert [m.type for m in scene.mobjects] == [ring] and scene.steps[0].animations[0].anim == "FadeIn"
    scene = demo_project(pulse).scenes[0]
    assert [m.type for m in scene.mobjects] == [ring] and scene.steps[0].animations[0].anim == pulse
    assert [m.type for m in demo_project(wobble).scenes[0].mobjects] == ["Square"]


def test_updating_keeps_settings_and_refuses_a_missing_animation(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, _badge, pulse, _wobble = types(kid)
    s = Session(kits=lambda key: store.check_use("owner-1", 10, key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    s.apply("set_param", {"scene_id": sid, "mob_id": r, "name": "radius", "value": 3})
    step = s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r})
    s.apply("set_animation_param", {"scene_id": sid, "step": step, "index": 0, "name": "bounce", "value": 2.5})

    def more_settings(m):
        m["objects"][0]["params"].append({"name": "label", "kind": "str", "default": "AA"})
        m["objects"][0]["params"][0].update(max=2, default=1)  # radius 3 is past the new max
    store.add("owner-1", "Ada", package(manifest_json=manifest(version="1.1", edit=more_settings)), 5, kid)
    assert s.apply("update_kit", {"kit_id": kid, "version": 2}) == {"objects": 1, "animations": 1}
    item = s.project.scenes[0].mobjects[0]
    assert item.type == kit_type(kid, 2, "Ring") and item.params["radius"] == 2 and item.params["label"] == "AA"
    anim = s.project.scenes[0].steps[0].animations[0]
    assert anim.anim == kit_type(kid, 2, "Pulse") and anim.params["bounce"] == 2.5

    store.add("owner-1", "Ada", package(manifest_json=manifest(version="1.2", animations=[])), 5, kid)
    before = s.project.to_dict()
    with pytest.raises(OpError, match="has no Pulse animation, and step 1 of Scene1 plays it"):
        s.apply("update_kit", {"kit_id": kid, "version": 3})
    assert s.project.to_dict() == before


def test_new_uses_take_the_newest_version_and_projects_keep_theirs(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = kits.add(ws.owner_key, "Ada", package(), 5)["id"]
    sid = ws.session.project.scenes[0].id
    r = ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    kits.add(ws.owner_key, "Ada", package(manifest_json=manifest(version="1.1")), 5, kid)
    ws.session.apply("add_play_step", {"scene_id": sid, "anim": types(kid)[2], "target_id": r})  # its version's
    ws.create()
    sid = ws.session.project.scenes[0].id
    with pytest.raises(OpError, match=f"older version of Rings: .* newest version, kit:{kid}:2:Ring"):
        ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid, 2)[0]})
    kits.unlist(ws.owner_key, kid)
    ws.create()
    with pytest.raises(OpError, match="was deleted"):
        ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid, 2)[0]})
    workspaces.close()
    kits.close()


# ---------------------------------------------------------------------- the API


def client(tmp_path):
    return TestClient(create_app(web=WebConfig(data_dir=tmp_path)), base_url="http://localhost")


def test_without_accounts_everyone_can_make_them(tmp_path):
    c = client(tmp_path)
    res = c.post("/api/kits", content=package(), headers=SEND)
    assert res.status_code == 200, res.text
    kit = res.json()["kit"]
    assert (kit["kind"], kit["package"]) == ("library", "rings")
    specs = c.get("/api/kits/specs").json()
    assert [m["label"] for m in specs["mobjects"]] == ["Ring", "Badge"]
    assert [(a["label"], a["only"]) for a in specs["animations"]] == [("Pulse", [kit["type"]]), ("Wobble", [])]
    assert specs["mobjects"][0]["kit"]["package"] == "rings"
    assert c.get("/api/kits").json()["limit"] == 100
    old = io.BytesIO()
    with zipfile.ZipFile(old, "w") as z:
        z.writestr("manifest.json", json.dumps({"manimkit": 2, "name": "Battery", "object": {"class": "Battery"}}))
        z.writestr("kit.js", "export class Battery {}")
    refused = c.post("/api/kits", content=old.getvalue(), headers=SEND)
    assert refused.status_code == 400 and "kit.js" in refused.json()["error"]


def test_a_customizations_page_lists_its_parts_and_the_demo_plays_them(tmp_path):
    c = client(tmp_path)
    kit = c.post("/api/kits", content=package(), headers=SEND).json()["kit"]
    page = c.get(f"/api/kits/{kit['id']}").json()
    assert page["license"] == "MIT" and page["readme"].startswith("# Rings")
    ring, badge, pulse, wobble = page["parts"]
    assert (ring["kind"], ring["name"], ring["class"]) == ("object", "Ring", "Ring")
    assert [s["name"] for s in ring["settings"]] == ["radius", "tint"]
    assert (pulse["kind"], pulse["name"], pulse["introducer"], pulse["runTime"]) == ("animation", "Pulse", True, 0.8)
    plan = c.get(f"/api/kits/{kit['id']}/demo").json()["plan"]
    assert [k["class"] for k in plan["kits"]] == ["Ring"]
    plan = c.get(f"/api/kits/{kit['id']}/demo?anim=Pulse").json()["plan"]
    assert [k["class"] for k in plan["kits"]] == ["Ring", "Pulse"]
    assert c.get(f"/api/kits/{kit['id']}/demo?anim=Nope").status_code == 404
    still = c.get(f"/api/kits/{kit['id']}/demo?still=1").json()["plan"]
    assert [s["kind"] for s in still["steps"]] == ["wait"]
    files = c.get(f"/api/libraries/{kit['id']}/1").json()
    assert files["package"] == "rings" and "rings/Shapes.py" in files["files"]
    assert c.get(f"/api/kits/{kit['id']}/1/manifest.json").status_code == 404  # no file route any more


def test_the_author_changes_the_description_until_a_new_manifest_brings_another(tmp_path):
    c = client(tmp_path)
    kit = c.post("/api/kits", content=package(), headers=SEND).json()["kit"]
    describe = lambda text: c.post(f"/api/kits/{kit['id']}/describe", json={"description": text}, headers=HEADERS)  # noqa: E731
    assert describe("  Round   things.  ").json()["kits"][0]["description"] == "Round things."
    assert describe("word " * 26).status_code == 400
    c.post(f"/api/kits/{kit['id']}/versions", content=package(manifest_json=manifest(version="1.1")), headers=SEND)
    assert c.get("/api/kits").json()["kits"][0]["description"] == "Round things."
    c.post(f"/api/kits/{kit['id']}/versions", content=package(manifest_json=manifest(
        version="1.2", description="Rounder.")), headers=SEND)
    assert c.get("/api/kits").json()["kits"][0]["description"] == "Rounder."


def test_the_sandbox_page_runs_locked_down(tmp_path):
    """Customizations' Python runs only in web/sandbox/: framed by this site alone, sandboxed even if opened
    directly, allowed the site's /static/ files, Pyodide and PubChem (not the site's API, not other sites)."""
    c = client(tmp_path)
    res = c.get("/static/sandbox/engine.html")
    csp = res.headers["content-security-policy"]
    pyodide = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/"
    assert res.status_code == 200 and res.headers["x-frame-options"] == "SAMEORIGIN"
    assert "sandbox allow-scripts" in csp and "frame-ancestors http://localhost;" in csp
    assert f"script-src http://localhost/static/ {pyodide} 'wasm-unsafe-eval';" in csp
    assert f"connect-src http://localhost/static/ {pyodide} https://pubchem.ncbi.nlm.nih.gov/rest/pug/;" in csp
    assert "blob:" not in csp.split("img-src")[0] and "importmap" not in res.text
    app_page = c.get("/app")
    assert app_page.headers["x-frame-options"] == "DENY"
    guide = c.get("/manimkit", follow_redirects=False)
    assert guide.status_code == 301 and guide.headers["location"] == "/docs/customizations#writing"
    assert '<h2 id="writing">' in c.get("/docs/customizations").text


def test_the_guest_mcp_cant_use_customizations(tmp_path):
    from manimator.server.McpScene import SceneSpecError, build_project

    store, kid = store_with_rings(tmp_path)
    with pytest.raises(SceneSpecError, match="signed in to the user's account"):
        build_project({"objects": [{"name": "r", "type": types(kid)[0]}], "steps": []})


# ---------------------------------------------------------------------- letting old versions go


def kit_store_and_workspaces(tmp_path):
    kits = KitStore(tmp_path / "kits")
    return kits, WorkspaceStore(WebConfig(data_dir=tmp_path), sweep_every=3600, kits=kits)


def test_only_versions_nothing_offers_any_more_may_go(tmp_path):
    store = KitStore(tmp_path)
    kid = store.add("owner-1", "Ada", package(), 5)["id"]
    for label in ("1.1", "1.2", "1.3"):
        store.add("owner-1", "Ada", package(manifest_json=manifest(version=label)), 5, kid)
    assert store.unneeded() == [(kid, 1), (kid, 2), (kid, 3)]
    gallery = from_github(store)
    from_github(store, commit="2" * 40, manifest_json=manifest(version="1.1"))
    assert [k for k in store.unneeded() if k[0] == gallery] == [(gallery, 1)]
    store.take_down(kid)
    assert store.unneeded() == [(gallery, 1)]


def test_an_older_version_goes_for_good_once_no_project_or_undo_step_uses_it(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = kits.add(ws.owner_key, "Ada", package(), 5)["id"]
    ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid)[0]})
    ws.flush_now()
    kits.add(ws.owner_key, "Ada", package(manifest_json=manifest(version="1.1")), 5, kid)
    assert workspaces.prune_kits() == 0
    ws.session.apply("update_kit", {"kit_id": kid, "version": 2})
    ws.save_soon()
    ws.flush_now()
    assert workspaces.prune_kits() == 0  # undo can still bring it back
    ws.create()
    assert workspaces.prune_kits() == 0 and workspaces.prune_kits() == 1
    assert [v["version"] for v in kits.versions(kid)] == [2]
    assert not (tmp_path / "kits" / kid / "1").exists() and types(kid)[0] not in MOBJECTS.custom
    workspaces.close()
    kits.close()


def test_a_deleted_customization_goes_with_the_last_project_that_used_it(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = kits.add(ws.owner_key, "Ada", package(), 5)["id"]
    ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid)[0]})
    kits.unlist(ws.owner_key, kid)
    assert workspaces.prune_kits() == 0 and kits.kit(kid) is not None
    ws.delete(ws.current_id)
    assert workspaces.prune_kits() == 0 and workspaces.prune_kits() == 1
    assert kits.kit(kid) is None and not (tmp_path / "kits" / kid).exists()
    workspaces.close()
    kits.close()


def test_a_chat_means_the_projects_version_by_a_class_name(tmp_path):
    from manimator.server.McpScene import KitAccess, Rules, build_project

    store = KitStore(tmp_path)
    kid = store.add("owner-1", "Ada", package(), 5)["id"]
    store.add("owner-1", "Ada", package(manifest_json=manifest(version="1.1")), 5, kid)
    used = Project.new()
    used.scenes[0].mobjects.append(ops.create_mobject(used.scenes[0], types(kid)[0]))
    usable = {s.kit["class"]: s.key for s in reversed(store.usable("owner-1"))}
    assert usable["Ring"] == types(kid, 2)[0]
    scene = {"objects": [{"name": "r", "type": "Ring"}], "steps": [{"play": [{"anim": "Pulse", "target": "r"}]}]}
    rules = Rules(kits=KitAccess(check=lambda key: store.check_use("owner-1", 5, key, key.startswith(f"kit:{kid}:1")),
                                 usable=usable, prefer=frozenset(ops.kit_types_in(used))))
    built = build_project(scene, rules).scenes[0]
    assert (built.mobjects[0].type, built.steps[0].animations[0].anim) == (types(kid)[0], types(kid)[2])
    store.close()
