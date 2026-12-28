import os
import sys
import re
import time
import sqlite3
import shutil
import logging
import asyncio
import base64
import ipaddress
import tempfile
import urllib.request
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, urljoin
from html import unescape
from dataclasses import dataclass, field
from typing import Optional, Tuple

import yaml
import yt_dlp
from telethon import TelegramClient, events, Button
from telethon.tl.types import DocumentAttributeVideo

# =========================================
# Logging & Utilities Setup
# =========================================

logger = logging.getLogger(__name__)

def setup_logging(level: str = "INFO", log_file: str = "bot.log"):
    """Configure logging for the application."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(
        level=numeric_level,
        format="%(asctime)s | %(name)-18s | %(levelname)-7s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )

DEFAULT_ALLOWED_DOMAINS = [
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "dailymotion.com", "dai.ly", "bilibili.com", "b23.tv",
    "vimeo.com", "hotstar.com", "jiohotstar.com",
    "instagram.com", "drive.google.com", "docs.google.com",
    "gofile.io", "telegram.me", "t.me",
]

def is_valid_url(url: str, allowed_domains: list[str] = None) -> bool:
    """Accept public HTTP(S) links; yt-dlp determines whether the site is supported."""
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        host = parsed.hostname.lower().rstrip(".")
        if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
            return False
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                return False
        except ValueError:
            pass
        return True
    except Exception:
        return False

def extract_urls(text: str) -> list[str]:
    """Extract all URLs from a text string."""
    url_pattern = re.compile(
        r'https?://[^\s<>"\']+',
        re.IGNORECASE,
    )
    return url_pattern.findall(text)

def format_size(size_bytes: int) -> str:
    """Convert bytes to a human-readable string."""
    if size_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    i = 0
    size = float(size_bytes)
    while size >= 1024 and i < len(units) - 1:
        size /= 1024
        i += 1
    return f"{size:.2f} {units[i]}"

def format_duration(seconds: int) -> str:
    """Convert seconds to HH:MM:SS or MM:SS."""
    if seconds <= 0:
        return "00:00"
    hours, remainder = divmod(int(seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"

def get_source_tag(url: str) -> str:
    """Return a source-specific release tag so YouTube is never mislabeled JH."""
    host = (urlparse(url or "").hostname or "").lower().removeprefix("www.")
    if host.endswith("sonyliv.com"):
        return "SONYLIV"
    if host.endswith(("hotstar.com", "jiohotstar.com")):
        return "JH"
    if host.endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")):
        return "YOUTUBE"
    if host.endswith(("instagram.com", "instagr.am")):
        return "INSTAGRAM"
    if host.endswith(("drive.google.com", "docs.google.com")):
        return "GDRIVE"
    if host.endswith("gofile.io"):
        return "GOFILE"
    if host.endswith(("t.me", "telegram.me")):
        return "TELEGRAM"
    if host.endswith(("dailymotion.com", "dai.ly")):
        return "DAILYMOTION"
    if host.endswith(("bilibili.com", "b23.tv")):
        return "BILIBILI"
    if host.endswith("vimeo.com"):
        return "VIMEO"
    if ".m3u8" in (url or "").lower():
        return "HLS"
    return re.sub(r"[^A-Z0-9]+", "", host.split(".")[0].upper())[:18] or "WEB"


def parse_episode_details(title: str):
    """Best-effort SxxExx / season-episode parser from a media title."""
    raw = (title or "Video").strip()
    patterns = [
        r"(?i)(?:^|[ ._\-])S(\d{1,2})[ ._\-]*E(\d{1,3})(?:[ ._\-]+(.*))?$",
        r"(?i)(?:^|[ ._\-])Season[ ._\-]*(\d{1,2})[ ._\-]+Episode[ ._\-]*(\d{1,3})(?:[ ._\-]+(.*))?$",
        r"(?i)(?:^|[ ._\-])(\d{1,2})x(\d{1,3})(?:[ ._\-]+(.*))?$",
    ]
    season = episode = None
    ep_title = raw
    for pat in patterns:
        m = re.search(pat, raw)
        if m:
            season, episode = int(m.group(1)), int(m.group(2))
            ep_title = (m.group(3) or "Episode").strip(" ._-:") or "Episode"
            break
    if season is None:
        m = re.search(r"(?i)(?:season|s)[ ._-]*(\d{1,2})", raw)
        season = int(m.group(1)) if m else 1
    if episode is None:
        m = re.search(r"(?i)(?:episode|ep|e)[ ._-]*(\d{1,3})", raw)
        episode = int(m.group(1)) if m else 1
    # Derive a series name by removing season/episode markers and trailing episode title.
    series = re.sub(r"(?i)[ ._-]*(?:S\d{1,2}[ ._-]*E\d{1,3}|Season[ ._-]*\d{1,2}[ ._-]+Episode[ ._-]*\d{1,3}|\d{1,2}x\d{1,3}).*$", "", raw).strip(" ._-")
    if not series:
        series = raw
    return series or "Unknown Serial", season, episode, ep_title


def normalize_media_title(title: str, url: str = "", metadata: dict = None) -> str:
    """Preserve series, real season/episode numbers, and the full episode title."""
    metadata = metadata or {}
    raw_title = str(title or metadata.get("title") or "Video").strip()
    series = (metadata.get("series") or metadata.get("series_title") or
              metadata.get("show") or metadata.get("show_name"))
    season = metadata.get("season_number") or metadata.get("season")
    episode = metadata.get("episode_number") or metadata.get("episode_num")

    # yt-dlp extractors use different keys for the human-readable episode name.
    # Prefer a dedicated title field, then a non-numeric `episode` value.
    episode_title = (
        metadata.get("episode_title") or metadata.get("episode_name") or
        metadata.get("episode") or metadata.get("track") or
        metadata.get("alt_title")
    )
    if isinstance(episode_title, (int, float)) or str(episode_title or "").strip().isdigit():
        episode_title = None
    if episode_title:
        episode_title = str(episode_title).strip()

    parsed_series, parsed_season, parsed_episode, parsed_title = parse_episode_details(raw_title)
    has_title_marker = bool(re.search(
        r"(?i)(?:\bS\d{1,2}\s*E\d{1,3}\b|\bSeason\s*\d+\s+Episode\s*\d+\b|\b\d{1,2}x\d{1,3}\b)",
        raw_title,
    ))
    explicit_numbers = bool(season and episode) or has_title_marker

    # SonyLIV promo/movie pages have no episode number. Never invent S01E01.
    if get_source_tag(url) == "SONYLIV" and not explicit_numbers:
        return raw_title
    # Ordinary YouTube uploads are standalone videos unless episode metadata exists.
    if get_source_tag(url) == "YOUTUBE" and not explicit_numbers:
        return raw_title

    if not season:
        season = parsed_season
    if not episode:
        episode = parsed_episode
    if not series:
        series = parsed_series
    if not episode_title or episode_title == raw_title:
        # The suffix after SxxExx is the best source when it exists in the title.
        episode_title = parsed_title if parsed_title and parsed_title != "Episode" else None
    if not episode_title or re.fullmatch(r"(?i)episode[ ._-]*\d+", str(episode_title).strip()):
        # SonyLIV episode URLs commonly end with /the-final-truth-1090532345.
        # Use that human-readable slug instead of the generic "Episode 54" label.
        if get_source_tag(url) == "SONYLIV":
            path_parts = [part for part in urlparse(url).path.split("/") if part]
            slug = path_parts[-1] if path_parts else ""
            slug = re.sub(r"-?\d{6,}$", "", slug).strip("-._ ")
            slug_title = re.sub(r"[-_.]+", " ", slug).strip()
            if slug_title and not re.fullmatch(r"(?i)(episode|promo|watch)", slug_title):
                episode_title = slug_title.title()
        if not episode_title or re.fullmatch(r"(?i)episode[ ._-]*\d+", str(episode_title).strip()):
            episode_title = f"Episode {episode or parsed_episode}"

    try:
        season = max(1, int(season or 1))
    except (TypeError, ValueError):
        season = 1
    try:
        episode = max(1, int(episode or 1))
    except (TypeError, ValueError):
        episode = 1
    return f"{series} S{season:02d}E{episode:02d} {episode_title}".strip()


def generate_stylish_filename(title: str, resolution: str, extension: str = "mp4", url: str = "") -> str:
    """Build a release-style filename while preserving real SonyLIV episode/promo titles."""
    def clean(value):
        value = re.sub(r"[\s\-_.,():'\[\]]+", ".", str(value or "Unknown"))
        return re.sub(r"[^A-Za-z0-9.]+", ".", value).strip(".") or "Unknown"

    res = str(resolution or "best")
    if res == "best":
        res = "1080p"
    if res == "audio":
        res = "AUDIO"
    source = get_source_tag(url)
    codec = "AAC" if res == "AUDIO" else "AAC2.0.H.264"
    ext = (extension or "mp4").lstrip(".")

    # Use one consistent filename pattern for every supported website:
    # Title.Resolution.Website.WEB-DL.Codec-Shitij.extension
    # Keep the extractor's actual title intact, including episode markers or Promo.
    source_labels = {
        "SONYLIV": "Sonyliv",
        "GILLITV": "GilliTV",
        "JH": "JioHotstar",
        "YOUTUBE": "YouTube",
        "INSTAGRAM": "Instagram",
        "GDRIVE": "GDrive",
        "GOFILE": "Gofile",
        "TELEGRAM": "Telegram",
        "DAILYMOTION": "Dailymotion",
        "BILIBILI": "Bilibili",
        "VIMEO": "Vimeo",
        "HLS": "HLS",
        "WEB": "WEB",
    }
    source_label = source_labels.get(source, source.title())
    return f"{clean(title)}.{clean(res)}.{source_label}.WEB-DL.{codec}-Shitij.{ext}"


def build_recording_filename(title: str, started_at: datetime, duration_seconds: int, extension: str = "mp4") -> str:
    """Create the date/time-stamped release name used for recorded channel files."""
    try:
        local_start = started_at.astimezone(ZoneInfo("Asia/Kathmandu"))
    except Exception:
        local_start = started_at
    local_end = local_start + timedelta(seconds=max(1, int(duration_seconds or 1)))
    clean_title = re.sub(r"[\s\-_,():'\[\]]+", ".", str(title or "Recording"))
    clean_title = re.sub(r"[^A-Za-z0-9.]+", ".", clean_title).strip(".") or "Recording"
    date_part = local_start.strftime("%d-%m-%Y")
    time_part = f"{local_start:%H.%M}-{local_end:%H.%M}"
    ext = (extension or "mp4").lstrip(".")
    return f"{clean_title}.[{date_part}].[{time_part}].1080p.IPTV.WEB-DL.AAC.2.0.H264-Shitij.{ext}"


def build_stylish_caption(filename: str) -> str:
    return f"`{filename}`"


def build_full_caption(title: str, quality: str, size: int, elapsed: float, url: str) -> str:
    """Build one consistent upload caption for every supported website."""
    source = get_source_tag(url)
    raw_title = (title or "Video").strip()

    # SonyLIV titles commonly include an SxxExx marker followed by the episode title.
    # Extract it so the upload caption can show the series and episode title separately.
    episode_patterns = [
        r"(?i)^(.*?)\s+S(\d{1,2})\s*E(\d{1,3})(?:[ ._-]+(.*))?$",
        r"(?i)^(.*?)\s+Season\s*(\d{1,2})\s+Episode\s*(\d{1,3})(?:[ ._-]+(.*))?$",
        r"(?i)^(.*?)\s+(\d{1,2})x(\d{1,3})(?:[ ._-]+(.*))?$",
    ]

    match = None
    if source == "SONYLIV":
        for pattern in episode_patterns:
            match = re.search(pattern, raw_title)
            if match:
                break

    if match:
        series_name = match.group(1).strip(" ._-") or raw_title
        season = int(match.group(2))
        episode = int(match.group(3))
        episode_title = (match.group(4) or f"Episode {episode}").replace(".", " ").strip(" ._-")
        if not episode_title:
            episode_title = f"Episode {episode}"
    elif source == "SONYLIV" and re.search(r"(?i)\bpromo\b", raw_title):
        series_name = re.sub(r"(?i)[ ._-]*promo.*$", "", raw_title).strip(" ._-") or raw_title
        episode_title = "Promo"
        season = "N/A"
        episode = "N/A"
    else:
        series_name, season, episode, episode_title = parse_episode_details(raw_title)

    return (f"🎬 **Serial Name:** {series_name}\n"
            f"📺 **Episode Title:** {episode_title}\n"
            f"📊 **Quality:** {quality}\n"
            f"📦 **Size:** {format_size(size)}\n"
            f"📚 **Season:** {season}\n"
            f"🎞 **Episode:** {episode}\n"
            f"🌐 **Website:** {source}\n"
            f"⏱ **Time Taken:** {format_duration(int(elapsed))}")


def ensure_dir(path: str):
    """Create directory if it doesn't exist."""
    os.makedirs(path, exist_ok=True)

def strip_ansi(text: str) -> str:
    """Strip ANSI color/escape codes from text."""
    ansi_escape = re.compile(r'\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])')
    return ansi_escape.sub('', text)

def extract_page_thumbnail_url(page_url: str) -> str:
    """Get the Open Graph/Twitter preview image shown when the page link is shared."""
    if not page_url:
        return ""
    try:
        import urllib.request
        request = urllib.request.Request(
            page_url,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"},
        )
        with urllib.request.urlopen(request, timeout=12) as response:
            html_text = response.read(2 * 1024 * 1024).decode("utf-8", errors="replace")
        tags = re.findall(r"<meta\b[^>]*>", html_text, flags=re.IGNORECASE)
        wanted = {"og:image", "og:image:url", "twitter:image", "twitter:image:src"}
        for tag in tags:
            key_match = re.search(r"(?:property|name)\s*=\s*['\"]([^'\"]+)['\"]", tag, re.IGNORECASE)
            value_match = re.search(r"content\s*=\s*['\"]([^'\"]+)['\"]", tag, re.IGNORECASE)
            if key_match and value_match and key_match.group(1).lower() in wanted:
                image_url = unescape(value_match.group(1).strip())
                if image_url.startswith("//"):
                    image_url = "https:" + image_url
                return urljoin(page_url, image_url)
    except Exception as exc:
        logger.debug("Page preview thumbnail extraction failed for %s: %s", page_url, exc)
    return ""


async def download_thumbnail(url: str, output_dir: str, video_id: str) -> Optional[str]:
    """Download video thumbnail, bypass blocks, and convert WebP/PNG directly to clean Telegram-compatible JPEG."""
    if not url:
        return None
    try:
        import urllib.request
        ensure_dir(output_dir)
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }
        req = urllib.request.Request(url, headers=headers)
        
        def _fetch_and_convert():
            try:
                with urllib.request.urlopen(req, timeout=10) as response:
                    img_data = response.read()
                    temp_raw_path = os.path.join(output_dir, f"raw_{video_id}")
                    with open(temp_raw_path, "wb") as f:
                        f.write(img_data)
                    
                    final_jpg_path = os.path.join(output_dir, f"thumb_{video_id}.jpg")
                    
                    # Telegram custom video thumbnails must be JPEG, no larger
                    # than 320x320 and preferably below 200 KB. Keep the same
                    # source artwork used for the preview photo, without cropping.
                    try:
                        from PIL import Image, ImageOps
                        with Image.open(temp_raw_path) as source_img:
                            img = ImageOps.exif_transpose(source_img).convert("RGB")
                            img.thumbnail((320, 320), getattr(Image, "Resampling", Image).LANCZOS)
                            # Reduce JPEG quality progressively to stay under Telegram's limit.
                            saved = False
                            for quality in (88, 82, 76, 70, 64, 58, 52, 45):
                                img.save(final_jpg_path, "JPEG", quality=quality, optimize=True)
                                if os.path.getsize(final_jpg_path) <= 190 * 1024:
                                    saved = True
                                    break
                            if not saved:
                                # Very detailed artwork: scale down further rather than
                                # passing an invalid oversized thumbnail to Telegram.
                                img.thumbnail((240, 240), getattr(Image, "Resampling", Image).LANCZOS)
                                img.save(final_jpg_path, "JPEG", quality=45, optimize=True)
                        try:
                            os.remove(temp_raw_path)
                        except Exception:
                            pass
                        if os.path.isfile(final_jpg_path) and os.path.getsize(final_jpg_path) <= 200 * 1024:
                            return final_jpg_path
                        cleanup_file(final_jpg_path)
                        return None
                    except Exception as pil_err:
                        logger.warning(f"PIL conversion failed; thumbnail unavailable: {pil_err}. Install Pillow.")
                        try:
                            os.remove(temp_raw_path)
                        except Exception:
                            pass
                        return None
            except Exception as e:
                logger.error(f"Thumbnail download extraction failed: {e}")
                return None
                
        return await asyncio.to_thread(_fetch_and_convert)
    except Exception as e:
        logger.error(f"Thumbnail thread spawn failed: {e}")
        return None


async def make_video_thumbnail(video_path: str, output_dir: str, tag: str) -> Optional[str]:
    """Create a real JPEG frame from the downloaded video if the source thumbnail is missing."""
    if not video_path or not os.path.isfile(video_path) or not shutil.which("ffmpeg"):
        return None
    safe_tag = re.sub(r"[^A-Za-z0-9_-]", "_", str(tag))[:60]
    output_path = os.path.join(output_dir, f"thumb_frame_{safe_tag}.jpg")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-y", "-ss", "1", "-i", video_path, "-frames:v", "1",
            "-q:v", "3", output_path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.communicate()
        return output_path if proc.returncode == 0 and os.path.isfile(output_path) and os.path.getsize(output_path) > 0 else None
    except Exception as exc:
        logger.warning("Could not generate fallback video thumbnail: %s", exc)
        return None


class ProgressTracker:
    """Track progress and throttle Telegram UI updates."""

    def __init__(self, callback, total: int = 0, throttle: float = 2.0):
        self.callback = callback
        self.total = total
        self.throttle = throttle
        self._last_update = 0
        self._last_percent = -1

    async def update(self, current: int, total: int = None):
        if total:
            self.total = total
        now = time.time()
        percent = int((current / self.total) * 100) if self.total else 0

        # Update every N seconds or when progress completes
        if (now - self._last_update >= self.throttle) or percent >= 100:
            if percent != self._last_percent:
                self._last_update = now
                self._last_percent = percent
                await self.callback(current, self.total, percent)


# =========================================
# SQLite Database Handler
# =========================================

class Database:
    """Lightweight SQLite database for configuration settings, logs, and downloads."""

    def __init__(self, db_path: str = "bot_data.db"):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    url TEXT NOT NULL,
                    title TEXT,
                    quality TEXT,
                    file_size INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    completed_at TEXT
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_seen TEXT NOT NULL,
                    download_count INTEGER DEFAULT 0,
                    is_banned INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    caption_style TEXT DEFAULT 'stylish',
                    format_preference TEXT DEFAULT 'mp4',
                    audio_language TEXT DEFAULT 'auto'
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS paid_users (
                    user_id INTEGER PRIMARY KEY,
                    expires_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_usage (
                    user_id INTEGER NOT NULL,
                    usage_date TEXT NOT NULL,
                    task_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (user_id, usage_date)
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS saved_playlists (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    added_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS playlist_channels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    stream_url TEXT NOT NULL,
                    headers TEXT DEFAULT '',
                    group_title TEXT DEFAULT '',
                    FOREIGN KEY(playlist_id) REFERENCES saved_playlists(id),
                    UNIQUE(playlist_id, name, stream_url)
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_playlist_channels_name ON playlist_channels(name)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS scheduled_cleanup (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    local_path TEXT NOT NULL,
                    remote_path TEXT,
                    expires_at REAL NOT NULL
                )
            """)
            conn.commit()
        logger.info("Database initialized successfully.")

    def add_user(self, user_id: int, username: str = None):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """INSERT OR IGNORE INTO users (user_id, username, first_seen)
                   VALUES (?, ?, ?)""",
                (user_id, username, datetime_now_iso()),
            )
            conn.commit()

    def is_banned(self, user_id: int) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT is_banned FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return bool(row and row[0])

    def ban_user(self, user_id: int, ban: bool = True):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "UPDATE users SET is_banned = ? WHERE user_id = ?",
                (int(ban), user_id),
            )
            conn.commit()

    def add_paid(self, user_id: int, days: int):
        expires = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("INSERT OR REPLACE INTO paid_users(user_id, expires_at) VALUES (?, ?)", (user_id, expires))
            conn.commit()
        return expires

    def is_paid(self, user_id: int) -> bool:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT expires_at FROM paid_users WHERE user_id=?", (user_id,)).fetchone()
            if not row:
                return False
            try:
                expires = datetime.fromisoformat(row[0])
                if expires > datetime.now(timezone.utc):
                    return True
            except ValueError:
                pass
            conn.execute("DELETE FROM paid_users WHERE user_id=?", (user_id,))
            conn.commit()
            return False

    def reserve_daily_tasks(self, user_id: int, count: int, limit: int = 2) -> tuple[bool, int]:
        today = datetime.now(timezone.utc).date().isoformat()
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT task_count FROM daily_usage WHERE user_id=? AND usage_date=?", (user_id, today)).fetchone()
            used = int(row[0]) if row else 0
            if used + count > limit:
                return False, max(0, limit - used)
            conn.execute("INSERT INTO daily_usage(user_id, usage_date, task_count) VALUES(?,?,?) ON CONFLICT(user_id, usage_date) DO UPDATE SET task_count=task_count+excluded.task_count", (user_id, today, count))
            conn.commit()
            return True, max(0, limit - used - count)

    def save_playlist(self, title: str, url: str, added_by: int) -> int:
        """Save a playlist and return its stable numeric database ID."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO saved_playlists(title, url, added_by, created_at) VALUES(?,?,?,?) "
                "ON CONFLICT(url) DO UPDATE SET title=excluded.title, added_by=excluded.added_by",
                (title, url, int(added_by), datetime_now_iso()),
            )
            row = conn.execute("SELECT id FROM saved_playlists WHERE url=?", (url,)).fetchone()
            conn.commit()
            return int(row[0])

    def search_playlists(self, query: str, limit: int = 30):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT id, title, url, created_at FROM saved_playlists "
                "WHERE title LIKE ? ORDER BY title COLLATE NOCASE LIMIT ?",
                (f"%{query}%", int(limit)),
            ).fetchall()

    def get_playlist_by_id(self, playlist_id: int):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT id, title, url, created_at FROM saved_playlists WHERE id=?",
                (int(playlist_id),),
            ).fetchone()

    def list_saved_playlists(self, limit: int = 50):
        """Return saved playlists, newest first, for broad/fallback searches."""
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT id, title, url, created_at FROM saved_playlists "
                "ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()

    def replace_playlist_channels(self, playlist_id: int, channels: list[tuple]):
        """Replace the imported channel index for one saved M3U playlist."""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM playlist_channels WHERE playlist_id=?", (int(playlist_id),))
            conn.executemany(
                "INSERT OR IGNORE INTO playlist_channels(playlist_id,name,stream_url,headers,group_title) VALUES(?,?,?,?,?)",
                [(int(playlist_id), name, url, headers, group) for name, url, headers, group in channels],
            )
            conn.commit()
            return conn.execute("SELECT COUNT(*) FROM playlist_channels WHERE playlist_id=?", (int(playlist_id),)).fetchone()[0]

    def search_channels(self, query: str, limit: int = 100):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT c.id,c.name,c.stream_url,c.group_title,p.title "
                "FROM playlist_channels c JOIN saved_playlists p ON p.id=c.playlist_id "
                "WHERE c.name LIKE ? OR c.group_title LIKE ? "
                "ORDER BY c.name COLLATE NOCASE LIMIT ?",
                (f"%{query}%", f"%{query}%", int(limit)),
            ).fetchall()

    def get_channel_by_id(self, channel_id: int):
        with sqlite3.connect(self.db_path) as conn:
            return conn.execute(
                "SELECT c.id,c.name,c.stream_url,c.headers,c.group_title,p.title "
                "FROM playlist_channels c JOIN saved_playlists p ON p.id=c.playlist_id WHERE c.id=?",
                (int(channel_id),),
            ).fetchone()

    def count_channels(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM playlist_channels").fetchone()[0])

    def all_user_ids(self) -> list[int]:
        with sqlite3.connect(self.db_path) as conn:
            return [int(row[0]) for row in conn.execute("SELECT user_id FROM users").fetchall()]

    def get_user_settings(self, user_id: int) -> dict:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT caption_style, format_preference, audio_language FROM user_settings WHERE user_id = ?", 
                (user_id,)
            ).fetchone()
            if not row:
                conn.execute(
                    "INSERT INTO user_settings (user_id) VALUES (?)",
                    (user_id,)
                )
                conn.commit()
                return {"caption_style": "stylish", "format_preference": "mp4", "audio_language": "auto"}
            return {
                "caption_style": row[0],
                "format_preference": row[1],
                "audio_language": row[2]
            }

    def update_user_settings(self, user_id: int, field: str, value: str):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO user_settings (user_id) VALUES (?)",
                (user_id,)
            )
            conn.execute(
                f"UPDATE user_settings SET {field} = ? WHERE user_id = ?",
                (value, user_id)
            )
            conn.commit()

    def log_download(
        self, user_id: int, username: str, url: str, title: str = None,
        quality: str = None,
    ) -> int:
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                """INSERT INTO downloads
                   (user_id, username, url, title, quality, status, created_at)
                   VALUES (?, ?, ?, ?, ?, 'downloading', ?)""",
                (user_id, username, url, title, quality, datetime_now_iso()),
            )
            conn.commit()
            return cursor.lastrowid

    def update_download(self, download_id: int, status: str, file_size: int = 0):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """UPDATE downloads
                   SET status = ?, file_size = ?, completed_at = ?
                   WHERE id = ?""",
                (status, file_size, datetime_now_iso(), download_id),
            )
            if status == "completed":
                row = conn.execute(
                    "SELECT user_id FROM downloads WHERE id = ?", (download_id,)
                ).fetchone()
                if row:
                    conn.execute(
                        """UPDATE users SET download_count = download_count + 1
                           WHERE user_id = ?""",
                        (row[0],),
                    )
            conn.commit()

    def get_stats(self) -> dict:
        with sqlite3.connect(self.db_path) as conn:
            total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            total_downloads = conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
            completed = conn.execute(
                "SELECT COUNT(*) FROM downloads WHERE status = 'completed'"
            ).fetchone()[0]
            total_size = conn.execute(
                "SELECT COALESCE(SUM(file_size), 0) FROM downloads WHERE status = 'completed'"
            ).fetchone()[0]
            return {
                "total_users": total_users,
                "total_downloads": total_downloads,
                "completed_downloads": completed,
                "total_data_served": total_size,
            }

def datetime_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


# =========================================
# yt-dlp Video Downloader Engine
# =========================================

@dataclass
class VideoInfo:
    """Video Metadata container."""
    title: str = "Unknown"
    duration: int = 0
    thumbnail: str = ""
    url: str = ""
    formats: list = field(default_factory=list)
    audio_formats: list = field(default_factory=list)
    description: str = ""
    webpage_url: str = ""
    video_id: str = ""
    width: int = 1920
    height: int = 1080

@dataclass
class DownloadResult:
    """Downloader status and result fields."""
    success: bool
    file_path: str = ""
    file_size: int = 0
    title: str = ""
    error: str = ""

def parse_telegram_message_url(url: str):
    """Parse t.me/<channel>/<message> and t.me/c/<id>/<message> URLs."""
    try:
        parsed = urlparse(url)
        if (parsed.hostname or "").lower() not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me"}:
            return None
        parts = [x for x in parsed.path.split("/") if x]
        if parts and parts[0] == "s":
            parts = parts[1:]
        if len(parts) >= 3 and parts[0] == "c":
            return int("-100" + parts[1]), int(parts[2])
        if len(parts) >= 2 and parts[1].isdigit():
            return parts[0], int(parts[1])
        return None
    except Exception:
        return None


class VideoDownloader:
    """Asynchronous wrapper wrapping yt-dlp video acquisition with Anti-Block Headers."""

    def __init__(self, output_dir: str = "./downloads", default_quality: str = "best", proxy: str = None, cookiefile: str = None, hotstar_cookiefile: str = None, impersonate: str = None, cookies_dir: str = None):
        self.output_dir = os.path.abspath(output_dir)
        self.default_quality = default_quality
        self.proxy = proxy if proxy and proxy.strip() else None
        self.cookiefile = cookiefile if cookiefile and cookiefile.strip() else None
        self.hotstar_cookiefile = hotstar_cookiefile if hotstar_cookiefile and hotstar_cookiefile.strip() else None
        self.cookies_dir = os.path.abspath(cookies_dir) if cookies_dir else os.path.dirname(os.path.abspath(__file__))
        self.impersonate = impersonate if impersonate and impersonate.strip() else None
        ensure_dir(self.output_dir)
        self.telegram_client = None

    def _get_base_opts(self, url: str = None) -> dict:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "geo_bypass": True,
            "socket_timeout": 30,
            "retries": 8,
            "fragment_retries": 8,
            "extractor_retries": 5,
            "file_access_retries": 3,
            "ignoreerrors": False,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
            }
        }
        if self.proxy:
            opts["proxy"] = self.proxy

        # The admin /addcookies upload is saved as the shared cookies.txt file.
        # Prefer that freshly uploaded file for every supported site so a stale
        # youtube_cookies.txt/vimeo_cookies.txt cannot silently override it.
        # Platform-specific files remain fallbacks when no shared upload exists.
        host = (urlparse(url).hostname or "").lower() if url else ""
        cookie_names = ["cookies.txt"]
        if "dailymotion." in host:
            cookie_names.append("dailymotion_cookies.txt")
        elif "vimeo.com" in host:
            cookie_names.append("vimeo_cookies.txt")
        elif host.endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")):
            cookie_names.append("youtube_cookies.txt")
        elif host.endswith(("hotstar.com", "jiohotstar.com")):
            if self.hotstar_cookiefile:
                cookie_names.append(os.path.basename(self.hotstar_cookiefile))
            cookie_names.extend(["hotstar_cookies.txt", "hotstar.cookies.txt"])
        if self.cookiefile:
            cookie_names.append(os.path.basename(self.cookiefile))
        # Keep order while removing duplicate names.
        cookie_names = list(dict.fromkeys(cookie_names))

        search_dirs = list(dict.fromkeys([
            self.cookies_dir,
            os.path.join(self.cookies_dir, "cookies"),
            os.path.dirname(os.path.abspath(__file__)),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploader"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), ".jota", "uploader"),
            "/storage/emulated/0/.jota/uploader",
        ]))
        selected_cookie = None
        for folder in search_dirs:
            if not os.path.isdir(folder):
                continue
            try:
                existing = {name.lower(): os.path.join(folder, name) for name in os.listdir(folder)}
            except OSError:
                continue
            for wanted in cookie_names:
                candidate = existing.get(wanted.lower())
                if candidate and os.path.isfile(candidate):
                    selected_cookie = candidate
                    break
            if selected_cookie:
                break

        # Environment paths are a fallback only. Do not override the shared
        # cookies.txt uploaded through /addcookies with an older environment file.
        env_cookie = (os.getenv("YOUTUBE_COOKIEFILE") if host.endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")) else None)
        env_cookie = env_cookie or os.getenv("YTDLP_COOKIEFILE")
        if not selected_cookie and env_cookie and os.path.isfile(os.path.expanduser(env_cookie)):
            selected_cookie = os.path.abspath(os.path.expanduser(env_cookie))
        if selected_cookie:
            opts["cookiefile"] = selected_cookie
            logger.info("Using cookies file: %s", selected_cookie)
        elif self.cookiefile and os.path.isfile(self.cookiefile):
            opts["cookiefile"] = os.path.abspath(self.cookiefile)
        else:
            logger.info("No matching cookie file found for host %s; continuing without cookies.", host)

        # Optional browser impersonation; requires yt-dlp's curl-cffi support.
        if self.impersonate:
            opts["impersonate"] = self.impersonate
        is_hotstar = host.endswith(("hotstar.com", "jiohotstar.com"))
        if is_hotstar:
            opts["http_headers"].update({
                "Referer": "https://www.hotstar.com/",
                "Origin": "https://www.hotstar.com",
            })
        return opts

    async def get_info(self, url: str) -> Tuple[Optional[VideoInfo], Optional[str]]:
        """Fetch metadata, returning a tuple of (VideoInfo, OptionalErrorString)."""
        tg_link = parse_telegram_message_url(url)
        if tg_link:
            if not self.telegram_client:
                return None, "Telegram client is not initialized."
            try:
                entity, message_id = tg_link
                message = await self.telegram_client.get_messages(entity, ids=message_id)
                if not message or not message.media:
                    return None, "Telegram post not found, or bot cannot access the post."
                doc = getattr(message, "document", None)
                mime = getattr(doc, "mime_type", "") or ""
                if not (mime.startswith("video/") or getattr(message, "video", None)):
                    return None, "Telegram post does not contain a video."
                title_lines = (getattr(message, "message", None) or "").strip().splitlines()
                title = title_lines[0][:120] if title_lines else f"Telegram_{message_id}"
                duration = 0
                for attr in getattr(doc, "attributes", []) or []:
                    if getattr(attr, "duration", None):
                        duration = int(attr.duration)
                return VideoInfo(
                    title=title, duration=duration, url=url,
                    formats=[{"format_id":"telegram", "label":"Original", "height":720,
                              "ext":"mp4", "filesize":0, "bitrate":"N/A",
                              "vcodec":"original", "acodec":"original"}],
                    description="Telegram video post", webpage_url=url, video_id=f"tg_{message_id}"
                ), None
            except Exception as e:
                logger.exception("Telegram link metadata fetch failed")
                return None, f"Telegram link error: {e}"
        opts = self._get_base_opts(url)
        opts["skip_download"] = True

        def _extract():
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=False)
                    if info is None:
                        return None, "Extraction returned empty content info."

                    formats = []
                    audio_formats = []
                    for f in info.get("formats", []):
                        height = f.get("height")
                        if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none"):
                            abr = f.get("abr") or f.get("tbr") or 0
                            audio_formats.append({
                                "format_id": str(f.get("format_id", "")),
                                "label": str(f.get("language") or f.get("format_note") or "Audio"),
                                "abr": int(abr) if abr else 0,
                                "ext": f.get("ext", "m4a"),
                                "filesize": f.get("filesize") or f.get("filesize_approx", 0),
                            })
                        if height and f.get("vcodec") != "none":
                            label = f"{height}p"
                            
                            # Parse bitrates
                            vbr = f.get("vbr") or 0
                            abr = f.get("abr") or 0
                            tbr = f.get("tbr") or (vbr + abr) if (vbr or abr) else 0
                            bitrate_str = f"~{int(tbr)}kbps" if tbr else "N/A"

                            formats.append({
                                "format_id": f["format_id"],
                                "label": label,
                                "height": height,
                                "ext": f.get("ext", "mp4"),
                                "filesize": f.get("filesize") or f.get("filesize_approx", 0),
                                "bitrate": bitrate_str,
                                "vcodec": f.get("vcodec", "unknown"),
                                "acodec": f.get("acodec", "unknown")
                            })

                    # Deduplicate resolution labels, keeping highest size/quality format
                    seen = {}
                    for fmt in sorted(formats, key=lambda x: x.get("filesize", 0), reverse=True):
                        if fmt["height"] not in seen:
                            seen[fmt["height"]] = fmt
                    unique_formats = sorted(seen.values(), key=lambda x: x["height"], reverse=True)
                    audio_seen = {}
                    for audio in sorted(audio_formats, key=lambda x: (x["abr"], x["filesize"]), reverse=True):
                        audio_seen.setdefault((audio["label"], audio["ext"]), audio)
                    unique_audio_formats = list(audio_seen.values())[:8]

                    normalized_title = normalize_media_title(
                        info.get("title", "Unknown"), url=url, metadata=info
                    )
                    # Prefer the page's own shared-link artwork over a generic extractor frame.
                    page_thumbnail = extract_page_thumbnail_url(url)
                    v_info = VideoInfo(
                        title=normalized_title,
                        duration=info.get("duration", 0),
                        thumbnail=page_thumbnail or info.get("thumbnail", ""),
                        url=url,
                        formats=unique_formats,
                        audio_formats=unique_audio_formats,
                        description=info.get("description", "")[:300],
                        webpage_url=info.get("webpage_url", url),
                        video_id=str(info.get("id", f"vid_{int(time.time())}")),
                        width=int(info.get("width") or 1920),
                        height=int(info.get("height") or 1080)
                    )
                    return v_info, None
            except Exception as e:
                logger.error(f"Metadata acquisition failure for {url}: {e}")
                return None, str(e)

        return await asyncio.to_thread(_extract)

    async def download(
        self,
        url: str,
        quality: str = "best",
        format_id: str = None,
        audio_format_id: str = None,
        preferred_lang: str = "auto",
        progress_hook=None,
        record_duration: int = None,
        record_audio_all: bool = False,
    ) -> DownloadResult:
        """Download remote video via yt-dlp or an accessible Telegram post."""
        tg_link = parse_telegram_message_url(url)
        if tg_link:
            try:
                if not self.telegram_client:
                    return DownloadResult(success=False, error="Telegram client is not initialized.")
                entity, message_id = tg_link
                message = await self.telegram_client.get_messages(entity, ids=message_id)
                if not message or not message.media:
                    return DownloadResult(success=False, error="Telegram post is unavailable or has no media.")
                file_path = await self.telegram_client.download_media(
                    message, file=os.path.join(self.output_dir, f"telegram_{message_id}")
                )
                if not file_path or not os.path.isfile(file_path):
                    return DownloadResult(success=False, error="Telegram media download failed.")
                return DownloadResult(success=True, file_path=file_path,
                                      file_size=os.path.getsize(file_path), title=f"Telegram_{message_id}")
            except Exception as e:
                logger.exception("Telegram media download failed")
                return DownloadResult(success=False, error=str(e))

        def _download():
            try:
                opts = self._get_base_opts(url)
                ffmpeg_available = shutil.which("ffmpeg") is not None
                if record_duration is not None:
                    if not ffmpeg_available:
                        return DownloadResult(success=False, error="FFmpeg is required for duration-limited recording. Install FFmpeg first.")
                    if record_duration < 1 or record_duration > 86400:
                        return DownloadResult(success=False, error="Recording duration must be between 1 second and 24 hours.")
                    # Capture only the requested opening segment of an accessible, authorized VOD.
                    opts["download_ranges"] = lambda info, ydl: [{"start_time": 0, "end_time": record_duration}]
                    opts["force_keyframes_at_cuts"] = True

                # Format selection logic with Multi-Language Audio support
                audio_selector = ""
                if preferred_lang and preferred_lang != "auto":
                    audio_selector = f"[language={preferred_lang}]"

                if quality == "audio":
                    opts["format"] = "bestaudio/best"
                    if ffmpeg_available:
                        opts["postprocessors"] = [{
                            "key": "FFmpegExtractAudio",
                            "preferredcodec": "mp3",
                            "preferredquality": "192",
                        }]
                elif format_id:
                    if ffmpeg_available:
                        if audio_format_id == "all":
                            opts["format"] = f"{format_id}+all[acodec!=none]/{format_id}+bestaudio/{format_id}"
                        elif audio_format_id:
                            opts["format"] = f"{format_id}+{audio_format_id}/{format_id}"
                        elif (urlparse(url).hostname or "").lower().endswith(("youtube.com", "youtu.be", "youtube-nocookie.com")):
                            # YouTube format IDs may be video-only, audio-only, or already muxed.
                            # Try merging first, then the selected stream, then a compatible fallback.
                            opts["format"] = f"{format_id}+bestaudio{audio_selector}/{format_id}/best"
                        else:
                            opts["format"] = f"{format_id}+bestaudio{audio_selector}/bestaudio"
                    else:
                        opts["format"] = f"{format_id}/best"
                elif not ffmpeg_available:
                    opts["format"] = "best[ext=mp4]/best"
                    logger.warning("FFmpeg missing. Downloading direct pre-merged video stream.")
                elif quality == "best":
                    if record_duration is not None and record_audio_all:
                        opts["format"] = "bestvideo+all[acodec!=none]/bestvideo+bestaudio/best"
                    else:
                        opts["format"] = f"bestvideo+bestaudio{audio_selector}/bestvideo+bestaudio/best"
                elif quality.endswith("p") and quality[:-1].isdigit():
                    height = quality[:-1]
                    # Keep the resolution cap but allow any source container (including HLS).
                    opts["format"] = (
                        f"bestvideo[height<={height}]+bestaudio{audio_selector}/"
                        f"best[height<={height}]/best"
                    )
                else:
                    opts["format"] = "best[ext=mp4]/best"

                opts["merge_output_format"] = "mp4"
                opts["outtmpl"] = os.path.join(
                    self.output_dir, "%(id)s_%(title).50s.%(ext)s"
                )

                downloaded_file = None

                # Setup progress callbacks
                hooks = []
                if progress_hook:
                    def _yt_progress_bridge(d):
                        if d["status"] == "downloading":
                            current = d.get("downloaded_bytes", 0)
                            total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
                            progress_hook(current, total)
                    hooks.append(_yt_progress_bridge)

                def _finished_hook(d):
                    nonlocal downloaded_file
                    if d["status"] == "finished":
                        downloaded_file = d.get("filename", "")
                hooks.append(_finished_hook)

                opts["progress_hooks"] = hooks

                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if info is None:
                        return DownloadResult(success=False, error="Extraction returned empty content info.")

                    file_path = downloaded_file or ydl.prepare_filename(info)
                    
                    # Ensure path resolution is absolute
                    if file_path:
                        file_path = os.path.abspath(file_path)

                    # Dynamic Scanner: locate files by scanning output directory for video ID
                    video_id = info.get("id")
                    actual_file = None
                    
                    if file_path and os.path.exists(file_path):
                        actual_file = file_path
                    else:
                        # Scan output_dir for any finished file containing the video ID
                        if video_id:
                            for filename in os.listdir(self.output_dir):
                                if filename.startswith(str(video_id)) and not filename.endswith(('.part', '.ytdl', '.temp', '.part-Frag0')):
                                    actual_file = os.path.join(self.output_dir, filename)
                                    break
                                    
                        # Secondary fallback: scan for standard extensions of the prepared filename
                        if not actual_file and file_path:
                            base, _ = os.path.splitext(file_path)
                            for ext in [".mp4", ".mkv", ".webm", ".m4a", ".mp3"]:
                                candidate = base + ext
                                if os.path.exists(candidate):
                                    actual_file = candidate
                                    break

                    if not actual_file or not os.path.exists(actual_file):
                        ffmpeg_msg = ""
                        if not ffmpeg_available:
                            ffmpeg_msg = " (FFmpeg is missing in Termux! Merging failed. Run: pkg install ffmpeg)"
                        return DownloadResult(
                            success=False,
                            error=f"Output video file path is missing on local drive.{ffmpeg_msg}"
                        )

                    file_size = os.path.getsize(actual_file)
                    title = info.get("title", "video")

                    return DownloadResult(
                        success=True,
                        file_path=actual_file,
                        file_size=file_size,
                        title=title,
                    )

            except yt_dlp.utils.DownloadError as e:
                logger.error(f"yt-dlp download failed: {e}")
                return DownloadResult(success=False, error=str(e))
            except Exception as e:
                logger.error(f"Unhandled yt-dlp exception: {e}")
                return DownloadResult(success=False, error=str(e))

        return await asyncio.to_thread(_download)

def cleanup_file(file_path: str):
    """Safely delete cached video files from disk."""
    try:
        if file_path and os.path.exists(file_path):
            os.remove(file_path)
            logger.debug(f"Removed cache file: {file_path}")
    except OSError as e:
        logger.warning(f"Could not purge temporary download {file_path}: {e}")


RCLONE_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rclone.conf")
RECORDING_RETENTION_SECONDS = 3 * 60 * 60


def rclone_remote_path(filename: str) -> str:
    remote = str(bot_config.get("rclone_remote", "gdrive")).strip() or "gdrive"
    folder = str(bot_config.get("rclone_folder", "Recordings")).strip(" /") or "Recordings"
    return f"{remote}:{folder}/{filename}"


def make_upload_progress_bar(percent: float, width: int = 10) -> str:
    percent = max(0.0, min(100.0, float(percent)))
    filled = min(width, int(percent / 10))
    return "◆" * filled + "◇" * (width - filled)


async def update_drive_upload_status(status, filename: str, percent: float):
    if status is None:
        return
    bar = make_upload_progress_bar(percent)
    message = f"📤 **Uploading**\n┌ [{bar}] {percent:.1f}%\n`{filename}`..."
    try:
        await status.edit(message, parse_mode="md")
    except Exception:
        logger.debug("Could not update Google Drive upload progress message", exc_info=True)


async def upload_recording_to_drive(file_path: str, filename: str, status=None) -> Optional[str]:
    """Upload large files to Drive with live progress updates and return the share URL."""
    if not os.path.isfile(file_path):
        logger.error("Google Drive upload source is missing: %s", file_path)
        return None
    if not os.path.isfile(RCLONE_CONFIG_PATH):
        logger.warning("rclone.conf is missing; Google Drive upload skipped")
        return None
    if not shutil.which("rclone"):
        logger.warning("rclone binary is not installed; Google Drive upload skipped")
        return None

    remote_file = rclone_remote_path(filename)
    config_arg = ["--config", RCLONE_CONFIG_PATH]
    copy_cmd = [
        "rclone", *config_arg, "copyto", file_path, remote_file,
        "--drive-chunk-size", "64M", "--progress", "--stats", "1s",
        "--stats-one-line", "--stats-log-level", "NOTICE",
    ]
    await update_drive_upload_status(status, filename, 0.0)
    proc = await asyncio.create_subprocess_exec(
        *copy_cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    last_percent = -1.0
    buffer = ""
    error_tail = []
    while True:
        chunk = await proc.stderr.read(4096)
        if not chunk:
            break
        buffer += chunk.decode("utf-8", "replace")
        lines = re.split(r"[\r\n]+", buffer)
        buffer = lines.pop() if lines else ""
        for line in lines:
            line = line.strip()
            if not line:
                continue
            error_tail.append(line)
            error_tail = error_tail[-12:]
            match = re.search(r"(?<!\d)(\d{1,3}(?:\.\d+)?)%", line)
            if match:
                percent = max(0.0, min(99.9, float(match.group(1))))
                if percent != last_percent:
                    last_percent = percent
                    await update_drive_upload_status(status, filename, percent)
    if buffer.strip():
        match = re.search(r"(?<!\d)(\d{1,3}(?:\.\d+)?)%", buffer)
        if match:
            await update_drive_upload_status(status, filename, min(99.9, float(match.group(1))))
    return_code = await proc.wait()
    if return_code != 0:
        logger.error("rclone upload failed: %s", " | ".join(error_tail)[-1600:])
        return None

    await update_drive_upload_status(status, filename, 100.0)
    link_cmd = ["rclone", *config_arg, "link", remote_file]
    proc = await asyncio.create_subprocess_exec(
        *link_cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        logger.error("rclone link creation failed: %s", (err or b"").decode("utf-8", "replace")[-1200:])
        return None
    link = out.decode("utf-8", "replace").strip().splitlines()[-1] if out.strip() else ""
    return link if link.startswith(("https://", "http://")) else None


def schedule_recording_expiry(file_path: str, remote_file: Optional[str] = None):
    """Persist the three-hour cleanup deadline so bot restarts do not lose it."""
    with sqlite3.connect(db.db_path) as conn:
        conn.execute(
            "INSERT INTO scheduled_cleanup(local_path, remote_path, expires_at) VALUES(?,?,?)",
            (file_path, remote_file, time.time() + RECORDING_RETENTION_SECONDS),
        )
        conn.commit()


async def cleanup_expired_recordings_loop():
    """Delete expired local and Drive recordings, including after bot restarts."""
    while True:
        try:
            with sqlite3.connect(db.db_path) as conn:
                rows = conn.execute(
                    "SELECT id, local_path, remote_path FROM scheduled_cleanup WHERE expires_at <= ?",
                    (time.time(),),
                ).fetchall()
            for item_id, local_path, remote_path in rows:
                cleanup_file(local_path)
                if remote_path and os.path.isfile(RCLONE_CONFIG_PATH) and shutil.which("rclone"):
                    try:
                        proc = await asyncio.create_subprocess_exec(
                            "rclone", "--config", RCLONE_CONFIG_PATH, "deletefile", remote_path,
                            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
                        )
                        _, err = await proc.communicate()
                        if proc.returncode != 0:
                            logger.error("Scheduled Drive cleanup failed: %s", (err or b"").decode("utf-8", "replace")[-800:])
                    except Exception:
                        logger.exception("Scheduled Drive recording cleanup failed")
                with sqlite3.connect(db.db_path) as conn:
                    conn.execute("DELETE FROM scheduled_cleanup WHERE id=?", (item_id,))
                    conn.commit()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled recording cleanup loop failed")
        await asyncio.sleep(30)


async def finish_recording_storage(file_path: str, filename: str, status=None) -> Optional[str]:
    """Push recording to Drive, then retain local/Drive copies for three hours."""
    link = await upload_recording_to_drive(file_path, filename, status=status)
    # Also schedule cloud cleanup if upload succeeded but link creation failed.
    remote_file = rclone_remote_path(filename) if os.path.isfile(RCLONE_CONFIG_PATH) and shutil.which("rclone") else None
    schedule_recording_expiry(file_path, remote_file)
    return link


# =========================================
# Configurations & Main Setup
# =========================================

def load_config(path: str = "config.yaml") -> dict:
    # Auto-resolves correct working paths for config load
    script_dir = os.path.dirname(os.path.abspath(__file__))
    config_path = os.path.join(script_dir, path)
    if not os.path.exists(config_path):
        print(f"CRITICAL ERROR: config.yaml was not found at {config_path}")
        sys.exit(1)
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


config = load_config()
tg = config["telegram"]
dl_config = config["download"]
bot_config = config["bot"]
# Preserve any custom domains while enabling common video platforms by default.
configured_domains = bot_config.get("allowed_domains", []) or []
bot_config["allowed_domains"] = list(dict.fromkeys(
    [str(x).lower().strip() for x in configured_domains if str(x).strip()]
))

# Logging Initialization
setup_logging(
    level=config.get("logging", {}).get("level", "INFO"),
    log_file=config.get("logging", {}).get("file", "bot.log"),
)

# Start Bot Client
bot = TelegramClient("bot_session", tg["api_id"], tg["api_hash"]).start(
    bot_token=tg["bot_token"]
)

# Resolve cookie paths relative to this script (Railway working directory may differ).
script_dir = os.path.dirname(os.path.abspath(__file__))

def resolve_config_path(value):
    if not value:
        return None
    value = os.path.expanduser(str(value))
    return value if os.path.isabs(value) else os.path.join(script_dir, value)

cookie_path = resolve_config_path(dl_config.get("cookiefile") or os.getenv("YTDLP_COOKIEFILE"))
hotstar_cookie_path = resolve_config_path(
    dl_config.get("hotstar_cookiefile") or os.getenv("HOTSTAR_COOKIEFILE")
)

# Railway-friendly option: store the Netscape cookies.txt contents as a secret
# environment variable, not in Git. Base64 avoids multiline environment issues.
hotstar_cookie_b64 = os.getenv("HOTSTAR_COOKIES_BASE64")
if hotstar_cookie_b64 and not hotstar_cookie_path:
    try:
        cookie_bytes = base64.b64decode(hotstar_cookie_b64, validate=True)
        if not cookie_bytes.startswith(b"# Netscape HTTP Cookie File") and not cookie_bytes.startswith(b"# HTTP Cookie File"):
            raise ValueError("Cookie data is not in Netscape cookies.txt format")
        hotstar_cookie_path = os.path.join(tempfile.gettempdir(), "hotstar_cookies.txt")
        with open(hotstar_cookie_path, "wb") as cookie_out:
            cookie_out.write(cookie_bytes)
        try:
            os.chmod(hotstar_cookie_path, 0o600)
        except OSError:
            pass
        logger.info("Loaded Hotstar cookies from Railway environment secret.")
    except Exception as cookie_error:
        logger.error("Could not load HOTSTAR_COOKIES_BASE64: %s", cookie_error)

if hotstar_cookie_path and not os.path.isfile(hotstar_cookie_path):
    logger.warning("Hotstar cookie file configured but not found: %s", hotstar_cookie_path)

downloader = VideoDownloader(
    output_dir=dl_config.get("output_dir", "./downloads"),
    default_quality=dl_config.get("default_quality", "best"),
    proxy=dl_config.get("proxy", None),
    cookiefile=cookie_path,
    hotstar_cookiefile=hotstar_cookie_path,
    impersonate=dl_config.get("impersonate", os.getenv("YTDLP_IMPERSONATE")),
    cookies_dir=resolve_config_path(dl_config.get("cookies_dir") or os.getenv("YTDLP_COOKIES_DIR") or "."),
)
downloader.telegram_client = bot

db = Database()

# Enforce concurrent download limits
active_downloads: dict[int, int] = {}
active_tasks: dict[int, set[asyncio.Task]] = {}

def register_active_task(user_id: int):
    task = asyncio.current_task()
    if task is not None:
        active_tasks.setdefault(user_id, set()).add(task)

def unregister_active_task(user_id: int):
    task = asyncio.current_task()
    tasks = active_tasks.get(user_id)
    if tasks is not None and task in tasks:
        tasks.discard(task)
        if not tasks:
            active_tasks.pop(user_id, None)


def get_dump_channel_target():
    """Return the configured dump destination as an integer ID or public @username."""
    target = (dl_config.get("dump_channel_id") or bot_config.get("dump_channel_id")
              or os.getenv("DUMP_CHANNEL_ID"))
    if target is None:
        return None
    target = str(target).strip()
    if not target:
        return None
    if target.lstrip("-").isdigit():
        return int(target)
    if target.startswith(("https://t.me/", "http://t.me/", "t.me/")):
        parsed = urlparse(target if "://" in target else "https://" + target)
        parts = [part for part in parsed.path.split("/") if part]
        if parts and parts[0].lower() not in {"c", "s"}:
            return "@" + parts[0].lstrip("@")
        return None  # Private channels must be configured with their numeric -100... ID.
    return target if target.startswith("@") else "@" + target


# Keep each Telegram Bot API upload comfortably below its approximately 2 GB limit.
TELEGRAM_PART_SIZE = 1_000_000_000  # 1 GB decimal parts


RECORD_SEGMENT_SECONDS = 0  # Recording files are kept whole; no 40-minute segmentation.


async def upload_recording_segments(event, file_path: str, title: str, status, *, thumb=None, attributes=None):
    """Compatibility wrapper: upload the complete recording as one file."""
    await status.edit(
        f"📤 **Uploading complete recording...**\n🎬 `{title}`\n📦 Size: {format_size(os.path.getsize(file_path))}",
        parse_mode="md",
    )
    await upload_to_user_and_dump(
        event, file_path, caption=os.path.basename(file_path),
        preview_caption=f"🎬 {title}", supports_streaming=True,
        thumb=thumb, attributes=attributes,
    )
    return 1


def split_file_for_telegram(file_path: str, part_size: int = TELEGRAM_PART_SIZE) -> list[str]:
    """Split a large file into sequential binary parts; concatenating parts restores the original."""
    file_size = os.path.getsize(file_path)
    if file_size <= part_size:
        return [file_path]

    parts = []
    with open(file_path, "rb") as source:
        index = 1
        while True:
            chunk = source.read(part_size)
            if not chunk:
                break
            part_path = f"{file_path}.part{index:03d}"
            with open(part_path, "wb") as part_file:
                part_file.write(chunk)
            parts.append(part_path)
            index += 1
    return parts


def write_telegram_chunk(source_path: str, chunk_path: str, offset: int, length: int):
    """Create only the current 1 GB upload chunk to avoid duplicating a 4 GB file on disk."""
    remaining = int(length)
    with open(source_path, "rb") as source, open(chunk_path, "wb") as destination:
        source.seek(int(offset))
        while remaining > 0:
            data = source.read(min(8 * 1024 * 1024, remaining))
            if not data:
                break
            destination.write(data)
            remaining -= len(data)
    if remaining:
        raise RuntimeError("Could not prepare a complete Telegram upload part.")


async def upload_to_user_and_dump(event, file_path, *, caption=None, preview_caption=None, supports_streaming=True, thumb=None, attributes=None, progress_callback=None):
    """Upload one file, or stream it as sequential 1 GB document parts to user and dump."""
    if caption is None:
        caption = os.path.basename(file_path)
    file_size = os.path.getsize(file_path)
    total_parts = max(1, (file_size + TELEGRAM_PART_SIZE - 1) // TELEGRAM_PART_SIZE)
    dump_target = get_dump_channel_target()
    same_numeric_chat = bool(dump_target and isinstance(dump_target, int) and dump_target == int(event.chat_id))

    # Send artwork only for a single playable video. Binary chunks are documents.
    if total_parts == 1 and thumb and os.path.isfile(thumb):
        try:
            await bot.send_file(event.chat_id, thumb, force_document=False,
                                caption=preview_caption or "🎬 Video thumbnail")
        except Exception:
            logger.exception("Could not send the page thumbnail photo to the user")
        if dump_target and not same_numeric_chat:
            try:
                await bot.send_file(dump_target, thumb, force_document=False,
                                    caption=preview_caption or "🎬 Video thumbnail")
            except Exception:
                logger.exception("Could not send the page thumbnail photo to the dump channel")

    for index in range(1, total_parts + 1):
        chunk_path = file_path
        if total_parts > 1:
            offset = (index - 1) * TELEGRAM_PART_SIZE
            chunk_length = min(TELEGRAM_PART_SIZE, file_size - offset)
            chunk_path = f"{file_path}.part{index:03d}"
            await asyncio.to_thread(write_telegram_chunk, file_path, chunk_path, offset, chunk_length)

        part_caption = caption if total_parts == 1 else (
            f"{caption}\n\n📦 Part {index}/{total_parts}\n"
            "ℹ️ Download all parts in order to restore the original video."
        )
        upload_kwargs = {
            "caption": part_caption,
            "supports_streaming": supports_streaming if total_parts == 1 else False,
            "thumb": thumb if total_parts == 1 and thumb and os.path.isfile(thumb) else None,
            "attributes": attributes if total_parts == 1 else None,
            "force_document": total_parts > 1,
        }
        if progress_callback is not None and total_parts == 1:
            upload_kwargs["progress_callback"] = progress_callback
        if upload_kwargs.get("thumb"):
            logger.info("Using matching source thumbnail for video upload: %s (%s bytes)",
                        upload_kwargs["thumb"], os.path.getsize(upload_kwargs["thumb"]))

        try:
            try:
                await bot.send_file(event.chat_id, chunk_path, **upload_kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as first_upload_error:
                logger.exception("Telegram upload with optional video metadata failed; retrying plain file")
                fallback_kwargs = dict(upload_kwargs)
                fallback_kwargs.pop("thumb", None)
                fallback_kwargs.pop("attributes", None)
                fallback_kwargs.pop("supports_streaming", None)
                fallback_kwargs.pop("progress_callback", None)
                try:
                    await bot.send_file(event.chat_id, chunk_path, **fallback_kwargs)
                except asyncio.CancelledError:
                    raise
                except Exception as fallback_error:
                    raise RuntimeError(f"Telegram upload failed: {fallback_error}") from first_upload_error

            if dump_target and not same_numeric_chat:
                try:
                    dump_kwargs = dict(upload_kwargs)
                    dump_kwargs.pop("progress_callback", None)
                    await bot.send_file(dump_target, chunk_path, **dump_kwargs)
                    logger.info("Backup part %s/%s uploaded to dump channel: %s", index, total_parts, dump_target)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("User upload succeeded but dump-channel upload failed for part %s", index)
        finally:
            if total_parts > 1:
                cleanup_file(chunk_path)

    if total_parts > 1:
        logger.info("Uploaded %s sequential 1 GB parts for %s", total_parts, file_path)

# Keep Telegram video uploads below a conservative Bot API size ceiling.
TELEGRAM_VIDEO_MAX_BYTES = 1_900_000_000


async def normalize_shitij_audio_track_names(file_path: str) -> list[str]:
    """Detect audio streams and set their embedded titles to Shitij-* labels."""
    if not file_path or not os.path.isfile(file_path) or not shutil.which("ffprobe"):
        return []
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-select_streams", "a",
            "-show_entries", "stream=index:stream_tags=title,language",
            "-of", "json", file_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=45)
        if proc.returncode != 0:
            return []
        import json
        payload = json.loads(out.decode("utf-8", "replace") or "{}")
        streams = payload.get("streams", []) or []
        if not streams:
            return []
        language_names = {
            "hi": "Hindi", "hin": "Hindi", "en": "English", "eng": "English",
            "ne": "Nepali", "nep": "Nepali", "ta": "Tamil", "tam": "Tamil",
            "te": "Telugu", "tel": "Telugu", "bn": "Bengali", "ben": "Bengali",
            "mr": "Marathi", "mar": "Marathi", "pa": "Punjabi", "pan": "Punjabi",
            "gu": "Gujarati", "guj": "Gujarati", "ml": "Malayalam", "mal": "Malayalam",
            "kn": "Kannada", "kan": "Kannada", "ur": "Urdu", "urd": "Urdu",
            "ar": "Arabic", "ara": "Arabic", "es": "Spanish", "spa": "Spanish",
            "fr": "French", "fra": "French", "de": "German", "deu": "German",
            "ja": "Japanese", "jpn": "Japanese", "ko": "Korean", "kor": "Korean",
            "zh": "Chinese", "zho": "Chinese",
        }
        names, metadata_args, used_names = [], [], {}
        for track_number, stream in enumerate(streams, 1):
            tags = stream.get("tags") or {}
            raw_title = str(tags.get("title") or tags.get("TITLE") or "").strip()
            raw_language = str(tags.get("language") or tags.get("LANGUAGE") or "").strip().lower()
            searchable = f"{raw_title} {raw_language}".lower()
            detected_language = None
            # Prefer a full language-name match, then ISO language codes.
            for code, language_name in language_names.items():
                if language_name.lower() in searchable or raw_language == code:
                    detected_language = language_name
                    break
            language_name = detected_language or f"Audio-{track_number}"
            base_name = f"Shitij-{language_name}"
            used_names[base_name] = used_names.get(base_name, 0) + 1
            display_name = base_name if used_names[base_name] == 1 else f"{base_name}-{used_names[base_name]}"
            names.append(display_name)
            metadata_args.extend([f"-metadata:s:a:{track_number - 1}", f"title={display_name}"])

        # Remux without re-encoding, preserving all streams and metadata.
        if metadata_args and shutil.which("ffmpeg"):
            temp_path = file_path + ".shitij-tags.mp4"
            command = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                       "-i", file_path, "-map", "0", "-map_metadata", "0",
                       "-c", "copy", *metadata_args, "-movflags", "+faststart", temp_path]
            tag_proc = await asyncio.create_subprocess_exec(
                *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, tag_err = await asyncio.wait_for(tag_proc.communicate(), timeout=180)
            if tag_proc.returncode == 0 and os.path.isfile(temp_path) and os.path.getsize(temp_path) > 0:
                os.replace(temp_path, file_path)
            else:
                cleanup_file(temp_path)
                logger.warning("Could not write Shitij audio track titles: %s",
                               (tag_err or b"").decode("utf-8", "replace")[-500:])
        return names
    except Exception:
        logger.exception("Could not inspect or rename recording audio tracks")
        return []


async def deliver_recording(event, file_path: str, filename: str, title: str, duration_text: str,
                            file_size: int, *, thumb=None, attributes=None, status=None):
    """Upload the full recording to Drive, then send one Telegram file or ordered chunks."""
    # Detect and rename audio tracks before either Drive or Telegram upload.
    audio_tracks = await normalize_shitij_audio_track_names(file_path)
    file_size = os.path.getsize(file_path)
    drive_link = await finish_recording_storage(file_path, filename, status=status)
    dump_target = get_dump_channel_target()
    same_numeric_chat = bool(dump_target and isinstance(dump_target, int)
                              and dump_target == int(event.chat_id))
    size_text = format_size(file_size)
    audio_block = ""
    if audio_tracks:
        audio_block = "🎧 AUDIO TRACKS DETECTED\n" + "\n".join(
            f"{index}. {label}\n   Status: ✅ Available"
            for index, label in enumerate(audio_tracks[:8], 1)
        )

    # Keep the filename first; append the numbered audio list to the Telegram
    # caption. The full list is also included in the upload-complete message.
    upload_caption = filename
    if audio_block:
        upload_caption += "\n\n" + audio_block

    if status and audio_block:
        await status.edit(
            f"🎧 **Audio track check complete**\n\n{audio_block}\n\n"
            f"📤 Preparing upload: `{filename}`",
            parse_mode="md",
        )

    # Files above Telegram's safe single-message size are sent as ordered
    # 1 GB binary parts. The original recording remains intact for Drive backup.
    await upload_to_user_and_dump(
        event, file_path, caption=upload_caption, preview_caption=f"🎬 {title}",
        supports_streaming=True, thumb=thumb, attributes=attributes,
    )
    part_count = max(1, (file_size + TELEGRAM_PART_SIZE - 1) // TELEGRAM_PART_SIZE)
    telegram_line = (
        "📨 Telegram video sent to your chat and dump channel."
        if part_count == 1 else
        f"📨 Telegram upload sent as {part_count} ordered parts (1 GB each) to your chat and dump channel."
    )
    drive_line = f"\n☁️ **Google Drive:** {drive_link}" if drive_link else (
        "\n⚠️ **Google Drive:** Upload unavailable (check rclone.conf, remote name, quota and logs)."
    )
    message = (
        f"✅ **Recording uploaded!**\n🎬 {title}\n📁 `{filename}`\n"
        f"⏱ Duration: `{duration_text}`\n📦 Total size: {size_text}\n"
        + (audio_block + "\n" if audio_block else "")
        + f"{telegram_line}{drive_line}\n"
        + ("⏳ Drive link auto-deletes after 3 hours.\n" if drive_link else "")
        + "🧹 Local copy auto-deletes after 3 hours."
    )
    await event.respond(message, parse_mode="md", link_preview=False)
    if dump_target and not same_numeric_chat:
        try:
            await bot.send_message(dump_target, message, parse_mode="md", link_preview=False)
        except Exception:
            logger.exception("Could not send recording delivery details to dump channel %s", dump_target)
    return drive_link


MAX_CONCURRENT = bot_config.get("max_concurrent_downloads", 3)


# Permission checks
OWNER_ID = int(bot_config.get("owner_id") or os.getenv("OWNER_ID") or 0)
ADMIN_IDS = {int(x) for x in (bot_config.get("admin_ids") or [])}
REQUIRED_CHANNELS = bot_config.get("required_channels") or ["@Shitijbrobots", "@ShitijRips"]
FREE_DAILY_TASKS = int(bot_config.get("free_daily_tasks", 2))


def is_owner(user_id: int) -> bool:
    return bool(OWNER_ID and int(user_id) == OWNER_ID)


def is_admin(user_id: int) -> bool:
    return is_owner(user_id) or int(user_id) in ADMIN_IDS


def has_unlimited_access(user_id: int) -> bool:
    return is_admin(user_id) or db.is_paid(user_id)


def has_paid_command_access(user_id: int) -> bool:
    """Commands reserved for admins and users with an active paid plan."""
    return is_admin(user_id) or db.is_paid(user_id)


async def is_member_of_required_channels(user_id: int) -> bool:
    for channel in REQUIRED_CHANNELS:
        try:
            entity = await bot.get_entity(channel)
            await bot.get_permissions(entity, user_id)
        except Exception:
            return False
    return True


async def check_user(event, require_membership: bool = True) -> bool:
    user = await event.get_sender()
    if not user:
        return False
    user_id = user.id
    username = user.username or user.first_name or str(user_id)
    db.add_user(user_id, username)
    if db.is_banned(user_id):
        await event.reply("🚫 You are banned from using this bot.")
        return False
    if require_membership and not is_admin(user_id):
        if not await is_member_of_required_channels(user_id):
            await event.reply(
                "🔒 **You haven't subscribed yet.**\n\n"
                "Join both channels first, then send /start again:\n"
                "• https://t.me/Shitijbrobots\n• https://t.me/ShitijRips\n\n"
                "Check /plan and contact the owner to get a subscription.", parse_mode="md"
            )
            return False
    return True


# =========================================
# Command Handling Logic
# =========================================

@bot.on(events.NewMessage(pattern=r"(?i)^/id(?:@\w+)?$"))
async def cmd_id(event):
    """Show the caller's Telegram ID, or the replied-to user's ID."""
    target_message = await event.get_reply_message()
    user = await target_message.get_sender() if target_message else await event.get_sender()
    if not user:
        await event.reply("Could not identify this Telegram user.")
        return

    user_id = int(user.id)
    display_name = " ".join(x for x in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if x) or "Not set"
    username = f"@{user.username}" if getattr(user, "username", None) else "Not set"
    account_type = "Bot" if getattr(user, "bot", False) else "User"
    admin_status = "Yes" if is_admin(user_id) else "No"
    paid_status = "Active" if db.is_paid(user_id) else "Inactive / Free"
    banned_status = "Yes" if db.is_banned(user_id) else "No"
    if not target_message:
        db.add_user(user_id, getattr(user, "username", None) or display_name)

    details = (
        "🆔 TELEGRAM USER DETAILS\n\n"
        f"Name: {display_name}\n"
        f"Username: {username}\n"
        f"User ID: {user_id}\n"
        f"Account: {account_type}\n"
        f"Admin: {admin_status}\n"
        f"Paid Plan: {paid_status}\n"
        f"Banned: {banned_status}"
    )
    await event.reply(details)


@bot.on(events.NewMessage(pattern=r"(?i)^/start(?:@\w+)?$"))
async def cmd_start(event):
    if not await check_user(event):
        return
    welcome = (
        "🚀 **URL Uploader OTT VIDEO DOWNLOADER**\n\n"
        "Send a supported video, episode, movie, or playlist link. Choose a quality and the bot will download and upload it.\n\n"
        "🎬 **OTT & Website Support**\n"
        "• SonyLIV\n"
        "• YouTube\n"
        "• Instagram, Dailymotion\n"
        "• Google Drive\n"
        "• M3U8 and other public yt-dlp-supported sites\n\n"
        "⭐ **Features**\n"
        "• Best available quality and selectable resolutions\n"
        "• Audio-only download where supported\n"
        "• Video thumbnail attached when available (or a frame from the video)\n"
        "• Same release filename shown as the Telegram caption\n"
        "• Upload to your Telegram chat\n"
        "• Multi-link and playlist downloads\n\n"
        "📖 Send /help to see every command.\n"
        "💎 Send /plan for subscription details."
    )
    await event.reply(welcome, parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?i)^/help(?:@\w+)?$"))
async def cmd_help(event):
    if not await check_user(event):
        return
    await event.reply(
        "📚 **COMMAND GUIDE**\n\n"
        "**USER COMMANDS**\n"
        "`/start` — Open the bot welcome page.\n"
        "`/help` — Show this complete command guide.\n"
        "`/id` — Show your Telegram ID and account details (or reply to a user message).\n"
        "`/plan` — View subscription information.\n"
        "`/setting` — Change file format and audio-language settings.\n"
        "`/stop` — Stop your active download, upload, or batch queue.\n"
        "`/batch PLAYLIST_URL` — Download an authorized playlist one video at a time.\n"
        "`/record URL 00:00:10 Title` — Record a video URL (maximum 24 hours; 00:00:00 = 24-hour cap).\n"
        "`/link URL` — Open the quality menu and download using saved cookies.txt.\n"
        "`/rec CHANNEL_ID DURATION TITLE` — Record a channel/playlist (maximum 24 hours; 00:00:00 = 24-hour cap).\n"
        "`/files` — List saved recordings.\n"
        "`/uploads FILENAME` — Upload a saved recording to this chat.\n"
        "`/upload gdrive FILENAME` — Upload a saved recording to Google Drive (admin only).\n"
        "`/deleted FILENAME` — Delete a saved recording.\n"
        "`/setrclone` — Upload rclone.conf for Google Drive uploads.\n\n"
        "**HOW TO DOWNLOAD**\n"
        "1. Send a supported video link.\n"
        "2. Choose a resolution, Best Quality, or Audio Only; use All Audio Tracks to mux every available audio language.\n"
        "3. Wait for download and upload to finish.\n\n"
        "**UPLOAD DETAILS**\n"
        "• Final filename is the first caption line; detected audio tracks are listed below it.\n"
        "• Telegram files larger than 1 GB are sent as ordered 1 GB parts.\n\n"
        "**ADMIN COMMANDS**\n"
        "`/addplaylist URL` — Import an M3U/M3U8 channel list or save a supported video playlist.\n"
        "`/p SEARCH` — Search imported channels (admins and paid users).\n"
        "`/rec CHANNEL_ID 00:00:10 Title` — Record a channel/playlist for the requested duration (admins and paid users).\n"
        "`/stats` — View bot statistics.\n"
        "`/addpaid USER_ID DAYS` — Grant paid access.\n"
        "`/broadcast MESSAGE` — Broadcast text, or reply to a post/media and use /broadcast to copy it to users.\n"
        "`/ban USER_ID` — Ban a user.\n"
        "`/unban USER_ID` — Remove a user ban.\n"
        "`/addcookies` — Upload/replace the shared cookies.txt file (admin only).\n\n"
        "**SUPPORTED SOURCES**\n"
        "SonyLIV, GilliTV, YouTube, Google Drive, M3U8, Dailymotion and other sites supported by yt-dlp.\n\n"
        "For subscription help, use /plan or contact @Shitijbro.",
        parse_mode="md",
    )



# =========================================
# Admin-only shared cookies.txt uploader
# =========================================

_pending_cookie_uploads: set[int] = set()
_pending_rclone_uploads: set[int] = set()
MAX_COOKIE_FILE_BYTES = 2 * 1024 * 1024  # 2 MB
MAX_RCLONE_CONFIG_BYTES = 256 * 1024


@bot.on(events.NewMessage(pattern=r"(?i)^/setrclone(?:@\w+)?$"))
async def cmd_setrclone(event):
    if not event.is_private:
        return await event.reply("🔒 Please send /setrclone in a private chat with the bot.")
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    _pending_rclone_uploads.add(int(event.sender_id))
    await event.reply("☁️ **Send your `rclone.conf` as a document now.**\n\nIt must contain a configured Google Drive remote (default remote name: `gdrive`). The config is stored privately and never displayed.")


@bot.on(events.NewMessage(func=lambda e: bool(e.file)))
async def receive_rclone_config(event):
    user_id = int(event.sender_id or 0)
    if not event.is_private or user_id not in _pending_rclone_uploads:
        return
    if not is_admin(user_id):
        _pending_rclone_uploads.discard(user_id)
        return await event.reply("⛔ Admin only.")
    name = (getattr(event.file, "name", None) or "").strip()
    size = int(getattr(event.file, "size", 0) or 0)
    if name.lower() != "rclone.conf":
        return await event.reply("❌ Please send the file with the exact name `rclone.conf`.")
    if size <= 0 or size > MAX_RCLONE_CONFIG_BYTES:
        return await event.reply("❌ rclone.conf must be smaller than 256 KB.")
    temp_path = os.path.join(tempfile.gettempdir(), f"rclone_upload_{user_id}.conf")
    try:
        await event.download_media(file=temp_path)
        with open(temp_path, "rb") as f:
            content = f.read()
        if b"[" not in content or b"type = drive" not in content.lower():
            return await event.reply("❌ This does not look like an rclone Google Drive config. Please export the configured rclone.conf.")
        os.replace(temp_path, RCLONE_CONFIG_PATH)
        try:
            os.chmod(RCLONE_CONFIG_PATH, 0o600)
        except OSError:
            pass
        _pending_rclone_uploads.discard(user_id)
        await event.reply("✅ **rclone.conf saved securely.** Google Drive upload is enabled for future recordings.\n\nRemote default: `gdrive:` | Folder: `Recordings`\nLinks and Drive files are scheduled for deletion after 3 hours.")
    except Exception:
        logger.exception("Could not save rclone config")
        await event.reply("❌ Could not save rclone.conf. Please try again.")
    finally:
        try:
            if os.path.exists(temp_path): os.remove(temp_path)
        except OSError:
            pass


@bot.on(events.NewMessage(pattern=r"(?i)^/files(?:@\w+)?$"))
async def cmd_files(event):
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    folder = downloader.output_dir
    allowed = {".mp4", ".mkv", ".webm", ".mov", ".ts", ".m4v", ".mp3", ".m4a"}
    items = []
    for name in sorted(os.listdir(folder), key=str.lower) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.path.splitext(name)[1].lower() in allowed:
            items.append((name, os.path.getsize(path)))
    if not items:
        return await event.reply("📁 No saved recordings found.")
    pages = []
    page_lines = []
    page_size = 0
    for name, size in items:
        line = f"• `{name}` — {format_size(size)}"
        if page_lines and page_size + len(line) + 1 > 3300:
            pages.append(page_lines)
            page_lines = []
            page_size = 0
        page_lines.append(line)
        page_size += len(line) + 1
    if page_lines:
        pages.append(page_lines)
    for page_index, page in enumerate(pages, 1):
        heading = f"📁 **SAVED RECORDINGS** ({len(items)} files)\n"
        if len(pages) > 1:
            heading = f"📁 **SAVED RECORDINGS** — Page {page_index}/{len(pages)} ({len(items)} files)\n"
        footer = (
            "\nUse `/uploads FILENAME` to send to Telegram, `/upload gdrive FILENAME` "
            "to upload to Google Drive, or `/deleted FILENAME` to remove it.\n"
            "Saved recordings are auto-deleted after 3 hours."
        ) if page_index == len(pages) else ""
        await event.reply(heading + "\n".join(page) + footer, parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?is)^/uploads(?:@\w+)?\s+(.+?)\s*$"))
async def cmd_upload_saved(event):
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    name = os.path.basename(event.pattern_match.group(1).strip().strip('"'))
    path = os.path.join(downloader.output_dir, name)
    if not os.path.isfile(path) or os.path.commonpath([os.path.abspath(path), os.path.abspath(downloader.output_dir)]) != os.path.abspath(downloader.output_dir):
        return await event.reply("❌ File not found. Use /files to see available recordings.")
    status = await event.reply(f"📤 Uploading `{name}`...", parse_mode="md")
    try:
        await upload_to_user_and_dump(event, path, caption=name, supports_streaming=True)
        await status.edit(f"✅ Uploaded: `{name}`", parse_mode="md")
    except Exception as exc:
        await status.edit(f"❌ Upload failed: `{strip_ansi(str(exc))[:200]}`", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?is)^/upload(?:@\w+)?\s+gdrive\s+(.+?)\s*$"))
async def cmd_upload_saved_to_gdrive(event):
    """Admin-only: upload a saved local recording to Google Drive with live progress."""
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    name = os.path.basename(event.pattern_match.group(1).strip().strip('"'))
    folder = os.path.abspath(downloader.output_dir)
    path = os.path.abspath(os.path.join(folder, name))
    if not os.path.isfile(path) or os.path.commonpath([path, folder]) != folder:
        return await event.reply("❌ File not found. Use /files to see available recordings.")
    status = await event.reply(
        f"📤 **Uploading**\n┌ [◇◇◇◇◇◇◇◇◇◇] 0.0%\n`{name}`...",
        parse_mode="md",
    )
    try:
        link = await finish_recording_storage(path, name, status=status)
        if not link:
            await status.edit(
                "❌ Google Drive upload failed. Check `rclone.conf`, the `gdrive` remote, Drive quota and bot logs.",
                parse_mode="md",
            )
            return
        message = (
            f"✅ **Google Drive upload complete!**\n📁 `{name}`\n"
            f"📦 Size: {format_size(os.path.getsize(path))}\n"
            f"☁️ **Google Drive:** {link}\n"
            "⏳ Drive file and local copy auto-delete after 3 hours."
        )
        await status.edit(message, parse_mode="md", link_preview=False)
        dump_target = get_dump_channel_target()
        if dump_target:
            try:
                await bot.send_message(dump_target, message, parse_mode="md", link_preview=False)
            except Exception:
                logger.exception("Could not send Drive upload link to dump channel")
    except Exception as exc:
        logger.exception("Manual Google Drive upload failed")
        await status.edit(f"❌ Google Drive upload failed: `{strip_ansi(str(exc))[:220]}`", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?is)^/deleted(?:@\w+)?\s+(.+?)\s*$"))
async def cmd_delete_saved(event):
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    name = os.path.basename(event.pattern_match.group(1).strip().strip('"'))
    path = os.path.join(downloader.output_dir, name)
    if not os.path.isfile(path) or os.path.commonpath([os.path.abspath(path), os.path.abspath(downloader.output_dir)]) != os.path.abspath(downloader.output_dir):
        return await event.reply("❌ File not found. Use /files to see available recordings.")
    cleanup_file(path)
    await event.reply(f"🗑 Deleted `{name}`.", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?i)^/addcookies(?:@\w+)?$"))
async def cmd_addcookies(event):
    if not event.is_private:
        return await event.reply("🔒 Please send /addcookies in a private chat with the bot.")
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    _pending_cookie_uploads.add(int(event.sender_id))
    await event.reply(
        "🍪 **Cookie upload requested**\n\n"
        "Now send your website/OTT cookies as a `.txt` document in this chat.\n"
        "The file must be in Netscape cookies.txt format.\n\n"
        "✅ It will be saved privately as `cookies.txt` and used automatically "
        "for supported next downloads.\n"
        "🔒 Cookie contents will never be shown in chat or written to logs."
    )


@bot.on(events.NewMessage(func=lambda e: bool(e.file)))
async def receive_cookie_document(event):
    user_id = int(event.sender_id or 0)
    if not event.is_private or user_id not in _pending_cookie_uploads:
        return
    if not is_admin(user_id):
        _pending_cookie_uploads.discard(user_id)
        return await event.reply("⛔ Admin only.")

    document = event.file
    file_name = (getattr(document, "name", None) or "").strip()
    if not file_name.lower().endswith(".txt"):
        return await event.reply("❌ Please upload a `.txt` cookie document.")
    file_size = int(getattr(document, "size", 0) or 0)
    if file_size <= 0 or file_size > MAX_COOKIE_FILE_BYTES:
        return await event.reply("❌ Cookie file must be between 1 byte and 2 MB.")

    status = await event.reply("🔐 Receiving cookie file securely...")
    try:
        cookie_data = await event.download_media(bytes)
        if not isinstance(cookie_data, (bytes, bytearray)):
            raise ValueError("Could not read the uploaded document.")
        cookie_data = bytes(cookie_data)
        if not cookie_data or len(cookie_data) > MAX_COOKIE_FILE_BYTES:
            raise ValueError("Invalid cookie file size.")

        # Accept standard Netscape cookie exports; never echo or log file contents.
        try:
            cookie_text = cookie_data.decode("utf-8-sig")
        except UnicodeDecodeError:
            cookie_text = cookie_data.decode("latin-1")
        lines = [line for line in cookie_text.splitlines() if line.strip()]
        has_header = any(
            line.strip() in (
                "# Netscape HTTP Cookie File",
                "# HTTP Cookie File",
                "# Netscape HTTP Cookie File (https://curl.se/docs/http-cookies.html)",
            )
            for line in lines[:10]
        )
        has_cookie_rows = any(
            not line.lstrip().startswith("#") and len(line.split("\t")) >= 7
            for line in lines
        )
        if not has_header or not has_cookie_rows:
            raise ValueError("This is not a valid Netscape-format cookies.txt export.")

        cookie_dir = Path(downloader.cookies_dir)
        cookie_dir.mkdir(parents=True, exist_ok=True)
        target = cookie_dir / "cookies.txt"
        temp_target = cookie_dir / ".cookies.txt.uploading"
        with open(temp_target, "wb") as out:
            out.write(cookie_data)
            out.flush()
            os.fsync(out.fileno())
        try:
            os.chmod(temp_target, 0o600)
        except OSError:
            pass
        os.replace(temp_target, target)
        _pending_cookie_uploads.discard(user_id)

        await status.edit(
            "✅ **Cookies saved successfully!**\n\n"
            "File: `cookies.txt`\n"
            "Next supported download will automatically try these cookies.\n"
            "🔒 Cookie contents were not displayed."
        )
    except Exception as exc:
        logger.warning("Admin cookie upload failed for user %s: %s", user_id, type(exc).__name__)
        await status.edit(
            "❌ Cookie upload failed. Please check that this is a valid "
            "Netscape-format `.txt` export and try again."
        )


@bot.on(events.NewMessage(pattern=r"(?i)^/plan(?:@\w+)?$"))
async def cmd_plan(event):
    if not await check_user(event):
        return
    await event.reply(
        "💎 **Shitij OTT Downloader Plans**\n\n"
        "For current pricing and subscription details, DM @Shitijbro.",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"/addpaid\s+(\d+)\s+(\d+)"))
async def cmd_addpaid(event):
    if not is_admin(event.sender_id):
        return await event.reply("⛔ Admin only.")
    target, days = map(int, event.pattern_match.groups())
    if days < 1 or days > 36500:
        return await event.reply("Usage: /addpaid USER_ID DAYS (1–36500)")
    expiry = db.add_paid(target, days)
    await event.reply(f"✅ Paid access enabled for `{target}` for {days} days.\nExpires: `{expiry}`", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?is)^/broadcast(?:@\w+)?(?:\s+([\s\S]+))?\s*$"))
async def cmd_broadcast(event):
    """Admin broadcast: text with /broadcast, or copy a replied-to text/media post."""
    if not is_admin(int(event.sender_id or 0)):
        return await event.reply("⛔ Admin only.")

    message_text = (event.pattern_match.group(1) or "").strip()
    replied = await event.get_reply_message() if event.is_reply else None

    if not message_text and replied is None:
        return await event.reply(
            "Usage:\n"
            "• `/broadcast Your message`\n"
            "• Reply to a text/photo/video/document, then send `/broadcast`",
            parse_mode="md",
        )

    ids = sorted(set(db.all_user_ids()))
    if not ids:
        return await event.reply(
            "⚠️ No registered users found yet. Users must open the bot and send /start first."
        )

    mode = "Copied replied message/media" if replied is not None and not message_text else "Text message"
    status = await event.reply(
        f"📣 **Broadcast started**\nRecipients: `{len(ids)}`\nMode: {mode}",
        parse_mode="md",
    )
    sent = failed = 0

    for index, uid in enumerate(ids, 1):
        try:
            if replied is not None and not message_text:
                # Copy the post without exposing the admin as the forward source.
                # This preserves media, captions and Telegram formatting.
                await bot.forward_messages(entity=uid, messages=replied, drop_author=True)
            else:
                await bot.send_message(uid, message_text, parse_mode=None)
            sent += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            wait_seconds = getattr(exc, "seconds", None)
            if wait_seconds is not None:
                try:
                    await asyncio.sleep(min(max(float(wait_seconds), 1), 300))
                    if replied is not None and not message_text:
                        await bot.forward_messages(entity=uid, messages=replied, drop_author=True)
                    else:
                        await bot.send_message(uid, message_text, parse_mode=None)
                    sent += 1
                except Exception:
                    failed += 1
            else:
                failed += 1

        if index % 25 == 0 or index == len(ids):
            try:
                await status.edit(
                    f"📣 **Broadcasting...**\n"
                    f"Progress: `{index}/{len(ids)}`\n"
                    f"✅ Sent: `{sent}` | ❌ Failed: `{failed}`",
                    parse_mode="md",
                )
            except Exception:
                pass
        await asyncio.sleep(0.08)

    await status.edit(
        f"✅ **Broadcast completed**\n"
        f"👥 Total users: `{len(ids)}`\n"
        f"✅ Sent: `{sent}`\n"
        f"❌ Failed: `{failed}`",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"(?i)^/setting(?:@\w+)?$"))
async def cmd_settings(event):
    if not await check_user(event):
        return
    user_id = event.sender_id
    settings = db.get_user_settings(user_id)
    
    text = (
        "\u2699\ufe0f **User Settings Menu**\n\n"
        f"\u2022 **Caption Style:** `{settings['caption_style'].upper()}`\n"
        f"\u2022 **File Format:** `{settings['format_preference'].upper()}`\n"
        f"\u2022 **Audio Language:** `{settings['audio_language'].upper()}`\n\n"
        "Click on the buttons below to toggle your configuration:"
    )
    
    buttons = [
        [
            Button.inline("Toggle Caption Style", data=b"set|caption"),
            Button.inline("Toggle File Format", data=b"set|format")
        ],
        [
            Button.inline("Toggle Audio Language", data=b"set|audio_lang")
        ],
        [
            Button.inline("Close Menu", data=b"set|close")
        ]
    ]
    await event.reply(text, buttons=buttons, parse_mode="md")


@bot.on(events.CallbackQuery(pattern=rb"set\|(.+)"))
async def callback_settings(event):
    user_id = event.sender_id
    action = event.pattern_match.group(1).decode()
    
    if action == "close":
        await event.edit("\u274c Settings menu closed.")
        return
        
    settings = db.get_user_settings(user_id)
    
    if action == "caption":
        new_val = "standard" if settings["caption_style"] == "stylish" else "stylish"
        db.update_user_settings(user_id, "caption_style", new_val)
    elif action == "format":
        new_val = "mkv" if settings["format_preference"] == "mp4" else "mp4"
        db.update_user_settings(user_id, "format_preference", new_val)
    elif action == "audio_lang":
        languages = ["auto", "hi", "en", "ta", "te", "kn", "ml", "bn"]
        current_idx = languages.index(settings["audio_language"]) if settings["audio_language"] in languages else 0
        new_val = languages[(current_idx + 1) % len(languages)]
        db.update_user_settings(user_id, "audio_language", new_val)
        
    # Refresh settings and edit message
    settings = db.get_user_settings(user_id)
    text = (
        "\u2699\ufe0f **User Settings Menu**\n\n"
        f"\u2022 **Caption Style:** `{settings['caption_style'].upper()}`\n"
        f"\u2022 **File Format:** `{settings['format_preference'].upper()}`\n"
        f"\u2022 **Audio Language:** `{settings['audio_language'].upper()}`\n\n"
        "Click on the buttons below to toggle your configuration:"
    )
    
    buttons = [
        [
            Button.inline("Toggle Caption Style", data=b"set|caption"),
            Button.inline("Toggle File Format", data=b"set|format")
        ],
        [
            Button.inline("Toggle Audio Language", data=b"set|audio_lang")
        ],
        [
            Button.inline("Close Menu", data=b"set|close")
        ]
    ]
    await event.edit(text, buttons=buttons, parse_mode="md")


@bot.on(events.NewMessage(pattern=r"/stats"))
async def cmd_stats(event):
    if not is_admin(event.sender_id):
        await event.reply("\u26d4 This command is restricted to administrators.")
        return

    stats = db.get_stats()
    text = (
        "\U0001F4CA **Operational Statistics**\n\n"
        "\U0001F465 Unique Users: **{total_users}**\n"
        "\U0001F4E5 Received Requests: **{total_downloads}**\n"
        "\u2705 Delivered Successfully: **{completed_downloads}**\n"
        "\U0001F4E6 Total Delivered Size: **{data_served}**\n"
        "\U0001F504 Active Transfers: **{active_transfers}**\n"
    ).format(
        total_users=stats['total_users'],
        total_downloads=stats['total_downloads'],
        completed_downloads=stats['completed_downloads'],
        data_served=format_size(stats['total_data_served']),
        active_transfers=sum(active_downloads.values())
    )
    await event.reply(text, parse_mode="md")


@bot.on(events.NewMessage(pattern=r"/ban\s+(\d+)"))
async def cmd_ban(event):
    if not is_admin(event.sender_id):
        return
    target = int(event.pattern_match.group(1))
    db.ban_user(target, ban=True)
    await event.reply(f"\u2705 User `{target}` is now banned.")


@bot.on(events.NewMessage(pattern=r"/unban\s+(\d+)"))
async def cmd_unban(event):
    if not is_admin(event.sender_id):
        return
    target = int(event.pattern_match.group(1))
    db.ban_user(target, ban=False)
    await event.reply(f"\u2705 User `{target}` has been unbanned.")


@bot.on(events.NewMessage(pattern=r"(?i)^/stop(?:@\w+)?$"))
async def cmd_stop(event):
    user_id = event.sender_id
    tasks = list(active_tasks.get(user_id, set()))
    current = asyncio.current_task()
    tasks = [task for task in tasks if task is not current and not task.done()]
    if not tasks:
        await event.reply("ℹ️ कोई active download/upload नहीं चल रहा है।")
        return
    for task in tasks:
        task.cancel()
    await event.reply(f"🛑 {len(tasks)} active download/upload task(s) और batch queue रोक दी गई है।")


# =========================================
# Duration-limited recording command
# =========================================

@bot.on(events.NewMessage(pattern=r"(?is)^/record(?:@\w+)?\s+(https?://\S+)\s+(\d{1,6}:\d{2}:\d{2}|\d{1,6}:\d{2}|\d+)\s+(.+?)\s*$"))
async def record_video(event):
    """Save the first requested duration of an accessible, authorized video and upload it as a Telegram video."""
    if not await check_user(event):
        return
    if not has_paid_command_access(event.sender_id):
        await event.reply("🔒 /record is available to admins and active paid users only.")
        return
    url = event.pattern_match.group(1).strip()
    duration_text = event.pattern_match.group(2).strip()
    title = re.sub(r"\s+", " ", event.pattern_match.group(3).strip())[:180]
    if not is_valid_url(url, bot_config.get("allowed_domains", [])):
        await event.reply("❌ Please provide a valid public HTTP(S) URL.")
        return
    try:
        seconds = parse_record_duration(duration_text)
    except ValueError as exc:
        await event.reply(
            f"❌ {exc} Use `00:00:00` for the 24-hour maximum (or e.g. `01:30:00`).",
            parse_mode="md",
        )
        return

    user_id = event.sender_id
    if active_downloads.get(user_id, 0) >= MAX_CONCURRENT:
        await event.reply("⏳ Your active-session limit is reached. Please wait.")
        return
    if not has_unlimited_access(user_id):
        allowed, remaining = db.reserve_daily_tasks(user_id, 1, FREE_DAILY_TASKS)
        if not allowed:
            await event.reply("🔒 Daily free task limit reached. Check /plan for subscription.")
            return

    status = await event.reply(f"🎥 **Recording segment:** {title}\n⏱ Duration: `{duration_text}`\n🔎 Extracting metadata...", parse_mode="md")
    register_active_task(user_id)
    active_downloads[user_id] = active_downloads.get(user_id, 0) + 1
    thumb_path = None
    result = None
    record_started_at = None
    try:
        info, error = await downloader.get_info(url)
        if not info:
            await status.edit(f"❌ Could not read video metadata: `{strip_ansi(str(error))[:220]}`", parse_mode="md")
            return
        thumb_path = await download_thumbnail(info.thumbnail, downloader.output_dir, f"record_{info.video_id or user_id}")
        settings = db.get_user_settings(user_id)
        db_id = db.log_download(user_id, getattr(event.sender, "username", None) or str(user_id), url, title, f"record-{seconds}s")
        await status.edit(f"🎥 **Recording:** {title}\n⏱ Requested duration: `{duration_text}`\n⬇️ Downloading authorized video segment...", parse_mode="md")
        record_started_at = datetime.now(ZoneInfo("Asia/Kathmandu"))
        record_started = time.time()
        result = await downloader.download(
            url, quality="best",
            preferred_lang=settings.get("audio_language", "auto"),
            record_duration=seconds, record_audio_all=True,
        )
        if not result.success or not result.file_path or not os.path.isfile(result.file_path):
            db.update_download(db_id, "failed")
            await status.edit(f"❌ Recording failed: `{strip_ansi(str(result.error or 'No output file'))[:220]}`", parse_mode="md")
            return
        if not thumb_path:
            thumb_path = await make_video_thumbnail(result.file_path, downloader.output_dir, f"record_{user_id}_{int(time.time())}")
        actual_duration = min(seconds, int(info.duration or seconds)) if info.duration else seconds
        ext = os.path.splitext(result.file_path)[1].lstrip(".") or "mp4"
        safe_name = build_recording_filename(title, record_started_at or datetime.now(ZoneInfo("Asia/Kathmandu")), actual_duration, ext)
        target_path = os.path.join(downloader.output_dir, safe_name)
        if os.path.exists(target_path):
            stem, suffix = os.path.splitext(safe_name)
            target_path = os.path.join(downloader.output_dir, f"{stem}.{int(time.time())}{suffix}")
        try:
            shutil.move(result.file_path, target_path)
        except Exception:
            target_path = result.file_path
        attrs = [DocumentAttributeVideo(duration=max(1, actual_duration), w=max(1, int(info.width or 1920)), h=max(1, int(info.height or 1080)), supports_streaming=True)]
        await status.edit("☁️ **Backing up complete recording to Google Drive...**", parse_mode="md")
        db.update_download(db_id, "completed", result.file_size)
        await deliver_recording(
            event, target_path, safe_name, title, format_duration(actual_duration), result.file_size,
            thumb=thumb_path, attributes=attrs, status=status,
        )
        target_path = None  # retained until the scheduled three-hour cleanup
    except Exception as exc:
        logger.exception("Record command failed")
        await status.edit(f"❌ Record failed: `{strip_ansi(str(exc))[:220]}`", parse_mode="md")
    finally:
        if thumb_path:
            cleanup_file(thumb_path)
        active_downloads[user_id] = max(0, active_downloads.get(user_id, 1) - 1)
        unregister_active_task(user_id)




# =========================================
# M3U playlist parsing helpers
# =========================================

def parse_m3u_channels(content: str, base_url: str) -> list[tuple]:
    """Parse M3U/M3U8 EXTINF entries into (name, URL, headers, group) records."""
    channels = []
    pending_name = None
    pending_group = ""
    pending_headers = {}
    for raw in content.replace("\r", "").split("\n"):
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            meta = line[len("#EXTINF:"):]
            # A malformed user-agent attribute can contain commas; in that case
            # the actual channel label is the final comma-delimited field.
            parts = meta.rsplit(",", 1) if ("Mozilla/" in meta or "Chrome/" in meta) else meta.split(",", 1)
            pending_name = (parts[-1].strip().strip('"') if len(parts) > 1 else "Unnamed channel") or "Unnamed channel"
            group_match = re.search(r'group-title="([^"]*)"', meta, re.I)
            pending_group = group_match.group(1).strip() if group_match else ""
            pending_headers = {}
            continue
        if line.startswith("#EXTVLCOPT:"):
            option = line.split(":", 1)[1]
            if "=" in option:
                key, value = option.split("=", 1)
                key = key.strip().lower()
                value = value.strip()
                if key in ("http-user-agent", "http-referrer", "http-referer"):
                    pending_headers["User-Agent" if key == "http-user-agent" else "Referer"] = value
            continue
        if line.startswith("#EXTHTTP:"):
            try:
                import json
                extra = json.loads(line.split(":", 1)[1])
                if isinstance(extra, dict):
                    pending_headers.update({str(k): str(v) for k, v in extra.items()})
            except Exception:
                pass
            continue
        if line.startswith("#"):
            continue
        if pending_name is not None:
            stream_url = urljoin(base_url, line)
            headers = "\r\n".join(f"{k}: {v}" for k, v in pending_headers.items())
            channels.append((pending_name[:250], stream_url, headers, pending_group[:120]))
            pending_name = None
            pending_group = ""
            pending_headers = {}
    return channels


def fetch_m3u_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PlaylistReader/1.0)"})
    with urllib.request.urlopen(request, timeout=35) as response:
        raw = response.read(30 * 1024 * 1024 + 1)
    if len(raw) > 30 * 1024 * 1024:
        raise RuntimeError("M3U playlist is larger than the 30 MB import limit.")
    return raw.decode("utf-8-sig", errors="replace")


# =========================================
# Admin playlist library commands
# =========================================

@bot.on(events.NewMessage(pattern=r"(?is)^/addplaylist(?:@\w+)?\s+(https?://\S+)\s*$"))
async def admin_add_playlist(event):
    if not is_admin(event.sender_id):
        await event.reply("⛔ This command is for admins only.")
        return
    url = event.pattern_match.group(1).strip()
    if not is_valid_url(url):
        await event.reply("❌ Please provide a valid public playlist URL.")
        return
    status = await event.reply("🔎 Reading playlist and importing channels...")
    try:
        # M3U/M3U8 URLs are indexed as individual channels, not passed to yt-dlp
        # as a generic video playlist.
        is_m3u = urlparse(url).path.lower().endswith((".m3u", ".m3u8")) or "m3u" in url.lower()
        m3u_text = None
        try:
            m3u_text = await asyncio.to_thread(fetch_m3u_text, url)
        except Exception:
            if is_m3u:
                raise
            logger.info("Direct M3U read failed; trying yt-dlp playlist extraction for %s", url)
        if m3u_text is not None and ("#EXTM3U" in m3u_text[:4096].upper() or is_m3u):
            channels = parse_m3u_channels(m3u_text, url)
            if not channels:
                raise RuntimeError("No #EXTINF channel entries were found in this M3U file.")
            title = urlparse(url).hostname or "M3U Playlist"
            playlist_id = db.save_playlist(title, url, event.sender_id)
            count = db.replace_playlist_channels(playlist_id, channels)
            total_channels = db.count_channels()
            await status.edit(
                f"✅ **Playlist Added!**\n📚 Name: `{title}`\n🆔 Playlist ID: `{playlist_id}`\n"
                f"📺 Channels in URL: `{len(channels)}`\n📡 Total Channels: `{total_channels}`\n🔗 {url}\n\n"
                "Search channels with `/p Nick`, then record with `/rec CHANNEL_ID 00:00:10 Title`.",
                parse_mode="md", link_preview=False,
            )
            return

        def _read_playlist():
            opts = {"quiet": True, "no_warnings": True, "skip_download": True,
                    "extract_flat": "in_playlist", "noplaylist": False}
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=False)
        info = await asyncio.to_thread(_read_playlist)
        if not info:
            raise RuntimeError("The playlist extractor returned no information.")
        title = str(info.get("title") or info.get("playlist_title") or "Saved Playlist").strip()[:180]
        playlist_id = db.save_playlist(title, url, event.sender_id)
        await status.edit(
            f"✅ **Playlist saved successfully!**\n📚 Name: `{title}`\n🆔 Playlist ID: `{playlist_id}`\n🔗 {url}\n\n"
            "Search it with `/p Nick`, then record it with `/rec PLAYLIST_ID 00:00:10 Title`.",
            parse_mode="md", link_preview=False,
        )
    except Exception as exc:
        logger.exception("Admin addplaylist failed")
        await status.edit(f"❌ Could not add playlist: `{strip_ansi(str(exc))[:250]}`", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"(?is)^/p(?:@\w+)?\s+(.+?)\s*$"))
async def admin_search_playlists(event):
    if not has_paid_command_access(event.sender_id):
        await event.reply("🔒 /p is available to admins and active paid users only.")
        return
    query = event.pattern_match.group(1).strip()
    channels = db.search_channels(query, limit=150)
    if channels:
        lines = [f"🔎 **Channels matching `{query}`**\n"]
        for channel_id, name, stream_url, group_title, playlist_title in channels:
            suffix = f" [{group_title}]" if group_title else ""
            lines.append(f"🆔 `{channel_id}` — {name}{suffix}")
        lines.append("\n💡 Use `/rec CHANNEL_ID 00:00:10 Title` to record.")
        # Split into Telegram-safe messages without cutting a channel line.
        page, pages = [], []
        for line in lines:
            if sum(len(x) + 1 for x in page) + len(line) > 3500 and page:
                pages.append("\n".join(page)); page = []
            page.append(line)
        if page:
            pages.append("\n".join(page))
        for i, page_text in enumerate(pages, 1):
            prefix = f"📄 Page {i}/{len(pages)}\n" if len(pages) > 1 else ""
            await event.reply(prefix + page_text, parse_mode="md", link_preview=False)
        return

    rows = db.search_playlists(query)
    if not rows:
        rows = db.list_saved_playlists(limit=50)
    if not rows:
        await event.reply(f"🔎 No channels or saved playlists found for `{query}`. Use `/addplaylist URL` first.", parse_mode="md")
        return
    lines = [f"📚 **Saved playlists matching `{query}`**\n"]
    for playlist_id, title, url, created_at in rows:
        lines.append(f"🆔 `{playlist_id}` — **{title}**\n{url}")
    await event.reply("\n\n".join(lines)[:3900], parse_mode="md", link_preview=False)


# =========================================
# Admin playlist recording command
# =========================================

def parse_record_duration(value: str) -> int:
    """Parse duration; 0 / 00:00:00 means record up to the 24-hour hard limit."""
    try:
        parts = [int(part) for part in value.split(":")]
    except (TypeError, ValueError):
        raise ValueError("Invalid duration. Use HH:MM:SS, MM:SS, or seconds.")

    if len(parts) == 3:
        hours, minutes, seconds = parts
        if minutes > 59 or seconds > 59:
            raise ValueError("Invalid HH:MM:SS duration.")
        total = hours * 3600 + minutes * 60 + seconds
    elif len(parts) == 2:
        minutes, seconds = parts
        if seconds > 59:
            raise ValueError("Invalid MM:SS duration.")
        total = minutes * 60 + seconds
    elif len(parts) == 1:
        total = parts[0]
    else:
        raise ValueError("Invalid duration.")

    if total < 0 or total > 86400:
        raise ValueError("Maximum recording duration is 24 hours (24:00:00).")
    return 86400 if total == 0 else total


async def probe_media_duration(file_path: str, fallback: int = 0) -> int:
    """Measure the real media duration; never substitute playlist metadata.

    Returning a metadata fallback here can make a short recording appear to be
    several hours long in Telegram. A failed probe is therefore an error, not
    permission to label the file with the requested duration.
    """
    if not os.path.isfile(file_path):
        raise RuntimeError("Recording file is missing; cannot verify its duration.")
    if not shutil.which("ffprobe"):
        raise RuntimeError("ffprobe is required to verify recording duration. Install the FFmpeg package with ffprobe.")
    try:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", file_path,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        raw = out.decode("utf-8", "replace").strip()
        if proc.returncode != 0 or not raw:
            detail = err.decode("utf-8", "replace")[-300:]
            raise RuntimeError("Could not verify the actual recording duration. " + detail)
        measured = float(raw)
        if measured <= 0:
            raise RuntimeError("The recorded file has no measurable video duration.")
        return int(round(measured))
    except asyncio.TimeoutError as exc:
        raise RuntimeError("Duration verification timed out; refusing to report an unverified duration.") from exc
    except (ValueError, OSError) as exc:
        raise RuntimeError(f"Could not read the actual recording duration: {exc}") from exc


async def concat_recording_segments(segment_paths: list[str], output_path: str) -> str:
    """Join sequential playlist captures into one continuous MP4 file."""
    if len(segment_paths) == 1:
        return segment_paths[0]
    list_path = output_path + ".concat.txt"
    def quote_concat(path: str) -> str:
        return path.replace("'", "'\\''")
    with open(list_path, "w", encoding="utf-8") as handle:
        for path in segment_paths:
            handle.write("file '" + quote_concat(os.path.abspath(path)) + "'\n")
    try:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
               "-i", list_path, "-c", "copy", "-movflags", "+faststart", output_path]
        proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) < 1024:
            cleanup_file(output_path)
            # Fallback re-encode if playlist entries use slightly different stream parameters.
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
                   "-i", list_path, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                   "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", output_path]
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await proc.communicate()
            if proc.returncode != 0 or not os.path.isfile(output_path) or os.path.getsize(output_path) < 1024:
                detail = (err or b"").decode("utf-8", "replace")[-600:]
                raise RuntimeError("Could not join playlist recording segments. " + detail)
        return output_path
    finally:
        cleanup_file(list_path)


@bot.on(events.NewMessage(pattern=r"(?is)^/rec(?:@\w+)?\s+(\d+)\s+(\d{1,6}:\d{2}:\d{2}|\d{1,6}:\d{2}|\d+)\s+(.+?)\s*$"))
async def admin_record_playlist_video(event):
    """Record consecutive saved-playlist entries until the requested duration is reached."""
    if not has_paid_command_access(event.sender_id):
        await event.reply("🔒 /rec is available to admins and active paid users only.")
        return

    playlist_id_text = event.pattern_match.group(1).strip()
    duration_text = event.pattern_match.group(2).strip()
    title = re.sub(r"\s+", " ", event.pattern_match.group(3).strip())[:180]
    try:
        playlist_id = int(playlist_id_text)
        seconds = parse_record_duration(duration_text)
    except ValueError as exc:
        await event.reply(f"❌ {exc} Example: `/rec 5432 00:00:10 Nickhd`", parse_mode="md")
        return

    channel = db.get_channel_by_id(playlist_id)
    playlist = db.get_playlist_by_id(playlist_id) if not channel else None
    if channel:
        _, channel_title, channel_url, channel_headers, channel_group, playlist_title = channel
        playlist_url = channel_url
        is_channel_recording = True
    elif playlist:
        _, playlist_title, playlist_url, _ = playlist
        channel_title = title
        channel_headers = ""
        is_channel_recording = False
    else:
        await event.reply(f"❌ Channel/Playlist ID `{playlist_id}` was not found. Use `/p Nick` to search channels.", parse_mode="md")
        return

    if not shutil.which("ffmpeg"):
        await event.reply("❌ FFmpeg is required for /rec. Install FFmpeg and restart the bot.")
        return

    user_id = event.sender_id
    if active_downloads.get(user_id, 0) >= MAX_CONCURRENT:
        await event.reply("⏳ Your active-session limit is reached. Please wait.")
        return

    status = await event.reply(
        f"🔎 **Opening {'channel' if is_channel_recording else 'saved playlist'}...**\n📚 Source: `{playlist_title}`\n🆔 ID: `{playlist_id}`\n"
        f"⏱ Requested recording: `{duration_text}`",
        parse_mode="md",
    )
    register_active_task(user_id)
    active_downloads[user_id] = active_downloads.get(user_id, 0) + 1
    thumb_path = target_path = None
    db_id = None
    record_started_at = datetime.now(ZoneInfo("Asia/Kathmandu"))
    try:
        if is_channel_recording:
            # Live M3U streams are captured directly with FFmpeg for the exact
            # requested wall-clock duration; yt-dlp download_ranges is VOD-only.
            safe_stem = re.sub(r"[^A-Za-z0-9._-]+", ".", title).strip("._")[:100] or f"channel_{playlist_id}"
            target_path = os.path.join(downloader.output_dir, f"{safe_stem}.{int(time.time())}.mp4")
            ffmpeg_cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-rw_timeout", "15000000",
                "-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", "5",
            ]
            if channel_headers:
                ffmpeg_cmd += ["-headers", channel_headers.rstrip("\r\n") + "\r\n"]
            ffmpeg_cmd += [
                "-i", playlist_url, "-t", str(seconds),
                "-map", "0:v:0?", "-map", "0:a?",
                # Keep all available audio tracks (including alternate languages)
                # as separate selectable tracks in compatible media players.
                "-c", "copy", "-movflags", "+faststart", target_path,
            ]
            await status.edit(f"🔴 **Recording live channel...**\n📺 `{channel_title}`\n⏱ `{duration_text}`", parse_mode="md")
            record_started_at = datetime.now(ZoneInfo("Asia/Kathmandu"))
            proc = await asyncio.create_subprocess_exec(*ffmpeg_cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            try:
                _, ffmpeg_err = await asyncio.wait_for(proc.communicate(), timeout=seconds + 90)
            except asyncio.TimeoutError:
                proc.kill(); await proc.communicate()
                raise RuntimeError("FFmpeg recording timed out.")
            if proc.returncode != 0 or not os.path.isfile(target_path) or os.path.getsize(target_path) < 1024:
                detail = (ffmpeg_err or b"").decode("utf-8", "replace")[-500:]
                raise RuntimeError("Could not record this channel stream. " + detail)
            info = VideoInfo(title=channel_title, duration=seconds, url=playlist_url, webpage_url=playlist_url, video_id=f"channel_{playlist_id}")
            video_url = playlist_url
            db_id = db.log_download(user_id, getattr(event.sender, "username", None) or str(user_id), video_url, title, f"channel-record-{seconds}s")
            thumb_path = await make_video_thumbnail(target_path, downloader.output_dir, f"channel_rec_{playlist_id}_{user_id}")
            result = DownloadResult(success=True, file_path=target_path, file_size=os.path.getsize(target_path), title=title)
        else:
            def _extract_playlist():
                opts = {"quiet": True, "no_warnings": True, "skip_download": True,
                        "extract_flat": "in_playlist", "noplaylist": False}
                with yt_dlp.YoutubeDL(opts) as ydl:
                    return ydl.extract_info(playlist_url, download=False)

            playlist_info = await asyncio.to_thread(_extract_playlist)
            entries = [entry for entry in (playlist_info or {}).get("entries", []) if entry]
            if not entries:
                raise RuntimeError("No playable videos were found in this saved playlist.")

            settings = db.get_user_settings(user_id)
            db_id = db.log_download(
                user_id, getattr(event.sender, "username", None) or str(user_id),
                playlist_url, title, f"playlist-record-{seconds}s",
            )
            record_started_at = datetime.now(ZoneInfo("Asia/Kathmandu"))
            remaining = seconds
            segment_paths = []
            segment_durations = []
            first_info = None
            skipped_errors = []
            await status.edit(
                f"🎬 **Recording playlist entries...**\n📚 `{playlist_title}`\n"
                f"🎬 `{title}`\n⏱ Requested: `{duration_text}`\n📚 Playlist items: `{len(entries)}`",
                parse_mode="md",
            )

            try:
                for entry_index, entry in enumerate(entries, 1):
                    if remaining <= 1:
                        break
                    candidate_url = entry.get("webpage_url") or entry.get("original_url") or entry.get("url")
                    if candidate_url and not str(candidate_url).startswith(("http://", "https://")):
                        video_id = entry.get("id") or candidate_url
                        extractor = str(entry.get("ie_key") or entry.get("extractor_key") or "").lower()
                        if "youtube" in extractor or "youtube" in playlist_url.lower():
                            candidate_url = f"https://www.youtube.com/watch?v={video_id}"
                    if not candidate_url:
                        skipped_errors.append("Playlist item did not contain a video URL.")
                        continue

                    candidate_info, candidate_error = await downloader.get_info(candidate_url)
                    if not candidate_info:
                        skipped_errors.append(str(candidate_error or "Metadata unavailable"))
                        continue
                    if first_info is None:
                        first_info = candidate_info
                        thumb_path = await download_thumbnail(
                            candidate_info.thumbnail, downloader.output_dir,
                            f"playlist_rec_{playlist_id}_{candidate_info.video_id or user_id}",
                        )

                    known_duration = int(candidate_info.duration or 0)
                    segment_limit = min(remaining, known_duration) if known_duration > 0 else remaining
                    await status.edit(
                        f"⬇️ **Recording playlist item {entry_index}/{len(entries)}...**\n"
                        f"📚 `{playlist_title}`\n🎬 `{candidate_info.title or title}`\n"
                        f"⏱ Remaining: `{format_duration(remaining)}`",
                        parse_mode="md",
                    )
                    segment_result = await downloader.download(
                        candidate_url, quality="best",
                        preferred_lang=settings.get("audio_language", "auto"),
                        record_duration=max(1, segment_limit), record_audio_all=True,
                    )
                    if not segment_result.success or not segment_result.file_path or not os.path.isfile(segment_result.file_path):
                        skipped_errors.append(str(segment_result.error or "Download failed"))
                        continue

                    measured = await probe_media_duration(segment_result.file_path, segment_limit)
                    if measured <= 0:
                        cleanup_file(segment_result.file_path)
                        skipped_errors.append("Could not determine the downloaded playlist item's duration.")
                        continue
                    if measured > remaining:
                        trimmed_path = segment_result.file_path + ".trim.mp4"
                        trim_cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", segment_result.file_path,
                                    "-t", str(remaining), "-c", "copy", "-movflags", "+faststart", trimmed_path]
                        trim_proc = await asyncio.create_subprocess_exec(*trim_cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
                        await trim_proc.communicate()
                        if trim_proc.returncode == 0 and os.path.isfile(trimmed_path):
                            cleanup_file(segment_result.file_path)
                            segment_result.file_path = trimmed_path
                            measured = await probe_media_duration(trimmed_path, remaining)
                    segment_paths.append(segment_result.file_path)
                    segment_durations.append(min(measured, remaining))
                    remaining -= min(measured, remaining)

                if not segment_paths:
                    detail = skipped_errors[-1] if skipped_errors else "No accessible playlist item could be recorded."
                    raise RuntimeError(f"Playlist recording failed. {detail}")
                actual_duration = sum(segment_durations)
                if remaining > 30:
                    raise RuntimeError(
                        f"Playlist ended before the requested duration. Captured {format_duration(actual_duration)} "
                        f"of {duration_text}. Add more playlist videos or use a live channel ID for continuous recording."
                    )

                ext = os.path.splitext(segment_paths[0])[1].lstrip(".") or "mp4"
                merged_path = os.path.join(downloader.output_dir, f"playlist_capture_{playlist_id}_{int(time.time())}.mp4")
                joined_path = await concat_recording_segments(segment_paths, merged_path)
                for segment_path in segment_paths:
                    if os.path.abspath(segment_path) != os.path.abspath(joined_path):
                        cleanup_file(segment_path)
                result = DownloadResult(
                    success=True, file_path=joined_path,
                    file_size=os.path.getsize(joined_path), title=title,
                )
                info = first_info
            except Exception:
                for segment_path in segment_paths:
                    cleanup_file(segment_path)
                raise

        if not result.success or not result.file_path or not os.path.isfile(result.file_path):
            raise RuntimeError(result.error or "No recorded video file was created.")

        if not thumb_path:
            thumb_path = await make_video_thumbnail(result.file_path, downloader.output_dir, f"playlist_rec_{user_id}_{int(time.time())}")

        if is_channel_recording:
            actual_duration = await probe_media_duration(result.file_path, seconds)
            if actual_duration + 5 < seconds:
                raise RuntimeError(
                    f"The stream ended early: recorded {format_duration(actual_duration)} of {duration_text}. "
                    "A finite/ended stream cannot provide the full requested duration."
                )
        # Verify the finished file itself after concatenation. This catches
        # truncated playlist captures (for example, 20 minutes labelled as 3h).
        actual_duration = await probe_media_duration(result.file_path, 0)
        if actual_duration + 30 < seconds:
            raise RuntimeError(
                f"Recording is shorter than requested: actual {format_duration(actual_duration)}, "
                f"requested {duration_text}. The playlist/source may have ended or skipped entries; "
                "the bot will not label a short file as a longer recording."
            )
        # Use the measured final-file duration for filename and Telegram metadata.
        ext = os.path.splitext(result.file_path)[1].lstrip(".") or "mp4"
        safe_name = build_recording_filename(title, record_started_at or datetime.now(ZoneInfo("Asia/Kathmandu")), actual_duration, ext)
        target_path = os.path.join(downloader.output_dir, safe_name)
        if os.path.exists(target_path):
            stem, suffix = os.path.splitext(safe_name)
            target_path = os.path.join(downloader.output_dir, f"{stem}.{int(time.time())}{suffix}")
        try:
            shutil.move(result.file_path, target_path)
        except Exception:
            target_path = result.file_path

        attrs = [DocumentAttributeVideo(
            duration=max(1, actual_duration),
            w=max(1, int(info.width or 1920)),
            h=max(1, int(info.height or 1080)),
            supports_streaming=True,
        )]
        await status.edit("☁️ **Backing up complete recording to Google Drive...**", parse_mode="md")
        db.update_download(db_id, "completed", result.file_size)
        await deliver_recording(
            event, target_path, safe_name, title, format_duration(actual_duration), result.file_size,
            thumb=thumb_path, attributes=attrs, status=status,
        )
        target_path = None  # retained by the three-hour cleanup task
    except Exception as exc:
        logger.exception("/rec playlist command failed")
        if db_id:
            db.update_download(db_id, "failed")
        await status.edit(f"❌ Record failed: `{strip_ansi(str(exc))[:250]}`", parse_mode="md")
    finally:
        if target_path and not os.path.isfile(target_path):
            target_path = None
        if thumb_path:
            cleanup_file(thumb_path)
        active_downloads[user_id] = max(0, active_downloads.get(user_id, 1) - 1)
        unregister_active_task(user_id)


# =========================================
# Explicit /link URL command
# =========================================

@bot.on(events.NewMessage(pattern=r"(?is)^/link(?:@\w+)?\s+(https?://\S+)\s*$"))
async def cmd_link(event):
    """Download a supplied URL through the normal quality menu and saved cookies.txt."""
    if not await check_user(event):
        return
    url = event.pattern_match.group(1).strip().rstrip(".,)")
    if not is_valid_url(url, bot_config.get("allowed_domains", [])):
        await event.reply("❌ Please provide a valid public HTTP/HTTPS URL.")
        return
    user_id = int(event.sender_id)
    if active_downloads.get(user_id, 0) >= MAX_CONCURRENT:
        await event.reply(f"⏳ Your active-session limit is {MAX_CONCURRENT}. Please wait.")
        return
    if not has_unlimited_access(user_id):
        allowed, remaining = db.reserve_daily_tasks(user_id, 1, FREE_DAILY_TASKS)
        if not allowed:
            await event.reply(
                "🔒 **You haven't subscribed yet.**\n\n"
                "Your 2 free tasks for today are used. Check /plan and contact the owner to get a subscription.",
                parse_mode="md",
            )
            return
    await process_one_url(event, url, user_id)


# =========================================
# Main Link Parser Interaction
# =========================================

@bot.on(events.NewMessage(pattern=r"(?is)^/batch(?:@\w+)?(?:\s+)(https?://\S+)\s*$"))
async def batch_playlist(event):
    """Sequential batch processing for user-owned or otherwise authorized playlists.

    Playlist extraction is flat (no media downloaded during discovery); each entry
    is then independently checked and downloaded through the existing downloader.
    DRM-protected or otherwise inaccessible entries fail normally and are skipped.
    """
    if not await check_user(event):
        return
    if not has_paid_command_access(event.sender_id):
        await event.reply("🔒 /batch is available to admins and active paid users only.")
        return
    raw_playlist_arg = event.pattern_match.group(1).strip()
    range_match = re.match(r"^(https?://.+?)(?:\*(\d+)\*(\d+))?$", raw_playlist_arg)
    if not range_match:
        await event.reply("❌ Invalid playlist URL/range. Example: `/batch https://youtube.com/playlist?list=ID*1*10`", parse_mode="md")
        return
    url = range_match.group(1).strip()
    range_start = int(range_match.group(2) or 1)
    range_end = int(range_match.group(3) or 0)
    if range_end and (range_start < 1 or range_end < range_start):
        await event.reply("❌ Invalid playlist range. Example: `*1*10` or `*11*20`.")
        return
    queued = getattr(bot, "_batch_queue", {}).pop(event.sender_id, None)
    if queued and queued.get("url") == url:
        event._batch_quality = queued.get("quality", "best")
    if not is_valid_url(url, bot_config.get("allowed_domains", [])):
        await event.reply("❌ Please provide a valid public HTTP(S) playlist URL.")
        return

    user_id = event.sender_id
    if active_downloads.get(user_id, 0) >= MAX_CONCURRENT:
        await event.reply(f"⏳ Your active-session limit is {MAX_CONCURRENT}. Please wait.")
        return

    configured_max = max(1, min(int(dl_config.get("max_batch_items", 20)), 100))
    max_items = (range_end - range_start + 1) if range_end else configured_max
    status = await event.reply("🔎 **Reading playlist entries in safe 10-video ranges...**", parse_mode="md")

    def _extract_playlist():
        results = []
        seen_urls = set()
        first_info = None
        # YouTube playlist range requests are capped at 10 items. Fetch each
        # consecutive window separately instead of requesting e.g. 1:20 at once.
        window_start = range_start
        final_index = range_start + max_items - 1
        while window_start <= final_index:
            window_end = min(window_start + 9, final_index)
            opts = downloader._get_base_opts(url)
            opts.update({
                "noplaylist": False,
                "extract_flat": "in_playlist",
                "skip_download": True,
                "ignoreerrors": True,
                "lazy_playlist": False,
                "extractor_retries": 5,
                "playlist_items": f"{window_start}:{window_end}",
            })
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if not info:
                if not results:
                    return [], "No playlist information returned."
                break
            if first_info is None:
                first_info = info
            entries = info.get("entries")
            if entries is None:
                if not results:
                    return [], "This URL did not return a playlist."
                break
            added_this_window = 0
            for entry in entries:
                if not entry:
                    continue
                entry_url = entry.get("webpage_url") or entry.get("original_url") or entry.get("url")
                if entry_url and not str(entry_url).startswith(("http://", "https://")):
                    ie_key = (entry.get("ie_key") or entry.get("extractor_key") or "").lower()
                    entry_id = entry.get("id") or entry_url
                    if "youtube" in ie_key or "youtube" in str(entry.get("url", "")).lower() or "youtube.com" in url:
                        entry_url = "https://www.youtube.com/watch?v=" + str(entry_id)
                    elif str(entry_url).startswith("//"):
                        entry_url = "https:" + str(entry_url)
                    else:
                        entry_url = urljoin(url, str(entry_url))
                if entry_url:
                    normalized_url = str(entry_url)
                    if normalized_url not in seen_urls:
                        results.append((normalized_url, str(entry.get("title") or "Video")))
                        seen_urls.add(normalized_url)
                        added_this_window += 1
                if len(results) >= max_items:
                    break
            if added_this_window == 0 or len(entries) < (window_end - window_start + 1):
                break
            window_start = window_end + 1
        return results, None

    try:
        if queued and queued.get("url") == url:
            entries, extract_error = queued.get("entries", []), None
        else:
            entries, extract_error = await asyncio.to_thread(_extract_playlist)
    except Exception as exc:
        logger.exception("Playlist extraction failed")
        raw_error = strip_ansi(str(exc))[:350]
        low_error = raw_error.lower()
        if "unsupported url" in low_error:
            hint = ("This page is not supported by yt-dlp. A normal webpage URL is not always a playlist; "
                    "the site needs a supported extractor. This bot will not scrape protected/copyrighted OTT pages.")
        elif "sign in to confirm" in low_error or "not a bot" in low_error:
            hint = ("YouTube requires a fresh Netscape-format youtube_cookies.txt from your own logged-in browser. "
                    "Put it in the configured cookies folder, restart the bot, and update yt-dlp. Cookies do not bypass DRM or access restrictions.")
        else:
            hint = "Check the playlist URL, update yt-dlp, and confirm the site permits downloading."
        await status.edit(
            f"❌ **Playlist could not be read.**\n`{raw_error}`\n\n💡 {hint}",
            parse_mode="md",
        )
        return

    if extract_error or not entries:
        if get_source_tag(url) == "SONYLIV":
            await status.edit(
                "❌ **SonyLIV show page did not provide a downloadable playlist.**\n\n"
                "This `/shows/...` page is a series landing page, not necessarily an episode playlist exposed by yt-dlp. "
                "Send an individual episode URL or a season/playlist URL that the extractor can read. "
                "The bot cannot bypass login, regional restrictions, or DRM."
            )
        else:
            await status.edit("❌ " + (extract_error or "No downloadable entries found."))
        return

    skipped_metadata = 0
    if not (queued and queued.get("url") == url):
        # Preflight each playlist entry once. Only entries with readable metadata
        # are offered for download; failed entries are reported instead of leaving
        # the user stuck at "Starting sequential downloads...".
        detected = set()
        metadata_cache = {}
        metadata_failures = []
        original_count = len(entries)
        for scan_index, (item_url, listed_title) in enumerate(entries, 1):
            try:
                await status.edit(
                    f"📃 **Playlist detected: {original_count} videos**\n"
                    f"🔎 Checking episode {scan_index}/{original_count}: {listed_title[:70]}\n"
                    "⏳ Checking available formats...",
                    parse_mode="md",
                )
            except Exception:
                pass
            try:
                meta, meta_err = await asyncio.wait_for(downloader.get_info(item_url), timeout=90)
            except asyncio.TimeoutError:
                meta, meta_err = None, "Metadata check timed out after 90 seconds."
            except Exception as scan_exc:
                meta, meta_err = None, str(scan_exc)
            if meta:
                metadata_cache[item_url] = meta
                detected.update(fmt.get("label") for fmt in meta.formats if fmt.get("label"))
            else:
                reason = strip_ansi(str(meta_err or "Unknown metadata error"))[:220]
                metadata_failures.append((listed_title, reason))
                logger.warning("Batch preflight failed for %s: %s", item_url, reason)

        skipped_metadata = len(metadata_failures)
        entries = [(item_url, title) for item_url, title in entries if item_url in metadata_cache]
        if not entries:
            reasons = "\n".join(f"• {title[:55]}: {reason}" for title, reason in metadata_failures[:4])
            sony_hint = (
                "\n\nSonyLIV `/shows/...` links are series pages. If SonyLIV/yt-dlp does not expose episode URLs, "
                "send a supported individual episode or season playlist URL. DRM/login restrictions cannot be bypassed."
                if get_source_tag(url) == "SONYLIV" else ""
            )
            await status.edit(
                f"❌ **No playlist episodes had readable video metadata.**\n"
                f"Checked: {original_count} | Ready: 0 | Failed: {skipped_metadata}\n\n"
                f"{reasons or 'The extractor returned no usable episode metadata.'}{sony_hint}",
                parse_mode="md",
            )
            return

        quality_options = sorted(detected, key=lambda q: int(q[:-1]) if q[:-1].isdigit() else 0, reverse=True)
        if not quality_options:
            quality_options = ["best"]
        qbuttons = [[Button.inline(f"🎞 {q}", data=f"batchq|{q}".encode())] for q in quality_options[:8]]
        qbuttons.append([Button.inline("🏆 Best available", data=b"batchq|best")])
        skip_note = f"\n⚠️ Skipped before download: {skipped_metadata}" if skipped_metadata else ""
        first_url, first_title = entries[0]
        first_info = metadata_cache.get(first_url)
        # Use the real thumbnail extracted from the first playable item, matching
        # the single-link quality menu. Never substitute an unrelated poster.
        preview_thumb = None
        if first_info and first_info.thumbnail:
            try:
                preview_thumb = await download_thumbnail(
                    first_info.thumbnail, downloader.output_dir,
                    first_info.video_id or "batch_preview",
                )
            except Exception as thumb_exc:
                logger.warning("Batch preview thumbnail unavailable: %s", thumb_exc)

        quality_caption = (
            f"🎬 **{(first_info.title if first_info else first_title)[:120]}**\n\n"
            f"📃 **Playlist detected:** {original_count} videos\n"
            f"✅ Ready: {len(entries)} | ❌ Metadata failed: {skipped_metadata}\n"
            f"🎞 **Available qualities:** {', '.join(quality_options[:8]) or 'Best available'}"
            f"{skip_note}\n\n"
            "👇 **Choose a quality to start automatic sequential downloading and uploading.**"
        )
        prompt = None
        try:
            if preview_thumb and os.path.isfile(preview_thumb):
                prompt = await bot.send_file(
                    event.chat_id, file=preview_thumb, caption=quality_caption,
                    buttons=qbuttons, parse_mode="md",
                )
                try:
                    await status.delete()
                except Exception:
                    pass
            else:
                prompt = await status.edit(quality_caption, buttons=qbuttons, parse_mode="md")
        except Exception as preview_exc:
            logger.warning("Could not send batch thumbnail quality menu: %s", preview_exc)
            prompt = await status.edit(quality_caption, buttons=qbuttons, parse_mode="md")
        finally:
            if preview_thumb:
                cleanup_file(preview_thumb)

        if not hasattr(bot, "_pending_batches"):
            bot._pending_batches = {}
        bot._pending_batches[prompt.id] = {
            "url": url, "entries": entries, "user_id": user_id,
            "metadata_cache": metadata_cache, "skipped_metadata": skipped_metadata,
        }
        return

    await process_batch_queue(
        event, url, entries, (queued or {}).get("quality", "best"), status,
        metadata_cache=(queued or {}).get("metadata_cache"),
        skipped_metadata=(queued or {}).get("skipped_metadata", 0),
    )

async def process_batch_queue(event, url, entries, quality, status, metadata_cache=None, skipped_metadata=0):
    user_id = event.sender_id
    count = len(entries)
    if not count:
        await status.edit("❌ No episodes are ready to download. Send a supported episode or playlist URL.")
        return

    try:
        if not has_unlimited_access(user_id):
            allowed, remaining = db.reserve_daily_tasks(user_id, count, FREE_DAILY_TASKS)
            if not allowed:
                await status.edit(
                    f"🔒 **Daily task limit reached.**\n"
                    f"Ready episodes: {count} | Free tasks remaining: {remaining}\n"
                    "Check /plan or contact the owner for a paid plan.",
                    parse_mode="md",
                )
                return

        await status.edit(
            f"📃 **Playlist ready: {count} videos**\n"
            f"🎞 Quality: {quality}\n"
            f"⏭ Skipped at metadata check: {skipped_metadata}\n"
            "📥 Starting sequential downloads...",
            parse_mode="md",
        )
    except Exception as setup_exc:
        logger.exception("Batch setup failed for user %s", user_id)
        try:
            await status.edit(f"❌ Batch could not start: `{strip_ansi(str(setup_exc))[:250]}`", parse_mode="md")
        except Exception:
            pass
        return

    register_active_task(user_id)
    active_downloads[user_id] = active_downloads.get(user_id, 0) + 1
    completed = failed = 0
    settings = db.get_user_settings(user_id)
    try:
        for index, (item_url, listed_title) in enumerate(entries, 1):
            dl_id = None
            thumb_path = None
            target_path = None
            try:
                await status.edit(
                    f"📃 **Playlist: {count} ready videos**\n"
                    f"▶️ Episode {index}/{count}: {listed_title[:70]}\n"
                    "🔎 Preparing download...\n"
                    f"✅ Completed: {completed} | ❌ Failed: {failed}",
                    parse_mode="md",
                )
                info = (metadata_cache or {}).get(item_url)
                err = None
                if not info:
                    try:
                        info, err = await asyncio.wait_for(downloader.get_info(item_url), timeout=90)
                    except asyncio.TimeoutError:
                        err = "Metadata check timed out after 90 seconds."
                if not info:
                    failed += 1
                    reason = strip_ansi(str(err or "No metadata returned"))[:180]
                    logger.warning("Batch metadata failed for %s: %s", item_url, reason)
                    await status.edit(
                        f"📃 **Playlist processing**\n▶️ Episode {index}/{count} — metadata failed\n"
                        f"❌ Reason: `{reason}`\n✅ Completed: {completed} | ❌ Failed: {failed}\n"
                        f"⏳ Remaining: {count-index}", parse_mode="md")
                    continue

                episode_started = time.time()
                dl_id = db.log_download(user_id, getattr(event.sender, "username", None) or str(user_id), item_url, info.title, quality)
                thumb_path = await download_thumbnail(info.thumbnail, downloader.output_dir, info.video_id or f"batch_{index}")
                await status.edit(
                    f"📥 **Downloading episode {index}/{count}**\n"
                    f"🎬 {info.title[:100]}\n🎞 Quality: {quality}\n"
                    f"✅ Completed: {completed} | ❌ Failed: {failed}", parse_mode="md")
                result = await downloader.download(
                    item_url, quality=quality,
                    preferred_lang=settings.get("audio_language", "auto"),
                )
                if not result.success or not result.file_path or not os.path.isfile(result.file_path):
                    failed += 1
                    if dl_id is not None:
                        db.update_download(dl_id, "failed")
                    reason = strip_ansi(str(result.error or "No output file was created"))[:200]
                    logger.warning("Batch download failed for %s: %s", item_url, reason)
                    await status.edit(
                        f"📃 **Playlist processing**\n▶️ Episode {index}/{count} — download failed\n"
                        f"❌ Reason: `{reason}`\n✅ Completed: {completed} | ❌ Failed: {failed}\n"
                        f"⏳ Remaining: {count-index}", parse_mode="md")
                    continue

                if not thumb_path:
                    thumb_path = await make_video_thumbnail(result.file_path, downloader.output_dir, f"batch_{index}_{int(time.time())}")
                extension = os.path.splitext(result.file_path)[1].lstrip(".") or settings.get("format_preference", "mp4") or "mp4"
                actual_quality = quality if quality != "best" else (f"{info.height}p" if info.height else "best")
                filename = generate_stylish_filename(info.title, actual_quality, extension, url=item_url)
                target_path = os.path.join(downloader.output_dir, filename)
                try:
                    shutil.move(result.file_path, target_path)
                except Exception:
                    target_path = result.file_path

                video_attrs = [DocumentAttributeVideo(
                    duration=max(0, int(info.duration or 0)),
                    w=max(1, int(info.width or 1920)),
                    h=max(1, int(info.height or 1080)),
                    supports_streaming=True,
                )]
                await status.edit(
                    f"📤 **Uploading episode {index}/{count}**\n🎬 {filename}\n"
                    f"📦 Size: {format_size(os.path.getsize(target_path))}\n"
                    f"✅ Completed: {completed} | ❌ Failed: {failed}", parse_mode="md")
                await upload_to_user_and_dump(
                    event, target_path, caption=filename,
                    preview_caption=(
                        f"🎬 {info.title}\n📊 Quality: {quality_label}\n"
                        f"📦 Size: {format_size(result.file_size)}"
                    ),
                    supports_streaming=True, thumb=thumb_path, attributes=video_attrs,
                )
                completed += 1
                if dl_id is not None:
                    db.update_download(dl_id, "completed", result.file_size)
                if dl_config.get("cleanup_after_upload", True):
                    cleanup_file(target_path)
                if thumb_path:
                    cleanup_file(thumb_path)
                logger.info("Batch episode uploaded successfully: %s", filename)
            except Exception as item_exc:
                failed += 1
                logger.exception("Batch episode %s failed: %s", index, item_exc)
                if dl_id is not None:
                    try:
                        db.update_download(dl_id, "failed")
                    except Exception:
                        logger.exception("Could not update failed download record")
                for leftover in (thumb_path,):
                    if leftover:
                        cleanup_file(leftover)
                try:
                    await status.edit(
                        f"📃 **Playlist processing**\n▶️ Episode {index}/{count} — processing error\n"
                        f"❌ Reason: `{strip_ansi(str(item_exc))[:180]}`\n"
                        f"✅ Completed: {completed} | ❌ Failed: {failed}\n⏳ Remaining: {count-index}",
                        parse_mode="md")
                except Exception:
                    pass

        await status.edit(
            f"🏁 **Batch finished!**\n\n📃 Ready: {count}\n"
            f"⏭ Skipped at metadata check: {skipped_metadata}\n"
            f"✅ Uploaded: {completed}\n❌ Failed during processing: {failed}",
            parse_mode="md",)
    finally:
        active_downloads[user_id] = max(0, active_downloads.get(user_id, 1) - 1)
        unregister_active_task(user_id)


@bot.on(events.CallbackQuery(pattern=rb"batchq\|(.+)"))
async def batch_quality_selected(event):
    user_id = event.sender_id
    if not has_paid_command_access(user_id):
        await event.answer("Active paid plan or admin access required.", alert=True)
        return
    pending = getattr(bot, "_pending_batches", {}).get(event.message_id)
    if not pending or pending.get("user_id") != user_id:
        await event.answer("Batch session expired or not yours.", alert=True)
        return
    quality = event.pattern_match.group(1).decode()
    entries = pending["entries"]
    url = pending["url"]
    metadata_cache = pending.get("metadata_cache", {})
    skipped_metadata = pending.get("skipped_metadata", 0)
    getattr(bot, "_pending_batches", {}).pop(event.message_id, None)
    await event.answer(f"Selected {quality}")
    # CallbackQuery events do not expose a consistent `.message` attribute
    # across Telethon versions. Capture the Message returned by edit() and
    # pass that concrete message as the queue status object.
    status_message = await event.edit(
        f"🎞 **Quality selected:** {quality}\n🔄 Preparing batch queue...",
        buttons=None,
        parse_mode="md",
    )
    if status_message is None:
        status_message = await event.get_message()

    class BatchEvent:
        sender_id = user_id
        chat_id = event.chat_id
        sender = event.sender

    try:
        await process_batch_queue(
            BatchEvent(), url, entries, quality, status_message,
            metadata_cache=metadata_cache, skipped_metadata=skipped_metadata,
        )
    except Exception as callback_exc:
        logger.exception("Batch callback failed for user %s", user_id)
        try:
            await event.edit(f"❌ **Batch stopped due to an unexpected error:**\n`{strip_ansi(str(callback_exc))[:250]}`", buttons=None, parse_mode="md")
        except Exception:
            pass


@bot.on(events.NewMessage(func=lambda e: e.is_private and bool(e.raw_text) and not e.raw_text.startswith("/")))
async def handle_url(event):
    if not await check_user(event):
        return
    rename_pending = getattr(bot, "_rename_pending", {})
    if event.sender_id in rename_pending:
        target_id = rename_pending.pop(event.sender_id)
        pending_rename = getattr(bot, "_pending_urls", {}).get(target_id)
        if pending_rename:
            new_name = re.sub(r'[\\\\/:*?"<>|]+', "_", (event.raw_text or "").strip()).strip(" .")
            if new_name:
                pending_rename["custom_title"] = new_name[:180]
                await event.reply(f"✅ Filename set to: `{new_name[:180]}`", parse_mode="md")
            else:
                await event.reply("❌ Filename cannot be empty.")
        return
    urls = list(dict.fromkeys(extract_urls(event.raw_text or "")))
    if not urls:
        await event.reply("🔗 Please send one or more HTTP/HTTPS video links.")
        return
    if len(urls) > 5:
        await event.reply("⚠️ Maximum 5 links per message. Processing the first 5.")
        urls = urls[:5]
    urls = [u for u in urls if is_valid_url(u, bot_config.get("allowed_domains", []))]
    if not urls:
        await event.reply("❌ No valid public HTTP/HTTPS links found.")
        return
    user_id = event.sender_id
    if active_downloads.get(user_id, 0) + len(urls) > MAX_CONCURRENT:
        await event.reply(f"⏳ Your active-session limit is {MAX_CONCURRENT}. Please send fewer links or wait.")
        return
    if not has_unlimited_access(user_id):
        allowed, remaining = db.reserve_daily_tasks(user_id, len(urls), FREE_DAILY_TASKS)
        if not allowed:
            await event.reply(
                "🔒 **You haven't subscribed yet.**\n\n"
                "Your 2 free tasks for today are used. Check /plan and contact the owner to get a subscription.",
                parse_mode="md"
            )
            return
    if len(urls) > 1:
        await event.reply(f"🎖️ Multi-link request received: **{len(urls)} links**. Preparing separate download menus.", parse_mode="md")
    for i, url in enumerate(urls, 1):
        if len(urls) > 1:
            await event.reply(f"🔎 **Link {i}/{len(urls)}**", parse_mode="md")
        await process_one_url(event, url, user_id)


async def process_one_url(event, url: str, user_id: int):
    status_msg = await event.reply("\U0001F50D Extracting metadata, please wait...")

    # Fetch metadata and parse errors
    info, extraction_error = await downloader.get_info(url)
    if info is None:
        clean_error = strip_ansi(extraction_error or "Extraction Engine Returned None")
        sanitized_error = re.sub(r'/[^ ]+/', '.../', clean_error)
        sanitized_error = sanitized_error[:180]
        host = (urlparse(url).hostname or "").lower()
        if host.endswith("hotstar.com") or host.endswith("jiohotstar.com"):
            hint = (
                "\n\n**Hotstar checks:**\n"
                "\u2022 Update yt-dlp to the latest nightly build and redeploy.\n"
                "\u2022 Confirm `hotstar.cookies.txt` is a fresh Netscape-format export from a logged-in browser.\n"
                "\u2022 Configure `download.hotstar_cookiefile` or Railway `HOTSTAR_COOKIES_BASE64`.\n"
                "\u2022 Railway must reach Hotstar from a region where this title is available.\n"
                "\u2022 Cookies do not bypass geo-blocks or DRM; playback may still be unavailable to yt-dlp."
            )
        else:
            hint = (
                "\n\n**Possible reasons:**\n"
                "\u2022 Link might have expired or is broken\n"
                "\u2022 Login cookies may be expired or missing\n"
                "\u2022 The platform may restrict your server region\n"
                "\u2022 The stream may use DRM protection"
            )

        await status_msg.edit(
            "\u274c **Could not fetch video info.**\n\n"
            f"**yt-dlp Response:** `{sanitized_error}`" + hint,
            parse_mode="md",
        )
        return

    # Screenshot-style quality selector.
    available_heights = sorted({int(f["height"]) for f in info.formats if f.get("height")}, reverse=True)
    preferred_heights = [1080, 720, 480, 360, 240, 144]
    shown_heights = [h for h in preferred_heights if h in available_heights] or available_heights[:6]
    buttons = [[Button.inline("✏️ Rename File", data=b"rename|start")]]
    quality_buttons = []
    for h in shown_heights:
        fmt = next((f for f in info.formats if int(f.get("height") or 0) == h), None)
        size_label = f" ({format_size(fmt['filesize'])})" if fmt and fmt.get("filesize") else ""
        quality_buttons.append(Button.inline(f"🎬 {h}p{size_label}", data=f"dl|q|{h}".encode()))
    buttons.extend([quality_buttons[i:i+2] for i in range(0, len(quality_buttons), 2)])
    buttons.append([Button.inline("🏆 Best Quality", data=b"dl|best|0"), Button.inline("🎵 Audio Only", data=b"dl|audio|0")])
    buttons.append([Button.inline("❌ Cancel", data=b"dl|cancel|0")])
    duration_lbl = format_duration(info.duration) if info.duration else "N/A"
    info_text = (
        "✅ **Stream Analysis Complete**\\n"
        f"📌 **Filename:** `{info.title}`\\n"
        f"⏱ **Duration:** {duration_lbl}\\n"
        f"🎧 **Audio Tracks:** {len(info.audio_formats)}\\n\\n"
        "**Step 1: Select video quality below:**"
    )

    # Fetch and download actual Hotstar video thumbnail to use as background card
    thumbnail_path = await download_thumbnail(info.thumbnail, downloader.output_dir, info.video_id)

    menu_msg = None
    try:
        if thumbnail_path and os.path.exists(thumbnail_path):
            menu_msg = await bot.send_file(
                event.chat_id,
                file=thumbnail_path,
                caption=info_text,
                buttons=buttons,
                parse_mode="md"
            )
            await status_msg.delete()
        else:
            await status_msg.edit(info_text, buttons=buttons, parse_mode="md")
    except Exception as e:
        logger.error(f"Failed to render interactive image layout: {e}")
        await status_msg.edit(info_text, buttons=buttons, parse_mode="md")

    # Store state session under the active message containing the buttons
    target_msg_id = menu_msg.id if menu_msg else status_msg.id
    if not hasattr(bot, "_pending_urls"):
        bot._pending_urls = {}
    bot._pending_urls[target_msg_id] = {
        "url": url,
        "info": info,
        "user_id": user_id,
        "thumbnail_path": thumbnail_path  # Retained securely on disk until final upload callback completion!
    }


# =========================================
# Download Processing Callback
# =========================================

@bot.on(events.CallbackQuery(pattern=rb"rename\|start"))
async def callback_rename(event):
    pending = getattr(bot, "_pending_urls", {}).get(event.message_id)
    if not pending or pending.get("user_id") != event.sender_id:
        await event.answer("This rename panel is not yours or has expired.", alert=True)
        return
    if not hasattr(bot, "_rename_pending"):
        bot._rename_pending = {}
    bot._rename_pending[event.sender_id] = event.message_id
    await event.answer("Send the new filename in this chat.")
    await event.respond("✏️ **Send your new filename** (without extension):", parse_mode="md")


@bot.on(events.CallbackQuery(pattern=rb"back\|quality"))
async def callback_back_quality(event):
    pending = getattr(bot, "_pending_urls", {}).get(event.message_id)
    if not pending or pending.get("user_id") != event.sender_id:
        await event.answer("Session expired.", alert=True)
        return
    info = pending["info"]
    heights = sorted({int(f["height"]) for f in info.formats if f.get("height")}, reverse=True)
    preferred = [1080,  720, 480, 360, 240, 144]
    heights = [h for h in preferred if h in heights] or heights[:6]
    rows = [[Button.inline("✏️ Rename File", data=b"rename|start")]]
    btns = [Button.inline(f"🎬 {h}p", data=f"dl|q|{h}".encode()) for h in heights]
    rows.extend([btns[i:i+2] for i in range(0, len(btns), 2)])
    rows.append([Button.inline("🏆 Best Quality", data=b"dl|best|0"), Button.inline("🎵 Audio Only", data=b"dl|audio|0")])
    rows.append([Button.inline("❌ Cancel", data=b"dl|cancel|0")])
    await event.edit(
        f"✅ **Stream Analysis Complete**\\n📌 **Filename:** `{info.title}`\\n⏱ **Duration:** {format_duration(info.duration)}\\n🎧 **Audio Tracks:** {len(info.audio_formats)}\\n\\n**Step 1: Select video quality below:**",
        buttons=rows, parse_mode="md",
    )


@bot.on(events.CallbackQuery(pattern=rb"aud\|(.+)\|(.+)"))
async def callback_audio_track(event):
    height = event.pattern_match.group(1).decode()
    audio_id = event.pattern_match.group(2).decode()
    await perform_download(event, "q", height, audio_format_id=audio_id)


@bot.on(events.CallbackQuery(pattern=rb"dl\|(.+)\|(.+)"))
async def callback_download(event):
    format_id = event.pattern_match.group(1).decode()
    height = event.pattern_match.group(2).decode()
    await perform_download(event, format_id, height)


async def perform_download(event, format_id, height, audio_format_id=None):
    user_id = event.sender_id

    if format_id == "cancel":
        await event.edit("\u274c Operation canceled by user.")
        return

    msg_id = event.message_id
    pending = getattr(bot, "_pending_urls", {}).get(msg_id)
    if not pending:
        await event.answer("⚠️ Session has expired. Please send the link again.", alert=True)
        return
    if pending["user_id"] != user_id:
        await event.answer("⚠️ This is not your session download control panel.", alert=True)
        return
    if format_id == "cancel":
        await event.edit("❌ Operation canceled by user.", buttons=None)
        return

    video_info = pending["info"]
    if format_id == "q" and not audio_format_id and video_info.audio_formats:
        audio_buttons = []
        for track in video_info.audio_formats[:8]:
            label = track["label"][:16]
            if track.get("abr"):
                label += f" {track['abr']}k"
            label += f" ({track.get('ext', 'm4a')})"
            audio_buttons.append(Button.inline(
                f"🔊 {label}",
                data=f"aud|{height}|{track['format_id']}".encode()
            ))
        rows = [audio_buttons[i:i+2] for i in range(0, len(audio_buttons), 2)]
        rows.append([Button.inline("🎧 All Audio Tracks", data=f"aud|{height}|all".encode())])
        rows.append([Button.inline("⬅️ Back to Quality", data=b"back|quality")])
        await event.edit(
            f"🎬 **Quality:** {height}p\\n**Step 2: Choose Audio Track:**",
            buttons=rows, parse_mode="md",
        )
        return
    if format_id == "q":
        selected_height = int(height)
        selected_video = next((f for f in video_info.formats if int(f.get("height") or 0) == selected_height), None)
        if not selected_video:
            await event.answer("That quality is unavailable.", alert=True)
            return
        format_id = selected_video["format_id"]

    url = pending["url"]
    thumbnail_path = pending.get("thumbnail_path")

    register_active_task(user_id)
    active_downloads[user_id] = active_downloads.get(user_id, 0) + 1
    settings = db.get_user_settings(user_id)

    quality_label = f"{height}p" if height != "0" else format_id
    if audio_format_id == "all":
        quality_label += " + All Audio Tracks"
    elif audio_format_id:
        selected_audio = next((a for a in video_info.audio_formats if a["format_id"] == audio_format_id), None)
        if selected_audio:
            quality_label += f" + {selected_audio['label']}"
    dl_id = db.log_download(
        user_id=user_id,
        username=event.sender.username or str(user_id),
        url=url,
        title=video_info.title,
        quality=quality_label,
    )

    await event.edit(
        f"\u2b07\ufe0f **Downloading:** {video_info.title}\n"
        f"\U0001F4CA Target Quality: {quality_label}\n"
        f"\u23f3 Initializing download stream...",
        parse_mode="md",
    )

    start_time = time.time()
    main_loop = asyncio.get_running_loop()

    try:
        # Progress callback hook containing the real-time progress bar & video title
        async def on_progress(current, total, percent):
            elapsed = time.time() - start_time
            speed = current / elapsed if elapsed > 0 else 0
            bar = "\u2588" * (percent // 10) + "\u2591" * (10 - percent // 10)
            
            current_str = format_size(current)
            total_str = format_size(total) if total else "Unknown"
            speed_str = format_size(int(speed)) + "/s"
            
            # Calculate ETA
            if speed > 0 and total:
                remaining_bytes = max(0, total - current)
                eta_secs = int(remaining_bytes / speed)
                eta_str = format_duration(eta_secs)
            else:
                eta_str = "Calculating..."

            try:
                await event.edit(
                    f"\u2b07\ufe0f **Downloading Video...**\n"
                    f"\U0001F3AC Title: **{video_info.title}**\n\n"
                    f"[{bar}] {percent}%\n"
                    f"\U0001F4E6 Size: `{current_str}` / `{total_str}` (Real-time)\n"
                    f"\U0001F680 Speed: `{speed_str}`\n"
                    f"\u23f1\ufe0f ETA: `{eta_str}`",
                    parse_mode="md",
                )
            except Exception:
                pass

        progress = ProgressTracker(on_progress, throttle=3.0)

        def threadsafe_progress_bridge(current, total):
            asyncio.run_coroutine_threadsafe(progress.update(current, total), main_loop)

        # Download with Multi-language Preferences
        if format_id == "audio":
            result = await downloader.download(url, quality="audio", preferred_lang=settings["audio_language"], progress_hook=threadsafe_progress_bridge)
        elif format_id == "best":
            result = await downloader.download(url, quality="best", preferred_lang=settings["audio_language"], progress_hook=threadsafe_progress_bridge)
        else:
            result = await downloader.download(url, format_id=format_id, audio_format_id=audio_format_id, preferred_lang=settings["audio_language"], progress_hook=threadsafe_progress_bridge)

        if not result.success:
            db.update_download(dl_id, "failed")
            await event.edit(
                f"\u274c **Download failed**\n\n"
                f"Error: `{result.error}`\n\n"
                f"Try a different resolution or verify if content holds regional block restrictions.",
                parse_mode="md",
            )
            return

        # Use the original artwork when available; otherwise extract a real frame to avoid a black thumbnail.
        if not thumbnail_path:
            thumbnail_path = await make_video_thumbnail(result.file_path, downloader.output_dir, f"single_{video_info.video_id}_{int(time.time())}")

        # Dynamic Stylish File Renaming & Formatting logic
        format_ext = settings["format_preference"]
        display_title = pending.get("custom_title") or video_info.title
        stylish_filename = generate_stylish_filename(display_title, quality_label, format_ext, url=url)
        stylish_filepath = os.path.join(downloader.output_dir, stylish_filename)

        try:
            # Rename local file before uploading to Telegram to force standard Scene tagging
            shutil.move(result.file_path, stylish_filepath)
            actual_upload_path = stylish_filepath
        except Exception as e:
            logger.error(f"Failed to apply stylish filename change: {e}")
            actual_upload_path = result.file_path
            stylish_filename = os.path.basename(actual_upload_path)

        await event.edit(
            f"\U0001F4E4 **Uploading video file to Telegram...**\n"
            f"\U0001F4E6 File Size: {format_size(result.file_size)}\n"
            f"\u23f3 Uploading to chat...",
            parse_mode="md",
        )

        async def upload_progress(current, total):
            percent = int((current / total) * 100) if total else 0
            if percent % 20 == 0:
                try:
                    bar = "\u2588" * (percent // 10) + "\u2591" * (10 - percent // 10)
                    await event.edit(
                        f"\U0001F4E4 **Uploading to Telegram...**\n\n"
                        f"[{bar}] {percent}%\n"
                        f"\U0001F4E6 {format_size(current)} / {format_size(total)}",
                        parse_mode="md",
                    )
                except Exception:
                    pass

        # Upload file directly using high-speed stream integration and embedding the converted, resized JPEG thumbnail!
        await upload_to_user_and_dump(
            event,
            actual_upload_path,
            caption=stylish_filename,
            preview_caption=(
                f"🎬 {video_info.title}\n📊 Quality: {quality_label}\n"
                f"📦 Size: {format_size(result.file_size)}"
            ),
            supports_streaming=True,
            progress_callback=upload_progress,
            thumb=thumbnail_path,
            attributes=[
                DocumentAttributeVideo(
                    duration=video_info.duration or 0,
                    w=max(1, int(getattr(video_info, "width", 1920) or 1920)),
                    h=max(1, int(getattr(video_info, "height", 1080) or 1080)),
                    supports_streaming=True,
                )
            ],
        )

        elapsed = time.time() - start_time
        await event.edit(
            f"\u2705 **Download Complete!**\n\n"
            f"\U0001F3AC {video_info.title}\n"
            f"\U0001F4CA Quality: {quality_label}\n"
            f"\U0001F4E6 Size: {format_size(result.file_size)}\n"
            f"\u23f1 Time Taken: {format_duration(int(elapsed))}",
            parse_mode="md",
        )

        db.update_download(dl_id, "completed", result.file_size)

        # Clean up files only after successful uploads
        if dl_config.get("cleanup_after_upload", True):
            cleanup_file(actual_upload_path)

    except Exception as e:
        logger.exception(f"Exception handling request from user {user_id}")
        db.update_download(dl_id, "error")
        await event.edit(
            f"\u274c **An unexpected error occurred:**\n`{str(e)[:200]}`",
            parse_mode="md",
        )

    finally:
        active_downloads[user_id] = max(0, active_downloads.get(user_id, 1) - 1)
        unregister_active_task(user_id)
        if hasattr(bot, "_pending_urls") and msg_id in bot._pending_urls:
            del bot._pending_urls[msg_id]
        if thumbnail_path:
            cleanup_file(thumbnail_path)


# =========================================
# Entry Execution Block
# =========================================

async def main():
    logger.info("=" * 60)
    logger.info("Shitij OTT Downloader is waking up...")
    logger.info("=" * 60)

    me = await bot.get_me()
    logger.info(f"Identity validated: @{me.username} (ID: {me.id})")
    logger.info("Listening for incoming request strings...")

    cleanup_worker = asyncio.create_task(cleanup_expired_recordings_loop())
    try:
        await bot.run_until_disconnected()
    finally:
        cleanup_worker.cancel()
        try:
            await cleanup_worker
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    with bot:
        bot.loop.run_until_complete(main())
