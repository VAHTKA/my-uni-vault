"""
My Uni Vault - multi-user student file vault (Flask + Supabase Storage).

Required environment variables:
    SECRET_KEY           - Flask session signing key
    GOOGLE_CLIENT_ID     - Google OAuth client ID (Google Cloud console)
    GOOGLE_CLIENT_SECRET - Google OAuth client secret
    SUPABASE_URL         - Supabase project URL
    SUPABASE_KEY         - Supabase API key (use the secret key, server-side only)
    SUPABASE_BUCKET      - Supabase Storage bucket name

Optional:
    USER_QUOTA_MB    - storage allowed per user, in MB (default 100)
    TOTAL_STORAGE_MB - uploads stop once the whole bucket reaches this, in MB
                       (default 950, just under Supabase's free 1 GB)
    OWNER_EMAIL      - Gmail address that inherits the old single-user files and
                       timetable the first time it signs in; also the admin
    ADMIN_EMAILS     - comma-separated admin Gmail addresses (default OWNER_EMAIL)

Each user's data lives in the bucket under users/<google-id>/:
    their files and folders, plus .vault/settings.json, .vault/timetable.json
    and .vault/profile.json (name, email, sign-in dates, for the admin page)
"""

import io
import os
import re
import json
import time
import uuid
import functools
import zlib
import threading
import urllib.parse
import requests
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from authlib.integrations.flask_client import OAuth
from flask import (Flask, session, request, redirect, url_for, render_template,
                   flash, send_file, abort, g, send_from_directory, jsonify)
from supabase import create_client
from storage3.exceptions import StorageApiError
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Milesian is a licensed font, so it isn't in the repo. Drop its .woff2 files
# into static/fonts/ (see FONT_FILES) and the site uses it; otherwise it falls
# back to Figtree from Google Fonts.
FONT_DIR = os.path.join(BASE_DIR, "static", "fonts")
FONT_FILES = {400: "Milesian-Regular.woff2", 500: "Milesian-Medium.woff2",
              600: "Milesian-SemiBold.woff2", 700: "Milesian-Bold.woff2"}
MILESIAN_FACES = [(w, f) for w, f in FONT_FILES.items() if os.path.exists(os.path.join(FONT_DIR, f))]

MAX_UPLOAD_MB = 50  # Supabase's free plan rejects single files over 50 MB anyway
USER_QUOTA_BYTES = int(float(os.environ.get("USER_QUOTA_MB", "100")) * 1024 * 1024)
TOTAL_STORAGE_BYTES = int(float(os.environ.get("TOTAL_STORAGE_MB", "950")) * 1024 * 1024)
OWNER_EMAIL = os.environ.get("OWNER_EMAIL", "").strip().lower()
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", OWNER_EMAIL).split(",") if e.strip()}
# Accounts that also get the private "Personal" timetable next to the university one.
PERSONAL_EMAILS = {e.strip().lower() for e in os.environ.get("PERSONAL_EMAILS", "").split(",") if e.strip()}

app = Flask(__name__)
app.secret_key = os.environ["SECRET_KEY"]
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Signed in for 4 days since the last visit; each visit extends it.
    PERMANENT_SESSION_LIFETIME=timedelta(days=4),
    MAX_CONTENT_LENGTH=MAX_UPLOAD_MB * 1024 * 1024,
    SEND_FILE_MAX_AGE_DEFAULT=60 * 60 * 24 * 7,  # static files are cached for a week
)
# Behind a host's HTTPS proxy (Render etc.), build https:// callback URLs.
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)

oauth = OAuth(app)
oauth.register(
    name="google",
    client_id=os.environ["GOOGLE_CLIENT_ID"],
    client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)

supabase = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
BUCKET = os.environ["SUPABASE_BUCKET"]

# Supabase has no real folders; a folder exists while it holds at least one
# object, so empty folders get this placeholder (same name the dashboard uses).
PLACEHOLDER = ".emptyFolderPlaceholder"

USERS_DIR = "users"
# Per-user app data lives in a hidden folder inside each user's root.
# secure_filename() strips leading dots, so users can't create or upload over it.
DATA_DIR = ".vault"
SETTINGS_PATH = f"{DATA_DIR}/settings.json"
TIMETABLE_PATH = f"{DATA_DIR}/timetable.json"
PERSONAL_PATH = f"{DATA_DIR}/personal.json"
EBWISE_PATH = f"{DATA_DIR}/ebwise.json"          # notifications copied from eBwise
EBWISE_SEEN_PATH = f"{DATA_DIR}/ebwise_seen.json"  # which of them were opened already
PORTAL_PATH = f"{DATA_DIR}/portal.json"  # results and fees copied from the university portal
ATTENDANCE_PATH = f"{DATA_DIR}/attendance.json"  # per-class attendance % copied from the university portal
PROFILE_PATH = f"{DATA_DIR}/profile.json"
REMINDERS_PATH = f"{DATA_DIR}/reminders.json"
USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Listing the whole bucket is slow, so its total size is cached briefly per
# worker and nudged up after each upload.
TOTAL_USAGE_TTL = 60
_total_usage = {"bytes": None, "at": 0.0}

# Online status for the admin page: open pages ping every 2 minutes, and a
# user counts as online if they were active in the last 5 and haven't logged out.
ONLINE_WINDOW_SECONDS = 5 * 60
ACTIVITY_WRITE_SECONDS = 60

THEMES = ("system", "light", "dark")
UTC_OFFSETS = [-12, -11, -10, -9, -8, -7, -6, -5, -4, -3, -2, -1, 0, 1, 2, 3,
               3.5, 4, 4.5, 5, 5.5, 5.75, 6, 6.5, 7, 8, 9, 9.5, 10, 11, 12, 13, 14]

FILE_KINDS = {
    "pdf": "pdf",
    "doc": "doc", "docx": "doc", "txt": "doc", "md": "doc", "rtf": "doc", "odt": "doc",
    "xls": "sheet", "xlsx": "sheet", "csv": "sheet", "ods": "sheet",
    "ppt": "slides", "pptx": "slides", "odp": "slides",
    "png": "image", "jpg": "image", "jpeg": "image", "gif": "image", "webp": "image", "svg": "image",
    "zip": "archive", "rar": "archive", "7z": "archive", "tar": "archive", "gz": "archive",
    "py": "code", "js": "code", "html": "code", "css": "code", "java": "code", "c": "code",
    "cpp": "code", "ipynb": "code", "json": "code", "sql": "code",
    "mp3": "media", "wav": "media", "mp4": "media", "mov": "media", "mkv": "media",
}

# How each extension is shown on the preview page; anything else gets a
# "no preview" panel with a download button.
PREVIEW_MODES = {
    **dict.fromkeys(["png", "jpg", "jpeg", "gif", "webp", "svg", "bmp", "avif"], "image"),
    "pdf": "pdf",
    "docx": "docx",
    **dict.fromkeys(["xlsx", "xls"], "sheet"),
    # Slides and older / other office formats can't be drawn reliably in the browser: Microsoft's free viewer shows them.
    **dict.fromkeys(["pptx", "ppt", "doc", "odt", "odp", "ods", "rtf"], "office"),
    **dict.fromkeys(["mp4", "webm", "mov", "m4v"], "video"),
    **dict.fromkeys(["mp3", "wav", "ogg", "m4a", "aac", "flac"], "audio"),
    **dict.fromkeys(["txt", "md", "csv", "tsv", "log", "json", "xml", "yml", "yaml", "ini",
                     "py", "js", "ts", "html", "css", "java", "c", "h", "cpp", "cs", "sql",
                     "sh", "bat", "ps1", "r", "m", "ipynb", "tex"], "text"),
}
TEXT_PREVIEW_LIMIT = 2 * 1024 * 1024
DOC_PREVIEW_LIMIT = 25 * 1024 * 1024  # Word / Excel files are opened in the browser itself
SIGNED_URL_SECONDS = 3600

ENTRY_TYPES = {
    "class": "Class",
    "assignment": "Assignment",
    "exam": "Exam / Quiz",
    "study": "Study",
    "event": "Event",
    "other": "Other",
}
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


# ---------- storage helpers ----------

def bucket():
    return supabase.storage.from_(BUCKET)


def current_user():
    return session.get("user")


def user_root(uid=None):
    return f"{USERS_DIR}/{uid or session['user']['id']}"


def full(path):
    """Turn a path relative to the signed-in user's vault into a bucket key."""
    root = user_root()
    return f"{root}/{path}" if path else root


def is_not_found(e):
    return isinstance(e, StorageApiError) and str(getattr(e, "status", "")) in ("400", "404")


# Every page needs the settings, timetable and folder list; each is a round trip
# to Supabase, so keep recent copies in memory. Saves update the cache straight
# away; other server instances catch up within CACHE_TTL seconds.
CACHE_TTL = 30
_json_cache = {}   # bucket key -> (time, parsed JSON or _MISSING)
_list_cache = {}   # bucket prefix -> (time, raw listing)
_MISSING = object()


def _fresh(entry):
    return entry is not None and time.time() - entry[0] < CACHE_TTL


def load_json(key, default):
    """Read a JSON object from the bucket; `default` only if it doesn't exist yet.

    Any other error is raised, so a failed read is never mistaken for "empty"
    and then saved over the real data.
    """
    hit = _json_cache.get(key)
    if _fresh(hit):
        return default if hit[1] is _MISSING else json.loads(json.dumps(hit[1]))
    try:
        raw = bucket().download(key)
    except StorageApiError as e:
        if is_not_found(e):
            _json_cache[key] = (time.time(), _MISSING)
            return default
        raise
    data = json.loads(raw)
    _json_cache[key] = (time.time(), data)
    return json.loads(raw)


def save_json(key, obj):
    bucket().upload(key, json.dumps(obj, indent=2).encode(), {
        "content-type": "application/json",
        "upsert": "true",
    })
    _json_cache[key] = (time.time(), json.loads(json.dumps(obj)))


def list_cached(prefix):
    """bucket().list() for one folder, reused for a few seconds."""
    hit = _list_cache.get(prefix)
    if _fresh(hit):
        return hit[1]
    items = bucket().list(prefix, {"limit": 1000, "sortBy": {"column": "name", "order": "asc"}})
    _list_cache[prefix] = (time.time(), items)
    return items


def walk_raw(prefix):
    """Every object under a bucket prefix, recursively, keyed by full bucket path."""
    out = []
    for item in bucket().list(prefix, {"limit": 1000}):
        key = f"{prefix}/{item['name']}" if prefix else item["name"]
        if item.get("id") is None:
            out.extend(walk_raw(key))
        else:
            out.append({
                "key": key,
                "size": (item.get("metadata") or {}).get("size", 0),
                "created_at": item.get("created_at"),
                "placeholder": item["name"] == PLACEHOLDER,
            })
    return out


def walk(folder):
    """Every object under one of the user's folders, with vault-relative paths.

    Skips the hidden .vault data folder; includes folder placeholders.
    """
    cut = len(user_root()) + 1
    out = []
    for o in walk_raw(full(folder)):
        rel = o["key"][cut:]
        if rel.split("/", 1)[0] == DATA_DIR:
            continue
        out.append(dict(o, path=rel))
    return out


def usage_bytes():
    return sum(o["size"] for o in walk_raw(user_root()))


def bucket_usage_bytes(fresh=False):
    """Total size of everything in the bucket (all users), cached for a minute."""
    if fresh or _total_usage["bytes"] is None or time.time() - _total_usage["at"] > TOTAL_USAGE_TTL:
        _total_usage["bytes"] = sum(o["size"] for o in walk_raw(""))
        _total_usage["at"] = time.time()
    return _total_usage["bytes"]


def note_bucket_usage(delta):
    if _total_usage["bytes"] is not None:
        _total_usage["bytes"] = max(0, _total_usage["bytes"] + delta)


MAX_DEVICES = 12


def parse_device(ua, touch=False, installed=False):
    """Turn a User-Agent into a short device label and kind (phone/tablet/desktop)."""
    ua = ua or ""
    if "iPhone" in ua:
        name, kind = "iPhone", "phone"
    elif "iPad" in ua or ("Macintosh" in ua and touch):  # iPadOS asks for the desktop site
        name, kind = "iPad", "tablet"
    elif "Android" in ua:
        name, kind = ("Android phone", "phone") if "Mobile" in ua else ("Android tablet", "tablet")
    elif "CrOS" in ua:
        name, kind = "Chromebook", "desktop"
    elif "Windows" in ua:
        name, kind = "Windows PC", "desktop"
    elif "Macintosh" in ua:
        name, kind = "Mac", "desktop"
    elif "Linux" in ua:
        name, kind = "Linux PC", "desktop"
    else:
        name, kind = "Unknown device", "desktop"
    for token, browser in (("Edg", "Edge"), ("OPR", "Opera"), ("CriOS", "Chrome"), ("FxiOS", "Firefox"),
                           ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("Safari", "Safari")):
        if token in ua:
            break
    else:
        browser = "Browser"
    return {"label": f"{name} · {browser}" + (" (installed app)" if installed else ""), "kind": kind}


def stamp_device(devices):
    """Record this request's device in a profile's device list (newest {MAX_DEVICES} kept)."""
    did = getattr(g, "device_id", None)
    if not did:
        return devices or {}
    devices = dict(devices or {})
    now = utc_now_iso()
    info = parse_device(request.headers.get("User-Agent"), request.cookies.get("uv_touch") == "1",
                        request.cookies.get("uv_pwa") == "1")
    old = devices.get(did, {})
    devices[did] = dict(info, screen=(request.cookies.get("uv_screen") or "")[:20],
                        first_seen=old.get("first_seen") or now, last_seen=now)
    if len(devices) > MAX_DEVICES:
        keep = sorted(devices, key=lambda k: devices[k]["last_seen"], reverse=True)[:MAX_DEVICES]
        devices = {k: devices[k] for k in keep}
    return devices


def save_profile(info):
    """Record who owns a vault, for the admin page; keeps the first sign-in date."""
    key = f"{user_root(info['sub'])}/{PROFILE_PATH}"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        profile = load_json(key, {})
    except Exception:
        profile = {}
    profile.update({
        "email": info["email"],
        "name": info.get("name") or "",
        "picture": info.get("picture", ""),
        "first_seen": profile.get("first_seen") or now,
        "last_seen": now,
        "last_active": now,
        "signed_out": "",
        "devices": stamp_device(profile.get("devices")),
    })
    save_json(key, profile)


def update_profile(**fields):
    """Merge fields into the signed-in user's profile (best effort)."""
    key = full(PROFILE_PATH)
    try:
        profile = load_json(key, {})
        profile.update(fields)
        profile["devices"] = stamp_device(profile.get("devices"))
        save_json(key, profile)
    except Exception:
        pass


def utc_now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def record_activity():
    """Note that the user is active, writing at most once a minute per browser."""
    now = time.time()
    if now - session.get("last_ping", 0) < ACTIVITY_WRITE_SECONDS:
        return
    session["last_ping"] = now
    # Runs after the response is on its way, so no page waits on it.
    key = full(PROFILE_PATH)
    did = getattr(g, "device_id", None)
    info = parse_device(request.headers.get("User-Agent"), request.cookies.get("uv_touch") == "1",
                        request.cookies.get("uv_pwa") == "1")
    screen = (request.cookies.get("uv_screen") or "")[:20]
    threading.Thread(target=_write_activity, args=(key, did, info, screen), daemon=True).start()


def _write_activity(key, did, info, screen):
    try:
        profile = load_json(key, {})
        now = utc_now_iso()
        devices = dict(profile.get("devices") or {})
        if did:
            old = devices.get(did, {})
            devices[did] = dict(info, screen=screen, first_seen=old.get("first_seen") or now, last_seen=now)
            if len(devices) > MAX_DEVICES:
                keep = sorted(devices, key=lambda k: devices[k]["last_seen"], reverse=True)[:MAX_DEVICES]
                devices = {k: devices[k] for k in keep}
        profile.update(last_active=now, signed_out="", devices=devices)
        save_json(key, profile)
    except Exception:
        pass


def parse_iso(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def time_ago(dt):
    seconds = int((datetime.now(timezone.utc) - dt).total_seconds())
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 86400:
        return f"{seconds // 3600} h ago"
    days = seconds // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def online_status(profile):
    """('online' | 'offline', label) from a profile's activity timestamps."""
    active = parse_iso(profile.get("last_active"))
    signed_out = parse_iso(profile.get("signed_out"))
    if not active:
        return "offline", "No activity recorded yet"
    if signed_out and signed_out >= active:
        return "offline", f"Signed out {time_ago(signed_out)}"
    if (datetime.now(timezone.utc) - active).total_seconds() <= ONLINE_WINDOW_SECONDS:
        return "online", "Online now"
    return "offline", f"Last active {time_ago(active)}"


def folder_paths(objects):
    """Every folder path implied by a list of objects from walk()."""
    paths = set()
    for o in objects:
        parts = o["path"].split("/")[:-1]
        paths.update("/".join(parts[:i]) for i in range(1, len(parts) + 1))
    return paths


def signed_url(path):
    res = bucket().create_signed_url(full(path), SIGNED_URL_SECONDS)
    return res.get("signedUrl") or res.get("signedURL")


def list_folder(folder):
    """Return (folders, files) directly inside one of the user's folders."""
    offset = load_settings()["utc_offset"]
    items = list_cached(full(folder))
    folders, files = [], []
    for item in items:
        name = item["name"]
        if name.startswith("."):  # placeholder and the hidden .vault data folder
            continue
        path = join(folder, name)
        if item.get("id") is None:
            folders.append({"name": name, "path": path})
        else:
            meta = item.get("metadata") or {}
            files.append({
                "name": name,
                "path": path,
                "kind": file_kind(name),
                "bytes": meta.get("size", 0),
                "size": human_size(meta.get("size", 0)),
                "uploaded": local_time(item.get("created_at"), offset),
            })
    return folders, files


def remove_keys(keys):
    for i in range(0, len(keys), 100):
        bucket().remove(keys[i:i + 100])
    _json_cache.clear()
    _list_cache.clear()
    _total_usage["at"] = 0.0  # recount the bucket next time it's needed


def migrate_legacy_data(uid, source=""):
    """Move the old single-user data (everything outside users/) into uid's vault.

    Returns (moved count, list of paths that could not be moved).
    """
    keys = []
    for item in bucket().list(source, {"limit": 1000}):
        if not source and item["name"] == USERS_DIR:
            continue
        key = f"{source}/{item['name']}" if source else item["name"]
        if item.get("id") is None:
            keys.extend(o["key"] for o in walk_raw(key))
        else:
            keys.append(key)

    dest = user_root(uid)
    moved, failed = 0, []
    for key in keys:
        rel = key[len(source) + 1:] if source else key
        try:
            bucket().move(key, f"{dest}/{rel}")
            moved += 1
        except Exception:
            failed.append(rel)

    # The single-user version kept preferences in a local settings.json.
    legacy_settings = os.path.join(BASE_DIR, "settings.json")
    if not source and os.path.exists(legacy_settings):
        try:
            if load_json(f"{dest}/{SETTINGS_PATH}", None) is None:
                with open(legacy_settings, encoding="utf-8") as f:
                    save_json(f"{dest}/{SETTINGS_PATH}", json.load(f))
            os.replace(legacy_settings, legacy_settings + ".migrated")
        except Exception:
            pass
    return moved, failed


# ---------- settings ----------

def load_settings():
    """The signed-in user's preferences, read once per request."""
    if "settings" not in g:
        user = current_user()
        settings = {"display_name": user["name"] if user else "", "utc_offset": 8, "theme": "system"}
        if user:
            try:
                settings.update(load_json(full(SETTINGS_PATH), {}))
            except Exception:
                pass
        g.settings = settings
    return g.settings


def save_settings(settings):
    save_json(full(SETTINGS_PATH), settings)
    g.settings = settings


# ---------- formatting helpers ----------

def clean_path(path):
    """Normalise a folder path: no empty parts, no '.' or '..'."""
    parts = [p.strip() for p in (path or "").split("/")]
    return "/".join(p for p in parts if p and p not in (".", ".."))


def join(folder, name):
    return f"{folder}/{name}" if folder else name


def parent_of(path):
    return path.rsplit("/", 1)[0] if "/" in path else ""


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def format_offset(offset):
    sign = "+" if offset >= 0 else "-"
    hours, minutes = divmod(round(abs(offset) * 60), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def local_time(iso, offset):
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:16]
    return dt.astimezone(timezone(timedelta(hours=offset))).strftime("%d %b %Y, %H:%M")


def extension(name):
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def file_kind(name):
    return FILE_KINDS.get(extension(name), "file")


def breadcrumbs(path):
    crumbs, acc = [], ""
    for part in path.split("/") if path else []:
        acc = join(acc, part)
        crumbs.append({"name": part, "path": acc})
    return crumbs


# ---------- timetable helpers ----------

def can_personal():
    user = current_user()
    return bool(user) and user["email"].lower() in PERSONAL_EMAILS


def tt_kind():
    """Which timetable a request is about: "" (university) or "personal" (only for PERSONAL_EMAILS)."""
    if request.values.get("tt") != "personal":
        return ""
    if not can_personal():
        abort(404)
    return "personal"


def _routine(days, start, end, title, kind="class", note=""):
    return [{"days": days, "start": start, "end": end, "title": title, "type": kind, "note": note}]


def default_personal_entries():
    """The starting personal week: routine, fitness, coding and study blocks.

    Lectures are not written here: the personal view shows "Uni" at every class
    time of the university timetable automatically, so the two stay separate.
    """
    ALL, WK, WE = range(7), range(5), (5, 6)
    r = []
    r += _routine(ALL, "06:00", "06:30", "Quran", note="Wake up at 6:00 AM")
    r += _routine(ALL, "06:30", "07:15", "Book reading", note="Personal book")
    r += _routine(ALL, "19:00", "19:30", "Get ready for gym")
    r += _routine(ALL, "19:30", "21:00", "Gym", note="Gym only. 16:8 fast starts at 8 PM")
    r += _routine(ALL, "23:00", "", "Sleep", note="Lights out")
    # meals: eating window 12 PM - 8 PM, second meal before gym
    r += _routine((0, 1, 3, 4), "12:00", "12:30", "Meal 1", note="Breaks the fast (8 PM to 12 PM)")
    r += _routine((2,), "13:00", "13:30", "Meal 1", note="Between your classes. Breaks the fast")
    r += _routine(WE, "12:15", "12:45", "Meal 1", note="Breaks the fast")
    r += _routine((0, 1, 4) + WE, "18:00", "18:30", "Meal 2", note="Before gym")
    r += _routine((2, 3), "18:30", "19:00", "Meal 2", note="After class, before gym")
    # weekdays
    r += _routine((0, 1), "07:15", "09:00", "Uni study", "study", "Revision and lecture preparation")
    r += _routine((0, 1), "09:00", "09:45", "Get ready & travel")
    r += _routine((2,), "07:15", "10:30", "Uni study", "study", "Revision and lecture preparation")
    r += _routine((2,), "10:45", "11:45", "Get ready & travel")
    r += _routine((3,), "07:15", "08:00", "Get ready & travel")
    r += _routine((3,), "10:30", "12:00", "Uni study", "study", "Revision and coursework")
    r += _routine((4,), "07:30", "12:00", "Uni catch-up", "study", "Assignments, revision, concepts")
    r += _routine((4,), "14:00", "16:00", "Uni study", "study", "Assignments and revision")
    r += _routine((0, 1, 4) + WE, "16:30", "17:00", "Light exercise", note="Stretching or a short walk")
    r += _routine((0, 1, 4), "17:00", "18:00", "Uni study", "study", "Revision before dinner")
    r += _routine(WK, "21:15", "22:45", "Vibe coding", "study", "Build projects, learn new tech, try AI tools")
    r += _routine(WK, "22:45", "23:00", "Wind down", note="Shower and prepare for tomorrow")
    # weekend
    r += _routine(WE, "07:15", "07:30", "Prepare for walk")
    r += _routine(WE, "07:30", "09:00", "Morning walk", note="Outdoors")
    r += _routine(WE, "09:00", "09:15", "Freshen up")
    r += _routine(WE, "09:15", "12:15", "Vibe coding", "study", "3 protected hours: build, debug, learn frameworks")
    r += _routine(WE, "14:00", "16:00", "Uni work", "study", "Assignments, revision, lecture preparation")
    r += _routine(WE, "21:15", "22:45", "Relax", note="Shower and prepare for the next day")
    monday = date(2026, 11, 2)
    out = []
    for item in r:
        for d in item["days"]:
            out.append({"id": uuid.uuid4().hex, "date": (monday + timedelta(days=d)).isoformat(),
                        "start": item["start"], "end": item["end"], "title": item["title"],
                        "type": item["type"], "note": item["note"], "repeat": "weekly", "until": "", "skip": []})
    return out


def load_timetable(kind=""):
    """The user's timetable entries; empty if none saved yet (the personal one starts filled in)."""
    if kind == "personal":
        data = load_json(full(PERSONAL_PATH), None)
        if data is None:
            entries = default_personal_entries()
            save_json(full(PERSONAL_PATH), {"entries": entries})
            return entries
        return data.get("entries", [])
    return load_json(full(TIMETABLE_PATH), {"entries": []}).get("entries", [])


def save_timetable(entries, kind=""):
    entries.sort(key=lambda e: (e["date"], e["start"] or "99:99", e["title"].lower()))
    save_json(full(PERSONAL_PATH if kind == "personal" else TIMETABLE_PATH), {"entries": entries})


def personal_color(title):
    """Colour index (0-7) for a personal block, by what it is."""
    t = title.lower()
    for word, idx in (("quran", 0), ("book", 2), ("gym", 4), ("vibe", 1), ("uni", 3), ("meal", 6),
                      ("walk", 7), ("exercise", 7)):
        if word in t:
            return idx
    return 5


def load_reminders():
    """The user's reminders: {id, date, text, note, done}; empty if none saved yet."""
    return load_json(full(REMINDERS_PATH), {"reminders": []}).get("reminders", [])


def save_reminders(items):
    items.sort(key=lambda r: (r["date"], r["text"].lower()))
    save_json(full(REMINDERS_PATH), {"reminders": items})


def reminder_groups(items, today):
    """Reminders grouped by date, soonest first, with overdue/today flags for display."""
    groups = {}
    for r in items:
        d = parse_date(r["date"])
        if d is None:
            continue
        g = groups.setdefault(r["date"], {
            "date": r["date"], "label": f"{d:%A, %d %b %Y}", "is_today": d == today,
            "overdue": d < today, "items": []})
        g["items"].append(r)
    for g in groups.values():
        g["overdue"] = g["overdue"] and any(not r["done"] for r in g["items"])
    return [groups[k] for k in sorted(groups)]


def today_local():
    offset = load_settings()["utc_offset"]
    return datetime.now(timezone(timedelta(hours=offset))).date()


def week_start(d):
    return d - timedelta(days=d.weekday())


def parse_date(value):
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


def occurs_on(entry, d):
    """Whether an entry happens on date d; weekly entries repeat from their first date."""
    first = date.fromisoformat(entry["date"])
    if entry.get("repeat") != "weekly":
        return d == first
    if d < first or (d - first).days % 7:
        return False
    until = parse_date(entry.get("until"))
    if until and d > until:
        return False
    return d.isoformat() not in entry.get("skip", [])


def entries_on(entries, d):
    """The occurrences on date d, earliest first; each carries its date as 'on'."""
    out = [dict(e, on=d.isoformat()) for e in entries if occurs_on(e, d)]
    out.sort(key=lambda e: (e["start"] or "99:99", e["title"].lower()))
    return out


def upcoming(entries, today, days=7):
    """Assignments and exams from today through the next `days` days."""
    out = []
    for i in range(days + 1):
        d = today + timedelta(days=i)
        for e in entries_on(entries, d):
            if e["type"] in ("assignment", "exam"):
                when = "Today" if i == 0 else "Tomorrow" if i == 1 else f"in {i} days"
                out.append(dict(e, when=when, day_label=d.strftime("%a %d %b"), days_left=i))
    return out


def entry_from_form(form):
    """Validate a timetable form. Returns (fields, None) or (None, error message)."""
    d = parse_date(form.get("date"))
    title = form.get("title", "").strip()[:100]
    start = form.get("start", "").strip()
    end = form.get("end", "").strip()
    kind = form.get("type", "other")
    note = form.get("note", "").strip()[:300]
    repeat = form.get("repeat") == "weekly"
    until_raw = form.get("until", "").strip() if repeat else ""
    until = parse_date(until_raw)

    if not d or not title:
        return None, "Give the entry a title and a day."
    if (start and not TIME_RE.match(start)) or (end and not TIME_RE.match(end)):
        return None, "Times must look like 09:00."
    if end and not start:
        return None, "Add a start time before an end time."
    if start and end and end <= start:
        return None, "The end time must be after the start time."
    if until_raw and not until:
        return None, "The repeat end date isn't a valid date."
    if until and until < d:
        return None, "The repeat end date must be on or after the first day."

    return {
        "date": d.isoformat(),
        "start": start,
        "end": end,
        "title": title,
        "type": kind if kind in ENTRY_TYPES else "other",
        "note": note,
        "repeat": "weekly" if repeat else "",
        "until": until.isoformat() if until else "",
    }, None


# ---------- app wiring ----------

def login_required(view):
    """Redirect to /login unless a Google account is signed in."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def is_admin():
    user = current_user()
    return bool(user) and user["email"].lower() in ADMIN_EMAILS


def admin_required(view):
    """Admin pages answer 404 to everyone else, so they aren't discoverable."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login"))
        if not is_admin():
            abort(404)
        return view(*args, **kwargs)
    return wrapped


@app.template_filter("nice_date")
def nice_date(value):
    d = parse_date(value)
    return d.strftime("%d %b %Y") if d else value


@app.template_filter("time12")
def time12(value):
    """'14:00' -> '2:00 PM'; empty stays empty."""
    if not value or not TIME_RE.match(value):
        return value or ""
    h, m = int(value[:2]), value[3:]
    return f"{h % 12 or 12}:{m} {'AM' if h < 12 else 'PM'}"


@app.before_request
def drop_stale_listings():
    if request.method == "POST" and request.endpoint not in ("ping", "set_theme"):
        _list_cache.clear()


_pool = ThreadPoolExecutor(max_workers=4)


def prefetch_page_data():
    """Warm the cache for the settings, timetable and folder list at the same time."""
    if not current_user() or request.endpoint in ("login", "privacy", "static"):
        return
    uid = session["user"]["id"]
    root = user_root(uid)
    jobs = []
    for path in (SETTINGS_PATH, TIMETABLE_PATH):
        if not _fresh(_json_cache.get(f"{root}/{path}")):
            jobs.append(_pool.submit(lambda k=f"{root}/{path}": load_json(k, None)))
    if not _fresh(_list_cache.get(root)):
        jobs.append(_pool.submit(list_cached, root))
    for j in jobs:
        try:
            j.result()
        except Exception:
            pass


@app.context_processor
def inject_globals():
    prefetch_page_data()
    ctx = {"settings": load_settings(), "user": current_user(), "is_admin": is_admin(), "can_personal": can_personal(), "ebwise_unseen": 0,
           "milesian_faces": MILESIAN_FACES}
    if current_user() and request.endpoint not in ("login", "privacy", "static"):
        try:
            ctx["sidebar_folders"] = list_folder("")[0]
        except Exception:
            ctx["sidebar_folders"] = []
        ctx["sidebar_subjects"] = load_subjects()
        if can_personal():
            try:
                ctx["ebwise_unseen"] = ebwise_counts(*ebwise_state())[2]
            except Exception:
                pass
    return ctx


_asset_versions = {}


@app.url_defaults
def version_static_urls(endpoint, values):
    """Add ?v=<hash> to static URLs: they can be cached for a week, yet a changed file is fetched at once."""
    name = values.get("filename")
    if endpoint != "static" or not name:
        return
    if name not in _asset_versions:
        try:
            with open(os.path.join(app.static_folder, name), "rb") as f:
                _asset_versions[name] = format(zlib.crc32(f.read()), "x")
        except OSError:
            _asset_versions[name] = ""
    if _asset_versions[name]:
        values["v"] = _asset_versions[name]


@app.before_request
def identify_device():
    g.device_id = request.cookies.get("uv_did") or uuid.uuid4().hex[:16]
    g.new_device_id = "uv_did" not in request.cookies


@app.after_request
def remember_device(res):
    if getattr(g, "new_device_id", False) and request.endpoint != "static":
        res.set_cookie("uv_did", g.device_id, max_age=60 * 60 * 24 * 365, httponly=True,
                       samesite="Lax", secure=request.is_secure)
    return res


@app.before_request
def use_canonical_host():
    # Vercel also serves every deployment on its own long URL; Google only
    # accepts the one registered redirect address, so send visitors to it.
    host = os.environ.get("CANONICAL_HOST")
    if host and request.host != host and request.endpoint != "static":
        return redirect(f"https://{host}{request.full_path.rstrip('?')}", code=301)


@app.before_request
def track_activity():
    if current_user() and request.endpoint not in (None, "static", "logout", "ping", "service_worker"):
        record_activity()


@app.route("/sw.js")
def service_worker():
    # Served from the root so the worker's scope covers the whole site.
    res = send_from_directory(app.static_folder, "sw.js", mimetype="text/javascript")
    res.headers["Cache-Control"] = "no-cache"
    return res


@app.route("/ping", methods=["POST"])
def ping():
    if current_user():
        record_activity()
    return "", 204


@app.errorhandler(413)
def upload_too_large(e):
    flash(f"That upload is too big. The limit is {MAX_UPLOAD_MB} MB at a time.", "error")
    return redirect(url_for("files"))


# ---------- auth ----------

@app.route("/login")
def login():
    if current_user():
        return redirect(url_for("files"))
    return render_template("login.html")


@app.route("/login/google")
def login_google():
    redirect_uri = url_for("auth_callback", _external=True)
    return oauth.google.authorize_redirect(redirect_uri, prompt="select_account")


@app.route("/auth/callback")
def auth_callback():
    try:
        token = oauth.google.authorize_access_token()
    except Exception:
        flash("Google sign-in was cancelled or failed. Please try again.", "error")
        return redirect(url_for("login"))

    info = token.get("userinfo") or {}
    if not info.get("sub") or not info.get("email") or not info.get("email_verified"):
        flash("Your Google account needs a verified email address.", "error")
        return redirect(url_for("login"))

    session.clear()
    session.permanent = True
    session["user"] = {
        "id": info["sub"],
        "email": info["email"],
        "name": info.get("name") or info["email"].split("@")[0],
        "picture": info.get("picture", ""),
    }
    try:
        save_profile(info)
    except Exception:
        pass  # only used by the admin page; never block sign-in over it

    if OWNER_EMAIL and info["email"].lower() == OWNER_EMAIL:
        try:
            moved, failed = migrate_legacy_data(info["sub"])
            if moved:
                flash(f"Moved {moved} of your earlier files into your account.", "success")
            if failed:
                flash(f"Could not move {len(failed)} earlier file(s): {', '.join(failed[:5])}", "error")
        except Exception as e:
            flash(f"Could not move your earlier files: {e}", "error")

    return redirect(url_for("files"))


@app.route("/privacy")
def privacy():
    return render_template("privacy.html", quota=human_size(USER_QUOTA_BYTES),
                           contact=OWNER_EMAIL, updated=date(2026, 10, 25))


@app.route("/logout")
def logout():
    if current_user():
        update_profile(signed_out=utc_now_iso())
    session.clear()
    return redirect(url_for("login"))


# ---------- files ----------

@app.route("/")
@login_required
def index():
    return redirect(url_for("files"))


@app.route("/files/", defaults={"folder": ""})
@app.route("/files/<path:folder>")
@login_required
def files(folder):
    folder = clean_path(folder)
    # The sidebar needs the vault's root listing too; fetch it in the background
    # so that round trip overlaps with this folder's own, instead of waiting for
    # one to finish before starting the other (that wait is what "opening a
    # chapter" felt like: two Supabase calls back to back).
    root_job = None
    if folder and not _fresh(_list_cache.get(user_root())):
        root_job = _pool.submit(list_cached, user_root())
    try:
        folders, file_list = list_folder(folder)
    except Exception as e:
        flash(f"Could not load this folder: {e}", "error")
        folders, file_list = [], []
    if root_job:
        try:
            root_job.result()
        except Exception:
            pass

    # The home page gets a greeting and today's timetable.
    home = None
    if not folder:
        offset = load_settings()["utc_offset"]
        now = datetime.now(timezone(timedelta(hours=offset)))
        greeting = "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 18 else "Good evening"
        try:
            entries = load_timetable()
            today, soon = entries_on(entries, now.date()), upcoming(entries, now.date())
        except Exception:
            today = soon = None
        home = {"greeting": greeting, "date": now.strftime("%A, %d %B"),
                "today": today, "upcoming": soon}

    subjects = load_subjects()
    by_folder = {x["folder"]: x for x in subjects}
    current = by_folder.get(folder.split("/", 1)[0]) if folder else None
    if not folder:
        folders = [f for f in folders if f["name"] not in by_folder]
    return render_template("files.html", folder=folder, crumbs=breadcrumbs(folder),
                           folders=folders, files=file_list, home=home,
                           entry_types=ENTRY_TYPES, subjects=subjects, current=current)


@app.route("/view/<path:path>")
@login_required
def preview(path):
    path = clean_path(path)
    folder, name = parent_of(path), path.rsplit("/", 1)[-1]
    try:
        info = next((f for f in list_folder(folder)[1] if f["name"] == name), None)
    except Exception:
        info = None
    if info is None:
        abort(404)

    mode = PREVIEW_MODES.get(extension(name), "none")
    src = text = None
    try:
        if mode == "text":
            if info["bytes"] > TEXT_PREVIEW_LIMIT:
                mode = "too_large"
            else:
                text = bucket().download(full(path)).decode("utf-8", errors="replace")
        elif mode in ("docx", "sheet", "office") and info["bytes"] > DOC_PREVIEW_LIMIT:
            mode = "too_large"
        elif mode != "none":
            # Media loads straight from Supabase via a short-lived link, which
            # gives the browser streaming/seeking for video and the PDF viewer.
            src = signed_url(path)
    except Exception as e:
        flash(f"Could not load preview: {e}", "error")
        mode = "none"

    return render_template("preview.html", file=info, mode=mode, src=src, text=text,
                           ext=extension(name), folder=folder, current_path=path,
                           crumbs=breadcrumbs(path))


@app.route("/upload", methods=["POST"])
@login_required
def upload():
    folder = clean_path(request.form.get("folder"))
    subject = request.form.get("subject", "")
    if subject:
        if subject not in {x["folder"] for x in load_subjects()}:
            abort(400)
        folder = subject

    # A folder upload arrives with relative paths ("Week1/notes/a.pdf"); keep the structure.
    incoming = []
    for f in request.files.getlist("file"):
        parts = [secure_filename(p) for p in (f.filename or "").replace("\\", "/").split("/")]
        parts = [p for p in parts if p]
        if parts:
            incoming.append(("/".join(parts), f))
    if not incoming:
        flash("No file selected.", "error")
        return redirect(url_for("files", folder=folder))

    try:
        used = usage_bytes()
        total = bucket_usage_bytes()
    except Exception as e:
        flash(f"Upload failed: {e}", "error")
        return redirect(url_for("files", folder=folder))

    uploaded, failed = 0, []
    for name, f in incoming:
        data = f.read()
        if total + len(data) > TOTAL_STORAGE_BYTES:
            failed.append(f"{name} (the site's shared storage is full right now, please try again later)")
            continue
        if used + len(data) > USER_QUOTA_BYTES:
            left = max(USER_QUOTA_BYTES - used, 0)
            failed.append(f"{name} (not enough space: {human_size(left)} left of {human_size(USER_QUOTA_BYTES)})")
            continue
        try:
            bucket().upload(full(join(folder, name)), data, {
                "content-type": f.mimetype or "application/octet-stream",
                "upsert": "true",
            })
            uploaded += 1
            used += len(data)
            total += len(data)
            note_bucket_usage(len(data))
        except Exception as e:
            failed.append(f"{name} ({e})")

    if uploaded:
        flash(f"Uploaded {uploaded} file{'s' if uploaded != 1 else ''}.", "success")
    for msg in failed:
        flash(f"Upload failed: {msg}", "error")
    return redirect(url_for("files", folder=folder))


def signed_upload_url(key):
    """A one-off address the browser can PUT a file to directly.

    Vercel refuses request bodies over about 4.5 MB, so files go from the
    browser straight to Supabase Storage; the server only approves them.
    """
    base = os.environ["SUPABASE_URL"].rstrip("/")
    secret = os.environ["SUPABASE_KEY"]
    res = requests.post(
        f"{base}/storage/v1/object/upload/sign/{BUCKET}/{urllib.parse.quote(key)}",
        headers={"apikey": secret, "Authorization": f"Bearer {secret}", "x-upsert": "true"}, timeout=15)
    res.raise_for_status()
    return f"{base}/storage/v1{res.json()['url']}"


@app.route("/upload/sign", methods=["POST"])
@login_required
def upload_sign():
    """Check quota for a batch of files and hand back an upload address for each."""
    data = request.get_json(silent=True) or {}
    folder = clean_path(data.get("folder"))
    subject = data.get("subject") or ""
    if subject:
        if subject not in {x["folder"] for x in load_subjects()}:
            abort(400)
        folder = subject
    try:
        used, total = usage_bytes(), bucket_usage_bytes()
    except Exception as e:
        return jsonify(error=f"Upload failed: {e}"), 502

    items, errors = [], []
    for i, f in enumerate((data.get("files") or [])[:500]):
        parts = [secure_filename(p) for p in str(f.get("name", "")).replace("\\", "/").split("/")]
        name = "/".join(p for p in parts if p)
        size = int(f.get("size") or 0)
        if not name:
            continue
        if size > MAX_UPLOAD_MB * 1024 * 1024:
            errors.append(f"{name} (over the {MAX_UPLOAD_MB} MB limit for one file)")
        elif total + size > TOTAL_STORAGE_BYTES:
            errors.append(f"{name} (the site's shared storage is full right now, please try again later)")
        elif used + size > USER_QUOTA_BYTES:
            left = max(USER_QUOTA_BYTES - used, 0)
            errors.append(f"{name} (not enough space: {human_size(left)} left of {human_size(USER_QUOTA_BYTES)})")
        else:
            try:
                items.append({"i": i, "name": name, "url": signed_upload_url(full(join(folder, name)))})
                used += size
                total += size
            except Exception as e:
                errors.append(f"{name} ({e})")
    return jsonify(items=items, errors=errors, folder=folder)


@app.route("/upload/done", methods=["POST"])
@login_required
def upload_done():
    """The browser finished sending files: refresh what the server remembers and report."""
    data = request.get_json(silent=True) or {}
    folder = clean_path(data.get("folder"))
    uploaded = int(data.get("uploaded") or 0)
    _list_cache.clear()
    _total_usage["at"] = 0.0  # recount the bucket next time it's needed
    if uploaded:
        flash(f"Uploaded {uploaded} file{'s' if uploaded != 1 else ''}.", "success")
    for msg in (data.get("failed") or [])[:10]:
        flash(f"Upload failed: {str(msg)[:200]}", "error")
    return jsonify(url=url_for("files", folder=folder))


@app.route("/folder", methods=["POST"])
@login_required
def new_folder():
    parent = clean_path(request.form.get("folder"))
    name = secure_filename(request.form.get("name", ""))
    if not name:
        flash("Enter a folder name (letters, numbers, - and _).", "error")
        return redirect(url_for("files", folder=parent))
    try:
        bucket().upload(full(join(join(parent, name), PLACEHOLDER)), b"",
                        {"content-type": "text/plain", "upsert": "true"})
        flash(f"Created folder {name}.", "success")
    except Exception as e:
        flash(f"Could not create folder: {e}", "error")
    return redirect(url_for("files", folder=parent))


@app.route("/delete", methods=["POST"])
@login_required
def delete():
    path = clean_path(request.form.get("path"))
    is_folder = request.form.get("kind") == "folder"
    if not path or path.split("/", 1)[0] == DATA_DIR:
        abort(400)
    try:
        remove_keys([o["key"] for o in walk(path)] if is_folder else [full(path)])
        flash(f"Deleted {path.rsplit('/', 1)[-1]}.", "success")
    except Exception as e:
        flash(f"Delete failed: {e}", "error")
    return redirect(url_for("files", folder=parent_of(path)))


@app.route("/download/<path:path>")
@login_required
def download(path):
    path = clean_path(path)
    try:
        data = bucket().download(full(path))
    except Exception:
        abort(404)
    return send_file(io.BytesIO(data), download_name=path.rsplit("/", 1)[-1], as_attachment=True)


# ---------- timetable ----------

def subject_color(title):
    """Stable pastel colour index (0-7) for a subject, shared by timetable and files."""
    return zlib.crc32(title.split()[0].encode()) % 8


def subjects_from(entries):
    """Distinct subjects in the timetable, keyed by their course code (first word)."""
    out = {}
    for e in entries:
        title = e["title"].strip()
        if not title or title.split()[0] in out:
            continue
        code, _, rest = title.partition(" ")
        name = re.sub(r"\s*\([^)]*\)\s*$", "", rest).strip()
        out[code] = {"code": code, "name": name, "folder": secure_filename(code), "color": subject_color(title)}
    return sorted(out.values(), key=lambda x: x["code"])


def load_subjects():
    try:
        return subjects_from(load_timetable())
    except Exception:
        return []


@app.route("/timetable")
@login_required
def timetable():
    kind = tt_kind()
    today = today_local()
    start = week_start(parse_date(request.args.get("week")) or today)
    try:
        entries = load_timetable(kind)
    except Exception as e:
        flash(f"Could not load timetable: {e}", "error")
        entries = []
    uni_classes = []
    if kind:  # the personal view only marks class times as "Uni"; no university details are copied
        try:
            uni_classes = [e for e in load_timetable() if e["type"] == "class"]
        except Exception:
            pass

    days = []
    for i in range(7):
        d = start + timedelta(days=i)
        iso = d.isoformat()
        days.append({
            "date": iso,
            "weekday": d.strftime("%A"),
            "short": d.strftime("%a"),
            "label": d.strftime("%d %b"),
            "is_today": d == today,
            "entries": sorted(
                entries_on(entries, d) + [
                    {"id": "uni", "title": "Uni", "start": c["start"], "end": c["end"], "type": "class", "note": "",
                     "repeat": "", "on": d.isoformat(), "uni": True}
                    for c in entries_on(uni_classes, d)],
                key=lambda e: (e["start"] or "99:99", e["title"].lower())),
        })

    end = start + timedelta(days=6)
    if start.year != end.year:
        week_label = f"{start:%d %b %Y} – {end:%d %b %Y}"
    elif start.month != end.month:
        week_label = f"{start:%d %b} – {end:%d %b %Y}"
    else:
        week_label = f"{start:%d} – {end:%d %b %Y}"

    # Grid: weekdays always, weekend only if something is on it; one row per hour.
    shown = [d for i, d in enumerate(days) if i < 5 or d["entries"]]
    for d in shown:
        for e in d["entries"]:
            e["color"] = (5 if e.get("uni") else personal_color(e["title"])) if kind else subject_color(e["title"])
    hours = [int(e["start"][:2]) for d in shown for e in d["entries"] if e["start"]]
    lo, hi = min([8] + hours), max([17] + hours)
    if kind:
        hi = max(hi, 23)
    rows = []
    if any(not e["start"] for d in shown for e in d["entries"]):
        rows.append({"label": "Anytime", "cells": [[e for e in d["entries"] if not e["start"]] for d in shown]})
    for h in range(lo, hi + 1):
        rows.append({
            "hour": h,
            "label": time12(f"{h:02d}:00"),
            "cells": [[e for e in d["entries"] if e["start"] and int(e["start"][:2]) == h] for d in shown],
        })

    try:
        reminders = load_reminders()
    except Exception:
        reminders = []
    for d in days:
        d["reminders"] = sum(1 for r in reminders if r["date"] == d["date"] and not r["done"])

    this_week = week_start(today)
    is_this_week = start == this_week

    # On the personal timetable, the phone agenda starts from today so there's
    # no need to scroll past earlier days just to see what's happening now.
    agenda_days = days
    if kind == "personal" and is_this_week:
        idx = next(i for i, d in enumerate(days) if d["is_today"])
        agenda_days = days[idx:] + days[:idx]

    return render_template(
        "timetable.html", tt=kind, days=days, agenda_days=agenda_days, reminder_groups=reminder_groups(reminders, today), today=today.isoformat(), shown=shown, rows=rows, week_label=week_label, entry_types=ENTRY_TYPES,
        week=start.isoformat(),
        prev_week=(start - timedelta(days=7)).isoformat(),
        next_week=(start + timedelta(days=7)).isoformat(),
        is_this_week=is_this_week, is_next_week=start == this_week + timedelta(days=7),
        this_week=this_week.isoformat(),
        total=sum(len(d["entries"]) for d in days),
    )


@app.route("/timetable/add", methods=["POST"])
@login_required
def timetable_add():
    kind = tt_kind()
    fields, error = entry_from_form(request.form)
    back = request.form.get("week") or request.form.get("date", "")
    if error:
        flash(error, "error")
        return redirect(url_for("timetable", week=back, tt=kind or None))
    try:
        entries = load_timetable(kind)
        entries.append({"id": uuid.uuid4().hex, **fields, "skip": []})
        save_timetable(entries, kind)
        first = date.fromisoformat(fields["date"])
        if fields["repeat"]:
            msg = f"Added \"{fields['title']}\" every {first:%A}"
            msg += f" until {date.fromisoformat(fields['until']):%d %b %Y}." if fields["until"] else "."
        else:
            msg = f"Added \"{fields['title']}\" on {first:%A %d %b}."
        flash(msg, "success")
    except Exception as e:
        flash(f"Could not save entry: {e}", "error")
    return redirect(url_for("timetable", week=back, tt=kind or None))


@app.route("/timetable/edit/<entry_id>", methods=["GET", "POST"])
@login_required
def timetable_edit(entry_id):
    kind = tt_kind()
    week = request.values.get("week", "")
    try:
        entries = load_timetable(kind)
    except Exception as e:
        flash(f"Could not load timetable: {e}", "error")
        return redirect(url_for("timetable", week=week, tt=kind or None))
    entry = next((e for e in entries if e["id"] == entry_id), None)
    if entry is None:
        flash("That entry no longer exists.", "error")
        return redirect(url_for("timetable", week=week, tt=kind or None))

    if request.method == "POST":
        fields, error = entry_from_form(request.form)
        if error:
            flash(error, "error")
            # Re-show what was typed so nothing is lost.
            typed = {**entry, **request.form.to_dict(), "repeat": request.form.get("repeat", "")}
            return render_template("timetable_edit.html", entry=typed, entry_types=ENTRY_TYPES, week=week, tt=kind)
        entry.update(fields)
        if not entry["repeat"]:
            entry["skip"] = []
        try:
            save_timetable(entries, kind)
            flash(f"Saved \"{entry['title']}\".", "success")
        except Exception as e:
            flash(f"Could not save entry: {e}", "error")
        return redirect(url_for("timetable", week=week or entry["date"], tt=kind or None))

    return render_template("timetable_edit.html", entry=entry, entry_types=ENTRY_TYPES, week=week, tt=kind)


@app.route("/timetable/delete", methods=["POST"])
@login_required
def timetable_delete():
    kind = tt_kind()
    entry_id = request.form.get("id", "")
    on = request.form.get("on", "")
    only_this = request.form.get("scope") == "one"
    try:
        entries = load_timetable(kind)
        entry = next((e for e in entries if e["id"] == entry_id), None)
        if entry is not None:
            if only_this and entry.get("repeat") == "weekly" and parse_date(on):
                entry.setdefault("skip", []).append(on)
                flash(f"Removed \"{entry['title']}\" on {date.fromisoformat(on):%a %d %b} only.", "success")
            else:
                entries.remove(entry)
                flash(f"Removed \"{entry['title']}\""
                      + (" from every week." if entry.get("repeat") == "weekly" else "."), "success")
            save_timetable(entries, kind)
    except Exception as e:
        flash(f"Could not remove entry: {e}", "error")
    return redirect(url_for("timetable", week=request.form.get("week", ""), tt=kind or None))


def personal_required(view):
    """Pages only the PERSONAL_EMAILS accounts can open; everyone else gets a 404."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("login"))
        if not can_personal():
            abort(404)
        return view(*args, **kwargs)
    return wrapped


def load_portal():
    try:
        return load_json(full(PORTAL_PATH), None)
    except Exception as e:
        flash(f"Could not load your records: {e}", "error")
        return None


def ebwise_state():
    """(eBwise data or None, set of notification ids already opened)."""
    data = load_json(full(EBWISE_PATH), None)
    seen = set((load_json(full(EBWISE_SEEN_PATH), {}) or {}).get("seen", []))
    return data, seen


def ebwise_counts(data, seen):
    """Unopened notifications per subject code, and in total (general ones included)."""
    counts = {c["code"]: sum(1 for i in c["items"] if i["id"] not in seen) for c in (data or {}).get("courses", [])}
    general = sum(1 for i in (data or {}).get("general", []) if i["id"] not in seen)
    return counts, general, sum(counts.values()) + general


@app.template_filter("money")
def money(value):
    return f"{float(value or 0):,.2f}"


@app.template_filter("local_dt")
def local_dt(value):
    return local_time(value, load_settings()["utc_offset"])


@app.route("/ebwise")
@personal_required
def ebwise():
    try:
        data, seen = ebwise_state()
    except Exception as e:
        flash(f"Could not load eBwise notifications: {e}", "error")
        data, seen = None, set()
    counts, general, total = ebwise_counts(data, seen)
    courses = []
    for c in (data or {}).get("courses", []):
        new = [i for i in c["items"] if i["id"] not in seen]
        courses.append(dict(c, new=len(new), latest=(new or c["items"] or [None])[0], color=subject_color(c["code"])))
    # subjects with something new first, then the rest in their usual order
    courses.sort(key=lambda c: -c["new"])
    return render_template("ebwise.html", data=data, courses=courses, general=[i for i in (data or {}).get("general", [])],
                           general_new=general, total=total)


@app.route("/ebwise/<code>")
@personal_required
def ebwise_course(code):
    data, seen = ebwise_state()
    course = next((c for c in (data or {}).get("courses", []) if c["code"] == code), None)
    if course is None:
        abort(404)
    items = [dict(i, is_new=i["id"] not in seen) for i in course["items"]]
    # opening a subject counts as reading its notifications
    ids = {i["id"] for i in course["items"]}
    if ids - seen:
        save_json(full(EBWISE_SEEN_PATH), {"seen": sorted(seen | ids)})
    return render_template("ebwise_course.html", data=data, course=dict(course, color=subject_color(course["code"])), items=items)


@app.route("/ebwise/general")
@personal_required
def ebwise_general():
    data, seen = ebwise_state()
    items = [dict(i, is_new=i["id"] not in seen) for i in (data or {}).get("general", [])]
    ids = {i["id"] for i in items}
    if ids - seen:
        save_json(full(EBWISE_SEEN_PATH), {"seen": sorted(seen | ids)})
    return render_template("ebwise_course.html", data=data, course={"code": "eBwise", "name": "General notifications", "color": 5, "url": "https://ebwise.mmu.edu.my/"}, items=items)


@app.route("/exams")
@personal_required
def exams():
    if load_settings().get("hide_grades"):
        flash("Grades are temporarily hidden. Turn them back on in Settings when you're ready.", "error")
        return redirect(url_for("files"))
    return render_template("exams.html", portal=load_portal())


@app.route("/fees")
@personal_required
def fees():
    return render_template("fees.html", portal=load_portal())


def attendance_status(pct):
    """(status key, label) for an attendance percentage, against the usual 80%/60% bars."""
    if pct >= 80:
        return "good", "On track"
    if pct >= 60:
        return "warning", "At risk"
    return "critical", "Barring risk"


@app.route("/attendance")
@personal_required
def attendance():
    try:
        data = load_json(full(ATTENDANCE_PATH), None)
    except Exception as e:
        flash(f"Could not load attendance: {e}", "error")
        data = None

    subjects, overall = [], []
    if data:
        by_code = {}
        for r in data["rows"]:
            by_code.setdefault(r["code"], {"code": r["code"], "subject": r["subject"],
                                           "color": subject_color(r["code"]), "rows": []})
            status, label = attendance_status(r["percent"])
            by_code[r["code"]]["rows"].append(dict(r, status=status, status_label=label))
            overall.append(r["percent"])
        subjects = sorted(by_code.values(), key=lambda s: s["code"])
        for s in subjects:
            s["avg"] = round(sum(r["percent"] for r in s["rows"]) / len(s["rows"]), 1)
            s["worst"] = min(r["percent"] for r in s["rows"])
            s["status"], s["status_label"] = attendance_status(s["worst"])
    avg = round(sum(overall) / len(overall), 1) if overall else None
    at_risk = sum(1 for p in overall if p < 80)
    return render_template("attendance.html", data=data, subjects=subjects, avg=avg,
                           at_risk=at_risk, total=len(overall))


@app.route("/reminders")
@login_required
def reminders():
    today = today_local()
    try:
        items = load_reminders()
    except Exception as e:
        flash(f"Could not load reminders: {e}", "error")
        items = []
    return render_template("reminders.html", reminder_groups=reminder_groups(items, today),
                           today=today.isoformat(), open_count=sum(1 for r in items if not r["done"]))


def reminders_back():
    return redirect(url_for("reminders"))


@app.route("/reminders/add", methods=["POST"])
@login_required
def reminder_add():
    text = request.form.get("text", "").strip()[:120]
    note = request.form.get("note", "").strip()[:300]
    when = parse_date(request.form.get("date"))
    if not text or when is None:
        flash("Write the reminder and pick its date.", "error")
        return reminders_back()
    try:
        items = load_reminders()
        items.append({"id": uuid.uuid4().hex, "date": when.isoformat(), "text": text, "note": note, "done": False})
        save_reminders(items)
        flash(f"Reminder added for {when:%A %d %b}.", "success")
    except Exception as e:
        flash(f"Could not save reminder: {e}", "error")
    return reminders_back()


@app.route("/reminders/toggle", methods=["POST"])
@login_required
def reminder_toggle():
    try:
        items = load_reminders()
        for r in items:
            if r["id"] == request.form.get("id"):
                r["done"] = request.form.get("done") == "1"
        save_reminders(items)
    except Exception as e:
        flash(f"Could not update reminder: {e}", "error")
    return reminders_back()


@app.route("/reminders/delete", methods=["POST"])
@login_required
def reminder_delete():
    try:
        items = [r for r in load_reminders() if r["id"] != request.form.get("id")]
        save_reminders(items)
    except Exception as e:
        flash(f"Could not remove reminder: {e}", "error")
    return reminders_back()


# ---------- search ----------

@app.route("/search")
@login_required
def search():
    q = request.args.get("q", "").strip()
    found_folders, found_files = [], []
    if q:
        needle = q.lower()
        try:
            objects = walk("")
        except Exception as e:
            flash(f"Search failed: {e}", "error")
            objects = []
        offset = load_settings()["utc_offset"]
        for o in objects:
            name = o["path"].rsplit("/", 1)[-1]
            if o["placeholder"] or needle not in name.lower():
                continue
            found_files.append({
                "name": name,
                "path": o["path"],
                "folder": parent_of(o["path"]),
                "kind": file_kind(name),
                "size": human_size(o["size"]),
                "uploaded": local_time(o["created_at"], offset),
            })
        for p in sorted(folder_paths(objects), key=str.lower):
            name = p.rsplit("/", 1)[-1]
            if needle in name.lower():
                found_folders.append({"name": name, "path": p, "parent": parent_of(p)})
        found_files.sort(key=lambda f: f["name"].lower())
    return render_template("search.html", q=q, found_folders=found_folders[:100],
                           found_files=found_files[:200])


# ---------- settings & account ----------

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings_page():
    settings = dict(load_settings())
    if request.method == "POST":
        display_name = request.form.get("display_name", "").strip()[:40]
        try:
            offset = float(request.form.get("utc_offset", settings["utc_offset"]))
        except ValueError:
            offset = settings["utc_offset"]
        theme = request.form.get("theme")

        settings["display_name"] = display_name or current_user()["name"]
        if offset in UTC_OFFSETS:
            settings["utc_offset"] = int(offset) if offset.is_integer() else offset
        if theme in THEMES:
            settings["theme"] = theme
        if can_personal():
            settings["hide_grades"] = request.form.get("hide_grades") == "on"
        try:
            save_settings(settings)
            flash("Settings saved.", "success")
        except Exception as e:
            flash(f"Could not save settings: {e}", "error")
        return redirect(url_for("settings_page"))

    stats = None
    try:
        objects = walk("")
        real = [o for o in objects if not o["placeholder"]]
        used = usage_bytes()
        stats = {
            "files": len(real),
            "folders": len(folder_paths(objects)),
            "size": human_size(sum(o["size"] for o in real)),
            "used": human_size(used),
            "quota": human_size(USER_QUOTA_BYTES),
            "percent": min(100, round(used * 100 / USER_QUOTA_BYTES, 1)) if USER_QUOTA_BYTES else 0,
        }
    except Exception as e:
        flash(f"Could not read storage usage: {e}", "error")

    offsets = [(o, format_offset(o)) for o in UTC_OFFSETS]
    return render_template("settings.html", offsets=offsets, themes=THEMES, stats=stats)


@app.route("/theme", methods=["POST"])
@login_required
def set_theme():
    """Save the theme picked with the top-bar toggle."""
    theme = request.form.get("theme")
    if theme in THEMES:
        settings = dict(load_settings(), theme=theme)
        try:
            save_settings(settings)
        except Exception:
            pass  # the page already switched; it just won't be remembered
    if request.headers.get("X-Requested-With") == "fetch":
        return "", 204
    # No-JS fallback: go back to the page the toggle was on (same site only).
    back = request.referrer or ""
    return redirect(back if back.startswith(request.host_url) else url_for("files"))


@app.route("/account/delete", methods=["POST"])
@login_required
def delete_account():
    email = current_user()["email"]
    if request.form.get("confirm", "").strip().lower() != email.lower():
        flash("To delete your account, type your email address exactly.", "error")
        return redirect(url_for("settings_page"))
    try:
        remove_keys([o["key"] for o in walk_raw(user_root())])
    except Exception as e:
        flash(f"Could not delete your account: {e}", "error")
        return redirect(url_for("settings_page"))
    session.clear()
    flash("Your account and all of its files were deleted.", "success")
    return redirect(url_for("login"))


# ---------- admin ----------

def admin_user_summary(uid):
    """Profile and storage figures for one vault, for the admin pages."""
    try:
        profile = load_json(f"{user_root(uid)}/{PROFILE_PATH}", {})
    except Exception:
        profile = {}
    objects = walk_raw(user_root(uid))
    cut = len(user_root(uid)) + 1
    user_files = [o for o in objects
                  if not o["placeholder"] and o["key"][cut:].split("/", 1)[0] != DATA_DIR]
    used = sum(o["size"] for o in objects)
    offset = load_settings()["utc_offset"]
    status, status_label = online_status(profile)
    devices = sorted((profile.get("devices") or {}).values(), key=lambda d: d.get("last_seen", ""), reverse=True)
    devices = [dict(d, seen=local_time(d.get("last_seen"), offset), first=local_time(d.get("first_seen"), offset))
               for d in devices]
    return {
        "devices": devices,
        "id": uid,
        "status": status,
        "status_label": status_label,
        "email": profile.get("email", ""),
        "name": profile.get("name", ""),
        "picture": profile.get("picture", ""),
        "joined": local_time(profile.get("first_seen"), offset),
        "last_seen": local_time(profile.get("last_seen"), offset),
        "files": len(user_files),
        "bytes": used,
        "used": human_size(used),
        "percent": min(100, round(used * 100 / USER_QUOTA_BYTES, 1)) if USER_QUOTA_BYTES else 0,
        "objects": objects,
        "cut": cut,
    }


def check_user_id(uid):
    if not USER_ID_RE.match(uid or ""):
        abort(404)
    return uid


@app.route("/admin")
@admin_required
def admin():
    users, other_bytes = [], 0
    try:
        for item in bucket().list(USERS_DIR, {"limit": 1000}):
            if item.get("id") is None and USER_ID_RE.match(item["name"]):
                users.append(admin_user_summary(item["name"]))
        # Anything outside users/ (e.g. leftovers from before accounts existed).
        for item in bucket().list("", {"limit": 1000}):
            if item["name"] == USERS_DIR:
                continue
            if item.get("id") is None:
                other_bytes += sum(o["size"] for o in walk_raw(item["name"]))
            else:
                other_bytes += (item.get("metadata") or {}).get("size", 0)
    except Exception as e:
        flash(f"Could not load users: {e}", "error")

    # Online users first, then by storage used.
    users.sort(key=lambda u: (u["status"] != "online", -u["bytes"]))
    total = sum(u["bytes"] for u in users) + other_bytes
    # The admin page just counted everything, so refresh the upload check too.
    _total_usage.update(bytes=total, at=time.time())
    return render_template(
        "admin.html", users=users,
        total=human_size(total), limit=human_size(TOTAL_STORAGE_BYTES),
        percent=min(100, round(total * 100 / TOTAL_STORAGE_BYTES, 1)) if TOTAL_STORAGE_BYTES else 0,
        other=human_size(other_bytes) if other_bytes else "",
        quota=human_size(USER_QUOTA_BYTES), full_users=max(1, TOTAL_STORAGE_BYTES // max(USER_QUOTA_BYTES, 1)),
    )


@app.route("/admin/user/<uid>")
@admin_required
def admin_user(uid):
    summary = admin_user_summary(check_user_id(uid))
    offset = load_settings()["utc_offset"]
    file_rows = []
    for o in summary["objects"]:
        rel = o["key"][summary["cut"]:]
        if o["placeholder"] or rel.split("/", 1)[0] == DATA_DIR:
            continue
        file_rows.append({
            "path": rel,
            "name": rel.rsplit("/", 1)[-1],
            "folder": parent_of(rel),
            "kind": file_kind(rel),
            "size": human_size(o["size"]),
            "uploaded": local_time(o["created_at"], offset),
        })
    file_rows.sort(key=lambda f: f["path"].lower())
    return render_template("admin_user.html", u=summary, file_rows=file_rows,
                           is_self=uid == current_user()["id"])


@app.route("/admin/user/<uid>/open")
@admin_required
def admin_open_file(uid):
    path = clean_path(request.args.get("path"))
    if not path:
        abort(404)
    try:
        res = bucket().create_signed_url(f"{user_root(check_user_id(uid))}/{path}", 300)
    except Exception:
        abort(404)
    return redirect(res.get("signedUrl") or res.get("signedURL"))


@app.route("/admin/user/<uid>/delete-file", methods=["POST"])
@admin_required
def admin_delete_file(uid):
    path = clean_path(request.form.get("path"))
    if not path or path.split("/", 1)[0] == DATA_DIR:
        abort(400)
    try:
        remove_keys([f"{user_root(check_user_id(uid))}/{path}"])
        flash(f"Deleted {path.rsplit('/', 1)[-1]}.", "success")
    except Exception as e:
        flash(f"Delete failed: {e}", "error")
    return redirect(url_for("admin_user", uid=uid))


@app.route("/admin/user/<uid>/delete", methods=["POST"])
@admin_required
def admin_delete_user(uid):
    check_user_id(uid)
    if uid == current_user()["id"]:
        flash("To delete your own account, use Settings.", "error")
        return redirect(url_for("admin_user", uid=uid))
    try:
        remove_keys([o["key"] for o in walk_raw(user_root(uid))])
        flash("User and all of their files were deleted. If they sign in again they start with an empty vault.", "success")
    except Exception as e:
        flash(f"Could not delete user: {e}", "error")
        return redirect(url_for("admin_user", uid=uid))
    return redirect(url_for("admin"))


if __name__ == "__main__":
    app.run(debug=True)
