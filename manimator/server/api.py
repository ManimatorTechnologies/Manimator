"""The HTTP API the browser UI talks to.

Many visitors can share the server. Each gets a private workspace behind a cookie, cannot name any path on the
server, uploads pictures instead, and is held to size and rate limits. Requests for a Host the site doesn't
answer to are refused (DNS rebinding), and every state-changing request needs a custom header, which browsers
won't send cross-origin without a CORS preflight this server never approves.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import mimetypes
import os
import re
from pathlib import Path

from fastapi import Body, Depends, FastAPI, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from ..export import export_zip, imported_packages, script
from ..model import ops
from ..model.project import Project
from ..plan import plan_hash, project_plan, scene_plan
from ..registry.params import AUDIO_TYPES
from . import docs
from .addon import Addon, Core, LayeredFiles
from .catalog import animation_json, catalog, mobject_json
from .github import GitHubKits
from .kits import KitStore
from .mcp import USER_PATH, mount_mcp, site_of
from .plans import local_plan
from .session import OpError
from .web import (
    ASSET_TYPES, COOKIE, DATA_TYPES, MAX_SAVED_ITEM_BYTES, THUMB_MAX, THUMB_MAX_BYTES, VIDEO_TYPES,
    TooFast,
    WebConfig, WorkspaceStore,
)

WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DEV_DIR = Path(__file__).resolve().parents[2] / "tests" / "browser" / "www"
CSP = ("default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; font-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")
DEV_CSP = CSP  # the test pages (tests/browser/www/, /dev/): their scripts come from there
SANDBOX_PAGE = "/static/sandbox/engine.html"
PYODIDE = "https://cdn.jsdelivr.net/pyodide/v0.26.4/full/"  # as web/js/code/PyBridge.js loads it
# Science data that the libraries may read from the user's own browser (manimchem's molecules by
# name): nothing else is reachable from the sandbox.
DATA_SOURCES = ("https://pubchem.ncbi.nlm.nih.gov/rest/pug/",)
SAVED_ITEMS_RE = re.compile(r"^/api/saved/[0-9a-f]{12}/items$")  # a saved presentation's videos, sent one by one
ICONS = ("/favicon.ico", "/apple-touch-icon.png")  # the site's icons (web/favicon/), also served at the top
# browser features no page here uses, so nothing on them (or framed by them) may ask for them
PERMISSIONS = "camera=(), microphone=(), geolocation=(), usb=(), serial=(), hid=(), midi=()"


def page_csp(csp: str, site: str) -> str:
    """The pages' policy as served from `site`: their scripts come only from its /static/ folder, never from elsewhere
    on the site."""
    return csp.replace("script-src 'self'", f"script-src {site}/static/", 1)


def sandbox_csp(site: str, chat: bool = False) -> str:
    """The editor sandbox's own policy (web/sandbox/engine.html): the site's engine and fonts (/static/), Pyodide (the
    browser's Python, which runs the libraries) from its CDN and the science data sources
    they may read (DATA_SOURCES), nothing else: not the site's API, not other sites. Its origin is unique
    (sandboxed), so the site is named, not 'self'. Only this site frames it, except for the chat player's copy
    (`chat`): AI chats show the player from origins of their own, so any page may frame that one (it has no cookies,
    storage or API to give away)."""
    return _python_csp(site, "*" if chat else site)


def _python_csp(site: str, ancestors: str) -> str:
    files = f"{site}/static/"
    return (f"default-src 'none'; script-src {files} {PYODIDE} 'wasm-unsafe-eval'; "
            f"connect-src {files} {PYODIDE} {' '.join(DATA_SOURCES)}; "
            f"img-src blob: data:; style-src 'unsafe-inline'; frame-ancestors {ancestors}; "
            "base-uri 'none'; form-action 'none'; sandbox allow-scripts")


# Posted to by other sites' servers (AI chats): no X-Manimator. They read their own bodies, up to a limit, so they may
# come chunked. An add-on may add paths of its own.
SELF_LIMITED = frozenset({"/mcp", "/mcp/user"})
KITS_WEBHOOK = "/api/kits/github"  # GitHub says the libraries' repository changed (server/github.py)
EXTERNAL_POSTS = SELF_LIMITED | {KITS_WEBHOOK}


class Refused(OpError):
    """A request turned down with a specific HTTP status (busy, too fast, too large...)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _checked_thumbnail(data: bytes) -> bytes:
    """A PNG of at most THUMB_MAX pixels, decoded and written again (only pixels are kept)."""
    from PIL import Image

    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format != "PNG" or img.width > THUMB_MAX[0] or img.height > THUMB_MAX[1]:
                raise Refused(f"Send a PNG of at most {THUMB_MAX[0]}x{THUMB_MAX[1]} pixels.", 422)
            img.load()
            rgb = img.convert("RGB")
    except Refused:
        raise
    except Exception:  # noqa: BLE001
        raise Refused("That isn't a valid PNG picture.", 422) from None
    buf = io.BytesIO()
    rgb.save(buf, "PNG", optimize=True)
    return buf.getvalue()


def kit_specs_json(keys) -> dict:
    """Custom types (registry/custom.py) as the catalog writes object types and animations."""
    from ..registry import ANIMATIONS, MOBJECTS

    out = {"mobjects": [], "animations": []}
    for key in keys:
        if key in MOBJECTS.custom or key not in ANIMATIONS.custom:
            out["mobjects"].append(mobject_json(MOBJECTS[key]))
        if key in ANIMATIONS.custom or key not in MOBJECTS.custom:
            out["animations"].append(animation_json(ANIMATIONS[key]))
    return out


def create_app(web: WebConfig, http=None, renderer=None, addon: Addon | None = None) -> FastAPI:
    """The visitor's browser makes every picture and video (web/js/engine/). `renderer` (server/renderer.py) draws
    frames for AI chats that ask to see their animation; without one they don't get previews. `addon` brings
    accounts and plans (server/addon.py); `http` is the client it reaches other services with (tests pass one that
    never leaves the machine)."""
    kits = KitStore(web.data_dir / "kits")  # libraries: more objects and animations, for everyone (server/kits.py)
    store = WorkspaceStore(web, kits=kits)
    # the libraries, from a GitHub repository's Libraries/ folders (server/github.py)
    repo = GitHubKits(kits, web.kits_repo, web.kits_branch, web.kits_secret, http=http,
                      changed=store.kits_changed) if web.kits_repo else None
    accounts = addon is not None  # people can sign in; without accounts every visitor may use everything
    csp = addon.csp(CSP) if addon else CSP
    self_limited = SELF_LIMITED | (addon.self_limited if addon else frozenset())
    external_posts = EXTERNAL_POSTS | (addon.external_posts if addon else frozenset())
    web_dirs = [addon.web_dir, WEB_DIR] if addon and addon.web_dir else [WEB_DIR]  # the add-on's files come first

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if repo:
            repo.start()
        yield
        if repo:
            repo.close()
        store.close()
        kits.close()
        if addon:
            addon.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.kits_repo = repo  # tests make it look at its repository now
    app.state.kits = kits  # tests add libraries to it

    # ------------------------------------------------------------------ who is asking
    def current(request: Request):
        client = request.client.host if request.client else ""
        user = addon.user(request) if addon else None
        try:
            if user:
                ws = store.for_user(user)
            else:
                ws, issue = store.resolve(request.cookies.get(COOKIE), client)
                if issue:
                    request.state.new_cookie = ws.id
        except TooFast:
            raise Refused("Too many new visitors from your network. Please try again later.", 429) from None
        ws.plan = addon.plan(ws, user) if addon else local_plan(web)
        return ws

    def throttle(ws, kind: str) -> None:
        try:
            ws.take(kind)
        except TooFast:
            raise Refused("You're going a bit fast. Please wait a moment.", 429) from None

    def state(ws) -> dict:
        st = ws.session.state()
        st["name"] = ws.project_name
        st["id"] = ws.current_id  # the browser engine sends the project's card picture under it
        with ws.session.lock:
            used = ops.kit_types_in(ws.session.project)
        if used:  # the library types in the project, for the editor's forms (unavailable ones too)
            st["kits"] = kit_specs_json(used)
        return st

    # ------------------------------------------------------------------ protection
    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        host = (request.headers.get("host") or "").rsplit(":", 1)[0].strip("[]").lower()
        if path != "/healthz" and not web.host_ok(host):
            return PlainTextResponse("Forbidden", status_code=403)
        # Other sites' servers post to the MCP endpoints (and to an add-on's webhooks and OAuth, which read their own
        # bodies, to a limit); a plain form may post to an add-on's OAuth Allow page, which checks its own token.
        if request.method not in ("GET", "HEAD") and request.headers.get("x-manimator") != "1" \
                and path not in external_posts:
            return PlainTextResponse("Forbidden", status_code=403)
        if request.method in ("POST", "PUT", "PATCH"):
            # uploads read their bodies themselves, to their own limits (a saved presentation's videos are streamed
            # to disk) (/api/upload: each kind of file has its own)
            streamed = path == "/api/upload" or SAVED_ITEMS_RE.match(path)
            limit = None if path == "/api/upload" else MAX_SAVED_ITEM_BYTES + 4096 if streamed \
                else web.max_project_bytes + 4096
            if request.headers.get("transfer-encoding") and not streamed \
                    and path not in self_limited:
                return PlainTextResponse("Length required", status_code=411)
            try:
                length = int(request.headers.get("content-length") or 0)
            except ValueError:
                return PlainTextResponse("Bad request", status_code=400)
            if limit is not None and length > limit:
                return JSONResponse({"error": "That is too large to send."}, status_code=413)
        response = await call_next(request)
        # files named by their content keep the long cache their endpoint gives them (videos are fetched in parts: 206)
        if response.status_code not in (200, 206, 304) \
                or not path.startswith(("/api/thumb/", "/api/assets/", "/api/saved/", "/api/libraries/")):
            response.headers["Cache-Control"] = "no-cache" if path.startswith("/static/") or path in ICONS else "no-store"
        sandbox = path == SANDBOX_PAGE  # the libraries' code runs there (web/sandbox/): framed by this site only,
        chat = sandbox and request.query_params.get("embed") == "chat"  # or by the player in an AI chat (mcp.py)
        if sandbox:
            response.headers["Content-Security-Policy"] = sandbox_csp(site_of(request, web.site_url), chat)
        elif "content-security-policy" not in response.headers:  # an uploaded SVG brings a stricter one
            dev = path.startswith("/dev/") and os.environ.get("MANIMATOR_DEV_PAGES") == "1"
            response.headers["Content-Security-Policy"] = DEV_CSP if dev else page_csp(csp, site_of(request, web.site_url))
        response.headers.update({"X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin",
                                 "Permissions-Policy": PERMISSIONS})
        if chat:  # framed inside a chat's frame, wherever that is; it holds nothing but what its parent sends it
            response.headers["Cross-Origin-Embedder-Policy"] = "require-corp"
        else:
            response.headers["X-Frame-Options"] = "SAMEORIGIN" if sandbox else "DENY"
        if path.startswith("/static/"):  # the chat's player (server/mcp.py) loads the engine and fonts from here
            response.headers.update({"Access-Control-Allow-Origin": "*", "Cross-Origin-Resource-Policy": "cross-origin"})
        if web.https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        cookie = getattr(request.state, "new_cookie", None)
        if cookie:
            response.set_cookie(COOKIE, cookie, max_age=int(web.session_ttl), httponly=True, samesite="lax",
                                secure=web.https, path="/")
        if addon:
            addon.respond(request, response)
        return response

    @app.exception_handler(OpError)
    async def op_error(_request, exc: Exception):
        return JSONResponse({"error": str(exc)}, status_code=getattr(exc, "status", 400))

    # ------------------------------------------------------------------ the add-on's routes come before the app's
    if addon:
        addon.attach(app, Core(web=web, store=store, kits=kits, http=http, current=current, csp=csp, web_dir=WEB_DIR))

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def home(request: Request):
        """The app opens (an add-on may have a home page of its own)."""
        query = request.url.query
        return RedirectResponse("/app" + (f"?{query}" if query else ""), status_code=302)

    @app.get("/manimkit")  # the guide to writing libraries (server/kits.py) is a docs page now
    def manimkit_page():
        return RedirectResponse("/docs/libraries#writing", status_code=301)

    @app.get("/docs/customizations")  # the page's name until libraries became everyone's (2026-11-28)
    def old_libraries_page():
        return RedirectResponse("/docs/libraries", status_code=301)

    @app.get("/docs/search.json")
    def docs_search():
        return Response(docs.search_json(web_dirs), media_type="application/json")

    @app.get("/docs")
    @app.get("/docs/{slug}")
    def docs_page(slug: str = ""):  # how to use Manimator (server/docs.py)
        page = docs.render(web_dirs, slug)
        if page is None:
            return HTMLResponse("Not found", status_code=404)
        return HTMLResponse(page)

    @app.get("/app")
    def index(_ws=Depends(current)):  # visiting the page is what hands out the cookie
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/favicon.ico")
    @app.get("/apple-touch-icon.png")
    def site_icon(request: Request):  # asked for by name, by browsers and phones, whatever the page links
        return FileResponse(WEB_DIR / "favicon" / request.url.path.strip("/"))

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # ------------------------------------------------------------------ AI chats (MCP Apps)
    if renderer is not None:  # objects that show a file draw the account's own upload
        renderer.asset_path = lambda owner, name: (ws.asset_path(name) if (ws := store.loaded(owner)) else None)

    # Guest MCP: quick inline videos, for anyone. User MCP (with accounts): projects saved in the account.
    mount_mcp(app, web.site_url, account=addon.mcp_account if addon else None, renderer=renderer, kits=kits,
              limits=addon.plan_limits() if addon else "")

    @app.get("/api/connectors")
    def connectors(request: Request, ws=Depends(current)):
        """The MCP servers to add to an AI chat, for the account page; with an account, the apps connected to it."""
        here = site_of(request, web.site_url)
        return {"guest": f"{here}/mcp", "user": f"{here}{USER_PATH}" if accounts else None,
                "connections": addon.connections(ws) if addon and ws.user else []}

    for kind, ext in (("font/woff2", ".woff2"), ("font/ttf", ".ttf")):  # not in every system's table
        mimetypes.add_type(kind, ext)
    app.mount("/static", LayeredFiles(web_dirs), name="static")
    if os.environ.get("MANIMATOR_DEV_PAGES") == "1" and DEV_DIR.is_dir():  # the engine's test pages (development)
        app.mount("/dev", StaticFiles(directory=DEV_DIR, html=True), name="dev")

    # ------------------------------------------------------------------ accounts
    @app.get("/api/account")
    def account(ws=Depends(current)):
        """Who is signed in and what their plan allows (without accounts: the server's own limits)."""
        info = {"accounts": accounts, "user": None, "plan": ws.plan.public(), "billing": None, "subscription": None,
                "plans": []}
        if addon:
            info.update(addon.account(ws))
        return info

    # ------------------------------------------------------------------ model
    @app.get("/api/catalog")
    def get_catalog():
        limits = {"maxUploadMb": web.max_upload_bytes // (1024 * 1024), "maxAssets": web.max_assets,
                  "maxProjects": web.max_projects}
        return {**catalog(), "limits": limits}

    @app.get("/api/plan")
    def get_plan(scene_id: str = "", all: int = 0, ws=Depends(current)):  # noqa: A002 - the query is ?all=1
        """What the browser engine builds and plays: one scene's plan, or every scene's (?all=1)."""
        throttle(ws, "plan")
        with ws.session.lock:
            project = ws.session.project
            version = ws.session.version
            if all:
                return {"version": version, "plan": project_plan(project)}
            scene = project.scene(scene_id) or project.scenes[0]
            return {"version": version, "scene_id": scene.id, "plan": scene_plan(scene, project)}

    @app.get("/api/state")
    def get_state(ws=Depends(current)):
        return state(ws)

    @app.post("/api/op")
    def apply_op(body: dict = Body(...), ws=Depends(current)):
        throttle(ws, "op")
        merge_key = body.get("merge_key")
        name = str(body.get("op", ""))
        result = ws.session.apply(name, body.get("args") or {},
                                  str(merge_key)[:200] if merge_key not in (None, "") else None)
        ws.save_soon()
        if name == "update_kit":  # the version it left may go once nothing can bring it back
            store.kits_changed()
        return {"result": result, "state": state(ws)}

    @app.post("/api/undo")
    def undo(ws=Depends(current)):
        ws.session.undo()
        ws.save_soon()
        return {"state": state(ws)}

    @app.post("/api/redo")
    def redo(ws=Depends(current)):
        ws.session.redo()
        ws.save_soon()
        return {"state": state(ws)}

    # ------------------------------------------------------------------ projects
    @app.get("/api/projects")
    def projects(ws=Depends(current)):
        """The visitor's projects for the start screen, most recently opened first."""
        return {"projects": ws.list_projects(), "limit": ws.plan.projects}

    @app.get("/api/thumb/{pid}")
    def project_thumbnail(pid: str, ws=Depends(current)):
        """A project's card picture: its first scene as the editor shows it (the browser sends it, below). The page
        adds ?v=<last edit> to the address, so a browser can keep each picture until the project changes."""
        picture = ws.thumbnail(pid)
        if not picture.exists():  # not sent since the last change: the page makes it when the project is open
            return Response(status_code=404)
        return FileResponse(picture, media_type="image/png", headers={"Cache-Control": "private, max-age=31536000, immutable"})

    @app.post("/api/thumb/{pid}")
    async def upload_thumbnail(pid: str, request: Request, ws=Depends(current)):
        """The browser's picture of a project's first scene, for its card on the Projects page."""
        throttle(ws, "thumb")
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > THUMB_MAX_BYTES:
                raise Refused("That picture is too large.", 413)
        png = await run_in_threadpool(_checked_thumbnail, bytes(data))
        ws.keep_thumbnail(ws.thumbnail(pid), png)
        return {"ok": True}

    @app.post("/api/file/new")
    def new_file(ws=Depends(current)):
        """A new project next to the others."""
        throttle(ws, "op")
        ws.create()
        store.kits_changed()  # the project left behind can't be undone into any more
        return {"state": state(ws)}

    @app.post("/api/projects/open")
    def open_project(body: dict = Body(...), ws=Depends(current)):
        throttle(ws, "op")
        notes = ws.switch(body.get("id"))
        store.kits_changed()  # the project left behind can't be undone into any more
        return {"state": state(ws), "notes": notes}

    @app.post("/api/projects/rename")
    def rename_project(body: dict = Body(...), ws=Depends(current)):
        throttle(ws, "op")
        ws.rename(body.get("id"), body.get("name"))
        return {"state": state(ws)}

    @app.post("/api/projects/delete")
    def delete_project(body: dict = Body(...), ws=Depends(current)):
        throttle(ws, "op")
        ws.delete(body.get("id"))
        store.kits_changed()  # a library version only it used goes too
        return {"state": state(ws)}

    # ------------------------------------------------------------------ files
    def code_libraries(project: Project) -> list[dict]:
        """The libraries (KitStore.libraries) a project's Code view script imports by name (export.imported_packages):
        they go in its Python download with it."""
        code = script(project)
        if code is None:
            return []
        known = kits.libraries()
        found = [known[name] for name in imported_packages(code["text"]) if name in known]
        return [{**lib, "label": m["version"], "license": m["license"]} if (m := kits.library_manifest(
            lib["id"], lib["version"])) else lib for lib in found]  # credited in the ReadMe as the editor's are

    @app.get("/api/file/export.zip")
    def download_project(ws=Depends(current)):
        """The project as a folder that renders with Manim CE (export.py): Scenes.py with the pictures, fonts and
        libraries it uses, and a script from the Code view, if the project has one, with what it needs."""
        throttle(ws, "plan")
        with ws.session.lock:
            project = Project.from_dict(ws.session.project.to_dict())
            ws.session.mark_downloaded()
        name, data = export_zip(project, ws.project_name, ws.asset_path, kits.library_files, code_libraries(project))
        return Response(data, media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/api/assets")
    def list_assets(ws=Depends(current)):
        return {"files": ws.asset_names()}

    @app.get("/api/assets/{name}")
    def get_asset(name: str, ws=Depends(current)):
        """One of the visitor's uploaded files, for the browser engine. Stored names carry a hash of the content,
        so a file never changes under its name."""
        path = ws.asset_path(name)
        if path is None:
            return Response(status_code=404)
        headers = {"Cache-Control": "private, max-age=31536000, immutable"}
        if path.suffix.lower() in (".svg", *DATA_TYPES):  # opened on its own, it may not run anything or be a page
            headers.update({"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                            "Content-Disposition": "attachment"})
        return FileResponse(path, media_type=ASSET_TYPES[path.suffix.lower()], headers=headers)

    async def stream_to_file(request: Request, ws, limit: int, what: str, replaces: int = 0):
        """A large upload, written to a file in the workspace as it arrives: (path, sha256 hex). `replaces`: bytes
        of stored files the upload takes the place of (they count as free room)."""
        room = ws.plan.asset_quota - ws.storage_used() + replaces
        tmp = ws.tmp_file()
        digest = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as f:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise Refused(f"That {what} is too large (the limit is {limit // (1024 * 1024)} MB).", 413)
                    if size > room:
                        raise Refused(ws._limit_message("That doesn't fit in your storage"), 413)
                    f.write(chunk)
                    digest.update(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if not size:
            tmp.unlink(missing_ok=True)
            raise OpError(f"That {what} is empty.")
        return tmp, digest.hexdigest()

    def need_account(ws) -> None:
        """Presentations belong to accounts (on your own computer, without accounts, to everyone)."""
        if accounts and not ws.user:
            raise Refused("Sign in to make presentations.", 401)

    @app.post("/api/upload")
    async def upload(request: Request, name: str = "", ws=Depends(current)):
        throttle(ws, "upload")
        if Path(name).suffix.lower() in VIDEO_TYPES:
            raise OpError("Videos stay in your browser: add them to a presentation.")
        limit = web.max_audio_bytes if Path(name).suffix.lower() in AUDIO_TYPES else web.max_upload_bytes
        data = bytearray()
        async for chunk in request.stream():
            data += chunk
            if len(data) > limit:
                raise Refused(f"That file is too large (the limit is {limit // (1024 * 1024)} MB).", 413)
        if not data:
            raise OpError("That file is empty.")
        stored = await run_in_threadpool(ws.add_asset, name, bytes(data))
        return {"name": stored, "files": ws.asset_names()}

    # ------------------------------------------------------------------ storage (uploaded pictures and saved copies)
    @app.get("/api/storage")
    def storage(ws=Depends(current)):
        """What the account's storage holds (the Account page), after deleting the uploads no project uses."""
        ws.drop_unused_assets()
        return ws.storage()

    @app.post("/api/storage/delete")
    def delete_stored(body: dict = Body(...), ws=Depends(current)):
        """Delete an uploaded file, or {"saved": id}: a saved copy of a presentation."""
        throttle(ws, "op")
        if body.get("saved"):
            ws.delete_saved(str(body["saved"]))
        else:
            ws.delete_asset(str(body.get("name") or ""))
        return ws.storage()

    # ------------------------------------------------------------------ presentations
    @app.get("/api/presentations")
    def presentations(ws=Depends(current)):
        need_account(ws)
        return {"presentations": ws.list_presentations()}

    @app.get("/api/projects/{pid}/presentation")
    def project_presentation(pid: str, ws=Depends(current)):
        need_account(ws)
        return ws.presentation(ws.project_presentation(pid))

    @app.get("/api/presentations/{prid}")
    def get_presentation(prid: str, ws=Depends(current)):
        need_account(ws)
        return ws.presentation(prid)

    @app.post("/api/presentations/{prid}")
    def save_presentation(prid: str, body: dict = Body(...), ws=Depends(current)):
        need_account(ws)
        throttle(ws, "op")
        ws.save_presentation(prid, body.get("name"), body.get("items"))
        return ws.presentation(prid)

    @app.post("/api/presentations/{prid}/reset")
    def reset_presentation(prid: str, ws=Depends(current)):
        need_account(ws)
        throttle(ws, "op")
        ws.reset_presentation(prid)
        return ws.presentation(prid)

    @app.get("/api/presentations/{prid}/play")
    def play_presentation(prid: str, ws=Depends(current)):
        """Everything the presenter needs, in order: each scene's plan and hash (it renders them in the browser and
        keeps them there by hash), each video's id in the browser that keeps it. Scenes that are gone are missing."""
        need_account(ws)
        throttle(ws, "plan")
        p = ws.presentation(prid)
        project = ws.read_project(p["project"]) if p["project_name"] is not None else None
        quality = project.settings.quality if project else "m"
        items = []
        for it in p["items"]:
            if it["missing"] or project is None:
                items.append({"id": it["id"], "kind": "missing", "name": it.get("name") or "Missing"})
            elif it["kind"] == "scene":
                scene = project.scene(it["scene"])
                plan = scene_plan(scene, project)
                digest = plan_hash(plan, quality)
                items.append({"id": it["id"], "kind": "scene", "name": scene.name, "scene": scene.id, "plan": plan,
                              "hash": digest})
            else:
                items.append({"id": it["id"], "kind": "video", "name": it["name"], "local": it["local"],
                              "size": it["size"]})
        return {"id": prid, "name": p["name"], "project": p["project"], "quality": quality, "items": items}

    # ------------------------------------------------------------------ saved copies of presentations
    # Saving: POST /api/saved {"from": presentation} -> {"id"}; then each item in order, its video as the body of
    # POST /api/saved/{id}/items?kind=scene|video&name=…&ext=mp4|webm|mov|m4v; then POST /api/saved/{id}/done.
    @app.post("/api/saved")
    def start_saved(body: dict = Body(...), ws=Depends(current)):
        need_account(ws)
        throttle(ws, "op")
        return {"id": ws.start_saved(str(body.get("from") or ""))}

    @app.post("/api/saved/{sid}/items")
    async def add_saved_item(request: Request, sid: str, kind: str = "", name: str = "", ext: str = "mp4",
                             ws=Depends(current)):
        need_account(ws)
        throttle(ws, "upload")
        tmp, _digest = await stream_to_file(request, ws, MAX_SAVED_ITEM_BYTES, "video")
        try:
            await run_in_threadpool(ws.add_saved_item, sid, kind, name, ext, tmp)
        finally:
            tmp.unlink(missing_ok=True)
        return {"ok": True}

    @app.post("/api/saved/{sid}/done")
    def finish_saved(sid: str, ws=Depends(current)):
        need_account(ws)
        ws.finish_saved(sid)
        return {"ok": True}

    @app.post("/api/saved/{sid}")
    def rename_saved(sid: str, body: dict = Body(...), ws=Depends(current)):
        need_account(ws)
        throttle(ws, "op")
        ws.rename_saved(sid, body.get("name"))
        return {"ok": True}

    @app.post("/api/saved/{sid}/delete")
    def delete_saved(sid: str, ws=Depends(current)):
        need_account(ws)
        throttle(ws, "op")
        ws.delete_saved(sid)
        return {"ok": True}

    @app.get("/api/saved/{sid}/play")
    def play_saved(sid: str, ws=Depends(current)):
        """A saved copy for the presenter: every item a video on the server, ready at once."""
        need_account(ws)
        c = ws.saved_copy(sid)
        return {"id": sid, "name": c["name"], "saved": True,
                "items": [{"id": str(i), "kind": "video", "name": it["name"], "url": f"/api/saved/{sid}/{it['file']}"}
                          for i, it in enumerate(c["items"])]}

    @app.get("/api/saved/{sid}/{file}")
    def saved_file(sid: str, file: str, ws=Depends(current)):
        path = ws.saved_path(sid, file)
        if path is None:
            return Response(status_code=404)
        return FileResponse(path, media_type=VIDEO_TYPES[path.suffix.lower()],
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    # ------------------------------------------------------------------ libraries (server/kits.py)
    @app.get("/api/kits/specs")
    def kit_specs(_ws=Depends(current)):
        """The libraries' objects and animations, for the editor's palette and animation window: the same for
        everyone."""
        return kit_specs_json([s.key for s in kits.usable()])

    @app.get("/api/libraries/{kid}/{version}")
    def library_package(kid: str, version: int, _ws=Depends(current)):
        """A library version's package folder, {"package", "requires", "files": {path: text}}, for the sandbox that
        writes it into the browser's Python (web/sandbox/). Versions never change."""
        manifest = kits.library_manifest(kid, version) if kits.readable(kid, version) else None
        if manifest is None:
            raise Refused("That library doesn't exist.", 404)
        return JSONResponse({**manifest["library"], "files": kits.library_files(kid, version)},
                            headers={"Cache-Control": "private, max-age=31536000, immutable"})

    @app.post(KITS_WEBHOOK)
    async def kits_webhook(request: Request):
        """GitHub's webhook for the libraries' repository, signed with MANIMATOR_KITS_SECRET: when its branch moves,
        the site reads it again (server/github.py)."""
        if repo is None or not repo.secret:
            raise Refused("Not found.", 404)
        body = await request.body()
        if not repo.signed(body, request.headers.get("x-hub-signature-256", "")):
            raise Refused("That isn't signed by GitHub.", 401)
        if request.headers.get("x-github-event") == "push":
            try:
                ref = json.loads(body).get("ref")
            except (ValueError, AttributeError):
                ref = None
            if ref == f"refs/heads/{repo.branch}":
                repo.poke()
        return {"ok": True}

    # HEAD asks for what GET would answer, without the body (link checkers and some crawlers): FastAPI routes only take
    # the methods they name, and the server (uvicorn) leaves the body out
    for route in app.routes:
        if isinstance(route, APIRoute) and "GET" in route.methods:
            route.methods.add("HEAD")
    return app
