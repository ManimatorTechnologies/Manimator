"""Libraries: Python packages from the ManimKit repository that every visitor's editor offers.

A library is a Python package written in plain Manim, in a folder Libraries/<Name>/ of a GitHub repository
(server/github.py; added there with a pull request):
    manifest.json   what it is: {"manimkit": 3, "name", "category", "version", "description", "license", "author",
                    "library": {"package": "manimchem", "requires": ["networkx"]},
                    "objects": [{"class", "name", "description", "style", "params": [...]}, ...],
                    "animations": [{"class", "name", "description", "params", "introducer", "remover",
                                    "run_time", "only": [object classes]}, ...]}
    <package>/      the package: __init__.py, more .py files, and the text data files it reads
    README.md       optional; LICENSE(.md/.txt) optional, and goes with the package into downloads.
    Icons/          optional: <Class>.svg, the picture the editor's palette shows for that object (its symbol if none).

"objects" and "animations" are the classes the visual editor offers, under the palette category "category" (default:
the name), with the settings it shows: each object is the type "kit:<id>:<version>:<Class>" and each animation too
(it plays only on the objects its "only" names, or on any object). The editor runs the package's Python in the
visitor's browser (Pyodide, on Manimator's own `manim` module, web/js/code/manim.py): its sandbox (web/sandbox/)
builds the objects by calling the classes with their settings. The Python download (export.py) puts the package next
to Scenes.py, which imports it by its name (`from manimchem import BohrAtom`), so real Manim runs it with nothing to
install. `requires`: Pyodide packages it imports (PYODIDE_PACKAGES).

The server never runs package code: its .py files are only parsed (ast). Each version is kept until no project uses
it (a project pins "kit:<id>:<version>:<Class>"), so a project never breaks because the library changed. New objects
and animations use each library's newest version. Every version's classes are specs in MOBJECTS and ANIMATIONS
(registry/custom.py) from the moment the server starts. A package is owned by "repo:<owner>/<name>" and credited to
the GitHub user its manifest names as "author". Packages people once uploaded themselves, and ones of the earlier
formats, are deleted when the store opens (KitStore._purge_old).
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import keyword
import math
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from ..export import LAYOUT_NAMES
from ..registry import ANIMATIONS, MOBJECTS
from ..registry.animations import AnimSpec
from ..registry.custom import KIT_TYPE_RE, UNAVAILABLE, Unavailable, kit_type
from ..registry.mobjects import LINE, NONE, SHAPE, TEXTISH, MobjectSpec
from ..registry.params import (
    ANGLE, BOOL, COLOR, DIRECTION, DIRECTION_VECTORS, ENUM, FILE, FLOAT, FONT, INT, POINT, STR, TEXT, VECTOR, Param,
)
from ..registry.reserved import MANIM_NAMES
from .session import OpError, coerce

FORMAT = 3  # manifest.json's "manimkit": a Python library
LIBRARY = "library"
STYLES = {"none": NONE, "shape": SHAPE, "line": LINE, "text": TEXTISH}
# "sound": a sound file the user uploads, which the object plays from when it comes on screen (codegen.sound_events);
# the class gets the file's name (in the Python download, its path in Assets/). Objects only, one each.
SOUND = "sound"
PARAM_KINDS = (FLOAT, INT, BOOL, COLOR, STR, TEXT, DIRECTION, ENUM, ANGLE, POINT, VECTOR, FONT, SOUND)
MAX_PARAMS = 20
MAX_OBJECTS = 20
MAX_ANIMATIONS = 20
DESCRIPTION_WORDS = 25  # the package's description, shown whole on its card
CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9]{0,39}$")
PARAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# Arguments a class mustn't take as settings: Manim passes or uses these itself.
RESERVED_PARAMS = {"mobject", "mobjects", "run_time", "rate_func", "lag_ratio", "name", "self", "args", "kwargs",
                   "target", "dim", "z_index", "introducer", "remover", "suspend_mobject_updating"}
MANIFEST_FIELDS = {"manimkit", "name", "category", "version", "description", "license", "author", LIBRARY, "objects",
                   "animations"}
OBJECT_FIELDS = {"class", "name", "description", "style", "params"}
ANIMATION_FIELDS = {"class", "name", "description", "params", "introducer", "remover", "run_time", "only"}
AUTHOR_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")  # a GitHub user name
REPO_OWNER = "repo:"  # a repository's packages are owned by "repo:<owner>/<name>" (no account's key looks like it)
GITHUB = "https://github.com"
MAX_UNPACKED = 12 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_FILES = 400
TOP_FILES = {"manifest.json": 64 * 1024, "README.md": 64 * 1024, "LICENSE": 64 * 1024, "LICENSE.md": 64 * 1024,
             "LICENSE.txt": 64 * 1024}
PACKAGE_SUFFIXES = (".py", ".csv", ".tsv", ".json", ".txt", ".md", ".mol", ".sdf", ".xml", ".dat")
ICONS = "Icons"  # Icons/<Class>.svg: an object's picture in the palette
MAX_ICON = 32 * 1024
PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
# what a library may ask the browser's Python to load first (Pyodide 0.26.4's own packages)
PYODIDE_PACKAGES = ("biopython", "mpmath", "networkx", "pandas", "pillow", "pyyaml", "regex", "scipy", "shapely", "sympy")
# import names a library can't take: Python's own modules, the browser Python's and the packages above (by import
# name); nor, ignoring case, the names of the Python download's own files and folders (export.LAYOUT_NAMES)
RESERVED_PACKAGES = {"manim", "manimlib", "customizations", "numpy", "np", "js", "pyodide", "pyodide_js", "micropip",
                     "_manimator", "scene", "networkx", "pandas", "scipy", "sympy", "mpmath", "PIL", "yaml", "regex",
                     "shapely", "Bio", "pytest", "setuptools", "pip"}
STATUSES = ("private", "pending", "public", "rejected", "taken_down")  # pending, rejected: from when uploads were reviewed


class KitError(OpError):
    """A package that can't be used; the message says what to fix."""


# ---------------------------------------------------------------------- reading a package


def _path(name: str) -> str:
    """A package file's path, checked: plain names in folders (no "..", no hidden files), a known kind of file."""
    parts = name.split("/")
    if len(parts) > 8 or not all(PART_RE.match(part) and not part.startswith(".") for part in parts):
        raise KitError(f"Unexpected file {name[:80]!r}: use plain file and folder names.")
    if parts[0] == ICONS:
        if len(parts) != 2 or not parts[1].endswith(".svg"):
            raise KitError(f"Unexpected file {name[:80]!r}: {ICONS}/ holds an object's picture as <Class>.svg.")
    elif len(parts) == 1:
        if name not in TOP_FILES:
            raise KitError(f"Unexpected file {name[:80]!r}: next to manifest.json a library holds only its "
                           "package folder, README.md and its license.")
    elif not name.lower().endswith(PACKAGE_SUFFIXES) or "__pycache__" in parts:
        raise KitError(f"Unexpected file {name[:80]!r}: a package holds Python and text data files "
                       f"({', '.join(PACKAGE_SUFFIXES)}).")
    return name


def _text_file(name: str, raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise KitError(f"{name[:80]} must be UTF-8 text.") from None


def read_folder(raw: dict[str, bytes]) -> dict[str, str]:
    """A package's files as a repository's folder holds them (server/github.py), checked as read_package checks a
    zip's. Other files in the folder are left out."""
    files: dict[str, str] = {}
    total = 0
    for name, data in sorted(raw.items()):
        try:
            rel = _path(name)
        except KitError:
            continue
        limit = TOP_FILES.get(rel, MAX_ICON if rel.startswith(f"{ICONS}/") else MAX_FILE)
        total += len(data)
        if len(data) > limit or total > MAX_UNPACKED or len(files) >= MAX_FILES:
            raise KitError(f"{rel} is too large (up to {limit // 1024} KB), or the package is.")
        files[rel] = _text_file(rel, data)
    if "manifest.json" not in files:
        raise KitError("The package needs its manifest.json.")
    return files


def files_digest(files: dict[str, str]) -> str:
    """One hash for a package's files: a repository's folder whose files changed becomes a new version."""
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode("utf-8")).hexdigest()


def _text(value, where: str, most: int, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str):
        raise KitError(f"manifest.json: {where} must be text.")
    text = " ".join(value.split())
    if required and not text:
        raise KitError(f"manifest.json: give a {where}.")
    if len(text) > most:
        raise KitError(f"manifest.json: {where} can be up to {most} characters.")
    return text


def _number(value, where: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise KitError(f"manifest.json: {where} must be a number.")
    return float(value)


_DEFAULTS = {FLOAT: 0.0, INT: 0, BOOL: False, COLOR: "#FFFFFF", STR: "", TEXT: "", DIRECTION: "UP", ANGLE: 0.0,
             POINT: [0.0, 0.0], VECTOR: [1.0, 0.0], FONT: ""}


def _param(raw, where: str, sound: bool = False) -> Param:
    if not isinstance(raw, dict):
        raise KitError(f"manifest.json: {where} must be an object like {{\"name\": \"charge\", \"kind\": \"float\"}}.")
    unknown = set(raw) - {"name", "kind", "default", "label", "tooltip", "min", "max", "step", "decimals", "slider",
                          "choices"}
    if unknown:
        raise KitError(f"manifest.json: {where} has unknown fields: {', '.join(sorted(unknown))}.")
    name = raw.get("name")
    if not isinstance(name, str) or not PARAM_RE.match(name) or keyword.iskeyword(name) or name in RESERVED_PARAMS:
        raise KitError(f"manifest.json: {where}.name must be a lowercase Python name (like \"charge\"), not a "
                       f"keyword or one of {', '.join(sorted(RESERVED_PARAMS))}.")
    kind = raw.get("kind")
    if kind not in PARAM_KINDS:
        raise KitError(f"manifest.json: {where}.kind must be one of {', '.join(PARAM_KINDS)}.")
    fields: dict = {"label": _text(raw.get("label"), f"{where}.label", 40),
                    "tooltip": _text(raw.get("tooltip"), f"{where}.tooltip", 160)}
    if kind == SOUND:
        if not sound:
            raise KitError(f"manifest.json: {where}: only an object's settings can be a sound.")
        extra = set(raw) - {"name", "kind", "label", "tooltip"}
        if extra:
            raise KitError(f"manifest.json: {where}: a sound setting takes only name, label and tooltip (the user "
                           "uploads the file).")
        return Param(name, FILE, "", accept="audio", **fields)
    if kind in (FLOAT, INT):
        lo, hi = _number(raw.get("min"), f"{where}.min", -1000.0), _number(raw.get("max"), f"{where}.max", 1000.0)
        if not -1e6 <= lo < hi <= 1e6:
            raise KitError(f"manifest.json: {where}: min must be below max (both within ±1000000).")
        step = _number(raw.get("step"), f"{where}.step", 1.0 if kind == INT else 0.1)
        if not 0 < step <= hi - lo:
            raise KitError(f"manifest.json: {where}.step must be positive and fit between min and max.")
        decimals = int(_number(raw.get("decimals"), f"{where}.decimals", 0 if kind == INT else 2))
        fields.update(min=lo, max=hi, step=step, decimals=max(0, min(6, decimals)),
                      slider=bool(raw.get("slider")) and kind == FLOAT)
    if kind == ENUM:
        choices = raw.get("choices")
        if not isinstance(choices, list) or not 1 <= len(choices) <= 30:
            raise KitError(f"manifest.json: {where}.choices must list 1 to 30 choices.")
        pairs = []
        for c in choices:
            value, label = (c, c) if isinstance(c, str) else (c[0], c[1]) if isinstance(c, list) and len(c) == 2 \
                else (None, None)
            if not isinstance(value, str) or not isinstance(label, str) or not value or len(value) > 40 \
                    or len(label) > 40:
                raise KitError(f"manifest.json: {where}.choices: each is text, or [value, label].")
            pairs.append((value, label))
        fields["choices"] = tuple(pairs)
    elif kind == DIRECTION and raw.get("choices") is not None:
        choices = raw.get("choices")
        if not isinstance(choices, list) or not choices or any(c not in DIRECTION_VECTORS for c in choices):
            raise KitError(f"manifest.json: {where}.choices must be directions: {', '.join(DIRECTION_VECTORS)}.")
        fields["choices"] = tuple(dict.fromkeys(choices))
    elif raw.get("choices") is not None:
        raise KitError(f"manifest.json: {where}: only enum and direction settings have choices.")
    default = raw.get("default", fields["choices"][0][0] if kind == ENUM else _DEFAULTS.get(kind))
    p = Param(name, kind, None, **fields)
    try:
        value = coerce(p, default)
    except OpError as e:
        raise KitError(f"manifest.json: {where}.default: {e}") from None
    if kind in (FLOAT, INT, ANGLE) and value != default and not isinstance(default, bool):
        if not (isinstance(default, (int, float)) and math.isclose(float(default), float(value))):
            raise KitError(f"manifest.json: {where}.default must be between min and max.")
    return replace(p, default=value)


def _class(value, where: str, taken) -> str:
    if not isinstance(value, str) or not CLASS_RE.match(value):
        raise KitError(f"manifest.json: {where} must be a PascalCase Python class name, like \"Battery\".")
    if value in MANIM_NAMES or value in MOBJECTS or value in ANIMATIONS or value in taken:
        raise KitError(f"manifest.json: \"{value}\" is already a Manim or Manimator name, or a class of another "
                       "library; choose another class name.")
    return value


def _params(raw, where: str, sound: bool = False) -> tuple[Param, ...]:
    params = raw if raw is not None else []
    if not isinstance(params, list) or len(params) > MAX_PARAMS:
        raise KitError(f"manifest.json: {where} must be a list of up to {MAX_PARAMS} settings.")
    built = tuple(_param(p, f"{where}[{i}]", sound) for i, p in enumerate(params))
    if len({p.name for p in built}) != len(built):
        raise KitError(f"manifest.json: two settings in {where} have the same name.")
    if sum(p.kind == FILE for p in built) > 1:
        raise KitError(f"manifest.json: {where} can have one sound setting.")
    return built


def _fields(raw: dict, allowed: set, where: str) -> None:
    unknown = set(raw) - allowed
    if unknown:
        raise KitError(f"manifest.json: {where}unknown fields {', '.join(sorted(unknown))}. "
                       f"Fields: {', '.join(sorted(allowed))}.")


def _style(raw: dict, where: str) -> str:
    style = raw.get("style", "none")
    if style not in STYLES:
        raise KitError(f"manifest.json: {where}\"style\" must be one of {', '.join(STYLES)}.")
    return style


def _animation(raw: dict, where: str, cls: str, name: str, description: str, params) -> dict:
    """An animation's fields after its class, name and settings: whether it brings its object in or takes it away,
    and its usual length."""
    out = {"class": cls, "name": name, "description": description, "params": params,
           "introducer": bool(raw.get("introducer")), "remover": bool(raw.get("remover"))}
    if out["introducer"] and out["remover"]:
        raise KitError(f"manifest.json: {where}an animation can't both bring in and take away its object.")
    out["run_time"] = _number(raw.get("run_time"), f"{where}run_time", 1.0)
    if not 0.05 <= out["run_time"] <= 60:
        raise KitError(f"manifest.json: {where}\"run_time\" must be between 0.05 and 60 seconds.")
    return out


def _spaced(cls: str) -> str:
    """"SweepAngle" -> "Sweep angle": an animation's name when the manifest gives none."""
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", cls).split()
    return " ".join([words[0], *(w if w.isupper() else w.lower() for w in words[1:])])


def _description(value, stored: bool) -> str:
    """The package's description: its card shows all of it, so a new version keeps it to DESCRIPTION_WORDS words (a
    version kept from before may have more)."""
    text = _text(value, "description", 200)
    if not stored and len(text.split()) > DESCRIPTION_WORDS:
        raise KitError(f"manifest.json: description can be up to {DESCRIPTION_WORDS} words.")
    return text


def _author(value) -> str:
    """Who wrote the package, by their GitHub user name: the editor credits them with it (one without is credited to
    its repository's owner instead)."""
    text = _text(value, "author", 39)
    if text and not AUTHOR_RE.match(text):
        raise KitError("manifest.json: author must be a GitHub user name, like \"SavithOnline\".")
    return text


def read_manifest(text: str, taken_names=frozenset(), stored: bool = False) -> dict:
    """The manifest, checked: {"format", "name", "version", "description", "license", "author",
    "library": {"package", "requires"}, "objects": [{"class", "name", "description", "style", "params" (Params)}],
    "animations": [{"class", "name", "description", "params", "introducer", "remover", "run_time", "only"}],
    "classes": every class name, objects first}. `taken_names`: classes the other packages have.
    `stored`: a version kept from before (its description may be longer)."""
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise KitError(f"manifest.json isn't valid JSON ({e}).") from None
    if not isinstance(raw, dict):
        raise KitError("manifest.json must be a JSON object.")
    if raw.get("manimkit") != FORMAT or not isinstance(raw.get(LIBRARY), dict):
        raise KitError(f"manifest.json: a library is a Python package: \"manimkit\": {FORMAT}, with "
                       "\"library\": {\"package\": \"manimchem\"} and the \"objects\" and \"animations\" the editor "
                       "offers.")
    _fields(raw, MANIFEST_FIELDS, "")
    lib = raw[LIBRARY]
    _fields(lib, {"package", "requires"}, "library: ")
    package = lib.get("package")
    if not isinstance(package, str) or not PACKAGE_RE.match(package) or keyword.iskeyword(package):
        raise KitError("manifest.json: library.package must be the name scripts import it by, like \"manimchem\".")
    if package in RESERVED_PACKAGES or package in sys.stdlib_module_names or package.lower() in LAYOUT_NAMES:
        raise KitError(f"manifest.json: library.package can't be {package!r}: Python or Manimator uses that name.")
    requires = lib.get("requires") or []
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires) or len(requires) > 10:
        raise KitError("manifest.json: library.requires must be a list of package names.")
    unknown = [r for r in requires if r not in PYODIDE_PACKAGES]
    if unknown:
        raise KitError(f"manifest.json: library.requires can name only {', '.join(PYODIDE_PACKAGES)} (the browser's "
                       f"Python has those), not {unknown[0][:40]!r}.")
    name = _text(raw.get("name"), "name", 40, required=True)
    out = {"format": FORMAT, "name": name, "category": _text(raw.get("category"), "category", 24) or name,
           "version": _text(raw.get("version") or "1.0", "version", 20),
           "description": _description(raw.get("description"), stored),
           "license": _text(raw.get("license"), "license", 60), "author": _author(raw.get("author")),
           LIBRARY: {"package": package, "requires": sorted(set(requires))}, "objects": [], "animations": []}
    taken = set(taken_names)
    objects = raw.get("objects") or []
    if not isinstance(objects, list) or len(objects) > MAX_OBJECTS:
        raise KitError(f"manifest.json: \"objects\" must be a list of up to {MAX_OBJECTS} objects.")
    for i, o in enumerate(objects):
        where = f"objects[{i}]"
        if not isinstance(o, dict):
            raise KitError(f"manifest.json: {where} must be an object like {{\"class\": \"BohrAtom\", \"params\": []}}.")
        _fields(o, OBJECT_FIELDS, f"{where}: ")
        cls = _class(o.get("class"), f"{where}.class", taken)
        taken.add(cls)
        out["objects"].append({"class": cls, "name": _text(o.get("name"), f"{where}.name", 40) or _spaced(cls),
                               "description": _text(o.get("description"), f"{where}.description", 200),
                               "style": _style(o, f"{where}."),
                               "params": _params(o.get("params"), f"{where}.params", sound=True)})
    object_classes = [o["class"] for o in out["objects"]]
    animations = raw.get("animations") or []
    if not isinstance(animations, list) or len(animations) > MAX_ANIMATIONS:
        raise KitError(f"manifest.json: \"animations\" must be a list of up to {MAX_ANIMATIONS} animations.")
    for i, a in enumerate(animations):
        where = f"animations[{i}]"
        if not isinstance(a, dict):
            raise KitError(f"manifest.json: {where} must be an object like {{\"class\": \"Spin\", \"params\": []}}.")
        _fields(a, ANIMATION_FIELDS, f"{where}: ")
        cls = _class(a.get("class"), f"{where}.class", taken)
        taken.add(cls)
        only = a.get("only") or []
        if not isinstance(only, list) or any(c not in object_classes for c in only):
            raise KitError(f"manifest.json: {where}.only must list classes from \"objects\" (or be left out: it plays "
                           "on any object).")
        anim = _animation(a, f"{where}.", cls, _text(a.get("name"), f"{where}.name", 40) or _spaced(cls),
                          _text(a.get("description"), f"{where}.description", 200),
                          _params(a.get("params"), f"{where}.params"))
        anim["only"] = list(dict.fromkeys(only))
        out["animations"].append(anim)
    out["classes"] = [*object_classes, *(a["class"] for a in out["animations"])]
    if not out["classes"] and not stored:  # one kept from when scripts could import it may have none
        raise KitError("manifest.json: list at least one class in \"objects\" or \"animations\": the editor uses a "
                       "library through them.")
    return out


def defined_classes(files: dict[str, str]) -> set[str]:
    """The classes a package's .py files define (parsed, never run)."""
    out: set[str] = set()
    for name, text in files.items():
        if name.endswith(".py"):
            try:
                tree = ast.parse(text, filename=name)
            except SyntaxError as e:
                raise KitError(f"{name} has a syntax error on line {e.lineno}: {e.msg}.") from None
            except (RecursionError, MemoryError, ValueError):
                raise KitError(f"{name} can't be read.") from None
            out |= {n.name for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
    return out


def check_package(files: dict[str, str], manifest: dict) -> None:
    """The package folder must hold its __init__.py, every .py file must parse, and the package must define each
    class the manifest offers the editor."""
    package = manifest[LIBRARY]["package"]
    if f"{package}/__init__.py" not in files:
        raise KitError(f"The library needs its package folder {package}/ with {package}/__init__.py "
                       "(manifest.json names the package).")
    stray = [n for n in files if "/" in n and not n.startswith((f"{package}/", f"{ICONS}/"))]
    if stray:
        raise KitError(f"Unexpected file {stray[0][:80]!r}: a library holds one package folder, {package}/.")
    objects = {o["class"] for o in manifest["objects"]}
    for name, text in files.items():
        if name.startswith(f"{ICONS}/"):
            if name[len(ICONS) + 1:-4] not in objects:
                raise KitError(f"{name[:80]}: name an icon after an object class in manifest.json, like "
                               f"{ICONS}/{next(iter(sorted(objects)), 'BohrAtom')}.svg.")
            if "<svg" not in text[:2000]:
                raise KitError(f"{name[:80]} must be an SVG picture.")
    defined = defined_classes(files)
    for cls in manifest["classes"]:
        if cls not in defined:
            raise KitError(f"The package must define class {cls} (manifest.json offers it to the editor).")


def object_name(cls: str) -> str:
    """The variable name for new objects of a class: "BohrAtom" -> "bohr_atom"."""
    name = re.sub(r"(?<=[a-z])(?=[A-Z0-9])|(?<=[0-9])(?=[A-Z][a-z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", cls).lower()
    return name if not keyword.iskeyword(name) else f"{name}_object"


# ---------------------------------------------------------------------- specs


def _build(cls: str):
    return lambda a: a.call(cls)


def _blocked(_a):
    raise Unavailable(UNAVAILABLE)


def _passed(params) -> tuple:
    """A class's settings, each passed to it even at its default: the manifest's defaults are what the editor shows,
    and the class's own may differ."""
    return tuple(replace(p, emit_default=True) for p in params)


def icon_url(svg: str) -> str:
    """An object's icon as the palette shows it (an <img>, so nothing in the picture runs)."""
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")


def make_specs(kit: dict, version: int, manifest: dict, meta: dict, blocked: bool = False,
               icons: dict | None = None) -> list:
    """The specs a package version adds to the registry: a MobjectSpec for each object it offers the editor, then an
    AnimSpec for each animation (which plays only on the objects its "only" names, or on any). `icons`: class ->
    its Icons/<Class>.svg."""
    icons = icons or {}
    package = manifest[LIBRARY]["package"]
    info = {"id": kit["id"], "version": version, "label": manifest["version"], "name": manifest["name"],
            "category": manifest["category"],
            "module": package, "package": package, "requires": manifest[LIBRARY]["requires"],
            "author": kit["owner_name"], "license": manifest["license"], **meta}
    out = []
    for o in manifest["objects"]:
        # no style set at first: the package's own colors show until the user picks others
        out.append(MobjectSpec(kit_type(kit["id"], version, o["class"]), "Custom", "✦", object_name(o["class"]),
                               STYLES[o["style"]], {}, _passed(o["params"]),
                               build=_blocked if blocked else _build(o["class"]),
                               description=UNAVAILABLE if blocked else o["description"] or o["name"],
                               kit={**info, "class": o["class"], "kind": "object", "title": o["name"],
                                    **({"icon": icon_url(icons[o["class"]])} if o["class"] in icons else {})},
                               blocked=blocked))
    for a in manifest["animations"]:
        out.append(AnimSpec(kit_type(kit["id"], version, a["class"]), "Custom", _passed(a["params"]),
                            introducer=a["introducer"], remover=a["remover"], run_time=a["run_time"],
                            only=tuple(kit_type(kit["id"], version, c) for c in a["only"]),
                            description=UNAVAILABLE if blocked else a["description"], label=a["name"],
                            call_name=a["class"],
                            kit={**info, "class": a["class"], "kind": "animation"},
                            blocked=blocked))
    return out


def register(spec) -> None:
    (MOBJECTS if isinstance(spec, MobjectSpec) else ANIMATIONS).custom[spec.key] = spec


KIT_REF_RE = re.compile(rb"kit:([0-9a-f]{12}):([1-9][0-9]{0,3})")


def kit_versions_in(data: bytes) -> set[tuple[str, int]]:
    """The library versions a project (as JSON) names, as {(kit id, version)}."""
    return {(m.group(1).decode(), int(m.group(2))) for m in KIT_REF_RE.finditer(data)}


# ---------------------------------------------------------------------- the store


class KitStore:
    """Packages, their versions and who may use them: kits.db (SQLite) and kits/<id>/<version>/ files."""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(root / "kits.db"), check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        self._keys: dict[tuple[str, int], list[str]] = {}  # (kit id, version) -> its types, objects first
        for sql in (
            "CREATE TABLE IF NOT EXISTS kits (id TEXT PRIMARY KEY, owner TEXT NOT NULL, owner_name TEXT NOT NULL, "
            "kind TEXT NOT NULL, class TEXT NOT NULL, name TEXT NOT NULL, created REAL NOT NULL, "
            "listed INTEGER NOT NULL DEFAULT 1)",
            "CREATE TABLE IF NOT EXISTS versions (kit_id TEXT NOT NULL, version INTEGER NOT NULL, "
            "manifest TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '', created REAL NOT NULL, "
            "decided REAL NOT NULL DEFAULT 0, PRIMARY KEY (kit_id, version))",
            # from when people kept gallery packages in libraries of their own, and reported them
            "DROP TABLE IF EXISTS library",
            "DROP TABLE IF EXISTS reports",
            # the gallery's packages: which folder of which repository each one is, and the hash of the files its
            # newest version came with (files_digest)
            "CREATE TABLE IF NOT EXISTS sources (kit_id TEXT PRIMARY KEY, repo TEXT NOT NULL, folder TEXT NOT NULL, "
            "files TEXT NOT NULL, UNIQUE (repo, folder))",
        ):
            self._db.execute(sql)
        if "source" not in {r[1] for r in self._q("PRAGMA table_info(versions)")}:
            # the commit a repository's version came from ('' for an upload)
            self._db.execute("ALTER TABLE versions ADD COLUMN source TEXT NOT NULL DEFAULT ''")
        self._purge_old()
        for kit_id, version in self._q("SELECT kit_id, version FROM versions"):
            try:
                self._register(kit_id, version)
            except (KitError, OSError, ValueError, KeyError):  # damaged on disk: its objects show as unavailable
                continue

    def _q(self, sql: str, args=()):
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _purge_old(self) -> None:
        """Libraries come only from the repository, as Python libraries (FORMAT): every package someone uploaded
        themselves, and every package with a version of an earlier format (an object written in kit.js and kit.py),
        is deleted for good, with its files. Projects that used one show its objects as unavailable."""
        old = {r[0] for r in self._q("SELECT id FROM kits WHERE owner NOT LIKE ?", (REPO_OWNER + "%",))}
        for kit_id, text in self._q("SELECT kit_id, manifest FROM versions"):
            try:
                manifest = json.loads(text)
            except ValueError:
                manifest = {}
            if not isinstance(manifest, dict) or manifest.get("manimkit") != FORMAT:
                old.add(kit_id)
        old |= {r[0] for r in self._q("SELECT id FROM kits WHERE id NOT IN (SELECT kit_id FROM versions)")}
        for kit_id in sorted(old):
            for table, column in (("versions", "kit_id"), ("kits", "id"), ("sources", "kit_id")):
                self._q(f"DELETE FROM {table} WHERE {column} = ?", (kit_id,))
            if re.fullmatch(r"[0-9a-f]{12}", kit_id):
                shutil.rmtree(self.root / kit_id, ignore_errors=True)

    # ------------------------------------------------------------------ files
    def folder(self, kit_id: str, version: int) -> Path:
        return self.root / kit_id / str(int(version))

    def file(self, kit_id: str, version: int, name: str) -> Path | None:
        """A version's README.md (the only file shown on its own)."""
        if name != "README.md":
            return None
        path = self.folder(kit_id, version) / name
        return path if path.is_file() else None

    def library_files(self, kit_id: str, version: int) -> dict[str, str]:
        """A library version's package folder (path -> text): what the editor's sandbox writes into its Python and
        the Python download puts next to Scenes.py. Its license goes in the folder too."""
        manifest = self.library_manifest(kit_id, version)
        if manifest is None:
            return {}
        package = manifest[LIBRARY]["package"]
        folder = self.folder(kit_id, version)
        out = {}
        for path in sorted((folder / package).rglob("*")):
            if path.is_file():
                out[path.relative_to(folder).as_posix()] = path.read_text(encoding="utf-8")
        for name in ("LICENSE", "LICENSE.md", "LICENSE.txt"):
            if (folder / name).is_file() and f"{package}/{name}" not in out:
                out[f"{package}/{name}"] = (folder / name).read_text(encoding="utf-8")
        return out

    def library_manifest(self, kit_id: str, version: int) -> dict | None:
        """A version's checked manifest (read_manifest), or None."""
        row = self._version(kit_id, version) if version else None
        if row is None:
            return None
        try:
            return read_manifest(json.dumps(row["manifest"]), stored=True)
        except KitError:
            return None


    def _register(self, kit_id: str, version: int) -> None:
        version = int(version)
        with self._lock:  # forget() changes the same tables
            kit = self.kit(kit_id)
            row = self._version(kit_id, version)
            folder = self.folder(kit_id, version)
            manifest = read_manifest((folder / "manifest.json").read_text(encoding="utf-8"), stored=True)
            taken_down = row["status"] == "taken_down"
            icons = {o["class"]: path.read_text(encoding="utf-8") for o in manifest["objects"]
                     if (path := folder / ICONS / f"{o['class']}.svg").is_file()}
            specs = make_specs(kit, version, manifest, {"status": row["status"]}, blocked=taken_down, icons=icons)
            for spec in specs:
                register(spec)
            self._keys[(kit_id, version)] = [s.key for s in specs]

    # ------------------------------------------------------------------ reading
    @staticmethod
    def _kit_row(r) -> dict:
        return {"id": r[0], "owner": r[1], "owner_name": r[2], "kind": r[3], "class": r[4], "name": r[5],
                "created": r[6], "listed": bool(r[7])}

    def kit(self, kit_id) -> dict | None:
        if not isinstance(kit_id, str) or not re.fullmatch(r"[0-9a-f]{12}", kit_id):
            return None
        rows = self._q("SELECT id, owner, owner_name, kind, class, name, created, listed FROM kits WHERE id = ?",
                       (kit_id,))
        return self._kit_row(rows[0]) if rows else None

    def _version(self, kit_id: str, version: int) -> dict | None:
        rows = self._q("SELECT version, manifest, status, reason, created, decided FROM versions "
                       "WHERE kit_id = ? AND version = ?", (kit_id, int(version)))
        if not rows:
            return None
        v, manifest, status, reason, created, decided = rows[0]
        return {"version": v, "manifest": json.loads(manifest), "status": status, "reason": reason,
                "created": created, "decided": decided}

    def versions(self, kit_id: str) -> list[dict]:
        rows = self._q("SELECT version FROM versions WHERE kit_id = ? ORDER BY version", (kit_id,))
        return [self._version(kit_id, r[0]) for r in rows]

    def latest(self, kit_id: str) -> int:
        rows = self._q("SELECT MAX(version) FROM versions WHERE kit_id = ? AND status != 'taken_down'", (kit_id,))
        return rows[0][0] or 0

    def _checked(self, files: dict[str, str], kit: dict | None) -> dict:
        """A package's manifest, checked with its files: a new version keeps its package name, and every editor
        offers all the packages, so no two share a package name or a class name."""
        others = [k for k in self.listed() if kit is None or k["id"] != kit["id"]]
        taken = set().union(*(self.classes(k["id"]) for k in others))
        manifest = read_manifest(files["manifest.json"], taken)
        package = manifest[LIBRARY]["package"]
        if kit is not None and package != kit["class"]:
            raise KitError(f"A new version must keep the package name {kit['class']} (add a new folder to change "
                           "that).")
        if package in {k["class"] for k in others}:
            raise KitError(f"There is a library called {package} already.")
        check_package(files, manifest)
        return manifest

    def _new_kit(self, owner: str, owner_name: str, manifest: dict) -> dict:
        kit = {"id": secrets.token_hex(6), "owner": owner, "owner_name": owner_name, "kind": LIBRARY,
               "class": manifest[LIBRARY]["package"],
               "name": manifest["name"], "created": time.time(), "listed": True}
        self._db.execute("INSERT INTO kits (id, owner, owner_name, kind, class, name, created, listed) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
                         (kit["id"], owner, owner_name, kit["kind"], kit["class"], kit["name"], kit["created"]))
        return kit

    def _renew(self, kit: dict, owner_name: str, manifest: dict) -> dict:
        """A package about to get a new version takes the new manifest's name (and its author's name)."""
        self._db.execute("UPDATE kits SET name = ?, owner_name = ?, listed = 1 WHERE id = ?",
                         (manifest["name"], owner_name, kit["id"]))
        return kit

    def _store(self, kit_id: str, files: dict[str, str], status: str, source: str = "") -> int:
        """Keeps a new version's files; returns its number."""
        version = self.latest_any(kit_id) + 1
        folder = self.folder(kit_id, version)
        folder.mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)  # a library's package folder
            with open(folder / name, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
        stored = {k: v for k, v in json.loads(files["manifest.json"]).items()}
        now = time.time()
        self._db.execute("INSERT INTO versions (kit_id, version, manifest, status, created, decided, source) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (kit_id, version, json.dumps(stored), status, now, now if status == "public" else 0, source))
        self._register(kit_id, version)
        return version

    # ------------------------------------------------------------------ packages, from the repository
    def from_repo(self, repo: str, folder: str, raw: dict[str, bytes], commit: str) -> str:
        """A repository's folder Libraries/<folder> as of `commit` (server/github.py): a package every editor offers,
        credited to its manifest's author. Its files changing makes a new version. Returns "added", "updated", "back"
        (its folder came back, unchanged) or "" (nothing changed). Raises KitError when the files don't pass the
        checks; the site then keeps the version it had."""
        files = read_folder(raw)
        digest = files_digest(files)
        owner = REPO_OWNER + repo
        with self._lock:
            found = self._q("SELECT kit_id, files FROM sources WHERE repo = ? AND folder = ?", (repo, folder))
            kit = self.kit(found[0][0]) if found else None
            if kit is not None and self._q("SELECT 1 FROM versions WHERE kit_id = ? AND status = 'taken_down'",
                                           (kit["id"],)):
                raise KitError("It was taken down, so it gets no new versions.")
            if kit is not None and found[0][1] == digest:
                if kit["listed"]:
                    return ""
                self._q("UPDATE kits SET listed = 1 WHERE id = ?", (kit["id"],))
                return "back"
            manifest = self._checked(files, kit)
            author = manifest["author"] or repo.split("/", 1)[0]
            if kit is None:
                kit = self._new_kit(owner, author, manifest)
                self._db.execute("INSERT INTO sources (kit_id, repo, folder, files) VALUES (?, ?, ?, ?)",
                                 (kit["id"], repo, folder, digest))
                what = "added"
            else:
                self._renew(kit, author, manifest)
                self._db.execute("UPDATE sources SET files = ? WHERE kit_id = ?", (digest, kit["id"]))
                what = "updated"
            self._store(kit["id"], files, "public", commit)
            return what

    def drop_missing(self, repo: str, folders) -> list[str]:
        """The repository's packages whose folder is gone leave every editor (projects that use one keep it). Returns
        those folders."""
        gone = []
        for kit_id, folder in self._q("SELECT kit_id, folder FROM sources WHERE repo = ?", (repo,)):
            kit = self.kit(kit_id)
            if folder not in folders and kit is not None and kit["listed"]:
                self._q("UPDATE kits SET listed = 0 WHERE id = ?", (kit_id,))
                gone.append(folder)
        return gone

    def latest_any(self, kit_id: str) -> int:
        return self._q("SELECT MAX(version) FROM versions WHERE kit_id = ?", (kit_id,))[0][0] or 0

    # ------------------------------------------------------------------ who may use what: everyone, every library
    def listed(self) -> list[dict]:
        """The packages every editor offers (their folder is in the repository), by name."""
        rows = self._q("SELECT id, owner, owner_name, kind, class, name, created, listed FROM kits WHERE listed = 1 "
                       "ORDER BY name COLLATE NOCASE")
        return [self._kit_row(r) for r in rows]

    def classes(self, kit_id: str) -> set[str]:
        """The class names of a package's newest version."""
        return {s.kit["class"] for s in self.specs(kit_id, self.latest_any(kit_id))}

    def specs(self, kit_id: str, version: int) -> list:
        """Every spec of a version: its objects', then its animations'."""
        keys = self._keys.get((kit_id, int(version)), [])
        return [s for s in (MOBJECTS.custom.get(k) or ANIMATIONS.custom.get(k) for k in keys) if s is not None]

    def usable(self) -> list:
        """The specs anyone can add: the newest version of each listed package."""
        specs = []
        for kit in self.listed():
            latest = self.latest(kit["id"])
            specs += [s for s in self.specs(kit["id"], latest) if not s.blocked] if latest else []
        return specs

    def libraries(self) -> dict[str, dict]:
        """The packages a Code view script (from when the editor had one) may import, for its Python download, by
        package name: the newest version of each listed one. Each: {"id", "version", "name", "package", "requires",
        "author"}."""
        out: dict[str, dict] = {}
        for kit in self.listed():
            version = self.latest(kit["id"])
            manifest = self.library_manifest(kit["id"], version) if version else None
            if manifest is not None:
                out[kit["class"]] = {"id": kit["id"], "version": version, "name": kit["name"], "package": kit["class"],
                                     "requires": manifest[LIBRARY]["requires"], "author": kit["owner_name"]}
        return out

    def check_use(self, key: str, used: bool = False) -> None:
        """Raise unless a custom type may be added to a project now: something new uses its package's newest version;
        `used`: the project has this version already, and may keep it."""
        m = KIT_TYPE_RE.match(key) if isinstance(key, str) else None
        if m is None:
            raise OpError("Unknown custom object or animation.")
        kit, row = self.kit(m.group(1)), self._version(m.group(1), int(m.group(2)))
        if kit is None or row is None or key not in self._keys.get((kit["id"], row["version"]), []):
            raise OpError("That library doesn't exist.")
        if row["status"] == "taken_down":
            raise OpError("That library was taken down.")
        if used:
            return
        if not kit["listed"]:
            raise OpError(f"{kit['name']} isn't offered any more.")
        newest = self.latest(kit["id"])
        if row["version"] != newest:
            raise OpError(f"That is an older version of {kit['name']}: new objects and animations use its newest "
                          f"version, {kit_type(kit['id'], newest, m.group(3) or '')}.")

    def readable(self, kit_id: str, version: int) -> bool:
        """Whether a version's files may be read (to play or download a project that uses it): any kept version that
        wasn't taken down."""
        row = self._version(kit_id, version) if self.kit(kit_id) else None
        return row is not None and row["status"] != "taken_down"

    # ------------------------------------------------------------------ letting old versions go
    def unneeded(self) -> list[tuple[str, int]]:
        """The versions nothing offers any more: every version of a package but its newest, and every version of a
        package whose folder left the repository. Versions once sent for review stay, and so does all of a package
        that was taken down. Each goes for good once no project uses it
        (server/web.py WorkspaceStore.prune_kits)."""
        listed = dict(self._q("SELECT id, listed FROM kits"))
        by_kit: dict[str, list[tuple[int, str]]] = {}
        for kit_id, version, status in self._q("SELECT kit_id, version, status FROM versions"):
            by_kit.setdefault(kit_id, []).append((version, status))
        out = []
        for kit_id, versions in by_kit.items():
            if any(status == "taken_down" for _, status in versions):
                continue
            keep = {v for v, status in versions if status == "pending"}
            if listed.get(kit_id):
                keep.add(max(v for v, _ in versions))
                keep.add(max((v for v, status in versions if status == "public"), default=0))
            out += [(kit_id, v) for v, _ in versions if v not in keep]
        return sorted(out)

    def forget(self, kit_id: str, version: int) -> None:
        """Delete a version for good: its row, its files and its types (a project that still named it would show
        the object as unavailable). A deleted package goes with its last version."""
        version = int(version)
        with self._lock:
            self._q("DELETE FROM versions WHERE kit_id = ? AND version = ?", (kit_id, version))
            for key in self._keys.pop((kit_id, version), []):
                MOBJECTS.custom.pop(key, None)
                ANIMATIONS.custom.pop(key, None)
            shutil.rmtree(self.folder(kit_id, version), ignore_errors=True)
            if not self._q("SELECT 1 FROM versions WHERE kit_id = ?", (kit_id,)):
                for table, column in (("kits", "id"), ("sources", "kit_id")):
                    self._q(f"DELETE FROM {table} WHERE {column} = ?", (kit_id,))
                shutil.rmtree(self.root / kit_id, ignore_errors=True)
