"""Presentations (scenes of a project in any order, with videos kept in the browser between them), saved copies on the
server, and the storage bar."""

import pytest
from fastapi.testclient import TestClient

from manimator.server import api as api_module
from manimator.server.web import WebConfig
from tests.TestWeb import HEADERS

MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 2000
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 2000


@pytest.fixture
def cfg(tmp_path):
    return WebConfig(data_dir=tmp_path)


@pytest.fixture
def app(cfg):
    return api_module.create_app(web=cfg)


def browser(app):
    c = TestClient(app, base_url="http://localhost")
    c.get("/app")
    return c


def account(app):  # without accounts (as here) everyone may make presentations; with them, accounts only
    return browser(app)


def post(c, url, body=None):
    res = c.post(url, json=body or {}, headers=HEADERS)
    assert res.status_code == 200, res.text
    return res.json()


def op(c, op_name, /, **args):
    return post(c, "/api/op", {"op": op_name, "args": args})["result"]


def upload(c, name, data):
    return c.post(f"/api/upload?name={name}", content=data, headers={**HEADERS, "Content-Type": "application/octet-stream"})


def two_scene_project(c) -> str:
    sid = c.get("/api/state").json()["project"]["scenes"][0]["id"]
    circle = op(c, "add_mobject", scene_id=sid, type="Circle")
    op(c, "add_play_step", scene_id=sid, anim="Create", target_id=circle)
    op(c, "add_scene")
    return c.get("/api/state").json()["id"]


SEND = {**HEADERS, "Content-Type": "application/octet-stream"}
VIDEO_ID = "0123456789abcdef"


def local_video(name="intro clip.mp4", size=1234, vid=VIDEO_ID):
    return {"kind": "video", "local": vid, "name": name, "size": size}


def save_copy(c, prid, items=(("scene", "Scene1", MP4, "mp4"), ("video", "clip.webm", WEBM, "webm"))):
    sid = post(c, "/api/saved", {"from": prid})["id"]
    for kind, name, data, ext in items:
        res = c.post(f"/api/saved/{sid}/items?kind={kind}&name={name}&ext={ext}", content=data, headers=SEND)
        assert res.status_code == 200, res.text
    post(c, f"/api/saved/{sid}/done")
    return sid


def test_a_presentation_starts_with_the_projects_scenes_and_can_be_reordered(app):
    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    assert p["name"] == p["project_name"] and p["project"] == pid and [i["kind"] for i in p["items"]] == ["scene", "scene"]
    assert [s["name"] for s in p["scenes"]] == ["Scene1", "Scene2"]
    first, second = p["items"]
    items = [second, local_video(), first, {"kind": "scene", "scene": first["scene"]}]
    p = post(c, f"/api/presentations/{p['id']}", {"items": items, "name": "Talk, again"})
    assert [(i["kind"], i["name"]) for i in p["items"]] == [("scene", "Scene2"), ("video", "intro clip.mp4"),
                                                            ("scene", "Scene1"), ("scene", "Scene1")]
    assert p["items"][1]["local"] == VIDEO_ID and p["items"][1]["size"] == 1234
    assert p["name"] == "Talk, again" and all(len(i["id"]) == 8 for i in p["items"])
    listed = c.get("/api/presentations").json()["presentations"]
    assert listed[0]["items"] == 4 and listed[0]["videos"] == 1 and listed[0]["project_name"]
    for bad in ({"kind": "video", "file": "nope.mp4"}, local_video(vid="../../etc"), local_video(size=-1)):
        res = c.post(f"/api/presentations/{p['id']}", json={"items": [bad]}, headers=HEADERS)
        assert res.status_code == 400


def test_playing_gives_plans_to_render_and_videos_kept_in_the_browser(app):
    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    post(c, f"/api/presentations/{p['id']}", {"items": [*p["items"], local_video("clip.webm")]})
    play = c.get(f"/api/presentations/{p['id']}/play").json()
    assert "mode" not in play and play["project"] == pid
    assert [i["kind"] for i in play["items"]] == ["scene", "scene", "video"]
    scene = play["items"][0]
    assert scene["plan"]["scene"]["name"] == "Scene1" and len(scene["hash"]) == 16 and "render" not in scene
    assert play["items"][2] == {"id": play["items"][2]["id"], "kind": "video", "name": "clip.webm", "local": VIDEO_ID,
                                "size": 1234}
    # the scene changes: its hash does, so the browser renders it again
    mob = c.get("/api/state").json()["project"]["scenes"][0]["mobjects"][0]["id"]
    op(c, "set_param", scene_id=scene["scene"], mob_id=mob, name="radius", value=2)
    assert c.get(f"/api/presentations/{p['id']}/play").json()["items"][0]["hash"] != scene["hash"]
    assert c.get("/api/prefs").status_code == 404  # the playback setting is gone


def test_videos_are_never_uploaded(app):
    c = account(app)
    res = upload(c, "clip.mp4", MP4)
    assert res.status_code == 400 and "browser" in res.json()["error"]


def test_a_saved_copy_is_a_card_of_its_own_that_plays_from_the_server(app):
    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    sid = post(c, "/api/saved", {"from": p["id"]})["id"]
    assert all(not x.get("saved") for x in c.get("/api/presentations").json()["presentations"])  # not until done
    bad = c.post(f"/api/saved/{sid}/items?kind=scene&name=Scene1&ext=mp4", content=b"not a video" * 10, headers=SEND)
    assert bad.status_code == 400
    assert c.post(f"/api/saved/{sid}/items?kind=scene&name=S&ext=exe", content=MP4, headers=SEND).status_code == 400
    for kind, name, data, ext in (("scene", "Scene1", MP4, "mp4"), ("video", "clip.webm", WEBM, "webm")):
        assert c.post(f"/api/saved/{sid}/items?kind={kind}&name={name}&ext={ext}", content=data,
                      headers=SEND).status_code == 200
    post(c, f"/api/saved/{sid}/done")
    assert c.post(f"/api/saved/{sid}/items?kind=scene&name=S&ext=mp4", content=MP4, headers=SEND).status_code == 400
    listed = c.get("/api/presentations").json()["presentations"]
    card = next(x for x in listed if x.get("saved"))
    assert card["id"] == sid and card["name"] == p["name"] and card["items"] == 2 and card["videos"] == 1
    assert card["size"] == len(MP4) + len(WEBM) and card["project"] == pid
    assert len([x for x in listed if not x.get("saved")]) == 1  # the project's own presentation stays
    play = c.get(f"/api/saved/{sid}/play").json()
    assert [(i["kind"], i["name"]) for i in play["items"]] == [("video", "Scene1"), ("video", "clip.webm")]
    for item, data in zip(play["items"], (MP4, WEBM)):
        got = c.get(item["url"], headers={"Range": "bytes=0-99"})
        assert got.status_code == 206 and got.content == data[:100]  # a video player can seek
        assert got.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert c.get(f"/api/saved/{sid}/saved.json").status_code == 404
    assert c.get(f"/api/saved/{sid}/9.mp4").headers["cache-control"] == "no-store"
    post(c, f"/api/saved/{sid}", {"name": "Fixed talk"})
    assert next(x for x in c.get("/api/presentations").json()["presentations"] if x.get("saved"))["name"] == "Fixed talk"
    post(c, f"/api/saved/{sid}/delete")
    assert not any(x.get("saved") for x in c.get("/api/presentations").json()["presentations"])
    assert c.get(play["items"][0]["url"]).status_code == 404


def test_the_storage_bar_counts_pictures_and_saved_copies_not_projects(app):
    from tests.TestWeb import png

    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    picture = upload(c, "dot.png", png()).json()["name"]
    sid = save_copy(c, p["id"])
    s = c.get("/api/storage").json()
    assert s["quota"] == WebConfig(data_dir=".").asset_quota  # the server's own limit (no accounts here)
    assert s["saved"] == len(MP4) + len(WEBM) and s["pictures"] == len(png()) and s["used"] == s["saved"] + s["pictures"]
    assert s["copies"] == [{"id": sid, "name": p["name"], "size": s["saved"], "created": s["copies"][0]["created"]}]
    assert [f["name"] for f in s["files"]] == [picture]
    s = post(c, "/api/storage/delete", {"saved": sid})
    assert s["saved"] == 0 and s["copies"] == [] and s["pictures"] == len(png())


def test_a_saved_copy_must_fit_the_storage(app, cfg, monkeypatch):
    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    monkeypatch.setattr(cfg, "asset_quota", len(MP4) + 100)
    sid = post(c, "/api/saved", {"from": p["id"]})["id"]
    assert c.post(f"/api/saved/{sid}/items?kind=scene&name=A&ext=mp4", content=MP4, headers=SEND).status_code == 200
    res = c.post(f"/api/saved/{sid}/items?kind=scene&name=B&ext=mp4", content=MP4, headers=SEND)
    assert res.status_code == 413 and "storage" in res.json()["error"]


def test_a_copy_never_finished_goes(app, cfg):
    import json
    import time

    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    sid = post(c, "/api/saved", {"from": p["id"]})["id"]
    c.post(f"/api/saved/{sid}/items?kind=scene&name=A&ext=mp4", content=MP4, headers=SEND)
    folder = next(cfg.data_dir.rglob(f"saved/{sid}"))
    data = folder.parent.parent / "saved.json"
    kept = json.loads(data.read_text())
    kept["saved"][sid]["created"] = time.time() - 7200  # sending it broke off two hours ago
    data.write_text(json.dumps(kept))
    assert c.get("/api/storage").json()["used"] == 0 and not folder.exists()


def test_what_presentations_kept_on_the_server_before_goes(app, cfg):
    import json

    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    root = next(cfg.data_dir.rglob("presentations.json")).parent
    (root / "renders").mkdir()
    (root / "renders" / f"{pid}-0123456789-{'0' * 16}.mp4").write_bytes(MP4)
    (root / "assets").mkdir(exist_ok=True)
    (root / "assets" / "clip-0a1b2c3d.mp4").write_bytes(MP4)
    (root / "prefs.json").write_text('{"presentation_mode": "stored"}')
    data = json.loads((root / "presentations.json").read_text())
    data["presentations"][p["id"]]["items"].append({"id": "0a1b2c3d", "kind": "video", "file": "clip-0a1b2c3d.mp4"})
    (root / "presentations.json").write_text(json.dumps(data))
    assert len(c.get(f"/api/presentations/{p['id']}").json()["items"]) == 2  # the old video left it
    assert not (root / "renders").exists() and not (root / "assets" / "clip-0a1b2c3d.mp4").exists()
    assert not (root / "prefs.json").exists()


def test_an_image_setting_never_takes_a_video(app):
    c = account(app)
    sid = c.get("/api/state").json()["project"]["scenes"][0]["id"]
    mob = op(c, "add_mobject", scene_id=sid, type="ImageMobject")
    res = c.post("/api/op", json={"op": "set_param", "args": {"scene_id": sid, "mob_id": mob, "name": "file",
                                                               "value": "clip-0a1b2c3d.mp4"}}, headers=HEADERS)
    assert res.status_code == 400


def test_deleting_a_project_keeps_its_saved_copies(app):
    c = account(app)
    pid = two_scene_project(c)
    p = c.get(f"/api/projects/{pid}/presentation").json()
    sid = save_copy(c, p["id"])
    post(c, "/api/file/new")
    post(c, "/api/projects/delete", {"id": pid})
    assert c.get(f"/api/presentations/{p['id']}").status_code == 400  # it went with its project
    listed = c.get("/api/presentations").json()["presentations"]
    assert pid not in [x["project"] for x in listed if not x.get("saved")]
    card = next(x for x in listed if x.get("saved"))
    assert card["id"] == sid and card["project_name"] is None
    assert c.get(f"/api/saved/{sid}/play").status_code == 200


def test_every_project_is_a_presentation_that_keeps_up_with_it_until_reordered(app):
    c = account(app)
    pid = two_scene_project(c)
    listed = c.get("/api/presentations").json()["presentations"]
    assert [x["project"] for x in listed] == [pid] and listed[0]["items"] == 2
    p = c.get(f"/api/projects/{pid}/presentation").json()
    assert c.get(f"/api/projects/{pid}/presentation").json()["id"] == p["id"]  # one each, made once
    first_ids = [i["id"] for i in p["items"]]
    # a new scene and a new project name show up in it
    op(c, "add_scene")
    post(c, "/api/projects/rename", {"id": pid, "name": "Fire"})
    p = c.get(f"/api/presentations/{p['id']}").json()
    assert p["name"] == "Fire" and len(p["items"]) == 3 and [i["id"] for i in p["items"]][:2] == first_ids
    # once reordered and renamed, it keeps its own order and name
    items = p["items"]
    p = post(c, f"/api/presentations/{p['id']}", {"items": [items[1], items[0]], "name": "Talk"})
    op(c, "add_scene")
    post(c, "/api/projects/rename", {"id": pid, "name": "Burning"})
    p = c.get(f"/api/presentations/{p['id']}").json()
    assert p["name"] == "Talk" and [i["id"] for i in p["items"]] == [items[1]["id"], items[0]["id"]]
    # reset: the project's scenes and name again
    p = post(c, f"/api/presentations/{p['id']}/reset")
    assert p["name"] == "Burning" and len(p["items"]) == 4


def test_reading_the_storage_deletes_pictures_no_project_uses(app, cfg):
    import os
    import time

    from tests.TestWeb import png

    c = account(app)
    sid = c.get("/api/state").json()["project"]["scenes"][0]["id"]
    kept, dropped, fresh, undone = (upload(c, f"{n}.png", png(size)).json()["name"]
                                    for n, size in (("kept", (20, 10)), ("dropped", (21, 10)), ("fresh", (22, 10)),
                                                    ("undone", (23, 10))))
    mob = op(c, "add_mobject", scene_id=sid, type="ImageMobject")
    op(c, "set_param", scene_id=sid, mob_id=mob, name="file", value=kept)
    gone = op(c, "add_mobject", scene_id=sid, type="ImageMobject")
    op(c, "set_param", scene_id=sid, mob_id=gone, name="file", value=undone)
    op(c, "delete_mobject", scene_id=sid, mob_id=gone)  # still in the undo history: it can come back
    assets = next(cfg.data_dir.rglob("assets"))
    old = time.time() - 7200
    for name in (kept, dropped, undone):
        os.utime(assets / name, (old, old))
    names = [f["name"] for f in c.get("/api/storage").json()["files"]]
    assert sorted(names) == sorted([kept, fresh, undone])  # the one uploaded just now may not be placed yet
    assert not (assets / dropped).exists()
    # a project that isn't open keeps what it uses too
    post(c, "/api/file/new")
    names = [f["name"] for f in c.get("/api/storage").json()["files"]]
    assert kept in names
