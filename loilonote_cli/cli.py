import io
import json
import os
import re
import signal
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# On Windows, force the console to UTF-8 so course/note names are not garbled.
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except Exception:
        pass

import click
from playwright.sync_api import TimeoutError as PWTimeout

try:
    import fitz  # PyMuPDF
    _HAS_PYMUPDF = True
except Exception:
    _HAS_PYMUPDF = False

try:
    import pytesseract
    from PIL import Image as _PILImage
    _HAS_TESSERACT = True
except Exception:
    _HAS_TESSERACT = False

import logging
from . import browser, selectors
from .browser import retry

logger = logging.getLogger("loilonote.cli")
__version__ = "0.4.0"

logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

CACHE_DIR = Path(os.path.expanduser("~")) / ".loilonote"
COURSES_CACHE = CACHE_DIR / "courses.json"
OUT_DIR = CACHE_DIR / "out"


def out_dir():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    return OUT_DIR


def emit(ctx, obj, human=None):
    """Print result. Default JSON (AI-friendly). --human for readable."""
    if ctx.obj.get("human"):
        if human:
            click.echo(human)
        else:
            click.echo(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        click.echo(json.dumps(obj, ensure_ascii=False))


def fail(ctx, msg, code=1):
    emit(ctx, {"ok": False, "error": msg})
    sys.exit(code)


def goto(page, url, wait=10000, timeout=60000, wait_selector=None):
    page.goto(url, wait_until="domcontentloaded", timeout=timeout)
    if wait_selector:
        try:
            page.locator(wait_selector).first.wait_for(state="visible", timeout=wait)
        except PWTimeout:
            pass
    time.sleep(0.1)


def maybe_dump(ctx, page, name):
    d = out_dir()
    ts = int(time.time())
    html_path = d / f"{name}_{ts}.html"
    png_path = d / f"{name}_{ts}.png"
    html_path.write_text(page.content(), encoding="utf-8")
    page.screenshot(path=str(png_path), full_page=True)
    return str(html_path), str(png_path)


def maybe_dump(ctx, page, name):
    """Dump page only if --dump flag is set. Returns (None, None) otherwise."""
    if ctx.obj.get("dump"):
        return maybe_dump(ctx, page, name)
    return None, None


def close(ctx_obj, pw, br, ctxb, page):
    if not ctx_obj.get("headed"):
        browser.close_all(pw, br, ctxb, page)


def load_courses():
    if COURSES_CACHE.exists():
        try:
            return json.loads(COURSES_CACHE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def save_courses(courses):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    COURSES_CACHE.write_text(json.dumps(courses, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- auth token helpers ----------
AUTH_TOKEN_FILE = CACHE_DIR / "auth_token.json"


def load_auth_token():
    if AUTH_TOKEN_FILE.exists():
        try:
            data = json.loads(AUTH_TOKEN_FILE.read_text(encoding="utf-8"))
            return data.get("auth_token")
        except Exception:
            return None
    return None


def save_auth_token(token):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    AUTH_TOKEN_FILE.write_text(json.dumps({"auth_token": token}, ensure_ascii=False), encoding="utf-8")


def get_auth_token(ctx):
    """Get auth_token, using cache or intercepting from browser."""
    token = load_auth_token()
    if token:
        return token
    if not browser.has_state():
        return None
    pw, br, ctxb, page = browser.new_page(headless=True, slow_mo=0, block_resources=False)
    captured = [None]

    def on_request(request):
        url = request.url
        if "auth_token=" in url and captured[0] is None:
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            if "auth_token" in qs:
                captured[0] = qs["auth_token"][0]

    page.on("request", on_request)
    goto(page, browser.BASE_URL, wait=5000, timeout=ctx.obj["timeout"])
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except PWTimeout:
        pass
    time.sleep(1)
    browser.close_all(pw, br, ctxb, page)
    if captured[0]:
        save_auth_token(captured[0])
    return captured[0]


# Adapted from samcct-bit/loilonote-cli (MIT License)
# https://github.com/samcct-bit/loilonote-cli
# Original: packages/core/src/client.ts (getNote)
def fetch_note_zip(note_id, token):
    """Download note ZIP from API. Returns bytes."""
    url = f"https://n.loilo.tv/api/notes/{note_id}?auth_token={urllib.parse.quote(token)}"
    req = urllib.request.Request(url)
    resp = urllib.request.urlopen(req, timeout=60)
    return resp.read()


# Adapted from samcct-bit/loilonote-cli (MIT License)
# https://github.com/samcct-bit/loilonote-cli
# Original: packages/core/src/client.ts (getParsedNote, extractText, extractAssets)
def parse_note_zip(data):
    """Parse note ZIP bytes into structured dict."""
    zf = zipfile.ZipFile(io.BytesIO(data))
    namelist = zf.namelist()

    version = None
    header = None
    body = None

    if "version" in namelist:
        try:
            version = zf.read("version").decode("utf-8").strip()
        except Exception:
            pass
    if "header" in namelist:
        try:
            header = json.loads(zf.read("header").decode("utf-8"))
        except Exception:
            pass
    if "body" in namelist:
        try:
            body = json.loads(zf.read("body").decode("utf-8"))
        except Exception:
            pass

    frames = []
    if body and isinstance(body, dict):
        root = body.get("entire_body", body)
        if isinstance(root, dict):
            frames = root.get("data", {}).get("frames", [])
            if not frames and isinstance(root.get("frames"), list):
                frames = root.get("frames", [])

    frame_types = list(dict.fromkeys(f.get("type") for f in frames if f.get("type")))

    # Extract text
    texts = []
    for frame in frames:
        # Asset descriptions (e.g. shared PDF cards)
        content = frame.get("content", {}) if isinstance(frame.get("content"), dict) else {}
        asset = content.get("asset", {}) if isinstance(content.get("asset"), dict) else {}
        desc = asset.get("description")
        if isinstance(desc, str) and desc.strip():
            texts.append(desc.strip())
        gadgets = frame.get("gadgets", {})
        if not isinstance(gadgets, dict):
            continue
        for key in gadgets:
            gadget = gadgets[key]
            if not isinstance(gadget, dict):
                continue
            if gadget.get("text") and isinstance(gadget["text"], str):
                texts.append(gadget["text"])
            if gadget.get("html") and isinstance(gadget["html"], str):
                texts.append(re.sub(r"<[^>]+>", "", gadget["html"]))

    # Extract assets (remote_id references)
    assets = []
    seen_rids = set()
    for frame in frames:
        content = frame.get("content", {}) if isinstance(frame.get("content"), dict) else {}
        # content.asset (e.g. PDF/image frames)
        casset = content.get("asset", {}) if isinstance(content.get("asset"), dict) else {}
        rid = casset.get("remote_id")
        if rid and rid not in seen_rids:
            seen_rids.add(rid)
            assets.append({
                "frame_id": frame.get("id"),
                "frame_type": frame.get("type"),
                "remote_id": rid,
                "extension": casset.get("extension"),
                "description": casset.get("description"),
                "source": "content.asset",
            })
        gadgets = frame.get("gadgets", {})
        if not isinstance(gadgets, dict):
            continue
        drawn = gadgets.get("drawn")
        if isinstance(drawn, dict):
            asset = drawn.get("asset", {})
            if isinstance(asset, dict) and asset.get("remote_id") and asset["remote_id"] not in seen_rids:
                seen_rids.add(asset["remote_id"])
                assets.append({
                    "frame_id": frame.get("id"),
                    "frame_type": frame.get("type"),
                    "remote_id": asset["remote_id"],
                    "extension": asset.get("extension"),
                    "description": asset.get("description"),
                    "source": "drawn.asset",
                })
        bgm = gadgets.get("bgm")
        if isinstance(bgm, dict):
            img = bgm.get("image", {})
            if isinstance(img, dict) and img.get("remote_id") and img["remote_id"] not in seen_rids:
                seen_rids.add(img["remote_id"])
                assets.append({
                    "frame_id": frame.get("id"),
                    "frame_type": f"{frame.get('type')}-bg",
                    "remote_id": img["remote_id"],
                    "extension": img.get("extension"),
                    "description": img.get("description"),
                    "source": "bgm.image",
                })

    return {
        "version": version,
        "header": header,
        "body": body,
        "zip_files": namelist,
        "frame_count": len(frames),
        "frame_types": frame_types,
        "texts": texts,
        "assets": assets,
    }


def fetch_asset_bytes(remote_id, token, timeout=60):
    """Download an asset by remote_id. Returns bytes."""
    url = f"https://n.loilo.tv/api/assets/{urllib.parse.quote(str(remote_id))}?auth_token={urllib.parse.quote(token)}"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def extract_pdf_text_bytes(data):
    """Extract text from PDF bytes using PyMuPDF. Returns string."""
    try:
        import pymupdf as fitz  # type: ignore
    except Exception:
        import fitz  # type: ignore
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        parts = []
        for page in doc:
            t = page.get_text("text") or ""
            if t.strip():
                parts.append(t)
        return "\n".join(parts).strip()
    finally:
        doc.close()


def enrich_texts_with_asset_pdfs(parsed, token, timeout=60, asset_cache_dir=None):
    """Download PDF assets referenced by frames and append extracted text. Mutates parsed['texts']."""
    assets = parsed.get("assets") or []
    texts = parsed.get("texts") if isinstance(parsed.get("texts"), list) else []
    seen = set(t.strip() for t in texts if isinstance(t, str))
    extra = []
    for a in assets:
        rid = a.get("remote_id")
        if not rid:
            continue
        ext = (a.get("extension") or "").lower()
        ftype = (a.get("frame_type") or "").lower()
        if ext != ".pdf" and ftype != "pdf":
            continue
        cache_path = None
        if asset_cache_dir:
            cache_path = Path(asset_cache_dir) / f"asset_{rid}.txt"
            if cache_path.exists():
                try:
                    t = cache_path.read_text(encoding="utf-8")
                    if t.strip() and t.strip() not in seen:
                        seen.add(t.strip())
                        extra.append(t)
                    continue
                except Exception:
                    pass
        try:
            data = fetch_asset_bytes(rid, token, timeout=timeout)
            t = extract_pdf_text_bytes(data)
        except Exception:
            continue
        if cache_path:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                cache_path.write_text(t or "", encoding="utf-8")
            except Exception:
                pass
        if t and t.strip() and t.strip() not in seen:
            seen.add(t.strip())
            extra.append(t)
    if extra:
        parsed["texts"] = texts + extra
        parsed["asset_pdf_texts"] = extra
    return parsed


@click.group()
@click.option("--headed", is_flag=True, help="Show browser window.")
@click.option("--slow", type=int, default=0, help="Slow motion ms.")
@click.option("--human", is_flag=True, help="Human-readable output instead of JSON.")
@click.option("--timeout", type=int, default=60000, help="Navigation timeout ms.")
@click.option("--dump", is_flag=True, help="Save page HTML + screenshot after commands (default: off).")
@click.version_option(__version__, prog_name="loilonote")
@click.pass_context
def cli(ctx, headed, slow, human, timeout, dump):
    """LoiLoNote CLI (AI-first). Default output is JSON."""
    ctx.ensure_object(dict)
    ctx.obj["headed"] = headed
    ctx.obj["slow"] = slow
    ctx.obj["human"] = human
    ctx.obj["timeout"] = timeout
    ctx.obj["dump"] = dump
    ctx.obj["block_resources"] = False  # resource blocking disabled by default (can break SPA rendering)

    def _handle_sigint(sig, frame):
        logger.info("Interrupted by user")
        sys.exit(130)

    signal.signal(signal.SIGINT, _handle_sigint)

# ---------- status ----------
@cli.command()
@click.pass_context
def status(ctx):
    """Check session validity. Returns JSON with usable:true/false."""
    if not browser.has_state():
        emit(ctx, {"ok": True, "session": False, "usable": False})
        sys.exit(2)
    pw, br, ctxb, page = browser.new_page(headless=True, slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, browser.BASE_URL, wait=5000, timeout=ctx.obj["timeout"])
    usable = "/login" not in (page.url or "")
    res = {"ok": True, "session": True, "usable": usable, "url": page.url}
    browser.close_all(pw, br, ctxb, page)
    emit(ctx, res)
    sys.exit(0 if usable else 2)


# ---------- doctor ----------
@cli.command()
@click.pass_context
def doctor(ctx):
    """Check dependencies and environment."""
    res = {"ok": True}
    try:
        import click as _c
        res["click"] = _c.__version__
    except Exception as e:
        res["click"] = f"MISSING: {e}"; res["ok"] = False
    try:
        import playwright
        res["playwright"] = getattr(playwright, "__version__", "installed")
    except Exception as e:
        res["playwright"] = f"MISSING: {e}"; res["ok"] = False
    # Check for Chromium installation across platforms
    import platform as _platform
    home = Path(os.path.expanduser("~"))
    if _platform.system() == "Windows":
        chromium_dir = home / "AppData" / "Local" / "ms-playwright"
    elif _platform.system() == "Darwin":
        chromium_dir = home / "Library" / "Caches" / "ms-playwright"
    else:
        chromium_dir = home / ".cache" / "ms-playwright"
    res["chromium_installed"] = chromium_dir.exists()
    if not chromium_dir.exists():
        res["ok"] = False
    res["chromium_path"] = str(chromium_dir)
    res["session_exists"] = browser.has_state()
    emit(ctx, res)
    sys.exit(0 if res["ok"] else 1)


# ---------- login ----------
@cli.command()
@click.pass_context
def login(ctx):
    """Interactive login. Only command that requires human input."""
    pw, br, ctxb, page = browser.new_page(headless=False, slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, browser.BASE_URL, wait=5000, timeout=ctx.obj["timeout"])
    click.echo("Log in manually, then press Enter...")
    input()
    browser.save_state(ctxb.storage_state())
    browser.close_all(pw, br, ctxb, page)
    emit(ctx, {"ok": True, "saved": str(browser.STATE_FILE)})


# ---------- courses ----------
@cli.command()
@click.option("--refresh", is_flag=True, help="Re-discover course URLs.")
@click.option("--limit", type=int, default=0, help="Max courses to resolve.")
@click.pass_context
def courses(ctx, refresh, limit):
    """List courses with URLs. Cached after first run."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    cached = load_courses()
    if cached and not refresh:
        if limit:
            cached = cached[:limit]
        emit(ctx, {"ok": True, "count": len(cached), "courses": cached, "cached": True})
        return

    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)

    def _fetch(tok):
        u = f"https://n.loilo.tv/api/courses/v3?auth_token={urllib.parse.quote(tok)}"
        with urllib.request.urlopen(u, timeout=ctx.obj["timeout"]) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = _fetch(token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            try:
                AUTH_TOKEN_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            token = get_auth_token(ctx)
            if not token:
                fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
            try:
                data = _fetch(token)
            except Exception as e2:
                fail(ctx, f"failed to fetch courses: {e2}", 2)
        else:
            fail(ctx, f"failed to fetch courses: {e}", 2)
    except Exception as e:
        fail(ctx, f"failed to fetch courses: {e}", 2)

    results = []
    seen = set()
    if isinstance(data, list):
        for group in data:
            for c in (group.get("courses") or []):
                cid = c.get("course_id")
                name = c.get("name")
                if cid is None or name in seen:
                    continue
                seen.add(name)
                results.append({
                    "name": name,
                    "url": f"https://loilonote.app/_/{cid}?tab=standardNoteList",
                    "course_id": cid,
                    "user_group_name": group.get("user_group_name"),
                })
    if limit and limit > 0:
        results = results[:limit]

    save_courses(results)
    emit(ctx, {"ok": True, "count": len(results), "courses": results, "cached": False})


# ---------- notes ----------
@cli.command()
@click.argument("url")
@click.pass_context
def notes(ctx, url):
    """List notes in a course (structured JSON)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)

    import re as _re
    m = _re.search(r"/_/(\d+)", url)
    if not m:
        fail(ctx, "could not extract course id from url", 2)
    course_id = m.group(1)

    def _fetch(tok):
        u = (f"https://n.loilo.tv/api/notes/v2?course_id={course_id}"
             f"&order_by=update_time_desc&auth_token={urllib.parse.quote(tok)}")
        with urllib.request.urlopen(u, timeout=ctx.obj["timeout"]) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = _fetch(token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            try:
                AUTH_TOKEN_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            token = get_auth_token(ctx)
            if not token:
                fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
            try:
                data = _fetch(token)
            except Exception as e2:
                fail(ctx, f"failed to fetch notes: {e2}", 2)
        else:
            fail(ctx, f"failed to fetch notes: {e}", 2)
    except Exception as e:
        fail(ctx, f"failed to fetch notes: {e}", 2)

    notes_list = data.get("notes", []) if isinstance(data, dict) else []
    result = []
    for n in notes_list:
        result.append({
            "id": n.get("id"),
            "title": n.get("name"),
            "updated": n.get("updated_at"),
            "created": n.get("created_at"),
            "version": n.get("version"),
            "viewer_permission": n.get("viewer_permission"),
        })

    emit(ctx, {"ok": True, "course_id": course_id, "count": len(result), "notes": result})


@cli.command()
@click.argument("url")
@click.pass_context
def note(ctx, url):
    """Get text content of a page/note (truncated 8000 chars)."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=8000, timeout=ctx.obj["timeout"])
    text = page.inner_text("body")
    html_path, png_path = maybe_dump(ctx, page, "note")
    emit(ctx, {"ok": True, "url": page.url, "text": text[:8000], "length": len(text),
               "dump_html": html_path, "dump_png": png_path})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- timeline ----------
@cli.command()
@click.argument("url")
@click.option("--limit", type=int, default=0, help="Max timeline items to return (0 = all).")
@click.pass_context
def timeline(ctx, url, limit):
    """Get timeline/feed content of a course (posts, announcements, etc.)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)

    import re as _re
    m = _re.search(r"/_/(\d+)", url)
    if not m:
        fail(ctx, "could not extract course id from url", 2)
    course_id = m.group(1)

    def _fetch(tok):
        u = (f"https://n.loilo.tv/api/courses/{course_id}/timeline_entries"
             f"?omit_submission_related=true&count=50&auth_token={urllib.parse.quote(tok)}")
        with urllib.request.urlopen(u, timeout=ctx.obj["timeout"]) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        data = _fetch(token)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            try:
                AUTH_TOKEN_FILE.unlink(missing_ok=True)
            except Exception:
                pass
            token = get_auth_token(ctx)
            if not token:
                fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
            try:
                data = _fetch(token)
            except Exception as e2:
                fail(ctx, f"failed to fetch timeline: {e2}", 2)
        else:
            fail(ctx, f"failed to fetch timeline: {e}", 2)
    except Exception as e:
        fail(ctx, f"failed to fetch timeline: {e}", 2)

    entries = data.get("entries", []) if isinstance(data, dict) else []
    items = []
    for e in entries:
        if e.get("type") != "share":
            items.append({"type": e.get("type"), "timestamp": e.get("timestamp")})
            continue
        sh = e.get("share", {}) or {}
        doc = sh.get("document", {}) or {}
        author = sh.get("author", {}) or {}
        thumbs = (sh.get("thumbnails", {}) or {}).get("document", {}) or {}
        medium = (thumbs.get("medium") or {}).get("url")
        small = (thumbs.get("small") or {}).get("url")
        items.append({
            "type": "share",
            "timestamp": e.get("timestamp"),
            "author": author.get("display_name"),
            "is_teacher": author.get("is_teacher"),
            "shared_with_count": len(sh.get("shared_with", []) or []),
            "document_id": doc.get("id"),
            "extension": doc.get("extension"),
            "page_count": doc.get("page_count"),
            "thumbnail_url": medium or small,
            "thumbnail_small_url": small,
        })

    if limit and limit > 0:
        items = items[:limit]

    emit(ctx, {"ok": True, "course_id": course_id, "count": len(items), "items": items})


# ---------- timeline-extract (bulk extract shared note text) ----------
@cli.command("timeline-extract")
@click.argument("urls", nargs=-1)
@click.option("--all-courses", is_flag=True, help="Process all cached courses (run `courses` first).")
@click.option("--limit", type=int, default=0, help="Max timeline entries selected per course before extraction (0 = all).")
@click.option("--max-results", type=int, default=0, help="Max returned items after query/error filtering, across all courses (0 = all).")
@click.option("--max-per-course", type=int, default=0, help="Max returned items per course after query/error filtering (0 = all).")
@click.option("--teachers-only", is_flag=True, help="Only entries shared by teachers.")
@click.option("--since", default=None, help="Only entries on/after this ISO date (e.g. 2026-09-01).")
@click.option("--until", default=None, help="Only entries on/before this ISO date.")
@click.option("--query", "queries", multiple=True, help="Filter extracted text by keyword (case-insensitive). Can be repeated.")
@click.option("--query-mode", type=click.Choice(["any", "all"]), default="any", show_default=True, help="How multiple --query values are matched.")
@click.option("--include-submissions", is_flag=True, help="Include submission-related timeline entries.")
@click.option("--include-errors", is_flag=True, help="Include extraction/download errors in items (default: reported separately).")
@click.option("--no-text", is_flag=True, help="Omit full text from items (keeps metadata and text_count). Note: takes precedence over --fields +text.")
@click.option("--text-max-chars", type=int, default=0, help="Truncate item text to this many chars (0 = no limit).")
@click.option("--include-asset-pdfs/--no-asset-pdfs", default=True, show_default=True, help="Download and extract text from PDF/image-asset frames (e.g. PDF attachments).")
@click.option("--fields", default=None, help="Comma-separated item fields to return (e.g. timestamp,author,document_id,text_count). Supports +field/-field. Common: course_id,course_name,timestamp,author,is_teacher,shared_with_count,document_id,extension,text,text_count,cached")
@click.option("--fetch-count", type=int, default=200, show_default=True, help="Timeline API count per course.")
@click.option("--workers", type=int, default=8, show_default=True, help="Parallel download workers.")
@click.option("--no-cache", is_flag=True, help="Do not read or write document cache.")
@click.option("--refresh", is_flag=True, help="Ignore existing document cache and re-download (writes fresh cache unless --no-cache).")
@click.option("--cache-ttl", type=int, default=0, show_default=True, help="Treat cached docs older than N hours as stale (0 = no TTL).")
@click.option("--cache-max-mb", type=int, default=0, show_default=True, help="Prune oldest cache files when doc_cache exceeds N MB (0 = no limit).")
@click.option("--output", "output_path", default=None, help="Write output to file instead of stdout (JSON or NDJSON).")
@click.option("--format", "output_format", type=click.Choice(["json", "ndjson"]), default="json", show_default=True, help="Output format.")
@click.option("--progress", is_flag=True, help="Print progress to stderr.")
@click.option("--progress-mode", type=click.Choice(["verbose", "compact"]), default="verbose", show_default=True, help="Progress verbosity on stderr.")
@click.pass_context
def timeline_extract(ctx, urls, all_courses, limit, max_results, max_per_course, teachers_only, since, until, queries, query_mode, include_submissions, include_errors, no_text, text_max_chars, include_asset_pdfs, fields, fetch_count, workers, no_cache, refresh, cache_ttl, cache_max_mb, output_path, output_format, progress, progress_mode):
    """Extract, filter, and export shared-note text from course timeline(s) (parallel + cached)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)

    import re as _re

    # Resolve target courses
    course_targets = []
    if all_courses:
        cached = load_courses()
        if not cached:
            fail(ctx, "no cached courses; run `courses` first", 2)
        for c in cached:
            cid = c.get("course_id")
            if cid is None:
                m = _re.search(r"/_/(\d+)", c.get("url") or "")
                cid = m.group(1) if m else None
            if cid is None:
                continue
            course_targets.append({"course_id": str(cid), "name": c.get("name"), "url": c.get("url")})
    for u in urls:
        m = _re.search(r"/_/(\d+)", u)
        if not m:
            fail(ctx, f"could not extract course id from url: {u}", 2)
        cid = m.group(1)
        name = None
        for c in load_courses() or []:
            if str(c.get("course_id")) == cid or (c.get("url") and f"/_/{cid}" in c["url"]):
                name = c.get("name")
                break
        course_targets.append({"course_id": cid, "name": name, "url": u})

    # Dedupe courses by id, preserving order
    seen_cids = set()
    deduped = []
    for c in course_targets:
        if c["course_id"] in seen_cids:
            continue
        seen_cids.add(c["course_id"])
        deduped.append(c)
    course_targets = deduped

    if not course_targets:
        fail(ctx, "provide course URL(s) or --all-courses", 2)

    # Date filters
    since_dt = None
    until_dt = None
    if since:
        since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    if until:
        until_dt = datetime.fromisoformat(until.replace("Z", "+00:00"))

    omit = "false" if include_submissions else "true"

    def _fetch_timeline(tok, course_id):
        u = (f"https://n.loilo.tv/api/courses/{course_id}/timeline_entries"
             f"?omit_submission_related={omit}&count={int(fetch_count)}&auth_token={urllib.parse.quote(tok)}")
        with urllib.request.urlopen(u, timeout=ctx.obj["timeout"]) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _progress(msg):
        if progress:
            print(msg, file=sys.stderr, flush=True)

    # Collect targets across courses
    all_targets = []  # each has course_id/course_name
    per_course = []
    errors = []
    total_entries = 0
    for idx, ct in enumerate(course_targets, 1):
        cid = ct["course_id"]
        cname = ct.get("name") or cid
        if progress_mode == "verbose" or idx == 1 or idx == len(course_targets) or idx % 5 == 0:
            _progress(f"[timeline-extract] fetch course {idx}/{len(course_targets)} {cname} ({cid})")
        try:
            data = _fetch_timeline(token, cid)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                try:
                    AUTH_TOKEN_FILE.unlink(missing_ok=True)
                except Exception:
                    pass
                token = get_auth_token(ctx)
                if not token:
                    fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
                try:
                    data = _fetch_timeline(token, cid)
                except Exception as e2:
                    msg = str(e2)
                    per_course.append({"course_id": cid, "name": ct.get("name"), "ok": False, "total_entries": 0, "selected": 0, "error_count": 1})
                    errors.append({"type": "timeline_fetch", "course_id": cid, "course_name": ct.get("name"), "message": msg})
                    continue
            else:
                msg = str(e)
                per_course.append({"course_id": cid, "name": ct.get("name"), "ok": False, "total_entries": 0, "selected": 0, "error_count": 1})
                errors.append({"type": "timeline_fetch", "course_id": cid, "course_name": ct.get("name"), "message": msg})
                continue
        except Exception as e:
            msg = str(e)
            per_course.append({"course_id": cid, "name": ct.get("name"), "ok": False, "total_entries": 0, "selected": 0, "error_count": 1})
            errors.append({"type": "timeline_fetch", "course_id": cid, "course_name": ct.get("name"), "message": msg})
            continue

        entries = data.get("entries", []) if isinstance(data, dict) else []
        total_entries += len(entries)
        targets = []
        for e in entries:
            if e.get("type") != "share":
                continue
            sh = e.get("share", {}) or {}
            author = sh.get("author", {}) or {}
            if teachers_only and not author.get("is_teacher"):
                continue
            ts = e.get("timestamp")
            try:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                dt = None
            if since_dt and (dt is None or dt < since_dt):
                continue
            if until_dt and (dt is None or dt > until_dt):
                continue
            doc = sh.get("document", {}) or {}
            doc_id = doc.get("id")
            if not doc_id:
                continue
            targets.append({
                "course_id": cid,
                "course_name": ct.get("name"),
                "timestamp": ts,
                "author": author.get("display_name"),
                "is_teacher": author.get("is_teacher"),
                "shared_with_count": len(sh.get("shared_with", []) or []),
                "document_id": doc_id,
                "extension": doc.get("extension"),
            })
        if limit and limit > 0:
            targets = targets[:limit]
        per_course.append({"course_id": cid, "name": ct.get("name"), "ok": True, "total_entries": len(entries), "selected": len(targets), "error_count": 0})
        all_targets.extend(targets)

    # Cache helpers
    doc_cache_dir = CACHE_DIR / "doc_cache"
    if not no_cache:
        doc_cache_dir.mkdir(parents=True, exist_ok=True)

    def _cache_path(doc_id):
        return doc_cache_dir / f"{doc_id}.json"

    text_cache = {}  # doc_id -> (text, texts, cached)
    dl_token = token  # capture for worker thread safety

    def _cache_fresh(cp):
        if not cp.exists():
            return False
        if cache_ttl and cache_ttl > 0:
            age_hours = (time.time() - cp.stat().st_mtime) / 3600.0
            if age_hours > cache_ttl:
                return False
        return True

    asset_text_cache_dir = doc_cache_dir / "asset_texts"
    if not no_cache:
        try:
            asset_text_cache_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

    def _extract_one(doc_id):
        cp = _cache_path(doc_id)
        if (not no_cache) and (not refresh) and _cache_fresh(cp):
            try:
                cached = json.loads(cp.read_text(encoding="utf-8"))
                if include_asset_pdfs and not cached.get("asset_pdfs_extracted"):
                    pass  # stale cache format; re-download to enrich
                else:
                    t, ts = cached.get("text", ""), cached.get("texts", [])
                    return t, ts, True
            except Exception:
                _progress(f"[timeline-extract] cache corrupt, re-download: {doc_id}")
        doc_url = f"https://n.loilo.tv/api/documents/{doc_id}?auth_token={urllib.parse.quote(dl_token)}"
        with urllib.request.urlopen(doc_url, timeout=ctx.obj["timeout"]) as resp:
            raw = resp.read()
        parsed = parse_note_zip(raw)
        if include_asset_pdfs:
            try:
                enrich_texts_with_asset_pdfs(parsed, dl_token, timeout=ctx.obj["timeout"], asset_cache_dir=asset_text_cache_dir)
            except Exception:
                pass
        texts = parsed.get("texts", [])
        text = "\n---\n".join(texts)
        if not no_cache:
            try:
                cp.write_text(json.dumps({"text": text, "texts": texts, "asset_pdfs_extracted": bool(include_asset_pdfs)}, ensure_ascii=False), encoding="utf-8")
            except Exception:
                pass
        return text, texts, False

    # Dedupe downloads by document_id but keep all target rows
    unique_doc_ids = list(dict.fromkeys(t["document_id"] for t in all_targets))
    _progress(f"[timeline-extract] courses={len(course_targets)} targets={len(all_targets)} unique_docs={len(unique_doc_ids)}")

    from concurrent.futures import ThreadPoolExecutor, as_completed
    done_n = err_n = cache_n = dl_n = 0
    total_n = len(unique_doc_ids)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as ex:
        futs = {ex.submit(_extract_one, did): did for did in unique_doc_ids}
        for fut in as_completed(futs):
            did = futs[fut]
            try:
                text, texts, was_cached = fut.result()
                text_cache[did] = (text, texts, was_cached)
                done_n += 1
                if was_cached:
                    cache_n += 1
                else:
                    dl_n += 1
            except Exception as e:
                text_cache[did] = ("", [], False)
                text_cache[str(did) + "__error"] = str(e)
                done_n += 1
                err_n += 1
            step = 25 if progress_mode == "verbose" else 100
            if progress and (done_n == total_n or done_n % step == 0):
                _progress(f"[timeline-extract] docs {done_n}/{total_n} cached={cache_n} downloaded={dl_n} errors={err_n}")

    if cache_max_mb and cache_max_mb > 0 and (not no_cache) and doc_cache_dir.exists():
        try:
            files = []
            total_bytes = 0
            for p in doc_cache_dir.glob("*.json"):
                try:
                    st = p.stat()
                except Exception:
                    continue
                files.append((st.st_mtime, st.st_size, p))
                total_bytes += st.st_size
            limit_bytes = cache_max_mb * 1024 * 1024
            if total_bytes > limit_bytes:
                files.sort(key=lambda x: x[0])  # oldest first
                pruned = 0
                for _, sz, p in files:
                    if total_bytes <= limit_bytes:
                        break
                    try:
                        p.unlink()
                        total_bytes -= sz
                        pruned += 1
                    except Exception:
                        pass
                _progress(f"[timeline-extract] cache pruned {pruned} files, now ~{total_bytes // 1024}KB")
        except Exception:
            pass

    def _matches_query(text):
        if not queries:
            return True
        hay = (text or "").lower()
        ql = [q.lower() for q in queries if q]
        if not ql:
            return True
        if query_mode == "all":
            return all(q in hay for q in ql)
        return any(q in hay for q in ql)

    results = []
    for t in all_targets:
        did = t["document_id"]
        err_key = str(did) + "__error"
        if err_key in text_cache:
            err_msg = str(text_cache[err_key])
            err_row = dict(t)
            err_row["error"] = err_msg
            err_row["type"] = "download_parse"
            err_row["message"] = err_msg
            errors.append(err_row)
            if include_errors:
                results.append(err_row)
            continue
        text, texts, cached = text_cache.get(did, ("", [], False))
        if not _matches_query(text):
            continue
        row = dict(t)
        if not no_text:
            if text_max_chars and text_max_chars > 0 and len(text) > text_max_chars:
                row["text"] = text[:text_max_chars]
                row["text_truncated"] = True
            else:
                row["text"] = text
        row["text_count"] = len(texts)
        row["cached"] = cached
        results.append(row)

    # Sort by timestamp descending, then course
    results.sort(key=lambda x: (x.get("timestamp") or "", str(x.get("course_id") or "")), reverse=True)
    if max_per_course and max_per_course > 0:
        counts = {}
        capped = []
        for r in results:
            k = str(r.get("course_id") or "")
            counts[k] = counts.get(k, 0) + 1
            if counts[k] <= max_per_course:
                capped.append(r)
        results = capped
    if max_results and max_results > 0:
        results = results[:max_results]

    if fields:
        raw_fields = [f.strip() for f in fields.split(",") if f.strip()]
        default_fields = ["course_id", "course_name", "timestamp", "author", "is_teacher", "shared_with_count", "document_id", "extension", "text", "text_count", "cached"]
        if any(f.startswith("+") or f.startswith("-") for f in raw_fields):
            sel = list(default_fields)
            for f in raw_fields:
                if f.startswith("+"):
                    k = f[1:].strip()
                    if k and k not in sel:
                        sel.append(k)
                elif f.startswith("-"):
                    k = f[1:].strip()
                    if k in sel:
                        sel.remove(k)
                else:
                    if f and f not in sel:
                        sel.append(f)
            req_fields = sel
        else:
            req_fields = raw_fields
        known = set(default_fields) | {"text_truncated", "error", "type", "message"}
        for r in results:
            known.update(r.keys())
        unknown = [f for f in req_fields if f not in known]
        if unknown:
            print(f"[timeline-extract] warning: unknown fields ignored in output if absent: {', '.join(unknown)}", file=sys.stderr, flush=True)
        if no_text and "text" in req_fields:
            print("[timeline-extract] warning: --no-text is set; 'text' field will be omitted", file=sys.stderr, flush=True)
        if req_fields:
            results = [{k: r[k] for k in req_fields if k in r} for r in results]

    # Update per-course error counts from canonical errors
    err_counts = {}
    for e in errors:
        k = str(e.get("course_id") or "")
        err_counts[k] = err_counts.get(k, 0) + 1
    for pc in per_course:
        k = str(pc.get("course_id") or "")
        if k in err_counts:
            pc["error_count"] = err_counts[k]
            pc["ok"] = pc.get("ok", True) and err_counts[k] == 0

    out = {
        "ok": True,
        "course_count": len(course_targets),
        "total_entries": total_entries,
        "processed": len(all_targets),
        "returned": len(results),
        "error_count": len(errors),
        "per_course": per_course,
        "items": results,
    }
    out["errors"] = errors  # canonical machine-readable errors
    # Backward-compatible single-course fields
    if len(course_targets) == 1:
        out["course_id"] = course_targets[0]["course_id"]
        out["course_name"] = course_targets[0].get("name")
    _progress(f"[timeline-extract] done returned={len(results)} errors={len(errors)}")

    if output_format == "ndjson":
        if ctx.obj.get("human"):
            print("[timeline-extract] note: --human is ignored for --format ndjson (machine output)", file=sys.stderr, flush=True)
        summary = {k: v for k, v in out.items() if k != "items"}
        summary["type"] = "summary"
        lines = [json.dumps(r, ensure_ascii=False) for r in results]
        lines.append(json.dumps(summary, ensure_ascii=False))
        text_out = "\n".join(lines)
        if output_path:
            op = Path(output_path)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(text_out + "\n", encoding="utf-8")
            click.echo(json.dumps({"ok": True, "output": str(op), "format": "ndjson", "returned": len(results), "error_count": len(errors)}, ensure_ascii=False))
        else:
            click.echo(text_out)
    else:
        if output_path:
            op = Path(output_path)
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            click.echo(json.dumps({"ok": True, "output": str(op), "format": "json", "returned": len(results), "error_count": len(errors)}, ensure_ascii=False))
        else:
            emit(ctx, out)


# ---------- cache-stats / cache-prune ----------
@cli.command("cache-stats")
@click.option("--validate", is_flag=True, help="Validate each cache JSON and report corrupt files.")
@click.pass_context
def cache_stats(ctx, validate):
    """Show document cache statistics."""
    doc_cache_dir = CACHE_DIR / "doc_cache"
    files = list(doc_cache_dir.glob("*.json")) if doc_cache_dir.exists() else []
    total_bytes = 0
    oldest = None
    newest = None
    corrupt_files = []
    for p in files:
        try:
            st = p.stat()
        except Exception:
            continue
        total_bytes += st.st_size
        mt = st.st_mtime
        oldest = mt if oldest is None or mt < oldest else oldest
        newest = mt if newest is None or mt > newest else newest
        if validate:
            try:
                obj = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(obj, dict) or "text" not in obj:
                    corrupt_files.append({"file": p.name, "reason": "missing_keys"})
            except Exception as e:
                corrupt_files.append({"file": p.name, "reason": str(e)})
    out = {
        "ok": True,
        "cache_dir": str(doc_cache_dir),
        "files": len(files),
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 2),
        "oldest_mtime": datetime.fromtimestamp(oldest, tz=timezone.utc).isoformat() if oldest else None,
        "newest_mtime": datetime.fromtimestamp(newest, tz=timezone.utc).isoformat() if newest else None,
    }
    if validate:
        out["corrupt_count"] = len(corrupt_files)
        out["corrupt_files"] = corrupt_files[:50]
    emit(ctx, out)


@cli.command("cache-prune")
@click.option("--max-mb", type=int, default=0, show_default=True, help="Prune oldest files until cache is <= N MB (0 = no size prune).")
@click.option("--older-than-days", type=int, default=0, show_default=True, help="Prune files older than N days (0 = no age prune).")
@click.option("--dry-run", is_flag=True, help="Show what would be deleted without deleting.")
@click.pass_context
def cache_prune(ctx, max_mb, older_than_days, dry_run):
    """Prune document cache by age or size."""
    doc_cache_dir = CACHE_DIR / "doc_cache"
    files = []
    if doc_cache_dir.exists():
        for p in doc_cache_dir.glob("*.json"):
            try:
                st = p.stat()
            except Exception:
                continue
            files.append({"path": p, "mtime": st.st_mtime, "size": st.st_size})
    files.sort(key=lambda x: x["mtime"])  # oldest first
    total_bytes = sum(f["size"] for f in files)
    now = time.time()
    to_delete = []
    reasons = {}

    if older_than_days and older_than_days > 0:
        cutoff = now - older_than_days * 86400
        for f in files:
            if f["mtime"] < cutoff:
                to_delete.append(f)
                reasons[str(f["path"])] = "age"

    if max_mb and max_mb > 0:
        limit_bytes = max_mb * 1024 * 1024
        # simulate remaining after age deletions
        remaining = [f for f in files if f not in to_delete]
        rem_bytes = sum(f["size"] for f in remaining)
        if rem_bytes > limit_bytes:
            for f in remaining:
                if rem_bytes <= limit_bytes:
                    break
                to_delete.append(f)
                reasons[str(f["path"])] = "size"
                rem_bytes -= f["size"]

    # dedupe
    seen = set()
    uniq = []
    for f in to_delete:
        k = str(f["path"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(f)
    to_delete = uniq

    deleted = 0
    freed = 0
    for f in to_delete:
        if dry_run:
            deleted += 1
            freed += f["size"]
            continue
        try:
            f["path"].unlink()
            deleted += 1
            freed += f["size"]
        except Exception:
            pass

    emit(ctx, {
        "ok": True,
        "cache_dir": str(doc_cache_dir),
        "files_before": len(files),
        "total_bytes_before": total_bytes,
        "deleted": deleted,
        "freed_bytes": freed,
        "freed_mb": round(freed / (1024 * 1024), 2),
        "dry_run": dry_run,
    })


# ---------- note-text (extract text from note by ID) ----------
@cli.command("note-text")
@click.argument("note_id")
@click.pass_context
def note_text(ctx, note_id):
    """Extract all text content from a note by its ID (downloads and parses the note ZIP)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
    try:
        data = fetch_note_zip(note_id, token)
    except Exception as e:
        fail(ctx, f"failed to download note {note_id}: {e}")
    parsed = parse_note_zip(data)
    try:
        enrich_texts_with_asset_pdfs(parsed, token, timeout=ctx.obj["timeout"])
    except Exception:
        pass
    text = "\n---\n".join(parsed["texts"])
    emit(ctx, {
        "ok": True,
        "note_id": note_id,
        "text": text,
        "length": len(text),
        "text_count": len(parsed["texts"]),
        "frame_count": parsed["frame_count"],
    })


# ---------- note-inspect (parse note structure) ----------
@cli.command("note-inspect")
@click.argument("note_id")
@click.pass_context
def note_inspect(ctx, note_id):
    """Download and parse a note, showing its internal structure (cards, gadgets, frames)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
    try:
        data = fetch_note_zip(note_id, token)
    except Exception as e:
        fail(ctx, f"failed to download note {note_id}: {e}")
    parsed = parse_note_zip(data)
    try:
        enrich_texts_with_asset_pdfs(parsed, token, timeout=ctx.obj["timeout"])
    except Exception:
        pass
    emit(ctx, {
        "ok": True,
        "note_id": note_id,
        "version": parsed["version"],
        "header": parsed["header"],
        "frame_count": parsed["frame_count"],
        "frame_types": parsed["frame_types"],
        "text_count": len(parsed["texts"]),
        "texts": parsed["texts"][:20],
        "asset_count": len(parsed["assets"]),
        "assets": parsed["assets"],
        "zip_files": parsed["zip_files"],
    })


# ---------- note-download (download note ZIP) ----------
@cli.command("note-download")
@click.argument("note_id")
@click.option("--output", "-o", default="", help="Output file path (default: ~/.loilonote/backups/note_{id}_{timestamp}.zip)")
@click.pass_context
def note_download(ctx, note_id, output):
    """Download a note as a ZIP file."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)
    try:
        data = fetch_note_zip(note_id, token)
    except Exception as e:
        fail(ctx, f"failed to download note {note_id}: {e}")
    if output:
        out_path = Path(output)
    else:
        backup_dir = CACHE_DIR / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = backup_dir / f"note_{note_id}_{ts}.zip"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    emit(ctx, {
        "ok": True,
        "note_id": note_id,
        "path": str(out_path),
        "size": len(data),
    })


@cli.command("notes-search")
@click.argument("query")
@click.option("--course-url", default="", help="Limit to course URL.")
@click.pass_context
def notes_search(ctx, query, course_url):
    """Search note titles across cached courses."""
    courses = load_courses()
    if not courses:
        fail(ctx, "no cached courses; run `courses` first", 2)
    if course_url:
        targets = [c for c in courses if c.get("url") == course_url]
    else:
        targets = courses
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    results = []
    for c in targets:
        url = c.get("url")
        if not url:
            continue
        try:
            goto(page, url, wait=6000, timeout=ctx.obj["timeout"])
            time.sleep(1)
            for card in page.query_selector_all(selectors.NOTE_CARD):
                try:
                    t = card.query_selector(selectors.NOTE_TITLE)
                    title = t.inner_text().strip() if t else ""
                except Exception:
                    title = ""
                if query.lower() in title.lower():
                    nid = None
                    try:
                        labelled = card.get_attribute("aria-labelledby") or ""
                        if labelled.startswith("notes-"):
                            nid = labelled.split("-")[1]
                    except Exception:
                        pass
                    results.append({"course": c.get("name"), "note_id": nid, "title": title, "url": url})
        except Exception:
            pass
    emit(ctx, {"ok": True, "query": query, "count": len(results), "matches": results})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- notes-search-full (full-text search across note contents) ----------
NOTE_TEXT_CACHE = Path(os.path.expanduser("~")) / ".loilonote" / "note_text_cache.json"


def _load_note_text_cache():
    if NOTE_TEXT_CACHE.exists():
        try:
            return json.loads(NOTE_TEXT_CACHE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_note_text_cache(cache):
    NOTE_TEXT_CACHE.parent.mkdir(parents=True, exist_ok=True)
    NOTE_TEXT_CACHE.write_text(json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8")


@cli.command("notes-search-full")
@click.argument("query")
@click.option("--refresh", is_flag=True, help="Re-download and re-index all notes.")
@click.pass_context
def notes_search_full(ctx, query, refresh):
    """Full-text search across note contents (downloads notes, caches text)."""
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)
    courses = load_courses()
    if not courses:
        fail(ctx, "no cached courses; run `courses` first", 2)
    token = get_auth_token(ctx)
    if not token:
        fail(ctx, "could not obtain auth_token; try running `loilonote login` first", 2)

    cache = _load_note_text_cache() if not refresh else {}
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))

    results = []
    for c in courses:
        url = c.get("url")
        if not url:
            continue
        try:
            goto(page, url, wait=6000, timeout=ctx.obj["timeout"], wait_selector=selectors.NOTE_CARD)
            time.sleep(1)
            for card in page.query_selector_all(selectors.NOTE_CARD):
                nid = None
                try:
                    labelled = card.get_attribute("aria-labelledby") or ""
                    if labelled.startswith("notes-"):
                        nid = labelled.split("-")[1]
                except Exception:
                    pass
                if not nid:
                    continue
                title = ""
                try:
                    t = card.query_selector(selectors.NOTE_TITLE)
                    title = t.inner_text().strip() if t else ""
                except Exception:
                    title = ""
                # Get text from cache or download
                text = cache.get(nid)
                if text is None or refresh:
                    try:
                        data = fetch_note_zip(nid, token)
                        parsed = parse_note_zip(data)
                        try:
                            enrich_texts_with_asset_pdfs(parsed, token, timeout=ctx.obj["timeout"])
                        except Exception:
                            pass
                        text = "\n".join(parsed["texts"])
                        cache[nid] = text
                    except Exception:
                        text = ""
                        cache[nid] = text
                if query.lower() in (text or "").lower() or query.lower() in title.lower():
                    results.append({"course": c.get("name"), "note_id": nid, "title": title, "snippet": (text or "")[:200]})
        except Exception:
            pass

    _save_note_text_cache(cache)
    close(ctx.obj, pw, br, ctxb, page)
    emit(ctx, {"ok": True, "query": query, "count": len(results), "matches": results})


# ---------- pdf-text (extract text from a local PDF) ----------
@cli.command("pdf-text")
@click.argument("file", type=click.Path(exists=True))
@click.pass_context
def pdf_text(ctx, file):
    """Extract text from a local PDF file (text-based PDFs only)."""
    if not _HAS_PYMUPDF:
        fail(ctx, "PyMuPDF not installed; run: pip install pymupdf")
    p = Path(file)
    try:
        doc = fitz.open(str(p))
        texts = []
        for page in doc:
            texts.append(page.get_text())
        doc.close()
        full = "\n".join(texts)
        emit(ctx, {"ok": True, "file": str(p), "length": len(full), "text": full[:20000]})
    except Exception as e:
        fail(ctx, f"failed to extract text: {e}")


# ---------- pdf-ocr (OCR a PDF using Tesseract if available) ----------
@cli.command("pdf-ocr")
@click.argument("file", type=click.Path(exists=True))
@click.option("--lang", default="jpn", help="Tesseract language (default: jpn).")
@click.pass_context
def pdf_ocr(ctx, file, lang):
    """OCR a (possibly scanned) PDF using Tesseract. Requires tesseract installed."""
    if not _HAS_TESSERACT:
        fail(ctx, "pytesseract/Pillow not installed; run: pip install pytesseract Pillow")
    if not _HAS_PYMUPDF:
        fail(ctx, "PyMuPDF not installed; run: pip install pymupdf")
    p = Path(file)
    try:
        doc = fitz.open(str(p))
        texts = []
        for i, page in enumerate(doc):
            pix = page.get_pixmap(dpi=200)
            img = _PILImage.frombytes("RGB", [pix.width, pix.height], pix.samples)
            try:
                t = pytesseract.image_to_string(img, lang=lang)
            except Exception as e:
                t = f"[OCR error on page {i+1}: {e}]"
            texts.append(f"--- page {i+1} ---\n{t}")
        doc.close()
        full = "\n".join(texts)
        emit(ctx, {"ok": True, "file": str(p), "pages": len(texts), "text": full[:30000]})
    except Exception as e:
        fail(ctx, f"OCR failed: {e}")


# ---------- materials ----------
@cli.command()
@click.argument("url", default="https://loilonote.app/_/material-box")
@click.option("--folder", default="", help="Open sub-folder by name.")
@click.option("--path", default="", help="Navigate by path (e.g. '学内共有/81期国語科/１年次').")
@click.pass_context
def materials(ctx, url, folder, path):
    """List files/folders in materials box."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=10000, timeout=ctx.obj["timeout"], wait_selector=selectors.MATERIAL_ITEM)
    # navigate by path
    if path:
        for part in path.split("/"):
            part = part.strip()
            if not part:
                continue
            time.sleep(1)
            found = False
            for e in page.query_selector_all(selectors.MATERIAL_ITEM):
                try:
                    label = e.get_attribute("aria-label") or e.inner_text()
                    if part in label and label.startswith("フォルダ"):
                        e.click()
                        found = True
                        time.sleep(2)
                        try:
                            page.wait_for_load_state("networkidle", timeout=8000)
                        except PWTimeout:
                            pass
                        break
                except Exception:
                    pass
            if not found:
                emit(ctx, {"ok": False, "error": f"folder not found: {part}", "url": page.url})
                close(ctx.obj, pw, br, ctxb, page)
                sys.exit(1)
    if folder:
        for e in page.query_selector_all(selectors.MATERIAL_ITEM):
            try:
                label = e.get_attribute("aria-label") or e.inner_text()
                if folder in label:
                    e.click()
                    time.sleep(2)
                    try:
                        page.wait_for_load_state("networkidle", timeout=8000)
                    except PWTimeout:
                        pass
                    break
            except Exception:
                pass
    items = []
    seen = set()
    for e in page.query_selector_all(selectors.MATERIAL_ITEM):
        try:
            label = e.get_attribute("aria-label") or e.inner_text().strip()
        except Exception:
            label = ""
        if label and label not in seen:
            seen.add(label)
            items.append(label)
    emit(ctx, {"ok": True, "url": page.url, "folder": folder or None, "path": path or None,
               "count": len(items), "items": items})
    close(ctx.obj, pw, br, ctxb, page)


@cli.command("materials-tree")
@click.option("--depth", type=int, default=4)
@click.pass_context
def materials_tree(ctx, depth):
    """Recursively list entire materials box as tree (JSON)."""
    if not browser.has_state():
        fail(ctx, "no session", 2)
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))

    def list_items():
        els = page.query_selector_all(selectors.MATERIAL_ITEM)
        out = []
        seen = set()
        for e in els:
            try:
                label = e.get_attribute("aria-label") or e.inner_text().strip()
            except Exception:
                label = ""
            if label and label not in seen:
                seen.add(label)
                out.append(label)
        return out

    def crawl(url, path, d):
        if d > depth:
            return []
        page.goto(url, wait_until="domcontentloaded", timeout=ctx.obj["timeout"])
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        time.sleep(1.5)
        result = []
        for label in list_items():
            full = (path + " / " + label).strip(" / ")
            node = {"name": label, "path": full, "children": []}
            if label.startswith("フォルダ"):
                els = page.query_selector_all(selectors.MATERIAL_ITEM)
                idx = None
                for i, e in enumerate(els):
                    try:
                        if (e.get_attribute("aria-label") or e.inner_text().strip()) == label:
                            idx = i; break
                    except Exception:
                        pass
                if idx is not None and idx < len(els):
                    try:
                        els[idx].click()
                        time.sleep(2)
                        try:
                            page.wait_for_load_state("networkidle", timeout=8000)
                        except PWTimeout:
                            pass
                        time.sleep(1)
                        child_url = page.url
                        if child_url != url:
                            node["children"] = crawl(child_url, full, d + 1)
                        page.goto(url, wait_until="domcontentloaded", timeout=ctx.obj["timeout"])
                        try:
                            page.wait_for_load_state("networkidle", timeout=8000)
                        except PWTimeout:
                            pass
                        time.sleep(1)
                    except Exception as e:
                        node["error"] = str(e)
            result.append(node)
        return result

    result = crawl("https://loilonote.app/_/material-box", "", 0)
    emit(ctx, {"ok": True, "root": "material-box", "children": result})
    close(ctx.obj, pw, br, ctxb, page)


@cli.command("materials-search")
@click.argument("query")
@click.option("--open", "open_first", is_flag=True, help="Open first match and return its text.")
@click.pass_context
def materials_search(ctx, query, open_first):
    """Search materials box by name using built-in search (fast)."""
    if not browser.has_state():
        fail(ctx, "no session", 2)
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, "https://loilonote.app/_/material-box", wait=5000, timeout=ctx.obj["timeout"], wait_selector="input[type='search'], input[placeholder*='検索'], input[aria-label*='検索']")
    inp = page.query_selector('input[type="search"], input[placeholder*="検索"], input[aria-label*="検索"]')
    if not inp:
        inp = page.query_selector("input")
    if not inp:
        fail(ctx, "search input not found")
    inp.fill(query)
    time.sleep(2)
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PWTimeout:
        pass
    items = []
    seen = set()
    for e in page.query_selector_all(selectors.MATERIAL_ITEM):
        try:
            label = e.get_attribute("aria-label") or e.inner_text().strip()
        except Exception:
            label = ""
        if label and label not in seen:
            seen.add(label)
            items.append(label)
    if open_first and items:
        for e in page.query_selector_all(selectors.MATERIAL_ITEM):
            try:
                label = e.get_attribute("aria-label") or e.inner_text().strip()
                if query.lower() in label.lower():
                    e.click()
                    time.sleep(3)
                    try:
                        page.wait_for_load_state("networkidle", timeout=12000)
                    except PWTimeout:
                        pass
                    time.sleep(2)
                    text = page.inner_text("body")
                    lines = [l for l in text.split("\n") if l.strip()]
                    cleaned = []
                    skip = False
                    for i, l in enumerate(lines):
                        if l.strip() == "1." and "動画" in (lines[i + 1] if i + 1 < len(lines) else ""):
                            skip = True
                        if skip and l.strip() == "わかった！":
                            skip = False
                            continue
                        if not skip:
                            cleaned.append(l)
                    cleaned_text = "\n".join(cleaned)
                    html_path, png_path = maybe_dump(ctx, page, "materials_get")
                    emit(ctx, {"ok": True, "query": query, "opened": label, "url": page.url,
                               "text": cleaned_text, "length": len(cleaned_text),
                               "dump_html": html_path, "dump_png": png_path})
                    close(ctx.obj, pw, br, ctxb, page)
                    return
            except Exception:
                pass
    try:
        inp.fill("")
    except Exception:
        pass
    emit(ctx, {"ok": True, "query": query, "count": len(items), "items": items})
    close(ctx.obj, pw, br, ctxb, page)


@cli.command("materials-get")
@click.argument("query")
@click.pass_context
def materials_get(ctx, query):
    """Search materials and open first match, returning its text content."""
    if not browser.has_state():
        fail(ctx, "no session", 2)
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, "https://loilonote.app/_/material-box", wait=5000, timeout=ctx.obj["timeout"], wait_selector="input[type='search'], input[placeholder*='検索'], input[aria-label*='検索']")
    inp = page.query_selector('input[type="search"], input[placeholder*="検索"], input[aria-label*="検索"]')
    if not inp:
        inp = page.query_selector("input")
    if not inp:
        fail(ctx, "search input not found")
    inp.fill(query)
    time.sleep(2)
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except PWTimeout:
        pass

    clicked_label = None
    for e in page.query_selector_all(selectors.MATERIAL_ITEM):
        try:
            label = e.get_attribute("aria-label") or e.inner_text().strip()
            if query.lower() in label.lower():
                e.click()
                clicked_label = label
                break
        except Exception:
            pass
    if not clicked_label:
        els = page.query_selector_all(selectors.MATERIAL_ITEM)
        if els:
            try:
                els[0].click()
                clicked_label = els[0].get_attribute("aria-label") or els[0].inner_text().strip()
            except Exception:
                pass
    if not clicked_label:
        fail(ctx, "no match for " + query)

    time.sleep(3)
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except PWTimeout:
        pass
    time.sleep(1)

    text = page.inner_text("body")
    lines = [l for l in text.split("\n") if l.strip()]
    cleaned = []
    skip = False
    for l in lines:
        if l.strip() == "1." and "動画" in (lines[lines.index(l) + 1] if lines.index(l) + 1 < len(lines) else ""):
            skip = True
        if skip and l.strip() == "わかった！":
            skip = False
            continue
        if not skip:
            cleaned.append(l)
    cleaned_text = "\n".join(cleaned)
    html_path, png_path = maybe_dump(ctx, page, "materials_get")
    emit(ctx, {"ok": True, "query": query, "opened": clicked_label, "url": page.url,
               "text": cleaned_text, "length": len(cleaned_text),
               "dump_html": html_path, "dump_png": png_path})
    close(ctx.obj, pw, br, ctxb, page)
@cli.command("submissions")
@click.argument("url")
@click.pass_context
def submissions(ctx, url):
    """List submission boxes on a course's submissionBox tab."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=8000, timeout=ctx.obj["timeout"])
    text = page.inner_text("body")
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    items = []
    i = 0
    while i < len(lines):
        m = re.match(r"(\d{4}年\d{1,2}月\d{1,2}日\([^)]*\))\s*締切", lines[i])
        if m:
            deadline = m.group(1)
            title = lines[i + 1] if i + 1 < len(lines) else ""
            items.append({"deadline": deadline, "title": title})
            i += 2
        else:
            i += 1
    emit(ctx, {"ok": True, "url": page.url, "count": len(items), "submissions": items})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- dump ----------
@cli.command()
@click.argument("url")
@click.pass_context
def dump(ctx, url):
    """Save page HTML + screenshot."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=5000, timeout=ctx.obj["timeout"])
    # dump command always dumps (ignore --dump flag)
    ctx.obj["block_resources"] = False
    html_path, png_path = dump_page(page, "dump")
    emit(ctx, {"ok": True, "url": page.url, "html": html_path, "png": png_path})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- create-note ----------
@cli.command("create-note")
@click.argument("title")
@click.argument("url")
@click.pass_context
def create_note(ctx, title, url):
    """Create a new note with TITLE at note list URL."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=8000, timeout=ctx.obj["timeout"])
    btn = None
    for sel in selectors.CREATE_NOTE_BUTTON.split(","):
        btn = page.query_selector(sel.strip())
        if btn:
            break
    clicked = False
    if btn:
        btn.click(); clicked = True; time.sleep(0.5)
    ti = None
    for sel in selectors.NOTE_TITLE_INPUT.split(","):
        ti = page.query_selector(sel.strip())
        if ti:
            break
    filled = False
    if ti:
        ti.fill(title); filled = True
        time.sleep(0.3)
        # Try to confirm/save the note
        saved = False
        for sel in ["button[aria-label*='保存']", "button[aria-label*='save']", "button[aria-label*='確定']", "button[aria-label*='confirm']", "button:has-text('保存')", "button:has-text('作成')", "button:has-text('OK')", "button:has-text('完了')"]:
            save_btn = page.query_selector(sel)
            if save_btn:
                try:
                    save_btn.click(); saved = True; time.sleep(0.5)
                    break
                except Exception:
                    pass
        # Wait for save to complete
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except PWTimeout:
            pass
    html_path, png_path = maybe_dump(ctx, page, "create_note")
    emit(ctx, {"ok": True, "title": title, "create_clicked": clicked, "title_filled": filled,
               "dump_html": html_path, "dump_png": png_path})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- submit ----------
@cli.command()
@click.argument("file", type=click.Path(exists=True))
@click.argument("url")
@click.pass_context
def submit(ctx, file, url):
    """Upload file to submission box at URL."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=8000, timeout=ctx.obj["timeout"])
    fi = page.query_selector("input[type='file']")
    uploaded = False
    if fi:
        fi.set_input_files(file); uploaded = True
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        time.sleep(0.5)
    html_path, png_path = maybe_dump(ctx, page, "submit")
    emit(ctx, {"ok": True, "file": file, "uploaded": uploaded, "dump_html": html_path, "dump_png": png_path})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- send ----------
@cli.command()
@click.argument("file", type=click.Path(exists=True))
@click.argument("url")
@click.option("--to", default="", help="Recipient name.")
@click.pass_context
def send(ctx, file, url, to):
    """Send file to individual at URL."""
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    goto(page, url, wait=8000, timeout=ctx.obj["timeout"])
    fi = page.query_selector("input[type='file']")
    uploaded = False
    if fi:
        fi.set_input_files(file); uploaded = True
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except PWTimeout:
            pass
        time.sleep(0.5)
    recipient_filled = False
    if to:
        for sel in ["input[placeholder*='宛先']", "input[placeholder*='recipient']", "select"]:
            el = page.query_selector(sel)
            if el:
                try:
                    el.fill(to); recipient_filled = True; break
                except Exception:
                    try:
                        el.select_option(label=to); recipient_filled = True; break
                    except Exception:
                        pass
    html_path, png_path = maybe_dump(ctx, page, "send")
    emit(ctx, {"ok": True, "file": file, "to": to or None, "uploaded": uploaded,
               "recipient_filled": recipient_filled, "dump_html": html_path, "dump_png": png_path})
    close(ctx.obj, pw, br, ctxb, page)


# ---------- materials-upload ----------
@cli.command("materials-upload")
@click.argument("files", nargs=-1, type=click.Path(exists=True))
@click.option("--path", default="", help="Target folder path in material box (e.g. 'マイフォルダ/同期用').")
@click.option("--folder-url", default="", help="Direct folder URL (skips path navigation, faster).")
@click.option("--url", default="https://loilonote.app/_/material-box", help="Material box URL.")
@click.pass_context
def materials_upload(ctx, files, path, folder_url, url):
    """Upload files to material box (e.g. personal material box)."""
    if not files:
        fail(ctx, "no files specified")
    if not browser.has_state():
        fail(ctx, "no session; run login first", 2)

    file_paths = [str(Path(f).resolve()) for f in files]
    pw, br, ctxb, page = browser.new_page(headless=not ctx.obj["headed"], slow_mo=ctx.obj["slow"], block_resources=ctx.obj.get("block_resources", True))
    try:
        if folder_url:
            goto(page, folder_url, wait=10000, timeout=ctx.obj["timeout"], wait_selector=selectors.MATERIAL_ITEM)
        else:
            goto(page, url, wait=10000, timeout=ctx.obj["timeout"], wait_selector=selectors.MATERIAL_ITEM)

            # Navigate to target path (same behavior as `materials --path`)
            if path:
                for part in path.split("/"):
                    part = part.strip()
                    if not part:
                        continue
                    time.sleep(0.3)
                    found = False
                    for e in page.query_selector_all(selectors.MATERIAL_ITEM):
                        try:
                            label = e.get_attribute("aria-label") or e.inner_text()
                            if part in label and label.startswith("フォルダ"):
                                e.click()
                                found = True
                                time.sleep(0.5)
                                try:
                                    page.wait_for_load_state("networkidle", timeout=3000)
                                except PWTimeout:
                                    pass
                                break
                        except Exception:
                            pass
                    if not found:
                        emit(ctx, {"ok": False, "error": f"folder not found: {part}", "url": page.url, "path": path})
                        close(ctx.obj, pw, br, ctxb, page)
                        sys.exit(1)

        # Upload flow discovered in live UI:
        #   1. Open the "more" (その他) menu (button with aria-haspopup="menu" / more_circle icon)
        #   2. Click the "アップロード" menu item (reveals a "ファイルを選択" button wrapping a file input)
        #   3. Click that "ファイルを選択" button and use the native file chooser
        uploaded = False
        upload_method = None

        # Step 1: open more menu
        more_btn = None
        for b in page.query_selector_all("[role='button']"):
            try:
                if b.get_attribute("aria-haspopup") == "menu":
                    more_btn = b
                    break
            except Exception:
                pass
        if more_btn is None:
            # fallback: find button whose icon has aria-label containing その他
            for b in page.query_selector_all("[role='button']"):
                try:
                    html = b.evaluate("el => el.outerHTML")
                    if "more_circle" in html:
                        more_btn = b
                        break
                except Exception:
                    pass

        if more_btn is not None:
            try:
                more_btn.click()
                time.sleep(0.3)
            except Exception as e:
                logger.warning("more button click failed: %s", e)

        # Step 2: click "アップロード" menu item
        upload_menu_item = None
        for e in page.query_selector_all("[role='menuitem']"):
            try:
                if "アップロード" in (e.inner_text() or ""):
                    upload_menu_item = e
                    break
            except Exception:
                pass
        if upload_menu_item is not None:
            try:
                upload_menu_item.click()
                time.sleep(0.5)
            except Exception as e:
                logger.warning("upload menu item click failed: %s", e)

        # Step 3: find "ファイルを選択" button (wraps hidden file input) and use file chooser
        file_select_btn = page.query_selector("div.uiPopoverItem:has(input[type='file'])")
        if file_select_btn is None:
            # fallback: any element containing a file input
            for container in page.query_selector_all(":has(> input[type='file'])"):
                file_select_btn = container
                break

        if file_select_btn is not None:
            try:
                with page.expect_file_chooser(timeout=10000) as fc_info:
                    file_select_btn.click()
                fc = fc_info.value
                fc.set_files(file_paths)
                uploaded = True
                upload_method = "file-chooser:uiPopoverItem"
            except PWTimeout:
                # Maybe clicking revealed a file input directly
                time.sleep(1)
                fi = page.query_selector("input[type='file']")
                if fi:
                    try:
                        fi.set_input_files(file_paths)
                        uploaded = True
                        upload_method = "file-input-after-upload-click"
                    except Exception as e:
                        logger.warning("file input set failed: %s", e)
            except Exception as e:
                logger.warning("file chooser error: %s", e)

        # Final fallback: try any visible/hidden file input
        if not uploaded:
            fi = page.query_selector("input[type='file']")
            if fi:
                try:
                    fi.set_input_files(file_paths)
                    uploaded = True
                    upload_method = "file-input-fallback"
                except Exception as e:
                    logger.warning("fallback file input failed: %s", e)

        if uploaded:
            # Give UI time to process uploads
            try:
                page.wait_for_load_state("networkidle", timeout=3000)
            except PWTimeout:
                pass
            time.sleep(0.5)

        html_path, png_path = maybe_dump(ctx, page, "materials_upload")
        result = {
            "ok": bool(uploaded),
            "files": file_paths,
            "count": len(file_paths),
            "path": path or None,
            "url": page.url,
            "uploaded": uploaded,
            "method": upload_method,
            "dump_html": html_path,
            "dump_png": png_path,
        }
        if not uploaded:
            result["error"] = "upload control not found; check dump screenshot/html"
        emit(ctx, result)
    finally:
        close(ctx.obj, pw, br, ctxb, page)

    if not uploaded:
        sys.exit(1)


if __name__ == "__main__":
    cli()