"""Libraries (server/kits.py): Python packages from the ManimKit repository whose objects and animations every
editor offers."""

import json
import os
import re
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
from manimator.server.kits import KitError, KitStore, check_package, object_name, read_folder, read_manifest
from manimator.server.session import OpError, Session
from manimator.server.web import WebConfig, WorkspaceStore
from tests.TestWeb import HEADERS

LIBRARIES = Path(__file__).resolve().parent / "Libraries"  # small libraries for the tests (Rings)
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


def raw(folder="Rings", **changes) -> dict[str, bytes]:
    """A library's folder as the repository holds it, with some files replaced (by path; None drops one).
    manifest_json: its manifest."""
    files = files_of(folder)
    for name, text in changes.items():
        name = "manifest.json" if name == "manifest_json" else name
        if text is None:
            files.pop(name, None)
        else:
            files[name] = text
    return {k: v.encode() for k, v in files.items()}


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


def renamed_raw(package_name: str, *classes: str) -> dict[str, bytes]:
    """The Rings library under another package name, its classes renamed in the code too."""
    m = json.loads(manifest(edit=renamed(package_name, *classes)))
    files = {f"{package_name}/{k.split('/', 1)[1]}" if k.startswith("rings/") else k: v for k, v in files_of().items()}
    for old, new in zip(["Ring", "Badge", "Pulse", "Wobble"], classes):
        files = {k: re.sub(rf"\b{old}\b", new, v) if k.endswith(".py") else v for k, v in files.items()}
    files["manifest.json"] = json.dumps(m)
    return {k: v.encode() for k, v in files.items()}


def unzip(data: bytes) -> dict[str, bytes]:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {n: z.read(n) for n in z.namelist()}


def from_github(store, folder="Rings", commit="1" * 40, files=None, **changes) -> str:
    """A library as if merged into its GitHub repository's Libraries/<folder> (server/github.py); returns its id."""
    files = files if files is not None else raw(folder if folder in ("Rings",) else "Rings", **changes)
    store.from_repo(REPO, folder, files, commit)
    package_name = json.loads(files["manifest.json"])["library"]["package"]
    return next(r[0] for r in store._q("SELECT kit_id FROM sources WHERE repo = ? AND folder = ?", (REPO, folder))
                if store.kit(r[0])["class"] == package_name)


def types(kid, version=1):
    """The Rings library version's types: (Ring, Badge, Pulse, Wobble)."""
    return tuple(kit_type(kid, version, c) for c in ("Ring", "Badge", "Pulse", "Wobble"))


def store_with_rings(tmp_path):
    store = KitStore(tmp_path)
    return store, from_github(store)


def anyone(store):
    """A Session that may add libraries as every visitor's editor may."""
    return Session(kits=lambda key: store.check_use(key))


# ---------------------------------------------------------------------- the package format


def test_the_test_library_is_a_valid_package():
    files = read_folder(raw())
    m = read_manifest(files["manifest.json"])
    check_package(files, m)
    assert m["library"] == {"package": "rings", "requires": ["networkx"]}
    assert m["classes"] == ["Ring", "Badge", "Pulse", "Wobble"]
    assert m["category"] == "Rings"  # no "category": the palette groups it by its name
    assert json.loads(manifest(category="Shapes & rings"))["category"] == "Shapes & rings"
    assert read_manifest(manifest(category="Shapes & rings"))["category"] == "Shapes & rings"
    assert [o["name"] for o in m["objects"]] == ["Ring", "Badge"]
    pulse, wobble = m["animations"]
    assert (pulse["only"], pulse["introducer"], pulse["run_time"]) == (["Ring"], True, 0.8)
    assert (wobble["only"], wobble["name"], wobble["run_time"]) == ([], "Wobble", 1.0)
    assert object_name("Molecule2D") == "molecule_2d" and object_name("BohrAtom") == "bohr_atom"


def _set(path, value):
    def edit(m):
        target = m
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
    return edit


@pytest.mark.parametrize("changes, edit, message", [
    ({"manimkit": 2}, None, "a library is a Python package"),
    ({"library": None}, None, "a library is a Python package"),
    ({"name": ""}, None, "give a name"),
    ({"extra": 1}, None, "unknown fields extra"),
    ({"description": "word " * 26}, None, "up to 25 words"),
    ({"category": "x" * 25}, None, "category"),
    ({}, _set(("library", "package"), "numpy"), "can't be 'numpy'"),
    ({}, _set(("library", "package"), "os"), "can't be 'os'"),
    ({}, _set(("library", "package"), "two words"), "the name scripts import it by"),
    ({}, _set(("library", "requires"), ["tensorflow"]), "can name only"),
    ({}, _set(("objects", 0, "class"), "Circle"), "already a Manim or Manimator name"),
    ({}, _set(("objects", 1, "class"), "Ring"), "already a Manim or Manimator name"),
    ({}, _set(("objects", 0, "params", 0, "name"), "name"), "lowercase Python name"),
    ({}, _set(("animations", 0, "only"), ["Nope"]), "must list classes from \"objects\""),
    ({}, _set(("animations", 0, "remover"), True), "can't both bring in and take away"),
    ({}, _set(("library", "package"), "Fonts"), "can't be 'Fonts'"),  # the Python download's own folders
    ({}, _set(("library", "package"), "assets"), "can't be 'assets'"),
    ({"objects": [], "animations": []}, None, "at least one class"),
], ids=["format", "no-library", "name", "extra", "long", "long-category", "numpy", "os", "spaces", "requires",
        "manim-name", "twice", "reserved-param", "only", "in-and-out", "download-folder", "download-folder-lower",
        "no-classes"])
def test_manifest_mistakes_are_explained(changes, edit, message):
    with pytest.raises(KitError, match=message):
        read_manifest(manifest(edit=edit, **changes))


def test_a_kept_library_without_classes_still_reads():
    """The editor uses a library only through its objects and animations, so a new one needs one; a version kept from
    when Code view scripts imported libraries may have none."""
    kept = read_manifest(manifest(objects=[], animations=[]), stored=True)
    assert kept["classes"] == [] and kept["library"]["package"] == "rings"
    animations_only = read_manifest(manifest(objects=[], edit=_set(("animations",), [{"class": "Wobble"}])))
    assert animations_only["classes"] == ["Wobble"]


@pytest.mark.parametrize("changes, message", [
    ({"rings/__init__.py": None}, "rings/__init__.py"),
    ({"other/x.py": ""}, "one package folder"),
    ({"rings/Broken.py": "def ("}, "syntax error"),
    ({"rings/Shapes.py": "from manim import *\n\nclass Ring(VGroup):\n    pass\n"}, "must define class Badge"),
])
def test_a_package_must_be_a_plain_python_package_with_its_classes(changes, message):
    with pytest.raises(KitError, match=message):
        files = read_folder(raw(**changes))
        check_package(files, read_manifest(files["manifest.json"]))


def test_files_a_package_cant_hold_are_left_out():
    files = read_folder(raw(**{"rings/x.exe": "", "rings/.hidden.py": "", "setup.py": ""}))
    assert not {"rings/x.exe", "rings/.hidden.py", "setup.py"} & set(files) and "rings/Shapes.py" in files


def test_a_package_file_may_be_up_to_two_megabytes():
    noise = __import__("base64").b64encode(os.urandom(1_400_000)).decode()
    assert "rings/Data/One.txt" in read_folder(raw(**{"rings/Data/One.txt": noise}))
    with pytest.raises(KitError, match="too large"):
        read_folder(raw(**{"rings/Data/Big.csv": "1," * (1024 * 1024 + 1)}))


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


def test_uploads_and_older_formats_are_deleted_when_the_store_opens(tmp_path):
    store, kid = store_with_rings(tmp_path)
    old = "a1b2c3d4e5f6"
    store._q("INSERT INTO kits (id, owner, owner_name, kind, class, name, created) VALUES (?, 'o', 'O', 'object', "
             "'Battery', 'Battery', 0)", (old,))
    store._q("INSERT INTO versions (kit_id, version, manifest, status, created) VALUES (?, 1, ?, 'public', 0)",
             (old, json.dumps({"manimkit": 2, "name": "Battery", "object": {"class": "Battery"}})))
    upload = "b1b2c3d4e5f6"  # one someone uploaded, from when people could
    store._q("INSERT INTO kits (id, owner, owner_name, kind, class, name, created) VALUES (?, 'u-1', 'Ada', 'library', "
             "'loops', 'loops', 0)", (upload,))
    store._q("INSERT INTO versions (kit_id, version, manifest, status, created) VALUES (?, 1, ?, 'private', 0)",
             (upload, manifest(edit=renamed("loops", "Loop", "Tag", "Grow", "Shake"))))
    (tmp_path / upload / "1").mkdir(parents=True)
    (tmp_path / old / "1").mkdir(parents=True)
    (tmp_path / old / "1" / "kit.js").write_text("export class Battery {}")
    store.close()
    again = KitStore(tmp_path)
    assert again.kit(old) is None and not (tmp_path / old).exists()
    assert again.kit(upload) is None and not (tmp_path / upload).exists()
    assert again.kit(kid)["class"] == "rings"
    again.close()


def test_code_plans_and_the_zip_use_the_package(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, badge, pulse, wobble = types(kid)
    s = Session(kits=lambda key: store.check_use(key))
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
    assert name == "RingsDemo.zip"
    assert {"RingsDemo/rings/__init__.py", "RingsDemo/rings/Shapes.py", "RingsDemo/rings/LICENSE.md"} <= set(files)
    assert files["RingsDemo/requirements.txt"].decode().splitlines()[1:] == ["networkx"]
    assert "from rings import Ring, Badge, Pulse, Wobble" in files["RingsDemo/Scenes.py"].decode()
    readme = files["RingsDemo/ReadMe.txt"].decode()
    assert "rings/             Rings 1.0 by SavithOnline (MIT)" in readme and "read their folders" in readme
    assert "the libraries it uses are in it" in readme
    assert "libraries also need" not in readme  # networkx comes with Manim
    with_pandas = [{**k, "requires": ["networkx", "pandas"]} for k in export.used_kits(s.project)]
    text = export.readme("Rings demo", s.project, [], [], with_pandas)
    assert "The libraries also need pandas, which that installs too." in text


def test_animations_play_only_on_the_objects_they_name(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, badge, pulse, wobble = types(kid)
    s = Session(kits=lambda key: store.check_use(key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    square = s.apply("add_mobject", {"scene_id": sid, "type": "Square"})
    with pytest.raises(OpError, match="Pulse plays only on Rings"):
        s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": square})
    s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r})
    s.apply("add_play_step", {"scene_id": sid, "anim": wobble, "target_id": square})  # any object


def test_an_unavailable_package_never_empties_a_project(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, _badge, pulse, _wobble = types(kid)
    s = Session(kits=lambda key: store.check_use(key))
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
    store.drop_missing(REPO, set())  # its folder left the repository: another one may bring a rings package now
    other = from_github(store, "Circles", files=raw())
    loops = from_github(store, "Loops", files=renamed_raw("loops", "Loop", "Tag", "Grow", "Shake"))
    s = Session(kits=lambda key: None)
    sid = s.project.scenes[0].id
    s.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    with pytest.raises(OpError, match="another library called"):
        s.apply("add_mobject", {"scene_id": sid, "type": types(other)[0]})
    s.apply("add_mobject", {"scene_id": sid, "type": types(kid)[1]})  # the same library's other object is fine
    s.apply("add_mobject", {"scene_id": sid, "type": kit_type(loops, 1, "Loop")})


def test_updating_keeps_settings_and_refuses_a_missing_animation(tmp_path):
    store, kid = store_with_rings(tmp_path)
    ring, _badge, pulse, _wobble = types(kid)
    s = Session(kits=lambda key: store.check_use(key))
    sid = s.project.scenes[0].id
    r = s.apply("add_mobject", {"scene_id": sid, "type": ring})
    s.apply("set_param", {"scene_id": sid, "mob_id": r, "name": "radius", "value": 3})
    step = s.apply("add_play_step", {"scene_id": sid, "anim": pulse, "target_id": r})
    s.apply("set_animation_param", {"scene_id": sid, "step": step, "index": 0, "name": "bounce", "value": 2.5})

    def more_settings(m):
        m["objects"][0]["params"].append({"name": "label", "kind": "str", "default": "AA"})
        m["objects"][0]["params"][0].update(max=2, default=1)  # radius 3 is past the new max
    from_github(store, commit="2" * 40, manifest_json=manifest(version="1.1", edit=more_settings))
    assert s.apply("update_kit", {"kit_id": kid, "version": 2}) == {"objects": 1, "animations": 1}
    item = s.project.scenes[0].mobjects[0]
    assert item.type == kit_type(kid, 2, "Ring") and item.params["radius"] == 2 and item.params["label"] == "AA"
    anim = s.project.scenes[0].steps[0].animations[0]
    assert anim.anim == kit_type(kid, 2, "Pulse") and anim.params["bounce"] == 2.5

    from_github(store, commit="3" * 40, manifest_json=manifest(version="1.2", animations=[]))
    before = s.project.to_dict()
    with pytest.raises(OpError, match="has no Pulse animation, and step 1 of Scene1 plays it"):
        s.apply("update_kit", {"kit_id": kid, "version": 3})
    assert s.project.to_dict() == before


def test_new_uses_take_the_newest_version_and_projects_keep_theirs(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = from_github(kits)
    sid = ws.session.project.scenes[0].id
    r = ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    from_github(kits, commit="2" * 40, manifest_json=manifest(version="1.1"))
    ws.session.apply("add_play_step", {"scene_id": sid, "anim": types(kid)[2], "target_id": r})  # its version's
    ws.create()
    sid = ws.session.project.scenes[0].id
    with pytest.raises(OpError, match=f"older version of Rings: .* newest version, kit:{kid}:2:Ring"):
        ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid)[0]})
    ws.session.apply("add_mobject", {"scene_id": sid, "type": types(kid, 2)[0]})
    kits.drop_missing(REPO, set())
    ws.create()
    with pytest.raises(OpError, match="Rings isn't offered any more"):
        ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid, 2)[0]})
    workspaces.close()
    kits.close()


def test_every_listed_library_is_everyones_and_nothing_else(tmp_path):
    store, kid = store_with_rings(tmp_path)
    loops = from_github(store, "Loops", files=renamed_raw("loops", "Loop", "Tag", "Grow", "Shake"))
    ring = types(kid)[0]
    assert [s.kit["class"] for s in store.usable()] == ["Loop", "Tag", "Grow", "Shake", "Ring", "Badge", "Pulse",
                                                       "Wobble"]  # by name: loops, then rings
    assert set(store.libraries()) == {"rings", "loops"} and store.libraries()["rings"]["author"] == "SavithOnline"
    s = anyone(store)
    s.apply("add_mobject", {"scene_id": s.project.scenes[0].id, "type": ring})
    plain = Session()
    with pytest.raises(OpError, match="aren't available"):
        plain.apply("add_mobject", {"scene_id": plain.project.scenes[0].id, "type": ring})
    with pytest.raises(OpError, match="doesn't exist"):
        store.check_use(kit_type(kid, 1, "Nope"))
    with pytest.raises(KitError, match="class of another library"):  # every editor offers both: no shared names
        from_github(store, "Rings2", files=renamed_raw("rings2", "Ring", "Tag2", "Grow2", "Shake2"))
    with pytest.raises(KitError, match="library called loops already"):
        from_github(store, "Loops2", files=renamed_raw("loops", "Loop3", "Tag3", "Grow3", "Shake3"))
    with pytest.raises(KitError, match="keep the package name rings"):
        from_github(store, "Rings", commit="2" * 40, files=renamed_raw("hoops", "Hoop", "Tag4", "Grow4", "Shake4"))
    assert store.drop_missing(REPO, {"Rings"}) == ["Loops"]
    assert [k["class"] for k in store.listed()] == ["rings"] and store.readable(loops, 1)
    assert MOBJECTS[kit_type(loops, 1, "Loop")].kit["class"] == "Loop"  # projects keep working
    assert ANIMATIONS[types(kid)[2]].kit["category"] == "Rings"


# ---------------------------------------------------------------------- the API


def client(tmp_path):
    return TestClient(create_app(web=WebConfig(data_dir=tmp_path)), base_url="http://localhost")


def test_the_palette_offers_every_library_to_everyone(tmp_path):
    c = client(tmp_path)
    kid = from_github(c.app.state.kits)
    specs = c.get("/api/kits/specs").json()
    assert [m["label"] for m in specs["mobjects"]] == ["Ring", "Badge"]
    ring = types(kid)[0]
    assert [(a["label"], a["only"]) for a in specs["animations"]] == [("Pulse", [ring]), ("Wobble", [])]
    assert specs["mobjects"][0]["kit"]["package"] == "rings" and specs["mobjects"][0]["kit"]["category"] == "Rings"
    files = c.get(f"/api/libraries/{kid}/1").json()
    assert files["package"] == "rings" and "rings/Shapes.py" in files["files"]
    assert c.get(f"/api/libraries/{kid}/9").status_code == 404
    for path in ("/api/kits", "/api/kits-gallery", f"/api/kits/{kid}", f"/api/kits/{kid}/demo", "/api/admin/kits"):
        assert c.get(path).status_code == 404, path  # no uploads, gallery, pages or reviews any more
    assert c.post("/api/kits", content=b"x", headers=HEADERS).status_code in (404, 405)


def test_the_sandbox_page_runs_locked_down(tmp_path):
    """The libraries' Python runs only in web/sandbox/: framed by this site alone, sandboxed even if opened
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
    assert guide.status_code == 301 and guide.headers["location"] == "/docs/libraries#writing"
    old = c.get("/docs/customizations", follow_redirects=False)
    assert old.status_code == 301 and old.headers["location"] == "/docs/libraries"
    assert '<h2 id="writing">' in c.get("/docs/libraries").text


def test_the_guest_mcp_cant_use_libraries(tmp_path):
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
    kid = from_github(store)
    for n, label in enumerate(("1.1", "1.2", "1.3"), start=2):
        from_github(store, commit=str(n) * 40, manifest_json=manifest(version=label))
    assert store.unneeded() == [(kid, 1), (kid, 2), (kid, 3)]
    loops = from_github(store, "Loops", files=renamed_raw("loops", "Loop", "Tag", "Grow", "Shake"))
    store.drop_missing(REPO, {"Rings"})
    assert [k for k in store.unneeded() if k[0] == loops] == [(loops, 1)]
    store._q("UPDATE versions SET status = 'taken_down' WHERE kit_id = ?", (kid,))  # from when that was possible
    assert store.unneeded() == [(loops, 1)]


def test_an_older_version_goes_for_good_once_no_project_or_undo_step_uses_it(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = from_github(kits)
    ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid)[0]})
    ws.flush_now()
    from_github(kits, commit="2" * 40, manifest_json=manifest(version="1.1"))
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


def test_a_removed_library_goes_with_the_last_project_that_used_it(tmp_path):
    kits, workspaces = kit_store_and_workspaces(tmp_path)
    ws, _ = workspaces.resolve(None, "1.1.1.1")
    kid = from_github(kits)
    ws.session.apply("add_mobject", {"scene_id": ws.session.project.scenes[0].id, "type": types(kid)[0]})
    kits.drop_missing(REPO, set())
    assert workspaces.prune_kits() == 0 and kits.kit(kid) is not None
    ws.delete(ws.current_id)
    assert workspaces.prune_kits() == 0 and workspaces.prune_kits() == 1
    assert kits.kit(kid) is None and not (tmp_path / "kits" / kid).exists()
    workspaces.close()
    kits.close()


def test_a_chat_means_the_projects_version_by_a_class_name(tmp_path):
    from manimator.server.McpScene import KitAccess, Rules, build_project

    store = KitStore(tmp_path)
    kid = from_github(store)
    from_github(store, commit="2" * 40, manifest_json=manifest(version="1.1"))
    used = Project.new()
    used.scenes[0].mobjects.append(ops.create_mobject(used.scenes[0], types(kid)[0]))
    usable = {s.kit["class"]: s.key for s in reversed(store.usable())}
    assert usable["Ring"] == types(kid, 2)[0]
    scene = {"objects": [{"name": "r", "type": "Ring"}], "steps": [{"play": [{"anim": "Pulse", "target": "r"}]}]}
    rules = Rules(kits=KitAccess(check=lambda key: store.check_use(key, key.startswith(f"kit:{kid}:1")),
                                 usable=usable, prefer=frozenset(ops.kit_types_in(used))))
    built = build_project(scene, rules).scenes[0]
    assert (built.mobjects[0].type, built.steps[0].animations[0].anim) == (types(kid)[0], types(kid)[2])
    store.close()
