"""Customizations: Python libraries, uploaded as .manimkit files or added from the gallery.

A customization is a Python package written in plain Manim, in a zip:
    manifest.json   what it is: {"manimkit": 3, "name", "version", "description", "license", "author",
                    "library": {"package": "manimchem", "requires": ["networkx"]},
                    "objects": [{"class", "name", "description", "style", "params": [...]}, ...],
                    "animations": [{"class", "name", "description", "params", "introducer", "remover",
                                    "run_time", "only": [object classes]}, ...]}
    <package>/      the package: __init__.py, more .py files, and the text data files it reads
    README.md       optional; LICENSE(.md/.txt) optional, and goes with the package into downloads.

Code view scripts import it by its name (`from manimchem import *`). "objects" and "animations" are the classes the
visual editor offers, with the settings it shows: each object is the type "kit:<id>:<version>:<Class>" and each
animation too (it plays only on the objects its "only" names, or on any object). Both run the package's Python in
the visitor's browser (Pyodide, on Manimator's own `manim` module, web/js/code/manim.py): the editor's sandbox
(web/sandbox/) builds the objects by calling the classes with their settings. The Python download puts the package
next to scene.py, where real Manim runs it. `requires`: Pyodide packages it imports (PYODIDE_PACKAGES).

The server never runs package code: its .py files are only parsed (ast). Each version is kept until no project uses
it (a project pins "kit:<id>:<version>:<Class>"), so a project never breaks because its author changed the package.
Every version's classes are specs in MOBJECTS and ANIMATIONS (registry/custom.py) from the moment the server starts.

Uploads stay with the account that made them. The gallery's packages come from a GitHub repository instead
(server/github.py: Libraries/<Name>/, added there with a pull request), owned by "repo:<owner>/<name>", which no
account is, and credited to the GitHub user their manifest names as "author". Customizations of the earlier formats
(an object written twice, in kit.js and kit.py) are deleted when the store opens (KitStore._purge_old).
"""

from __future__ import annotations

import ast
import hashlib
import io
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
import zipfile
from dataclasses import replace
from pathlib import Path

from ..registry import ANIMATIONS, MOBJECTS
from ..registry.animations import AnimSpec
from ..registry.custom import KIT_TYPE_RE, UNAVAILABLE, Unavailable, kit_type
from ..registry.mobjects import LINE, NONE, SHAPE, TEXTISH, MobjectSpec
from ..registry.params import (
    ANGLE, BOOL, COLOR, DIRECTION, DIRECTION_VECTORS, ENUM, FLOAT, FONT, INT, POINT, STR, TEXT, VECTOR, Param,
)
from ..registry.reserved import MANIM_NAMES
from .session import OpError, coerce

FORMAT = 3  # manifest.json's "manimkit": a Python library
SUFFIX = ".manimkit"
LIBRARY = "library"
STYLES = {"none": NONE, "shape": SHAPE, "line": LINE, "text": TEXTISH}
PARAM_KINDS = (FLOAT, INT, BOOL, COLOR, STR, TEXT, DIRECTION, ENUM, ANGLE, POINT, VECTOR, FONT)
MAX_PARAMS = 20
MAX_OBJECTS = 20
MAX_ANIMATIONS = 20
DESCRIPTION_WORDS = 25  # the package's description, shown whole on its card
CLASS_RE = re.compile(r"^[A-Z][A-Za-z0-9]{0,39}$")
PARAM_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
# Arguments a class mustn't take as settings: Manim passes or uses these itself.
RESERVED_PARAMS = {"mobject", "mobjects", "run_time", "rate_func", "lag_ratio", "name", "self", "args", "kwargs",
                   "target", "dim", "z_index", "introducer", "remover", "suspend_mobject_updating"}
MANIFEST_FIELDS = {"manimkit", "name", "version", "description", "license", "author", LIBRARY, "objects",
                   "animations"}
OBJECT_FIELDS = {"class", "name", "description", "style", "params"}
ANIMATION_FIELDS = {"class", "name", "description", "params", "introducer", "remover", "run_time", "only"}
AUTHOR_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}$")  # a GitHub user name
REPO_OWNER = "repo:"  # a repository's packages are owned by "repo:<owner>/<name>" (no account's key looks like it)
GITHUB = "https://github.com"
_JUNK = re.compile(r"(^|/)(__MACOSX/|\.DS_Store$|Thumbs\.db$|desktop\.ini$)")
MAX_PACKAGE = 4 * 1024 * 1024  # the .manimkit file
MAX_UNPACKED = 12 * 1024 * 1024
MAX_FILE = 2 * 1024 * 1024
MAX_FILES = 400
TOP_FILES = {"manifest.json": 64 * 1024, "README.md": 64 * 1024, "LICENSE": 64 * 1024, "LICENSE.md": 64 * 1024,
             "LICENSE.txt": 64 * 1024}
PACKAGE_SUFFIXES = (".py", ".csv", ".tsv", ".json", ".txt", ".md", ".mol", ".sdf", ".xml", ".dat")
PART_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")
PACKAGE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
# what a library may ask the browser's Python to load first (Pyodide 0.26.4's own packages)
PYODIDE_PACKAGES = ("biopython", "mpmath", "networkx", "pandas", "pillow", "pyyaml", "regex", "scipy", "shapely", "sympy")
# import names a library can't take: Python's own modules, the Code view's and the packages above (by import name)
RESERVED_PACKAGES = {"manim", "manimlib", "customizations", "numpy", "np", "js", "pyodide", "pyodide_js", "micropip",
                     "_manimator", "scene", "networkx", "pandas", "scipy", "sympy", "mpmath", "PIL", "yaml", "regex",
                     "shapely", "Bio", "pytest", "setuptools", "pip"}
STATUSES = ("private", "pending", "public", "rejected", "taken_down")  # pending, rejected: from when uploads were reviewed


class KitError(OpError):
    """A package that can't be used; the message says what to fix."""


# ---------------------------------------------------------------------- reading a package


def read_package(data: bytes) -> dict[str, str]:
    """The package's files (path -> text), checked for size and shape: manifest.json, README.md, its license and its
    package folder. Nothing in it is run or written out under a name it chose that isn't checked (_path)."""
    if not data:
        raise KitError("That file is empty.")
    if len(data) > MAX_PACKAGE:
        raise KitError(f"A {SUFFIX} file can be up to {MAX_PACKAGE // (1024 * 1024)} MB.")
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        entries = [i for i in z.infolist() if not i.is_dir() and not _JUNK.search(i.filename.replace("\\", "/"))]
    except (zipfile.BadZipFile, ValueError, OSError):
        raise KitError(f"That isn't a {SUFFIX} file (it must be a zip).") from None
    if len(entries) > MAX_FILES:
        raise KitError(f"A {SUFFIX} file holds up to {MAX_FILES} files.")
    names = [i.filename.replace("\\", "/") for i in entries]
    tops = {n.split("/", 1)[0] for n in names}
    one_folder = len(tops) == 1 and all("/" in n for n in names) and "manifest.json" not in tops
    prefix = f"{next(iter(tops))}/" if one_folder and entries else ""  # one folder zipped
    files: dict[str, str] = {}
    total = 0
    for info, name in zip(entries, names):
        rel = _path(name[len(prefix):])
        if rel in files:
            raise KitError(f"{rel} is in the package twice.")
        if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise KitError(f"{rel} is encrypted or packed in a way {SUFFIX} files can't use.")
        limit = TOP_FILES.get(rel, MAX_FILE)
        total += info.file_size
        if info.file_size > limit:
            raise KitError(f"{rel} is too large (up to {limit // 1024} KB).")
        if total > MAX_UNPACKED:
            raise KitError(f"A package's files can be up to {MAX_UNPACKED // (1024 * 1024)} MB in all.")
        try:
            with z.open(info) as f:
                raw = f.read(limit + 1)
        except (zipfile.BadZipFile, ValueError, OSError, EOFError, RuntimeError):
            raise KitError(f"{rel} can't be read from the zip.") from None
        if len(raw) > limit:
            raise KitError(f"{rel} is too large (up to {limit // 1024} KB).")
        files[rel] = _text_file(rel, raw)
    if "manifest.json" not in files:
        raise KitError("The package needs its manifest.json.")
    return files


def _path(name: str) -> str:
    """A package file's path, checked: plain names in folders (no "..", no hidden files), a known kind of file."""
    parts = name.split("/")
    if len(parts) > 8 or not all(PART_RE.match(part) and not part.startswith(".") for part in parts):
        raise KitError(f"Unexpected file {name[:80]!r}: use plain file and folder names.")
    if len(parts) == 1:
        if name not in TOP_FILES:
            raise KitError(f"Unexpected file {name[:80]!r}: next to manifest.json a customization holds only its "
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
        limit = TOP_FILES.get(rel, MAX_FILE)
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


def _param(raw, where: str) -> Param:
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
        raise KitError(f"manifest.json: \"{value}\" is already a Manim or Manimator name, or another of your "
                       "customizations' classes; choose another class name.")
    return value


def _params(raw, where: str) -> tuple[Param, ...]:
    params = raw if raw is not None else []
    if not isinstance(params, list) or len(params) > MAX_PARAMS:
        raise KitError(f"manifest.json: {where} must be a list of up to {MAX_PARAMS} settings.")
    built = tuple(_param(p, f"{where}[{i}]") for i, p in enumerate(params))
    if len({p.name for p in built}) != len(built):
        raise KitError(f"manifest.json: two settings in {where} have the same name.")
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
    """The package's description: its card shows all of it, so a new upload keeps it to DESCRIPTION_WORDS words (a
    version kept from before may have more)."""
    text = _text(value, "description", 200)
    if not stored and len(text.split()) > DESCRIPTION_WORDS:
        raise KitError(f"manifest.json: description can be up to {DESCRIPTION_WORDS} words.")
    return text


def _author(value) -> str:
    """Who wrote the package, by their GitHub user name: the gallery credits them with it (an upload is credited to
    its account instead)."""
    text = _text(value, "author", 39)
    if text and not AUTHOR_RE.match(text):
        raise KitError("manifest.json: author must be a GitHub user name, like \"SavithOnline\".")
    return text


def read_manifest(text: str, taken_names=frozenset(), stored: bool = False) -> dict:
    """The manifest, checked: {"format", "name", "version", "description", "license", "author",
    "library": {"package", "requires"}, "objects": [{"class", "name", "description", "style", "params" (Params)}],
    "animations": [{"class", "name", "description", "params", "introducer", "remover", "run_time", "only"}],
    "classes": every class name, objects first}. `taken_names`: classes the uploader's other packages have.
    `stored`: a version kept from before (its description may be longer)."""
    try:
        raw = json.loads(text)
    except ValueError as e:
        raise KitError(f"manifest.json isn't valid JSON ({e}).") from None
    if not isinstance(raw, dict):
        raise KitError("manifest.json must be a JSON object.")
    if raw.get("manimkit") != FORMAT or not isinstance(raw.get(LIBRARY), dict):
        raise KitError(f"manifest.json: a customization is a Python library: \"manimkit\": {FORMAT}, with "
                       "\"library\": {\"package\": \"manimchem\"} and the \"objects\" and \"animations\" the editor "
                       "offers.")
    _fields(raw, MANIFEST_FIELDS, "")
    lib = raw[LIBRARY]
    _fields(lib, {"package", "requires"}, "library: ")
    package = lib.get("package")
    if not isinstance(package, str) or not PACKAGE_RE.match(package) or keyword.iskeyword(package):
        raise KitError("manifest.json: library.package must be the name scripts import it by, like \"manimchem\".")
    if package in RESERVED_PACKAGES or package in sys.stdlib_module_names:
        raise KitError(f"manifest.json: library.package can't be {package!r}: Python or Manimator uses that name.")
    requires = lib.get("requires") or []
    if not isinstance(requires, list) or not all(isinstance(r, str) for r in requires) or len(requires) > 10:
        raise KitError("manifest.json: library.requires must be a list of package names.")
    unknown = [r for r in requires if r not in PYODIDE_PACKAGES]
    if unknown:
        raise KitError(f"manifest.json: library.requires can name only {', '.join(PYODIDE_PACKAGES)} (the browser's "
                       f"Python has those), not {unknown[0][:40]!r}.")
    out = {"format": FORMAT, "name": _text(raw.get("name"), "name", 40, required=True),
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
                               "style": _style(o, f"{where}."), "params": _params(o.get("params"), f"{where}.params")})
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
        raise KitError(f"The customization needs its package folder {package}/ with {package}/__init__.py "
                       "(manifest.json names the package).")
    stray = [n for n in files if "/" in n and not n.startswith(f"{package}/")]
    if stray:
        raise KitError(f"Unexpected file {stray[0][:80]!r}: a customization holds one package folder, {package}/.")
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


def make_specs(kit: dict, version: int, manifest: dict, meta: dict, blocked: bool = False) -> list:
    """The specs a package version adds to the registry: a MobjectSpec for each object it offers the editor, then an
    AnimSpec for each animation (which plays only on the objects its "only" names, or on any)."""
    package = manifest[LIBRARY]["package"]
    info = {"id": kit["id"], "version": version, "label": manifest["version"], "name": manifest["name"],
            "module": package, "package": package, "requires": manifest[LIBRARY]["requires"],
            "author": kit["owner_name"], "license": manifest["license"], **meta}
    out = []
    for o in manifest["objects"]:
        # no style set at first: the package's own colors show until the user picks others
        out.append(MobjectSpec(kit_type(kit["id"], version, o["class"]), "Custom", "✦", object_name(o["class"]),
                               STYLES[o["style"]], {}, _passed(o["params"]),
                               build=_blocked if blocked else _build(o["class"]),
                               description=UNAVAILABLE if blocked else o["description"] or o["name"],
                               kit={**info, "class": o["class"], "kind": "object", "title": o["name"]},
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
    """The customization versions a project (as JSON) names, as {(kit id, version)}."""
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
            "CREATE TABLE IF NOT EXISTS library (user TEXT NOT NULL, kit_id TEXT NOT NULL, added REAL NOT NULL, "
            "PRIMARY KEY (user, kit_id))",
            "CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY AUTOINCREMENT, kit_id TEXT NOT NULL, "
            "user TEXT NOT NULL, reason TEXT NOT NULL, created REAL NOT NULL, handled INTEGER NOT NULL DEFAULT 0)",
            # the gallery's packages: which folder of which repository each one is, and the hash of the files its
            # newest version came with (files_digest)
            "CREATE TABLE IF NOT EXISTS sources (kit_id TEXT PRIMARY KEY, repo TEXT NOT NULL, folder TEXT NOT NULL, "
            "files TEXT NOT NULL, UNIQUE (repo, folder))",
        ):
            self._db.execute(sql)
        if "description" not in {r[1] for r in self._q("PRAGMA table_info(kits)")}:
            # the description its author wrote on the site (NULL: each version's manifest has its own)
            self._db.execute("ALTER TABLE kits ADD COLUMN description TEXT")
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
        """Customizations are Python libraries (FORMAT): every package with a version of an earlier format (an object
        written in kit.js and kit.py, or a library without editor objects) is deleted for good, with its files, its
        place in libraries and its reports. Projects that used one show its objects as unavailable."""
        old = set()
        for kit_id, text in self._q("SELECT kit_id, manifest FROM versions"):
            try:
                manifest = json.loads(text)
            except ValueError:
                manifest = {}
            if not isinstance(manifest, dict) or manifest.get("manimkit") != FORMAT:
                old.add(kit_id)
        old |= {r[0] for r in self._q("SELECT id FROM kits WHERE id NOT IN (SELECT kit_id FROM versions)")}
        for kit_id in sorted(old):
            for table, column in (("versions", "kit_id"), ("kits", "id"), ("library", "kit_id"),
                                  ("reports", "kit_id"), ("sources", "kit_id")):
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
        """A library version's package folder (path -> text): what the Code view writes into its Python and the code
        download puts next to scene.py. Its license goes in the folder too."""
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
            specs = make_specs(kit, version, manifest, {"status": row["status"]}, blocked=taken_down)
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

    def owned(self, owner: str, listed_only: bool = True) -> list[dict]:
        sql = "SELECT id, owner, owner_name, kind, class, name, created, listed FROM kits WHERE owner = ?"
        rows = self._q(sql + (" AND listed = 1" if listed_only else "") + " ORDER BY created DESC", (owner,))
        return [self._kit_row(r) for r in rows]

    def summary(self, kit: dict, viewer: str | None = None, shown: int = 0) -> dict:
        """A package as the Customizations page lists it, as of version `shown` (default: the newest usable one): its
        package, what it needs, and the objects and animations it offers the editor."""
        shown = shown or self.latest(kit["id"])
        manifest = self.library_manifest(kit["id"], shown) or {}
        written = self.written_description(kit["id"])
        source = self.source(kit["id"], shown)
        specs = self.specs(kit["id"], shown) if shown else []
        part = lambda s: {"type": s.key, "class": s.kit["class"], "name": s.kit.get("title") or s.label,  # noqa: E731
                          "description": s.description}
        objects = [part(s) for s in specs if s.kit["kind"] == "object"]
        return {"id": kit["id"], "name": kit["name"], "kind": LIBRARY, "class": kit["class"], "package": kit["class"],
                "requires": manifest.get(LIBRARY, {}).get("requires", []),
                "author": kit["owner_name"], "author_url": f"{GITHUB}/{kit['owner_name']}" if source else "",
                "mine": viewer == kit["owner"], "created": kit["created"], "listed": kit["listed"],
                "type": objects[0]["type"] if objects else None,
                "description": written if written is not None else manifest.get("description", ""),
                "objects": objects, "animations": [part(s) for s in specs if s.kit["kind"] == "animation"],
                "source": source,
                "versions": [{"version": v["version"], "label": v["manifest"].get("version", ""),
                              "status": v["status"], "reason": v["reason"], "created": v["created"]}
                             for v in self.versions(kit["id"])]}


    def source(self, kit_id: str, version: int = 0) -> dict | None:
        """Where a gallery package's version came from, {"repo", "folder", "url"} (its folder on GitHub at that
        commit); None for an upload."""
        rows = self._q("SELECT s.repo, s.folder, v.source FROM sources s LEFT JOIN versions v "
                       "ON v.kit_id = s.kit_id AND v.version = ? WHERE s.kit_id = ?", (int(version), kit_id))
        if not rows:
            return None
        repo, folder, commit = rows[0]
        kit = self.kit(kit_id)
        top = "Libraries" if kit and kit["kind"] == LIBRARY else "Kits"
        return {"repo": repo, "folder": folder, "url": f"{GITHUB}/{repo}/tree/{commit or 'HEAD'}/{top}/{folder}"}

    def spec(self, kit_id: str, version: int):
        """A version's first object's spec (its card picture and preview show it), or None."""
        keys = self._keys.get((kit_id, int(version)), [])
        return next((MOBJECTS.custom[k] for k in keys if k in MOBJECTS.custom), None)

    def specs(self, kit_id: str, version: int) -> list:
        """Every spec of a version: its object's, then its animations'."""
        keys = self._keys.get((kit_id, int(version)), [])
        return [s for s in (MOBJECTS.custom.get(k) or ANIMATIONS.custom.get(k) for k in keys) if s is not None]

    def classes(self, kit_id: str) -> set[str]:
        """The class names of a package's newest version (a library has none)."""
        return {s.kit["class"] for s in self.specs(kit_id, self.latest_any(kit_id))}

    def packages(self, owner: str, but: str | None = None) -> set[str]:
        """The import names of an owner's listed libraries (but `but`'s): each takes its own."""
        return {k["class"] for k in self.owned(owner) if k["kind"] == LIBRARY and k["id"] != but}

    def written_description(self, kit_id: str) -> str | None:
        """The description the author wrote on the site, which every version shows; None if they haven't."""
        rows = self._q("SELECT description FROM kits WHERE id = ?", (kit_id,))
        return rows[0][0] if rows else None

    def describe(self, owner: str, kit_id: str, text) -> None:
        """The author changes the package's description: every version shows it, until a new version's manifest.json
        brings a different one."""
        kit = self.kit(kit_id)
        if kit is None or kit["owner"] != owner or not kit["listed"]:
            raise KitError("That customization isn't yours to change.")
        if not isinstance(text, str):
            raise KitError("The description must be text.")
        text = " ".join(text.split())
        if len(text) > 200 or len(text.split()) > DESCRIPTION_WORDS:
            raise KitError(f"A description can be up to {DESCRIPTION_WORDS} words.")
        self._q("UPDATE kits SET description = ? WHERE id = ?", (text, kit_id))
        for v in self.versions(kit_id):
            self._register(kit_id, v["version"])

    # ------------------------------------------------------------------ adding
    def add(self, owner: str, owner_name: str, data: bytes, limit: int, kit_id: str | None = None,
            upgrade: bool = False) -> dict:
        """A new package (or, with `kit_id`, a new version of the owner's package). Returns its row. `upgrade`: a
        bigger plan keeps more (the limit message says so)."""
        files = read_package(data)
        with self._lock:
            kit = self.kit(kit_id) if kit_id else None
            if kit_id and (kit is None or kit["owner"] != owner or not kit["listed"]):
                raise KitError("That customization isn't yours to change.")
            if kit is not None and self._q("SELECT 1 FROM versions WHERE kit_id = ? AND status = 'taken_down'",
                                           (kit["id"],)):
                raise KitError("That customization was taken down, so it can't get new versions.")
            if kit is None and len(self.owned(owner)) >= limit:
                raise KitError(f"You can keep up to {limit} customization{'s' if limit != 1 else ''}. "
                               f"Delete one first{', or upgrade' if upgrade else ''}.")
            manifest = self._checked(owner, files, kit)
            kit = self._new_kit(owner, owner_name, manifest) if kit is None else self._renew(kit, owner_name, manifest)
            self._store(kit["id"], files, "private")
            return self.kit(kit["id"])

    def _checked(self, owner: str, files: dict[str, str], kit: dict | None) -> dict:
        """A package's manifest, checked with its files: a new version keeps its package name; one owner's packages
        have different package names and class names."""
        others = [k for k in self.owned(owner) if kit is None or k["id"] != kit["id"]]
        manifest = read_manifest(files["manifest.json"], set().union(*(self.classes(k["id"]) for k in others)))
        package = manifest[LIBRARY]["package"]
        if kit is not None and package != kit["class"]:
            raise KitError(f"A new version must keep the package name {kit['class']} (start a new customization to "
                           "change that).")
        if package in {k["class"] for k in others}:
            raise KitError(f"You have a customization called {package} already.")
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
        before = self._version(kit["id"], self.latest_any(kit["id"]))
        if before and manifest["description"] != " ".join(str(before["manifest"].get("description") or "").split()):
            # the author changed it in manifest.json: each version shows its own again
            self._db.execute("UPDATE kits SET description = NULL WHERE id = ?", (kit["id"],))
            for v in self.versions(kit["id"]):
                self._register(kit["id"], v["version"])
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

    # ------------------------------------------------------------------ the gallery's packages, from a repository
    def from_repo(self, repo: str, folder: str, raw: dict[str, bytes], commit: str) -> str:
        """A repository's folder Libraries/<folder> as of `commit` (server/github.py): a package in the gallery, credited
        to its manifest's author. Its files changing makes a new version. Returns "added", "updated", "back" (its
        folder came back, unchanged) or "" (nothing changed). Raises KitError when the files don't pass the checks an
        upload passes; the gallery then keeps the version it had."""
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
            manifest = self._checked(owner, files, kit)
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
        """The repository's packages whose folder is gone leave the gallery and every library, as a deleted upload
        does (projects that use one keep it). Returns those folders."""
        gone = []
        for kit_id, folder in self._q("SELECT kit_id, folder FROM sources WHERE repo = ?", (repo,)):
            kit = self.kit(kit_id)
            if folder not in folders and kit is not None and kit["listed"]:
                self._q("UPDATE kits SET listed = 0 WHERE id = ?", (kit_id,))
                self._q("DELETE FROM library WHERE kit_id = ?", (kit_id,))
                gone.append(folder)
        return gone

    def latest_any(self, kit_id: str) -> int:
        return self._q("SELECT MAX(version) FROM versions WHERE kit_id = ?", (kit_id,))[0][0] or 0

    def unlist(self, owner: str, kit_id: str) -> None:
        """Deleting a package takes it off every list; projects that use it keep working."""
        kit = self.kit(kit_id)
        if kit is None or kit["owner"] != owner or not kit["listed"]:
            raise KitError("That customization is already gone.")
        self._q("UPDATE kits SET listed = 0 WHERE id = ?", (kit_id,))
        self._q("DELETE FROM library WHERE kit_id = ?", (kit_id,))

    # ------------------------------------------------------------------ who may use what
    def latest_public(self, kit_id: str) -> int:
        """The newest version anyone may use (the gallery's), 0 if none."""
        return self._q("SELECT MAX(version) FROM versions WHERE kit_id = ? AND status = 'public'", (kit_id,))[0][0] or 0

    def library(self, user: str) -> list[dict]:
        """The public packages a user added from the gallery (still listed and public)."""
        rows = self._q("SELECT k.id, k.owner, k.owner_name, k.kind, k.class, k.name, k.created, k.listed FROM library l "
                       "JOIN kits k ON k.id = l.kit_id WHERE l.user = ? AND k.listed = 1 ORDER BY l.added", (user,))
        return [k for k in (self._kit_row(r) for r in rows) if self.latest_public(k["id"])]

    def usable(self, owner: str) -> list:
        """The specs a user can add: the latest version of each of their packages, and the latest gallery version of
        each package in their library."""
        specs = []
        for kit in self.owned(owner):
            latest = self.latest(kit["id"])
            specs += [s for s in self.specs(kit["id"], latest) if not s.blocked] if latest else []
        for kit in self.library(owner):
            if kit["owner"] == owner:
                continue
            specs += [s for s in self.specs(kit["id"], self.latest_public(kit["id"])) if not s.blocked]
        return specs

    def libraries(self, owner: str) -> dict[str, dict]:
        """The packages a user's Code view scripts may import, by package name: the newest version of each of their
        own, then the newest gallery version of each in their library (a name taken already is left out). Each:
        {"id", "version", "name", "package", "requires", "author", "mine"}."""
        candidates = [(k, self.latest(k["id"]), True) for k in self.owned(owner)]
        candidates += [(k, self.latest_public(k["id"]), False) for k in self.library(owner) if k["owner"] != owner]
        out: dict[str, dict] = {}
        for kit, version, mine in candidates:
            manifest = self.library_manifest(kit["id"], version) if version else None
            if manifest is None or kit["class"] in out:
                continue
            out[kit["class"]] = {"id": kit["id"], "version": version, "name": kit["name"], "package": kit["class"],
                                 "requires": manifest[LIBRARY]["requires"], "author": kit["owner_name"], "mine": mine}
        return out

    def check_use(self, owner: str, allowed: int, key: str, used: bool = False) -> None:
        """Raise unless this user may add this custom type to a project now (`allowed`: their plan's limit): one of
        their own packages, or a gallery version of one in their library. Something new gets the newest version
        they can add, never a deleted package's; `used`: the project has this version already, and may keep it."""
        m = KIT_TYPE_RE.match(key) if isinstance(key, str) else None
        if m is None:
            raise OpError("Unknown custom object or animation.")
        if allowed <= 0:
            raise OpError("Custom objects and animations aren't part of this plan.")
        kit, row = self.kit(m.group(1)), self._version(m.group(1), int(m.group(2)))
        if kit is None or row is None or key not in self._keys.get((kit["id"], row["version"]), []):
            raise OpError("That customization doesn't exist.")
        if row["status"] == "taken_down":
            raise OpError("That customization was taken down.")
        if kit["owner"] != owner and (row["status"] != "public"
                                      or not any(k["id"] == kit["id"] for k in self.library(owner))):
            raise OpError("That customization isn't yours or in your library. Add it from the gallery first.")
        if used:
            return
        if not kit["listed"]:
            raise OpError("That customization was deleted.")
        newest = self.latest(kit["id"]) if kit["owner"] == owner else self.latest_public(kit["id"])
        if row["version"] != newest:
            raise OpError(f"That is an older version of {kit['name']}: new objects and animations use its newest "
                          f"version, {kit_type(kit['id'], newest, m.group(3) or '')}.")

    def readable(self, viewer: str, kit_id: str, version: int, admin: bool = False) -> bool:
        """Whether someone may read a version's files: its author, the site's owner, or anyone if it is in the
        gallery. (A gallery version stays readable, so projects that use it keep playing, unless it is taken down.)"""
        kit, row = self.kit(kit_id), self._version(kit_id, version)
        if kit is None or row is None or row["status"] == "taken_down":
            return False
        return admin or kit["owner"] == viewer or row["status"] == "public"

    # ------------------------------------------------------------------ the site's owner looks after the gallery
    def take_down(self, kit_id: str, reason: str = "") -> None:
        """Stop a package everywhere: its code no longer runs or downloads, and projects show its objects as
        unavailable. It leaves the gallery and every library."""
        if self.kit(kit_id) is None:
            raise KitError("That customization doesn't exist.")
        self._q("UPDATE versions SET status = 'taken_down', reason = ?, decided = ? WHERE kit_id = ?",
                (" ".join(str(reason or "").split())[:300], time.time(), kit_id))
        self._q("DELETE FROM library WHERE kit_id = ?", (kit_id,))
        self.dismiss_reports(kit_id)
        for v in self.versions(kit_id):
            self._register(kit_id, v["version"])

    # ------------------------------------------------------------------ the gallery, libraries and reports
    def gallery(self, query: str = "") -> list[dict]:
        """Listed packages with a version in the gallery, the most recently updated first."""
        rows = self._q("SELECT k.id, k.owner, k.owner_name, k.kind, k.class, k.name, k.created, k.listed, "
                       "MAX(v.decided) FROM kits k JOIN versions v ON v.kit_id = k.id "
                       "WHERE k.listed = 1 AND v.status = 'public' GROUP BY k.id ORDER BY MAX(v.decided) DESC")
        out = []
        q = " ".join(str(query or "").lower().split())
        for r in rows:
            kit = self._kit_row(r[:8])
            shown = self.latest_public(kit["id"]) or self.latest(kit["id"])
            extra = " ".join(f"{s.kit['class']} {s.kit.get('title') or s.label}" for s in self.specs(kit["id"], shown))
            description = (self.library_manifest(kit["id"], shown) or {}).get("description", "")
            text = f"{kit['name']} {kit['owner_name']} {kit['class']} {description} {extra} library python".lower()
            if not q or all(word in text for word in q.split()):
                out.append(kit)
        return out

    def set_library(self, user: str, kit_id: str, add: bool) -> None:
        if add:
            kit = self.kit(kit_id)
            if kit is None or not kit["listed"] or not self.latest_public(kit_id):
                raise KitError("That customization isn't in the gallery.")
            self._q("INSERT OR IGNORE INTO library (user, kit_id, added) VALUES (?, ?, ?)", (user, kit_id, time.time()))
        else:
            self._q("DELETE FROM library WHERE user = ? AND kit_id = ?", (user, kit_id))

    def in_library(self, user: str, kit_id: str) -> bool:
        return bool(self._q("SELECT 1 FROM library WHERE user = ? AND kit_id = ?", (user, kit_id)))

    def report(self, user: str, kit_id: str, reason: str) -> None:
        if self.kit(kit_id) is None or not self.latest_public(kit_id):
            raise KitError("That customization isn't in the gallery.")
        text = " ".join(str(reason or "").split())[:500]
        if not text:
            raise KitError("Say what is wrong with it.")
        if self._q("SELECT 1 FROM reports WHERE kit_id = ? AND user = ? AND handled = 0", (kit_id, user)):
            raise KitError("You already reported it. Thank you: it will be looked at.")
        self._q("INSERT INTO reports (kit_id, user, reason, created) VALUES (?, ?, ?, ?)",
                (kit_id, user, text, time.time()))

    def reports(self) -> list[dict]:
        """Open reports, grouped by package (most reported first)."""
        rows = self._q("SELECT kit_id, reason, created FROM reports WHERE handled = 0 ORDER BY created")
        grouped: dict[str, dict] = {}
        for kid, reason, created in rows:
            kit = self.kit(kid)
            if kit is None:
                continue
            entry = grouped.setdefault(kid, {**self.summary(kit), "reasons": []})
            entry["reasons"].append({"reason": reason, "created": created})
        return sorted(grouped.values(), key=lambda e: -len(e["reasons"]))

    def dismiss_reports(self, kit_id: str) -> None:
        self._q("UPDATE reports SET handled = 1 WHERE kit_id = ?", (kit_id,))

    def review(self, kit_id: str) -> dict:
        """What waits for the site's owner on one package: its open reports."""
        rows = self._q("SELECT reason, created FROM reports WHERE kit_id = ? AND handled = 0 ORDER BY created", (kit_id,))
        return {"reports": [{"reason": r, "created": c} for r, c in rows]}

    # ------------------------------------------------------------------ letting old versions go
    def unneeded(self) -> list[tuple[str, int]]:
        """The versions nothing offers any more: every version of a package but its newest and its newest gallery
        one (the gallery's and libraries'), and every version of a deleted package. Versions once sent for review stay,
        and so does all of a package that was taken down. Each goes for good once no project uses it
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
                for table, column in (("kits", "id"), ("library", "kit_id"), ("reports", "kit_id"),
                                      ("sources", "kit_id")):
                    self._q(f"DELETE FROM {table} WHERE {column} = ?", (kit_id,))
                shutil.rmtree(self.root / kit_id, ignore_errors=True)



def demo_project(key: str, still: bool = False):
    """A small scene that shows a package off (its preview): an object fading in (`still`: on screen from the start,
    for a picture of it), one of its animations playing on it, or (a first-format animation) the animation on a
    square."""
    from .session import Session

    s = Session(kits=lambda _key: None)
    sid = s.project.scenes[0].id
    anim = ANIMATIONS.custom.get(key)
    if key in MOBJECTS.custom:
        mob = s.apply("add_mobject", {"scene_id": sid, "type": key})
        if not still:
            s.apply("add_play_step", {"scene_id": sid, "anim": "FadeIn", "target_id": mob})
    elif anim is not None and anim.only:
        mob = s.apply("add_mobject", {"scene_id": sid, "type": anim.only[0]})
        s.apply("add_play_step", {"scene_id": sid, "anim": key, "target_id": mob})
    else:
        mob = s.apply("add_mobject", {"scene_id": sid, "type": "Square"})
        s.apply("set_style", {"scene_id": sid, "mob_id": mob, "name": "fill_opacity", "value": 0.5})
        s.apply("add_play_step", {"scene_id": sid, "anim": key, "target_id": mob})
    s.apply("add_wait_step", {"scene_id": sid})
    s.project.scenes[0].name = "Preview"
    return s.project
