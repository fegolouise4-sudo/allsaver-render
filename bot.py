#!/usr/bin/env python3
"""All Saver clone v3 — Telegram video/photo/audio downloader bot.

A clean-room re-implementation matching the LIVE-INSPECTED behaviour of
@allsaverbot, read from the user's actual chat history in Telegram Web
on 2026-11-27 (evening). This v3 overrides the older FindMini-screenshot
texts used in v2 — those were an older version of the original bot.

Confirmed v3 behaviour:
- /start -> one fixed welcome text, no buttons. The command menu holds
  ONLY /start and /subscription. There is NO language picker and NO
  music search in the original.
- Plain text and unsupported-platform links -> a fixed trilingual
  (RU/EN/UZ) fallback message.
- YouTube / Instagram / Pinterest link -> thumbnail photo, caption
  "🍿 {title}", and a quality keyboard (360p/480p, 720p ( ⏳ )/1080p,
  🎶 Audio). Tapping a quality first edits the picker caption to
  "🍿 {title}\\n🔗 {url}\\n📺 {quality}" (keyboard removed), then the
  file is sent as a new message. No "Downloading..." text anywhere.
- TikTok link -> NO picker: the video is sent directly, then a second
  message with just the TikTok video ID and [Play audio | Download].
- Media failure -> "⚠️ The media file could not be downloaded".

Long-polling bot on the raw Telegram Bot API (requests only).
Downloads are done with yt-dlp. The token is never stored here:
each request URL is built with a fresh surrogate from authd, swapped
for the real token on egress (see custom.telegram-allsaver-bot
connector). OWNER_ID (owner-only /stats and /broadcast) comes from the
environment / .env if present, and defaults to the owner's Telegram id.
The original's support contact is NOT reproduced anywhere in this clone.
"""
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid

import requests

try:
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import dynamic_credential_entry
except Exception:
    dynamic_credential_entry = None

CONNECTOR = "custom.telegram-allsaver-bot"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
USERS_PATH = os.path.join(BASE_DIR, "users.json")        # {uid: {...}} tracking for owner tools
CACHE_PATH = os.path.join(BASE_DIR, "cache.json")        # {"url|quality": {"file_id": ..., "kind": ...}}
SETTINGS_PATH = os.path.join(BASE_DIR, "settings.json")  # ads placeholder, branding flag, counters
MAX_FILE_SIZE = 50 * 1024 * 1024  # Telegram bot upload limit (~50 MB)

# ---------------------------------------------------------------- .env

def load_env(path=None):
    path = path or os.path.join(BASE_DIR, ".env")
    env = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    for k, v in env.items():
        os.environ.setdefault(k, v)
    return env

load_env()
# No BOT_TOKEN anywhere: the token lives in the Secure Vault behind the
# custom.telegram-allsaver-bot connector and is fetched per request as a
# surrogate (see api_url below), exactly like cyber-bot. OWNER_ID may be
# overridden via environment / .env; default is the owner's Telegram id.
OWNER_ID = 8973322722

# ------------------------------------------------------------------ maintenance (shared)
MAINT_PATH = os.path.expanduser("~/workspace/bots-maintenance.json")
MAINT_KEY = "allsaver"
MAINT_TEXT = "🛠️ The bot is under maintenance — back soon."

def maint_on(key=None):
    # Shared VM flags file (when present) OR this bot's own
    # settings.json flag — the latter is what the /admin panel
    # toggles on Render, where ~/workspace does not exist.
    try:
        with open(MAINT_PATH, encoding="utf-8") as fh:
            if json.load(fh).get(key or MAINT_KEY):
                return True
    except Exception:
        pass
    try:
        return bool(load_settings().get("maintenance"))
    except Exception:
        return False

def maint_set(key, val):
    d = {}
    try:
        with open(MAINT_PATH, encoding="utf-8") as fh:
            d = json.load(fh)
    except Exception:
        pass
    d[key] = bool(val)
    with open(MAINT_PATH, "w", encoding="utf-8") as fh:
        json.dump(d, fh, ensure_ascii=False)

try:
    _owner_env = int(os.environ.get("OWNER_ID", "0") or 0)
    if _owner_env:
        OWNER_ID = _owner_env
except ValueError:
    pass

SECOND_OWNER_ID = 6098864857  # @claroak — owner's second account

def is_owner(uid):
    return uid in (OWNER_ID, SECOND_OWNER_ID)

# ---------------------------------------------------------------- confirmed texts (v3, live-inspected 2026-11-27)

# /start reply — byte-exact, sent with no buttons / no keyboard.
WELCOME = "🤍 Hi! This is a bot for downloading videos/photos/audio from popular social networks.\nHow to use it:\n1. Log into one of the social networks.\n2. Choose an interesting video/photo.\n3. Click the \"Copy link\" button.\n4. Send the link to the bot and get the downloaded file!\n🔗 The bot can download from:\n• YouTube\n• Instagram\n• TikTok\n• Pinterest\n🎬 فيديوهات مونتاج قرآن\n/quran\n📿 فيديوهات قرآن جاهزة للنشر\n/ready"

# Answer to plain text and to unsupported-platform links — byte-exact
# trilingual (Russian / English / Uzbek) fallback.
FALLBACK = "Бот скачивает только из YouTube, Instagram, TikTok & Pinterest.\nThe bot downloads only from YouTube, Instagram, TikTok & Pinterest.\nBot faqat YouTube, Instagram, TikTok va Pinterestdan yuklab oladi."

# Media failure message, as observed in the user's history.
MEDIA_ERROR = "⚠️ The media file could not be downloaded"

# Bot description ("What can this bot do?") as shown in the original's
# chat header. Applied via setMyDescription at startup ONLY when
# settings.json has apply_branding=true (default false).
BOT_DESCRIPTION = "Этот бот может скачивать из\nInstagram | TikTok | YouTube | Pinterest | Likee\nОтправь ссылку и получи видео!\nThis bot can download from\nInstagram | TikTok | YouTube | Pinterest | Likee\nSend link and get your video!"

# /subscription reply — the original's exact subscription text/pricing
# was never observed; this is a placeholder for the owner to fill in.
SUBSCRIPTION_TEXT = "📵 Disable ads\n\nThis bot is free and shows occasional ads.\nA subscription turns the ads off.\n\nTo subscribe, contact: @filaaman"

STATS_DENIED = "⛔ This command is for the bot owner only."
YTDLP_MISSING = "⚠️ The download engine (yt-dlp) is not installed on the server yet. The owner needs to run: pip install -r requirements.txt"

# ---------------------------------------------------------------- storage
# Optional Postgres persistence: when DATABASE_URL is set (Render
# Postgres, added by the owner in the Render dashboard), every JSON
# state file (users/settings/cache/quran_state/ready_quran_state) is
# mirrored into a single kv table (key text PRIMARY KEY, value jsonb),
# keyed "allsaver:<filename>" so this bot can share one database with
# the other bots. The DB row wins on load; a missing row is seeded
# from the existing/bundled JSON file; every save writes through to
# both file and DB. Without DATABASE_URL — or if Postgres/psycopg is
# unreachable — behaviour is exactly the old JSON files. Never raises.

_DB_PREFIX = "allsaver:"
_db_lock = threading.Lock()
_db_conn = None
_db_retry_at = 0.0
_db_dirty = set()  # keys saved to file while the DB was unreachable

def _db_connect():
    """Live psycopg connection or None. Retries at most once a minute
    after a failure so a dead DB cannot slow the bot down."""
    global _db_conn, _db_retry_at
    url = (os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        return None
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    with _db_lock:
        if _db_conn is not None:
            return _db_conn
        if time.time() < _db_retry_at:
            return None
        try:
            import psycopg
            conn = psycopg.connect(
                url, connect_timeout=5, autocommit=True,
                options="-c statement_timeout=5000")
            conn.execute("CREATE TABLE IF NOT EXISTS kv "
                         "(key text PRIMARY KEY, value jsonb NOT NULL)")
            _db_conn = conn
            print("persistence: Postgres kv table ready", flush=True)
        except Exception as e:
            print("persistence: DATABASE_URL unusable, JSON files only:",
                  e, flush=True)
            _db_conn = None
            _db_retry_at = time.time() + 60
        return _db_conn

def _db_drop():
    global _db_conn, _db_retry_at
    with _db_lock:
        try:
            if _db_conn is not None:
                _db_conn.close()
        except Exception:
            pass
        _db_conn = None
        _db_retry_at = time.time() + 60

def _kv_key(path):
    return _DB_PREFIX + os.path.basename(path)

def _kv_store(path, data):
    """Write-through to Postgres. Returns True on success (or when no
    DATABASE_URL is configured at all)."""
    if not (os.environ.get("DATABASE_URL") or "").strip():
        return True
    conn = _db_connect()
    if conn is None:
        _db_dirty.add(_kv_key(path))
        return False
    try:
        with _db_lock:
            conn.execute(
                "INSERT INTO kv (key, value) VALUES (%s, %s::jsonb) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                (_kv_key(path), json.dumps(data, ensure_ascii=False)))
        _db_dirty.discard(_kv_key(path))
        return True
    except Exception as e:
        print("persistence: DB save failed, file kept:", e, flush=True)
        _db_dirty.add(_kv_key(path))
        _db_drop()
        return False

def _load_json(path, default):
    conn = _db_connect()
    if conn is not None and _kv_key(path) not in _db_dirty:
        try:
            with _db_lock:
                row = conn.execute("SELECT value FROM kv WHERE key = %s",
                                   (_kv_key(path),)).fetchone()
            if row is not None:
                return row[0]
        except Exception as e:
            print("persistence: DB load failed, using file:", e, flush=True)
            _db_drop()
            conn = None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return default
    if conn is not None:
        # Seed an empty DB from the bundled/existing JSON file, or
        # flush a file that was saved while the DB was unreachable.
        _kv_store(path, data)
    return data

def _save_json(path, data):
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception as e:
        print("persistence: file save failed:", e, flush=True)
    _kv_store(path, data)

def init_persistence():
    """Startup: connect (if DATABASE_URL set) and load/seed every
    state file so the DB is the source of truth from the first
    message. No-op without DATABASE_URL."""
    if _db_connect() is None:
        return
    for p in (USERS_PATH, CACHE_PATH, SETTINGS_PATH,
              QURAN_STATE_PATH, READY_STATE_PATH):
        _load_json(p, {})

def load_users():
    return _load_json(USERS_PATH, {})

def track_user(uid, username=None):
    if not uid:
        return
    users = load_users()
    rec = users.get(str(uid), {})
    changed = False
    if "first_seen" not in rec:
        rec["first_seen"] = int(time.time())
        changed = True
    if username and rec.get("username") != username:
        rec["username"] = username
        changed = True
    if changed:
        users[str(uid)] = rec
        _save_json(USERS_PATH, users)

def load_cache():
    return _load_json(CACHE_PATH, {})

def save_cache(cache):
    _save_json(CACHE_PATH, cache)

def load_settings():
    s = _load_json(SETTINGS_PATH, {})
    s.setdefault("ad_enabled", False)
    s.setdefault("ad_probability", 0.0)
    s.setdefault("ad_text", "")
    s.setdefault("apply_branding", False)
    s.setdefault("downloads", 0)
    s.setdefault("maintenance", False)
    return s

def bump_downloads():
    s = load_settings()
    s["downloads"] = int(s.get("downloads", 0)) + 1
    _save_json(SETTINGS_PATH, s)

# ---------------------------------------------------------------- keyboards

def kb(rows):
    return {"inline_keyboard": rows}

def btn(text, data=None, url=None):
    b = {"text": text}
    if url:
        b["url"] = url
    else:
        b["callback_data"] = data
    return b

# Persistent reply keyboard (private chat, sent on /start). The inline
# menus (quality picker, تغيير 🔄, admin, gate) keep working as before;
# these buttons simply arrive as ordinary text messages.
BTN_DOWNLOAD = "⬇️ تحميل من رابط"
BTN_QURAN = "🎬 فيديوهات مونتاج قرآن"
BTN_READY = "📿 فيديوهات قرآن جاهزة"
BTN_HELP = "❓ المساعدة"
BTN_CHANNEL = "📢 القناة"
MAIN_KB = {"keyboard": [[{"text": BTN_DOWNLOAD}],
                        [{"text": BTN_QURAN}, {"text": BTN_READY}],
                        [{"text": BTN_HELP}, {"text": BTN_CHANNEL}]],
           "resize_keyboard": True, "is_persistent": True}
MAIN_KB_BUTTONS = (BTN_DOWNLOAD, BTN_QURAN, BTN_READY, BTN_HELP, BTN_CHANNEL)

DOWNLOAD_PROMPT = ("⬇️ أرسل رابط الفيديو أو الصورة أو الصوت الذي تريد "
                   "تحميله، وسأرسله إليك جاهزًا.")
HELP_TEXT = ("❓ المساعدة\n\n"
             "⬇️ تحميل من رابط: أرسل رابطًا من يوتيوب أو إنستغرام أو "
             "تيك توك أو فيسبوك أو غيرها، وسيصلك الملف جاهزًا للتحميل.\n"
             "🎬 فيديوهات مونتاج قرآن: فيديوهات طبيعة لمونتاج القرآن، "
             "واضغط «تغيير 🔄» لعرض فيديو آخر.\n"
             "📿 فيديوهات قرآن جاهزة: فيديوهات قرآن جاهزة للنشر، "
             "واضغط «تغيير 🔄» لعرض فيديو آخر.\n"
             "📢 القناة: قناتنا على تيليغرام.")

# Anti-spam cooldown (like @ClaroDealsDZBot): one processed message
# per user every ~3s in private chat; flooding is ignored after a
# single polite wait message. Inline taps have their own bucket so
# e.g. picking a quality right after sending a link still works.
# Owners (@filaaman + @claroak) always bypass.
COOLDOWN_SEC = 3.0
COOLDOWN_TEXT = "⏳ انتظر قليلًا ثم أعد المحاولة بعد ثوانٍ."
_cooldown_last = {}    # (uid, bucket) -> monotonic time
_cooldown_warned = set()

def _cooldown_pass(uid, bucket="msg"):
    if not uid or is_owner(uid):
        return True
    now = time.monotonic()
    key = (uid, bucket)
    if now - _cooldown_last.get(key, 0.0) < COOLDOWN_SEC:
        return False
    _cooldown_last[key] = now
    _cooldown_warned.discard(key)
    if len(_cooldown_last) > 10000:  # prune stale entries
        for k in [k for k, t in _cooldown_last.items() if now - t > 60]:
            del _cooldown_last[k]
            _cooldown_warned.discard(k)
    return True

def _cooldown_warn_once(uid, bucket="msg"):
    key = (uid, bucket)
    if key in _cooldown_warned:
        return False
    _cooldown_warned.add(key)
    return True

# ---------------------------------------------------------------- api

SESSION = requests.Session()

def api_url(method):
    # Render copy: BOT_TOKEN env var carries the real token.
    # VM copy: fresh surrogate per request, inserted RAW (never via
    # url_with_surrogate_path_segment — it percent-encodes the ':' in
    # 'hsurr:...' and the egress swap then never fires: Telegram 404.
    # A swapped but wrong token gives 401 instead.)
    tok = os.environ.get("BOT_TOKEN", "").strip()
    if tok:
        return f"https://api.telegram.org/bot{tok}/{method}"
    entry = dynamic_credential_entry(CONNECTOR, "access_token")
    return f"https://api.telegram.org/bot{str(entry['surrogate']).strip()}/{method}"

def api(method, params=None, timeout=35, files=None):
    url = api_url(method)
    if files:
        r = SESSION.post(url, data=params or {}, files=files, timeout=timeout)
    elif params is not None:
        r = SESSION.post(url, json=params, timeout=timeout)
    else:
        r = SESSION.get(url, timeout=timeout)
    r.raise_for_status()
    return r.json()

def send_message(chat_id, text, markup=None, parse_mode=None):
    p = {"chat_id": chat_id, "text": text}
    if parse_mode:
        p["parse_mode"] = parse_mode
    if markup:
        p["reply_markup"] = markup
    return api("sendMessage", p)

def answer(qid, text=None):
    p = {"callback_query_id": qid}
    if text:
        p["text"] = text
    try:
        api("answerCallbackQuery", p)
    except Exception:
        pass

def send_status(chat_id):
    """«جاري التحميل 👀» notice while a download runs (owner order
    2026-12-08: users must see the bot is working). Returns message_id."""
    try:
        r = send_message(chat_id, "• جاري التحميل 👀 ...")
        return (r.get("result") or {}).get("message_id")
    except Exception:
        return None

def del_status(chat_id, mid):
    if mid:
        try:
            api("deleteMessage", {"chat_id": chat_id, "message_id": mid})
        except Exception:
            pass

# ---------------------------------------------------------------- admin panel
# Owner-only /admin (order 2026-12-13 «ديرلي لوحة ادمن للبوتات لي
# مفيهمش»): buttons over the existing /stats, /broadcast and
# maintenance machinery.

def admin_kb():
    maint = "🛠️ الصيانة: مشغّلة ⏸" if maint_on() else "🛠️ الصيانة: متوقفة ▶️"
    return kb([
        [btn("📊 الإحصائيات", "adm:stats"),
         btn("📣 إذاعة", "adm:broadcast")],
        [btn(maint, "adm:maint")],
        [btn("🔄 تحديث", "adm:home")]])

def admin_home_text():
    s = load_settings()
    return ("🛠️ لوحة الأدمن — بوت التحميل 📥\n\n"
            f"👥 المستخدمين: {len(load_users())}\n"
            f"⬇️ التحميلات: {s.get('downloads', 0)}\n"
            f"🗄️ ملفات محفوظة: {len(load_cache())}\n"
            f"🛠️ الصيانة: {'مشغّلة ⏸' if maint_on() else 'متوقفة ▶️'}")

def _edit_or_send(chat_id, msg_id, text, markup):
    if msg_id:
        try:
            api("editMessageText", {"chat_id": chat_id,
                                    "message_id": msg_id,
                                    "text": text,
                                    "reply_markup": markup})
            return
        except Exception:
            pass
    send_message(chat_id, text, markup)

def handle_admin_callback(q, chat_id, msg_id, data):
    uid = (q.get("from") or {}).get("id")
    if not is_owner(uid):
        answer(q["id"], "⛔ خاصة بصاحب البوت")
        return
    answer(q["id"])
    if data == "adm:stats":
        s = load_settings()
        _edit_or_send(chat_id, msg_id,
                      "📊 إحصائيات بوت التحميل\n\n"
                      f"👥 المستخدمين: {len(load_users())}\n"
                      f"⬇️ التحميلات: {s.get('downloads', 0)}\n"
                      f"🗄️ ملفات محفوظة في الكاش: {len(load_cache())}\n"
                      f"🎬 فيديوهات مونتاج قرآن: {len(QURAN_VIDEOS)}\n"
                      f"📿 فيديوهات جاهزة للنشر: {len(READY_QURAN_VIDEOS)}",
                      kb([[btn("🔙 لوحة الأدمن", "adm:home")]]))
    elif data == "adm:broadcast":
        PENDING_BROADCAST.add(uid)
        send_message(chat_id,
                     "📣 أرسل رسالة الإذاعة الآن (نص، صورة، فيديو…) "
                     "وسنرسلها إلى جميع المستخدمين.\nللإلغاء أرسل /cancel")
    elif data == "adm:maint":
        s = load_settings()
        s["maintenance"] = not bool(s.get("maintenance"))
        _save_json(SETTINGS_PATH, s)
        _edit_or_send(chat_id, msg_id, admin_home_text(), admin_kb())
    else:  # adm:home
        _edit_or_send(chat_id, msg_id, admin_home_text(), admin_kb())

def maybe_send_ad(chat_id):
    # In the original, ads arrive as occasional SEPARATE messages (e.g.
    # a VPN GIF ad). The clone keeps this settings.json placeholder OFF
    # by default; the owner can enable a text ad line here.
    s = load_settings()
    text = (s.get("ad_text") or "").strip()
    if not s.get("ad_enabled") or not text:
        return
    try:
        prob = float(s.get("ad_probability", 0) or 0)
    except (TypeError, ValueError):
        prob = 0
    if prob > 0 and random.random() < prob:
        try:
            send_message(chat_id, text)
        except Exception as e:
            print("ad send failed:", e, flush=True)

# ---------------------------------------------------------------- yt-dlp

def ytdlp_available():
    try:
        import yt_dlp  # noqa: F401
        return True
    except Exception:
        return shutil.which("yt-dlp") is not None

def _ydl(opts):
    import yt_dlp
    return yt_dlp.YoutubeDL(opts)

BASE_YDL_OPTS = {"quiet": True, "no_warnings": True, "noplaylist": True,
                 "socket_timeout": 20, "retries": 2, "fragment_retries": 2,
                 "concurrent_fragment_downloads": 4}

# YouTube serves most formats split (video-only + audio-only) and needs a
# JavaScript runtime to unlock the full format list. Node is present on
# this host; register it so yt-dlp can use it.
_NODE = shutil.which("node") or ("/usr/bin/node" if os.path.exists("/usr/bin/node") else None)
if _NODE:
    BASE_YDL_OPTS["js_runtimes"] = {"node": {"path": _NODE}}

# YouTube bot-checks datacenter IPs on actual downloads. The YT_COOKIES
# env var holds the full Netscape cookies.txt export (set on Render,
# where the disk is ephemeral); it is written to a file at startup and
# passed to yt-dlp. A cookies.txt in the project folder — or
# YT_COOKIES_FILE pointing to one — works too.
_COOKIES = os.environ.get("YT_COOKIES_FILE", "").strip() or os.path.join(BASE_DIR, "cookies.txt")
_yt_raw = os.environ.get("YT_COOKIES", "").strip()
if _yt_raw:
    try:
        with open(_COOKIES, "w", encoding="utf-8") as fh:
            fh.write(_yt_raw if _yt_raw.endswith("\n") else _yt_raw + "\n")
    except Exception as e:
        print("YT_COOKIES write failed:", e, flush=True)
if os.path.exists(_COOKIES):
    BASE_YDL_OPTS["cookiefile"] = _COOKIES

# Instagram serves logged-out visitors an empty shell now, so its
# extractor needs a logged-in session. IG_COOKIES (raw Netscape-format
# export, set as an env var on Render) is written to a file at startup
# and passed to yt-dlp for Instagram URLs only.
_IG_COOKIES_FILE = None
_ig_raw = os.environ.get("IG_COOKIES", "").strip()
if _ig_raw:
    try:
        _IG_COOKIES_FILE = os.path.join(BASE_DIR, "ig_cookies.txt")
        with open(_IG_COOKIES_FILE, "w", encoding="utf-8") as fh:
            fh.write(_ig_raw)
    except Exception as e:
        print("IG_COOKIES write failed:", e, flush=True)
        _IG_COOKIES_FILE = None

def _ig_login_cookies_file():
    """Log in with IG_USERNAME / IG_PASSWORD (env vars, the way ASTA
    does it on Render) and write the resulting session as a Netscape
    cookies file for yt-dlp. Returns the file path or None. A login
    checkpoint ("approve in the app") just gives up quietly."""
    user = os.environ.get("IG_USERNAME", "").strip()
    pw = os.environ.get("IG_PASSWORD", "")
    if not user or not pw:
        return None
    try:
        sess = requests.Session()
        sess.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/124.0 Safari/537.36",
            "X-IG-App-ID": "936619743392459",
            "Referer": "https://www.instagram.com/accounts/login/",
        })
        sess.get("https://www.instagram.com/", timeout=30)
        csrf = sess.cookies.get("csrftoken") or ""
        sess.headers["X-CSRFToken"] = csrf
        import time as _t
        r = sess.post(
            "https://www.instagram.com/api/v1/web/accounts/login/ajax/",
            data={"username": user,
                  "enc_password": f"#PWD_INSTAGRAM_BROWSER:0:{int(_t.time())}:{pw}",
                  "queryParams": "{}", "optIntoOneTap": "false"},
            timeout=30)
        data = r.json()
        if data.get("checkpoint_url") or data.get("message") == "checkpoint_required":
            print("IG login: checkpoint required (approve in the Instagram app)", flush=True)
            return None
        if not data.get("authenticated"):
            print("IG login failed:", str(data)[:160], flush=True)
            return None
        path = os.path.join(BASE_DIR, "ig_cookies.txt")
        lines = ["# Netscape HTTP Cookie File"]
        for c in sess.cookies:
            dom = c.domain or ".instagram.com"
            if not dom.startswith("."):
                dom = "." + dom.lstrip(".")
            lines.append("\t".join([dom, "TRUE", c.path or "/", "TRUE",
                                     str(int(c.expires or 0)), c.name, c.value]))
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        print("IG login ok, session saved", flush=True)
        return path
    except Exception as e:
        print("IG login error:", e, flush=True)
        return None

if _IG_COOKIES_FILE is None:
    _IG_COOKIES_FILE = _ig_login_cookies_file()

def _opts_for(url, base):
    """Copy of base yt-dlp opts, with the Instagram session attached
    when the URL is Instagram."""
    opts = dict(base)
    if _IG_COOKIES_FILE and "instagram." in (url or ""):
        opts["cookiefile"] = _IG_COOKIES_FILE
    return opts

def _retry_plan(url):
    """(attempts, sleeps) for extract/download retries. Pinterest cuts
    connections in bursts through this egress (owner report 2026-12-09:
    video AND photo pins failed while every retry landed inside one bad
    ~1-minute window), so Pinterest gets a longer, patient plan."""
    u = (url or "").lower()
    if "pin.it" in u or "pinterest." in u:
        return 6, [5, 10, 15, 20, 30]
    return 3, [4, 4]

def _is_transient(err):
    s = str(err).lower()
    return any(k in s for k in ("timed out", "timeout", "incompleteread",
                                "connection", "temporarily", "eof occurred",
                                "transporterror"))


# YouTube withholds formats from Render's direct IP; ASTA gets through
# via Tor, so this bot keeps the same Tor fallback for YouTube only.
TOR_PROXY = "socks5h://127.0.0.1:9050"
_TOR_TRIED = False

def _tor_alive():
    try:
        with socket.create_connection(("127.0.0.1", 9050), timeout=3):
            return True
    except Exception:
        return False

def _ensure_tor():
    global _TOR_TRIED
    if _tor_alive():
        return True
    if _TOR_TRIED:
        return False
    _TOR_TRIED = True
    torbin = shutil.which("tor")
    if not torbin:
        print("tor binary missing", flush=True)
        return False
    try:
        torrc = os.path.join(BASE_DIR, "torrc.runtime")
        with open(torrc, "w") as fh:
            fh.write("SocksPort 9050\nControlPort 9051\nCookieAuthentication 0\n"
                     "DataDirectory " + os.path.join(BASE_DIR, "tor-data") + "\n")
        subprocess.Popen([torbin, "-f", torrc], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    except Exception as e:
        print("tor start failed:", e, flush=True)
        return False
    for _ in range(30):
        if _tor_alive():
            return True
        time.sleep(2)
    return False

def _tor_newnym():
    try:
        with socket.create_connection(("127.0.0.1", 9051), timeout=5) as c:
            c.sendall(b"AUTHENTICATE\r\nSIGNAL NEWNYM\r\nQUIT\r\n")
            c.recv(1024)
    except Exception:
        pass

def _is_youtube_url(url):
    u = (url or "").lower()
    return "youtube." in u or "youtu.be" in u

def _yt_opts(opts, client, use_cookies=True, use_tor=False):
    """Copy of opts pinned to one YouTube player client. When YouTube
    withholds every format from this server IP ("Requested format is
    not available"), another client often still gets formats."""
    o = dict(opts)
    if not use_cookies:
        o.pop("cookiefile", None)
    if use_tor:
        o["proxy"] = TOR_PROXY
    if client:
        o["extractor_args"] = {"youtube": {"player_client": [client]}}
    return o

_YT_CLIENTS = [("visionos", False, False), ("visionos", False, True),
               (None, True, False), ("android_vr", False, True),
               ("mediaconnect", False, True)]

def _yt_format_error(err):
    s = str(err).lower()
    return any(k in s for k in ("format is not available", "sign in to confirm",
                                "not a bot", "no video formats"))

def extract_info(url):
    """Return the yt-dlp info dict for a URL (no download).

    Transient network failures (timeouts, cut connections) are retried
    up to 3 times with a short pause — a single timeout must not surface
    to the user as a failed download."""
    attempts, sleeps = _retry_plan(url)
    clients = _YT_CLIENTS if _is_youtube_url(url) else [(None, True, False)] * attempts
    last = None
    for attempt, (client, _cookies, _tor) in enumerate(clients):
        if _tor and not _ensure_tor():
            continue
        try:
            with _ydl(_yt_opts(_opts_for(url, BASE_YDL_OPTS), client, _cookies, _tor)) as ydl:
                return ydl.extract_info(url, download=False)
        except Exception as e:
            last = e
            if attempt < len(clients) - 1 and (_is_transient(e) or _yt_format_error(e)):
                print("extract retry", attempt + 1, client, "for", url, ":", e, flush=True)
                if _tor:
                    _tor_newnym()
                if _is_transient(e):
                    time.sleep(sleeps[min(attempt, len(sleeps) - 1)])
                continue
            raise
    raise last

QUALITIES = [360, 480, 720, 1080]

def available_qualities(info):
    """Quality labels actually available, from the format list (+ Audio)."""
    heights = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if h:
            heights.add(int(h))
    out = []
    if heights:
        max_h = max(heights)
        for q in QUALITIES:
            if max_h >= q:
                out.append(f"{q}p")
        if not out:  # only sub-360p exists: offer the real best height
            out.append(f"{max_h}p")
    out.append("Audio")
    return out

def quality_height(label):
    return None if label == "Audio" else int(label.rstrip("p"))

PENDING_MEDIA = {}    # sid -> {"url","title","qualities":[...]}
PENDING_DIRECT = {}   # sid -> Pinterest page-first entry {kind,title,page,urls|hls}
PENDING_TIKTOK = {}   # video_id -> {"url"}
PENDING_BROADCAST = set()  # owner chat ids waiting for broadcast content

def media_sid(url):
    return hashlib.md5((url + str(time.time())).encode()).hexdigest()[:10] + uuid.uuid4().hex[:4]

def quality_label(q):
    # Exact labels from the live inspection (2026-11-27): the 720p label
    # is "🎬 720p ( ⏳ )" — spaces inside the parentheses, hourglass ⏳
    # (U+23F3). Audio uses 🎶.
    if q == "Audio":
        return "🎶 Audio"
    if q == "720p":
        return "🎬 720p ( ⏳ )"
    return f"🎬 {q}"

def quality_kb(sid, qualities):
    # Live-inspected layout:
    #   [🎬 360p]        [🎬 480p]
    #   [🎬 720p ( ⏳ )]  [🎬 1080p]
    #   [🎶 Audio]
    # Only available qualities; video qualities packed two per row in
    # order, Audio always alone on its own final full-width row.
    videos = [q for q in qualities if q != "Audio"]
    rows = []
    for i in range(0, len(videos), 2):
        rows.append([btn(quality_label(q), f"q:{sid}:{q}")
                     for q in videos[i:i + 2]])
    if "Audio" in qualities:
        rows.append([btn(quality_label("Audio"), f"q:{sid}:Audio")])
    return kb(rows)

AUDIO_MAX = 45 * 1024 * 1024  # keep audio under the Telegram send limit

def _shrink_audio(path):
    """Owner order 2026-12-09 («وزي ثقيل خففو»): if an audio file is too
    heavy to send, re-encode it at a bitrate fitted to its duration so
    it lands under AUDIO_MAX instead of failing the download."""
    try:
        if os.path.getsize(path) <= AUDIO_MAX or not shutil.which("ffmpeg"):
            return path
        dur = 0.0
        if shutil.which("ffprobe"):
            r = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                                "format=duration", "-of", "csv=p=0", path],
                               capture_output=True, text=True, timeout=30)
            dur = float((r.stdout or "0").strip() or 0)
        kbps = int(AUDIO_MAX * 8 / dur / 1000) if dur > 0 else 48
        kbps = max(32, min(128, kbps))
        out = os.path.splitext(path)[0] + ".lite.mp3"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn",
                        "-c:a", "libmp3lame", "-b:a", f"{kbps}k", out],
                       timeout=1200, check=True)
        if os.path.exists(out) and os.path.getsize(out) < os.path.getsize(path):
            try:
                os.remove(path)
            except OSError:
                pass
            return out
    except Exception as e:
        print("audio shrink failed:", e, flush=True)
    return path

def download_media(url, quality):
    """Download via yt-dlp into DOWNLOAD_DIR. quality is "360p".."1080p",
    "Audio" or "Best" (TikTok direct). Returns file path. Raises on failure."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    stamp = uuid.uuid4().hex[:12]
    outtmpl = os.path.join(DOWNLOAD_DIR, f"{stamp}.%(ext)s")
    if quality == "Audio":
        opts = dict(BASE_YDL_OPTS, format="bestaudio/best", outtmpl=outtmpl)
        if shutil.which("ffmpeg"):
            opts["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "128",
            }]
    elif quality == "Best":
        opts = dict(BASE_YDL_OPTS, format="bv*+ba/b/best",
                    outtmpl=outtmpl, merge_output_format="mp4")
    else:
        h = quality_height(quality)
        # Most sites (YouTube first) serve split video-only + audio-only
        # formats; a plain "best[ext=mp4]" matches nothing there. Merge
        # best-video + best-audio instead, then fall back step by step.
        fmt = (f"bv*[height<={h}]+ba/b[height<={h}]/bv*+ba/b"
               if h else "bv*+ba/b")
        opts = dict(BASE_YDL_OPTS, format=fmt, outtmpl=outtmpl,
                    merge_output_format="mp4")
    if _IG_COOKIES_FILE and "instagram." in (url or ""):
        opts["cookiefile"] = _IG_COOKIES_FILE
    attempts, sleeps = _retry_plan(url)
    clients = _YT_CLIENTS if _is_youtube_url(url) else [(None, True, False)] * attempts
    last = None
    for attempt, (client, _cookies, _tor) in enumerate(clients):
        if _tor and not _ensure_tor():
            continue
        try:
            with _ydl(_yt_opts(opts, client, _cookies, _tor)) as ydl:
                info = ydl.extract_info(url, download=True)
                path = ydl.prepare_filename(info)
            break
        except Exception as e:
            last = e
            if attempt < len(clients) - 1 and (_is_transient(e) or _yt_format_error(e)):
                print("download retry", attempt + 1, client, "for", url, ":", e, flush=True)
                if _tor:
                    _tor_newnym()
                if _is_transient(e):
                    time.sleep(sleeps[min(attempt, len(sleeps) - 1)])
                continue
            raise
    else:
        raise last
    if quality == "Audio" and shutil.which("ffmpeg"):
        mp3 = os.path.splitext(path)[0] + ".mp3"
        if os.path.exists(mp3):
            path = mp3
    if not os.path.exists(path):  # merged file may have a different extension
        for name in os.listdir(DOWNLOAD_DIR):
            if name.startswith(stamp):
                path = os.path.join(DOWNLOAD_DIR, name)
                break
    if quality == "Audio":
        path = _shrink_audio(path)
    return path

IMAGE_EXTS = ("jpg", "jpeg", "png", "webp")

def is_image_info(info):
    """True when the post is a photo/picture (Instagram photo posts,
    Pinterest image pins…): no video stream and no audio stream."""
    fmts = info.get("formats") or []
    if not fmts:
        return (info.get("ext") or "").lower() in IMAGE_EXTS
    for f in fmts:
        if f.get("vcodec") not in (None, "none"):
            return False
        if f.get("acodec") not in (None, "none") and (f.get("ext") or "").lower() not in IMAGE_EXTS:
            return False
    return True

def download_image_file(url):
    """Download a photo post via yt-dlp. Returns the local file path."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    stamp = uuid.uuid4().hex[:12]
    outtmpl = os.path.join(DOWNLOAD_DIR, f"{stamp}.%(ext)s")
    opts = dict(BASE_YDL_OPTS, format="best", outtmpl=outtmpl)
    with _ydl(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        path = ydl.prepare_filename(info)
    if not os.path.exists(path):
        for name in os.listdir(DOWNLOAD_DIR):
            if name.startswith(stamp):
                path = os.path.join(DOWNLOAD_DIR, name)
                break
    return path

def deliver_image(chat_id, url, title):
    """Photo post: download the picture and send it (photo when small
    enough, document otherwise). Cache-aware via Telegram file_id."""
    cache = load_cache()
    ckey = f"{url}|Image"
    cached = cache.get(ckey)
    if cached and cached.get("file_id"):
        method = "sendPhoto" if cached.get("kind") == "photo" else "sendDocument"
        field = "photo" if method == "sendPhoto" else "document"
        try:
            api(method, {"chat_id": chat_id, field: cached["file_id"],
                         "caption": f"🍿 {title}"[:1024]})
            bump_downloads()
            return True
        except Exception as e:
            print("cached image send failed, redownloading:", e, flush=True)
            cache.pop(ckey, None)
            save_cache(cache)
    path = None
    try:
        path = download_image_file(url)
        size = os.path.getsize(path)
        ext = os.path.splitext(path)[1].lstrip(".").lower()
        as_photo = size <= 10 * 1024 * 1024 and ext in IMAGE_EXTS
        method, field, kind = ("sendPhoto", "photo", "photo") if as_photo else ("sendDocument", "document", "document")
        with open(path, "rb") as fh:
            res = api(method, {"chat_id": chat_id, "caption": f"🍿 {title}"[:1024]},
                      timeout=300, files={field: fh})
        msg = res.get("result") or {}
        fid = None
        if kind == "photo" and msg.get("photo"):
            fid = msg["photo"][-1].get("file_id")
        elif msg.get("document"):
            fid = msg["document"].get("file_id")
        if fid:
            cache = load_cache()
            cache[ckey] = {"file_id": fid, "kind": kind}
            save_cache(cache)
        bump_downloads()
        return True
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

# ------------------------------------------------------------- TikTok fallback

def tikwm_fetch(url):
    """tikwm.com API — fallback route for TikTok when yt-dlp is blocked
    or times out. Returns the data dict (play / hdplay / music / id)."""
    r = requests.get("https://www.tikwm.com/api/",
                     params={"url": url, "hd": 1},
                     headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                     timeout=30)
    r.raise_for_status()
    return (r.json() or {}).get("data") or {}

def download_direct(file_url, ext):
    """Stream a direct media URL to a local file. Returns the path."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex[:12]}.{ext}")
    with requests.get(file_url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                      timeout=120, stream=True) as r:
        r.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in r.iter_content(chunk_size=1 << 16):
                if chunk:
                    fh.write(chunk)
    return path

def send_downloaded_file(chat_id, path, quality, caption=None):
    """Upload a local file; returns (kind, file_id) or None if too big."""
    size = os.path.getsize(path)
    if size > MAX_FILE_SIZE:
        return None
    if quality == "Audio":
        method, field, kind = "sendAudio", "audio", "audio"
    else:
        method, field, kind = "sendVideo", "video", "video"
    params = {"chat_id": chat_id, "supports_streaming": "true"}
    if caption:
        params["caption"] = caption[:1000]
    with open(path, "rb") as fh:
        res = api(method, params, timeout=300, files={field: fh})
    msg = res.get("result") or {}
    sent = msg.get(kind) or msg.get("document") or {}
    return kind, sent.get("file_id")

def send_by_file_id(chat_id, kind, file_id, caption=None):
    method = "sendAudio" if kind == "audio" else "sendVideo"
    p = {"chat_id": chat_id, kind: file_id}
    if caption:
        p["caption"] = caption[:1000]
    return api(method, p)

def deliver(chat_id, url, quality, caption=None):
    """Cache-aware download + send. Returns True on success.
    Cache key is url|quality ("Best" for the TikTok direct video)."""
    cache = load_cache()
    ckey = f"{url}|{quality}"
    cached = cache.get(ckey)
    if cached and cached.get("file_id"):
        try:
            send_by_file_id(chat_id, cached.get("kind", "video"),
                            cached["file_id"], caption)
            bump_downloads()
            return True
        except Exception as e:
            print("cached send failed, redownloading:", e, flush=True)
            cache.pop(ckey, None)
            save_cache(cache)
    path = None
    try:
        path = download_media(url, quality)
        got = send_downloaded_file(chat_id, path, quality, caption)
        if not got:
            return False
        kind, file_id = got
        if file_id:
            cache = load_cache()
            cache[ckey] = {"file_id": file_id, "kind": kind}
            save_cache(cache)
        bump_downloads()
        return True
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

# ---------------------------------------------------------------- platform routing

URL_RE = re.compile(r"https?://[^\s]+", re.IGNORECASE)

def platform_of(url):
    """'youtube' | 'instagram' | 'tiktok' | 'pinterest' | None.
    Domain check only, per the live-inspected supported set."""
    try:
        host = urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return None
    host = host.split("@")[-1].split(":")[0]
    if host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com"):
        return "youtube"
    if host == "instagram.com" or host.endswith(".instagram.com"):
        return "instagram"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if (host == "pin.it" or host == "pinterest.com"
            or host.startswith("pinterest.") or ".pinterest." in host):
        return "pinterest"
    return None

# ---------------------------------------------------------------- flows

def pinterest_image_fallback(chat_id, url):
    """Pinterest PHOTO pins: yt-dlp's extractor fails them with
    "No video formats found" (owner report 2026-12-09: «حتا صورة»).
    Fall back to the pin page's og:image and send it as a picture,
    cached by file_id like deliver_image."""
    try:
        hdr = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/124.0 Safari/537.36"}
        r = requests.get(url, headers=hdr, timeout=45)
        r.raise_for_status()
        html = r.text
        m = re.search(r'<meta[^>]*property="og:image"[^>]*>', html)
        img = None
        if m:
            cm = re.search(r'content="([^"]+)"', m.group(0))
            if cm:
                img = cm.group(1)
        if not img:
            return False
        tm = re.search(r'<meta[^>]*property="og:title"[^>]*>', html)
        title = "Pinterest"
        if tm:
            cm = re.search(r'content="([^"]+)"', tm.group(0))
            if cm and cm.group(1).strip():
                title = cm.group(1).strip()
        cands = []
        big = re.sub(r"/\d+x/", "/1200x/", img)
        if big != img:
            cands.append(big)
        cands.append(img)
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        path = None
        for cand in cands:
            try:
                ir = requests.get(cand, headers=hdr, timeout=45)
                if ir.status_code == 200 and "image" in (ir.headers.get("Content-Type") or ""):
                    ext = cand.rsplit(".", 1)[-1].split("?")[0].lower()
                    if ext not in IMAGE_EXTS:
                        ext = "jpg"
                    path = os.path.join(DOWNLOAD_DIR, f"pin_{uuid.uuid4().hex[:10]}.{ext}")
                    with open(path, "wb") as fh:
                        fh.write(ir.content)
                    break
            except Exception:
                continue
        if not path:
            return False
        try:
            size = os.path.getsize(path)
            ext = os.path.splitext(path)[1].lstrip(".").lower()
            as_photo = size <= 10 * 1024 * 1024 and ext in IMAGE_EXTS
            method, field, kind = (("sendPhoto", "photo", "photo") if as_photo
                                   else ("sendDocument", "document", "document"))
            with open(path, "rb") as fh:
                res = api(method, {"chat_id": chat_id, "caption": f"🍿 {title}"[:1024]},
                          timeout=300, files={field: fh})
            msg = res.get("result") or {}
            fid = None
            if kind == "photo" and msg.get("photo"):
                fid = msg["photo"][-1].get("file_id")
            elif msg.get("document"):
                fid = msg["document"].get("file_id")
            if fid:
                cache = load_cache()
                cache[f"{url}|Image"] = {"file_id": fid, "kind": kind}
                save_cache(cache)
            bump_downloads()
            return True
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    except Exception as e:
        print("pinterest image fallback failed:", e, flush=True)
        return False

PIN_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/124.0 Safari/537.36"}

def _pin_meta(html, prop):
    m = re.search(r'<meta[^>]*property="og:%s"[^>]*>' % prop, html)
    if m:
        cm = re.search(r'content="([^"]*)"', m.group(0))
        if cm:
            return cm.group(1)
    return None

def parse_pin_page(html):
    """Video/photo data straight from the pin page's own JSON — the
    yt-dlp Pinterest metadata API cuts connections in bursts through
    this egress while the page itself loads fine (owner report
    2026-12-09: downloads took minutes of retries)."""
    mp4s = {}
    for m in re.finditer(r'"videoList(\d+)P"', html):
        seg = html[m.end():m.end() + 600]
        um = re.search(r'"url":"(https://v1\.pinimg\.com/videos/iht/expMp4/[^"]+\.mp4)"', seg)
        if um:
            mp4s[f"{m.group(1)}p"] = um.group(1)
    if not mp4s:
        for um in re.finditer(r'(https://v1\.pinimg\.com/videos/iht/expMp4/[^"\\]+?_(\d+)w\.mp4)', html):
            mp4s[f"{um.group(2)}p"] = um.group(1)
    hm = re.search(r'(https://v1\.pinimg\.com/videos/iht/hls/[^"\\]+?\.m3u8)', html)
    return {"mp4s": mp4s, "hls": hm.group(1) if hm else None,
            "image": _pin_meta(html, "image"), "title": _pin_meta(html, "title")}

def _download_file(url, ext):
    """Stream a direct file (Pinterest expMp4) to DOWNLOAD_DIR."""
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex[:12]}.{ext}")
    last = None
    for attempt in range(3):
        try:
            with requests.get(url, headers=PIN_UA, stream=True, timeout=120) as r:
                r.raise_for_status()
                with open(path, "wb") as fh:
                    for chunk in r.iter_content(1 << 20):
                        fh.write(chunk)
            return path
        except Exception as e:
            last = e
            print("direct download retry", attempt + 1, ":", e, flush=True)
            time.sleep(3)
    raise last

def do_download_direct(chat_id, ditem, quality, title):
    """Download+send for a PENDING_DIRECT (Pinterest page-first) entry."""
    path = None
    try:
        if ditem["kind"] == "hls" and quality != "Audio":
            variants = ditem.get("variants") or {}
            if not variants:
                return False
            want = int(quality.rstrip("p")) if quality.rstrip("p").isdigit() else max(variants)
            le = [h for h in variants if h <= want]
            pick = max(le) if le else min(variants)
            os.makedirs(DOWNLOAD_DIR, exist_ok=True)
            path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex[:12]}.mp4")
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", variants[pick]]
            if ditem.get("audio"):
                cmd += ["-i", ditem["audio"], "-map", "0:v:0", "-map", "1:a:0"]
            cmd += ["-c", "copy", "-movflags", "+faststart", path]
            ok_dl = False
            for _try in range(2):
                try:
                    subprocess.run(cmd, timeout=1200, check=True)
                    ok_dl = os.path.exists(path) and os.path.getsize(path) > 0
                    if ok_dl:
                        break
                except Exception as e:
                    print("hls ffmpeg retry:", e, flush=True)
                    time.sleep(3)
            if not ok_dl:
                return False
            got = send_downloaded_file(chat_id, path, quality, caption=title)
            if got:
                bump_downloads()
                return True
            return False
        urls = ditem.get("urls") or {}
        if quality == "Audio":
            src_url = None
            if urls:
                src_url = urls[sorted(urls, key=lambda q: int(q.rstrip("p")))[-1]]
            if src_url:
                path = _download_file(src_url, "mp4")
            elif ditem.get("audio") or ditem.get("variants"):
                best = None
                if ditem.get("variants"):
                    best = ditem["variants"][max(ditem["variants"])]
                src = ditem.get("audio") or best
                os.makedirs(DOWNLOAD_DIR, exist_ok=True)
                path = os.path.join(DOWNLOAD_DIR, f"{uuid.uuid4().hex[:12]}.m4a")
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vn",
                                "-c:a", "libmp3lame", "-b:a", "128k",
                                os.path.splitext(path)[0] + ".mp3"],
                               timeout=1200, check=True)
                path = os.path.splitext(path)[0] + ".mp3"
            else:
                return False
            if not shutil.which("ffmpeg"):
                return False
            if not path.endswith(".mp3"):
                mp3 = os.path.splitext(path)[0] + ".mp3"
                subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn",
                                "-c:a", "libmp3lame", "-b:a", "128k", mp3],
                               timeout=1200, check=True)
                os.remove(path)
                path = mp3
            path = _shrink_audio(path)
            got = send_downloaded_file(chat_id, path, "Audio", caption=title)
        else:
            src_url = urls.get(quality)
            if not src_url and urls:
                src_url = urls[sorted(urls, key=lambda q: int(q.rstrip("p")))[-1]]
            if not src_url:
                return False
            path = _download_file(src_url, "mp4")
            got = send_downloaded_file(chat_id, path, quality, caption=title)
        if got:
            bump_downloads()
            return True
        return False
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass

def pinterest_flow(chat_id, url):
    """Pinterest, page-first: fetch the pin page (fast, reliable) and
    work from its own data. Photo pins send at once; video pins get the
    usual quality picker backed by direct files. Only if the page
    itself cannot be read do we fall back to the yt-dlp picker."""
    try:
        r = requests.get(url, headers=PIN_UA, timeout=45)
        r.raise_for_status()
        page_url = r.url
        data = parse_pin_page(r.text)
    except Exception as e:
        print("pin page fetch failed, yt-dlp fallback:", e, flush=True)
        show_quality_picker(chat_id, url)
        return
    if not data["mp4s"] and not data["hls"]:
        if pinterest_image_fallback(chat_id, url):
            maybe_send_ad(chat_id)
            return
        send_message(chat_id, MEDIA_ERROR)
        return
    pm = re.search(r"/pin/(\d+)", page_url)
    title = data["title"]
    if not title or title.strip().lower() in ("pinterest", "pinterest video"):
        title = f"Pinterest video #{pm.group(1)}" if pm else "Pinterest video"
    sid = media_sid(url)
    if data["mp4s"]:
        labels = sorted(data["mp4s"], key=lambda q: int(q.rstrip("p")))
        PENDING_DIRECT[sid] = {"kind": "mp4", "title": title, "page": page_url,
                               "urls": data["mp4s"]}
        qualities = labels + ["Audio"]
    else:
        variants, audio_url = {}, None
        for _try in range(2):
            try:
                pr = requests.get(data["hls"], headers=PIN_UA, timeout=30)
                lines = pr.text.splitlines()
                for i, ln in enumerate(lines):
                    if ln.startswith("#EXT-X-MEDIA") and "TYPE=AUDIO" in ln:
                        um = re.search(r'URI="([^"]+)"', ln)
                        if um:
                            audio_url = urllib.parse.urljoin(data["hls"], um.group(1))
                    elif ln.startswith("#EXT-X-STREAM-INF") and i + 1 < len(lines):
                        rm = re.search(r"RESOLUTION=\d+x(\d+)", ln)
                        if rm:
                            variants[int(rm.group(1))] = urllib.parse.urljoin(
                                data["hls"], lines[i + 1].strip())
                if variants:
                    break
            except Exception as e:
                print("pin playlist fetch retry:", e, flush=True)
                time.sleep(3)
        labels = [f"{h}p" for h in QUALITIES if h in variants]
        if not labels:
            labels = ["Best"]
            if not variants:
                variants = {0: data["hls"]}
        PENDING_DIRECT[sid] = {"kind": "hls", "title": title, "page": page_url,
                               "hls": data["hls"], "variants": variants,
                               "audio": audio_url}
        qualities = labels + ["Audio"]
    caption = f"🍿 {title}"
    markup = quality_kb(sid, qualities)
    sent = False
    if data["image"]:
        try:
            api("sendPhoto", {"chat_id": chat_id, "photo": data["image"],
                              "caption": caption[:1024], "reply_markup": markup})
            sent = True
        except Exception as e:
            print("pin thumb send failed:", e, flush=True)
    if not sent:
        send_message(chat_id, caption, markup=markup)

def instagram_photo_fallback(chat_id, url):
    """Instagram PHOTO posts: yt-dlp errors "There is no video in this
    post" on the logged-out shell, but the classic
    /p/<code>/media/?size=l endpoint still serves the full-size photo
    with no login (verified live 2026-12-09 on the owner's own link).
    Video posts/reels are NOT covered — those stay behind the login
    wall until a session is configured."""
    m = re.search(r"instagram\.com/(?:p|reel|reels)/([A-Za-z0-9_-]+)", url or "")
    if not m:
        return False
    code = m.group(1)
    try:
        r = requests.get(f"https://www.instagram.com/p/{code}/media/?size=l",
                         headers=PIN_UA, timeout=45)
        if r.status_code != 200 or "image" not in (r.headers.get("Content-Type") or ""):
            return False
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        ext = "jpg" if "png" not in (r.headers.get("Content-Type") or "") else "png"
        path = os.path.join(DOWNLOAD_DIR, f"ig_{uuid.uuid4().hex[:10]}.{ext}")
        with open(path, "wb") as fh:
            fh.write(r.content)
        try:
            size = os.path.getsize(path)
            as_photo = size <= 10 * 1024 * 1024
            method, field, kind = (("sendPhoto", "photo", "photo") if as_photo
                                   else ("sendDocument", "document", "document"))
            with open(path, "rb") as fh:
                res = api(method, {"chat_id": chat_id, "caption": "🍿 Instagram"},
                          timeout=300, files={field: fh})
            msg = res.get("result") or {}
            fid = None
            if kind == "photo" and msg.get("photo"):
                fid = msg["photo"][-1].get("file_id")
            elif msg.get("document"):
                fid = msg["document"].get("file_id")
            if fid:
                cache = load_cache()
                cache[f"{url}|Image"] = {"file_id": fid, "kind": kind}
                save_cache(cache)
            bump_downloads()
            return True
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
    except Exception as e:
        print("instagram photo fallback failed:", e, flush=True)
        return False

def show_quality_picker(chat_id, url):
    """YouTube / Instagram / Pinterest: thumbnail photo, caption
    "🍿 {title}", quality keyboard. No other text is sent."""
    if not ytdlp_available():
        send_message(chat_id, YTDLP_MISSING)
        return
    try:
        info = extract_info(url)
    except Exception as e:
        print("extract failed:", e, flush=True)
        if platform_of(url) == "pinterest" and pinterest_image_fallback(chat_id, url):
            maybe_send_ad(chat_id)
            return
        if platform_of(url) == "instagram" and instagram_photo_fallback(chat_id, url):
            maybe_send_ad(chat_id)
            return
        send_message(chat_id, MEDIA_ERROR)
        return
    if is_image_info(info):
        # Photo post (Instagram picture, Pinterest image pin…): no
        # quality picker — download and send the picture directly.
        try:
            if deliver_image(chat_id, url, info.get("title") or url):
                maybe_send_ad(chat_id)
                return
        except Exception as e:
            print("image deliver failed:", e, flush=True)
        send_message(chat_id, MEDIA_ERROR)
        return
    title = info.get("title") or url
    thumb = info.get("thumbnail")
    qualities = available_qualities(info)
    sid = media_sid(url)
    PENDING_MEDIA[sid] = {"url": info.get("webpage_url") or url,
                          "title": title, "qualities": qualities}
    caption = f"🍿 {title}"
    markup = quality_kb(sid, qualities)
    sent = False
    if thumb:
        try:
            api("sendPhoto", {"chat_id": chat_id, "photo": thumb,
                              "caption": caption[:1024],
                              "reply_markup": markup})
            sent = True
        except Exception as e:
            print("sendPhoto thumb failed:", e, flush=True)
    if not sent:
        send_message(chat_id, caption, markup=markup)

def do_download(chat_id, sid, quality, message_id=None, is_photo=False):
    """Quality tap: FIRST edit the picker message (caption becomes
    "🍿 {title}\\n🔗 {url}\\n📺 {quality}", keyboard removed), THEN
    download and send the file as a new message."""
    item = PENDING_MEDIA.get(sid)
    ditem = PENDING_DIRECT.get(sid)
    if not item and not ditem:
        send_message(chat_id, MEDIA_ERROR)
        return
    if item:
        url, title = item["url"], item["title"]
    else:
        url, title = ditem["page"], ditem["title"]
    if message_id:
        tail = "🎶 Audio" if quality == "Audio" else f"📺 {quality}"
        new_caption = f"🍿 {title}\n🔗 {url}\n{tail}"
        try:
            if is_photo:
                api("editMessageCaption", {"chat_id": chat_id,
                                           "message_id": message_id,
                                           "caption": new_caption[:1024]})
            else:
                api("editMessageText", {"chat_id": chat_id,
                                        "message_id": message_id,
                                        "text": new_caption})
        except Exception as e:
            print("picker edit failed:", e, flush=True)
    status_id = send_status(chat_id)
    ok = False
    try:
        if ditem is not None:
            PENDING_DIRECT.pop(sid, None)
            ok = do_download_direct(chat_id, ditem, quality, title)
        else:
            ok = deliver(chat_id, url, quality, caption=title)
    except Exception as e:
        print("download failed:", e, flush=True)
    finally:
        del_status(chat_id, status_id)
    if ok:
        maybe_send_ad(chat_id)
    else:
        send_message(chat_id, MEDIA_ERROR)

def tiktok_flow(chat_id, url):
    """TikTok: NO quality picker. The video is sent directly (best
    quality, no caption), then a second message whose text is exactly
    the TikTok video ID with [Play audio | Download] buttons."""
    if not ytdlp_available():
        send_message(chat_id, YTDLP_MISSING)
        return
    try:
        info = extract_info(url)
    except Exception as e:
        print("tiktok extract failed:", e, flush=True)
        tiktok_flow_tikwm(chat_id, url)
        return
    resolved = info.get("webpage_url") or url
    video_id = str(info.get("id") or "")
    if not video_id:
        m = re.search(r"/video/(\d+)", resolved)
        video_id = m.group(1) if m else ""
    if not video_id:
        tiktok_flow_tikwm(chat_id, url)
        return
    PENDING_TIKTOK[video_id] = {"url": resolved}
    ok = False
    try:
        ok = deliver(chat_id, resolved, "Best")
    except Exception as e:
        print("tiktok download failed:", e, flush=True)
    if not ok:
        tiktok_flow_tikwm(chat_id, url)
        return
    maybe_send_ad(chat_id)
    markup = kb([[btn("Play audio", f"ta:{video_id}"),
                  btn("Download", f"td:{video_id}")]])
    send_message(chat_id, video_id, markup=markup)

def tiktok_flow_tikwm(chat_id, url):
    """Fallback TikTok flow via the tikwm API (used when yt-dlp is
    blocked/times out): send the no-watermark video directly, then the
    video-ID message with [Play audio | Download], same as the main flow."""
    try:
        data = tikwm_fetch(url)
    except Exception as e:
        print("tikwm fetch failed:", e, flush=True)
        send_message(chat_id, MEDIA_ERROR)
        return
    play = data.get("hdplay") or data.get("play")
    video_id = str(data.get("id") or "")
    if not play or not video_id:
        send_message(chat_id, MEDIA_ERROR)
        return
    PENDING_TIKTOK[video_id] = {"url": url, "music": data.get("music"),
                                "play": play}
    path = None
    got = None
    try:
        path = download_direct(play, "mp4")
        got = send_downloaded_file(chat_id, path, "Best")
    except Exception as e:
        print("tikwm send failed:", e, flush=True)
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass
    if not got:
        send_message(chat_id, MEDIA_ERROR)
        return
    kind, file_id = got
    if file_id:
        cache = load_cache()
        cache[f"{url}|Best"] = {"file_id": file_id, "kind": kind}
        save_cache(cache)
    bump_downloads()
    maybe_send_ad(chat_id)
    markup = kb([[btn("Play audio", f"ta:{video_id}"),
                  btn("Download", f"td:{video_id}")]])
    send_message(chat_id, video_id, markup=markup)

def tiktok_url_for(video_id):
    item = PENDING_TIKTOK.get(video_id)
    if item:
        return item["url"]
    # After a restart the pending map is empty; TikTok resolves by ID.
    return f"https://www.tiktok.com/@-/video/{video_id}"

# ---------------------------------------------------------------- handlers

def handle_channel_post(msg):
    # Auto-reaction in the owner's channel (his orders 2026-12-09): one bot
    # can set only ONE reaction per post, so each of his reactor bots adds
    # one — and the emoji is RANDOM from the channel's available pool on
    # every post, never the same pattern twice, so it does not look like
    # bots (ASTA · Tools7bot · T1 · Music · AllSaver · ADEM).
    try:
        if msg.get("chat", {}).get("id") == -1004467532931:
            import random
            emoji = random.choice(["❤️", "🔥", "👍", "🥰", "👏", "😱", "🤩", "💯", "🤯", "🍓", "😇", "🤗", "😘", "😎", "💘"])
            api("setMessageReaction", {"chat_id": msg["chat"]["id"], "message_id": msg["message_id"],
                                       "reaction": [{"type": "emoji", "emoji": emoji}]})
    except Exception:
        pass



# ---------------------------------------------------------------- quran montage videos
# Owner order 2026-12-12: replace the /subscription menu button with
# «فيديوهات مونتاج قرآن» — nature clips (no text/watermark) served one at a
# time with a تغيير button, never repeating per user; «انتهى» when exhausted.
QURAN_VIDEOS = [
    'coverr-a-barren-desert-4652',
    'coverr-a-big-rock-on-the-beach-6635',
    'coverr-a-breathtaking-view-of-the-horizon-behind-hills-and-trees-5078',
    'coverr-a-desert-in-california-9576',
    'coverr-a-field-above-the-clouds-2256',
    'coverr-a-forest-near-the-sea-6488',
    'coverr-a-frozen-stream-7817',
    'coverr-a-green-leaf-8427',
    'coverr-a-green-mountain-4652',
    'coverr-a-hill-over-the-clouds-7754',
    'coverr-a-majestic-rock-on-a-beach-9068',
    'coverr-a-road-in-lofoten-6663',
    'coverr-a-road-in-norway-4488',
    'coverr-a-road-that-goes-through-a-forest-2028',
    'coverr-a-road-through-the-hills-6377',
    'coverr-a-sand-island-in-the-ocean-5884',
    'coverr-a-sandy-beach-8221',
    'coverr-a-sea-in-sao-vicente-portugal-8538',
    'coverr-a-small-island-4125',
    'coverr-a-spectacular-view-of-the-endless-horizon-4469',
    'coverr-a-stream-in-norway-6095',
    'coverr-a-stream-in-the-glade-9228',
    'coverr-a-tide-of-foamy-waves-4378',
    'coverr-a-trail-in-the-mountains-8373',
    'coverr-a-tropical-beach-681',
    'coverr-a-trunk-of-a-big-tree-5595',
    'coverr-a-view-of-a-river-8460',
    'coverr-a-view-of-nature-4414',
    'coverr-above-a-misty-forest-518',
    'coverr-aerial-panning-shot-of-a-beautiful-valley-1114',
    'coverr-aerial-shot-of-fanal-madeira-island-4824',
    'coverr-aerial-view-of-a-snowy-forest-stream-in-tierra-del-fuego-argentina',
    'coverr-aerial-view-of-mexico-5144',
    'coverr-an-empty-desert-2948',
    'coverr-autumn-forest-9642',
    'coverr-autumn-leaves-on-a-sunny-day-9217',
    'coverr-baga-beach-7317',
    'coverr-bali-beach-3537',
    'coverr-banana-leaves-9278',
    'coverr-barley-crop-field-4381',
    'coverr-beach-5537',
    'coverr-beach-during-sunset-4905',
    'coverr-beach-in-bali-1843',
    'coverr-beach-in-kaikoura-new-zealand-7920',
    'coverr-beach-in-the-evening-2629',
    'coverr-beach-to-the-ocean-170',
    'coverr-beautiful-coastline-3558',
    'coverr-beautiful-forest-in-autumn-5508',
    'coverr-beautiful-mountains-6520',
    'coverr-beautiful-palm-trees-blowing-in-the-wind-1769',
    'coverr-beautiful-rocky-shoreline-8352',
    'coverr-beautiful-scenery-of-an-autumn-forest-4217',
    'coverr-beautiful-sunset-valley-2850',
    'coverr-beautiful-trees-by-the-ocean-9884',
    'coverr-beautiful-valley-at-golden-hour-3055',
    'coverr-big-green-tree-8607',
    'coverr-big-waves-12',
    'coverr-bingin-beach-7324',
    'coverr-bioluminescent-plankton-illuminate-the-waves-on-a-tropical-beach',
    'coverr-blurry-footage-of-autumn-trees-6205',
    'coverr-branch-covered-in-moss-5495',
    'coverr-bull-creek-7744',
    'coverr-bulusan-volcano-natural-park-1669',
    'coverr-calheta-beach-9414',
    'coverr-calm-waves-in-an-ocean-gulf-4513',
    'coverr-calm-waves-on-a-rocky-sea-gulf-4514',
    'coverr-clear-ocean-water-5446',
    'coverr-cliffs-in-portugal-717',
    'coverr-cliffs-on-praia-do-pinh-o-beach-6079',
    'coverr-close-up-of-a-stream-5033',
    'coverr-cloud-timelapse-8383',
    'coverr-clouds-above-a-road-8760',
    'coverr-clouds-in-fanal-madeira-island-4146',
    'coverr-cloudy-beach-2120',
    'coverr-cloudy-day-in-fanal-madeira-island-3143',
    'coverr-cloudy-sky-2765',
    'coverr-cloudy-sunset-near-the-coastline-7150',
    'coverr-coast-in-fanal-madeira-island-1019',
    'coverr-coastline-in-sumatra-5363',
    'coverr-coniferous-forest-9381',
    'coverr-coral-reef-9947',
    'coverr-countryside-in-the-evening-1264',
    'coverr-countryside-landscape-6848',
    'coverr-crystal-clear-sea-water-894',
    'coverr-curvy-mountain-road-9336',
    'coverr-dark-forest-1109',
    'coverr-dead-forest-in-tierra-del-fuego-argentina-6656',
    'coverr-desert-in-california-329',
    'coverr-desert-in-california-3673',
    'coverr-desert-island-7521',
    'coverr-desert-rocks-in-salta-argentina-8208',
    'coverr-desert-view-2798',
    'coverr-deserted-island-1184',
    'coverr-dnipro-river-view-7367',
    'coverr-dried-leaf-2618',
    'coverr-drone-footage-of-waves-at-a-beach-5600',
    'coverr-edge-of-a-rocky-mountain-7100',
    'coverr-eroded-cliffs-on-praia-do-pinh-o-beach-9330',
    'coverr-evergreen-hill-2693',
    'coverr-fanal-madeira-island-7691',
    'coverr-farming-field-50',
    'coverr-farming-fields-2188',
    'coverr-fast-flowing-river-7623',
    'coverr-fields-trees-and-mountains-637',
    'coverr-flowers-and-butterflies-on-a-field-2927',
    'coverr-flowing-water-753',
    'coverr-flying-through-the-clouds-5275',
    'coverr-foamy-ocean-waves-at-night-2122',
    'coverr-foamy-waves-4873',
    'coverr-foggy-forest-8688',
    'coverr-foggy-mountains-in-fanal-madeira-island-5183',
    'coverr-foggy-mountains-in-sao-vicente-portugal-4171',
    'coverr-footpath-in-the-rainforest-9968',
    'coverr-forest-covered-by-a-thick-fog-3180',
    'coverr-forest-covered-in-snow-6321',
    'coverr-forest-in-ger-s-national-park-8003',
    'coverr-forest-in-north-island-nz-8617',
    'coverr-forest-landscape-8507',
    'coverr-from-below-a-tree-4171',
    'coverr-glade-at-sunset-9764',
    'coverr-glade-in-fanal-madeira-island-8331',
    'coverr-golden-dunes-4546',
    'coverr-grass-in-the-wind-4936',
    'coverr-grass-in-the-wind-9118',
    'coverr-green-forest-3334',
    'coverr-green-grass-in-the-forest-1378',
    'coverr-green-leaf-8093',
    'coverr-green-trees-in-the-park-with-a-blue-sky-background-5575',
    'coverr-greenery-by-the-coastline-9096',
    'coverr-greenery-by-the-lake-8523',
    'coverr-grossglockner-mountain-3424',
    'coverr-hot-air-balloons-in-the-sky-8871',
    'coverr-hot-air-balloons-near-mountains-5422',
    'coverr-island-in-the-sea-5236',
    'coverr-jungle-plants-3922',
    'coverr-kitwinan-hills-602',
    'coverr-lake-in-alentejo-portugal-1293',
    'coverr-lake-in-raglan-new-zealand-7639',
    'coverr-lake-landscape-in-salta-argentina-9045',
    'coverr-lake-tekapo-in-new-zealand-424',
    'coverr-landscape-in-california-4605',
    'coverr-landscape-of-sao-vicente-9396',
    'coverr-landscape-of-tierra-del-fuego-argentina-3205',
    'coverr-large-ocean-wave-5169',
    'coverr-large-waves-break-onto-a-rocky-shore-3257',
    'coverr-large-waves-crashing-near-the-coast-5201',
    'coverr-large-waves-crashing-on-the-rocky-shore-8765',
    'coverr-leaf-8718',
    'coverr-lofoten-coast-9227',
    'coverr-lofoten-in-norway-2108',
    'coverr-low-angle-shot-of-a-tall-tree-8280',
    'coverr-low-angled-shot-of-the-trees-against-the-sky-8349',
    'coverr-low-angled-view-of-the-trees-in-summer-6331',
    'coverr-lush-green-mountain-pathway',
    'coverr-matukad-island-8477',
    'coverr-mayon-volcano-8244',
    'coverr-meadow-at-sunset-2723',
    'coverr-mini-waterfall-in-estoril-portugal-261',
    'coverr-misty-landscape-in-fanal-madeira-island-8410',
    'coverr-misty-mountain-road-journey',
    'coverr-misty-mountains-819',
    'coverr-misty-mountains-in-fanal-madeira-island-718',
    'coverr-misty-mountains-in-salta-argentina-8076',
    'coverr-misty-mountains-in-sao-vicente-portugal-3617',
    'coverr-misty-rocks-in-salta-argentina-9955',
    'coverr-moss-and-grass-in-the-forest-1188',
    'coverr-moss-on-a-tree-trunk-4490',
    'coverr-mountain-in-fanal-madeira-island-2755',
    'coverr-mountain-landscape-in-tierra-del-fuego-argentina-7777',
    'coverr-mountain-tops-734',
    'coverr-mountain-tops-9327',
    'coverr-mountains-above-the-clouds-4352',
    'coverr-mountains-covered-in-greenery-6694',
    'coverr-mountains-covered-with-fog-in-fanal-madeira-island-6170',
    'coverr-mountains-in-cordoba-argentina-27',
    'coverr-mountains-in-lake-tekapo-new-zealand-5006',
    'coverr-mountains-in-nevada-3643',
    'coverr-mountains-in-sao-vicente-madeira-island-6890',
    'coverr-mountains-in-sao-vicente-portugal-8437',
    'coverr-mountains-in-senja-9544',
    'coverr-mountains-in-the-fog-2696',
    'coverr-mountains-in-the-mist-in-salta-argentina-4770',
    'coverr-mountains-in-tierra-del-fuego-argentina-8442',
    'coverr-mountains-near-the-sea-6401',
    'coverr-mountains-surrounding-the-river-2439',
    'coverr-muriwai-beach-in-new-zealand-6318',
    'coverr-national-park-in-california-3771',
    'coverr-new-zealand-coast-6388',
    'coverr-ocean-waves-3953',
    'coverr-oceanic-paradise-983',
    'coverr-odessa-beach-7293',
    'coverr-odessa-coast-3088',
    'coverr-over-the-grass-6016',
    'coverr-overlooking-the-mountains-8002',
    'coverr-palm-tree-at-sunset-5006',
    'coverr-palm-tree-beach-8866',
    'coverr-palm-tree-in-the-wind-9005',
    'coverr-palm-tree-landscape-3016',
    'coverr-palm-trees-3096',
    'coverr-palm-trees-at-night-821',
    'coverr-palm-trees-at-twilight-8442',
    'coverr-palm-trees-blowing-in-the-wind-2226',
    'coverr-palm-trees-forests-555',
    'coverr-palm-trees-on-a-desert-island-9759',
    'coverr-palm-trees-on-a-sunny-day-2228',
    'coverr-palms-trees-by-the-coast-632',
    'coverr-panning-shot-of-mountains-1958',
    'coverr-panning-shot-of-trees-6043',
    'coverr-paso-de-cort-s-mountains-4138',
    'coverr-philippine-islands-2985',
    'coverr-piha-beach-5476',
    'coverr-piha-beach-in-new-zealand-8482',
    'coverr-piha-moon-beach-in-new-zealand-2056',
    'coverr-pine-tree-forest-6399',
    'coverr-pine-trees-on-a-mountainside-5839',
    'coverr-pink-beach-at-sunset-2501',
    'coverr-pink-desert-190',
    'coverr-pink-sunset-timelapse-4178',
    'coverr-porto-santo-island-46',
    'coverr-praia-do-pinh-o-beach-4903',
    'coverr-praia-do-pinh-o-beach-8418',
    'coverr-praia-do-pinh-o-coastline-6947',
    'coverr-praia-do-pinh-o-shore-6756',
    'coverr-purple-flowers-in-the-grass-6561',
    'coverr-raglan-beach-in-new-zealand-958',
    'coverr-rain-falling-in-the-forest-9275',
    'coverr-rain-in-a-palm-tree-garden-1143',
    'coverr-rain-on-a-puddle-4247',
    'coverr-rain-on-a-red-flower-6463',
    'coverr-raindrops-on-tree-branches-7585',
    'coverr-rangitoto-island-in-new-zealand-4469',
    'coverr-remnants-of-snow-on-mountains-6750',
    'coverr-rice-field-2717',
    'coverr-ripples-in-the-sea-5345',
    'coverr-river-between-mountains-8046',
    'coverr-river-in-a-forest-3965',
    'coverr-river-in-the-ger-s-national-park-8146',
    'coverr-river-in-the-mountains-3803',
    'coverr-river-surrounded-by-mountains-425',
    'coverr-road-in-california-1634',
    'coverr-road-in-the-forest-8475',
    'coverr-road-in-the-mountains-7132',
    'coverr-road-in-vermont-8779',
    'coverr-road-near-a-field-6275',
    'coverr-road-that-goes-through-the-fields-8172',
    'coverr-road-through-a-palm-tree-forest-8817',
    'coverr-road-through-misty-rocks-in-salta-argentina-9973',
    'coverr-road-through-the-forest-9785',
    'coverr-road-to-the-beach-475',
    'coverr-road-with-a-cloudy-sky-in-the-background-2884',
    'coverr-rock-on-piha-beach-in-new-zealand-7581',
    'coverr-rocks-in-lofoten-3707',
    'coverr-rocks-in-the-water-4713',
    'coverr-rocky-mountains-1692',
    'coverr-rocky-mountains-in-nevada-2862',
    'coverr-rocky-mountains-partially-covered-by-snow-9754',
    'coverr-rocky-river-8609',
    'coverr-rocky-waterfall-9368',
    'coverr-salta-landscape-4456',
    'coverr-sandstone-cliffs-2173',
    'coverr-sao-vicente-in-madeira-8764',
    'coverr-scenic-mountains-and-sea-3027',
    'coverr-slow-motion-waterfall-7808',
    'coverr-slow-waves-9578',
    'coverr-snow-covered-forest-in-tierra-del-fuego-argentina-1704',
    'coverr-snow-covered-mountains-1511',
    'coverr-snow-falling-by-a-river-5197',
    'coverr-snow-falling-by-the-trees-1832',
    'coverr-snow-falling-in-a-forest-2150',
    'coverr-snowy-mountains-1843',
    'coverr-soaring-above-the-clouds-and-mountains',
    'coverr-soaring-through-the-clouds-3750',
    'coverr-steam-from-the-hot-springs-3057',
    'coverr-stones-by-the-waterfall-6017',
    'coverr-stream-next-to-the-road-4482',
    'coverr-sun-rays-coming-through-the-branches-1767',
    'coverr-sun-reflecting-on-the-seawater-8165',
    'coverr-sun-shining-on-palm-trees-6984',
    'coverr-sun-shining-on-the-seawater-7420',
    'coverr-sun-shining-through-a-palm-tree-1441',
    'coverr-sunflower-field-571',
    'coverr-sunlight-shining-through-green-leaves-3256',
    'coverr-sunrise-on-the-beach-9704',
    'coverr-sunrise-over-muriwai-beach-9994',
    'coverr-sunset-in-bali-4090',
    'coverr-sunset-in-indonesia-3381',
    'coverr-sunset-in-moon-beach-new-zealand-7543',
    'coverr-sunset-on-karekare-beach-in-new-zealand-2527',
    'coverr-sunset-over-the-atlantic-ocean-1409',
    'coverr-sunset-over-the-mountains-8528',
    'coverr-surrounded-by-nature-4306',
    'coverr-tall-trees-8800',
    'coverr-the-adriatic-sea-5487',
    'coverr-the-beautiful-coast-6813',
    'coverr-the-coast-next-to-mountains-in-sao-vicente-portugal-2357',
    'coverr-the-incoming-waves-of-the-ocean-gently-splash-onto-the-shore-3079',
    'coverr-the-misty-mountains-7980',
    'coverr-the-mountains-3539',
    'coverr-the-mountains-in-fanal-madeira-island-8568',
    'coverr-the-mountains-in-the-fog-9051',
    'coverr-the-ocean-7381',
    'coverr-the-ocean-in-the-evening-3606',
    'coverr-the-praia-do-pinh-o-coastline-1523',
    'coverr-the-wind-moving-through-some-yellow-autumn-trees-2056',
    'coverr-timelapse-of-clouds-8883',
    'coverr-timelapse-of-hot-air-balloons-3189',
    'coverr-timelapse-of-the-clouds-8020',
    'coverr-top-of-the-trees-6492',
    'coverr-top-view-of-a-stony-coast-9752',
    'coverr-tree-branch-7059',
    'coverr-tree-branch-in-the-desert-3507',
    'coverr-tree-in-the-mist-4598',
    'coverr-tree-reflection-in-the-water-8825',
    'coverr-trees-blowing-in-the-wind-1487',
    'coverr-trees-covered-in-moss-7783',
    'coverr-trees-covered-in-snow-6963',
    'coverr-trees-in-new-zealand-5835',
    'coverr-trees-in-the-misty-forest-442',
    'coverr-trees-on-the-mountains-6503',
    'coverr-trees-with-green-leaves-in-the-park-1669',
    'coverr-tropical-beach-3382',
    'coverr-tropical-beach-with-palm-trees-6441',
    'coverr-tropical-coastline-7966',
    'coverr-valley-in-the-mountains-in-salta-argentina-6806',
    'coverr-valley-with-yellow-grass-in-tierra-del-fuego-argentina-6943',
    'coverr-view-of-a-valley-from-a-hill-7333',
    'coverr-view-of-piha-ocean-1780',
    'coverr-volcano-and-palm-trees-3818',
    'coverr-volcano-beyond-the-trees-3903',
    'coverr-volcano-in-the-distance-2579',
    'coverr-water-droplets-on-a-branch-7524',
    'coverr-water-flowing-in-the-rocks-in-tierra-del-fuego-argentina-148',
    'coverr-water-in-a-secluded-area-4005',
    'coverr-waterfall-in-a-rainforest-8763',
    'coverr-waterfall-in-the-middle-of-the-mountains-8603',
    'coverr-waterfall-in-the-mountains-9060',
    'coverr-waterfall-in-tierra-del-fuego-argentina-2100',
    'coverr-waterfall-near-a-rainbow-9900',
    'coverr-waterfall-near-a-road-6235',
    'coverr-waves-crashing-on-the-rocks-at-sea-160',
    'coverr-waves-crashing-on-the-shore-694',
    'coverr-waves-crashing-together-6456',
    'coverr-waves-hitting-the-cliffs-3795',
    'coverr-waves-in-the-ocean-9488',
    'coverr-waves-in-the-ocean-9927',
    'coverr-waves-splashing-onto-a-rocky-shore-in-the-distance-8530',
    'coverr-winter-forest-in-tierra-del-fuego-argentina-8132',
    'coverr-winter-woods-3670',
    'coverr-woods-covered-by-fog-8066',
    'coverr-yellow-autumn-trees-blowing-in-the-wind-4379',
    'coverr-young-maple-trees-with-yellow-leaves-surround-a-road-6252',
]
QURAN_STATE_PATH = os.path.join(BASE_DIR, "quran_state.json")

def _quran_state():
    st = _load_json(QURAN_STATE_PATH, {"seen": {}, "file_ids": {}})
    if st.get("v") != 3:  # v1 cached 720p GIFs — drop them, keep seen
        st = {"seen": st.get("seen", {}), "file_ids": {}, "v": 3}
    return st

def send_quran_video(chat_id, uid):
    st = _quran_state()
    seen = st["seen"].setdefault(str(uid), [])
    remaining = [s for s in QURAN_VIDEOS if s not in seen]
    if not remaining:
        send_message(chat_id, "انتهى ✅\nلقد شاهدت جميع الفيديوهات")
        return
    import random
    slug = random.choice(remaining)
    seen.append(slug)
    video = st["file_ids"].get(slug) or ("https://cdn.coverr.co/videos/%s/1080p.mp4" % slug)
    try:
        r = api("sendVideo", {"chat_id": chat_id, "video": video,
                "width": 1920, "height": 1080, "supports_streaming": True,
                "caption": "🎬 فيديو مونتاج قرآن",
                "reply_markup": kb([[btn("تغيير 🔄", "quran:next")]])})
        fid = (((r.get("result") or {}).get("video") or {}).get("file_id"))
        if fid:
            st["file_ids"][slug] = fid
    except Exception as e:
        print("quran video failed:", e, flush=True)
        seen.remove(slug)
        send_message(chat_id, "⚠️ حدثت مشكلة، اضغط «تغيير» مرة أخرى",
                     kb([[btn("تغيير 🔄", "quran:next")]]))
    _save_json(QURAN_STATE_PATH, st)

# ---------------------------------------------------------------- ready quran videos
# Owner order 2026-12-13: «ديرله زر في بوت تحميل» — ready-to-publish Quran
# videos (recitation already on them, nature scenery, rounded corners, NO
# text), served one at a time with a تغيير button, never repeating per
# user; «انتهى» when exhausted. Pool = 229 frame-checked TikTok videos
# (@.quran1033 + @b.__7n). First serve downloads watermark-free via
# yt-dlp, then the Telegram file_id is cached in the state file.
READY_QURAN_VIDEOS = [
    'https://www.tiktok.com/@.quran1033/video/7718779839339154696',
    'https://www.tiktok.com/@.quran1033/video/7718696511223172360',
    'https://www.tiktok.com/@.quran1033/video/7718488490291399944',
    'https://www.tiktok.com/@.quran1033/video/7718406907706232082',
    'https://www.tiktok.com/@.quran1033/video/7718330280381009204',
    'https://www.tiktok.com/@.quran1033/video/7717979982768639239',
    'https://www.tiktok.com/@.quran1033/video/7717737369465670964',
    'https://www.tiktok.com/@.quran1033/video/7717608974652149010',
    'https://www.tiktok.com/@.quran1033/video/7717365140152192263',
    'https://www.tiktok.com/@.quran1033/video/7717215054671777031',
    'https://www.tiktok.com/@.quran1033/video/7716999114679979271',
    'https://www.tiktok.com/@.quran1033/video/7716861244572962066',
    'https://www.tiktok.com/@.quran1033/video/7716624304753937672',
    'https://www.tiktok.com/@.quran1033/video/7716487926221262087',
    'https://www.tiktok.com/@.quran1033/video/7716254455099919623',
    'https://www.tiktok.com/@.quran1033/video/7716131236455927047',
    'https://www.tiktok.com/@.quran1033/video/7715891702397013266',
    'https://www.tiktok.com/@.quran1033/video/7715732495823605000',
    'https://www.tiktok.com/@.quran1033/video/7715508658469080327',
    'https://www.tiktok.com/@.quran1033/video/7715345977766448392',
    'https://www.tiktok.com/@.quran1033/video/7715132488741326088',
    'https://www.tiktok.com/@.quran1033/video/7715070660128607496',
    'https://www.tiktok.com/@.quran1033/video/7714982538963356935',
    'https://www.tiktok.com/@.quran1033/video/7714793491196366087',
    'https://www.tiktok.com/@.quran1033/video/7714709113120312584',
    'https://www.tiktok.com/@.quran1033/video/7714609253801037063',
    'https://www.tiktok.com/@.quran1033/video/7714403225658559752',
    'https://www.tiktok.com/@.quran1033/video/7714315680702647560',
    'https://www.tiktok.com/@.quran1033/video/7714235778091568436',
    'https://www.tiktok.com/@.quran1033/video/7714044499932024072',
    'https://www.tiktok.com/@.quran1033/video/7713953283198520584',
    'https://www.tiktok.com/@.quran1033/video/7713869370451414279',
    'https://www.tiktok.com/@.quran1033/video/7713650321934781704',
    'https://www.tiktok.com/@.quran1033/video/7713489779744148737',
    'https://www.tiktok.com/@.quran1033/video/7713314128672083207',
    'https://www.tiktok.com/@.quran1033/video/7713048759482977544',
    'https://www.tiktok.com/@.quran1033/video/7712931575750544658',
    'https://www.tiktok.com/@.quran1033/video/7712786784366677266',
    'https://www.tiktok.com/@.quran1033/video/7712543890812800274',
    'https://www.tiktok.com/@.quran1033/video/7712404460030479623',
    'https://www.tiktok.com/@.quran1033/video/7712194408384630024',
    'https://www.tiktok.com/@.quran1033/video/7712099813784964359',
    'https://www.tiktok.com/@.quran1033/video/7712045279196859656',
    'https://www.tiktok.com/@.quran1033/video/7711805016947903751',
    'https://www.tiktok.com/@.quran1033/video/7711646185169194247',
    'https://www.tiktok.com/@.quran1033/video/7711427694562381064',
    'https://www.tiktok.com/@.quran1033/video/7711277731949890823',
    'https://www.tiktok.com/@.quran1033/video/7711069227825859858',
    'https://www.tiktok.com/@.quran1033/video/7710901716371180818',
    'https://www.tiktok.com/@.quran1033/video/7710683766913535284',
    'https://www.tiktok.com/@.quran1033/video/7710527359673224456',
    'https://www.tiktok.com/@.quran1033/video/7710338199867936007',
    'https://www.tiktok.com/@.quran1033/video/7710188969740324104',
    'https://www.tiktok.com/@.quran1033/video/7709966340169387272',
    'https://www.tiktok.com/@.quran1033/video/7709874439768362248',
    'https://www.tiktok.com/@.quran1033/video/7709788298847276295',
    'https://www.tiktok.com/@.quran1033/video/7709564971910286599',
    'https://www.tiktok.com/@.quran1033/video/7709501438379969799',
    'https://www.tiktok.com/@.quran1033/video/7709416113465003282',
    'https://www.tiktok.com/@.quran1033/video/7709191292923825426',
    'https://www.tiktok.com/@.quran1033/video/7709128739606580488',
    'https://www.tiktok.com/@.quran1033/video/7709049603504590098',
    'https://www.tiktok.com/@.quran1033/video/7708835919767588103',
    'https://www.tiktok.com/@.quran1033/video/7708680733094677767',
    'https://www.tiktok.com/@.quran1033/video/7708452584876526866',
    'https://www.tiktok.com/@.quran1033/video/7708324837462117639',
    'https://www.tiktok.com/@.quran1033/video/7708066217604549896',
    'https://www.tiktok.com/@.quran1033/video/7707966174792781064',
    'https://www.tiktok.com/@.quran1033/video/7707721786980338951',
    'https://www.tiktok.com/@.quran1033/video/7707665033949449479',
    'https://www.tiktok.com/@.quran1033/video/7707559715605171464',
    'https://www.tiktok.com/@.quran1033/video/7707332334462192903',
    'https://www.tiktok.com/@.quran1033/video/7707253711797603636',
    'https://www.tiktok.com/@.quran1033/video/7706963897810537736',
    'https://www.tiktok.com/@.quran1033/video/7706876155705478407',
    'https://www.tiktok.com/@.quran1033/video/7706587705517395208',
    'https://www.tiktok.com/@.quran1033/video/7706512508156202247',
    'https://www.tiktok.com/@.quran1033/video/7706224586651634962',
    'https://www.tiktok.com/@.quran1033/video/7706142223661878546',
    'https://www.tiktok.com/@.quran1033/video/7705845052660092168',
    'https://www.tiktok.com/@.quran1033/video/7705794536974372103',
    'https://www.tiktok.com/@.quran1033/video/7705710218138733842',
    'https://www.tiktok.com/@.quran1033/video/7705492487493766418',
    'https://www.tiktok.com/@.quran1033/video/7705422429430074632',
    'https://www.tiktok.com/@.quran1033/video/7705331962520587528',
    'https://www.tiktok.com/@.quran1033/video/7705122363972537618',
    'https://www.tiktok.com/@.quran1033/video/7705059828233735432',
    'https://www.tiktok.com/@.quran1033/video/7704968574267395329',
    'https://www.tiktok.com/@.quran1033/video/7704737718831484178',
    'https://www.tiktok.com/@.quran1033/video/7704658684609285384',
    'https://www.tiktok.com/@.quran1033/video/7704370243388329224',
    'https://www.tiktok.com/@.quran1033/video/7704284958378003719',
    'https://www.tiktok.com/@.quran1033/video/7704019533895765256',
    'https://www.tiktok.com/@.quran1033/video/7703907703147613447',
    'https://www.tiktok.com/@.quran1033/video/7703632296963804423',
    'https://www.tiktok.com/@.quran1033/video/7703544281562123538',
    'https://www.tiktok.com/@.quran1033/video/7703266336281169170',
    'https://www.tiktok.com/@.quran1033/video/7703123253354663175',
    'https://www.tiktok.com/@.quran1033/video/7702918183543426312',
    'https://www.tiktok.com/@.quran1033/video/7702743640656858376',
    'https://www.tiktok.com/@.quran1033/video/7702524745694072072',
    'https://www.tiktok.com/@.quran1033/video/7702457269455310087',
    'https://www.tiktok.com/@.quran1033/video/7702371617170623751',
    'https://www.tiktok.com/@.quran1033/video/7702154983948471558',
    'https://www.tiktok.com/@.quran1033/video/7702084625148939538',
    'https://www.tiktok.com/@.quran1033/video/7702020893660286226',
    'https://www.tiktok.com/@.quran1033/video/7701761517590449414',
    'https://www.tiktok.com/@.quran1033/video/7701689397757873415',
    'https://www.tiktok.com/@.quran1033/video/7701397490775461128',
    'https://www.tiktok.com/@.quran1033/video/7701320273953410322',
    'https://www.tiktok.com/@.quran1033/video/7701031841012206856',
    'https://www.tiktok.com/@.quran1033/video/7700940096001854727',
    'https://www.tiktok.com/@.quran1033/video/7700662721573866759',
    'https://www.tiktok.com/@.quran1033/video/7700601080316464402',
    'https://www.tiktok.com/@.quran1033/video/7700512116238814482',
    'https://www.tiktok.com/@.quran1033/video/7700301176071326994',
    'https://www.tiktok.com/@.quran1033/video/7700230881838976274',
    'https://www.tiktok.com/@.quran1033/video/7699174120369474823',
    'https://www.tiktok.com/@.quran1033/video/7699084107564846354',
    'https://www.tiktok.com/@.quran1033/video/7698805728596790546',
    'https://www.tiktok.com/@.quran1033/video/7698713687556705554',
    'https://www.tiktok.com/@.quran1033/video/7698440432514092306',
    'https://www.tiktok.com/@.quran1033/video/7698070779853933832',
    'https://www.tiktok.com/@.quran1033/video/7698013765509336327',
    'https://www.tiktok.com/@.quran1033/video/7697902945148341522',
    'https://www.tiktok.com/@.quran1033/video/7697530205124021520',
    'https://www.tiktok.com/@.quran1033/video/7697325894620220688',
    'https://www.tiktok.com/@.quran1033/video/7697272960930909456',
    'https://www.tiktok.com/@.quran1033/video/7697197091650620680',
    'https://www.tiktok.com/@.quran1033/video/7696940860843379975',
    'https://www.tiktok.com/@.quran1033/video/7696815963882229000',
    'https://www.tiktok.com/@.quran1033/video/7696437362364173586',
    'https://www.tiktok.com/@.quran1033/video/7696233426914905350',
    'https://www.tiktok.com/@.quran1033/video/7696151782447205684',
    'https://www.tiktok.com/@.quran1033/video/7696059647609900295',
    'https://www.tiktok.com/@.quran1033/video/7695880688813329684',
    'https://www.tiktok.com/@.quran1033/video/7695496076823923976',
    'https://www.tiktok.com/@.quran1033/video/7695417792907971848',
    'https://www.tiktok.com/@.quran1033/video/7695318551309094152',
    'https://www.tiktok.com/@.quran1033/video/7695030128157461767',
    'https://www.tiktok.com/@.quran1033/video/7694947368755596545',
    'https://www.tiktok.com/@.quran1033/video/7694765857905364242',
    'https://www.tiktok.com/@.quran1033/video/7694669670682545414',
    'https://www.tiktok.com/@.quran1033/video/7694595375004470546',
    'https://www.tiktok.com/@.quran1033/video/7694370856226524424',
    'https://www.tiktok.com/@.quran1033/video/7694259443839634695',
    'https://www.tiktok.com/@.quran1033/video/7693951091607604487',
    'https://www.tiktok.com/@.quran1033/video/7693609213943188754',
    'https://www.tiktok.com/@.quran1033/video/7693236845055855880',
    'https://www.tiktok.com/@.quran1033/video/7693145560479583495',
    'https://www.tiktok.com/@.quran1033/video/7692868067264761095',
    'https://www.tiktok.com/@.quran1033/video/7692814276020423988',
    'https://www.tiktok.com/@.quran1033/video/7692720071801621778',
    'https://www.tiktok.com/@.quran1033/video/7692541650131848456',
    'https://www.tiktok.com/@.quran1033/video/7692453493109493010',
    'https://www.tiktok.com/@.quran1033/video/7692351232844860690',
    'https://www.tiktok.com/@.quran1033/video/7692142143141432584',
    'https://www.tiktok.com/@.quran1033/video/7692068955774569735',
    'https://www.tiktok.com/@.quran1033/video/7691976847222918418',
    'https://www.tiktok.com/@.quran1033/video/7690631176150650130',
    'https://www.tiktok.com/@.quran1033/video/7690551845923589384',
    'https://www.tiktok.com/@.quran1033/video/7690255463388106036',
    'https://www.tiktok.com/@.quran1033/video/7690156121448926471',
    'https://www.tiktok.com/@.quran1033/video/7689883017900281094',
    'https://www.tiktok.com/@.quran1033/video/7689749309176237330',
    'https://www.tiktok.com/@.quran1033/video/7689543517437316370',
    'https://www.tiktok.com/@.quran1033/video/7689486107053968692',
    'https://www.tiktok.com/@.quran1033/video/7689381739524869383',
    'https://www.tiktok.com/@.quran1033/video/7689162829269716232',
    'https://www.tiktok.com/@.quran1033/video/7689064400388427015',
    'https://www.tiktok.com/@.quran1033/video/7688783835202440449',
    'https://www.tiktok.com/@.quran1033/video/7688690120383352082',
    'https://www.tiktok.com/@.quran1033/video/7688429335652355336',
    'https://www.tiktok.com/@.quran1033/video/7688319157611547912',
    'https://www.tiktok.com/@.quran1033/video/7688031751700073746',
    'https://www.tiktok.com/@.quran1033/video/7687944954383011079',
    'https://www.tiktok.com/@.quran1033/video/7687673337488690439',
    'https://www.tiktok.com/@.quran1033/video/7687512975397244178',
    'https://www.tiktok.com/@.quran1033/video/7687323658590735623',
    'https://www.tiktok.com/@.quran1033/video/7687141323446586632',
    'https://www.tiktok.com/@.quran1033/video/7686926779092684040',
    'https://www.tiktok.com/@.quran1033/video/7686818296372530440',
    'https://www.tiktok.com/@.quran1033/video/7686556421479009544',
    'https://www.tiktok.com/@.quran1033/video/7686465468890172690',
    'https://www.tiktok.com/@.quran1033/video/7686197489656974600',
    'https://www.tiktok.com/@.quran1033/video/7686102998631615751',
    'https://www.tiktok.com/@.quran1033/video/7685834986313747719',
    'https://www.tiktok.com/@.quran1033/video/7685724767168695559',
    'https://www.tiktok.com/@.quran1033/video/7685398322160454930',
    'https://www.tiktok.com/@.quran1033/video/7685088554208202002',
    'https://www.tiktok.com/@.quran1033/video/7684961923296808199',
    'https://www.tiktok.com/@.quran1033/video/7684919336976387335',
    'https://www.tiktok.com/@.quran1033/video/7684690914454834439',
    'https://www.tiktok.com/@.quran1033/video/7684511809440615698',
    'https://www.tiktok.com/@.quran1033/video/7684283291947617543',
    'https://www.tiktok.com/@.quran1033/video/7684203911477087506',
    'https://www.tiktok.com/@.quran1033/video/7683974536777239826',
    'https://www.tiktok.com/@.quran1033/video/7683870123660152071',
    'https://www.tiktok.com/@.quran1033/video/7683599771143015687',
    'https://www.tiktok.com/@.quran1033/video/7683515067056377106',
    'https://www.tiktok.com/@.quran1033/video/7683206973302607111',
    'https://www.tiktok.com/@.quran1033/video/7683130623698980104',
    'https://www.tiktok.com/@.quran1033/video/7682842519327034642',
    'https://www.tiktok.com/@.quran1033/video/7682755211592551688',
    'https://www.tiktok.com/@.quran1033/video/7682473428472876296',
    'https://www.tiktok.com/@.quran1033/video/7682315762551311634',
    'https://www.tiktok.com/@.quran1033/video/7682122764207148296',
    'https://www.tiktok.com/@.quran1033/video/7681974183730973970',
    'https://www.tiktok.com/@.quran1033/video/7681744386522221842',
    'https://www.tiktok.com/@.quran1033/video/7681704605494889736',
    'https://www.tiktok.com/@.quran1033/video/7681585394068016402',
    'https://www.tiktok.com/@.quran1033/video/7681290197560069394',
    'https://www.tiktok.com/@.quran1033/video/7680983606252145927',
    'https://www.tiktok.com/@.quran1033/video/7680887121611083015',
    'https://www.tiktok.com/@.quran1033/video/7680615422218997000',
    'https://www.tiktok.com/@.quran1033/video/7680519364386245895',
    'https://www.tiktok.com/@.quran1033/video/7680243094104673544',
    'https://www.tiktok.com/@.quran1033/video/7680185488178777362',
    'https://www.tiktok.com/@.quran1033/video/7679872101293083911',
    'https://www.tiktok.com/@.quran1033/video/7679735996237352200',
    'https://www.tiktok.com/@.quran1033/video/7679503152021900562',
    'https://www.tiktok.com/@.quran1033/video/7679379212473568519',
    'https://www.tiktok.com/@.quran1033/video/7665415999365205266',
    'https://www.tiktok.com/@.quran1033/video/7663540178883038471',
    'https://www.tiktok.com/@b.__7n/video/7712487694709853460',
    'https://www.tiktok.com/@b.__7n/video/7712113759845747989',
    'https://www.tiktok.com/@b.__7n/video/7711742342843075861',
    'https://www.tiktok.com/@b.__7n/video/7710999097397906708',
    'https://www.tiktok.com/@b.__7n/video/7710620012037410069',
]
READY_STATE_PATH = os.path.join(BASE_DIR, "ready_quran_state.json")

def send_ready_quran_video(chat_id, uid):
    st = _load_json(READY_STATE_PATH, {"seen": {}, "file_ids": {}})
    seen = st["seen"].setdefault(str(uid), [])
    remaining = [u for u in READY_QURAN_VIDEOS if u not in seen]
    if not remaining:
        send_message(chat_id, "انتهى ✅\nلقد شاهدت جميع الفيديوهات")
        return
    url = random.choice(remaining)
    seen.append(url)
    markup = kb([[btn("تغيير 🔄", "ready:next")]])
    fid = st["file_ids"].get(url)
    try:
        if fid:
            r = api("sendVideo", {"chat_id": chat_id, "video": fid,
                    "width": 1280, "height": 720, "supports_streaming": True,
                    "caption": "📿 فيديو قرآن جاهز للنشر",
                    "reply_markup": markup})
        else:
            status_id = send_status(chat_id)
            path = None
            try:
                path = download_media(url, "Best")
                with open(path, "rb") as fh:
                    r = api("sendVideo",
                            {"chat_id": chat_id, "width": "1280",
                             "height": "720", "supports_streaming": "true",
                             "caption": "📿 فيديو قرآن جاهز للنشر",
                             "reply_markup": json.dumps(markup)},
                            timeout=300, files={"video": fh})
            finally:
                del_status(chat_id, status_id)
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        fid = (((r.get("result") or {}).get("video") or {}).get("file_id"))
        if fid:
            st["file_ids"][url] = fid
    except Exception as e:
        print("ready quran video failed:", e, flush=True)
        seen.remove(url)
        send_message(chat_id, "⚠️ حدثت مشكلة، اضغط «تغيير» مرة أخرى", markup)
    _save_json(READY_STATE_PATH, st)

# Forced-subscription gate (owner order 2026-12-12: «هاذ لحاجة لازم تكون
# على قاع البوتات» — a non-subscriber must be stopped on every bot).
# Live getChatMember re-check on EVERY private interaction, so leaving
# the channel blocks the very next message. Owner + his second account
# bypass. @svdzbot is a channel admin, so verification works.
GATE_CHANNEL = "@sofaineroboot"
GATE_NAME = "📚🔍|تطبيقات وأدوات"
GATE_LINK = "https://t.me/sofaineroboot"
_GATE_OWNERS = (8973322722, 6098864857)

def _gate_ok(uid):
    if uid in _GATE_OWNERS:
        return True
    try:
        r = api("getChatMember", {"chat_id": GATE_CHANNEL, "user_id": uid})
        res = r.get("result") or {}
        st = res.get("status")
        return st in ("member", "administrator", "creator") or \
            (st == "restricted" and res.get("is_member"))
    except Exception:
        return False

def _gate_screen(chat_id):
    send_message(
        chat_id,
        "⚠️ يجب عليك الانضمام إلى القناة أولاً:\n"
        f"📢 {GATE_NAME}\n"
        "— بعد الانضمام، اضغط الزر أدناه للتحقق.",
        markup={"inline_keyboard": [
            [{"text": "📢 " + GATE_CHANNEL, "url": GATE_LINK}],
            [{"text": "✅ تحققت من الانضمام", "callback_data": "gate:verify"}],
        ]})

def handle_message(msg):
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    uid = from_user.get("id")
    if chat.get("type") == "private":
        track_user(uid, from_user.get("username"))
    owner = is_owner(uid)
    text = (msg.get("text") or "").strip()
    if chat.get("type") == "private" and not _cooldown_pass(uid):
        if _cooldown_warn_once(uid):
            send_message(chat_id, COOLDOWN_TEXT)
        return
    if not owner and maint_on():
        if chat.get("type") == "private":
            send_message(chat_id, MAINT_TEXT)
        return
    if chat.get("type") == "private" and not _gate_ok(uid):
        _gate_screen(chat_id)
        return

    # Persistent reply-keyboard buttons (private chat, after the gate).
    if chat.get("type") == "private" and text in MAIN_KB_BUTTONS:
        if text == BTN_DOWNLOAD:
            send_message(chat_id, DOWNLOAD_PROMPT, MAIN_KB)
        elif text == BTN_QURAN:
            send_quran_video(chat_id, uid)
        elif text == BTN_READY:
            send_ready_quran_video(chat_id, uid)
        elif text == BTN_HELP:
            send_message(chat_id, HELP_TEXT, MAIN_KB)
        elif text == BTN_CHANNEL:
            send_message(chat_id,
                         f"📢 قناتنا على تيليغرام:\n{GATE_NAME}",
                         kb([[btn("📢 " + GATE_CHANNEL, url=GATE_LINK)]]))
        return

    # Owner broadcast: the message right after /broadcast.
    if owner and uid in PENDING_BROADCAST and text.startswith("/cancel"):
        PENDING_BROADCAST.discard(uid)
        send_message(chat_id, "❌ أُلغيت الإذاعة.")
        return
    if owner and uid in PENDING_BROADCAST and not text.startswith("/"):
        PENDING_BROADCAST.discard(uid)
        users = [u for u in load_users() if int(u) not in (OWNER_ID, SECOND_OWNER_ID)]
        ok = 0
        for u in users:
            try:
                api("copyMessage", {"chat_id": int(u), "from_chat_id": chat_id,
                                    "message_id": msg["message_id"]})
                ok += 1
            except Exception:
                pass
            time.sleep(0.05)
        send_message(chat_id, f"📣 Broadcast sent to {ok} of {len(users)} users.")
        return

    if text.startswith("/start"):
        if chat.get("type") == "private":
            send_message(chat_id, WELCOME, MAIN_KB)
        else:
            send_message(chat_id, WELCOME,
                         kb([[btn("📿 فيديوهات قرآن جاهزة للنشر", "ready:next")]]))
        return
    if text.startswith("/help"):
        if chat.get("type") == "private":
            send_message(chat_id, HELP_TEXT, MAIN_KB)
        else:
            send_message(chat_id, HELP_TEXT)
        return
    if text.startswith("/quran"):
        send_quran_video(chat_id, uid)
        return
    if text.startswith("/ready"):
        send_ready_quran_video(chat_id, uid)
        return
    if text.startswith("/admin"):
        if not owner:
            send_message(chat_id, "⛔ لوحة الأدمن خاصة بصاحب البوت.")
            return
        send_message(chat_id, admin_home_text(), admin_kb())
        return
    if text.startswith("/stats"):
        if not owner:
            send_message(chat_id, STATS_DENIED)
            return
        users = load_users()
        s = load_settings()
        send_message(chat_id,
                     f"📊 Stats\n\n👥 Users: {len(users)}\n"
                     f"⬇️ Downloads: {s.get('downloads', 0)}\n"
                     f"🗄️ Cached files: {len(load_cache())}")
        return
    if text.startswith("/broadcast"):
        if not owner:
            send_message(chat_id, STATS_DENIED)
            return
        reply = msg.get("reply_to_message")
        if reply:  # /broadcast as a reply: copy that message to everyone
            users = [u for u in load_users() if int(u) not in (OWNER_ID, SECOND_OWNER_ID)]
            ok = 0
            for u in users:
                try:
                    api("copyMessage", {"chat_id": int(u), "from_chat_id": chat_id,
                                        "message_id": reply["message_id"]})
                    ok += 1
                except Exception:
                    pass
                time.sleep(0.05)
            send_message(chat_id, f"📣 Broadcast sent to {ok} of {len(users)} users.")
        else:
            PENDING_BROADCAST.add(uid)
            send_message(chat_id, "📣 Send the broadcast message now (text, photo, video… — it will be copied to all users).")
        return

    if not text:
        return  # media-only messages: the original ignores them

    m = URL_RE.search(text)
    if m:
        url = m.group(0)
        status_id = send_status(chat_id)
        try:
            plat = platform_of(url)
            if plat == "tiktok":
                tiktok_flow(chat_id, url)
            elif plat == "pinterest":
                pinterest_flow(chat_id, url)
            else:
            # Every other link goes through yt-dlp (1000+ supported
            # sites: YouTube, Instagram, Facebook, X, Pinterest, Reddit,
            # Vimeo, Dailymotion, SoundCloud…). Photo posts are detected
            # inside the picker flow and sent as pictures. A link yt-dlp
            # cannot handle at all ends in MEDIA_ERROR there.
                show_quality_picker(chat_id, url)
        finally:
            del_status(chat_id, status_id)
    else:
        # Plain text -> trilingual fallback (no music search in v3).
        send_message(chat_id, FALLBACK)

def handle_callback(q):
    data = q.get("data") or ""
    msg = q.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    uid = (q.get("from") or {}).get("id")
    if (msg.get("chat") or {}).get("type") == "private":
        track_user(uid)
    if (msg.get("chat") or {}).get("type") == "private" \
            and not _cooldown_pass(uid, "cb"):
        answer(q["id"], COOLDOWN_TEXT if _cooldown_warn_once(uid, "cb")
               else None)
        return
    if data.startswith("adm:") and chat_id:
        handle_admin_callback(q, chat_id, msg.get("message_id"), data)
        return
    if not is_owner(uid) and maint_on():
        answer(q["id"], "🛠️ Maintenance")
        return
    if data == "gate:verify":
        if _gate_ok(uid):
            answer(q["id"], "✅ تم التحقق بنجاح")
            if (msg.get("chat") or {}).get("type") == "private":
                send_message(chat_id, WELCOME, MAIN_KB)
            else:
                send_message(chat_id, WELCOME,
                             kb([[btn("📿 فيديوهات قرآن جاهزة للنشر", "ready:next")]]))
        else:
            answer(q["id"], "❌ لم تنضم إلى القناة بعد")
        return
    if (msg.get("chat") or {}).get("type") == "private" and not _gate_ok(uid):
        answer(q["id"], "⚠️ اشترك في القناة أولاً")
        _gate_screen(chat_id)
        return
    if data == "quran:next":
        answer(q["id"])
        send_quran_video(chat_id, uid)
        return
    if data == "ready:next":
        answer(q["id"])
        send_ready_quran_video(chat_id, uid)
        return
    if data.startswith("q:"):
        parts = data.split(":", 2)
        if len(parts) == 3:
            _, sid, quality = parts
            answer(q["id"])
            do_download(chat_id, sid, quality,
                        message_id=msg.get("message_id"),
                        is_photo="photo" in msg)
            return
    if data.startswith("ta:"):  # TikTok: Play audio
        video_id = data[3:]
        answer(q["id"])
        status_id = send_status(chat_id)
        ok = False
        try:
            ok = deliver(chat_id, tiktok_url_for(video_id), "Audio")
        except Exception as e:
            print("tiktok audio failed:", e, flush=True)
        if not ok:  # fallback: the music URL captured from tikwm
            item = PENDING_TIKTOK.get(video_id) or {}
            music = item.get("music")
            if music:
                path = None
                try:
                    path = download_direct(music, "mp3")
                    ok = bool(send_downloaded_file(chat_id, path, "Audio"))
                except Exception as e:
                    print("tikwm audio failed:", e, flush=True)
                finally:
                    if path and os.path.exists(path):
                        try:
                            os.remove(path)
                        except OSError:
                            pass
        del_status(chat_id, status_id)
        if not ok:
            send_message(chat_id, MEDIA_ERROR)
        return
    if data.startswith("td:"):  # TikTok: Download (re-send the video)
        video_id = data[3:]
        answer(q["id"])
        status_id = send_status(chat_id)
        ok = False
        try:
            ok = deliver(chat_id, tiktok_url_for(video_id), "Best")
        except Exception as e:
            print("tiktok re-send failed:", e, flush=True)
        if not ok:  # fallback: the direct play URL captured from tikwm
            item = PENDING_TIKTOK.get(video_id) or {}
            play = item.get("play")
            if play:
                path = None
                try:
                    path = download_direct(play, "mp4")
                    ok = bool(send_downloaded_file(chat_id, path, "Best"))
                except Exception as e:
                    print("tikwm re-send failed:", e, flush=True)
                finally:
                    if path and os.path.exists(path):
                        try:
                            os.remove(path)
                        except OSError:
                            pass
        del_status(chat_id, status_id)
        if not ok:
            send_message(chat_id, MEDIA_ERROR)
        return
    answer(q["id"])

# ---------------------------------------------------------------- startup / loop

def apply_startup_branding():
    """Command menu: ONLY /start and /subscription (live-inspected).
    setMyDescription fires only when settings.json apply_branding=true."""
    try:
        api("setMyCommands", {"commands": [
            {"command": "start", "description": "🔄 Start"},
            {"command": "quran", "description": "🎬 فيديوهات مونتاج قرآن"},
            {"command": "ready", "description": "📿 فيديوهات قرآن جاهزة للنشر"},
        ]})
        print("setMyCommands OK", flush=True)
    except Exception as e:
        print("setMyCommands failed:", e, flush=True)
    if load_settings().get("apply_branding"):
        try:
            api("setMyDescription", {"description": BOT_DESCRIPTION})
            print("setMyDescription OK", flush=True)
        except Exception as e:
            print("setMyDescription failed:", e, flush=True)

def main():
    init_persistence()
    apply_startup_branding()
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    offset = 0
    print("All Saver clone v3 polling…", flush=True)
    while True:
        try:
            res = api("getUpdates", {"offset": offset, "timeout": 30,
                                     "allowed_updates": ["message", "callback_query", "channel_post"]},
                      timeout=40)
            for upd in res.get("result", []):
                offset = upd["update_id"] + 1
                try:
                    if "message" in upd:
                        handle_message(upd["message"])
                    elif "callback_query" in upd:
                        handle_callback(upd["callback_query"])
                    elif "channel_post" in upd:
                        handle_channel_post(upd["channel_post"])
                except Exception as e:
                    print("handler error:", e, flush=True)
        except Exception as e:
            print("poll error:", e, flush=True)
            time.sleep(5)

def _health_server():
    # Render free Web Service: tiny health endpoint on $PORT so the
    # service binds a port and an external pinger can keep it awake.
    port = os.environ.get("PORT")
    if not port:
        return
    from http.server import BaseHTTPRequestHandler, HTTPServer
    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        def log_message(self, *a):
            pass
    try:
        HTTPServer(("0.0.0.0", int(port)), _H).serve_forever()
    except Exception as e:
        print("health server error:", e, flush=True)

def _self_keepawake():
    # Guard inside Render itself (2026-12-23): ping own public URL every
    # 30 seconds so the free web service never reaches Render's ~15 min
    # idle spin-down, independent of any external cron/agent.
    # Note: it prevents sleep while running; a service already asleep
    # cannot wake itself, the first request after deploy starts it.
    import urllib.request as _rq
    url = os.environ.get("RENDER_EXTERNAL_URL") or "https://allsaver-render.onrender.com"
    while True:
        time.sleep(30)
        try:
            with _rq.urlopen(url, timeout=30) as r:
                print("self-keepawake ping", r.status, flush=True)
        except Exception as e:
            print("self-keepawake error:", e, flush=True)

if __name__ == "__main__":
    import threading
    threading.Thread(target=_health_server, daemon=True).start()
    threading.Thread(target=_self_keepawake, daemon=True).start()
    main()
