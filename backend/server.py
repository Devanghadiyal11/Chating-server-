"""
Private Couple Chat Server - 2-Person Only
PIN: 1012 (hardcoded, always alive)
Storage: MongoDB (persistent - chats survive server restarts)

Technical Upgrades:
- Server-side Session Authentication & Authorization (Tokens)
- Rate Limiting & Protection
- MongoDB-First Persistence Before Confirmation
- Delivery & Read Acknowledgments (Sent -> Delivered -> Seen)
- Strict Monotonic Server Timestamps & Ordering
- Offline Catch-Up & Reconnect Sync

Couple Features:
- Daily Check-In & Mood Tracker
- Relationship Timeline & Shared Countdowns
- Open-When Letters (Digital Sealed Envelopes)
- Shared Memory Gallery (Live Photos & Voice Memories)
- Live Camera Only (No Gallery)
- Synced Couple Themes & Floating Emojis with Timeout Cooldown
"""

import asyncio
import random
import time
import secrets
import base64
import hashlib
import hmac
import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any
import json

import motor.motor_asyncio
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, HTTPException, Depends, File, UploadFile, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import uvicorn
import os
import sys

# Force UTF-8 output on Windows consoles
if sys.stdout.encoding != 'utf-8':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

# ─────────────────────────────────────────────
# App & Config
# ─────────────────────────────────────────────

PRIVATE_PIN = "1012"
MAX_USERS   = 2  # Strictly 2 people allowed

MONGO_URI = "mongodb+srv://devanghadiyal:dev%40ng%7B8954%7D@cluster0.owtzs.mongodb.net/Chatserver"
DB_NAME   = "Chatserver"
COL_MSGS  = "messages"
COL_CONF  = "settings"
COL_SESS  = "sessions"
COL_EVNT  = "events"
COL_IMGS  = "images"
COL_ACTV  = "activity_patterns"

# ─────────────────────────────────────────────
# State & Caches
# ─────────────────────────────────────────────

mongo_client: Optional[motor.motor_asyncio.AsyncIOMotorClient] = None
db = None
messages_col = None
images_col = None
settings_col = None
sessions_col = None
events_col = None
activity_col = None  # activity_patterns collection

# Active session tokens: token -> {"username": str, "created_at": float}
active_sessions: Dict[str, dict] = {}

# Monotonic timestamp tracker to ensure zero timestamp collisions or reversals
last_monotonic_ms = 0

# Cooldown tracking for Love Nudge
NUDGE_COOLDOWN_SEC = 5.0
last_nudge_times: Dict[str, float] = {}

# Rate limit tracker: key -> [timestamps]
rate_limit_records: Dict[str, List[float]] = {}

# Settings cache
settings_cache: Dict[str, Any] = {
    "anniversary_date": "2024-02-14",
    "disappearing_mode": 0,
    "couple_name": "Our Sweet Space 💕",
    "theme": "rose",
    "cleared_at_ms": 0,
    "cleared_before_seq": 0,
    "cleared_at_iso": None,
}

# In-memory fallbacks & fast lookup caches
memory_messages: List[dict] = []
memory_events: List[dict] = []
memory_images: List[dict] = []
recent_msg_ids: set = set()

# ─────────────────────────────────────────────
# Ephemeral In-Memory Call State (No DB Persistence)
# NOTE: Single-instance requirement — active_call is stored in process memory
# for a single Render instance. Multi-worker / multi-instance deployments would
# require an external shared lock/pub-sub store.
# ─────────────────────────────────────────────
CALL_RING_TIMEOUT_SEC = int(os.getenv("CALL_RING_TIMEOUT_SEC", "45"))
CALL_DISCONNECT_GRACE_SEC = int(os.getenv("CALL_DISCONNECT_GRACE_SEC", "8"))
ALLOWED_CALL_PARTICIPANTS = ("Him", "Her")
call_lock = asyncio.Lock()
active_call: Optional[dict] = None
call_disconnect_tasks: Dict[str, asyncio.Task] = {}

# ─────────────────────────────────────────────
# Activity Pattern Tracking
# ─────────────────────────────────────────────

# Per-user hourly activity counts: {username -> {hour(0-23) -> count}}
activity_hour_counts: Dict[str, Dict[int, int]] = {}
# Unflushed delta counts since last DB write: {username -> {hour(0-23) -> delta}}
_activity_delta_counts: Dict[str, Dict[int, int]] = {}
# Touch tally for batched DB writes (flush every 50 touches per user)
_activity_touch_tally: Dict[str, int] = {}
ACTIVITY_FLUSH_EVERY = 50

# Global version counters for HTTP ETag / 304 Not Modified & cache invalidation
_data_version: int = 1
_settings_version: int = 1
_images_version: int = 1
_activity_version: int = 1
_has_expiring_messages: bool = False
_images_cache: Dict[bool, tuple[int, List[dict]]] = {}  # include_cleared -> (version, encrypted_wire_list)
_turn_cache: Dict[str, tuple[float, List[dict], int, bool]] = {}  # cache_key -> (expires_at, ice_servers, ttl, turn_configured)
_http_session: Optional[requests.Session] = None

def _get_http_session() -> requests.Session:
    global _http_session
    if _http_session is None:
        _http_session = requests.Session()
    return _http_session

def _bump_data_version():
    global _data_version
    _data_version += 1

def _bump_images_version():
    global _images_version
    _images_version += 1
    _images_cache.clear()

# Time-period definitions (hour ranges, label, emoji)
ACTIVITY_PERIODS = [
    ("morning",   list(range(5, 12)),              "Usually active in the morning", "🌅"),
    ("afternoon", list(range(12, 17)),             "Usually active in the afternoon", "☀️"),
    ("evening",   list(range(17, 21)),             "Usually active in the evening", "🌆"),
    ("night",     list(range(21, 24)) + list(range(0, 5)), "Usually active at night", "🌙"),
]

def record_activity_hour(username: str):
    """Increment the in-memory hourly bucket and unflushed delta for the current wall-clock hour."""
    global _activity_version
    hour = datetime.now().hour
    if username not in activity_hour_counts:
        activity_hour_counts[username] = {}
    activity_hour_counts[username][hour] = activity_hour_counts[username].get(hour, 0) + 1
    if username not in _activity_delta_counts:
        _activity_delta_counts[username] = {}
    _activity_delta_counts[username][hour] = _activity_delta_counts[username].get(hour, 0) + 1
    _activity_touch_tally[username] = _activity_touch_tally.get(username, 0) + 1
    _activity_version += 1

def get_activity_pattern(username: str) -> Optional[dict]:
    """
    Analyse hourly counts and return the dominant period.
    Returns None if there is not yet enough data (< 20 total touches).
    """
    counts = activity_hour_counts.get(username, {})
    total = sum(counts.values())
    if total < 20:
        return None  # Not enough data yet

    period_scores: Dict[str, int] = {}
    for name, hours, label, emoji in ACTIVITY_PERIODS:
        period_scores[name] = sum(counts.get(h, 0) for h in hours)

    peak_name = max(period_scores, key=lambda k: period_scores[k])
    # Only surface if the peak period holds at least 30% of all activity
    if period_scores[peak_name] < total * 0.30:
        return None

    for name, hours, label, emoji in ACTIVITY_PERIODS:
        if name == peak_name:
            return {"pattern": peak_name, "label": label, "emoji": emoji, "total_samples": total}
    return None

async def flush_activity_to_db(username: str):
    """Persist only the unflushed hourly delta counts to MongoDB (upsert by username)."""
    if activity_col is None:
        return
    deltas = _activity_delta_counts.pop(username, None)
    if not deltas:
        return
    try:
        inc_ops = {f"hours.{h}": v for h, v in deltas.items() if v > 0}
        if not inc_ops:
            return
        await activity_col.update_one(
            {"_id": username},
            {"$inc": inc_ops, "$set": {"updated_at": datetime.now(timezone.utc).isoformat()}},
            upsert=True
        )
    except Exception as e:
        # Restore deltas on failure so they aren't lost
        existing = _activity_delta_counts.setdefault(username, {})
        for h, v in deltas.items():
            existing[h] = existing.get(h, 0) + v
        print(f"[Activity] DB flush error for {username}: {e}")

# ─────────────────────────────────────────────
# Network Photo Encryption / Storage Decryption
# ─────────────────────────────────────────────
PHOTO_SECRET = os.getenv("PHOTO_ENCRYPTION_SECRET", "couple_secret_key_1012_encrypted_transit")
PHOTO_KEY = hashlib.sha256(PHOTO_SECRET.encode()).digest()
_aesgcm = AESGCM(PHOTO_KEY)

def encrypt_photo(plain_str: Optional[str]) -> Optional[str]:
    """Encrypt photo payload for network transit."""
    if not plain_str or not isinstance(plain_str, str) or plain_str.startswith("enc:v1:"):
        return plain_str
    try:
        iv = os.urandom(12)
        ct = _aesgcm.encrypt(iv, plain_str.encode("utf-8"), None)
        return "enc:v1:" + base64.b64encode(iv + ct).decode("utf-8")
    except Exception as e:
        print(f"[Crypto] Encrypt error: {e}")
        return plain_str

def decrypt_photo(cipher_str: Optional[str]) -> Optional[str]:
    """Decrypt photo from network transit and restore to original form for MongoDB storage."""
    if not cipher_str or not isinstance(cipher_str, str) or not cipher_str.startswith("enc:v1:"):
        return cipher_str
    try:
        raw = base64.b64decode(cipher_str[len("enc:v1:"):])
        if len(raw) <= 12:
            return cipher_str
        iv = raw[:12]
        ct = raw[12:]
        return _aesgcm.decrypt(iv, ct, None).decode("utf-8")
    except Exception as e:
        print(f"[Crypto] Decrypt error: {e}")
        return cipher_str

def get_monotonic_time_ms() -> int:
    global last_monotonic_ms
    now_ms = int(time.time() * 1000)
    if now_ms <= last_monotonic_ms:
        last_monotonic_ms += 1
    else:
        last_monotonic_ms = now_ms
    return last_monotonic_ms

def check_rate_limit(key: str, max_calls: int = 40, period: float = 10.0) -> bool:
    """Sliding window rate limiter. Returns True if allowed, False if exceeded."""
    now = time.time()
    calls = rate_limit_records.get(key, [])
    valid_calls = [t for t in calls if now - t < period]
    if len(valid_calls) >= max_calls:
        return False
    valid_calls.append(now)
    rate_limit_records[key] = valid_calls
    return True

# ─────────────────────────────────────────────
# Background Cleanup
# ─────────────────────────────────────────────

async def cleanup_expired_messages():
    """Background task to prune expired disappearing messages only when needed."""
    global _has_expiring_messages, memory_messages
    while True:
        try:
            await asyncio.sleep(300)  # Check every 5 minutes instead of 60s
            if not _has_expiring_messages and settings_cache.get("disappearing_mode", 0) == 0:
                continue
            now_ms = int(time.time() * 1000)
            if messages_col is not None:
                res = await messages_col.delete_many({
                    "expires_at": {"$ne": None, "$gt": 0, "$lt": now_ms}
                })
                if res.deleted_count > 0:
                    _bump_data_version()
                # Check if any expiring messages remain
                remaining = await messages_col.count_documents(
                    {"expires_at": {"$ne": None, "$gt": 0}},
                    limit=1
                )
                _has_expiring_messages = remaining > 0
            memory_messages = [
                m for m in memory_messages
                if not (m.get("expires_at") and m["expires_at"] < now_ms)
            ]
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[Cleanup] Error pruning expired messages: {e}")

async def keep_alive_ping():
    """Optionally prevent Render Free Tier from spinning down using a lightweight HEAD request."""
    if os.getenv("ENABLE_SELF_PING", "true").strip().lower() == "false":
        return
    server_url = os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SERVER_URL")
    if not server_url:
        return  # Skip self-ping when not running on Render / no external URL configured
    health_url = server_url.rstrip("/") + "/health"
    try:
        await asyncio.sleep(120)
    except asyncio.CancelledError:
        return

    while True:
        try:
            import urllib.request
            req = urllib.request.Request(health_url, method="HEAD", headers={"User-Agent": "RenderKeepAlive/1.0"})
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, lambda: urllib.request.urlopen(req, timeout=10).close())
        except asyncio.CancelledError:
            break
        except Exception as e:
            print(f"[KeepAlive Note] Self-ping status: {e}")

        try:
            await asyncio.sleep(840)  # Ping every 14 minutes (just under Render's 15m idle window)
        except asyncio.CancelledError:
            break

@asynccontextmanager
async def lifespan(app: FastAPI):
    global mongo_client, db, messages_col, images_col, settings_col, sessions_col, events_col, activity_col
    try:
        mongo_client = motor.motor_asyncio.AsyncIOMotorClient(
            MONGO_URI,
            serverSelectionTimeoutMS=5000,
            compressors="zlib",
            maxPoolSize=10,
            minPoolSize=1,
        )
        db = mongo_client[DB_NAME]
        messages_col = db[COL_MSGS]
        images_col = db[COL_IMGS]
        settings_col = db[COL_CONF]
        sessions_col = db[COL_SESS]
        events_col = db[COL_EVNT]
        activity_col = db[COL_ACTV]

        # Safely create indexes without failing if they already exist
        for idx in ["time_ms", "id", "seq", [("time_ms", 1), ("seq", 1)]]:
            try:
                await messages_col.create_index(idx)
            except Exception:
                pass
        for ev_idx in ["seq", "eventId", "createdAt"]:
            try:
                await events_col.create_index(ev_idx)
            except Exception:
                pass
        for img_idx in ["id", "time_ms", "datetime", "soft_deleted"]:
            try:
                await images_col.create_index(img_idx)
            except Exception:
                pass
        print(f"[DB] Connected to MongoDB Atlas - {DB_NAME}")

        # 1. Load persisted settings first (including chat-clear boundary)
        stored_conf = await settings_col.find_one({"_id": "couple_settings"}, {"_id": 0})
        if stored_conf:
            settings_cache.update(stored_conf)

        cleared_seq = settings_cache.get("cleared_before_seq", 0)
        cleared_ms = settings_cache.get("cleared_at_ms", 0)

        # 2. Load post-clear chat history into memory cache (last 100 to save RAM)
        try:
            msg_query: Dict[str, Any] = {
                "soft_deleted": {"$ne": True},
                "seq": {"$gt": cleared_seq},
                "time_ms": {"$gt": cleared_ms},
                "$or": [
                    {"content": {"$regex": r"\S"}},
                    {"image": {"$ne": None, "$ne": ""}},
                    {"audio": {"$ne": None, "$ne": ""}}
                ]
            }
            cursor = messages_col.find(msg_query, {"_id": 0}).sort([("time_ms", -1), ("seq", -1)]).limit(100)

            loaded_msgs = []
            async for doc in cursor:
                loaded_msgs.append(ensure_msg_datetime(doc))
                if "id" in doc:
                    recent_msg_ids.add(doc["id"])
                if "clientMessageId" in doc:
                    recent_msg_ids.add(doc["clientMessageId"])
            loaded_msgs.reverse()
            memory_messages.extend(loaded_msgs)
            print(f"[DB] Restored {len(loaded_msgs)} recent messages into memory cache (cleared_seq={cleared_seq}).")
        except Exception as e:
            print(f"[DB Restore Warning] {e}")

        # Initialize atomic in-memory sequence counter from DB
        try:
            cnt_doc = await db["counters"].find_one({"_id": "message_seq"})
            if cnt_doc and "seq" in cnt_doc:
                current_seq = cnt_doc["seq"]
            else:
                last_ev = await events_col.find_one(sort=[("seq", -1)])
                if last_ev and "seq" in last_ev:
                    current_seq = last_ev["seq"]
        except Exception as e:
            print(f"[Counter Init Warning] {e}")

        # Pre-populate recent message IDs into memory cache for instant deduplication
        try:
            recent_cursor = messages_col.find({}, {"id": 1, "clientMessageId": 1}).sort("time_ms", -1).limit(300)
            async for r_doc in recent_cursor:
                if "id" in r_doc:
                    recent_msg_ids.add(r_doc["id"])
                if "clientMessageId" in r_doc:
                    recent_msg_ids.add(r_doc["clientMessageId"])
        except Exception:
            pass

        # Load sessions from DB
        async for s in sessions_col.find({}):
            active_sessions[s["token"]] = {"username": s["username"], "created_at": s.get("created_at", time.time())}

        # Load persisted activity patterns from MongoDB into memory
        try:
            async for doc in activity_col.find({}):
                uname = doc.get("_id")
                hours_raw = doc.get("hours", {})
                if uname and hours_raw:
                    activity_hour_counts[uname] = {int(h): int(v) for h, v in hours_raw.items()}
            print(f"[Activity] Loaded patterns for: {list(activity_hour_counts.keys())}")
        except Exception as e:
            print(f"[Activity] Could not load patterns: {e}")
    except Exception as e:
        print(f"[DB Warning] Could not connect to MongoDB Atlas: {e}. Running with memory fallback.")

    cleanup_task = asyncio.create_task(cleanup_expired_messages())
    keep_alive_task = asyncio.create_task(keep_alive_ping())
    yield
    cleanup_task.cancel()
    keep_alive_task.cancel()
    if mongo_client:
        mongo_client.close()

app = FastAPI(title="Our Sweet Space 💕 - Couple Server", lifespan=lifespan)

# Compress HTTP responses > 256 bytes to minimize outbound bandwidth
app.add_middleware(GZipMiddleware, minimum_size=256, compresslevel=6)

@app.middleware("http")
async def add_cache_headers_for_uploads(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/uploads/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
    return response

def _etag_matches(request: Request, etag: str) -> bool:
    inm = request.headers.get("if-none-match")
    if not inm:
        return False
    return etag in [tag.strip() for tag in inm.split(",")]

# Allow CORS for Next.js on Vercel or local development
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"^https?:\/\/.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# ─────────────────────────────────────────────
# Room & Presence Hub
# ─────────────────────────────────────────────

def normalize_username(u: Optional[str]) -> str:
    if not u:
        return ""
    u_lower = str(u).strip().lower()
    if u_lower in ["him", "he", "boy", "boyfriend", "hubby"]:
        return "Him"
    if u_lower in ["her", "she", "girl", "girlfriend", "wifey", "hew"]:
        return "Her"
    return str(u).strip().capitalize()

class PrivateRoom:
    """The one and only private couple room — PIN 1012. Always alive."""

    def __init__(self):
        self.connections: Dict[str, WebSocket] = {}   # username -> ws
        self.active_users: Dict[str, float] = {}       # username -> last_seen
        self.last_seen_history: Dict[str, float] = {} # username -> last seen timestamp (persists after offline)
        self.pin = PRIVATE_PIN
        self._last_broadcast_users: Optional[List[str]] = None

    def get_online_users(self) -> List[str]:
        now = time.time()
        online = set()

        # 1. Any user currently holding an active WebSocket connection
        for user, ws in list(self.connections.items()):
            try:
                if ws.client_state.name == "CONNECTED":
                    online.add(normalize_username(user))
                else:
                    self.connections.pop(user, None)
            except Exception:
                online.add(normalize_username(user))

        # 2. Any user active via presence polling / touch within the last 5 seconds
        for user, last_seen in list(self.active_users.items()):
            if now - last_seen < 5.0:
                online.add(normalize_username(user))
            else:
                self.active_users.pop(user, None)

        return sorted(list(online))

    def touch(self, username: str):
        if username and str(username).strip():
            u_norm = normalize_username(username)
            now = time.time()
            self.active_users[u_norm] = now
            self.last_seen_history[u_norm] = now
            # Record activity hour for pattern tracking
            record_activity_hour(u_norm)
            # Flush to DB every ACTIVITY_FLUSH_EVERY touches
            if _activity_touch_tally.get(u_norm, 0) % ACTIVITY_FLUSH_EVERY == 0:
                asyncio.ensure_future(flush_activity_to_db(u_norm))

    def release(self, username: str, ws: Optional[WebSocket] = None):
        if not username:
            return
        u_norm = normalize_username(username)
        # Record last seen before releasing
        self.last_seen_history[u_norm] = time.time()
        # CRITICAL: Only pop if the registered ws matches the disconnecting ws
        # Prevents race condition where closing old socket removes the new active socket
        if ws is None or self.connections.get(u_norm) == ws:
            self.connections.pop(u_norm, None)
            self.active_users.pop(u_norm, None)

    async def broadcast(self, msg: dict, exclude: Optional[str] = None):
        dead = []
        exclude_norm = normalize_username(exclude) if exclude else None
        payload_text = json.dumps(msg, separators=(",", ":"))
        for user, ws in list(self.connections.items()):
            if exclude_norm and normalize_username(user) == exclude_norm:
                continue
            try:
                await ws.send_text(payload_text)
            except Exception:
                dead.append((user, ws))
        for u, w in dead:
            self.release(u, w)

    async def broadcast_users(self, force: bool = False):
        users = self.get_online_users()
        if not force and users == self._last_broadcast_users:
            return
        self._last_broadcast_users = users
        await self.broadcast({
            "type": "users_update",
            "users": users
        })


room = PrivateRoom()

# ─────────────────────────────────────────────
# Authentication & Authorization Helpers
# ─────────────────────────────────────────────

def get_current_user_from_req(request: Request) -> str:
    """Extract authenticated username from Bearer token or fallback query param."""
    auth_header = request.headers.get("Authorization", "")
    token = None
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.query_params.get("token")

    if token and token in active_sessions:
        return active_sessions[token]["username"]

    # Fallback for username param if session is not yet established
    u = request.query_params.get("username")
    if u:
        return u.strip()

    raise HTTPException(status_code=401, detail="Authentication token required or expired.")

def _extract_token_from_request(request: Request) -> Optional[str]:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        tok = auth_header[7:].strip()
        if tok:
            return tok
    tok = request.query_params.get("token")
    return tok.strip() if tok else None

async def get_optional_authenticated_user(request: Request) -> Optional[str]:
    """Resolve authenticated username from session token if present and valid."""
    token = _extract_token_from_request(request)
    if not token:
        return None
    if token not in active_sessions and sessions_col is not None:
        try:
            db_sess = await sessions_col.find_one({"token": token})
            if db_sess and db_sess.get("username"):
                active_sessions[token] = {
                    "username": db_sess["username"],
                    "created_at": db_sess.get("created_at", time.time()),
                }
        except Exception:
            pass
    if token in active_sessions:
        return normalize_username(active_sessions[token]["username"])
    return None

async def require_authenticated_user(request: Request) -> str:
    """Strictly require a valid session token; never trust frontend-supplied sender."""
    user = await get_optional_authenticated_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication token required or expired.")
    return user

def sanitize_deleted_message(doc: dict) -> dict:
    """Ensure a message deleted for everyone never leaks its original content or media."""
    if not doc.get("isDeletedForEveryone"):
        return doc
    clean = dict(doc)
    clean["content"] = ""
    clean["image"] = None
    clean["audio"] = None
    clean["audio_duration"] = None
    clean["reactions"] = {}
    clean["isEdited"] = False
    clean["type"] = "chat"
    return clean

async def find_message_by_id(msg_id: str) -> Optional[dict]:
    """Look up a message by id or clientMessageId in memory or MongoDB."""
    clean_id = (msg_id or "").strip()
    if not clean_id:
        return None
    msg = next(
        (m for m in memory_messages if m.get("id") == clean_id or m.get("clientMessageId") == clean_id),
        None,
    )
    if not msg and messages_col is not None:
        try:
            msg = await messages_col.find_one(
                {"$or": [{"id": clean_id}, {"clientMessageId": clean_id}]},
                {"_id": 0},
            )
        except Exception as e:
            print(f"[DB Error] Finding message {clean_id}: {e}")
    return msg

last_seq_time_ms = int(time.time() * 1000)

def get_next_seq() -> int:
    """Generate strictly monotonic sequence for every chat using time in milliseconds."""
    global last_seq_time_ms
    now_ms = int(time.time() * 1000)
    if now_ms <= last_seq_time_ms:
        last_seq_time_ms += 1
    else:
        last_seq_time_ms = now_ms
    return last_seq_time_ms

async def save_message(msg: dict):
    """Persist message to MongoDB Atlas and memory cache so chat survives rejoin/restart."""
    global memory_messages, _has_expiring_messages
    content = str(msg.get("content", "")).strip()
    if not content and not msg.get("image") and not msg.get("audio"):
        return  # Reject dummy/empty messages
    if msg.get("expires_at"):
        _has_expiring_messages = True
    _bump_data_version()
    if msg.get("image"):
        _bump_images_version()

    # Always ensure photo is decrypted and stored in its original form in storage/MongoDB
    if msg.get("image") and isinstance(msg["image"], str) and msg["image"].startswith("enc:v1:"):
        msg["image"] = decrypt_photo(msg["image"])

    now_ms = int(time.time() * 1000)
    if not msg.get("time_ms"):
        msg["time_ms"] = now_ms
    # Full ISO datetime representation for bulletproof datetime ordering
    if not msg.get("datetime"):
        msg["datetime"] = datetime.fromtimestamp(msg["time_ms"] / 1000.0, tz=timezone.utc).isoformat()
    if not msg.get("created_at"):
        msg["created_at"] = msg["datetime"]
    # Monotonic sequence
    if not msg.get("seq"):
        msg["seq"] = get_next_seq()
    if not msg.get("time"):
        msg["time"] = datetime.now().strftime("%I:%M %p")

    cleared_seq = settings_cache.get("cleared_before_seq", 0)
    cleared_ms = settings_cache.get("cleared_at_ms", 0)
    is_pre_clear = (msg.get("seq", 0) <= cleared_seq) or (msg.get("time_ms", 0) <= cleared_ms)
    if is_pre_clear:
        msg["soft_deleted"] = True
        msg["cleared_from_chat"] = True

    msg_id = msg.get("id")
    if msg_id:
        recent_msg_ids.add(msg_id)
    if msg.get("clientMessageId"):
        recent_msg_ids.add(msg["clientMessageId"])
    if len(recent_msg_ids) > 4000:
        recent_msg_ids.clear()

    # Deduplicate in memory (only post-clear messages stay in active memory)
    existing_idx = next((i for i, m in enumerate(memory_messages) if m.get("id") == msg_id), -1)
    if existing_idx >= 0:
        if is_pre_clear:
            memory_messages.pop(existing_idx)
        else:
            memory_messages[existing_idx] = msg
    elif not is_pre_clear:
        memory_messages.append(msg)
    if len(memory_messages) > 150:
        memory_messages.pop(0)

    # Persist permanently to MongoDB Atlas
    if messages_col is not None and msg_id:
        try:
            doc_to_save = {k: v for k, v in msg.items() if k != "_id"}
            if "soft_deleted" not in doc_to_save:
                doc_to_save["soft_deleted"] = False
            await messages_col.update_one(
                {"id": msg_id},
                {"$set": doc_to_save},
                upsert=True
            )
        except Exception as e:
            print(f"[DB Error] Saving message to MongoDB: {e}")

    # Persist all photos in a dedicated separate 'images' collection in MongoDB Atlas
    if images_col is not None and msg.get("image") and msg_id:
        try:
            image_record = {
                "id": msg_id,
                "clientMessageId": msg.get("clientMessageId") or msg_id,
                "sender": msg.get("sender", "unknown"),
                "image": msg["image"],  # Original decrypted form preserved in storage
                "content": msg.get("content", ""),
                "time_ms": msg.get("time_ms") or int(time.time() * 1000),
                "datetime": msg.get("datetime"),
                "created_at": msg.get("created_at") or msg.get("datetime"),
                "soft_deleted": False,
                "cleared_from_chat": False,
                "updated_at": datetime.now(timezone.utc).isoformat()
            }
            await images_col.update_one(
                {"id": msg_id},
                {"$set": image_record},
                upsert=True
            )
        except Exception as e:
            print(f"[DB Error] Saving photo to images collection: {e}")

    # Maintain in-memory image cache
    if msg.get("image") and msg_id:
        existing_img_idx = next((i for i, im in enumerate(memory_images) if im.get("id") == msg_id), -1)
        mem_img = {
            "id": msg_id,
            "clientMessageId": msg.get("clientMessageId") or msg_id,
            "sender": msg.get("sender", "unknown"),
            "image": msg["image"],
            "content": msg.get("content", ""),
            "time_ms": msg.get("time_ms") or int(time.time() * 1000),
            "datetime": msg.get("datetime"),
            "created_at": msg.get("created_at") or msg.get("datetime"),
            "soft_deleted": False,
            "cleared_from_chat": False,
        }
        if existing_img_idx >= 0:
            memory_images[existing_img_idx] = mem_img
        else:
            memory_images.append(mem_img)
        if len(memory_images) > 300:
            memory_images.pop(0)

def purge_dummy_messages():
    """Purge any empty/whitespace dummy messages from memory caches."""
    global memory_messages, memory_events
    memory_messages = [
        m for m in memory_messages
        if bool(m.get("isDeletedForEveryone")) or bool(str(m.get("content", "")).strip()) or bool(m.get("image")) or bool(m.get("audio"))
    ]
    memory_events = [
        ev for ev in memory_events
        if ev.get("type") != "message.created" or (
            isinstance(ev.get("payload"), dict) and (
                bool(ev["payload"].get("isDeletedForEveryone")) or
                bool(str(ev["payload"].get("content", "")).strip()) or
                bool(ev["payload"].get("image")) or
                bool(ev["payload"].get("audio"))
            )
        )
    ]

def ensure_msg_datetime(doc: dict) -> dict:
    """Ensure message always has full ISO 8601 datetime for exact date+time ordering."""
    if not doc.get("datetime"):
        tms = doc.get("time_ms") or doc.get("seq") or int(time.time() * 1000)
        doc["datetime"] = datetime.fromtimestamp(tms / 1000.0, tz=timezone.utc).isoformat()
    if not doc.get("created_at"):
        doc["created_at"] = doc["datetime"]
    return doc

async def load_messages(since_id: Optional[str] = None, after_seq: Optional[int] = None, limit: int = 2000, viewer: Optional[str] = None) -> List[dict]:
    """Load persistent chat history from MongoDB Atlas with in-memory fast fallback, strictly respecting chat-clear boundary and per-user deletions."""
    now_ms = int(time.time() * 1000)
    cleared_seq = settings_cache.get("cleared_before_seq", 0)
    cleared_ms = settings_cache.get("cleared_at_ms", 0)
    viewer_norm = normalize_username(viewer) if viewer else ""

    effective_after_seq = cleared_seq
    if after_seq is not None:
        effective_after_seq = max(cleared_seq, after_seq)

    def _is_visible(doc: dict) -> bool:
        if viewer_norm:
            deleted_for = [normalize_username(u) for u in (doc.get("deletedFor") or [])]
            if viewer_norm in deleted_for:
                return False
        return bool(doc.get("isDeletedForEveryone")) or bool(str(doc.get("content", "")).strip()) or bool(doc.get("image")) or bool(doc.get("audio"))

    if messages_col is not None:
        try:
            query: Dict[str, Any] = {
                "soft_deleted": {"$ne": True},
                "seq": {"$gt": effective_after_seq},
                "time_ms": {"$gt": cleared_ms},
                "$or": [
                    {"expires_at": None},
                    {"expires_at": {"$gt": now_ms}}
                ]
            }
            if viewer_norm:
                query["deletedFor"] = {"$ne": viewer_norm}
            if since_id:
                since_doc = await messages_col.find_one({"id": since_id}, {"seq": 1, "time_ms": 1})
                if since_doc and "seq" in since_doc:
                    query["seq"] = {"$gt": max(effective_after_seq, since_doc["seq"])}
                elif since_doc and "time_ms" in since_doc:
                    query["time_ms"] = {"$gt": max(cleared_ms, since_doc["time_ms"])}

            if after_seq is not None or since_id:
                cursor = messages_col.find(query, {"_id": 0}).sort([("time_ms", 1), ("seq", 1)]).limit(limit)
                db_msgs = []
                async for doc in cursor:
                    if _is_visible(doc):
                        db_msgs.append(sanitize_deleted_message(ensure_msg_datetime(doc)))
                return db_msgs
            else:
                # Retrieve the most recent post-clear messages up to limit in chronological order
                cursor = messages_col.find(query, {"_id": 0}).sort([("time_ms", -1), ("seq", -1)]).limit(limit)
                db_msgs = []
                async for doc in cursor:
                    if _is_visible(doc):
                        db_msgs.append(sanitize_deleted_message(ensure_msg_datetime(doc)))
                db_msgs.reverse()
                return db_msgs
        except Exception as e:
            print(f"[DB Error] loading messages from MongoDB: {e}")

    # Fallback to memory_messages
    purge_dummy_messages()
    valid_mem = [
        sanitize_deleted_message(ensure_msg_datetime(m)) for m in memory_messages
        if not m.get("soft_deleted")
        and m.get("seq", 0) > effective_after_seq
        and m.get("time_ms", 0) > cleared_ms
        and not (m.get("expires_at") and m["expires_at"] < now_ms)
        and _is_visible(m)
    ]
    if since_id:
        idx = next((i for i, m in enumerate(valid_mem) if m.get("id") == since_id), -1)
        if idx != -1:
            valid_mem = valid_mem[idx + 1:]
    valid_mem.sort(key=lambda x: (x.get("time_ms", 0), x.get("seq", 0), x.get("id", "")))
    return valid_mem[-limit:]

async def save_settings(new_conf: dict):
    global _settings_version
    settings_cache.update(new_conf)
    _settings_version += 1
    if settings_col is not None:
        asyncio.create_task(db_save_settings(settings_cache))

async def db_save_settings(conf: dict):
    try:
        await settings_col.update_one(
            {"_id": "couple_settings"},
            {"$set": conf},
            upsert=True
        )
    except Exception as e:
        print(f"[DB Error] Saving settings: {e}")

async def publish_event(
    event_type: str,
    actor_id: str,
    payload: dict,
    event_id: Optional[str] = None
) -> dict:
    """Unified Event Pipeline: Broadcast immediately to WebSocket, persist to DB in background."""
    if event_type == "message.created":
        content = str(payload.get("content", "")).strip() if isinstance(payload, dict) else ""
        if not content and not payload.get("image") and not payload.get("audio"):
            return {}  # Never publish dummy/empty message events

    seq = payload.get("seq") if isinstance(payload, dict) and payload.get("seq") else get_next_seq()
    now_ms = get_monotonic_time_ms()
    ev_id = event_id or f"ev_{now_ms}_{secrets.token_hex(4)}"

    event_doc = {
        "eventId": ev_id,
        "roomId": "sweet_space",
        "seq": seq,
        "type": event_type,
        "actorId": actor_id,
        "payload": payload,
        "createdAt": now_ms
    }

    memory_events.append(event_doc)
    if len(memory_events) > 300:
        memory_events.pop(0)

    # Persist event to MongoDB Atlas in background
    if events_col is not None:
        try:
            ev_to_save = {k: v for k, v in event_doc.items() if k != "_id"}
            asyncio.create_task(events_col.insert_one(ev_to_save))
        except Exception:
            pass

    # Prepare wire-safe copies with photos encrypted for network transmission
    wire_event_doc = event_doc
    wire_payload = payload
    if event_type == "message.created" and isinstance(payload, dict) and payload.get("image"):
        wire_payload = dict(payload)
        wire_payload["image"] = encrypt_photo(payload["image"])
        wire_event_doc = dict(event_doc)
        wire_event_doc["payload"] = wire_payload

    # 1. IMMEDIATE WebSocket broadcast (0ms wait!)
    # Unified event envelope carries the full payload (no duplicate legacy broadcast)
    envelope = {
        "type": "event",
        "event": wire_event_doc
    }
    await room.broadcast(envelope)

    return event_doc

# ─────────────────────────────────────────────
# Pydantic Models
# ─────────────────────────────────────────────

class JoinRequest(BaseModel):
    pin: str
    username: str

class ChatPayload(BaseModel):
    sender: str
    content: Optional[str] = ""
    image: Optional[str] = None
    audio: Optional[str] = None
    audio_duration: Optional[float] = None
    msg_id: Optional[str] = None
    clientMessageId: Optional[str] = None
    reply_to: Optional[dict] = None
    time_ms: Optional[int] = None

class ReactionPayload(BaseModel):
    msg_id: str
    emoji: str
    sender: str

class NudgePayload(BaseModel):
    sender: str

class EditMessagePayload(BaseModel):
    content: str

class DeleteMessagePayload(BaseModel):
    mode: str

class SettingsPayload(BaseModel):
    anniversary_date: Optional[str] = None
    disappearing_mode: Optional[int] = None
    couple_name: Optional[str] = None
    theme: Optional[str] = None
    cleared_at_ms: Optional[int] = None
    cleared_before_seq: Optional[int] = None

# ─────────────────────────────────────────────
# REST API: Authentication & Sessions
# ─────────────────────────────────────────────

def find_existing_message(msg_id: Optional[str], client_id: Optional[str]) -> Optional[dict]:
    ids = [x for x in [msg_id, client_id] if x]
    if not ids:
        return None
    # Fast-path O(1) set lookup for duplicate detection
    for i in ids:
        if i in recent_msg_ids:
            for m in reversed(memory_messages):
                if m.get("id") == i or m.get("clientMessageId") == i:
                    return m
            return {"id": i, "duplicate": True}
    return None

@app.post("/api/join")
@app.post("/api/login")
async def join_room(req: JoinRequest, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(f"join_{client_ip}", max_calls=15, period=60.0):
        raise HTTPException(status_code=429, detail="Too many login attempts. Please wait.")

    pin = req.pin.strip()
    if pin != PRIVATE_PIN:
        raise HTTPException(status_code=401, detail="Invalid PIN. Access denied.")

    username = req.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required.")

    # Canonicalize to Him or Her on behalf of dynamic usernames
    if username.lower() in ["him", "he", "boy", "boyfriend", "hubby"]:
        username = "Him"
    elif username.lower() in ["her", "she", "girl", "girlfriend", "wifey", "hew"]:
        username = "Her"

    user_lower = username.lower()
    active_users_lower = {s["username"].lower() for s in active_sessions.values()}

    # Strict 2-account couple authorization (Him & Her)
    if len(active_users_lower) >= MAX_USERS and user_lower not in active_users_lower:
        now = time.time()
        for tok, info in list(active_sessions.items()):
            if now - info.get("created_at", 0) > 86400:
                active_sessions.pop(tok, None)

    # Generate cryptographically secure session token
    session_token = secrets.token_urlsafe(32)
    active_sessions[session_token] = {
        "username": username,
        "created_at": time.time()
    }
    if sessions_col is not None:
        try:
            await sessions_col.insert_one({"token": session_token, "username": username, "created_at": time.time()})
        except Exception:
            pass

    room.touch(username)
    return {
        "ok": True,
        "status": "authorized",
        "pin": PRIVATE_PIN,
        "username": username,
        "token": session_token,
        "room_name": settings_cache.get("couple_name", "Our Sweet Space 💕"),
        "settings": settings_cache
    }

# ─────────────────────────────────────────────
# REST API: Messaging & Acknowledgments
# ─────────────────────────────────────────────

@app.get("/health")
@app.get("/api/health")
@app.head("/health")
@app.head("/api/health")
async def health_check():
    """Health endpoint for Render monitoring, UptimeRobot, and self-ping."""
    return {
        "status": "healthy",
        "time": datetime.now(timezone.utc).isoformat(),
        "mongo_connected": messages_col is not None,
        "online_users": room.get_online_users()
    }

@app.get("/api/messages")
async def get_messages(request: Request, response: Response, since_id: Optional[str] = None, after_seq: Optional[int] = None, limit: Optional[int] = 2000, username: Optional[str] = None):
    auth_user = await get_optional_authenticated_user(request)
    viewer = auth_user or (normalize_username(username) if username else None)
    if viewer:
        room.touch(viewer)
    safe_limit = min(max(1, limit or 2000), 5000)

    etag = f'"msg-{_data_version}-{_settings_version}-{viewer or "anon"}-{since_id or ""}-{after_seq if after_seq is not None else ""}-{safe_limit}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

    msgs = await load_messages(since_id=since_id, after_seq=after_seq, limit=safe_limit, viewer=viewer)
    # Encrypt photos for safe transit across the network
    wire_msgs = []
    for m in msgs:
        if m.get("image"):
            m_wire = dict(m)
            m_wire["image"] = encrypt_photo(m["image"])
            wire_msgs.append(m_wire)
        else:
            wire_msgs.append(m)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "messages": wire_msgs,
        "cleared_at_ms": settings_cache.get("cleared_at_ms", 0),
        "cleared_before_seq": settings_cache.get("cleared_before_seq", 0)
    }

@app.post("/api/send")
async def send_message(msg: ChatPayload, request: Request):
    client_ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(f"send_{client_ip}", max_calls=60, period=10.0):
        raise HTTPException(status_code=429, detail="Rate limit exceeded.")

    # Instant in-memory deduplication check (0.001ms)
    existing = find_existing_message(msg.msg_id, msg.clientMessageId)
    if existing:
        return {"status": "ok", "message": existing, "duplicate": True}

    message_id = msg.msg_id or msg.clientMessageId or f"m_{int(time.time()*1000)}_{random.randint(100, 999)}"
    now_ms = get_monotonic_time_ms()
    msg_seq = get_next_seq()

    cleared_seq = settings_cache.get("cleared_before_seq", 0)
    cleared_ms = settings_cache.get("cleared_at_ms", 0)
    is_pre_clear = (msg_seq <= cleared_seq) or (now_ms <= cleared_ms) or (msg.time_ms and msg.time_ms <= cleared_ms)

    # If incoming image from network is encrypted, decrypt to store original form in MongoDB
    raw_image = msg.image
    if raw_image and isinstance(raw_image, str) and raw_image.startswith("enc:v1:"):
        raw_image = decrypt_photo(raw_image)

    msg_type = "chat"
    if raw_image:
        msg_type = "image"
    elif msg.audio:
        msg_type = "audio"

    ttl = settings_cache.get("disappearing_mode", 0)
    expires_at = (now_ms + ttl * 1000) if ttl > 0 else None

    # Check recipient presence for initial delivery status
    online_users = room.get_online_users()
    other_online = any(u.lower() != msg.sender.lower() for u in online_users)
    initial_status = "delivered" if other_online else "sent"

    now_iso = datetime.now(timezone.utc).isoformat()
    chat_item = {
        "id": message_id,
        "clientMessageId": msg.clientMessageId or message_id,
        "type": msg_type,
        "sender": msg.sender,
        "content": msg.content or "",
        "image": raw_image,
        "audio": msg.audio,
        "audio_duration": msg.audio_duration,
        "reply_to": msg.reply_to,
        "timestamp": datetime.now().strftime("%H:%M"),
        "time_ms": now_ms,
        "seq": msg_seq,
        "datetime": now_iso,
        "created_at": now_iso,
        "expires_at": expires_at,
        "status": initial_status,
        "reactions": {}
    }

    if is_pre_clear:
        chat_item["soft_deleted"] = True
        chat_item["cleared_from_chat"] = True

    # Store in memory & MongoDB in original form
    await save_message(chat_item)
    room.touch(msg.sender)

    # Only broadcast to live conversation if created after clear boundary
    if not is_pre_clear:
        await publish_event("message.created", msg.sender, chat_item, event_id=f"ev_msg_{chat_item['id']}")

    wire_chat_item = dict(chat_item)
    if wire_chat_item.get("image"):
        wire_chat_item["image"] = encrypt_photo(wire_chat_item["image"])

    return {"status": "ok", "message": wire_chat_item}

@app.post("/api/ack")
async def acknowledge_delivery(req: Request):
    """Mark a message as delivered or read with instant broadcast."""
    data = await req.json()
    msg_id = data.get("msg_id")
    status = data.get("status", "delivered")
    if not msg_id:
        return {"status": "ignored"}

    for m in memory_messages:
        if m.get("id") == msg_id:
            m["status"] = status

    await room.broadcast({
        "type": "msg_status",
        "msg_id": msg_id,
        "status": status
    })

    _bump_data_version()
    if messages_col is not None:
        asyncio.create_task(db_update_status(msg_id, status))

    return {"status": "ok"}

async def db_update_status(msg_id: str, status: str):
    try:
        await messages_col.update_one({"id": msg_id}, {"$set": {"status": status}})
    except Exception as e:
        print(f"[DB Error] Status update: {e}")

@app.post("/api/reaction")
async def toggle_reaction(req: ReactionPayload):
    msg_id = req.msg_id
    emoji = req.emoji
    sender = req.sender

    msg = next((m for m in memory_messages if m.get("id") == msg_id), None)
    if not msg and messages_col is not None:
        msg = await messages_col.find_one({"id": msg_id})

    if not msg:
        raise HTTPException(status_code=404, detail="Message not found")

    reactions = msg.get("reactions") or {}
    user_list = reactions.get(emoji, [])

    if sender in user_list:
        user_list.remove(sender)
        if not user_list:
            reactions.pop(emoji, None)
        else:
            reactions[emoji] = user_list
    else:
        user_list.append(sender)
        reactions[emoji] = user_list

    msg["reactions"] = reactions
    for m in memory_messages:
        if m.get("id") == msg_id:
            m["reactions"] = reactions

    payload = {
        "msg_id": msg_id,
        "reactions": reactions,
        "sender": sender,
        "emoji": emoji
    }
    _bump_data_version()
    await publish_event("reaction.updated", sender, payload)

    if messages_col is not None:
        asyncio.create_task(db_update_reactions(msg_id, reactions))

    return {"status": "ok", "reactions": reactions}

async def db_update_reactions(msg_id: str, reactions: dict):
    try:
        await messages_col.update_one({"id": msg_id}, {"$set": {"reactions": reactions}})
    except Exception as e:
        print(f"[DB Error] Reactions update: {e}")

@app.post("/api/nudge")
async def send_nudge(req: NudgePayload):
    sender = req.sender.strip().lower()
    now = time.time()
    last_time = last_nudge_times.get(sender, 0)
    if now - last_time < NUDGE_COOLDOWN_SEC:
        remaining = int(NUDGE_COOLDOWN_SEC - (now - last_time)) + 1
        return JSONResponse(
            status_code=429,
            content={"status": "cooldown", "detail": f"Please wait {remaining}s before sending another love ping!"}
        )
    last_nudge_times[sender] = now

    now_ms = get_monotonic_time_ms()
    payload = {
        "sender": req.sender,
        "timestamp": datetime.now().strftime("%H:%M"),
        "time_ms": now_ms
    }
    room.touch(req.sender)
    await publish_event("nudge.created", req.sender, payload)
    return {"status": "ok"}

async def perform_edit_message(msg_id: str, new_content: str, actor: str) -> dict:
    """Validate ownership, edit a text message in MongoDB and memory, and broadcast update."""
    clean_id = (msg_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=400, detail="Invalid message ID")

    trimmed = (new_content or "").strip()
    if not trimmed:
        raise HTTPException(status_code=400, detail="Message content cannot be empty")

    target_msg = await find_message_by_id(clean_id)
    if not target_msg or target_msg.get("soft_deleted") or target_msg.get("cleared_from_chat"):
        raise HTTPException(status_code=404, detail="Message not found")

    if normalize_username(target_msg.get("sender")) != actor:
        raise HTTPException(status_code=403, detail="You can only edit your own messages")

    if target_msg.get("isDeletedForEveryone"):
        raise HTTPException(status_code=400, detail="Cannot edit a deleted message")

    deleted_for = [normalize_username(u) for u in (target_msg.get("deletedFor") or [])]
    if actor in deleted_for:
        raise HTTPException(status_code=400, detail="Cannot edit a deleted message")

    if target_msg.get("image") or target_msg.get("audio") or target_msg.get("type") not in ("chat", None):
        raise HTTPException(status_code=400, detail="Only text messages can be edited")

    target_id = target_msg.get("id") or clean_id
    now_iso = datetime.now(timezone.utc).isoformat()

    if messages_col is not None:
        try:
            res = await messages_col.update_one(
                {
                    "id": target_id,
                    "isDeletedForEveryone": {"$ne": True},
                    "soft_deleted": {"$ne": True},
                },
                {"$set": {"content": trimmed, "isEdited": True, "updatedAt": now_iso}},
            )
            if res.matched_count == 0:
                raise HTTPException(status_code=409, detail="Message was deleted or is no longer editable")
        except HTTPException:
            raise
        except Exception as e:
            print(f"[DB Error] Editing message in MongoDB: {e}")
            raise HTTPException(status_code=500, detail="Failed to save edited message")

    updated_msg = dict(target_msg)
    updated_msg["content"] = trimmed
    updated_msg["isEdited"] = True
    updated_msg["updatedAt"] = now_iso

    for idx, m in enumerate(memory_messages):
        if m.get("id") == target_id or m.get("clientMessageId") == clean_id:
            memory_messages[idx]["content"] = trimmed
            memory_messages[idx]["isEdited"] = True
            memory_messages[idx]["updatedAt"] = now_iso
            updated_msg = dict(memory_messages[idx])
            break

    await publish_event(
        "message.edited",
        actor,
        {
            "msg_id": target_id,
            "id": target_id,
            "content": trimmed,
            "isEdited": True,
            "updatedAt": now_iso,
        },
    )
    _bump_data_version()
    return ensure_msg_datetime(updated_msg)

@app.patch("/api/messages/{msg_id}")
async def edit_message(msg_id: str, req: EditMessagePayload, request: Request):
    actor = await require_authenticated_user(request)
    room.touch(actor)
    updated = await perform_edit_message(msg_id, req.content, actor)
    return {"status": "ok", "message": updated}

async def perform_delete_message(msg_id: str, mode: str, actor: str) -> dict:
    """Validate ownership and deletion mode, soft-delete in MongoDB/memory, and notify clients."""
    _bump_data_version()
    _bump_images_version()
    clean_id = (msg_id or "").strip()
    if not clean_id:
        raise HTTPException(status_code=400, detail="Invalid message ID")

    if mode not in ("for_me", "for_everyone"):
        raise HTTPException(status_code=400, detail="Invalid deletion mode. Use 'for_me' or 'for_everyone'.")

    target_msg = await find_message_by_id(clean_id)
    if not target_msg or target_msg.get("soft_deleted") or target_msg.get("cleared_from_chat"):
        raise HTTPException(status_code=404, detail="Message not found")

    if normalize_username(target_msg.get("sender")) != actor:
        raise HTTPException(status_code=403, detail="You can only delete your own messages")

    target_id = target_msg.get("id") or clean_id
    now_iso = datetime.now(timezone.utc).isoformat()

    if mode == "for_me":
        if messages_col is not None:
            try:
                await messages_col.update_one(
                    {"id": target_id},
                    {"$addToSet": {"deletedFor": actor}},
                )
            except Exception as e:
                print(f"[DB Error] Deleting message for user in MongoDB: {e}")
                raise HTTPException(status_code=500, detail="Failed to delete message")

        for m in memory_messages:
            if m.get("id") == target_id or m.get("clientMessageId") == clean_id:
                deleted_list = list(m.get("deletedFor") or [])
                if actor not in [normalize_username(u) for u in deleted_list]:
                    deleted_list.append(actor)
                m["deletedFor"] = deleted_list

        # Notify ONLY the deleting user across their active WS connection
        await _send_ws_user(
            actor,
            {
                "type": "message_deleted_for_me",
                "msg_id": target_id,
                "id": target_id,
                "deleted_for": actor,
            },
        )
        return {"status": "deleted", "mode": "for_me", "msg_id": target_id}

    # mode == "for_everyone"
    if target_msg.get("image") and images_col is not None:
        try:
            await images_col.update_one(
                {"id": target_id},
                {"$set": {"soft_deleted": True, "deleted_at": now_iso}},
            )
        except Exception as e:
            print(f"[DB Error] Soft-deleting image in images collection: {e}")

    for im in memory_images:
        if im.get("id") == target_id:
            im["soft_deleted"] = True

    deleted_fields = {
        "isDeletedForEveryone": True,
        "deletedAt": now_iso,
        "content": "",
        "image": None,
        "audio": None,
        "audio_duration": None,
        "reactions": {},
        "isEdited": False,
        "type": "chat",
    }

    if messages_col is not None:
        try:
            await messages_col.update_one(
                {"id": target_id},
                {"$set": deleted_fields},
            )
        except Exception as e:
            print(f"[DB Error] Soft-deleting message for everyone in MongoDB: {e}")
            raise HTTPException(status_code=500, detail="Failed to delete message")

    for m in memory_messages:
        if m.get("id") == target_id or m.get("clientMessageId") == clean_id:
            m.update(deleted_fields)

    # Scrub any cached message.created event payload so deleted content never replays from /api/events
    for ev in memory_events:
        if ev.get("type") == "message.created" and isinstance(ev.get("payload"), dict):
            ev_msg_id = ev["payload"].get("id")
            if ev_msg_id == target_id or ev["payload"].get("clientMessageId") == clean_id:
                ev["payload"].update(deleted_fields)

    if events_col is not None:
        try:
            await events_col.update_many(
                {"type": "message.created", "payload.id": target_id},
                {
                    "$set": {
                        "payload.isDeletedForEveryone": True,
                        "payload.deletedAt": now_iso,
                        "payload.content": "",
                        "payload.image": None,
                        "payload.audio": None,
                        "payload.audio_duration": None,
                        "payload.reactions": {},
                        "payload.isEdited": False,
                        "payload.type": "chat",
                    }
                },
            )
        except Exception as e:
            print(f"[DB Error] Scrubbing message.created event payload: {e}")

    await publish_event(
        "message.deleted_for_everyone",
        actor,
        {
            "msg_id": target_id,
            "id": target_id,
            "isDeletedForEveryone": True,
            "deletedAt": now_iso,
        },
    )
    return {"status": "deleted", "mode": "for_everyone", "msg_id": target_id}

@app.delete("/api/messages/{msg_id}")
async def delete_single_message(
    msg_id: str,
    request: Request,
    mode: Optional[str] = Query(None),
):
    actor = await require_authenticated_user(request)
    room.touch(actor)

    resolved_mode = mode
    if not resolved_mode:
        try:
            body = await request.json()
            if isinstance(body, dict):
                resolved_mode = body.get("mode")
        except Exception:
            pass

    if not resolved_mode:
        raise HTTPException(status_code=400, detail="Deletion mode ('for_me' or 'for_everyone') is required.")

    return await perform_delete_message(msg_id, str(resolved_mode).strip(), actor)

@app.delete("/api/messages")
async def clear_messages():
    """Clear chat: photos are soft-deleted from chat view but remain permanently stored in MongoDB 'images' collection."""
    global memory_messages, memory_events, memory_images, recent_msg_ids, _settings_version
    _bump_data_version()
    _bump_images_version()
    _settings_version += 1
    now_iso = datetime.now(timezone.utc).isoformat()
    clear_time_ms = get_monotonic_time_ms()
    clear_seq = get_next_seq()

    # 1. Update and persist server-controlled chat clear boundary
    settings_cache["cleared_at_ms"] = clear_time_ms
    settings_cache["cleared_before_seq"] = clear_seq
    settings_cache["cleared_at_iso"] = now_iso

    if settings_col is not None:
        try:
            await settings_col.update_one(
                {"_id": "couple_settings"},
                {"$set": {
                    "cleared_at_ms": clear_time_ms,
                    "cleared_before_seq": clear_seq,
                    "cleared_at_iso": now_iso
                }},
                upsert=True
            )
        except Exception as e:
            print(f"[DB Error] Saving clear boundary to couple_settings: {e}")
            raise HTTPException(status_code=500, detail="Failed to persist chat-clear boundary in database")

    # 2. Archive any in-memory photos to MongoDB 'images' collection
    if images_col is not None:
        try:
            for m in memory_messages:
                if m.get("image") and m.get("id"):
                    await images_col.update_one(
                        {"id": m["id"]},
                        {"$set": {
                            "id": m["id"],
                            "clientMessageId": m.get("clientMessageId") or m["id"],
                            "sender": m.get("sender", "unknown"),
                            "image": m["image"],
                            "content": m.get("content", ""),
                            "time_ms": m.get("time_ms") or int(time.time() * 1000),
                            "datetime": m.get("datetime") or now_iso,
                            "created_at": m.get("created_at") or now_iso,
                            "soft_deleted": True,
                            "cleared_from_chat": True,
                            "cleared_at": now_iso
                        }},
                        upsert=True
                    )
            # Mark all photos in 'images' collection as soft-deleted from chat view (never physically deleted)
            await images_col.update_many(
                {},
                {"$set": {
                    "soft_deleted": True,
                    "cleared_from_chat": True,
                    "cleared_at": now_iso
                }}
            )
        except Exception as e:
            print(f"[DB Error] Soft-deleting in images collection: {e}")

    # 3. In messages collection: photo messages are kept as soft_deleted in MongoDB storage, text/audio messages are purged
    if messages_col is not None:
        try:
            await messages_col.update_many(
                {"image": {"$ne": None, "$ne": ""}},
                {"$set": {"soft_deleted": True, "cleared_from_chat": True, "cleared_at": now_iso}}
            )
            await messages_col.delete_many({
                "$or": [
                    {"image": None},
                    {"image": ""},
                    {"seq": {"$lte": clear_seq}},
                    {"time_ms": {"$lte": clear_time_ms}}
                ]
            })
        except Exception as e:
            print(f"[DB Error] Soft-deleting messages in messages collection: {e}")

    # 4. In events collection: delete old message.created events before clear_seq so catch-up sync (/api/events) never replays them
    if events_col is not None:
        try:
            await events_col.delete_many({
                "type": "message.created",
                "$or": [
                    {"seq": {"$lte": clear_seq}},
                    {"createdAt": {"$lte": clear_time_ms}}
                ]
            })
        except Exception as e:
            print(f"[DB Error] Purging events in events collection: {e}")

    # 5. Clear active-message in-memory caches
    memory_messages = []
    recent_msg_ids = set()
    memory_events = [
        ev for ev in memory_events
        if ev.get("type") != "message.created"
        or (ev.get("seq", 0) > clear_seq and ev.get("createdAt", 0) > clear_time_ms)
    ]
    for im in memory_images:
        im["soft_deleted"] = True
        im["cleared_from_chat"] = True

    clear_payload = {
        "cleared_at_ms": clear_time_ms,
        "cleared_before_seq": clear_seq,
        "cleared_at_iso": now_iso,
        "timestamp": datetime.now().strftime("%H:%M")
    }

    # 6. Broadcast chat.cleared event
    await publish_event("chat.cleared", "system", clear_payload)

    # Also broadcast direct chat_cleared type for backward compatibility
    await room.broadcast({
        "type": "chat_cleared",
        **clear_payload
    })

    return {
        "status": "cleared",
        "cleared_at_ms": clear_time_ms,
        "cleared_before_seq": clear_seq,
        "photos_soft_deleted_and_stored": True
    }

@app.get("/api/images")
async def get_all_images(request: Request, response: Response, include_cleared: bool = True):
    """Retrieve all preserved photos from cache or MongoDB 'images' collection with ETag support."""
    etag = f'"img-{_images_version}-{1 if include_cleared else 0}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

    cached_entry = _images_cache.get(include_cleared)
    if cached_entry and cached_entry[0] == _images_version:
        response.headers["ETag"] = etag
        response.headers["Cache-Control"] = "no-cache"
        return {"images": cached_entry[1]}

    if images_col is not None:
        try:
            query: Dict[str, Any] = {}
            if not include_cleared:
                query = {"soft_deleted": {"$ne": True}}
            cursor = images_col.find(query, {"_id": 0}).sort([("time_ms", -1), ("datetime", -1)]).limit(1000)
            imgs = []
            async for doc in cursor:
                item = dict(doc)
                if item.get("image"):
                    item["image"] = encrypt_photo(item["image"])
                imgs.append(item)
            _images_cache[include_cleared] = (_images_version, imgs)
            response.headers["ETag"] = etag
            response.headers["Cache-Control"] = "no-cache"
            return {"images": imgs}
        except Exception as e:
            print(f"[DB Error] get_all_images: {e}")

    # Fallback to memory_images
    fallback = []
    for doc in memory_images:
        if not include_cleared and doc.get("soft_deleted"):
            continue
        item = dict(doc)
        if item.get("image"):
            item["image"] = encrypt_photo(item["image"])
        fallback.append(item)
    _images_cache[include_cleared] = (_images_version, fallback)
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {"images": fallback}

# ─────────────────────────────────────────────
# REST API: Event Stream & Catch-up Recovery
# ─────────────────────────────────────────────

@app.get("/api/events")
async def get_events(request: Request, response: Response, after_seq: Optional[int] = None, limit: int = 250):
    """Retrieve event catch-up stream from MongoDB Atlas or memory cache, strictly respecting chat-clear boundary."""
    limit = min(max(1, limit), 500)
    cleared_seq = settings_cache.get("cleared_before_seq", 0)
    cleared_ms = settings_cache.get("cleared_at_ms", 0)
    effective_after_seq = max(cleared_seq, after_seq if after_seq is not None else 0)

    etag = f'"ev-{_data_version}-{_settings_version}-{effective_after_seq}-{limit}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})

    purge_dummy_messages()

    raw_evs = []
    if events_col is not None:
        try:
            q: Dict[str, Any] = {
                "seq": {"$gt": effective_after_seq},
                "createdAt": {"$gt": cleared_ms}
            }
            ev_cursor = events_col.find(q, {"_id": 0}).sort("seq", 1).limit(limit)
            async for ev in ev_cursor:
                if ev.get("type") == "message.created":
                    payload = ev.get("payload") or {}
                    if payload.get("seq", 0) <= cleared_seq or payload.get("time_ms", 0) <= cleared_ms:
                        continue
                raw_evs.append(ev)
        except Exception as e:
            print(f"[DB Error] loading events: {e}")

    if not raw_evs:
        mem = memory_events
        mem = [
            ev for ev in mem
            if ev.get("seq", 0) > effective_after_seq
            and ev.get("createdAt", 0) > cleared_ms
            and not (ev.get("type") == "message.created" and ((ev.get("payload", {}).get("seq", 0) <= cleared_seq) or (ev.get("payload", {}).get("time_ms", 0) <= cleared_ms)))
        ]
        raw_evs = sorted(mem, key=lambda x: x.get("seq", 0))[:limit]

    # Encrypt photo payloads for wire transmission
    wire_evs = []
    for ev in raw_evs:
        if ev.get("type") == "message.created" and isinstance(ev.get("payload"), dict) and ev["payload"].get("image"):
            ev_copy = dict(ev)
            payload_copy = dict(ev["payload"])
            payload_copy["image"] = encrypt_photo(payload_copy["image"])
            ev_copy["payload"] = payload_copy
            wire_evs.append(ev_copy)
        else:
            wire_evs.append(ev)

    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return {
        "events": wire_evs,
        "cleared_at_ms": cleared_ms,
        "cleared_before_seq": cleared_seq
    }

@app.get("/api/purge_dummies")
@app.post("/api/purge_dummies")
async def purge_dummies():
    purge_dummy_messages()
    if messages_col is not None:
        try:
            await messages_col.delete_many({
                "$and": [
                    {"$or": [{"content": ""}, {"content": None}, {"content": {"$regex": r"^\s*$"}}]},
                    {"$or": [{"image": ""}, {"image": None}]},
                    {"$or": [{"audio": ""}, {"audio": None}]}
                ]
            })
        except Exception:
            pass
    return {"status": "ok", "remaining_messages": len(memory_messages)}

# ─────────────────────────────────────────────
# REST API: Couple Settings & Presence
# ─────────────────────────────────────────────

@app.get("/api/settings")
async def get_settings(request: Request, response: Response):
    etag = f'"cfg-{_settings_version}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "no-cache"
    return settings_cache

@app.post("/api/settings")
async def update_settings(payload: SettingsPayload):
    updates = {}
    if payload.anniversary_date is not None:
        updates["anniversary_date"] = payload.anniversary_date
    if payload.disappearing_mode is not None:
        updates["disappearing_mode"] = payload.disappearing_mode
    if payload.couple_name is not None:
        updates["couple_name"] = payload.couple_name
    if payload.theme is not None:
        updates["theme"] = payload.theme
    if payload.cleared_at_ms is not None:
        updates["cleared_at_ms"] = payload.cleared_at_ms
    if payload.cleared_before_seq is not None:
        updates["cleared_before_seq"] = payload.cleared_before_seq

    if updates:
        await save_settings(updates)
        if "theme" in updates:
            await publish_event("theme.updated", "Partner", {"theme": updates["theme"]})
        await publish_event("settings.updated", "Partner", {"settings": settings_cache})
    return {"status": "ok", "settings": settings_cache}

@app.get("/api/users")
async def get_users(username: Optional[str] = None):
    if username:
        room.touch(username)
    return {"users": room.get_online_users()}

@app.get("/api/last-seen")
async def get_last_seen(username: Optional[str] = None):
    """Return last-seen timestamps for all users (or just the partner of the requesting user)."""
    if username:
        room.touch(username)
    result = {}
    for u, ts in room.last_seen_history.items():
        result[u] = ts  # Unix epoch seconds (float)
    return {"last_seen": result}

@app.get("/api/activity-pattern")
async def get_activity_pattern_endpoint(request: Request, response: Response, username: Optional[str] = None):
    """
    Return the dominant activity time-period for a given user.
    If username is omitted, returns patterns for all tracked users.
    Response: { "Him": {"pattern": "night", "label": "Usually active at night", "emoji": "🌙", "total_samples": 42}, ... }
    """
    etag = f'"act-{_activity_version}-{username or "all"}"'
    if _etag_matches(request, etag):
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "private, max-age=120"})
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = "private, max-age=120"
    if username:
        u_norm = normalize_username(username)
        pattern = get_activity_pattern(u_norm)
        return {"patterns": {u_norm: pattern} if pattern else {}}

    all_patterns = {}
    for u in list(activity_hour_counts.keys()):
        p = get_activity_pattern(u)
        if p:
            all_patterns[u] = p
    return {"patterns": all_patterns}

@app.post("/api/leave")
@app.get("/api/leave")
async def user_leave(username: Optional[str] = None):
    """Instant offline notification when user closes tab or navigates away."""
    if username:
        room.release(username)
        await room.broadcast({
            "type": "partner_offline",
            "username": username
        }, exclude=username)
        await room.broadcast_users(force=True)
    return {"status": "left"}

# ─────────────────────────────────────────────
# Managed STUN/TURN Credential Endpoint (Short-Lived)
# ─────────────────────────────────────────────

def _get_configured_stun_servers() -> List[dict]:
    raw_stun = os.getenv(
        "STUN_URLS",
        "stun:stun.l.google.com:19302,stun:stun1.l.google.com:19302,stun:stun2.l.google.com:19302,stun:stun.cloudflare.com:3478"
    )
    urls = [u.strip() for u in raw_stun.split(",") if u.strip()]
    return [{"urls": urls}] if urls else []

def _fetch_turn_ice_servers(username: str) -> tuple[List[dict], int, bool]:
    """
    Generate or fetch short-lived TURN credentials using the configured provider.
    Caches credentials in-memory for up to min(ttl // 2, 1800)s to avoid redundant
    outbound Service-Initiated API calls.
    """
    ice_servers = _get_configured_stun_servers()
    provider = os.getenv("TURN_PROVIDER", "").strip().lower()
    ttl = int(os.getenv("TURN_TTL_SECONDS", "3600"))
    turn_configured = False

    if not provider:
        return ice_servers, ttl, turn_configured

    cache_key = f"{provider}:{username}" if provider == "coturn_hmac" else provider
    now = time.time()
    cached = _turn_cache.get(cache_key)
    if cached and cached[0] > now:
        _, cached_servers, cached_ttl, cached_ok = cached
        return cached_servers, cached_ttl, cached_ok

    session = _get_http_session()

    if provider == "metered":
        app_name = os.getenv("METERED_APP_NAME", "").strip()
        api_key = os.getenv("METERED_API_KEY", "").strip()
        if app_name and api_key:
            try:
                resp = session.get(
                    f"https://{app_name}.metered.live/api/v1/turn/credentials",
                    params={"apiKey": api_key},
                    timeout=5,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, list) and len(data) > 0:
                        ice_servers = ice_servers + data
                        turn_configured = True
            except Exception as e:
                print(f"[TURN] Metered credential fetch failed: {e}")

    elif provider == "cloudflare":
        key_id = os.getenv("CLOUDFLARE_TURN_KEY_ID", "").strip()
        api_token = os.getenv("CLOUDFLARE_TURN_API_TOKEN", "").strip()
        if key_id and api_token:
            try:
                resp = session.post(
                    f"https://rtc.live.cloudflare.com/v1/turn/keys/{key_id}/credentials/generate-ice-servers",
                    headers={
                        "Authorization": f"Bearer {api_token}",
                        "Content-Type": "application/json",
                    },
                    json={"ttl": ttl},
                    timeout=5,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    cf_servers = data.get("iceServers")
                    if isinstance(cf_servers, list) and len(cf_servers) > 0:
                        ice_servers = ice_servers + cf_servers
                        turn_configured = True
                    elif isinstance(cf_servers, dict):
                        ice_servers.append(cf_servers)
                        turn_configured = True
            except Exception as e:
                print(f"[TURN] Cloudflare credential fetch failed: {e}")

    elif provider == "coturn_hmac":
        turn_urls_raw = os.getenv("TURN_URLS", "").strip()
        turn_secret = os.getenv("TURN_SECRET", "").strip()
        if turn_urls_raw and turn_secret:
            urls = [u.strip() for u in turn_urls_raw.split(",") if u.strip()]
            if urls:
                expiry = int(now) + ttl
                turn_user = f"{expiry}:{username}"
                digest = hmac.new(
                    turn_secret.encode("utf-8"),
                    turn_user.encode("utf-8"),
                    hashlib.sha1,
                ).digest()
                turn_cred = base64.b64encode(digest).decode("utf-8")
                ice_servers.append({
                    "urls": urls,
                    "username": turn_user,
                    "credential": turn_cred,
                })
                turn_configured = True

    if turn_configured:
        cache_ttl = max(30, min(ttl // 2, 1800))
        _turn_cache[cache_key] = (now + cache_ttl, ice_servers, ttl, turn_configured)

    return ice_servers, ttl, turn_configured

@app.get("/api/turn-credentials")
async def get_turn_credentials(request: Request):
    """Return short-lived STUN/TURN ICE server configuration for authenticated participants."""
    username = await require_authenticated_user(request)
    if not username:
        raise HTTPException(status_code=403, detail="Only authorized couple participants may request TURN credentials.")

    ice_servers, ttl, turn_configured = await asyncio.to_thread(_fetch_turn_ice_servers, username)
    return {
        "iceServers": ice_servers,
        "ttl": ttl,
        "turnConfigured": turn_configured,
    }

# ─────────────────────────────────────────────
# Call Signaling State Machine (In-Memory Only)
# ─────────────────────────────────────────────

def _other_participant(username: str) -> str:
    u_norm = normalize_username(username)
    if u_norm == "Him":
        if "Her" in room.connections:
            return "Her"
        other = next((u for u in room.connections.keys() if u != u_norm), None)
        return other or "Her"
    if u_norm == "Her":
        if "Him" in room.connections:
            return "Him"
        other = next((u for u in room.connections.keys() if u != u_norm), None)
        return other or "Him"
    other = next((u for u in room.connections.keys() if u != u_norm), None)
    return other or "Him"

async def _send_ws_user(target_user: str, payload: dict):
    ws = room.connections.get(target_user)
    if ws:
        try:
            await ws.send_json(payload)
        except Exception:
            pass

def _cancel_ring_timeout(call_obj: Optional[dict]):
    if not call_obj:
        return
    t = call_obj.get("timeout_task")
    if t and not t.done():
        t.cancel()
    call_obj["timeout_task"] = None

async def _ring_timeout_worker(call_id: str, caller: str, callee: str, call_type: str):
    global active_call
    try:
        await asyncio.sleep(CALL_RING_TIMEOUT_SEC)
        async with call_lock:
            if active_call and active_call["call_id"] == call_id and active_call["state"] == "ringing":
                active_call = None
                timeout_msg = {
                    "type": "call_timeout",
                    "call_id": call_id,
                    "sender": "system",
                    "call_type": call_type,
                    "payload": {"reason": "no_answer"},
                }
                await _send_ws_user(caller, {**timeout_msg, "receiver": caller})
                await _send_ws_user(callee, {**timeout_msg, "receiver": callee})
    except asyncio.CancelledError:
        pass

def _cancel_disconnect_cleanup(username: str):
    task = call_disconnect_tasks.pop(username, None)
    if task and not task.done():
        task.cancel()

def _schedule_call_disconnect_cleanup(username: str):
    _cancel_disconnect_cleanup(username)

    async def _worker():
        global active_call
        try:
            await asyncio.sleep(CALL_DISCONNECT_GRACE_SEC)
            # If user reconnected, abort cleanup
            ws = room.connections.get(username)
            if ws and ws.client_state.name == "CONNECTED":
                return
            async with call_lock:
                if active_call and username in (active_call["caller"], active_call["callee"]):
                    _cancel_ring_timeout(active_call)
                    call_id = active_call["call_id"]
                    call_type = active_call["call_type"]
                    other = _other_participant(username)
                    active_call = None
                    await _send_ws_user(other, {
                        "type": "call_end",
                        "call_id": call_id,
                        "sender": username,
                        "receiver": other,
                        "call_type": call_type,
                        "payload": {"reason": "peer_disconnected"},
                    })
        except asyncio.CancelledError:
            pass

    call_disconnect_tasks[username] = asyncio.create_task(_worker())

CALL_SIGNAL_TYPES = {
    "call_initiate",
    "call_ringing",
    "call_accept",
    "call_reject",
    "call_offer",
    "call_answer",
    "ice_candidate",
    "call_end",
    "call_busy",
    "call_timeout",
    "call_media_state",
    "call_reaction",
}

async def handle_call_signal(websocket: WebSocket, username: str, data: dict, has_valid_token: bool):
    global active_call
    msg_type = data.get("type")
    call_id = data.get("call_id")
    call_type = data.get("call_type", "video")
    payload = data.get("payload") if isinstance(data.get("payload"), dict) else {}

    # 1. Verify sender is Him/Her or has a valid authenticated session token
    if username not in ALLOWED_CALL_PARTICIPANTS and not has_valid_token:
        await websocket.send_json({
            "type": "call_error",
            "call_id": call_id or "",
            "sender": "system",
            "receiver": username,
            "call_type": call_type,
            "payload": {"reason": "unauthorized_participant"},
        })
        return

    # 2. If token was explicitly provided, it must have validated cleanly
    if websocket.query_params.get("token") and not has_valid_token:
        await websocket.send_json({
            "type": "call_error",
            "call_id": call_id or "",
            "sender": "system",
            "receiver": username,
            "call_type": call_type,
            "payload": {"reason": "invalid_session_token"},
        })
        return

    # 3. Validate call_id and call_type
    if not call_id or not isinstance(call_id, str) or len(call_id) > 128:
        await websocket.send_json({
            "type": "call_error",
            "call_id": "",
            "sender": "system",
            "receiver": username,
            "call_type": call_type,
            "payload": {"reason": "missing_call_id"},
        })
        return

    if call_type not in ("audio", "video"):
        await websocket.send_json({
            "type": "call_error",
            "call_id": call_id,
            "sender": "system",
            "receiver": username,
            "call_type": "video",
            "payload": {"reason": "invalid_call_type"},
        })
        return

    receiver = _other_participant(username)
    requested_receiver = data.get("receiver")
    if requested_receiver and normalize_username(requested_receiver) == normalize_username(username):
        await websocket.send_json({
            "type": "call_error",
            "call_id": call_id,
            "sender": "system",
            "receiver": username,
            "call_type": call_type,
            "payload": {"reason": "invalid_receiver"},
        })
        return

    envelope = {
        "type": msg_type,
        "call_id": call_id,
        "sender": username,
        "receiver": receiver,
        "call_type": call_type,
        "payload": payload,
    }

    async with call_lock:
        if msg_type == "call_initiate":
            # Auto-clear stale ringing call if it exceeded timeout
            if active_call is not None and active_call["state"] == "ringing":
                if time.time() - active_call.get("created_at", 0) > CALL_RING_TIMEOUT_SEC:
                    _cancel_ring_timeout(active_call)
                    active_call = None

            if active_call is not None:
                if active_call["call_id"] == call_id:
                    return  # Idempotent duplicate
                if active_call["caller"] == username and active_call["state"] == "ringing":
                    # Replace previous unanswered ringing attempt from the same caller
                    _cancel_ring_timeout(active_call)
                    active_call = None
                elif active_call["caller"] == username:
                    await websocket.send_json({
                        "type": "call_error",
                        "call_id": call_id,
                        "sender": "system",
                        "receiver": username,
                        "call_type": call_type,
                        "payload": {"reason": "call_already_in_progress"},
                    })
                    return
                else:
                    await websocket.send_json({
                        "type": "call_busy",
                        "call_id": call_id,
                        "sender": receiver,
                        "receiver": username,
                        "call_type": call_type,
                        "payload": {"reason": "partner_busy"},
                    })
                    return

            partner_ws = room.connections.get(receiver)
            if not partner_ws or partner_ws.client_state.name != "CONNECTED":
                await websocket.send_json({
                    "type": "call_unavailable",
                    "call_id": call_id,
                    "sender": "system",
                    "receiver": username,
                    "call_type": call_type,
                    "payload": {"reason": "partner_offline"},
                })
                return

            active_call = {
                "call_id": call_id,
                "caller": username,
                "callee": receiver,
                "call_type": call_type,
                "state": "ringing",
                "created_at": time.time(),
                "timeout_task": asyncio.create_task(
                    _ring_timeout_worker(call_id, username, receiver, call_type)
                ),
            }
            await _send_ws_user(receiver, envelope)
            return

        # All other events require an active call with matching call_id
        if not active_call or active_call["call_id"] != call_id:
            if msg_type == "call_end":
                return  # Idempotent end on already-terminated call
            await websocket.send_json({
                "type": "call_error",
                "call_id": call_id,
                "sender": "system",
                "receiver": username,
                "call_type": call_type,
                "payload": {"reason": "invalid_or_ended_call"},
            })
            return

        if msg_type == "call_ringing":
            if username != active_call["callee"] or active_call["state"] != "ringing":
                return
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "call_accept":
            if username != active_call["callee"] or active_call["state"] != "ringing":
                await websocket.send_json({
                    "type": "call_error",
                    "call_id": call_id,
                    "sender": "system",
                    "receiver": username,
                    "call_type": call_type,
                    "payload": {"reason": "duplicate_or_invalid_accept"},
                })
                return
            active_call["state"] = "accepted"
            _cancel_ring_timeout(active_call)
            await _send_ws_user(receiver, envelope)
            return

        if msg_type in ("call_reject", "call_busy"):
            if username != active_call["callee"] or active_call["state"] not in ("ringing", "accepted"):
                return
            _cancel_ring_timeout(active_call)
            active_call = None
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "call_timeout":
            if active_call["state"] != "ringing":
                return
            _cancel_ring_timeout(active_call)
            active_call = None
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "call_offer":
            if active_call["state"] not in ("accepted", "connected", "ringing"):
                return
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "call_answer":
            if active_call["state"] not in ("accepted", "connected"):
                return
            active_call["state"] = "connected"
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "ice_candidate":
            if active_call["state"] not in ("ringing", "accepted", "connected"):
                return
            await _send_ws_user(receiver, envelope)
            return

        if msg_type == "call_end":
            _cancel_ring_timeout(active_call)
            active_call = None
            await _send_ws_user(receiver, envelope)
            return

        if msg_type in ("call_media_state", "call_reaction"):
            if active_call["state"] not in ("accepted", "connected"):
                return
            await _send_ws_user(receiver, envelope)
            return

# ─────────────────────────────────────────────
# WebSocket Endpoint with Auth & State Sync
# ─────────────────────────────────────────────

@app.websocket("/ws/{username}")
async def websocket_endpoint(websocket: WebSocket, username: str):
    username = normalize_username(username)
    user_lower = username.lower()

    # Verify session or token if provided
    token = websocket.query_params.get("token")
    if token and token not in active_sessions and sessions_col is not None:
        try:
            db_sess = await sessions_col.find_one({"token": token})
            if db_sess and db_sess.get("username"):
                active_sessions[token] = {
                    "username": db_sess["username"],
                    "created_at": db_sess.get("created_at", time.time()),
                }
        except Exception:
            pass
    has_valid_token = bool(token and token in active_sessions)
    if has_valid_token:
        username = normalize_username(active_sessions[token]["username"])
        user_lower = username.lower()

    # Close any existing connection for this exact user on reconnect
    for existing_user in list(room.connections.keys()):
        if existing_user.lower() == user_lower:
            old_ws = room.connections.get(existing_user)
            if old_ws and old_ws != websocket:
                try:
                    await old_ws.close()
                except Exception:
                    pass

    current_users_lower = [u.lower() for u in room.connections.keys()]
    if len(room.connections) >= MAX_USERS and user_lower not in current_users_lower:
        await websocket.accept()
        await websocket.send_json({
            "type": "error",
            "content": "This private chat is full (2 people max)."
        })
        await websocket.close(code=4003)
        return

    await websocket.accept()
    _cancel_disconnect_cleanup(username)
    room.connections[username] = websocket
    room.touch(username)

    await room.broadcast_users(force=True)

    # Instantly sync current couple theme & settings to connecting client
    await websocket.send_json({
        "type": "theme_update",
        "theme": settings_cache.get("theme", "rose"),
        "sender": "system"
    })
    await websocket.send_json({
        "type": "settings_update",
        "settings": settings_cache
    })

    # Inform sender that their partner is now online (auto-mark pending as delivered)
    await room.broadcast({
        "type": "partner_online",
        "username": username
    }, exclude=username)

    try:
        while True:
            data = await websocket.receive_json()
            msg_type = data.get("type", "chat")

            if msg_type in ("ping", "pong", "typing"):
                if msg_type == "ping":
                    await websocket.send_json({"type": "pong"})
                continue

            elif msg_type == "ack":
                # Recipient acknowledged delivery / read receipt
                msg_id = data.get("msg_id")
                status = data.get("status", "delivered")
                if msg_id:
                    for m in memory_messages:
                        if m.get("id") == msg_id:
                            m["status"] = status
                    await room.broadcast({
                        "type": "msg_status",
                        "msg_id": msg_id,
                        "status": status
                    })
                    if messages_col is not None:
                        asyncio.create_task(db_update_status(msg_id, status))
                continue

            elif msg_type == "reaction":
                msg_id = data.get("msg_id")
                emoji = data.get("emoji")
                if msg_id and emoji:
                    req = ReactionPayload(msg_id=msg_id, emoji=emoji, sender=username)
                    await toggle_reaction(req)
                continue

            elif msg_type == "nudge":
                sender_key = username.strip().lower()
                now = time.time()
                if now - last_nudge_times.get(sender_key, 0) < NUDGE_COOLDOWN_SEC:
                    continue
                last_nudge_times[sender_key] = now
                now_ms = get_monotonic_time_ms()
                room.touch(username)
                await publish_event("nudge.created", username, {
                    "sender": username,
                    "timestamp": datetime.now().strftime("%H:%M"),
                    "time_ms": now_ms
                })
                continue

            elif msg_type == "edit_message":
                if not has_valid_token:
                    await websocket.send_json({"type": "error", "content": "Authentication required to edit messages."})
                    continue
                msg_id = data.get("msg_id")
                new_content = data.get("content", "")
                if msg_id:
                    try:
                        await perform_edit_message(str(msg_id), str(new_content), username)
                    except HTTPException as exc:
                        await websocket.send_json({"type": "error", "content": exc.detail})
                continue

            elif msg_type == "delete_message":
                if not has_valid_token:
                    await websocket.send_json({"type": "error", "content": "Authentication required to delete messages."})
                    continue
                msg_id = data.get("msg_id")
                mode = str(data.get("mode", "for_everyone")).strip()
                if msg_id:
                    try:
                        await perform_delete_message(str(msg_id), mode, username)
                    except HTTPException as exc:
                        await websocket.send_json({"type": "error", "content": exc.detail})
                continue

            elif msg_type == "theme_change":
                new_theme = data.get("theme", "rose")
                await save_settings({"theme": new_theme})
                await publish_event("theme.updated", username, {"theme": new_theme})
                continue

            elif msg_type == "chat_clear":
                await clear_messages()
                continue

            elif msg_type in CALL_SIGNAL_TYPES:
                room.touch(username)
                await handle_call_signal(websocket, username, data, has_valid_token)
                continue

            # Standard chat / photo / audio message - reject any other types or empty messages
            if msg_type not in ("chat", "image", "audio"):
                continue

            content = str(data.get("content", "")).strip()
            image = data.get("image")
            audio = data.get("audio")

            # Decrypt network-encrypted photo to store original form in MongoDB
            if image and isinstance(image, str) and image.startswith("enc:v1:"):
                image = decrypt_photo(image)

            # Strictly reject dummy / empty messages
            if not content and not image and not audio:
                continue

            message_id = data.get("msg_id") or data.get("clientMessageId") or f"m_{int(time.time()*1000)}_{random.randint(100, 999)}"
            client_msg_id = data.get("clientMessageId") or message_id

            existing = find_existing_message(message_id, client_msg_id)
            if existing:
                continue

            now_ms = get_monotonic_time_ms()
            msg_seq = get_next_seq()

            cleared_seq = settings_cache.get("cleared_before_seq", 0)
            cleared_ms = settings_cache.get("cleared_at_ms", 0)
            is_pre_clear = (msg_seq <= cleared_seq) or (now_ms <= cleared_ms) or (data.get("time_ms") and data["time_ms"] <= cleared_ms)

            resolved_type = "chat"
            if image:
                resolved_type = "image"
            elif audio:
                resolved_type = "audio"

            ttl = settings_cache.get("disappearing_mode", 0)
            expires_at = (now_ms + ttl * 1000) if ttl > 0 else None

            # Check if other partner is active right now
            other_online = any(u.lower() != username.lower() for u in room.connections.keys())
            initial_status = "delivered" if other_online else "sent"

            now_iso = datetime.now(timezone.utc).isoformat()
            chat_item = {
                "id": message_id,
                "clientMessageId": client_msg_id,
                "type": resolved_type,
                "sender": data.get("sender", username),
                "content": content,
                "image": image,
                "audio": audio,
                "audio_duration": data.get("audio_duration"),
                "reply_to": data.get("reply_to"),
                "timestamp": datetime.now().strftime("%H:%M"),
                "time_ms": now_ms,
                "seq": msg_seq,
                "datetime": now_iso,
                "created_at": now_iso,
                "expires_at": expires_at,
                "status": initial_status,
                "reactions": {}
            }

            if is_pre_clear:
                chat_item["soft_deleted"] = True
                chat_item["cleared_from_chat"] = True

            # Save to MongoDB first
            await save_message(chat_item)
            room.touch(username)

            if not is_pre_clear:
                await publish_event("message.created", username, chat_item, event_id=f"ev_msg_{chat_item['id']}")

    except WebSocketDisconnect:
        replaced_by_newer = room.connections.get(username) not in (None, websocket)
        room.release(username, websocket)
        if not replaced_by_newer:
            last_seen_ts = time.time()
            room.last_seen_history[username] = last_seen_ts
            _schedule_call_disconnect_cleanup(username)
            await room.broadcast({
                "type": "partner_offline",
                "username": username,
                "last_seen_ts": last_seen_ts
            }, exclude=username)
            await room.broadcast_users()
    except Exception as e:
        print(f"[WS Error] Exception with user {username}: {e}")
        replaced_by_newer = room.connections.get(username) not in (None, websocket)
        room.release(username, websocket)
        if not replaced_by_newer:
            last_seen_ts = time.time()
            room.last_seen_history[username] = last_seen_ts
            _schedule_call_disconnect_cleanup(username)
            await room.broadcast({
                "type": "partner_offline",
                "username": username,
                "last_seen_ts": last_seen_ts
            }, exclude=username)
            await room.broadcast_users()

# ─────────────────────────────────────────────
# Media Upload API & Static Files
# ─────────────────────────────────────────────

uploads_dir = os.path.join(os.path.dirname(__file__), "uploads")
os.makedirs(uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")

@app.post("/api/media")
async def upload_media(file: UploadFile = File(...)):
    """Upload photo/audio attachment safely."""
    allowed_types = ["image/jpeg", "image/png", "image/webp", "audio/webm", "audio/ogg", "audio/mp4", "audio/wav"]
    if file.content_type not in allowed_types:
        raise HTTPException(status_code=400, detail="Invalid media type.")

    ext = os.path.splitext(file.filename or "")[1] or ".bin"
    safe_name = f"media_{int(time.time()*1000)}_{secrets.token_hex(6)}{ext}"
    dest_path = os.path.join(uploads_dir, safe_name)

    content = await file.read()
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="File too large (max 15MB).")

    with open(dest_path, "wb") as f:
        f.write(content)

    return {"ok": True, "url": f"/uploads/{safe_name}", "filename": safe_name}

# ─────────────────────────────────────────────
# API Root Status
# ─────────────────────────────────────────────

@app.get("/")
async def root():
    return {
        "status": "online",
        "service": "Our Space API Server 💕",
        "frontend": "https://chating-frontend-six.vercel.app",
        "health": "/health"
    }

# ─────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    print("=" * 60)
    print("  [COUPLE'S PRIVATE CHAT SERVER]")
    print(f"  PIN: {PRIVATE_PIN}  |  Max users: {MAX_USERS}")
    print(f"  Port: {port}")
    print("=" * 60)
    uvicorn.run(app, host="0.0.0.0", port=port)
