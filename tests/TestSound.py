"""Sounds: uploaded sound files, a library's "sound" setting (manimound's Sound), when each plays (the plan's "sounds"
and the Python download's add_sound), and what the storage bar counts."""

import io
import json
import struct
import zipfile

import pytest

from manimator import codegen, export
from manimator.model import ops
from manimator.plan import scene_plan
from manimator.registry.params import FILE
from manimator.server.kits import KitError, KitStore, read_manifest
from manimator.server.session import Session
from tests.TestKits import REPO, files_of, raw
from tests.TestWeb import HEADERS, app, cfg, first_scene, op, upload, visitor  # noqa: F401 - fixtures

LIBRARY = "Manimound"  # tests/Libraries/Manimound: a copy of ManimKit's


def wav(seconds=0.2, rate=8000) -> bytes:
    """A short silent mono WAV."""
    frames = int(seconds * rate)
    header = b"RIFF" + struct.pack("<I", 36 + frames * 2) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate,
                                                                                    rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", frames * 2) + b"\0\0" * frames


def manimound(store) -> tuple[str, str]:
    """manimound added to the store, as if merged into the repository: (the Sound type, the PlaySound type)."""
    store.from_repo(REPO, LIBRARY, raw(LIBRARY), "1" * 40)
    specs = {s.kit["class"]: s.key for s in store.usable() if s.kit["package"] == "manimound"}
    return specs["Sound"], specs["PlaySound"]


def sound_manifest(edit) -> str:
    m = json.loads(files_of(LIBRARY)["manifest.json"])
    edit(m)
    return json.dumps(m)


# ---------------------------------------------------------------------- uploads


@pytest.mark.parametrize("name, data", [
    ("voice.wav", wav()),
    ("voice.mp3", b"ID3\x04\0\0\0\0\0\0" + b"\0" * 64),
    ("frame.mp3", b"\xff\xfb\x90\x64" + b"\0" * 64),
    ("voice.ogg", b"OggS\0\x02" + b"\0" * 64),
    ("voice.m4a", b"\0\0\0\x20ftypM4A " + b"\0" * 64),
])
def test_sound_files_can_be_uploaded(app, name, data):
    c = visitor(app)
    res = upload(c, name, data)
    assert res.status_code == 200, res.text
    stored = res.json()["name"]
    served = c.get(f"/api/assets/{stored}")
    assert served.status_code == 200 and served.headers["content-type"].startswith("audio/")


@pytest.mark.parametrize("name, data", [
    ("fake.mp3", b"hello, this is text"),
    ("fake.wav", b"RIFF\0\0\0\0AVI LIST"),
    ("fake.ogg", b"<html>"),
    ("fake.m4a", b"\0\0\0\x20moov"),
    ("song.flac", b"fLaC\0\0\0\x22"),
])
def test_files_that_are_not_sounds_are_refused(app, name, data):
    res = upload(visitor(app), name, data)
    assert res.status_code == 400, res.text


def test_sounds_may_be_larger_than_pictures(app, cfg):
    c = visitor(app)
    big = wav(seconds=(cfg.max_upload_bytes + 1000) / 16000)  # over the pictures' limit
    assert len(big) > cfg.max_upload_bytes and upload(c, "long.wav", big).status_code == 200
    assert upload(c, "huge.wav", b"RIFF" + b"\0" * (cfg.max_audio_bytes + 10)).status_code == 413


def test_the_storage_bar_counts_sounds(app):
    c = visitor(app)
    upload(c, "voice.wav", wav())
    storage = c.get("/api/storage").json()
    assert storage["sounds"] == len(wav()) and storage["pictures"] == 0
    assert [f["kind"] for f in storage["files"]] == ["sound"]


# ---------------------------------------------------------------------- the library's setting


def test_a_sound_setting_is_a_file_that_takes_sounds():
    m = read_manifest(files_of(LIBRARY)["manifest.json"])
    file, gain = m["objects"][0]["params"]
    assert (file.kind, file.accept, file.default) == (FILE, "audio", "")
    assert gain.name == "gain" and gain.kind == "float"


@pytest.mark.parametrize("edit, message", [
    (lambda m: m["animations"][0].update(params=[{"name": "file", "kind": "sound"}]), "only an object's"),
    (lambda m: m["objects"][0]["params"][0].update(default="x.mp3"), "takes only name, label and tooltip"),
    (lambda m: m["objects"][0]["params"].append({"name": "second", "kind": "sound"}), "one sound setting"),
])
def test_sound_setting_mistakes_are_explained(edit, message):
    with pytest.raises(KitError, match=message):
        read_manifest(sound_manifest(edit))


# ---------------------------------------------------------------------- when each sound plays


def sound_scene(tmp_path):
    """A scene with a hum on screen from the start (at -6 dB), a circle drawn in 1 s, then a beep Play sound brings
    in (0.5 s). The files are named as uploads are stored."""
    store = KitStore(tmp_path)
    sound, play = manimound(store)
    s = Session(kits=lambda key: store.check_use(key))
    sid = s.project.scenes[0].id
    hum = s.apply("add_mobject", {"scene_id": sid, "type": sound})
    s.apply("set_param", {"scene_id": sid, "mob_id": hum, "name": "file", "value": "Low_Hum-0123abcd.wav"})
    s.apply("set_param", {"scene_id": sid, "mob_id": hum, "name": "gain", "value": -6})
    beep = s.apply("add_mobject", {"scene_id": sid, "type": sound})
    s.apply("set_param", {"scene_id": sid, "mob_id": beep, "name": "file", "value": "Beep-89abcdef.mp3"})
    circle = s.apply("add_mobject", {"scene_id": sid, "type": "Circle"})
    s.apply("add_play_step", {"scene_id": sid, "anim": "Create", "target_id": circle})
    s.apply("add_play_step", {"scene_id": sid, "anim": play, "target_id": beep})
    return store, s, hum, beep


def test_a_sound_plays_from_when_its_object_comes_on_screen(tmp_path):
    store, s, hum, beep = sound_scene(tmp_path)
    scene = s.project.scenes[0]
    assert [(e.step, e.mob_id, e.gain) for e in codegen.sound_events(scene)] == [(None, hum, -6.0), (1, beep, 0.0)]
    plan = scene_plan(scene, s.project)
    assert plan["sounds"] == [{"id": hum, "asset": "Low_Hum-0123abcd.wav", "start": 0.0, "gain": -6.0},
                              {"id": beep, "asset": "Beep-89abcdef.mp3", "start": 1.0, "gain": 0.0}]
    # the engine meets add_sound where Manim would (it draws nothing): after the adds, before the beep's step
    assert plan["add"][-1]["do"]["call"] == "add_sound"
    assert plan["steps"][1]["statements"][0]["do"]["call"] == "add_sound" and plan["steps"][1]["play"] == 1
    store.close()


def test_scenes_without_sounds_keep_their_plans():
    s = Session()
    sid = s.project.scenes[0].id
    s.apply("add_mobject", {"scene_id": sid, "type": "Circle"})
    assert "sounds" not in scene_plan(s.project.scenes[0], s.project)  # (stored renders are named by the plan)


def test_a_sound_without_a_file_plays_nothing(tmp_path):
    store = KitStore(tmp_path)
    sound, _play = manimound(store)
    s = Session(kits=lambda key: store.check_use(key))
    sid = s.project.scenes[0].id
    s.apply("add_mobject", {"scene_id": sid, "type": sound})
    plan = scene_plan(s.project.scenes[0], s.project)
    assert "sounds" not in plan and not plan["objects"][0]["error"]
    assert 'Sound(file="", gain=0)' in codegen.project_source(s.project)
    store.close()


def test_a_sound_in_a_group_comes_in_with_the_group(tmp_path):
    store = KitStore(tmp_path)
    sound, _play = manimound(store)
    s = Session(kits=lambda key: store.check_use(key))
    sid = s.project.scenes[0].id
    voice = s.apply("add_mobject", {"scene_id": sid, "type": sound})
    s.apply("set_param", {"scene_id": sid, "mob_id": voice, "name": "file", "value": "Voice-0123abcd.wav"})
    dot = s.apply("add_mobject", {"scene_id": sid, "type": "Dot"})
    group = s.apply("add_mobject", {"scene_id": sid, "type": "VGroup", "target_id": dot})
    s.apply("set_param", {"scene_id": sid, "mob_id": group, "name": "members", "value": [dot, voice]})
    s.apply("add_play_step", {"scene_id": sid, "anim": "FadeIn", "target_id": group})
    scene = s.project.scenes[0]
    states = ops.screen_states(scene)
    assert group not in states[0] and group in states[1]
    assert [(e.mob_id, e.step) for e in codegen.sound_events(scene)] == [(voice, 0)]
    store.close()


def test_the_download_starts_each_sound_and_has_its_file(tmp_path):
    store, s, hum, beep = sound_scene(tmp_path)
    files = {"Low_Hum-0123abcd.wav": tmp_path / "hum.wav", "Beep-89abcdef.mp3": tmp_path / "beep.mp3"}
    files["Low_Hum-0123abcd.wav"].write_bytes(wav())
    files["Beep-89abcdef.mp3"].write_bytes(b"ID3" + b"\0" * 32)
    _name, data = export.export_zip(s.project, "Sound demo", files.get, store.library_files)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        source = z.read("SoundDemo/Scenes.py").decode()
    assert {"SoundDemo/Assets/LowHum.wav", "SoundDemo/Assets/Beep.mp3", "SoundDemo/manimound/sound.py"} <= names
    assert "from manimound import Sound, PlaySound" in source
    assert 'sound = Sound(file="Assets/LowHum.wav", gain=-6)' in source
    lines = [line.strip() for line in source.splitlines()]
    hum_at = lines.index('self.add_sound("Assets/LowHum.wav", gain=-6)')
    beep_at = lines.index('self.add_sound("Assets/Beep.mp3")')
    assert lines[hum_at - 1] == "self.add(sound)"  # at the start, with the objects on screen from the start
    assert lines[beep_at - 1].startswith("self.play(Create(circle)")  # just before its step
    assert lines[beep_at + 1].startswith("self.play(PlaySound(sound_2)")
    assert "sounds, in Assets/" in source
    store.close()
