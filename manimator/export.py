"""The Python download: the project as a ZIP that renders with Manim Community Edition as it is, with nothing else to
install. The editor is visual only; people who want to program download this and carry on in Python.

    <Project>/
      Scenes.py          every scene (manim -pqh Scenes.py Intro), found wherever Manim is run from
      Assets/            the pictures and SVG files the scenes show
      Fonts/<Family>/    the fonts the text uses, with their licenses (Scenes.py loads them: nothing to install)
      <package>/         each library the scenes use: its Python package (server/kits.py), with its license
      CodeView/          only for a project with a script from the Code view (which the editor no longer has): the
                         script as it was left (Script.py), its data files, and the libraries it imports
      requirements.txt   the Manim version Manimator matches, and anything the libraries need besides
      ReadMe.txt         how to render it

Only what the project uses goes in. Names are PascalCase, except those a tool decides: a library's folder is the
name Python imports it by, font files and licenses keep their own names, and pip's tools look for
requirements.txt. Fonts are chosen the way the browser engine chooses them (web/js/engine/manim/fonts.js:
FONT_FILES, familyOf, ensureFonts): the default family for text, families named by font= arguments, t2f and markup,
each with the family that draws the characters it lacks.
"""

from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Callable

from . import codegen
from .model.ops import kit_spec, kit_types_in
from .model.project import Project
from .plan import project_plan
from .registry import MOBJECTS
from .registry.params import FILE

FONTS_DIR = Path(__file__).resolve().parent / "web" / "fonts"
MANIM_REQUIREMENT = "manim~=0.21.0"  # the Manim the browser engine is a port of (docs/BrowserEngine.md)
SCENES_FILE = "Scenes.py"
ASSETS_FOLDER = "Assets"
FONTS_FOLDER = codegen.FONTS_FOLDER
CODE_FOLDER = "CodeView"
CODE_FILE = "Script.py"
README_FILE = "ReadMe.txt"
REQUIREMENTS_FILE = "requirements.txt"
# names a library's package folder can't take (compared ignoring case: Windows and macOS do), as they are the
# download's own (server/kits.py refuses them)
LAYOUT_NAMES = frozenset(n.lower() for n in (Path(SCENES_FILE).stem, ASSETS_FOLDER, FONTS_FOLDER, CODE_FOLDER,
                                             Path(README_FILE).stem, Path(REQUIREMENTS_FILE).stem))

# family -> (folder in web/fonts, file name prefix, family for the characters it lacks), as FONT_FILES in fonts.js
FONT_FAMILIES = {
    "Crimson Pro": ("crimson-pro", "CrimsonPro", "DejaVu Serif"),
    "STIX Two Text": ("stix-two-text", "STIXTwoText", "DejaVu Serif"),
    "Tinos": ("tinos", "Tinos", "DejaVu Serif"),
    "CMU Serif": ("cmu-serif", "CMUSerif", "DejaVu Serif"),
    "Source Serif 4": ("source-serif-4", "SourceSerif4", "DejaVu Serif"),
    "Inter": ("inter", "Inter", "DejaVu Sans"),
    "Geist": ("geist", "Geist", "DejaVu Sans"),
    "Source Sans 3": ("source-sans-3", "SourceSans3", "DejaVu Sans"),
    "IBM Plex Sans": ("ibm-plex-sans", "IBMPlexSans", "DejaVu Sans"),
    "Lato": ("lato", "Lato", "DejaVu Sans"),
    "DejaVu Sans": ("dejavu", "DejaVuSans", None),
    "DejaVu Sans Mono": ("dejavu", "DejaVuSansMono", "DejaVu Sans"),
    "DejaVu Serif": ("dejavu", "DejaVuSerif", "DejaVu Sans"),
}
GENERIC = {"sans": "DejaVu Sans", "sans-serif": "DejaVu Sans", "serif": "DejaVu Serif", "monospace": "DejaVu Sans Mono",
           "mono": "DejaVu Sans Mono"}
_FACES = ("-Regular", "", "-Bold", "-Italic", "-BoldItalic")  # DejaVu's regular faces have no "-Regular"
_LICENSES = ("OFL.txt", "LICENSE")
_MARKUP_FONT = re.compile(r"""\b(?:font|face|font_family|font_desc)\s*=\s*(["'])(.*?)\1""")
_STORED_HASH = re.compile(r"-[0-9a-f]{8}$")  # an upload's stored name ends its stem with a hash (server/web.py)
_DATA_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,79}")  # how the Code view let data files be named
# what installing Manim brings with it (its own requirements), which libraries may ask for (server/kits.py)
MANIM_BRINGS = frozenset({"networkx", "numpy", "pillow", "scipy"})


def pascal_case(text, fallback: str = "") -> str:
    """"My talk: part 1" -> "MyTalkPart1": the words of a name, each starting with a capital, nothing between them.
    Accents are dropped ("Café" -> "Cafe"); a name with no Latin letters or digits gets `fallback`."""
    plain = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode()
    return "".join(w[:1].upper() + w[1:] for w in re.findall(r"[A-Za-z0-9]+", plain)) or fallback


def font_folder(family: str) -> str:
    """The family's folder under Fonts/ in the download ("DejaVu" holds the three DejaVu families)."""
    folder, prefix, _fallback = FONT_FAMILIES[family]
    return "DejaVu" if folder == "dejavu" else prefix


def family_of(name) -> str:
    """The bundled family a font name gets (as the engine's familyOf): unknown names get DejaVu Sans."""
    n = str(name or "").split(",")[0].strip().lower()
    if not n:
        return codegen.TEXT_FONT
    if n in GENERIC:
        return GENERIC[n]
    return next((f for f in FONT_FAMILIES if f.lower() == n), "DejaVu Sans")


def _named_fonts(value, key=None, out=None) -> set[str]:
    """Font names anywhere in a plan: font= arguments, t2f values, and markup's font attributes."""
    out = set() if out is None else out
    if isinstance(value, str):
        if key == "font":
            out.add(value)
        out.update(m.group(2) for m in _MARKUP_FONT.finditer(value))
    elif isinstance(value, list):
        for v in value:
            _named_fonts(v, None, out)
    elif isinstance(value, dict):
        for k, v in value.items():
            if k == "t2f" and isinstance(v, dict):
                out.update(str(f) for f in v.values())
            _named_fonts(v, k, out)
    return out


def used_families(project: Project, sources: list[str]) -> list[str]:
    """The families the project's text is drawn with, each followed by the one for characters it lacks."""
    want = []
    if codegen.uses_text(sources):
        want.append(codegen.TEXT_FONT)
    want += sorted({family_of(n) for n in _named_fonts(project_plan(project)) if str(n).strip()})
    families = []
    for fam in want:
        for f in (fam, FONT_FAMILIES[fam][2]):  # one level, as the engine loads them
            if f and f not in families:
                families.append(f)
    return families


def font_files(family: str) -> list[Path]:
    folder, prefix, _fallback = FONT_FAMILIES[family]
    return [FONTS_DIR / folder / f"{prefix}{face}.ttf" for face in _FACES
            if (FONTS_DIR / folder / f"{prefix}{face}.ttf").is_file()]


def used_assets(project: Project) -> list[str]:
    """The uploaded files the project's objects show (by their stored names): any object's file setting, a
    library's too."""
    names = set()
    for scene in project.scenes:
        for m in scene.mobjects:
            for p in MOBJECTS[m.type].params:
                value = m.params.get(p.name)
                if p.kind == FILE and isinstance(value, str) and value:
                    names.add(value)
    return sorted(names)


def asset_names(stored: list[str]) -> dict[str, str]:
    """The name each upload gets in Assets/: its own name as it was uploaded, in PascalCase ("my photo.png", stored
    as "my_photo-1a2b3c4d.png", is MyPhoto.png). Two that come out the same, ignoring case, are numbered."""
    out, taken = {}, set()
    for name in stored:
        path = Path(name)
        base = pascal_case(_STORED_HASH.sub("", path.stem), "File")
        new, n = base, 1
        while f"{new}{path.suffix.lower()}".lower() in taken:
            n += 1
            new = f"{base}{n}"
        out[name] = f"{new}{path.suffix.lower()}"
        taken.add(out[name].lower())
    return out


def zip_name(project_name: str) -> str:
    """The download's folder (and, with .zip, file) name: the project's name in PascalCase."""
    return pascal_case(project_name, "Project")[:60]


def used_kits(project: Project) -> list[dict]:
    """The libraries (Python packages, server/kits.py) the project uses that are available: each one's kit info,
    one per package."""
    out: dict[str, dict] = {}
    for key in kit_types_in(project):
        spec = kit_spec(key)
        if spec is not None and spec.kit and not spec.blocked:
            out.setdefault(spec.kit["package"], spec.kit)
    return list(out.values())


def script(project: Project) -> dict | None:
    """The project's script from the Code view, if it has one with anything in it: {"text", "files"}."""
    code = project.code
    return code if code and code.get("text", "").strip() else None


_IMPORT = re.compile(r"^[ \t]*import[ \t]+([^\n#;]+)", re.M)
_FROM = re.compile(r"^[ \t]*from[ \t]+([A-Za-z_][A-Za-z0-9_]*)[.A-Za-z0-9_]*[ \t]+import\b", re.M)


def imported_packages(code: str) -> list[str]:
    """The top-level packages a Python script imports (`import manimchem`, `from manimchem.twoD import x`), in order,
    each once: a Code view script gets those that are libraries its owner has (KitStore.libraries)."""
    names = []
    for m in re.finditer(f"{_IMPORT.pattern}|{_FROM.pattern}", code, re.M):
        if m.group(2):
            names.append(m.group(2))
            continue
        for part in m.group(1).split(","):
            words = part.split()  # "manimchem.twoD as mc"
            if words:
                top = words[0].split(".")[0]
                if top.isidentifier():
                    names.append(top)
    return list(dict.fromkeys(names))


def _credit(k: dict) -> str:
    """"manimchem 0.7.0 by SavithOnline (MIT)"."""
    label = k.get("label") or k.get("version_label") or ""
    return (f"{k['name']} {label}".rstrip() + f" by {k.get('author') or 'unknown'}"
            + (f" ({k['license']})" if k.get("license") else ""))


def readme(project_name: str, project: Project, assets: list[str], families: list[str], kits: list[dict] = (),
           code: dict | None = None, code_kits: list[dict] = ()) -> str:
    q = project.settings.quality
    names = [codegen.safe_identifier(s.name) for s in project.scenes]
    width = max(len(n) for n in names)
    col = 19
    everyone = list({k["package"]: k for k in [*kits, *code_kits]}.values())
    extra = list(dict.fromkeys(r for k in everyone for r in k.get("requires", []) if r not in MANIM_BRINGS))
    lines = [
        f"{project_name}",
        "Made with Manimator (https://manimator.app). This folder renders with Manim Community Edition"
        + (": the libraries it uses are in it." if everyone else "."),
        "",
        "To render",
        "1. Install Manim Community Edition (https://docs.manim.community/en/stable/installation.html), or in a",
        "   terminal in this folder:",
        f"     pip install -r {REQUIREMENTS_FILE}",
        *([f"   The libraries also need {', '.join(extra)}, which that installs too."] if extra else []),
        "   Formulas (MathTex, Tex) and numbers on axes also need LaTeX (MiKTeX or TeX Live).",
        f"2. Render a scene. In a terminal in this folder (the one with {SCENES_FILE}):",
        f"     manim -pq{q} {SCENES_FILE} {names[0]}",
        "   -ql 480p, -qm 720p, -qh 1080p, -qp 1440p, -qk 4K. The videos are saved in media/videos/.",
        "",
        "Scenes",
        *(f"  {n.ljust(width)}   manim -pq{q} {SCENES_FILE} {n}" for n in names),
        "",
        "In this folder",
        f"  {SCENES_FILE.ljust(col)}the scenes, as Python you can keep editing",
    ]
    if assets:
        lines.append(f"  {(ASSETS_FOLDER + '/').ljust(col)}the pictures and SVG files the scenes show")
    if families:
        lines.append(f"  {(FONTS_FOLDER + '/').ljust(col)}the fonts the text uses ({SCENES_FILE} loads them: nothing to "
                     "install),")
        lines.append(f"  {''.ljust(col)}each with its license: {', '.join(families)}")
    for k in kits:
        lines.append(f"  {(k['package'] + '/').ljust(col)}the library {k['name']}: its Python package")
    if code:
        lines.append(f"  {(CODE_FOLDER + '/').ljust(col)}the script you wrote in the Code view, with "
                     + ("its data files and libraries" if code.get("files") and code_kits
                        else "its data files" if code.get("files") else "its libraries" if code_kits
                        else "nothing else it needs from Manimator"))
    lines += [f"  {REQUIREMENTS_FILE.ljust(col)}the Manim version Manimator matches"
              + (", and what the libraries need" if kits or code_kits else ""), ""]
    if code:
        lines += ["Your Code view script",
                  "Manimator's editor is visual now, so the script you wrote in its Code view is kept here, as you left",
                  f"it. Render it in a terminal in the {CODE_FOLDER} folder:",
                  f"     cd {CODE_FOLDER}",
                  f"     manim -pq{q} {CODE_FILE}",
                  ""]
    if everyone:
        lines += ["Libraries",
                  "These are Python libraries written by the people named below. Manim runs them on your computer like",
                  "any Python program: read their folders before you render if you don't know them.",
                  *(f"  {(k['package'] + '/').ljust(col)}{_credit(k)}" for k in everyone), ""]
    return "\n".join(lines)


def export_zip(project: Project, project_name: str, asset_path: Callable[[str], Path | None],
               package_files: Callable[[str, int], dict[str, str]] | None = None,
               code_libraries: list[dict] = ()) -> tuple[str, bytes]:
    """The project as a ZIP that renders with Manim CE: (file name, bytes). `asset_path` finds an uploaded file by
    its stored name (None if it is gone); `package_files(library id, version)` a library's package folder
    (KitStore.library_files: path -> text). `code_libraries`: for a project with a Code view script, the libraries it
    imports (KitStore.libraries entries: id, version, name, package, requires, author)."""
    root = zip_name(project_name)
    renamed = asset_names([name for name in used_assets(project) if asset_path(name) is not None])
    with codegen.asset_root(ASSETS_FOLDER, renamed):
        sources = [codegen.scene_source(scene, project) for scene in project.scenes]
        families = used_families(project, sources)
        source = codegen.project_source(project, SCENES_FILE, bundled_fonts=bool(families),
                                        bundled_assets=bool(renamed))
    kits = [(k, files) for k in used_kits(project) if package_files and (files := package_files(k["id"], k["version"]))]
    code = script(project)
    code_kits = [(lib, files) for lib in code_libraries if code and package_files
                 and (files := package_files(lib["id"], lib["version"]))]
    code_files = [(f["name"], path) for f in (code or {}).get("files", [])
                  if _DATA_NAME.fullmatch(f["name"]) and (path := asset_path(f["asset"])) is not None]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{root}/{SCENES_FILE}", source)
        for name, new in renamed.items():
            z.write(asset_path(name), f"{root}/{ASSETS_FOLDER}/{new}")
        for fam in families:
            web_folder, folder = FONTS_DIR / FONT_FAMILIES[fam][0], font_folder(fam)
            for file in font_files(fam):
                z.write(file, f"{root}/{FONTS_FOLDER}/{folder}/{file.name}")
            for lic in _LICENSES:
                if (web_folder / lic).is_file() and f"{root}/{FONTS_FOLDER}/{folder}/{lic}" not in z.namelist():
                    z.write(web_folder / lic, f"{root}/{FONTS_FOLDER}/{folder}/{lic}")
        needs = [MANIM_REQUIREMENT]
        for k, files in kits:
            for name, text in sorted(files.items()):
                z.writestr(f"{root}/{name}", text)
            needs += [r for r in k.get("requires", []) if r not in needs]
        if code:
            z.writestr(f"{root}/{CODE_FOLDER}/{CODE_FILE}", code["text"])
            for name, path in code_files:  # under the names the script opens them by
                z.write(path, f"{root}/{CODE_FOLDER}/{name}")
            for lib, files in code_kits:
                for name, text in sorted(files.items()):
                    z.writestr(f"{root}/{CODE_FOLDER}/{name}", text)
                needs += [r for r in lib.get("requires", []) if r not in needs]
        z.writestr(f"{root}/{REQUIREMENTS_FILE}", "\n".join(needs) + "\n")
        z.writestr(f"{root}/{README_FILE}", readme(project_name, project, list(renamed.values()), families,
                                                   [k for k, _ in kits], code, [lib for lib, _ in code_kits]))
    return f"{root}.zip", buf.getvalue()
