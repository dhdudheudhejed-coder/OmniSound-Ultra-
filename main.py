import asyncio
from contextlib import asynccontextmanager
import mimetypes
import os
import random
import re
import socket
import sqlite3
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from pathlib import Path
from typing import Optional

# Фикс PyInstaller (--noconsole): в оконном режиме stdout/stderr равны None
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

import httpx
import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel

# Явные импорты динамических модулей Uvicorn/AnyIO для гарантированной сборки PyInstaller
try:
    import uvicorn.lifespan.off  # noqa: F401
    import uvicorn.lifespan.on  # noqa: F401
    import uvicorn.logging  # noqa: F401
    import uvicorn.loops.asyncio  # noqa: F401
    import uvicorn.loops.auto  # noqa: F401
    import uvicorn.protocols.http.auto  # noqa: F401
    import uvicorn.protocols.http.h11_impl  # noqa: F401
    import uvicorn.protocols.websockets.auto  # noqa: F401
    import anyio._backends._asyncio  # noqa: F401
except Exception:
    pass

try:
    import spotipy
    from spotipy.oauth2 import SpotifyClientCredentials
except Exception:
    spotipy = None

try:
    import yt_dlp
except Exception:
    yt_dlp = None

# Пути (работает и из Python, и внутри PyInstaller --onefile .exe)
if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(sys._MEIPASS)
else:
    APP_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = APP_DIR

WEB_DIR = BUNDLE_DIR / "web"
MEDIA_DIR = APP_DIR / "local_media"
BG_DIR = MEDIA_DIR / "backgrounds"
WEBVIEW_CACHE = APP_DIR / "webview_cache"
DB_PATH = APP_DIR / "omnisound.db"
ENV_PATH = APP_DIR / ".env"

MEDIA_DIR.mkdir(exist_ok=True)
BG_DIR.mkdir(parents=True, exist_ok=True)
WEBVIEW_CACHE.mkdir(exist_ok=True)
load_dotenv(ENV_PATH)

SPOTIFY_CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
SPOTIFY_CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()

NET_STATE = {
    "mode": "auto",  # auto | proxy | direct
    "proxy_url": os.getenv("PROXY_URL", "").strip() or "http://127.0.0.1:10809",
}

SC_STATE = {
    "client_id": os.getenv("SOUNDCLOUD_CLIENT_ID", "").strip(),
    "fetched_at": 0.0,
}

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
SC_HEADERS = {
    "User-Agent": USER_AGENT,
    "Origin": "https://soundcloud.com",
    "Referer": "https://soundcloud.com/",
    "Accept": "application/json, text/javascript, */*; q=0.01",
}

# Кеши: прямые ссылки, собранные HLS-треки и обложки
STREAM_CACHE: dict[str, tuple[str, str, bool, float]] = {}
HLS_BYTES_CACHE: dict[str, tuple[bytes, str, float]] = {}
IMG_CACHE: dict[str, tuple[bytes, str, float]] = {}

HTTP_POOL: dict[str, Optional[httpx.AsyncClient]] = {"client": None, "proxy_key": None}
SC_LOCK = asyncio.Lock()

sp_client = None
if spotipy and SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
    try:
        sp_client = spotipy.Spotify(
            auth_manager=SpotifyClientCredentials(
                client_id=SPOTIFY_CLIENT_ID,
                client_secret=SPOTIFY_CLIENT_SECRET,
            )
        )
    except Exception:
        pass


# -------------------- СЕТЬ (С VPN И БЕЗ VPN) + KEEP-ALIVE ПУЛ --------------------

def is_proxy_reachable(proxy_url: str) -> bool:
    if not proxy_url:
        return False
    try:
        parsed = urllib.parse.urlparse(proxy_url)
        with socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 10809), timeout=0.15):
            return True
    except OSError:
        return False


def get_active_proxy() -> Optional[str]:
    mode = NET_STATE["mode"]
    url = NET_STATE["proxy_url"].strip()
    if mode == "direct" or not url:
        return None
    if mode == "proxy":
        return url
    return url if is_proxy_reachable(url) else None


async def get_http_client() -> httpx.AsyncClient:
    proxy = get_active_proxy()
    pkey = proxy or "DIRECT"
    if HTTP_POOL["client"] is not None and HTTP_POOL["proxy_key"] == pkey:
        return HTTP_POOL["client"]

    if HTTP_POOL["client"] is not None:
        try:
            await HTTP_POOL["client"].aclose()
        except Exception:
            pass

    kw = {
        "timeout": httpx.Timeout(20.0, connect=8.0),
        "follow_redirects": True,
        "headers": {"User-Agent": USER_AGENT},
        "limits": httpx.Limits(max_keepalive_connections=24, max_connections=48),
    }
    if proxy:
        kw["proxy"] = proxy
    HTTP_POOL["client"] = httpx.AsyncClient(**kw)
    HTTP_POOL["proxy_key"] = pkey
    return HTTP_POOL["client"]


# -------------------- SOUNDCLOUD API V2 + YT-DLP РЕЗЕРВ --------------------

async def _validate_sc_client_id(client: httpx.AsyncClient, cid: str) -> bool:
    if not cid or len(cid) < 16:
        return False
    try:
        r = await client.get(
            "https://api-v2.soundcloud.com/search/tracks",
            params={"q": "test", "limit": 1, "client_id": cid},
            headers=SC_HEADERS,
            timeout=6.0,
        )
        return r.status_code == 200
    except Exception:
        return False


async def get_sc_client_id(force_refresh: bool = False) -> str:
    now = time.time()
    if not force_refresh and SC_STATE["client_id"] and (now - SC_STATE["fetched_at"] < 21600):
        return SC_STATE["client_id"]

    async with SC_LOCK:
        now = time.time()
        if not force_refresh and SC_STATE["client_id"] and (now - SC_STATE["fetched_at"] < 21600):
            return SC_STATE["client_id"]

        client = await get_http_client()
        candidates: list[str] = []
        if SC_STATE["client_id"] and not force_refresh:
            if await _validate_sc_client_id(client, SC_STATE["client_id"]):
                SC_STATE["fetched_at"] = time.time()
                return SC_STATE["client_id"]
            candidates.append(SC_STATE["client_id"])

        try:
            home = await client.get("https://soundcloud.com", headers={"User-Agent": USER_AGENT})
            scripts = re.findall(r'https://a-v2\.sndcdn\.com/assets/[^"\']+\.js', home.text)
            for js_url in reversed(scripts):
                try:
                    js = await client.get(js_url, headers={"User-Agent": USER_AGENT})
                    found = re.findall(r'client_id\s*:\s*"([a-zA-Z0-9_-]{32})"', js.text)
                    for cid in found:
                        if cid not in candidates:
                            candidates.append(cid)
                            if await _validate_sc_client_id(client, cid):
                                SC_STATE["client_id"] = cid
                                SC_STATE["fetched_at"] = time.time()
                                return cid
                except Exception:
                    continue
        except Exception:
            pass

    return SC_STATE["client_id"]


async def sc_api_get(path_or_url: str, params: Optional[dict] = None) -> Optional[dict]:
    client = await get_http_client()
    url = path_or_url if path_or_url.startswith("http") else f"https://api-v2.soundcloud.com{path_or_url}"

    for attempt in range(2):
        cid = await get_sc_client_id(force_refresh=(attempt == 1))
        if not cid:
            return None
        q = dict(params or {})
        q["client_id"] = cid
        try:
            r = await client.get(url, params=q, headers=SC_HEADERS)
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403) and attempt == 0:
                continue
            return None
        except Exception:
            if attempt == 1:
                return None
    return None


CENSORED_MARKERS = ("clean version", "radio edit", "censored", "clean edit", "(clean)", "[clean]")


def is_censored_title(title: str) -> bool:
    low = (title or "").lower()
    return any(m in low for m in CENSORED_MARKERS)


def sc_hi_res_art(url: Optional[str]) -> str:
    if not url:
        return ""
    return url.replace("-large", "-t500x500").replace("-t50x50", "-t500x500")


def pick_sc_transcoding(item: dict) -> tuple[str, str, bool]:
    """Выбираем progressive MP3 (мгновенный старт), иначе незашифрованный HLS."""
    trans = (item.get("media") or {}).get("transcodings") or []
    prog_mp3 = ""
    hls_mp3 = ""
    prog_any = ""
    hls_ogg = ""
    hls_mp4 = ""

    for t in trans:
        if t.get("snipped"):
            continue
        proto = ((t.get("format") or {}).get("protocol") or "").lower()
        mime = ((t.get("format") or {}).get("mime_type") or "").lower()
        t_url = t.get("url") or ""
        if not t_url or "encrypted" in proto or "ctr" in proto or "cbc" in proto:
            continue
        if proto == "progressive" and "mpeg" in mime:
            prog_mp3 = t_url
            break
        if proto == "progressive" and not prog_any:
            prog_any = t_url
        if proto == "hls" and "mpeg" in mime and not hls_mp3:
            hls_mp3 = t_url
        elif proto == "hls" and "ogg" in mime and not hls_ogg:
            hls_ogg = t_url
        elif proto == "hls" and "mp4" in mime and not hls_mp4:
            hls_mp4 = t_url

    if prog_mp3:
        return prog_mp3, "audio/mpeg", False
    if hls_mp3:
        return hls_mp3, "audio/mpeg", True
    if prog_any:
        return prog_any, "audio/mpeg", False
    if hls_ogg:
        return hls_ogg, "audio/ogg", True
    if hls_mp4:
        return hls_mp4, "audio/mp4", True
    return "", "", False


def sc_item_to_track(item: dict, uncensored: bool = True) -> Optional[dict]:
    if not item or not item.get("id"):
        return None
    if item.get("policy") in ("SNIP", "BLOCK") or item.get("monetization_model") == "SUB_HIGH_TIER":
        return None
    title = item.get("title") or "Unknown"
    if uncensored and is_censored_title(title):
        return None
    trans_url, _, is_hls = pick_sc_transcoding(item)
    if not trans_url:
        return None

    user = item.get("user") or {}
    dur_ms = item.get("duration") or item.get("full_duration") or 0
    cover = sc_hi_res_art(item.get("artwork_url") or user.get("avatar_url"))
    track_auth = item.get("track_authorization") or ""
    hint = f"{trans_url}||{track_auth}" if track_auth else trans_url
    return {
        "id": f"sc_{item['id']}",
        "title": title,
        "artist": user.get("username") or "SoundCloud",
        "artist_id": str(user.get("id") or ""),
        "source": "soundcloud",
        "source_url": item.get("permalink_url") or "",
        "stream_hint": hint,
        "is_hls": is_hls,
        "cover": cover,
        "duration": int(dur_ms / 1000),
        "explicit": True,
    }


async def hydrate_sc_tracks(raw_tracks: list[dict], uncensored: bool = True) -> list[dict]:
    full_map: dict[int, dict] = {}
    missing_ids: list[int] = []
    ordered_ids: list[int] = []

    for item in raw_tracks:
        tid = item.get("id")
        if not tid:
            continue
        ordered_ids.append(tid)
        if item.get("media") and item.get("title"):
            full_map[tid] = item
        else:
            missing_ids.append(tid)

    for i in range(0, len(missing_ids), 40):
        chunk = missing_ids[i:i + 40]
        data = await sc_api_get("/tracks", {"ids": ",".join(str(x) for x in chunk)})
        if isinstance(data, list):
            for t in data:
                if t.get("id"):
                    full_map[t["id"]] = t

    out = []
    for tid in ordered_ids:
        t = sc_item_to_track(full_map.get(tid) or {}, uncensored=uncensored)
        if t:
            out.append(t)
    return out


async def _fetch_transcoding_url(trans_url: str, track_auth: str = "") -> str:
    params = {}
    if track_auth:
        params["track_authorization"] = track_auth
    data = await sc_api_get(trans_url, params)
    return (data or {}).get("url") or ""


def _pick_from_ydl_info(info: Optional[dict]) -> Optional[tuple[str, str, bool]]:
    if not info:
        return None
    formats = info.get("formats") or []
    prog = []
    hls = []
    for f in formats:
        url = f.get("url")
        if not url:
            continue
        proto = (f.get("protocol") or "").lower()
        ext = (f.get("ext") or "").lower()
        if "encrypted" in proto or "drm" in proto:
            continue
        mime = "audio/ogg" if ext in ("ogg", "opus") else ("audio/mp4" if ext in ("m4a", "mp4") else "audio/mpeg")
        score = float(f.get("abr") or 0) + (50 if ext == "mp3" else 20)
        if "m3u8" in proto or ext == "m3u8":
            hls.append((score, url, mime))
        else:
            prog.append((score, url, mime))
    if prog:
        prog.sort(key=lambda x: x[0], reverse=True)
        return prog[0][1], prog[0][2], False
    if hls:
        hls.sort(key=lambda x: x[0], reverse=True)
        return hls[0][1], hls[0][2], True
    if info.get("url"):
        u = info["url"]
        return u, "audio/mpeg", (".m3u8" in u)
    return None


def _ytdlp_sc_fallback_sync(source_url: str, query_text: str) -> Optional[tuple[str, str, bool]]:
    """Резерв через yt-dlp, если прямой SC API v2 медиа-эндпоинт не отдал поток."""
    if not yt_dlp:
        return None
    opts = {
        "quiet": True,
        "no_warnings": True,
        "nocheckcertificate": True,
        "geo_bypass": True,
        "socket_timeout": 10,
        "format": "bestaudio[protocol=http]/bestaudio[protocol=https]/bestaudio/best",
    }
    proxy = get_active_proxy()
    if proxy:
        opts["proxy"] = proxy

    targets = []
    if source_url.startswith("https://soundcloud.com/"):
        targets.append(source_url)
    if query_text:
        targets.append(f"scsearch5:{query_text}")

    for target in targets:
        try:
            if target.startswith("scsearch"):
                flat_opts = dict(opts)
                flat_opts["extract_flat"] = True
                flat_opts["ignoreerrors"] = True
                with yt_dlp.YoutubeDL(flat_opts) as ydl:
                    listing = ydl.extract_info(target, download=False)
                entries = [e for e in ((listing or {}).get("entries") or []) if e]
                for cand in entries[:5]:
                    if int(cand.get("duration") or 0) == 30:
                        continue
                    c_url = cand.get("url") or cand.get("webpage_url")
                    if not c_url:
                        continue
                    try:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info = ydl.extract_info(c_url, download=False)
                        res = _pick_from_ydl_info(info)
                        if res:
                            return res
                    except Exception:
                        continue
            else:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(target, download=False)
                res = _pick_from_ydl_info(info)
                if res:
                    return res
        except Exception:
            continue
    return None


def _clean_search_query(artist: str, title: str) -> str:
    clean_t = re.sub(r"\(.*?\)|\[.*?\]", "", title or "")
    clean_a = re.sub(r"[^\w\sа-яА-ЯёЁ-]", " ", artist or "")
    clean_t = re.sub(r"[^\w\sа-яА-ЯёЁ-]", " ", clean_t)
    if clean_a.strip() and clean_a.strip().lower() in clean_t.lower():
        return " ".join(clean_t.split())
    return " ".join(f"{clean_a} {clean_t}".split())


async def resolve_stream_fast(
    source_url: str,
    stream_hint: str = "",
    track_id: str = "",
    artist: str = "",
    title: str = "",
    uncensored: bool = True,
    force_refresh: bool = False,
) -> tuple[str, str, bool]:
    now = time.time()
    cache_key = f"{track_id or stream_hint or source_url}::{NET_STATE['mode']}"
    if not force_refresh and cache_key in STREAM_CACHE:
        url, mime, is_hls, exp = STREAM_CACHE[cache_key]
        if now < exp:
            return url, mime, is_hls

    # 1. Мгновенный путь: готовый transcoding URL + track_authorization (~100 мс)
    if not force_refresh and stream_hint.startswith("http"):
        t_url, t_auth = stream_hint.split("||", 1) if "||" in stream_hint else (stream_hint, "")
        direct = await _fetch_transcoding_url(t_url, t_auth)
        if direct:
            is_hls = ("/hls" in t_url) or (".m3u8" in direct)
            mime = "audio/ogg" if "opus" in t_url else ("audio/mp4" if "aac" in t_url else "audio/mpeg")
            STREAM_CACHE[cache_key] = (direct, mime, is_hls, now + 900)
            return direct, mime, is_hls

    # 2. Обновляем метаданные трека по SC ID или веб-ссылке SoundCloud
    item = None
    if track_id.startswith("sc_") and track_id[3:].isdigit():
        item = await sc_api_get(f"/tracks/{track_id[3:]}")
    if (not item or not pick_sc_transcoding(item)[0]) and source_url.startswith("https://soundcloud.com/"):
        resolved = await sc_api_get("/resolve", {"url": source_url})
        if resolved and resolved.get("kind") == "track":
            item = resolved

    if item:
        trans_url, mime, is_hls = pick_sc_transcoding(item)
        if trans_url:
            direct = await _fetch_transcoding_url(trans_url, item.get("track_authorization") or "")
            if direct:
                STREAM_CACHE[cache_key] = (direct, mime, is_hls, now + 900)
                return direct, mime, is_hls

    # 3. Поиск свободной копии на SoundCloud (чистим скобки и спецсимволы вроде ★)
    raw_q = source_url.split(":", 1)[1].strip() if source_url.startswith(("spmatch:", "scmatch:")) else _clean_search_query(artist, title)
    if raw_q:
        data = await sc_api_get("/search/tracks", {"q": raw_q, "limit": 10})
        for cand in (data or {}).get("collection", []):
            if not sc_item_to_track(cand, uncensored=uncensored):
                continue
            trans_url, mime, is_hls = pick_sc_transcoding(cand)
            if trans_url:
                direct = await _fetch_transcoding_url(trans_url, cand.get("track_authorization") or "")
                if direct:
                    STREAM_CACHE[cache_key] = (direct, mime, is_hls, now + 900)
                    return direct, mime, is_hls

    # 4. Надёжный резерв через yt-dlp
    loop = asyncio.get_running_loop()
    ydl_res = await loop.run_in_executor(None, _ytdlp_sc_fallback_sync, source_url, raw_q)
    if ydl_res:
        direct, mime, is_hls = ydl_res
        STREAM_CACHE[cache_key] = (direct, mime, is_hls, now + 900)
        return direct, mime, is_hls

    raise RuntimeError("Трек недоступен на SoundCloud (DRM/гео-блок или нет сети)")


# -------------------- БАЗА ДАННЫХ (SQLite) & FASTAPI LIFESPAN --------------------

def _silence_win_asyncio(loop, context):
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    loop.default_exception_handler(context)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        asyncio.get_running_loop().set_exception_handler(_silence_win_asyncio)
    except Exception:
        pass
    asyncio.create_task(get_sc_client_id())
    yield
    if HTTP_POOL["client"] is not None:
        try:
            await HTTP_POOL["client"].aclose()
        except Exception:
            pass


app = FastAPI(title="OmniSound Ultra v1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tracks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL,
                source TEXT NOT NULL, source_url TEXT NOT NULL, cover TEXT DEFAULT '',
                duration INTEGER DEFAULT 0, explicit INTEGER DEFAULT 1, plays INTEGER DEFAULT 0,
                local_path TEXT DEFAULT '', added_at INTEGER DEFAULT 0,
                is_liked INTEGER DEFAULT 0, liked_at INTEGER DEFAULT 0, last_played_at INTEGER DEFAULT 0,
                stream_hint TEXT DEFAULT ''
            )
        """)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(tracks)").fetchall()}
        for col, ctype in (
            ("is_liked", "INTEGER DEFAULT 0"),
            ("liked_at", "INTEGER DEFAULT 0"),
            ("last_played_at", "INTEGER DEFAULT 0"),
            ("stream_hint", "TEXT DEFAULT ''"),
        ):
            if col not in cols:
                conn.execute(f"ALTER TABLE tracks ADD COLUMN {col} {ctype}")
        conn.execute("CREATE TABLE IF NOT EXISTS playlists (id TEXT PRIMARY KEY, name TEXT NOT NULL, created_at INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS playlist_tracks (playlist_id TEXT NOT NULL, track_id TEXT NOT NULL, added_at INTEGER NOT NULL, PRIMARY KEY (playlist_id, track_id))")
        conn.execute("CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY, name TEXT NOT NULL, avatar TEXT DEFAULT '', source TEXT DEFAULT 'soundcloud', subscribed_at INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS track_chords (track_id TEXT PRIMARY KEY, chords_text TEXT NOT NULL, tuning TEXT DEFAULT 'Standard (E A D G B E)', updated_at INTEGER NOT NULL)")
        conn.execute("CREATE TABLE IF NOT EXISTS comments (id INTEGER PRIMARY KEY AUTOINCREMENT, track_id TEXT NOT NULL, timestamp_sec REAL NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL, created_at INTEGER NOT NULL)")
        conn.commit()


TRACK_SELECT = """
    SELECT id, title, artist, source, source_url, cover, duration, explicit,
           plays, local_path, added_at, is_liked, liked_at, last_played_at, stream_hint
    FROM tracks
"""


def db_row_to_track(r) -> dict:
    return {
        "id": r[0], "title": r[1], "artist": r[2], "source": r[3], "source_url": r[4],
        "cover": r[5], "duration": r[6], "explicit": bool(r[7]), "plays": r[8],
        "local_path": r[9], "added_at": r[10], "is_liked": bool(r[11]),
        "liked_at": r[12], "last_played_at": r[13], "stream_hint": r[14] or "",
    }


def get_liked_ids() -> set[str]:
    with sqlite3.connect(DB_PATH) as conn:
        return {r[0] for r in conn.execute("SELECT id FROM tracks WHERE is_liked = 1").fetchall()}


def get_subscribed_ids() -> set[str]:
    with sqlite3.connect(DB_PATH) as conn:
        return {r[0] for r in conn.execute("SELECT id FROM subscriptions").fetchall()}


def enrich_tracks(tracks: list[dict]) -> list[dict]:
    liked = get_liked_ids()
    for t in tracks:
        t["is_liked"] = t["id"] in liked
    return tracks


def upsert_track(track: dict, mark_liked: Optional[bool] = None, mark_played: bool = False) -> dict:
    now = int(time.time())
    if not track.get("id"):
        track["id"] = f"trk_{uuid.uuid4().hex[:10]}"
    with sqlite3.connect(DB_PATH) as conn:
        ex = conn.execute("SELECT is_liked, liked_at, plays, last_played_at FROM tracks WHERE id = ?", (track["id"],)).fetchone()
        is_liked, liked_at, plays, last_played_at = ex if ex else (0, 0, 0, 0)
        if mark_liked is True:
            is_liked, liked_at = 1, now
        elif mark_liked is False:
            is_liked, liked_at = 0, 0
        if mark_played:
            plays += 1
            last_played_at = now
        conn.execute("""
            INSERT INTO tracks (id, title, artist, source, source_url, cover, duration, explicit, plays, local_path, added_at, is_liked, liked_at, last_played_at, stream_hint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title, artist=excluded.artist,
                cover=CASE WHEN excluded.cover != '' THEN excluded.cover ELSE tracks.cover END,
                duration=CASE WHEN excluded.duration > 0 THEN excluded.duration ELSE tracks.duration END,
                stream_hint=CASE WHEN excluded.stream_hint != '' THEN excluded.stream_hint ELSE tracks.stream_hint END,
                plays=excluded.plays, is_liked=excluded.is_liked, liked_at=excluded.liked_at, last_played_at=excluded.last_played_at
        """, (
            track["id"], track["title"], track["artist"], track.get("source", "soundcloud"), track.get("source_url", ""),
            track.get("cover", ""), int(track.get("duration") or 0), 1 if track.get("explicit", True) else 0,
            plays, track.get("local_path", ""), now, is_liked, liked_at, last_played_at, track.get("stream_hint", ""),
        ))
        conn.commit()
    track["is_liked"], track["plays"] = bool(is_liked), plays
    return track


# -------------------- СБОРКА HLS + RANGE-СТРИМИНГ --------------------

def _serve_bytes_with_range(data: bytes, media_type: str, range_header: Optional[str]) -> Response:
    total = len(data)
    headers = {"Access-Control-Allow-Origin": "*", "Accept-Ranges": "bytes"}
    if range_header and range_header.startswith("bytes="):
        try:
            spec = range_header.replace("bytes=", "").split(",")[0].strip()
            start_s, end_s = spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else total - 1
            start = max(0, min(start, total - 1))
            end = max(start, min(end, total - 1))
            chunk = data[start:end + 1]
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
            headers["Content-Length"] = str(len(chunk))
            return Response(content=chunk, status_code=206, media_type=media_type, headers=headers)
        except Exception:
            pass
    headers["Content-Length"] = str(total)
    return Response(content=data, status_code=200, media_type=media_type, headers=headers)


async def _download_hls_assembled(client: httpx.AsyncClient, m3u_url: str, mime: str) -> Optional[bytes]:
    now = time.time()
    cached = HLS_BYTES_CACHE.get(m3u_url)
    if cached and now < cached[2]:
        return cached[0]

    try:
        m3u = await client.get(m3u_url)
    except Exception:
        return None
    if m3u.status_code != 200:
        return None

    seg_urls: list[str] = []
    for line in m3u.text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#EXT-X-MAP:"):
            m_uri = re.search(r'URI="([^"]+)"', s)
            if m_uri:
                seg_urls.append(urllib.parse.urljoin(m3u_url, m_uri.group(1)))
        elif not s.startswith("#"):
            seg_urls.append(urllib.parse.urljoin(m3u_url, s))

    # Слишком длинные сеты (>13 мин) не держим целиком в памяти
    if not seg_urls or len(seg_urls) > 85:
        return None

    sem = asyncio.Semaphore(12)

    async def fetch_seg(u: str) -> bytes:
        async with sem:
            try:
                r = await client.get(u)
                return r.content if r.status_code == 200 else b""
            except Exception:
                return b""

    parts = await asyncio.gather(*(fetch_seg(u) for u in seg_urls))
    full_data = b"".join(parts)
    if not full_data:
        return None

    if len(HLS_BYTES_CACHE) >= 10:
        oldest_key = min(HLS_BYTES_CACHE, key=lambda k: HLS_BYTES_CACHE[k][2])
        HLS_BYTES_CACHE.pop(oldest_key, None)
    HLS_BYTES_CACHE[m3u_url] = (full_data, mime, now + 900)
    return full_data


# -------------------- API ЭНДПОИНТЫ --------------------

@app.get("/", response_class=HTMLResponse)
async def serve_index():
    f = WEB_DIR / "index.html"
    return HTMLResponse(f.read_text(encoding="utf-8")) if f.exists() else HTMLResponse("<h1>web/index.html не найден</h1>", status_code=404)


@app.get("/api/status")
async def api_status():
    return {
        "soundcloud_ready": bool(SC_STATE["client_id"]),
        "network_mode": NET_STATE["mode"],
        "proxy_url": NET_STATE["proxy_url"],
        "proxy_active": bool(get_active_proxy()),
    }


class NetworkIn(BaseModel):
    mode: str = "auto"
    proxy_url: Optional[str] = None


@app.post("/api/network")
async def api_set_network(body: NetworkIn):
    if body.mode in ("auto", "proxy", "direct"):
        NET_STATE["mode"] = body.mode
    if body.proxy_url is not None:
        NET_STATE["proxy_url"] = body.proxy_url.strip()
    STREAM_CACHE.clear()
    HLS_BYTES_CACHE.clear()
    await get_sc_client_id(force_refresh=True)
    return await api_status()


@app.get("/api/img")
async def api_image_proxy(url: str = Query(...)):
    if not url.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Bad URL")
    now = time.time()
    if url in IMG_CACHE and now < IMG_CACHE[url][2]:
        return Response(content=IMG_CACHE[url][0], media_type=IMG_CACHE[url][1], headers={"Cache-Control": "public, max-age=86400"})
    try:
        client = await get_http_client()
        r = await client.get(url)
        if r.status_code == 200 and r.content:
            ctype = r.headers.get("content-type", "image/jpeg")
            if len(IMG_CACHE) > 400:
                IMG_CACHE.clear()
            IMG_CACHE[url] = (r.content, ctype, now + 3600)
            return Response(content=r.content, media_type=ctype, headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="Image unavailable")


@app.get("/api/search")
async def api_search(
    q: str = Query(..., min_length=1),
    category: str = Query("all"),
    uncensored: bool = Query(True),
):
    tasks = {}
    if category in ("all", "tracks"):
        tasks["tracks"] = sc_api_get("/search/tracks", {"q": q, "limit": 45})
    if category in ("all", "artists"):
        tasks["artists"] = sc_api_get("/search/users", {"q": q, "limit": 8})
    if category in ("all", "albums"):
        tasks["albums"] = sc_api_get("/search/albums", {"q": q, "limit": 12})
    if category in ("all", "playlists"):
        tasks["playlists"] = sc_api_get("/search/playlists_without_albums", {"q": q, "limit": 10})

    keys = list(tasks.keys())
    res_map = dict(zip(keys, await asyncio.gather(*tasks.values(), return_exceptions=True)))

    tracks, artists, albums, playlists = [], [], [], []

    if isinstance(res_map.get("tracks"), dict):
        for it in res_map["tracks"].get("collection", []):
            tr = sc_item_to_track(it, uncensored=uncensored)
            if tr:
                tracks.append(tr)

    if isinstance(res_map.get("artists"), dict):
        sub_ids = get_subscribed_ids()
        for u in res_map["artists"].get("collection", []):
            uid = str(u.get("id") or "")
            if not uid:
                continue
            followers = u.get("followers_count") or 0
            sub_txt = f"{followers:,}".replace(",", " ") + " подп." if followers else "Исполнитель"
            artists.append({
                "id": uid,
                "name": u.get("username") or "Artist",
                "avatar": sc_hi_res_art(u.get("avatar_url")),
                "subscribers": sub_txt,
                "source": "soundcloud",
                "subscribed": uid in sub_ids,
            })

    if isinstance(res_map.get("albums"), dict):
        for al in res_map["albums"].get("collection", []):
            aid = str(al.get("id") or "")
            if not aid:
                continue
            user = al.get("user") or {}
            stype = (al.get("set_type") or "album").lower()
            year = (al.get("release_date") or al.get("created_at") or "")[:4]
            cover = sc_hi_res_art(al.get("artwork_url") or (al.get("tracks") or [{}])[0].get("artwork_url") or user.get("avatar_url"))
            albums.append({
                "id": aid,
                "title": al.get("title") or "Альбом",
                "artist": user.get("username") or "",
                "year": year,
                "type": "EP / Сингл" if stype in ("ep", "single") else "Альбом",
                "cover": cover,
                "source": "soundcloud",
            })

    if isinstance(res_map.get("playlists"), dict):
        for pl in res_map["playlists"].get("collection", []):
            pid = str(pl.get("id") or "")
            if not pid:
                continue
            user = pl.get("user") or {}
            cover = sc_hi_res_art(pl.get("artwork_url") or (pl.get("tracks") or [{}])[0].get("artwork_url") or user.get("avatar_url"))
            playlists.append({
                "id": pid,
                "title": pl.get("title") or "Плейлист",
                "author": user.get("username") or "SoundCloud",
                "count": str(pl.get("track_count") or ""),
                "cover": cover,
                "source": "soundcloud",
            })

    return {"tracks": enrich_tracks(tracks), "artists": artists, "albums": albums, "playlists": playlists}


@app.get("/api/artist/{artist_id}")
async def api_artist_detail(artist_id: str, name: str = Query(""), uncensored: bool = Query(True)):
    uid = artist_id
    if not uid.isdigit() and name:
        found = await sc_api_get("/search/users", {"q": name, "limit": 1})
        col = (found or {}).get("collection") or []
        if col and col[0].get("id"):
            uid = str(col[0]["id"])

    info = {
        "id": uid, "name": name or "Artist", "avatar": "", "subscribers": "",
        "source": "soundcloud", "tracks": [], "albums": [], "singles": [], "related": [], "liked_tracks": [],
    }

    if uid.isdigit():
        u_data, top_data, trk_data, alb_data, pl_data, rel_data = await asyncio.gather(
            sc_api_get(f"/users/{uid}"),
            sc_api_get(f"/users/{uid}/toptracks", {"limit": 25}),
            sc_api_get(f"/users/{uid}/tracks", {"limit": 25}),
            sc_api_get(f"/users/{uid}/albums", {"limit": 20}),
            sc_api_get(f"/users/{uid}/playlists_without_albums", {"limit": 12}),
            sc_api_get(f"/users/{uid}/relatedartists", {"limit": 8}),
            return_exceptions=True,
        )

        if isinstance(u_data, dict) and u_data.get("id"):
            info["name"] = u_data.get("username") or info["name"]
            info["avatar"] = sc_hi_res_art(u_data.get("avatar_url"))
            foll = u_data.get("followers_count") or 0
            info["subscribers"] = f"{foll:,}".replace(",", " ") + " подп." if foll else ""

        seen_t = set()
        for src_obj in (top_data, trk_data):
            if isinstance(src_obj, dict):
                for it in src_obj.get("collection", []):
                    tr = sc_item_to_track(it, uncensored=uncensored)
                    if tr and tr["id"] not in seen_t:
                        seen_t.add(tr["id"])
                        info["tracks"].append(tr)

        seen_sets = set()
        if isinstance(alb_data, dict):
            for al in alb_data.get("collection", []):
                aid = str(al.get("id") or "")
                if not aid or aid in seen_sets:
                    continue
                seen_sets.add(aid)
                stype = (al.get("set_type") or "album").lower()
                tcount = int(al.get("track_count") or 0)
                year = (al.get("release_date") or al.get("created_at") or "")[:4]
                cov = sc_hi_res_art(al.get("artwork_url") or (al.get("tracks") or [{}])[0].get("artwork_url") or info["avatar"])
                entry = {
                    "id": aid, "title": al.get("title") or "Релиз", "artist": info["name"],
                    "year": year, "type": "EP / Сингл" if (stype in ("ep", "single") or 0 < tcount <= 5) else "Альбом",
                    "cover": cov, "source": "soundcloud",
                }
                (info["singles"] if entry["type"] == "EP / Сингл" else info["albums"]).append(entry)

        if isinstance(pl_data, dict):
            for pl in pl_data.get("collection", []):
                pid = str(pl.get("id") or "")
                if not pid or pid in seen_sets:
                    continue
                seen_sets.add(pid)
                year = (pl.get("release_date") or pl.get("created_at") or "")[:4]
                cov = sc_hi_res_art(pl.get("artwork_url") or (pl.get("tracks") or [{}])[0].get("artwork_url") or info["avatar"])
                info["singles"].append({
                    "id": pid, "title": pl.get("title") or "EP / Плейлист", "artist": info["name"],
                    "year": year, "type": "EP / Сборник", "cover": cov, "source": "soundcloud",
                })

        if isinstance(rel_data, dict):
            sub_ids = get_subscribed_ids()
            for r in rel_data.get("collection", []):
                rid = str(r.get("id") or "")
                if rid:
                    info["related"].append({
                        "id": rid, "name": r.get("username") or "Артист",
                        "avatar": sc_hi_res_art(r.get("avatar_url")),
                        "subscribers": "Исполнитель", "source": "soundcloud",
                        "subscribed": rid in sub_ids,
                    })

    if not info["tracks"] and info["name"]:
        sr = await sc_api_get("/search/tracks", {"q": info["name"], "limit": 20})
        for it in (sr or {}).get("collection", []):
            tr = sc_item_to_track(it, uncensored=uncensored)
            if tr:
                info["tracks"].append(tr)

    info["tracks"] = enrich_tracks(info["tracks"])
    info["subscribed"] = info["id"] in get_subscribed_ids()

    if info["name"]:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute(
                f"{TRACK_SELECT} WHERE is_liked = 1 AND lower(artist) LIKE ? ORDER BY liked_at DESC",
                (f"%{info['name'].lower()}%",),
            ).fetchall()
            info["liked_tracks"] = [db_row_to_track(r) for r in rows]
    return info


@app.get("/api/album/{album_id}")
async def api_album_detail(album_id: str, uncensored: bool = Query(True)):
    data = await sc_api_get(f"/playlists/{album_id}")
    if not data:
        raise HTTPException(status_code=404, detail="Альбом не найден")
    user = data.get("user") or {}
    tracks = await hydrate_sc_tracks(data.get("tracks") or [], uncensored=uncensored)
    cover = sc_hi_res_art(data.get("artwork_url") or (tracks[0]["cover"] if tracks else "") or user.get("avatar_url"))
    stype = (data.get("set_type") or "album").lower()
    return {
        "id": str(data.get("id") or album_id),
        "title": data.get("title") or "Альбом",
        "artist": user.get("username") or "SoundCloud",
        "artist_id": str(user.get("id") or ""),
        "year": (data.get("release_date") or data.get("created_at") or "")[:4],
        "type": "EP / Сингл" if stype in ("ep", "single") else "Альбом",
        "cover": cover,
        "source": "soundcloud",
        "tracks": enrich_tracks(tracks),
    }


@app.get("/api/prefetch")
async def api_prefetch(
    url: str = Query(""),
    hint: str = Query(""),
    track_id: str = Query(""),
    artist: str = Query(""),
    title: str = Query(""),
    uncensored: bool = Query(True),
):
    try:
        direct_url, mime, is_hls = await resolve_stream_fast(
            url, stream_hint=hint, track_id=track_id, artist=artist, title=title, uncensored=uncensored
        )
        if is_hls or ".m3u8" in direct_url:
            client = await get_http_client()
            await _download_hls_assembled(client, direct_url, mime or "audio/mpeg")
        return {"ok": True}
    except Exception:
        return {"ok": False}


@app.get("/api/stream")
async def api_stream(
    request: Request,
    url: str = Query(""),
    hint: str = Query(""),
    track_id: str = Query(""),
    local_path: str = Query(""),
    artist: str = Query(""),
    title: str = Query(""),
    uncensored: bool = Query(True),
):
    if local_path and Path(local_path).exists():
        p = Path(local_path)
        return FileResponse(p, media_type=mimetypes.guess_type(str(p))[0] or "audio/mpeg", headers={"Access-Control-Allow-Origin": "*"})

    client = await get_http_client()
    req_headers = {"User-Agent": USER_AGENT}
    if "range" in request.headers:
        req_headers["Range"] = request.headers["range"]

    for attempt in range(2):
        try:
            direct_url, mime, is_hls = await resolve_stream_fast(
                url, stream_hint=hint, track_id=track_id, artist=artist, title=title,
                uncensored=uncensored, force_refresh=(attempt == 1),
            )
        except Exception as e:
            raise HTTPException(status_code=502, detail=str(e))

        if is_hls or ".m3u8" in direct_url:
            assembled = await _download_hls_assembled(client, direct_url, mime or "audio/mpeg")
            if assembled:
                return _serve_bytes_with_range(assembled, mime or "audio/mpeg", request.headers.get("range"))

            # Потоковый фолбэк только для очень длинных миксов (>13 мин)
            m3u = await client.get(direct_url)
            if m3u.status_code != 200:
                if attempt == 0:
                    continue
                raise HTTPException(status_code=502, detail="HLS поток недоступен")
            seg_urls: list[str] = []
            for line in m3u.text.splitlines():
                s = line.strip()
                if not s:
                    continue
                if s.startswith("#EXT-X-MAP:"):
                    m_uri = re.search(r'URI="([^"]+)"', s)
                    if m_uri:
                        seg_urls.append(urllib.parse.urljoin(direct_url, m_uri.group(1)))
                elif not s.startswith("#"):
                    seg_urls.append(urllib.parse.urljoin(direct_url, s))

            async def hls_gen():
                for su in seg_urls:
                    async with client.stream("GET", su) as sr:
                        async for ch in sr.aiter_bytes(32768):
                            yield ch

            return StreamingResponse(hls_gen(), media_type=mime or "audio/mpeg", headers={"Access-Control-Allow-Origin": "*"})

        req = client.build_request("GET", direct_url, headers=req_headers)
        try:
            upstream = await client.send(req, stream=True)
        except Exception as e:
            if attempt == 0:
                continue
            raise HTTPException(status_code=502, detail=f"Ошибка сети: {e}")

        if upstream.status_code in (401, 403, 410) and attempt == 0:
            await upstream.aclose()
            continue

        resp_headers = {"Access-Control-Allow-Origin": "*", "Accept-Ranges": "bytes"}
        for h in ("content-type", "content-length", "content-range"):
            if h in upstream.headers:
                resp_headers[h.title()] = upstream.headers[h]

        async def byte_stream():
            try:
                async for chunk in upstream.aiter_bytes(65536):
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            byte_stream(),
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=upstream.headers.get("content-type", mime or "audio/mpeg"),
        )


# --- ЛАЙКИ, ИСТОРИЯ, ПОДПИСКИ, УМНАЯ ВОЛНА ---

@app.get("/api/liked")
async def api_get_liked():
    with sqlite3.connect(DB_PATH) as conn:
        return {"tracks": [db_row_to_track(r) for r in conn.execute(f"{TRACK_SELECT} WHERE is_liked = 1 ORDER BY liked_at DESC").fetchall()]}


@app.post("/api/like")
async def api_toggle_like(track: dict):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT is_liked FROM tracks WHERE id = ?", (track.get("id"),)).fetchone()
    new_state = not (bool(row[0]) if row else False)
    return {"ok": True, "is_liked": new_state, "track": upsert_track(track, mark_liked=new_state)}


@app.get("/api/history")
async def api_get_history():
    with sqlite3.connect(DB_PATH) as conn:
        return {"tracks": [db_row_to_track(r) for r in conn.execute(f"{TRACK_SELECT} WHERE last_played_at > 0 ORDER BY last_played_at DESC LIMIT 100").fetchall()]}


@app.delete("/api/history")
async def api_clear_history():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("UPDATE tracks SET last_played_at = 0")
        conn.commit()
    return {"ok": True}


@app.post("/api/play_count")
async def api_play_count(track: dict):
    upsert_track(track, mark_liked=None, mark_played=True)
    return {"ok": True}


class SubscriptionIn(BaseModel):
    id: str
    name: str
    avatar: str = ""
    source: str = "soundcloud"


@app.get("/api/subscriptions")
async def api_get_subscriptions():
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT id, name, avatar, source, subscribed_at FROM subscriptions ORDER BY subscribed_at DESC").fetchall()
    return {"subscriptions": [{"id": r[0], "name": r[1], "avatar": r[2], "source": r[3], "subscribed_at": r[4], "subscribed": True} for r in rows]}


@app.post("/api/subscriptions")
async def api_toggle_subscription(body: SubscriptionIn):
    with sqlite3.connect(DB_PATH) as conn:
        if conn.execute("SELECT 1 FROM subscriptions WHERE id = ?", (body.id,)).fetchone():
            conn.execute("DELETE FROM subscriptions WHERE id = ?", (body.id,))
            subscribed = False
        else:
            conn.execute("INSERT INTO subscriptions (id, name, avatar, source, subscribed_at) VALUES (?, ?, ?, ?, ?)", (body.id, body.name, body.avatar, "soundcloud", int(time.time())))
            subscribed = True
        conn.commit()
    return {"ok": True, "subscribed": subscribed}


@app.get("/api/wave")
async def api_smart_wave(uncensored: bool = Query(True)):
    with sqlite3.connect(DB_PATH) as conn:
        subs = conn.execute("SELECT id, name FROM subscriptions ORDER BY subscribed_at DESC LIMIT 8").fetchall()
        liked_tracks = [db_row_to_track(r) for r in conn.execute(f"{TRACK_SELECT} WHERE is_liked = 1 ORDER BY liked_at DESC LIMIT 12").fetchall()]

    tasks, basis = [], []
    for lt in [t for t in liked_tracks if t["id"].startswith("sc_") and t["id"][3:].isdigit()][:3]:
        basis.append(f"♥ {lt['artist']}")
        tasks.append(sc_api_get(f"/tracks/{lt['id'][3:]}/related", {"limit": 12}))

    for sid, sname in subs[:4]:
        basis.append(f"★ {sname}")
        if sid.isdigit():
            tasks.append(sc_api_get(f"/users/{sid}/toptracks", {"limit": 8}))
        else:
            tasks.append(sc_api_get("/search/tracks", {"q": sname, "limit": 8}))

    if not tasks and liked_tracks:
        for lt in liked_tracks[:4]:
            basis.append(f"♥ {lt['artist']}")
            tasks.append(sc_api_get("/search/tracks", {"q": lt["artist"], "limit": 8}))

    if not tasks:
        basis.append("Стартовый микс (лайкай треки и подписывайся на артистов)")
        tasks.append(sc_api_get("/search/tracks", {"q": "phonk underground rock", "limit": 24}))

    results = await asyncio.gather(*tasks, return_exceptions=True)
    collected, seen = [], set()
    for res in results:
        if isinstance(res, dict):
            for it in res.get("collection", []):
                tr = sc_item_to_track(it, uncensored=uncensored)
                if tr and tr["id"] not in seen:
                    seen.add(tr["id"])
                    collected.append(tr)

    random.shuffle(collected)
    return {"tracks": enrich_tracks(collected[:35]), "basis": list(dict.fromkeys(basis))[:5]}


# --- ПЛЕЙЛИСТЫ, ТЕКСТЫ, АККОРДЫ, ИМПОРТ, ФОН ---

class PlaylistIn(BaseModel):
    name: str


@app.get("/api/playlists")
async def api_get_playlists():
    with sqlite3.connect(DB_PATH) as conn:
        out = []
        for pid, name, created_at in conn.execute("SELECT id, name, created_at FROM playlists ORDER BY created_at DESC").fetchall():
            cnt = conn.execute("SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?", (pid,)).fetchone()[0]
            cov = conn.execute("SELECT t.cover FROM tracks t JOIN playlist_tracks pt ON pt.track_id = t.id WHERE pt.playlist_id = ? AND t.cover != '' ORDER BY pt.added_at DESC LIMIT 1", (pid,)).fetchone()
            out.append({"id": pid, "name": name, "count": cnt, "cover": cov[0] if cov else "", "created_at": created_at})
    return {"playlists": out}


@app.post("/api/playlists")
async def api_create_playlist(body: PlaylistIn):
    pid, name = f"pl_{uuid.uuid4().hex[:8]}", body.name.strip() or "Новый плейлист"
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO playlists (id, name, created_at) VALUES (?, ?, ?)", (pid, name, int(time.time())))
        conn.commit()
    return {"id": pid, "name": name}


@app.delete("/api/playlists/{pl_id}")
async def api_delete_playlist(pl_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (pl_id,))
        conn.execute("DELETE FROM playlists WHERE id = ?", (pl_id,))
        conn.commit()
    return {"ok": True}


@app.get("/api/playlists/{pl_id}")
async def api_get_playlist_tracks(pl_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        pl = conn.execute("SELECT id, name FROM playlists WHERE id = ?", (pl_id,)).fetchone()
        if not pl:
            raise HTTPException(status_code=404, detail="Плейлист не найден")
        rows = conn.execute("SELECT t.id, t.title, t.artist, t.source, t.source_url, t.cover, t.duration, t.explicit, t.plays, t.local_path, t.added_at, t.is_liked, t.liked_at, t.last_played_at, t.stream_hint FROM tracks t JOIN playlist_tracks pt ON pt.track_id = t.id WHERE pt.playlist_id = ? ORDER BY pt.added_at DESC", (pl_id,)).fetchall()
    return {"playlist": {"id": pl[0], "name": pl[1]}, "tracks": [db_row_to_track(r) for r in rows]}


@app.post("/api/playlists/{pl_id}/tracks")
async def api_add_track_to_playlist(pl_id: str, track: dict):
    saved = upsert_track(track, mark_liked=None)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT OR REPLACE INTO playlist_tracks (playlist_id, track_id, added_at) VALUES (?, ?, ?)", (pl_id, saved["id"], int(time.time())))
        conn.commit()
    return {"ok": True}


@app.delete("/api/playlists/{pl_id}/tracks/{track_id}")
async def api_remove_track_from_playlist(pl_id: str, track_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ? AND track_id = ?", (pl_id, track_id))
        conn.commit()
    return {"ok": True}


@app.get("/api/lyrics")
async def api_lyrics(artist: str = Query(""), title: str = Query("")):
    clean_title = re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()
    q = f"{artist} {clean_title}".strip()
    try:
        client = await get_http_client()
        r = await client.get("https://lrclib.net/api/search", params={"q": q})
        if r.status_code == 200 and r.json():
            items = r.json()
            best = next((i for i in items if i.get("syncedLyrics")), items[0])
            return {"synced": best.get("syncedLyrics") or "", "plain": best.get("plainLyrics") or ""}
    except Exception:
        pass
    return {"synced": "", "plain": ""}


@app.get("/api/chords")
async def api_get_chords(track_id: str = Query(""), artist: str = Query(""), title: str = Query("")):
    saved_text, tuning = "", "Standard (E A D G B E)"
    if track_id:
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT chords_text, tuning FROM track_chords WHERE track_id = ?", (track_id,)).fetchone()
            if row:
                saved_text, tuning = row
    clean_title = re.sub(r"\(.*?\)|\[.*?\]", "", title).strip()
    pattern = f"{artist} {clean_title}".strip()
    songsterr = []
    if pattern:
        try:
            client = await get_http_client()
            r = await client.get("https://www.songsterr.com/a/ra/songs.json", params={"pattern": pattern})
            if r.status_code == 200:
                songsterr = [
                    {
                        "id": s.get("id"),
                        "title": s.get("title", ""),
                        "artist": (s.get("artist") or {}).get("name", ""),
                        "url": f"https://www.songsterr.com/a/wsa/{s.get('id')}",
                    }
                    for s in r.json()[:5]
                ]
        except Exception:
            pass
    q_enc = urllib.parse.quote(pattern)
    return {
        "saved_text": saved_text,
        "tuning": tuning,
        "songsterr": songsterr,
        "links": [
            {"name": "Songsterr (Табы)", "url": f"https://www.songsterr.com/?pattern={q_enc}"},
            {"name": "AmDm (Аккорды RU)", "url": f"https://amdm.ru/search/?q={q_enc}"},
            {"name": "Ultimate Guitar", "url": f"https://www.ultimate-guitar.com/search.php?search_type=title&value={q_enc}"},
        ],
    }


class ChordsSaveIn(BaseModel):
    track_id: str
    chords_text: str
    tuning: str = "Standard (E A D G B E)"


@app.post("/api/chords")
async def api_save_chords(body: ChordsSaveIn):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO track_chords (track_id, chords_text, tuning, updated_at) VALUES (?, ?, ?, ?) ON CONFLICT(track_id) DO UPDATE SET chords_text=excluded.chords_text, tuning=excluded.tuning, updated_at=excluded.updated_at",
            (body.track_id, body.chords_text, body.tuning, int(time.time())),
        )
        conn.commit()
    return {"ok": True}


class CommentIn(BaseModel):
    timestamp_sec: float
    author: str = "Вы"
    text: str


@app.get("/api/comments/{track_id}")
async def api_get_comments(track_id: str):
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT id, timestamp_sec, author, text, created_at FROM comments WHERE track_id = ? ORDER BY timestamp_sec ASC", (track_id,)).fetchall()
    return {"comments": [{"id": r[0], "timestamp_sec": r[1], "author": r[2], "text": r[3], "created_at": r[4]} for r in rows]}


@app.post("/api/comments/{track_id}")
async def api_add_comment(track_id: str, body: CommentIn):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO comments (track_id, timestamp_sec, author, text, created_at) VALUES (?, ?, ?, ?, ?)", (track_id, body.timestamp_sec, body.author[:30], body.text[:240], int(time.time())))
        conn.commit()
    return {"ok": True}


def attach_to_new_playlist(name: str, tracks: list[dict]):
    if not tracks:
        return None
    pid, now = f"pl_{uuid.uuid4().hex[:8]}", int(time.time())
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("INSERT INTO playlists (id, name, created_at) VALUES (?, ?, ?)", (pid, name, now))
        for i, t in enumerate(tracks):
            conn.execute("INSERT OR REPLACE INTO playlist_tracks (playlist_id, track_id, added_at) VALUES (?, ?, ?)", (pid, t["id"], now + i))
        conn.commit()
    return pid


class ImportUrlIn(BaseModel):
    url: str


@app.post("/api/import/url")
async def api_import_url(body: ImportUrlIn):
    url, imported = body.url.strip(), []

    if "soundcloud.com" in url:
        resolved = await sc_api_get("/resolve", {"url": url})
        if not resolved:
            raise HTTPException(status_code=400, detail="Не удалось разобрать ссылку SoundCloud")
        if resolved.get("kind") == "track":
            tr = sc_item_to_track(resolved, uncensored=True)
            if tr:
                imported.append(upsert_track(tr, mark_liked=True))
        elif resolved.get("kind") == "playlist":
            tracks = await hydrate_sc_tracks(resolved.get("tracks") or [], uncensored=True)
            for tr in tracks:
                imported.append(upsert_track(tr, mark_liked=True))
            attach_to_new_playlist((resolved.get("title") or "SoundCloud Import")[:45], imported)
        return {"imported": len(imported), "tracks": imported}

    if "open.spotify.com" in url:
        m_pl, m_tr = re.search(r"playlist/([A-Za-z0-9]+)", url), re.search(r"track/([A-Za-z0-9]+)", url)
        if sp_client and (m_pl or m_tr):
            try:
                if m_pl:
                    pl_name = (sp_client.playlist(m_pl.group(1), fields="name") or {}).get("name") or "Spotify Import"
                    for row in sp_client.playlist_items(m_pl.group(1), limit=50).get("items", []):
                        tr = row.get("track")
                        if not tr:
                            continue
                        artists = ", ".join(a["name"] for a in tr.get("artists", []))
                        imgs = tr.get("album", {}).get("images", [])
                        imported.append(upsert_track({"id": f"sp_{tr['id']}", "title": tr["name"], "artist": artists, "source": "import", "source_url": f"scmatch:{artists} - {tr['name']}", "cover": imgs[0]["url"] if imgs else "", "duration": int((tr.get("duration_ms") or 0) / 1000), "explicit": True}, mark_liked=True))
                    attach_to_new_playlist(f"Spotify: {pl_name}", imported)
                else:
                    tr = sp_client.track(m_tr.group(1))
                    artists = ", ".join(a["name"] for a in tr.get("artists", []))
                    imgs = tr.get("album", {}).get("images", [])
                    imported.append(upsert_track({"id": f"sp_{tr['id']}", "title": tr["name"], "artist": artists, "source": "import", "source_url": f"scmatch:{artists} - {tr['name']}", "cover": imgs[0]["url"] if imgs else "", "duration": int((tr.get("duration_ms") or 0) / 1000), "explicit": True}, mark_liked=True))
                return {"imported": len(imported), "tracks": imported}
            except Exception:
                pass
        try:
            client = await get_http_client()
            r = await client.get("https://open.spotify.com/oembed", params={"url": url})
            if r.status_code == 200:
                d = r.json()
                title = d.get("title", "Spotify Track")
                t = upsert_track({"id": f"sp_{uuid.uuid4().hex[:8]}", "title": title, "artist": "Spotify Import", "source": "import", "source_url": f"scmatch:{title}", "cover": d.get("thumbnail_url", ""), "duration": 0, "explicit": True}, mark_liked=True)
                return {"imported": 1, "tracks": [t]}
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Ошибка импорта Spotify: {e}")

    raise HTTPException(status_code=400, detail="Поддерживаются ссылки SoundCloud и Spotify")


class ImportTextIn(BaseModel):
    text: str
    playlist_name: str = ""


@app.post("/api/import/text")
async def api_import_text(body: ImportTextIn):
    imported = []
    for raw in body.text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if " - " in line:
            artist, title = line.split(" - ", 1)
        elif "," in line and len(line.split(",")) >= 2:
            parts = [p.strip().strip('"') for p in line.split(",")]
            title, artist = parts[0], parts[1]
            if title.lower() in ("track", "title", "name"):
                continue
        else:
            artist, title = "Imported", line
        imported.append(upsert_track({"id": f"imp_{uuid.uuid4().hex[:10]}", "title": title.strip(), "artist": artist.strip(), "source": "import", "source_url": f"scmatch:{artist.strip()} - {title.strip()}", "cover": "", "duration": 0, "explicit": True}, mark_liked=True))
    if body.playlist_name.strip() and imported:
        attach_to_new_playlist(body.playlist_name.strip(), imported)
    return {"imported": len(imported), "tracks": imported}


@app.post("/api/import/local")
async def api_import_local(files: list[UploadFile] = File(...)):
    imported = []
    for f in files:
        safe = f"{uuid.uuid4().hex[:6]}_{Path(f.filename).name}"
        dest = MEDIA_DIR / safe
        dest.write_bytes(await f.read())
        stem = Path(f.filename).stem
        artist, title = stem.split(" - ", 1) if " - " in stem else ("Local File", stem)
        imported.append(upsert_track({"id": f"loc_{uuid.uuid4().hex[:10]}", "title": title.strip(), "artist": artist.strip(), "source": "local", "source_url": f"local://{safe}", "cover": "", "duration": 0, "explicit": True, "local_path": str(dest)}, mark_liked=True))
    return {"imported": len(imported), "tracks": imported}


@app.post("/api/custom/bg")
async def api_upload_custom_bg(file: UploadFile = File(...)):
    ext = Path(file.filename).suffix.lower()
    if ext not in (".mp4", ".webm", ".jpg", ".jpeg", ".png", ".gif", ".webp"):
        raise HTTPException(status_code=400, detail="Поддерживаются mp4, webm, jpg, png, gif, webp")
    fname = f"bg_{uuid.uuid4().hex[:8]}{ext}"
    (BG_DIR / fname).write_bytes(await file.read())
    return {"ok": True, "kind": "video" if ext in (".mp4", ".webm") else "image", "url": f"/api/custom/bg/{fname}"}


@app.get("/api/custom/bg/{filename}")
async def api_serve_custom_bg(filename: str):
    p = (BG_DIR / Path(filename).name).resolve()
    if not p.exists() or p.parent != BG_DIR.resolve():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(p, media_type=mimetypes.guess_type(str(p))[0] or "application/octet-stream")


@app.get("/api/stats")
async def api_stats():
    with sqlite3.connect(DB_PATH) as conn:
        return {
            "total_liked": conn.execute("SELECT COUNT(*) FROM tracks WHERE is_liked = 1").fetchone()[0],
            "total_subs": conn.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0],
            "total_plays": conn.execute("SELECT COALESCE(SUM(plays), 0) FROM tracks").fetchone()[0],
            "top_tracks": [db_row_to_track(r) for r in conn.execute(f"{TRACK_SELECT} WHERE plays > 0 ORDER BY plays DESC LIMIT 8").fetchall()],
            "recent_tracks": [db_row_to_track(r) for r in conn.execute(f"{TRACK_SELECT} WHERE last_played_at > 0 ORDER BY last_played_at DESC LIMIT 8").fetchall()],
            "top_artists": [{"artist": r[0], "plays": r[1]} for r in conn.execute("SELECT artist, SUM(plays) as p FROM tracks WHERE plays > 0 GROUP BY artist ORDER BY p DESC LIMIT 5").fetchall()],
        }


# -------------------- НАДЁЖНЫЙ ЗАПУСК СЕРВЕРА (PYTHON + PYINSTALLER .EXE) --------------------

def pick_free_port(preferred: int = 8765) -> int:
    for port in (preferred, 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
        except OSError:
            continue
    return preferred


def run_server(port: int):
    try:
        config = uvicorn.Config(
            app=app,
            host="127.0.0.1",
            port=port,
            log_config=None,
            access_log=False,
            loop="asyncio",
            http="h11",
        )
        server = uvicorn.Server(config)
        server.install_signal_handlers = lambda: None
        asyncio.run(server.serve())
    except Exception:
        (APP_DIR / "error.log").write_text(traceback.format_exc(), encoding="utf-8")


def wait_for_server(port: int, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.15)
    return False


if __name__ == "__main__":
    init_db()
    active_port = pick_free_port(8765)
    t = threading.Thread(target=run_server, args=(active_port,), daemon=True)
    t.start()

    if not wait_for_server(active_port, timeout=12.0):
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(
                0,
                "Локальный сервер OmniSound не успел запуститься.\nПодробности записаны в файл error.log рядом с программой.",
                "OmniSound Ultra v1.0",
                0x10,
            )
        except Exception:
            pass
        sys.exit(1)

    url = f"http://127.0.0.1:{active_port}"
    if "--browser" in sys.argv:
        import webbrowser
        webbrowser.open(url)
        t.join()
    else:
        try:
            import webview
            webview.create_window(
                "OmniSound Ultra v1.0",
                url,
                width=1440,
                height=880,
                min_size=(1060, 700),
                background_color="#09090b",
            )
            try:
                webview.start(private_mode=False, storage_path=str(WEBVIEW_CACHE))
            except TypeError:
                webview.start()
        except Exception:
            import webbrowser
            webbrowser.open(url)
            t.join()