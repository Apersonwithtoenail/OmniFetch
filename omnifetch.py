#!/usr/bin/env python3
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import importlib.util
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:
    from mutagen.flac import FLAC, Picture
    from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, USLT
    from mutagen.mp3 import MP3
    from mutagen.mp4 import MP4, MP4Cover
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    HAS_MUTAGEN = True
except Exception:
    HAS_MUTAGEN = False

_yt_dlp_lib = None
_yt_dlp_lock = threading.Lock()
_yt_dlp_loaded = False
HAS_YTDLP_LIB = importlib.util.find_spec("yt_dlp") is not None


def get_ytdlp_lib():
    """Lazy-load yt_dlp once in RAM (preloaded on a background thread at server startup)."""
    global _yt_dlp_lib, _yt_dlp_loaded, HAS_YTDLP_LIB
    if _yt_dlp_loaded:
        return _yt_dlp_lib
    with _yt_dlp_lock:
        if not _yt_dlp_loaded:
            try:
                import yt_dlp as _mod
                _yt_dlp_lib = _mod
                HAS_YTDLP_LIB = True
            except Exception:
                _yt_dlp_lib = None
                HAS_YTDLP_LIB = False
            _yt_dlp_loaded = True
    return _yt_dlp_lib


# =============================================================================
# CROSS-PLATFORM CONFIGURATION (WINDOWS / MACOS / LINUX / DOCKER)
# =============================================================================

APP_VERSION = "3.12"
SYSTEM_OS = platform.system()  # "Windows" | "Darwin" | "Linux"
IS_WINDOWS = SYSTEM_OS == "Windows"
IS_MAC = SYSTEM_OS == "Darwin"
IS_LINUX = SYSTEM_OS == "Linux"

HOST = os.environ.get("HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("PORT", "8080"))
DOWNLOAD_DIR = Path(os.environ.get("OMNIFETCH_DIR", str(Path.home() / "Downloads" / "OmniFetch")))
TMP_ROOT = DOWNLOAD_DIR / ".tmp"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
TMP_ROOT.mkdir(parents=True, exist_ok=True)

TASKS = {}
TASKS_LOCK = threading.Lock()
TASK_PROCS = {}
CANCELLED_TASKS = set()


def cancel_task(task_id: str) -> bool:
    """Cancel a running download task by terminating its process group."""
    with TASKS_LOCK:
        CANCELLED_TASKS.add(task_id)
        proc = TASK_PROCS.pop(task_id, None)
        task = TASKS.get(task_id)
        if task and task.get("status") == "running":
            task["status"] = "cancelled"
            task["stage"] = "Cancelled"
            task["progress"] = 0
    if proc is not None:
        try:
            if not IS_WINDOWS:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            else:
                proc.terminate()
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        return True
    return task is not None

SETTINGS_DIR = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "omnifetch"
SETTINGS_PATH = SETTINGS_DIR / "settings.json"
COOKIES_TXT_PATH = SETTINGS_DIR / "cookies.txt"
ALLOWED_COOKIE_BROWSERS = ("brave", "firefox", "chrome", "chromium", "edge", "opera", "vivaldi", "safari")


def load_settings() -> dict:
    try:
        if SETTINGS_PATH.is_file():
            data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cb = str(data.get("cookiesBrowser") or "").strip().lower()
                return {
                    "cookiesBrowser": cb if cb in ALLOWED_COOKIE_BROWSERS else "",
                    "useCookiesFile": bool(data.get("useCookiesFile", False)) and COOKIES_TXT_PATH.is_file(),
                }
    except Exception:
        pass
    return {"cookiesBrowser": "", "useCookiesFile": False}


def save_settings(updates: dict) -> dict:
    cur = load_settings()
    if "cookiesBrowser" in updates:
        cb = str(updates.get("cookiesBrowser") or "").strip().lower()
        cur["cookiesBrowser"] = cb if cb in ALLOWED_COOKIE_BROWSERS else ""
        if cur["cookiesBrowser"]:
            cur["useCookiesFile"] = False
    if "useCookiesFile" in updates:
        cur["useCookiesFile"] = bool(updates.get("useCookiesFile")) and COOKIES_TXT_PATH.is_file()
        if cur["useCookiesFile"]:
            cur["cookiesBrowser"] = ""
    try:
        SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(json.dumps(cur, indent=2), encoding="utf-8")
    except Exception:
        pass
    return cur


def _default_js_runtimes() -> dict:
    for rt in ("deno", "node", "bun"):
        if shutil.which(rt):
            return {rt: {}}
    return {}


def _default_remote_components() -> list[str]:
    """Enable ejs:github fallback only when yt-dlp-ejs is not installed locally."""
    if importlib.util.find_spec("yt_dlp_ejs") is None:
        return ["ejs:github"]
    return []


def extract_sbp_video_id(url: str) -> str:
    """Extract the target 11-char YouTube video ID embedded in a /show/ ?sbp= param, if any."""
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
        sbp_vals = urllib.parse.parse_qs(parsed.query).get("sbp") or []
        if sbp_vals:
            sbp = sbp_vals[0]
            pad = "=" * ((4 - len(sbp) % 4) % 4)
            decoded = base64.urlsafe_b64decode(sbp + pad)
            m_vid = re.search(rb"\x2a\x0b([A-Za-z0-9_-]{11})", decoded)
            if m_vid:
                return m_vid.group(1).decode("ascii")
    except Exception:
        pass
    return ""


def get_playlist_url(url: str) -> str | None:
    """Return a canonical YouTube playlist URL for /show/VLPL... or /playlist?list=... links."""
    raw = (url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host.endswith("youtube.com"):
            m_show = re.match(r"^/show/(?:VL)?(PL[A-Za-z0-9_-]+)/?$", parsed.path)
            if m_show:
                return f"https://www.youtube.com/playlist?list={m_show.group(1)}"
            if parsed.path.rstrip("/") == "/playlist":
                qs = urllib.parse.parse_qs(parsed.query)
                list_ids = qs.get("list") or []
                if list_ids and re.match(r"^[A-Za-z0-9_-]+$", list_ids[0]):
                    return f"https://www.youtube.com/playlist?list={list_ids[0]}"
    except Exception:
        pass
    return None


def normalize_media_url(url: str) -> str:
    """Convert YouTube /show/VLPL... URLs (which 404 in yt-dlp) into direct watch or playlist URLs."""
    raw = (url or "").strip()
    try:
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.netloc or "").lower()
        if host.endswith("youtube.com"):
            m_show = re.match(r"^/show/(?:VL)?(PL[A-Za-z0-9_-]+)/?$", parsed.path)
            if m_show:
                vid_id = extract_sbp_video_id(raw)
                if vid_id:
                    return f"https://www.youtube.com/watch?v={vid_id}"
                return f"https://www.youtube.com/playlist?list={m_show.group(1)}"
    except Exception:
        pass
    return raw


def detect_installed_browsers() -> list[str]:
    """Return cookie-capable browsers detected on this machine."""
    home = Path.home()
    checks = {
        "brave": [
            home / ".config" / "BraveSoftware",
            home / "Library" / "Application Support" / "BraveSoftware",
            Path(os.environ.get("LOCALAPPDATA", "")) / "BraveSoftware" if IS_WINDOWS else Path("/nonexistent"),
        ],
        "firefox": [
            home / ".mozilla" / "firefox",
            home / "Library" / "Application Support" / "Firefox",
            Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox" if IS_WINDOWS else Path("/nonexistent"),
        ],
        "chrome": [
            home / ".config" / "google-chrome",
            home / "Library" / "Application Support" / "Google" / "Chrome",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" if IS_WINDOWS else Path("/nonexistent"),
        ],
        "chromium": [
            home / ".config" / "chromium",
            home / "Library" / "Application Support" / "Chromium",
        ],
        "edge": [
            home / ".config" / "microsoft-edge",
            home / "Library" / "Application Support" / "Microsoft Edge",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "Edge" if IS_WINDOWS else Path("/nonexistent"),
        ],
        "opera": [home / ".config" / "opera"],
        "vivaldi": [home / ".config" / "vivaldi"],
        "safari": [home / "Library" / "Safari"] if IS_MAC else [],
    }
    found = []
    for name, paths in checks.items():
        if any(p and p.exists() for p in paths):
            found.append(name)
    return found


def is_auth_error(msg: str) -> bool:
    low = (msg or "").lower()
    markers = (
        "sign in to confirm",
        "confirm your age",
        "age-restricted",
        "age restricted",
        "cookies-from-browser",
        "--cookies",
        "login required",
        "members-only",
        "private video",
        "not a bot",
        "failed to read from keyring",
        "keyring",
    )
    return any(m in low for m in markers)

META_CACHE = {}
SEARCH_CACHE = {}
LIBRARY_META_CACHE = {}
META_CACHE_LOCK = threading.Lock()
META_CACHE_TTL = 600  # 10-minute RAM metadata & search cache
META_CACHE_MAX = 64
SEARCH_CACHE_MAX = 32


def _cache_put(cache: dict, key, value, max_size: int):
    if len(cache) >= max_size and key not in cache:
        oldest_key = min(cache.items(), key=lambda kv: kv[1][0])[0]
        cache.pop(oldest_key, None)
    cache[key] = (time.time(), value)


def clean_subprocess_env() -> dict:
    """Restore original library paths so external tools (yt-dlp, ffmpeg, browsers)
    never load PyInstaller's bundled shared libraries."""
    env = os.environ.copy()
    if getattr(sys, "frozen", False):
        for var in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "LIBPATH"):
            orig = env.get(f"{var}_ORIG")
            if orig is not None:
                env[var] = orig
            else:
                env.pop(var, None)
    return env


_DEPS_CACHE = None
_LAN_IP_CACHE = (0.0, "127.0.0.1")
_LIB_DIR_CACHE = (None, [])


def check_dependencies() -> dict:
    """Verify yt-dlp, ffmpeg, and mutagen across Windows, macOS, and Linux (cached)."""
    global _DEPS_CACHE
    if _DEPS_CACHE is None:
        _DEPS_CACHE = {
            "os": SYSTEM_OS,
            "yt_dlp": HAS_YTDLP_LIB or (shutil.which("yt-dlp") is not None),
            "ffmpeg": shutil.which("ffmpeg") is not None,
            "mutagen": HAS_MUTAGEN,
        }
    return _DEPS_CACHE


def parse_clean_metadata(info: dict) -> dict:
    """Extract clean Title, Artist, Album, and Year from yt-dlp metadata."""
    raw_title = (info.get("track") or info.get("title") or "Untitled").strip()
    artist = (info.get("artist") or info.get("creator") or info.get("uploader") or "").strip()
    album = (info.get("album") or "").strip()

    artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE).strip()

    title = raw_title
    if not info.get("track") and " - " in raw_title:
        parts = raw_title.split(" - ", 1)
        if len(parts[0]) <= 60 and len(parts[1]) >= 2:
            artist = parts[0].strip()
            title = parts[1].strip()

    title = re.sub(
        r"\s*[\(\[]\s*(official\s*(music\s*)?video|official\s*audio|lyric\s*video|lyrics|hd|4k|visualizer)\s*[\)\]]",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()

    year = ""
    if info.get("release_year"):
        year = str(info["release_year"])
    elif info.get("upload_date") and len(str(info["upload_date"])) >= 4:
        year = str(info["upload_date"])[:4]

    return {
        "title": title or raw_title,
        "artist": artist or "Unknown Artist",
        "album": album,
        "year": year,
    }


def fetch_lyrics(title: str, artist: str, duration_sec: int = 0) -> tuple[str, str]:
    """Fetch real plain & synced (.lrc) lyrics from the open LRCLIB API."""
    if not title:
        return "", ""

    headers = {"User-Agent": f"OmniFetch/{APP_VERSION} (Cross-Platform Media Tool)"}

    try:
        params = {"track_name": title}
        if artist and artist != "Unknown Artist":
            params["artist_name"] = artist
        if duration_sec and duration_sec > 0:
            params["duration"] = str(int(duration_sec))
        url = "https://lrclib.net/api/get?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            plain = (data.get("plainLyrics") or "").strip()
            synced = (data.get("syncedLyrics") or "").strip()
            if plain or synced:
                return plain or re.sub(r"\[\d+:\d+(?:\.\d+)?\]\s*", "", synced), synced
    except Exception:
        pass

    try:
        q = f"{artist} {title}".strip() if artist and artist != "Unknown Artist" else title
        url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": q})
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=5) as resp:
            items = json.loads(resp.read().decode("utf-8"))
            if isinstance(items, list) and items:
                best = items[0]
                if duration_sec > 0:
                    items_sorted = sorted(
                        items,
                        key=lambda x: (
                            0 if x.get("syncedLyrics") else 1,
                            abs((x.get("duration") or duration_sec) - duration_sec),
                        ),
                    )
                    best = items_sorted[0]
                plain = (best.get("plainLyrics") or "").strip()
                synced = (best.get("syncedLyrics") or "").strip()
                if plain or synced:
                    return plain or re.sub(r"\[\d+:\d+(?:\.\d+)?\]\s*", "", synced), synced
    except Exception:
        pass

    return "", ""


def fetch_square_cover_art(thumb_url: str, work_dir: Path) -> bytes | None:
    """Download thumbnail and center-crop into a 600x600 square JPEG using FFmpeg."""
    if not thumb_url:
        return None
    raw_img = work_dir / "cover_raw.img"
    sq_jpg = work_dir / "cover_square.jpg"
    try:
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw_bytes = resp.read()
        raw_img.write_bytes(raw_bytes)

        if shutil.which("ffmpeg"):
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(raw_img),
                "-vf", "crop='min(iw,ih)':'min(iw,ih)',scale=600:600",
                "-q:v", "2",
                str(sq_jpg),
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=15, env=clean_subprocess_env())
            if res.returncode == 0 and sq_jpg.is_file() and sq_jpg.stat().st_size > 0:
                return sq_jpg.read_bytes()
        return raw_bytes
    except Exception:
        return None


def tag_audio_file(
    filepath: Path,
    meta: dict,
    cover_bytes: bytes | None,
    plain_lyrics: str,
    synced_lyrics: str,
    save_lrc: bool = True,
) -> dict:
    """Embed Title, Artist, Album, Year, Square Cover Art, and Lyrics into audio files."""
    result = {"tagged": False, "hasCover": False, "hasLyrics": False, "lrcSaved": False}
    ext = filepath.suffix.lower()
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    album = (meta.get("album") or "").strip()
    year = (meta.get("year") or "").strip()
    lyrics_to_embed = synced_lyrics or plain_lyrics

    if save_lrc and synced_lyrics:
        try:
            filepath.with_suffix(".lrc").write_text(synced_lyrics, encoding="utf-8")
            result["lrcSaved"] = True
        except Exception:
            pass

    if not HAS_MUTAGEN:
        return result

    try:
        if ext == ".mp3":
            audio = MP3(str(filepath))
            try:
                audio.add_tags()
            except Exception:
                pass
            if audio.tags is None:
                audio.tags = ID3()
            if title:
                audio.tags.delall("TIT2")
                audio.tags.add(TIT2(encoding=3, text=title))
            if artist:
                audio.tags.delall("TPE1")
                audio.tags.add(TPE1(encoding=3, text=artist))
            if album:
                audio.tags.delall("TALB")
                audio.tags.add(TALB(encoding=3, text=album))
            if year:
                audio.tags.delall("TDRC")
                audio.tags.add(TDRC(encoding=3, text=year))
            if lyrics_to_embed:
                audio.tags.delall("USLT")
                audio.tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics_to_embed))
                result["hasLyrics"] = True
            if cover_bytes:
                audio.tags.delall("APIC")
                audio.tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes))
                result["hasCover"] = True
            audio.save(v2_version=3)
            result["tagged"] = True

        elif ext in (".m4a", ".mp4", ".aac"):
            audio = MP4(str(filepath))
            if title:
                audio["\xa9nam"] = [title]
            if artist:
                audio["\xa9ART"] = [artist]
            if album:
                audio["\xa9alb"] = [album]
            if year:
                audio["\xa9day"] = [year]
            if lyrics_to_embed:
                audio["\xa9lyr"] = [lyrics_to_embed]
                result["hasLyrics"] = True
            if cover_bytes:
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
                result["hasCover"] = True
            audio.save()
            result["tagged"] = True

        elif ext == ".flac":
            audio = FLAC(str(filepath))
            if title:
                audio["title"] = title
            if artist:
                audio["artist"] = artist
            if album:
                audio["album"] = album
            if year:
                audio["date"] = year
            if lyrics_to_embed:
                audio["lyrics"] = lyrics_to_embed
                result["hasLyrics"] = True
            if cover_bytes:
                pic = Picture()
                pic.type = 3
                pic.mime = "image/jpeg"
                pic.desc = "Cover"
                pic.data = cover_bytes
                audio.clear_pictures()
                audio.add_picture(pic)
                result["hasCover"] = True
            audio.save()
            result["tagged"] = True

        elif ext in (".opus", ".ogg"):
            audio = OggOpus(str(filepath)) if ext == ".opus" else OggVorbis(str(filepath))
            if title:
                audio["title"] = title
            if artist:
                audio["artist"] = artist
            if album:
                audio["album"] = album
            if year:
                audio["date"] = year
            if lyrics_to_embed:
                audio["lyrics"] = lyrics_to_embed
                result["hasLyrics"] = True
            if cover_bytes:
                pic = Picture()
                pic.type = 3
                pic.mime = "image/jpeg"
                pic.desc = "Cover"
                pic.data = cover_bytes
                audio["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
                result["hasCover"] = True
            audio.save()
            result["tagged"] = True
    except Exception:
        pass

    return result


# =============================================================================
# CROSS-PLATFORM DESKTOP INSTALLER & WINDOW LAUNCHER
# =============================================================================

APP_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="28" fill="#121216"/>
  <rect x="6" y="6" width="116" height="116" rx="22" fill="none" stroke="#2c2c38" stroke-width="4"/>
  <path d="M64 30v48m0 0l-20-20m20 20l20-20M34 92h60" fill="none" stroke="#34d399" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
</svg>"""


def install_desktop_app() -> dict:
    """
    Install OmniFetch into the OS Application Menu / Desktop on Linux, macOS, or Windows.
    """
    is_frozen = getattr(sys, "frozen", False)
    src_path = Path(sys.executable if is_frozen else __file__).resolve()

    if IS_WINDOWS:
        app_dir = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "OmniFetch"
        app_dir.mkdir(parents=True, exist_ok=True)
        dest_exe = app_dir / ("OmniFetch.exe" if is_frozen else "omnifetch.py")
        if src_path != dest_exe:
            shutil.copy2(str(src_path), str(dest_exe))
        target_cmd = f'"{dest_exe}"' if is_frozen else f'pythonw "{dest_exe}"'
        desktop_lnk = Path.home() / "Desktop" / "OmniFetch.lnk"
        ps = (
            f'$s=(New-Object -COM WScript.Shell).CreateShortcut("{desktop_lnk}");'
            f'$s.TargetPath="cmd.exe";$s.Arguments="/c start /min {target_cmd}";$s.Save()'
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True)
        return {"ok": True, "message": "Pinned OmniFetch shortcut to your Windows Desktop!"}

    if IS_MAC:
        app_bundle = Path.home() / "Applications" / "OmniFetch.app"
        macos_dir = app_bundle / "Contents" / "MacOS"
        macos_dir.mkdir(parents=True, exist_ok=True)
        dest_bin = macos_dir / "OmniFetch"
        if is_frozen:
            if src_path != dest_bin:
                shutil.copy2(str(src_path), str(dest_bin))
        else:
            dest_py = macos_dir / "omnifetch.py"
            shutil.copy2(str(src_path), str(dest_py))
            dest_bin.write_text(f'#!/bin/bash\nexec /usr/bin/env python3 "{dest_py}"\n', encoding="utf-8")
        dest_bin.chmod(0o755)
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
            '<plist version="1.0"><dict>'
            '<key>CFBundleName</key><string>OmniFetch</string>'
            '<key>CFBundleExecutable</key><string>OmniFetch</string>'
            '<key>CFBundleIdentifier</key><string>com.omnifetch.app</string>'
            f'<key>CFBundleVersion</key><string>{APP_VERSION}</string>'
            '</dict></plist>'
        )
        (app_bundle / "Contents" / "Info.plist").write_text(plist, encoding="utf-8")
        return {"ok": True, "message": "Installed OmniFetch.app into ~/Applications!"}

    # Linux (Kali / Debian / Ubuntu / Arch / Fedora)
    local_bin = Path.home() / ".local" / "bin"
    apps_dir = Path.home() / ".local" / "share" / "applications"
    icons_dir = Path.home() / ".local" / "share" / "icons"
    local_bin.mkdir(parents=True, exist_ok=True)
    apps_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)

    dest_bin = local_bin / "omnifetch"
    icon_path = icons_dir / "omnifetch.svg"
    desktop_path = apps_dir / "omnifetch.desktop"

    if src_path != dest_bin:
        dest_tmp = dest_bin.with_suffix(".tmp")
        if is_frozen:
            copy_src = src_path
            if not copy_src.is_file() and Path("/proc/self/exe").exists():
                copy_src = Path("/proc/self/exe")
            with open(copy_src, "rb") as fin, open(dest_tmp, "wb") as fout:
                shutil.copyfileobj(fin, fout)
        else:
            raw_code = src_path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").lstrip("\n")
            if not raw_code.startswith("#!"):
                raw_code = "#!/usr/bin/env python3\n" + raw_code
            dest_tmp.write_text(raw_code, encoding="utf-8")
        dest_tmp.chmod(0o755)
        os.replace(dest_tmp, dest_bin)
    else:
        dest_bin.chmod(0o755)
    icon_path.write_text(APP_ICON_SVG, encoding="utf-8")

    exec_line = f"{dest_bin}" if is_frozen else f"python3 {dest_bin}"
    desktop_entry = (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=OmniFetch\n"
        "Comment=Universal Media Downloader with Cover Art & Lyrics\n"
        f"Exec={exec_line}\n"
        f"Icon={icon_path}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;Video;Network;\n"
        "StartupWMClass=omnifetch\n"
    )
    desktop_path.write_text(desktop_entry, encoding="utf-8")
    desktop_path.chmod(0o755)

    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps_dir)], capture_output=True, env=clean_subprocess_env())

    return {
        "ok": True,
        "binPath": str(dest_bin),
        "desktopPath": str(desktop_path),
        "message": 'Installed! Open "OmniFetch" from your Applications Menu anytime.',
    }


def open_app_window(url: str):
    """Open OmniFetch in a standalone app window on Windows, macOS, or Linux."""
    if IS_WINDOWS:
        for exe in (
            shutil.which("msedge"),
            shutil.which("chrome"),
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        ):
            if exe and os.path.exists(exe):
                subprocess.Popen([exe, f"--app={url}", "--window-size=1080,820"])
                return
        webbrowser.open(url)
        return

    if IS_MAC:
        for app_name in ("Google Chrome", "Microsoft Edge", "Brave Browser"):
            app_path = f"/Applications/{app_name}.app"
            if os.path.exists(app_path):
                subprocess.Popen(["open", "-na", app_name, "--args", f"--app={url}", "--window-size=1080,820"], env=clean_subprocess_env())
                return
        webbrowser.open(url)
        return

    if IS_LINUX:
        # Respect the user's actual default browser first (never hijack a non-default browser)
        default_desktop = ""
        if shutil.which("xdg-settings"):
            try:
                res = subprocess.run(
                    ["xdg-settings", "get", "default-web-browser"],
                    capture_output=True, text=True, timeout=2, env=clean_subprocess_env(),
                )
                if res.returncode == 0:
                    default_desktop = res.stdout.strip()
            except Exception:
                pass
        if default_desktop:
            for ddir in (
                Path.home() / ".local/share/applications",
                Path("/usr/share/applications"),
                Path("/usr/local/share/applications"),
            ):
                df = ddir / default_desktop
                if df.is_file():
                    try:
                        for line in df.read_text(encoding="utf-8", errors="ignore").splitlines():
                            if line.startswith("Exec="):
                                raw_exe = line[5:].strip().split()[0].strip('"')
                                exe = shutil.which(raw_exe) or (raw_exe if os.path.exists(raw_exe) else None)
                                if exe:
                                    low = (default_desktop + " " + raw_exe).lower()
                                    if any(k in low for k in ("brave", "chrome", "chromium", "edge", "vivaldi", "opera")):
                                        subprocess.Popen(
                                            [exe, f"--app={url}", "--window-size=1080,820", "--class=omnifetch"],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True, env=clean_subprocess_env(),
                                        )
                                        return
                                    break
                    except Exception:
                        pass
        if shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=clean_subprocess_env())
            return
        webbrowser.open(url)
        return

    for browser in ("chromium", "chromium-browser", "google-chrome", "brave-browser", "microsoft-edge"):
        exe = shutil.which(browser)
        if exe:
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=1080,820", "--class=omnifetch"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=clean_subprocess_env(),
                )
                return
            except Exception:
                pass
    if shutil.which("xdg-open"):
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=clean_subprocess_env())
    else:
        webbrowser.open(url)


def get_lan_ip() -> str:
    """Return this machine's local Wi-Fi IP address for phone connections (cached 60s)."""
    global _LAN_IP_CACHE
    now = time.time()
    if now - _LAN_IP_CACHE[0] < 60:
        return _LAN_IP_CACHE[1]
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        _LAN_IP_CACHE = (now, ip)
        return ip
    except Exception:
        _LAN_IP_CACHE = (now, "127.0.0.1")
        return "127.0.0.1"


def format_bytes(num_bytes) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    if mb < 1:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{mb:.1f} MB"


def format_duration(seconds) -> str:
    if not seconds:
        return "00:00"
    sec = int(seconds)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def safe_move_to_downloads(src_path: Path) -> Path:
    dest = DOWNLOAD_DIR / src_path.name
    if dest.exists():
        stem, suffix = src_path.stem, src_path.suffix
        counter = 1
        while dest.exists():
            dest = DOWNLOAD_DIR / f"{stem} ({counter}){suffix}"
            counter += 1
    shutil.move(str(src_path), str(dest))
    return dest


def make_content_disposition(disposition: str, filename: str) -> str:
    """RFC 5987 UTF-8 safe Content-Disposition header for any language/symbols."""
    clean_name = filename.replace("\r", "").replace("\n", "")
    ascii_fallback = (
        clean_name.encode("ascii", "ignore")
        .decode("ascii")
        .replace('"', "")
        .replace("\\", "")
        .strip()
    )
    if not ascii_fallback or ascii_fallback.startswith("."):
        suffix = Path(clean_name).suffix.encode("ascii", "ignore").decode("ascii") or ".bin"
        ascii_fallback = f"download{suffix}"
    utf8_encoded = urllib.parse.quote(clean_name, safe="")
    return f'{disposition}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_encoded}'


def open_in_file_manager(target_path: Path | None = None) -> str:
    """Open ~/Downloads/OmniFetch across Windows Explorer, macOS Finder, and Linux file managers."""
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    is_file = target_path is not None and target_path.is_file()
    folder_path = target_path.parent if is_file else DOWNLOAD_DIR

    if IS_WINDOWS:
        if is_file:
            subprocess.Popen(["explorer", "/select,", str(target_path)])
        else:
            os.startfile(str(folder_path))
        return "explorer"

    if IS_MAC:
        if is_file:
            subprocess.Popen(["open", "-R", str(target_path)], env=clean_subprocess_env())
        else:
            subprocess.Popen(["open", str(folder_path)], env=clean_subprocess_env())
        return "finder"

    candidates = []
    if is_file:
        if shutil.which("dolphin"):
            candidates.append(("dolphin", ["dolphin", "--select", str(target_path)]))
        if shutil.which("nautilus"):
            candidates.append(("nautilus", ["nautilus", "--select", str(target_path)]))
        if shutil.which("nemo"):
            candidates.append(("nemo", ["nemo", str(target_path)]))

    for fm in ("dolphin", "thunar", "nautilus", "nemo", "pcmanfm", "caja"):
        if shutil.which(fm):
            candidates.append((fm, [fm, str(folder_path)]))

    if shutil.which("gio"):
        candidates.append(("gio", ["gio", "open", str(folder_path)]))
    if shutil.which("xdg-open"):
        candidates.append(("xdg-open", ["xdg-open", str(folder_path)]))

    last_err = None
    for name, cmd in candidates:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=clean_subprocess_env())
            return name
        except Exception as exc:
            last_err = exc

    raise RuntimeError(f"Could not launch file manager ({last_err or 'none found'})")


# =============================================================================
# YT-DLP STREAM INSPECTOR & DOWNLOAD WORKER
# =============================================================================

def search_media(query: str, limit: int = 8) -> dict:
    """Search YouTube via yt-dlp and rank results so official, safe, highest-quality audio comes first."""
    deps = check_dependencies()
    if not deps["yt_dlp"]:
        raise RuntimeError("yt-dlp is not installed on this server/machine.")

    q_clean = query.strip()
    cache_key = q_clean.lower()
    with META_CACHE_LOCK:
        cached = SEARCH_CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < META_CACHE_TTL:
            return cached[1]

    ytdlp = get_ytdlp_lib()
    if ytdlp is not None:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "socket_timeout": 10,
        }
        try:
            with ytdlp.YoutubeDL(ydl_opts) as ydl:
                data = ydl.extract_info(f"ytsearch{limit}:{q_clean}", download=False) or {}
        except Exception as exc:
            raise RuntimeError(str(exc))
    else:
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            f"ytsearch{limit}:{q_clean}",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=clean_subprocess_env())
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Search failed").strip().splitlines()
            raise RuntimeError(err_msg[-1] if err_msg else "yt-dlp search failed")
        data = json.loads(proc.stdout)
    entries = data.get("entries") or []
    q_low = q_clean.lower()

    unwanted_terms = (
        "slowed", "reverb", "sped up", "nightcore", "8d", "bass boosted",
        "remix", "phonk", "funk", "1 hour", "10 hour", "loop", "karaoke",
        "instrumental", "cover", "reaction", "tiktok", "shorts", "tribute",
        "breakcore", "mashup", "live", "concert", "extended",
    )
    long_ok = any(w in q_low for w in ("hour", "mix", "full album", "podcast", "playlist", "live", "concert"))

    scored = []
    for idx, e in enumerate(entries):
        url = e.get("url") or e.get("webpage_url") or ""
        if not url:
            vid_id = e.get("id")
            if vid_id:
                url = f"https://www.youtube.com/watch?v={vid_id}"
            else:
                continue

        title = (e.get("title") or "Untitled").strip()
        channel = (e.get("channel") or e.get("uploader") or "Unknown").strip()
        dur_sec = int(e.get("duration") or 0)
        views = int(e.get("view_count") or 0)
        thumbs = e.get("thumbnails") or []
        thumb = thumbs[-1].get("url") if thumbs else (e.get("thumbnail") or "")

        t_low = title.lower()
        c_low = channel.lower()

        score = max(0, 12 - idx)  # base YouTube relevance
        badge = "YouTube"
        is_official = False

        if c_low.endswith("- topic"):
            score += 55
            badge = "Official Master"
            is_official = True
        elif "official audio" in t_low or "provided to youtube" in t_low:
            score += 48
            badge = "Official Audio"
            is_official = True
        elif "official music video" in t_low or "official video" in t_low or "official mv" in t_low:
            score += 26
            badge = "Official Video"
            is_official = True
        elif "official lyric" in t_low or "official visualizer" in t_low:
            score += 22
            badge = "Official Lyric"
            is_official = True

        if any(k in c_low for k in ("vevo", "records", "inc.", "official", "music")):
            score += 12

        for term in unwanted_terms:
            if term in t_low and term not in q_low:
                score -= 45

        if dur_sec > 0:
            if dur_sec < 35 and "short" not in q_low:
                score -= 30
            elif dur_sec > 1200 and not long_ok:
                score -= 35

        if views >= 1_000_000:
            score += 8
        elif views >= 100_000:
            score += 4

        scored.append((score, {
            "url": url,
            "title": title,
            "uploader": channel,
            "duration": format_duration(dur_sec) if dur_sec else "",
            "durationSec": dur_sec,
            "thumbnail": thumb,
            "badge": badge,
            "isOfficial": is_official,
        }))

    scored.sort(key=lambda x: x[0], reverse=True)
    results = [item for _, item in scored]
    if results:
        results[0]["isBestMatch"] = True

    out = {"query": q_clean, "results": results}
    with META_CACHE_LOCK:
        _cache_put(SEARCH_CACHE, cache_key, out, SEARCH_CACHE_MAX)
    return out


def inspect_playlist(playlist_url: str, cookies_browser: str | None = None, highlight_id: str = "") -> dict:
    """Fast flat extraction of all items in a YouTube playlist or show."""
    deps = check_dependencies()
    if not deps["yt_dlp"]:
        raise RuntimeError("yt-dlp is not installed on this server/machine.")

    settings = load_settings()
    use_cookie_file = (cookies_browser == "__file__") or (cookies_browser is None and settings.get("useCookiesFile") and COOKIES_TXT_PATH.is_file())
    cb = ""
    if not use_cookie_file:
        cb = (cookies_browser if cookies_browser is not None else settings.get("cookiesBrowser") or "").strip().lower()
        if cb not in ALLOWED_COOKIE_BROWSERS:
            cb = ""
    cookie_key = "__file__" if use_cookie_file else cb
    cache_key = ("playlist", playlist_url, cookie_key)

    with META_CACHE_LOCK:
        cached = META_CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < META_CACHE_TTL:
            out = dict(cached[1])
            out["highlightId"] = highlight_id
            return out

    ytdlp = get_ytdlp_lib()
    if ytdlp is not None:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "skip_download": True,
            "socket_timeout": 12,
        }
        js_rt = _default_js_runtimes()
        if js_rt:
            ydl_opts["js_runtimes"] = js_rt
        remote_comps = _default_remote_components()
        if remote_comps:
            ydl_opts["remote_components"] = remote_comps
        if use_cookie_file and COOKIES_TXT_PATH.is_file():
            ydl_opts["cookiefile"] = str(COOKIES_TXT_PATH)
        elif cb:
            ydl_opts["cookiesfrombrowser"] = (cb,)
        try:
            with ytdlp.YoutubeDL(ydl_opts) as ydl:
                data = ydl.extract_info(playlist_url, download=False) or {}
        except Exception as exc:
            raise RuntimeError(str(exc))
    else:
        cmd = ["yt-dlp", "--flat-playlist", "--dump-single-json", "--no-warnings"]
        js_rt = _default_js_runtimes()
        if js_rt:
            cmd += ["--js-runtimes", next(iter(js_rt.keys()))]
        for rc in _default_remote_components():
            cmd += ["--remote-components", rc]
        if use_cookie_file and COOKIES_TXT_PATH.is_file():
            cmd += ["--cookies", str(COOKIES_TXT_PATH)]
        elif cb:
            cmd += ["--cookies-from-browser", cb]
        cmd.append(playlist_url)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, env=clean_subprocess_env())
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Could not load playlist").strip().splitlines()
            raise RuntimeError(err_msg[-1] if err_msg else "yt-dlp failed to load playlist")
        data = json.loads(proc.stdout)

    raw_entries = data.get("entries") or []
    entries = []
    for idx, e in enumerate(raw_entries, 1):
        if not isinstance(e, dict):
            continue
        vid_id = (e.get("id") or "").strip()
        title = (e.get("title") or "").strip()
        if title in ("[Deleted video]", "[Private video]"):
            continue
        item_url = (e.get("url") or e.get("webpage_url") or "").strip()
        if item_url and not item_url.startswith("http"):
            item_url = f"https://www.youtube.com/watch?v={item_url}"
        if not item_url and vid_id:
            item_url = f"https://www.youtube.com/watch?v={vid_id}"
        if not item_url:
            continue
        dur_sec = int(e.get("duration") or 0)
        thumbs = e.get("thumbnails") or []
        thumb = thumbs[-1].get("url") if thumbs else (e.get("thumbnail") or "")
        entries.append({
            "index": idx,
            "id": vid_id,
            "url": item_url,
            "title": title or f"Item {idx}",
            "uploader": (e.get("channel") or e.get("uploader") or data.get("uploader") or data.get("channel") or "").strip(),
            "duration": format_duration(dur_sec) if dur_sec else "",
            "durationSec": dur_sec,
            "thumbnail": thumb,
        })

    result = {
        "isPlaylist": True,
        "url": playlist_url,
        "title": (data.get("title") or "Playlist").strip(),
        "uploader": (data.get("uploader") or data.get("channel") or "").strip(),
        "count": len(entries),
        "highlightId": highlight_id,
        "entries": entries,
    }
    with META_CACHE_LOCK:
        _cache_put(META_CACHE, cache_key, result, META_CACHE_MAX)
    return result


def inspect_url(url: str, cookies_browser: str | None = None) -> dict:
    deps = check_dependencies()
    if not deps["yt_dlp"]:
        raise RuntimeError("yt-dlp is not installed on this server/machine.")

    url = normalize_media_url(url)
    settings = load_settings()
    use_cookie_file = (cookies_browser == "__file__") or (cookies_browser is None and settings.get("useCookiesFile") and COOKIES_TXT_PATH.is_file())
    cb = ""
    if not use_cookie_file:
        cb = (cookies_browser if cookies_browser is not None else settings.get("cookiesBrowser") or "").strip().lower()
        if cb not in ALLOWED_COOKIE_BROWSERS:
            cb = ""
    cache_key = (url, "__file__" if use_cookie_file else cb)

    with META_CACHE_LOCK:
        cached = META_CACHE.get(cache_key)
        if cached and (time.time() - cached[0]) < META_CACHE_TTL:
            return cached[1]

    ytdlp = get_ytdlp_lib()
    if ytdlp is not None:
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "skip_download": True,
            "socket_timeout": 12,
            "playlist_items": "1",
        }
        js_rt = _default_js_runtimes()
        if js_rt:
            ydl_opts["js_runtimes"] = js_rt
        remote_comps = _default_remote_components()
        if remote_comps:
            ydl_opts["remote_components"] = remote_comps
        if use_cookie_file and COOKIES_TXT_PATH.is_file():
            ydl_opts["cookiefile"] = str(COOKIES_TXT_PATH)
        elif cb:
            ydl_opts["cookiesfrombrowser"] = (cb,)
        try:
            with ytdlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            raise RuntimeError(str(exc))
        if not info:
            raise RuntimeError("Could not extract media info from this link.")
    else:
        cmd = ["yt-dlp", "--dump-single-json", "--no-playlist", "--no-warnings", "--playlist-items", "1"]
        js_rt = _default_js_runtimes()
        if js_rt:
            cmd += ["--js-runtimes", next(iter(js_rt.keys()))]
        for rc in _default_remote_components():
            cmd += ["--remote-components", rc]
        if use_cookie_file and COOKIES_TXT_PATH.is_file():
            cmd += ["--cookies", str(COOKIES_TXT_PATH)]
        elif cb:
            cmd += ["--cookies-from-browser", cb]
        cmd.append(url)
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45, env=clean_subprocess_env())
        if proc.returncode != 0:
            err_msg = (proc.stderr or proc.stdout or "Could not read link").strip().splitlines()
            raise RuntimeError(err_msg[-1] if err_msg else "yt-dlp failed to analyze URL")
        info = json.loads(proc.stdout)

    # Unwrap multi-entry pages (Instagram carousels, Reddit galleries, Twitter threads, generic embeds)
    if (not info.get("formats")) and info.get("entries"):
        entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
        if entries:
            first = entries[0]
            if not first.get("formats") and first.get("url") and first.get("url") != url and ytdlp is not None:
                try:
                    sub_opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "skip_download": True, "socket_timeout": 12}
                    js_rt = _default_js_runtimes()
                    if js_rt:
                        sub_opts["js_runtimes"] = js_rt
                    remote_comps = _default_remote_components()
                    if remote_comps:
                        sub_opts["remote_components"] = remote_comps
                    if use_cookie_file and COOKIES_TXT_PATH.is_file():
                        sub_opts["cookiefile"] = str(COOKIES_TXT_PATH)
                    elif cb:
                        sub_opts["cookiesfrombrowser"] = (cb,)
                    with ytdlp.YoutubeDL(sub_opts) as ydl:
                        sub = ydl.extract_info(first["url"], download=False)
                        if sub:
                            first = sub
                except Exception:
                    pass
            info = first

    formats = info.get("formats") or []

    video_by_height = {}
    best_audio = None
    native_m4a = None
    has_any_video_format = False
    fallback_video_size = 0
    fallback_video_codec = "mp4"

    for f in formats:
        raw_vcodec = f.get("vcodec")
        raw_acodec = f.get("acodec")
        protocol = (f.get("protocol") or "").lower()
        ext = (f.get("ext") or "m4a").lower()
        if ext == "mhtml" or protocol == "mhtml":
            continue

        height = f.get("height")
        if not height and isinstance(f.get("resolution"), str):
            m_res = re.search(r"(\d+)x(\d+)", f["resolution"])
            if m_res:
                height = int(m_res.group(2))
            else:
                m_p = re.search(r"(\d{3,4})p", f["resolution"])
                if m_p:
                    height = int(m_p.group(1))
        abr = f.get("abr") or f.get("tbr") or 0
        size = f.get("filesize") or f.get("filesize_approx") or 0
        fmt_id = str(f.get("format_id") or "")

        if raw_vcodec == "none" and raw_acodec not in (None, "none"):
            acodec = str(raw_acodec)
            is_lossless = acodec.lower() in ("flac", "alac", "pcm", "wav", "pcm_s16le", "pcm_s24le") or ext in ("flac", "wav", "aiff")
            candidate = {
                "formatId": fmt_id,
                "codec": acodec,
                "ext": ext,
                "abr": round(abr) if abr else 0,
                "size": size,
                "lossless": is_lossless,
            }
            if best_audio is None or (is_lossless and not best_audio["lossless"]) or (is_lossless == best_audio["lossless"] and candidate["abr"] > best_audio["abr"]):
                best_audio = candidate

            if ext == "m4a" and (native_m4a is None or candidate["abr"] > native_m4a["abr"]):
                native_m4a = candidate

        is_video_stream = (raw_vcodec != "none") and (
            bool(height and height >= 144)
            or ext in ("mp4", "mkv", "mov", "m4v", "ts", "flv")
            or (raw_vcodec not in (None, "none"))
        )
        if is_video_stream:
            has_any_video_format = True
            if size > fallback_video_size:
                fallback_video_size = size
            if raw_vcodec not in (None, "none"):
                fallback_video_codec = str(raw_vcodec).split(".")[0]
            if height and height >= 144:
                fps = f.get("fps") or 30
                existing = video_by_height.get(height)
                if existing is None or (f.get("tbr") or 0) > (existing.get("tbr") or 0):
                    video_by_height[height] = {
                        "height": int(height),
                        "fps": int(round(fps)) if fps else 30,
                        "vcodec": str(raw_vcodec or ext).split(".")[0],
                        "tbr": f.get("tbr") or 0,
                        "size": size,
                    }

    if not video_by_height and info.get("height") and info.get("height") >= 144 and info.get("vcodec") != "none" and (info.get("ext") or "").lower() != "mhtml":
        h = int(info["height"])
        fps = info.get("fps") or 30
        video_by_height[h] = {
            "height": h,
            "fps": int(round(fps)) if fps else 30,
            "vcodec": str(info.get("vcodec") or info.get("ext") or "mp4").split(".")[0],
            "tbr": info.get("tbr") or 0,
            "size": info.get("filesize") or info.get("filesize_approx") or 0,
        }

    had_separate_audio = best_audio is not None

    if best_audio is None:
        ext = (info.get("ext") or "m4a").lower()
        acodec = (info.get("acodec") or ext).lower()
        best_audio = {
            "formatId": str(info.get("format_id") or ""),
            "codec": acodec,
            "ext": ext,
            "abr": round(info.get("abr") or 0),
            "size": info.get("filesize") or info.get("filesize_approx") or 0,
            "lossless": ext in ("flac", "wav", "aiff") or "flac" in acodec or "pcm" in acodec,
        }

    duration_sec = int(info.get("duration") or 0)

    def _est_bytes(kbps: float) -> int:
        if kbps and kbps > 0 and duration_sec > 0:
            return int(kbps * 1000 / 8 * duration_sec)
        return 0

    if not best_audio.get("size") and best_audio.get("abr"):
        best_audio["size"] = _est_bytes(best_audio["abr"])
        best_audio["estimated"] = True
    if native_m4a and not native_m4a.get("size") and native_m4a.get("abr"):
        native_m4a["size"] = _est_bytes(native_m4a["abr"])
        native_m4a["estimated"] = True

    def _fmt_size(num_bytes: int, estimated: bool = False) -> str:
        s = format_bytes(num_bytes)
        return f"~{s}" if (s and estimated) else s

    audio_size = best_audio.get("size") or 0
    resolutions = []
    for h in sorted(video_by_height.keys(), reverse=True):
        v = video_by_height[h]
        label = (
            "8K" if h >= 4320 else
            "4K" if h >= 2160 else
            "2K" if h >= 1440 else
            f"{h}p"
        )
        v_size = v["size"]
        v_est = False
        if not v_size and v.get("tbr"):
            v_size = _est_bytes(v["tbr"])
            v_est = True
        est_total = (v_size + audio_size) if v_size else 0
        resolutions.append({
            "height": h,
            "label": label,
            "detail": f"{h}p" + (f" {v['fps']}fps" if v["fps"] > 35 else ""),
            "codec": v["vcodec"],
            "sizeText": _fmt_size(est_total, v_est or bool(best_audio.get("estimated"))),
        })

    if not resolutions and (has_any_video_format or (info.get("ext") or "").lower() in ("mp4", "mkv", "mov", "m4v", "webm")):
        fb_size = fallback_video_size or (info.get("filesize") or info.get("filesize_approx") or 0)
        resolutions.append({
            "height": 0,
            "label": "Best",
            "detail": "Original Video",
            "codec": fallback_video_codec,
            "sizeText": format_bytes(fb_size),
        })

    extractor_key = (info.get("extractor_key") or "Web")
    prefer_video = bool(resolutions) and (
        not had_separate_audio
        or extractor_key.lower() in ("instagram", "tiktok", "twitter", "facebook", "reddit", "vimeo", "twitch", "generic", "dailymotion", "streamable")
    )

    audio_sizes = {
        "original": _fmt_size(best_audio["size"], bool(best_audio.get("estimated"))),
        "m4a": _fmt_size(native_m4a["size"], bool(native_m4a.get("estimated"))) if native_m4a else _fmt_size(_est_bytes(192), True),
        "mp3": _fmt_size(_est_bytes(260), True),
        "flac": _fmt_size(_est_bytes(900), True),
        "wav": _fmt_size(_est_bytes(1411), True),
    }

    result = {
        "url": url,
        "title": info.get("title") or "Untitled Media",
        "uploader": info.get("uploader") or info.get("channel") or "Unknown",
        "duration": format_duration(info.get("duration")),
        "durationSec": duration_sec,
        "thumbnail": info.get("thumbnail") or "",
        "extractor": extractor_key,
        "preferVideo": prefer_video,
        "meta": parse_clean_metadata(info),
        "resolutions": resolutions,
        "audioSizes": audio_sizes,
        "nativeAudio": {
            "formatId": best_audio["formatId"],
            "codec": best_audio["codec"],
            "ext": best_audio["ext"],
            "abr": best_audio["abr"],
            "lossless": best_audio["lossless"],
            "sizeText": audio_sizes["original"],
        },
        "nativeM4a": {
            "formatId": native_m4a["formatId"],
            "abr": native_m4a["abr"],
            "sizeText": audio_sizes["m4a"],
        } if native_m4a else None,
    }
    with META_CACHE_LOCK:
        _cache_put(META_CACHE, cache_key, result, META_CACHE_MAX)
    return result


def update_task(task_id: str, **kwargs):
    with TASKS_LOCK:
        if task_id in TASKS:
            TASKS[task_id].update(kwargs)


def run_download_worker(task_id: str, payload: dict):
    url = normalize_media_url(payload.get("url", "").strip())
    mode = payload.get("mode", "audio")
    height = payload.get("height")
    container = (payload.get("container") or "mp4").lower()
    audio_format = (payload.get("audioFormat") or "original").lower()
    audio_format_id = (payload.get("audioFormatId") or "").strip()
    native_m4a_id = (payload.get("nativeM4aId") or "").strip()
    embed_tags = bool(payload.get("embedTags", True))
    embed_lyrics = bool(payload.get("embedLyrics", True))
    save_lrc = bool(payload.get("saveLrc", True))
    thumbnail_url = (payload.get("thumbnail") or "").strip()
    duration_sec = int(payload.get("durationSec") or 0)
    meta = payload.get("meta") or {}

    # Deterministic temp dir per URL + format so retrying resumes partial .part / .aria2 files
    resume_key = hashlib.sha1(f"{url}|{mode}|{height}|{container}|{audio_format}|{audio_format_id}".encode("utf-8")).hexdigest()[:12]
    job_tmp_dir = TMP_ROOT / resume_key
    job_tmp_dir.mkdir(parents=True, exist_ok=True)
    completed_ok = False

    settings = load_settings()
    req_cb = payload.get("cookiesBrowser")
    use_cookie_file = (req_cb == "__file__") or (req_cb is None and settings.get("useCookiesFile") and COOKIES_TXT_PATH.is_file())
    cb = ""
    if not use_cookie_file:
        cb = str(req_cb if req_cb is not None else settings.get("cookiesBrowser") or "").strip().lower()
        if cb not in ALLOWED_COOKIE_BROWSERS:
            cb = ""

    out_template = str(job_tmp_dir / "%(title).120B.%(ext)s")
    has_aria2c = shutil.which("aria2c") is not None
    update_task(task_id, status="running", progress=5, stage="Starting download (16x turbo)..." if has_aria2c else "Starting download...")

    try:
        ytdlp = get_ytdlp_lib()
        use_cli_aria2 = has_aria2c and not getattr(sys, "frozen", False)
        if ytdlp is not None and not use_cli_aria2:
            def _prog_hook(d):
                st = d.get("status")
                if st == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    done = d.get("downloaded_bytes") or 0
                    if total > 0:
                        pct = min(92, max(5, int((done / total) * 92)))
                        stage = f"Downloading {format_bytes(done)} / {format_bytes(total)}"
                    else:
                        pct = 25
                        stage = f"Downloading {format_bytes(done)}" if done else "Downloading..."
                    spd = d.get("speed")
                    eta = d.get("eta")
                    if spd and spd > 0:
                        stage += f" • {format_bytes(spd)}/s"
                    if eta is not None and eta >= 0:
                        stage += f" • ETA {format_duration(eta)}"
                    update_task(task_id, progress=pct, stage=stage)
                elif st == "finished":
                    update_task(task_id, progress=93, stage="FFmpeg finishing file...")

            def _pp_hook(d):
                if d.get("status") == "started":
                    update_task(task_id, progress=95, stage="FFmpeg finishing file...")

            ydl_opts = {
                "outtmpl": out_template,
                "noplaylist": True,
                "playlist_items": "1",
                "quiet": True,
                "no_warnings": True,
                "continuedl": True,
                "retries": 15,
                "fragment_retries": 15,
                "file_access_retries": 5,
                "retry_sleep_functions": {"http": lambda n: min(15, 2 * n), "fragment": lambda n: min(15, 2 * n)},
                "concurrent_fragment_downloads": 8,
                "http_chunk_size": 10 * 1024 * 1024,
                "socket_timeout": 45,
                "progress_hooks": [_prog_hook],
                "postprocessor_hooks": [_pp_hook],
            }
            js_rt = _default_js_runtimes()
            if js_rt:
                ydl_opts["js_runtimes"] = js_rt
            remote_comps = _default_remote_components()
            if remote_comps:
                ydl_opts["remote_components"] = remote_comps
            if use_cookie_file and COOKIES_TXT_PATH.is_file():
                ydl_opts["cookiefile"] = str(COOKIES_TXT_PATH)
            elif cb:
                ydl_opts["cookiesfrombrowser"] = (cb,)
            postprocessors = []

            if mode == "video":
                if height and int(height) > 0:
                    ydl_opts["format"] = f"bestvideo[height<={int(height)}]+bestaudio/best[height<={int(height)}]/best"
                else:
                    ydl_opts["format"] = "bestvideo+bestaudio/best"
                if container in ("mp4", "mkv", "webm"):
                    ydl_opts["merge_output_format"] = container
                if embed_tags:
                    postprocessors.append({"key": "FFmpegMetadata"})
                    if container in ("mp4", "mkv"):
                        ydl_opts["writethumbnail"] = True
                        postprocessors.append({"key": "EmbedThumbnail"})
            else:
                safe_id_re = re.compile(r"^[A-Za-z0-9._+-]+$")
                if audio_format == "original":
                    if audio_format_id and safe_id_re.match(audio_format_id):
                        ydl_opts["format"] = audio_format_id
                    else:
                        ydl_opts["format"] = "bestaudio/best"
                elif audio_format == "m4a" and native_m4a_id and safe_id_re.match(native_m4a_id):
                    ydl_opts["format"] = native_m4a_id
                else:
                    ydl_opts["format"] = "bestaudio/best"
                    postprocessors.append({
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": audio_format,
                        "preferredquality": "0" if audio_format == "mp3" else "5",
                    })
                    postprocessors.append({"key": "FFmpegMetadata"})

            if postprocessors:
                ydl_opts["postprocessors"] = postprocessors

            with ytdlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([url])
        else:
            ytdlp_cmd = [sys.executable, "-m", "yt_dlp"] if (ytdlp is not None and not getattr(sys, "frozen", False)) else ["yt-dlp"]
            cmd = ytdlp_cmd + [
                "--newline",
                "--no-playlist",
                "--playlist-items", "1",
                "--no-warnings",
                "--continue",
                "--retries", "15",
                "--fragment-retries", "15",
                "--file-access-retries", "5",
                "--retry-sleep", "3",
                "--socket-timeout", "45",
                "-N", "8",
                "--http-chunk-size", "10M",
                "-o", out_template,
            ]
            js_rt = _default_js_runtimes()
            if js_rt:
                cmd += ["--js-runtimes", next(iter(js_rt.keys()))]
            for rc in _default_remote_components():
                cmd += ["--remote-components", rc]
            if use_cookie_file and COOKIES_TXT_PATH.is_file():
                cmd += ["--cookies", str(COOKIES_TXT_PATH)]
            elif cb:
                cmd += ["--cookies-from-browser", cb]
            if has_aria2c:
                cmd += [
                    "--downloader", "http:aria2c",
                    "--downloader", "https:aria2c",
                    "--downloader-args", "aria2c:-x 16 -s 16 -k 1M --max-tries=10 --retry-wait=3 --timeout=45 --connect-timeout=20 --continue=true --file-allocation=none --summary-interval=1 --console-log-level=warn",
                ]

            if mode == "video":
                if height and int(height) > 0:
                    cmd += ["-f", f"bestvideo[height<={int(height)}]+bestaudio/best[height<={int(height)}]/best"]
                else:
                    cmd += ["-f", "bestvideo+bestaudio/best"]
                if container in ("mp4", "mkv", "webm"):
                    cmd += ["--merge-output-format", container]
                if embed_tags:
                    cmd += ["--embed-metadata"]
                    if container in ("mp4", "mkv"):
                        cmd += ["--embed-thumbnail"]
            else:
                safe_id_re = re.compile(r"^[A-Za-z0-9._+-]+$")
                if audio_format == "original":
                    if audio_format_id and safe_id_re.match(audio_format_id):
                        cmd += ["-f", audio_format_id]
                    else:
                        cmd += ["-f", "bestaudio/best"]
                elif audio_format == "m4a" and native_m4a_id and safe_id_re.match(native_m4a_id):
                    cmd += ["-f", native_m4a_id]
                else:
                    cmd += ["-f", "bestaudio/best", "-x", "--audio-format", audio_format]
                    if audio_format == "mp3":
                        cmd += ["--audio-quality", "0"]
                    cmd += ["--add-metadata"]

            cmd.append(url)
            progress_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%(?:\s+of\s+~?\s*([^\s]+))?")
            speed_re = re.compile(r"at\s+([^\s]+/s)")
            eta_re = re.compile(r"ETA\s+([0-9:]+)")
            aria_re = re.compile(r"([0-9.]+[KMGT]?i?B/[0-9.]+[KMGT]?i?B)\((\d+)%\)")
            aria_dl_re = re.compile(r"DL:([^\s\]]+)")
            aria_eta_re = re.compile(r"ETA:([^\s\]]+)")

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                env=clean_subprocess_env(),
                start_new_session=(not IS_WINDOWS),
            )
            with TASKS_LOCK:
                if task_id in CANCELLED_TASKS:
                    try:
                        if not IS_WINDOWS:
                            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                        else:
                            proc.terminate()
                    except Exception:
                        pass
                    return
                TASK_PROCS[task_id] = proc
            last_lines = []
            for raw_line in proc.stdout:
                with TASKS_LOCK:
                    if task_id in CANCELLED_TASKS:
                        break
                line = raw_line.strip()
                if not line:
                    continue
                last_lines.append(line)
                if len(last_lines) > 10:
                    last_lines.pop(0)

                m_pct = progress_re.search(line)
                m_aria = aria_re.search(line) if not m_pct else None
                if m_pct:
                    pct = min(92, max(5, int(float(m_pct.group(1)) * 0.92)))
                    size_str = m_pct.group(2)
                    m_spd = speed_re.search(line)
                    m_eta = eta_re.search(line)
                    stage = f"Downloading ({size_str})" if size_str else "Downloading"
                    if m_spd:
                        stage += f" • {m_spd.group(1)}"
                    if m_eta:
                        stage += f" • ETA {m_eta.group(1)}"
                    update_task(task_id, progress=pct, stage=stage)
                elif m_aria:
                    pct = min(92, max(5, int(int(m_aria.group(2)) * 0.92)))
                    stage = f"Downloading {m_aria.group(1)}"
                    m_dl = aria_dl_re.search(line)
                    m_aeta = aria_eta_re.search(line)
                    if m_dl:
                        stage += f" • {m_dl.group(1)}/s"
                    if m_aeta:
                        stage += f" • ETA {m_aeta.group(1)}"
                    update_task(task_id, progress=pct, stage=stage)
                elif "[Merger]" in line or "[ExtractAudio]" in line or "[Metadata]" in line:
                    update_task(task_id, progress=95, stage="FFmpeg finishing file...")

            ret = proc.wait()
            with TASKS_LOCK:
                TASK_PROCS.pop(task_id, None)
                was_cancelled = task_id in CANCELLED_TASKS
            if was_cancelled:
                update_task(task_id, status="cancelled", progress=0, stage="Cancelled")
                return
            if ret != 0:
                err = last_lines[-1] if last_lines else f"yt-dlp exited with code {ret}"
                raise RuntimeError(err)

        produced = [
            p for p in job_tmp_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp", ".aria2"))
        ]
        if not produced:
            raise RuntimeError("Download finished but no output file was found.")

        produced.sort(key=lambda p: p.stat().st_size, reverse=True)
        staged_file = produced[0]

        extras_badges = []
        if mode == "audio" and embed_tags:
            update_task(task_id, progress=96, stage="Fetching cover art & lyrics...")
            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_cover = pool.submit(fetch_square_cover_art, thumbnail_url, job_tmp_dir)
                fut_lyrics = (
                    pool.submit(fetch_lyrics, meta.get("title", ""), meta.get("artist", ""), duration_sec)
                    if embed_lyrics
                    else None
                )
                cover_bytes = fut_cover.result()
                plain_lyr, synced_lyr = fut_lyrics.result() if fut_lyrics else ("", "")
            tag_info = tag_audio_file(
                staged_file,
                meta=meta,
                cover_bytes=cover_bytes,
                plain_lyrics=plain_lyr,
                synced_lyrics=synced_lyr,
                save_lrc=save_lrc,
            )
            if tag_info["hasCover"]:
                extras_badges.append("Cover")
            if tag_info["tagged"]:
                extras_badges.append("Tags")
            if tag_info["hasLyrics"]:
                extras_badges.append("Synced Lyrics" if synced_lyr else "Lyrics")

        final_path = safe_move_to_downloads(staged_file)
        staged_lrc = staged_file.with_suffix(".lrc")
        if staged_lrc.is_file():
            try:
                shutil.move(str(staged_lrc), str(final_path.with_suffix(".lrc")))
                extras_badges.append(".lrc")
            except Exception:
                pass

        size_text = format_bytes(final_path.stat().st_size)
        extra_str = f" • {' + '.join(extras_badges)}" if extras_badges else ""

        completed_ok = True
        update_task(
            task_id,
            status="done",
            progress=100,
            stage=f"Saved ({size_text}){extra_str}",
            filename=final_path.name,
            filepath=str(final_path),
            sizeText=size_text,
        )
    except Exception as exc:
        with TASKS_LOCK:
            TASK_PROCS.pop(task_id, None)
            was_cancelled = task_id in CANCELLED_TASKS
        if was_cancelled:
            update_task(task_id, status="cancelled", progress=0, stage="Cancelled")
            return
        clean_err = re.sub(r"\.?\s*(?:Also\s+)?See\s+https?://\S+", "", str(exc), flags=re.IGNORECASE).strip()
        update_task(task_id, status="error", progress=0, stage=clean_err or str(exc))
    finally:
        with TASKS_LOCK:
            TASK_PROCS.pop(task_id, None)
            CANCELLED_TASKS.discard(task_id)
        if completed_ok:
            shutil.rmtree(job_tmp_dir, ignore_errors=True)


# =============================================================================
# SERVICE WORKER & UNIVERSAL PWA + DESKTOP UI (ANDROID / IOS / MAC / WIN / LINUX)
# =============================================================================

SW_JS = r"""
const CACHE_NAME = 'omnifetch-v3';
self.addEventListener('install', (e) => {
  self.skipWaiting();
});
self.addEventListener('activate', (e) => {
  e.waitUntil(clients.claim());
});
self.addEventListener('fetch', (e) => {
  if (e.request.method !== 'GET') return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
});
"""

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#0b0b0f" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="OmniFetch" />
  <link rel="apple-touch-icon" href="/icon.svg" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <title>OmniFetch</title>
  <style>
    :root {
      --bg: #07090e;
      --card: rgba(20, 24, 34, 0.58);
      --card-2: rgba(255, 255, 255, 0.045);
      --card-hover: rgba(255, 255, 255, 0.085);
      --border: rgba(255, 255, 255, 0.11);
      --border-hi: rgba(255, 255, 255, 0.22);
      --glass-top: inset 0 1px 0 rgba(255, 255, 255, 0.15), inset 0 -1px 0 rgba(255, 255, 255, 0.03);
      --glass-grad: linear-gradient(155deg, rgba(255, 255, 255, 0.085) 0%, rgba(255, 255, 255, 0.02) 45%, rgba(16, 185, 129, 0.035) 100%);
      --text: #f5f7fb;
      --text-2: #a9b2c6;
      --muted: #6f788f;
      --accent: #10b981;
      --accent-2: #34d399;
      --accent-soft: rgba(16, 185, 129, 0.16);
      --accent-border: rgba(52, 211, 153, 0.45);
      --amber: #f59e0b;
      --amber-soft: rgba(245, 158, 11, 0.14);
      --red: #f43f5e;
      --red-soft: rgba(244, 63, 94, 0.15);
      --shadow: 0 22px 54px -22px rgba(0, 0, 0, 0.78), var(--glass-top);
      --ease: cubic-bezier(0.22, 1, 0.36, 1);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; -webkit-tap-highlight-color: transparent; }

    html, body {
      width: 100%;
      min-height: 100vh;
      overflow-x: hidden;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
      -webkit-font-smoothing: antialiased;
      line-height: 1.45;
    }

    body {
      position: relative;
      padding: calc(18px + env(safe-area-inset-top)) 16px calc(76px + env(safe-area-inset-bottom));
    }
    body::before {
      content: "";
      position: fixed;
      inset: 0;
      z-index: -1;
      pointer-events: none;
      transform: translateZ(0);
      background:
        radial-gradient(ellipse 75% 42% at 22% -8%, rgba(16, 185, 129, 0.20), transparent 68%),
        radial-gradient(ellipse 60% 38% at 88% 8%, rgba(56, 189, 248, 0.14), transparent 65%),
        radial-gradient(ellipse 55% 40% at 50% 105%, rgba(99, 102, 241, 0.11), transparent 70%);
    }

    .app {
      width: 100%;
      max-width: 680px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 15px;
    }

    .workspace {
      display: flex;
      flex-direction: column;
      gap: 15px;
      width: 100%;
    }
    .main-col, .side-col {
      display: flex;
      flex-direction: column;
      gap: 15px;
      min-width: 0;
    }

    @media (min-width: 1020px) {
      .app { max-width: 1120px; }
      .workspace {
        display: grid;
        grid-template-columns: minmax(0, 1.3fr) minmax(330px, 0.85fr);
        align-items: start;
        gap: 18px;
      }
      .side-col {
        position: sticky;
        top: 18px;
      }
    }

    .opt-size {
      font-size: 10.5px;
      font-weight: 600;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--accent-2);
      margin-top: 2px;
      opacity: 0.9;
    }
    .jobs-empty {
      text-align: center;
      padding: 26px 14px;
      border-radius: 14px;
      border: 1px dashed var(--border-hi);
      background: rgba(255, 255, 255, 0.015);
      color: var(--muted);
      font-size: 12.5px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 8px;
    }
    .jobs-empty svg { opacity: 0.55; }
    .jobs-head-right {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .clear-done-btn {
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text-2);
      font-size: 10.5px;
      font-weight: 600;
      padding: 3px 8px;
      border-radius: 7px;
      cursor: pointer;
      text-transform: none;
    }
    .clear-done-btn:hover { border-color: var(--border-hi); color: var(--text); }

    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 14px;
      border-radius: 18px;
      background: rgba(18, 22, 32, 0.72);
      background-image: var(--glass-grad);
      backdrop-filter: blur(8px) saturate(135%);
      -webkit-backdrop-filter: blur(8px) saturate(135%);
      border: 1px solid var(--border);
      box-shadow: var(--shadow);
    }
    .brand { display: flex; align-items: center; gap: 9px; }
    .logo-box {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      background: linear-gradient(145deg, #1d2422, #121218);
      border: 1px solid var(--accent-border);
      display: grid;
      place-items: center;
      color: var(--accent-2);
      box-shadow: 0 4px 18px -6px rgba(16, 185, 129, 0.55);
    }
    .brand-title { font-size: 17px; font-weight: 750; letter-spacing: -0.03em; }
    .ver-pill {
      font-size: 10px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--accent-2);
      background: var(--accent-soft);
      border: 1px solid var(--accent-border);
      padding: 2px 7px;
      border-radius: 999px;
    }

    .top-actions { display: flex; align-items: center; gap: 7px; }
    .chip-btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 34px;
      padding: 0 11px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text-2);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .chip-btn:hover { background: var(--card-2); border-color: var(--border-hi); color: var(--text); }
    .chip-btn.ok { color: var(--accent-2); border-color: var(--accent-border); background: var(--accent-soft); }
    .chip-btn:disabled { opacity: 0.55; cursor: default; }

    .search-bar {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 7px 7px 7px 14px;
      border-radius: 18px;
      background: rgba(18, 22, 32, 0.74);
      background-image: var(--glass-grad);
      backdrop-filter: blur(8px) saturate(135%);
      -webkit-backdrop-filter: blur(8px) saturate(135%);
      border: 1px solid var(--border-hi);
      box-shadow: var(--shadow);
      transition: border-color 0.18s var(--ease), transform 0.18s var(--ease);
    }
    .search-bar:focus-within {
      border-color: var(--accent-border);
      box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.12), var(--shadow);
    }
    .search-icon { color: var(--muted); display: flex; flex-shrink: 0; }
    .search-input {
      flex: 1;
      min-width: 0;
      background: transparent;
      border: none;
      outline: none;
      color: var(--text);
      font-size: 14px;
      padding: 9px 6px;
    }
    .search-input::placeholder { color: var(--muted); }

    .ghost-btn {
      height: 36px;
      padding: 0 10px;
      border-radius: 10px;
      border: none;
      background: transparent;
      color: var(--text-2);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
    }
    .ghost-btn:hover { background: rgba(255, 255, 255, 0.07); color: var(--text); }

    .btn-primary {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      height: 38px;
      padding: 0 18px;
      border-radius: 11px;
      border: none;
      background: var(--accent);
      color: #04130d;
      font-size: 13px;
      font-weight: 700;
      cursor: pointer;
      transition: transform 0.12s ease, filter 0.15s ease;
      white-space: nowrap;
    }
    .btn-primary:hover { filter: brightness(1.08); }
    .btn-primary:active { transform: scale(0.985); }
    .btn-primary:disabled { opacity: 0.45; cursor: not-allowed; filter: none; }

    .btn-download { width: 100%; height: 48px; border-radius: 13px; font-size: 14.5px; font-weight: 750; }

    .welcome {
      background: rgba(17, 21, 31, 0.76);
      background-image: var(--glass-grad);
      border: 1px solid var(--border);
      border-radius: 22px;
      padding: 34px 22px;
      text-align: center;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 11px;
      box-shadow: var(--shadow);
    }
    .welcome h2 { font-size: 17px; font-weight: 700; letter-spacing: -0.02em; }
    .welcome p { font-size: 13px; color: var(--text-2); max-width: 440px; }
    .site-pills { display: flex; flex-wrap: wrap; justify-content: center; gap: 7px; margin-top: 4px; }
    .site-pill {
      font-size: 11.5px;
      font-weight: 500;
      color: var(--text-2);
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--card-2);
      border: 1px solid var(--border);
    }

    .notice {
      display: flex;
      align-items: flex-start;
      gap: 9px;
      font-size: 12px;
      line-height: 1.45;
      padding: 10px 13px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: rgba(255, 255, 255, 0.03);
      color: var(--text-2);
    }
    .notice svg { flex-shrink: 0; margin-top: 1px; }
    .notice.ok { border-color: rgba(16, 185, 129, 0.3); background: var(--accent-soft); color: #a7f3d0; }
    .notice.warn { border-color: rgba(245, 158, 11, 0.3); background: var(--amber-soft); color: #fde68a; }
    .notice.err { border-color: rgba(244, 63, 94, 0.34); background: var(--red-soft); color: #fecdd3; }

    .card {
      position: relative;
      overflow: hidden;
      background: rgba(17, 21, 31, 0.78);
      background-image: var(--glass-grad);
      border: 1px solid var(--border);
      border-radius: 22px;
      padding: 20px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      box-shadow: var(--shadow);
      animation: fadeUp 0.22s var(--ease);
    }
    .skel-line {
      height: 13px;
      border-radius: 8px;
      background: linear-gradient(90deg, rgba(255,255,255,0.04) 25%, rgba(255,255,255,0.10) 50%, rgba(255,255,255,0.04) 75%);
      background-size: 200% 100%;
      animation: shimmer 1.2s linear infinite;
    }
    @keyframes shimmer { from { background-position: 200% 0; } to { background-position: -200% 0; } }
    .toast-pill {
      position: fixed;
      right: 18px;
      bottom: 18px;
      z-index: 120;
      padding: 9px 14px;
      border-radius: 12px;
      background: rgba(18, 24, 34, 0.92);
      border: 1px solid var(--accent-border);
      color: var(--accent-2);
      font-size: 12px;
      font-weight: 650;
      box-shadow: 0 14px 36px -12px rgba(0, 0, 0, 0.85);
      opacity: 0;
      transform: translate3d(0, 10px, 0);
      pointer-events: none;
      transition: opacity 0.2s var(--ease), transform 0.2s var(--ease);
    }
    .toast-pill.show { opacity: 1; transform: translate3d(0, 0, 0); }
    @keyframes fadeUp {
      from { opacity: 0; transform: translate3d(0, 8px, 0) scale(0.992); }
      to { opacity: 1; transform: translate3d(0, 0, 0) scale(1); }
    }
    .lib-list, .jobs-list, .search-list {
      content-visibility: auto;
      contain-intrinsic-size: 320px;
    }
    .chip-btn:active, .opt:active, .t-btn:active, .sr-item:active, .lib-item:active {
      transform: scale(0.975);
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        animation-duration: 0.01ms !important;
        transition-duration: 0.01ms !important;
      }
    }
    .hero-glow {
      position: absolute;
      inset: -30px -30px auto -30px;
      height: 155px;
      background-size: cover;
      background-position: center;
      filter: blur(30px) saturate(1.35);
      transform: translateZ(0);
      opacity: 0.20;
      pointer-events: none;
      z-index: 0;
    }
    .card > *:not(.hero-glow) { position: relative; z-index: 1; }

    .media-head { display: flex; gap: 14px; align-items: center; }
    .thumb-wrap {
      position: relative;
      width: 120px;
      height: 70px;
      border-radius: 12px;
      overflow: hidden;
      flex-shrink: 0;
      background: #0a0a0e;
      border: 1px solid rgba(255, 255, 255, 0.14);
    }
    .thumb { width: 100%; height: 100%; object-fit: cover; display: block; }
    .thumb-dur {
      position: absolute;
      right: 5px;
      bottom: 5px;
      padding: 1px 6px;
      border-radius: 5px;
      background: rgba(0, 0, 0, 0.8);
      font-size: 10.5px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: #fff;
    }
    .meta-col { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 5px; }
    .media-title {
      font-size: 15.5px;
      font-weight: 700;
      letter-spacing: -0.02em;
      line-height: 1.3;
      overflow: hidden;
      text-overflow: ellipsis;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
    }
    .media-sub { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-size: 12.5px; color: var(--text-2); }
    .badge {
      display: inline-flex;
      align-items: center;
      font-family: ui-monospace, SFMono-Regular, monospace;
      font-size: 10.5px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--border);
      color: var(--text-2);
    }
    .badge.lossless { color: var(--accent-2); border-color: var(--accent-border); background: var(--accent-soft); }

    .seg {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 4px;
      padding: 4px;
      border-radius: 13px;
      background: #0c0c11;
      border: 1px solid var(--border);
    }
    .seg button {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 7px;
      height: 38px;
      border-radius: 9px;
      border: 1px solid transparent;
      background: transparent;
      color: var(--muted);
      font-size: 13px;
      font-weight: 650;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .seg button.active {
      background: var(--card-2);
      border-color: var(--border-hi);
      color: var(--text);
    }

    .section-label {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
    }
    .opt-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(112px, 1fr)); gap: 8px; }
    .opt-grid.cols-3 { grid-template-columns: repeat(3, 1fr); }

    .opt {
      text-align: left;
      padding: 11px 12px;
      border-radius: 12px;
      background: var(--card-2);
      border: 1px solid var(--border);
      color: var(--text);
      display: flex;
      flex-direction: column;
      gap: 3px;
      cursor: pointer;
      transition: all 0.14s ease;
    }
    .opt:hover { background: var(--card-hover); border-color: var(--border-hi); }
    .opt.active { background: var(--accent-soft); border-color: var(--accent-border); }
    .opt-title { font-size: 13px; font-weight: 700; }
    .opt-sub {
      font-size: 11px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, monospace;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .opt.active .opt-sub { color: var(--accent-2); }

    .extras-box {
      border-radius: 13px;
      border: 1px solid var(--border);
      background: #0e0e14;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .extras-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
    .toggle-pills { display: flex; flex-wrap: wrap; gap: 6px; }
    .pill-toggle {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 5px 10px;
      border-radius: 999px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--muted);
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      user-select: none;
    }
    .pill-toggle input { display: none; }
    .pill-toggle .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--muted); }
    .pill-toggle.on { border-color: var(--accent-border); background: var(--accent-soft); color: #d1fae5; }
    .pill-toggle.on .dot { background: var(--accent-2); box-shadow: 0 0 8px var(--accent); }

    .edit-tags-btn {
      border: none;
      background: transparent;
      color: var(--text-2);
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
      padding: 4px 8px;
      border-radius: 7px;
    }
    .edit-tags-btn:hover { background: rgba(255, 255, 255, 0.06); color: var(--text); }

    .meta-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 8px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
    }
    .field { display: flex; flex-direction: column; gap: 4px; }
    .field label { font-size: 10.5px; font-weight: 600; color: var(--muted); }
    .field input {
      width: 100%;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 9px;
      padding: 8px 10px;
      color: var(--text);
      font-size: 12.5px;
      outline: none;
    }
    .field input:focus { border-color: var(--accent-border); }

    .jobs-list { display: flex; flex-direction: column; gap: 10px; }
    .job {
      background: #0e0e14;
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 13px 14px;
      display: flex;
      flex-direction: column;
      gap: 9px;
    }
    .job-top { display: flex; justify-content: space-between; align-items: center; gap: 10px; }
    .job-name {
      font-size: 13.5px;
      font-weight: 650;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      min-width: 0;
    }
    .job-actions { display: flex; align-items: center; gap: 7px; flex-shrink: 0; }
    .job-pct {
      font-size: 11.5px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--accent-2);
    }
    .job-btn {
      font-size: 11.5px;
      font-weight: 650;
      color: var(--text);
      text-decoration: none;
      padding: 4px 10px;
      border-radius: 8px;
      background: var(--card-2);
      border: 1px solid var(--border-hi);
      cursor: pointer;
    }
    .job-btn.accent { color: var(--accent-2); background: var(--accent-soft); border-color: var(--accent-border); }
    .job-btn.xbtn { padding: 3px 8px; color: var(--muted); font-size: 13px; line-height: 1.1; }
    .job-btn.xbtn:hover { color: var(--red); border-color: rgba(244, 63, 94, 0.5); background: var(--red-soft); }
    .brand { cursor: pointer; user-select: none; }
    .brand:hover .brand-title { color: var(--accent-2); }
    .job-stage { font-size: 11.5px; color: var(--text-2); font-family: ui-monospace, SFMono-Regular, monospace; }
    .bar { height: 5px; width: 100%; background: rgba(255, 255, 255, 0.07); border-radius: 99px; overflow: hidden; }
    .bar-fill { height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--accent), var(--accent-2)); transition: width 0.25s ease; }
    .bar-fill.err { background: var(--red); }

    audio.mini-player { width: 100%; height: 36px; margin-top: 2px; border-radius: 8px; color-scheme: dark; }

    /* ---------- Devices / Mobile Sync Modal ---------- */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.72);
      backdrop-filter: blur(6px);
      z-index: 50;
      display: grid;
      place-items: center;
      padding: 16px;
    }
    .modal {
      width: 100%;
      max-width: 460px;
      background: var(--card);
      border: 1px solid var(--border-hi);
      border-radius: 20px;
      padding: 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
      box-shadow: var(--shadow);
    }
    .modal-head { display: flex; justify-content: space-between; align-items: center; }
    .modal-head h3 { font-size: 16px; font-weight: 700; }
    .qr-row {
      display: flex;
      gap: 14px;
      align-items: center;
      background: #0e0e14;
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 12px;
    }
    .qr-box {
      width: 96px;
      height: 96px;
      border-radius: 10px;
      background: #fff;
      padding: 6px;
      flex-shrink: 0;
      display: grid;
      place-items: center;
    }
    .qr-box img { width: 100%; height: 100%; display: block; }
    .url-pill {
      display: block;
      font-family: ui-monospace, SFMono-Regular, monospace;
      font-size: 12px;
      color: var(--accent-2);
      background: var(--accent-soft);
      border: 1px solid var(--accent-border);
      padding: 6px 9px;
      border-radius: 8px;
      margin-top: 6px;
      word-break: break-all;
    }

    .spin {
      width: 14px;
      height: 14px;
      border: 2px solid rgba(4, 19, 13, 0.28);
      border-top-color: #04130d;
      border-radius: 50%;
      animation: rot 0.7s linear infinite;
    }
    @keyframes rot { to { transform: rotate(360deg); } }

    .search-list {
      display: flex;
      flex-direction: column;
      gap: 9px;
    }
    .sr-item {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 9px;
      border-radius: 13px;
      border: 1px solid var(--border);
      background: var(--card-2);
      cursor: pointer;
      transition: all 0.15s ease;
      text-align: left;
      width: 100%;
      color: var(--text);
    }
    .sr-item:hover { border-color: var(--accent-border); background: var(--card-hover); transform: translateY(-1px); }
    .sr-item.best { border-color: rgba(16, 185, 129, 0.35); background: linear-gradient(135deg, rgba(16, 185, 129, 0.08), var(--card-2)); }
    .pl-toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 10px 12px;
      border-radius: 13px;
      border: 1px solid var(--border);
      background: var(--card-2);
    }
    .pl-toolbar-left, .pl-toolbar-right { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
    .pl-preset {
      background: #0e1118;
      color: var(--text);
      border: 1px solid var(--border-hi);
      border-radius: 9px;
      padding: 6px 9px;
      font-size: 12px;
      font-weight: 600;
      outline: none;
    }
    .pl-list {
      display: flex;
      flex-direction: column;
      gap: 7px;
      max-height: 540px;
      overflow-y: auto;
      padding-right: 3px;
    }
    .pl-row {
      display: flex;
      align-items: center;
      gap: 9px;
      padding: 7px 9px;
      border-radius: 13px;
      border: 1px solid var(--border);
      background: var(--card-2);
      transition: border-color 0.14s ease, background 0.14s ease;
    }
    .pl-row:hover { border-color: var(--accent-border); background: var(--card-hover); }
    .pl-row.checked { border-color: rgba(52, 211, 153, 0.42); background: rgba(16, 185, 129, 0.06); }
    .pl-row.hl { box-shadow: inset 3px 0 0 var(--accent-2); }
    .pl-chk { width: 16px; height: 16px; accent-color: var(--accent); cursor: pointer; flex-shrink: 0; }
    .pl-open {
      flex: 1;
      min-width: 0;
      display: flex;
      align-items: center;
      gap: 11px;
      background: transparent;
      border: none;
      color: var(--text);
      cursor: pointer;
      text-align: left;
      padding: 0;
    }
    .pl-idx {
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--muted);
      width: 22px;
      text-align: right;
      flex-shrink: 0;
    }
    .pl-list .sr-thumb-wrap { width: 84px; height: 48px; }
    .sr-thumb-wrap {
      position: relative;
      width: 96px;
      height: 54px;
      border-radius: 9px;
      overflow: hidden;
      flex-shrink: 0;
      background: #0d0d13;
      border: 1px solid var(--border);
    }
    .sr-thumb { width: 100%; height: 100%; object-fit: cover; display: block; }
    .sr-dur {
      position: absolute;
      right: 4px;
      bottom: 4px;
      font-size: 10px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      padding: 1px 5px;
      border-radius: 5px;
      background: rgba(0, 0, 0, 0.8);
      color: #fff;
    }
    .sr-meta { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 3px; }
    .sr-title {
      font-size: 13px;
      font-weight: 650;
      line-height: 1.3;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
      overflow: hidden;
    }
    .sr-sub {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      font-size: 11.5px;
      color: var(--text-2);
    }
    .sr-pill {
      font-size: 10px;
      font-weight: 700;
      padding: 1.5px 7px;
      border-radius: 999px;
      border: 1px solid var(--border-hi);
      background: rgba(255, 255, 255, 0.05);
      color: var(--text-2);
    }
    .sr-pill.best {
      color: var(--accent-2);
      border-color: var(--accent-border);
      background: var(--accent-soft);
    }
    .back-results-btn {
      align-self: flex-start;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text-2);
      font-size: 11.5px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 8px;
      cursor: pointer;
    }
    .back-results-btn:hover { border-color: var(--border-hi); color: var(--text); }

    /* MEDIA PLAYER VIEW */
    .player-grid {
      display: flex;
      flex-direction: column;
      gap: 16px;
      width: 100%;
    }
    @media (min-width: 1020px) {
      .player-grid {
        display: grid;
        grid-template-columns: minmax(0, 1.25fr) minmax(320px, 0.9fr);
        align-items: start;
        gap: 18px;
      }
    }
    .np-stage {
      display: flex;
      flex-direction: column;
      gap: 16px;
    }
    .np-top {
      display: flex;
      gap: 16px;
      align-items: center;
    }
    .np-art {
      width: 124px;
      height: 124px;
      border-radius: 16px;
      overflow: hidden;
      flex-shrink: 0;
      background: linear-gradient(145deg, #1b2421, #12121a);
      border: 1px solid var(--border-hi);
      display: grid;
      place-items: center;
      color: var(--accent-2);
      box-shadow: 0 14px 32px -12px rgba(0, 0, 0, 0.75);
    }
    .np-art img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .np-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 5px; }
    .np-title { font-size: 18px; font-weight: 750; letter-spacing: -0.02em; line-height: 1.25; }
    .np-artist { font-size: 13px; color: var(--text-2); }
    .np-meta-row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 2px; }
    .np-video-wrap {
      width: 100%;
      border-radius: 14px;
      overflow: hidden;
      background: #000;
      border: 1px solid var(--border-hi);
    }
    .np-video-wrap video {
      width: 100%;
      max-height: 440px;
      display: block;
      background: #000;
    }
    .seek-wrap {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .seek-range {
      width: 100%;
      accent-color: var(--accent);
      cursor: pointer;
      height: 6px;
    }
    .seek-times {
      display: flex;
      justify-content: space-between;
      font-size: 11px;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--muted);
    }
    .transport {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .transport-main {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .t-btn {
      width: 36px;
      height: 36px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text-2);
      display: grid;
      place-items: center;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .t-btn:hover { border-color: var(--border-hi); color: var(--text); }
    .t-btn.active { color: var(--accent-2); border-color: var(--accent-border); background: var(--accent-soft); }
    .t-btn.play {
      width: 46px;
      height: 46px;
      border-radius: 50%;
      border: none;
      background: var(--accent);
      color: #04130d;
      box-shadow: 0 6px 22px -6px rgba(16, 185, 129, 0.7);
    }
    .t-btn.play:hover { filter: brightness(1.08); transform: scale(1.03); }
    .transport-extra {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .vol-range { width: 82px; accent-color: var(--accent); cursor: pointer; }
    .speed-btn {
      height: 30px;
      padding: 0 9px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text-2);
      font-size: 11px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      cursor: pointer;
    }
    .speed-btn:hover { border-color: var(--border-hi); color: var(--text); }

    .lyrics-box {
      max-height: 220px;
      overflow-y: auto;
      padding: 12px 14px;
      border-radius: 14px;
      background: #0e0e15;
      border: 1px solid var(--border);
      display: flex;
      flex-direction: column;
      gap: 7px;
      scroll-behavior: smooth;
    }
    .lyric-line {
      font-size: 13px;
      color: var(--muted);
      cursor: pointer;
      transition: color 0.18s ease, transform 0.18s ease;
      line-height: 1.45;
    }
    .lyric-line:hover { color: var(--text-2); }
    .lyric-line.active {
      color: var(--accent-2);
      font-weight: 700;
      font-size: 14px;
    }
    .lyrics-plain {
      white-space: pre-wrap;
      font-size: 12.5px;
      color: var(--text-2);
      line-height: 1.55;
    }

    .lib-controls {
      display: flex;
      gap: 8px;
      align-items: center;
      flex-wrap: wrap;
    }
    .lib-filter-pills { display: flex; gap: 5px; }
    .lib-pill {
      height: 28px;
      padding: 0 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text-2);
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
    }
    .lib-pill.active { color: var(--accent-2); border-color: var(--accent-border); background: var(--accent-soft); }
    .lib-search {
      flex: 1;
      min-width: 120px;
      height: 30px;
      padding: 0 10px;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: #0e0e14;
      color: var(--text);
      font-size: 12px;
      outline: none;
    }
    .lib-search:focus { border-color: var(--accent-border); }
    .lib-list {
      display: flex;
      flex-direction: column;
      gap: 7px;
      max-height: 520px;
      overflow-y: auto;
      padding-right: 2px;
    }
    .lib-item {
      display: flex;
      align-items: center;
      gap: 10px;
      padding: 8px 10px;
      border-radius: 12px;
      border: 1px solid var(--border);
      background: var(--card-2);
      cursor: pointer;
      transition: all 0.14s ease;
      text-align: left;
      width: 100%;
      color: var(--text);
    }
    .lib-item:hover { border-color: var(--border-hi); background: var(--card-hover); }
    .lib-item.playing { border-color: var(--accent-border); background: var(--accent-soft); }
    .lib-thumb {
      width: 40px;
      height: 40px;
      border-radius: 9px;
      overflow: hidden;
      flex-shrink: 0;
      background: #0d0d13;
      border: 1px solid var(--border);
      display: grid;
      place-items: center;
      color: var(--accent-2);
    }
    .lib-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .lib-meta { flex: 1; min-width: 0; }
    .lib-title {
      font-size: 12.5px;
      font-weight: 650;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .lib-sub {
      font-size: 11px;
      color: var(--text-2);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .lib-badge {
      font-size: 10px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, monospace;
      color: var(--text-2);
      padding: 2px 6px;
      border-radius: 6px;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid var(--border);
      flex-shrink: 0;
    }
    .lib-row {
      display: flex;
      align-items: center;
      gap: 6px;
      width: 100%;
    }
    .lib-del {
      width: 34px;
      height: 34px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--muted);
      display: grid;
      place-items: center;
      cursor: pointer;
      flex-shrink: 0;
      transition: all 0.15s ease;
      font-size: 10px;
      font-weight: 700;
    }
    .lib-del:hover { border-color: rgba(244, 63, 94, 0.45); color: var(--red); background: var(--red-soft); }
    .lib-del.confirm {
      width: auto;
      padding: 0 9px;
      border-color: rgba(244, 63, 94, 0.6);
      color: #fecdd3;
      background: var(--red-soft);
    }

    /* FLOATING MINI NOW-PLAYING BAR */
    .mini-bar {
      position: fixed;
      left: 50%;
      bottom: 14px;
      transform: translateX(-50%);
      width: min(640px, calc(100vw - 24px));
      background: rgba(19, 19, 26, 0.94);
      backdrop-filter: blur(16px);
      border: 1px solid var(--accent-border);
      border-radius: 16px;
      padding: 9px 12px;
      box-shadow: 0 20px 50px -15px rgba(0, 0, 0, 0.9);
      display: flex;
      align-items: center;
      gap: 11px;
      z-index: 90;
    }
    .mini-bar-art {
      width: 38px;
      height: 38px;
      border-radius: 9px;
      overflow: hidden;
      flex-shrink: 0;
      background: #0e0e14;
      border: 1px solid var(--border);
      display: grid;
      place-items: center;
      color: var(--accent-2);
      cursor: pointer;
    }
    .mini-bar-art img { width: 100%; height: 100%; object-fit: cover; display: block; }
    .mini-bar-info { flex: 1; min-width: 0; cursor: pointer; }
    .mini-bar-title { font-size: 12.5px; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .mini-bar-sub { font-size: 11px; color: var(--text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .mini-bar-btns { display: flex; align-items: center; gap: 6px; }

    .hidden { display: none !important; }

    @media (max-width: 540px) {
      .media-head { flex-direction: column; align-items: flex-start; }
      .thumb-wrap { width: 100%; height: 175px; }
      .meta-grid { grid-template-columns: 1fr; }
      .chip-btn span.hide-sm { display: none; }
    }
  </style>
</head>
<body>
  <div class="app">

    <!-- TOP BAR -->
    <header class="topbar">
      <div style="display:flex;align-items:center;gap:8px;min-width:0;">
        <button id="btn-global-back" type="button" class="chip-btn hidden" title="Go Back (Alt+Left)" style="padding:0 9px;">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m15 18-6-6 6-6"/></svg>
          <span class="hide-sm">Back</span>
        </button>
        <div id="brand-home" class="brand" title="Back to Home">
          <div class="logo-box">
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 3v12m0 0l-5-5m5 5l5-5M5 20h14"/>
            </svg>
          </div>
          <span class="brand-title">OmniFetch</span>
          <span class="ver-pill">v__APP_VERSION__</span>
        </div>
      </div>

      <div class="top-actions">
        <button id="btn-view-player" type="button" class="chip-btn" title="Open Built-in Media Player">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polygon points="5 3 19 12 5 21 5 3"/>
          </svg>
          <span id="btn-player-label">Player</span>
        </button>
        <button id="btn-devices" type="button" class="chip-btn" title="Use on Android, iOS, Mac & Windows">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="7" y="2" width="10" height="20" rx="2"/><path d="M12 18h.01"/>
          </svg>
          <span>Devices</span>
        </button>
        <button id="btn-open-folder" type="button" class="chip-btn" title="Open Downloads Folder">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>
          </svg>
          <span class="hide-sm">Downloads</span>
        </button>
        <button id="btn-install-app" type="button" class="chip-btn" title="Install as App on this Device">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="4" width="18" height="14" rx="2"/><path d="M8 21h8M12 18v3"/>
          </svg>
          <span>Install App</span>
        </button>
      </div>
    </header>

    <div id="install-toast" class="notice ok hidden"></div>
    <div id="dep-warning" class="notice err hidden"></div>

    <div id="downloader-view" class="workspace">
    <div class="main-col">

    <!-- URL BAR -->
    <form id="inspect-form">
      <div class="search-bar">
        <span class="search-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/>
            <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>
          </svg>
        </span>
        <input id="url-input" class="search-input" type="text" placeholder="Paste a link OR search any song, artist, or video..." autocomplete="off" spellcheck="false" />
        <button id="btn-clear" type="button" class="ghost-btn hidden" title="Clear">&times;</button>
        <button id="btn-paste" type="button" class="ghost-btn" title="Paste link">Paste</button>
        <button id="btn-inspect" type="submit" class="btn-primary">
          <span id="btn-inspect-label">Search</span>
        </button>
      </div>
      <div id="inspect-error" class="notice err hidden" style="margin-top:10px;"></div>
    </form>

    <!-- WELCOME EMPTY STATE -->
    <section id="empty-hint" class="welcome">
      <h2>Download real quality — zero fake bloat</h2>
      <p>Search any song or paste a link above to find the highest-quality official audio &amp; video streams, with automatic square cover art, tags, and synced lyrics.</p>
      <div class="site-pills">
        <span class="site-pill">Song Search</span>
        <span class="site-pill">YouTube</span>
        <span class="site-pill">YouTube Music</span>
        <span class="site-pill">SoundCloud</span>
        <span class="site-pill">Bandcamp</span>
        <span class="site-pill">1,000+ sites</span>
      </div>
    </section>

    <!-- SHIMMER LOADING SKELETON -->
    <section id="skeleton-card" class="card hidden" aria-busy="true">
      <div style="display:flex;gap:14px;align-items:center;">
        <div class="skel-line" style="width:116px;height:68px;border-radius:12px;flex-shrink:0;"></div>
        <div style="flex:1;display:flex;flex-direction:column;gap:9px;">
          <div class="skel-line" style="width:76%;height:15px;"></div>
          <div class="skel-line" style="width:48%;height:11px;"></div>
          <div class="skel-line" style="width:32%;height:11px;"></div>
        </div>
      </div>
      <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;">
        <div class="skel-line" style="height:46px;border-radius:12px;"></div>
        <div class="skel-line" style="height:46px;border-radius:12px;"></div>
        <div class="skel-line" style="height:46px;border-radius:12px;"></div>
      </div>
    </section>

    <!-- SEARCH RESULTS CARD -->
    <section id="search-card" class="card hidden">
      <div class="section-label">
        <span id="search-title">Search Results</span>
        <button id="btn-close-search" type="button" class="clear-done-btn">Close</button>
      </div>
      <div id="search-list" class="search-list"></div>
    </section>

    <!-- PLAYLIST / SHOW CARD -->
    <section id="playlist-card" class="card hidden">
      <div class="section-label">
        <span id="pl-heading">Playlist</span>
        <button id="btn-close-playlist" type="button" class="clear-done-btn">Close</button>
      </div>
      <div style="display:flex;flex-direction:column;gap:2px;">
        <div id="pl-title" class="media-title" style="font-size:17px;"></div>
        <div id="pl-sub" class="media-sub"></div>
      </div>
      <div class="pl-toolbar">
        <div class="pl-toolbar-left">
          <button id="btn-pl-toggle-all" type="button" class="clear-done-btn">Select All</button>
          <span id="pl-sel-count" style="font-size:11.5px;color:var(--text-2);font-family:ui-monospace,monospace;">0 selected</span>
        </div>
        <div class="pl-toolbar-right">
          <select id="pl-preset" class="pl-preset" title="Format for batch download">
            <option value="video:1080:mp4">Video · 1080p MP4</option>
            <option value="video:720:mp4">Video · 720p MP4</option>
            <option value="video:0:mp4">Video · Best MP4</option>
            <option value="audio:original">Audio · Original</option>
            <option value="audio:mp3">Audio · MP3</option>
            <option value="audio:m4a">Audio · M4A</option>
          </select>
          <button id="btn-pl-download" type="button" class="btn-primary" style="height:34px;padding:0 13px;font-size:12px;" disabled>Download Selected</button>
        </div>
      </div>
      <div id="pl-list" class="pl-list"></div>
    </section>

    <!-- MEDIA CARD -->
    <section id="media-card" class="card hidden">
      <div id="hero-glow" class="hero-glow"></div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;">
        <button id="btn-back-search" type="button" class="back-results-btn hidden">&larr; Back to search results</button>
        <button id="btn-back-playlist" type="button" class="back-results-btn hidden">&larr; Back to playlist</button>
      </div>

      <div class="media-head">
        <div id="thumb-wrap" class="thumb-wrap">
          <img id="m-thumb" class="thumb" src="" alt="" />
          <span id="m-duration" class="thumb-dur">00:00</span>
        </div>
        <div class="meta-col">
          <div id="m-title" class="media-title"></div>
          <div class="media-sub">
            <span id="m-uploader"></span>
            <span id="m-source-badge" class="badge"></span>
          </div>
        </div>
      </div>

      <div class="seg">
        <button type="button" id="tab-audio" class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>
          </svg>
          <span>Audio</span>
        </button>
        <button type="button" id="tab-video">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="2" y="4" width="20" height="16" rx="2.5"/><path d="m10 9 5 3-5 3z"/>
          </svg>
          <span>Video</span>
        </button>
      </div>

      <div id="panel-audio" style="display:flex;flex-direction:column;gap:12px;">
        <div class="section-label">
          <span>Audio Format</span>
          <span style="text-transform:none;font-weight:500;">Original = best real quality</span>
        </div>
        <div id="audio-grid" class="opt-grid"></div>
        <div id="audio-honesty" class="notice"></div>
      </div>

      <div id="panel-video" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div class="section-label"><span>Available Resolutions</span></div>
        <div id="video-grid" class="opt-grid"></div>
        <div class="section-label" style="margin-top:2px;"><span>File Format</span></div>
        <div id="container-grid" class="opt-grid cols-3"></div>
      </div>

      <div class="extras-box">
        <div class="extras-row">
          <div class="toggle-pills">
            <label class="pill-toggle on" id="pill-tags">
              <input id="chk-tags" type="checkbox" checked />
              <span class="dot"></span>
              <span>Cover &amp; Tags</span>
            </label>
            <label class="pill-toggle on" id="pill-lyrics">
              <input id="chk-lyrics" type="checkbox" checked />
              <span class="dot"></span>
              <span>Lyrics</span>
            </label>
            <label class="pill-toggle on" id="pill-lrc">
              <input id="chk-lrc" type="checkbox" checked />
              <span class="dot"></span>
              <span>.lrc File</span>
            </label>
          </div>
          <button id="btn-toggle-tags" type="button" class="edit-tags-btn">Edit tags</button>
        </div>

        <div id="meta-grid" class="meta-grid hidden">
          <div class="field"><label for="tag-title">Title</label><input id="tag-title" type="text" /></div>
          <div class="field"><label for="tag-artist">Artist</label><input id="tag-artist" type="text" /></div>
          <div class="field"><label for="tag-album">Album</label><input id="tag-album" type="text" /></div>
          <div class="field"><label for="tag-year">Year</label><input id="tag-year" type="text" /></div>
        </div>
      </div>

      <button id="btn-download" type="button" class="btn-primary btn-download">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3v12m0 0l-5-5m5 5l5-5M5 20h14"/>
        </svg>
        <span id="btn-download-label">Download</span>
      </button>
    </section>

    </div><!-- /.main-col -->

    <!-- DOWNLOADS QUEUE (ALWAYS VISIBLE) -->
    <aside class="side-col">
      <section id="jobs-card" class="card">
        <div class="section-label">
          <span id="jobs-title">Downloads</span>
          <div class="jobs-head-right">
            <span id="jobs-folder-sub" style="text-transform:none;font-family:ui-monospace,monospace;">~/Downloads/OmniFetch</span>
            <button id="btn-cancel-all" type="button" class="clear-done-btn hidden" style="color:#fecdd3;border-color:rgba(244,63,94,0.45);">Cancel All</button>
            <button id="btn-retry-failed" type="button" class="clear-done-btn hidden" style="color:var(--accent-2);border-color:var(--accent-border);">Retry Failed</button>
            <button id="btn-clear-done" type="button" class="clear-done-btn hidden">Clear</button>
          </div>
        </div>
        <div id="jobs-list" class="jobs-list">
          <div class="jobs-empty">
            <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
              <path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16"/>
            </svg>
            <span>No downloads yet — fetch a link and pick a format to start.</span>
          </div>
        </div>
      </section>
    </aside>

    </div><!-- /.workspace -->

    <!-- BUILT-IN MEDIA PLAYER VIEW -->
    <section id="player-view" class="player-grid hidden">
      <div class="card np-stage">
        <div id="np-glow" class="hero-glow"></div>

        <div class="section-label">
          <span>Now Playing</span>
          <button id="btn-back-downloader" type="button" class="clear-done-btn">&larr; Downloader</button>
        </div>

        <div id="np-video-wrap" class="np-video-wrap hidden">
          <video id="video-player" controls playsinline></video>
        </div>

        <div id="np-audio-stage" class="np-top">
          <div id="np-art" class="np-art">
            <svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
              <path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>
            </svg>
          </div>
          <div class="np-info">
            <div id="np-title" class="np-title">Select a track or video</div>
            <div id="np-artist" class="np-artist">Your ~/Downloads/OmniFetch library</div>
            <div id="np-meta-row" class="np-meta-row"></div>
          </div>
        </div>

        <audio id="audio-player" preload="metadata"></audio>

        <div id="np-audio-controls" class="seek-wrap">
          <input id="seek-bar" class="seek-range" type="range" min="0" max="100" step="0.1" value="0" />
          <div class="seek-times">
            <span id="time-cur">00:00</span>
            <span id="time-dur">00:00</span>
          </div>
        </div>

        <div class="transport">
          <div class="transport-main">
            <button id="btn-shuffle" type="button" class="t-btn" title="Shuffle">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <polyline points="16 3 21 3 21 8"/><line x1="4" y1="20" x2="21" y2="3"/><polyline points="21 16 21 21 16 21"/><line x1="15" y1="15" x2="21" y2="21"/><line x1="4" y1="4" x2="9" y2="9"/>
              </svg>
            </button>
            <button id="btn-prev" type="button" class="t-btn" title="Previous">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <polygon points="19 20 9 12 19 4 19 20"/><line x1="5" y1="19" x2="5" y2="5"/>
              </svg>
            </button>
            <button id="btn-play" type="button" class="t-btn play" title="Play / Pause (Space)">
              <svg id="icon-play" width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><polygon points="6 4 20 12 6 20 6 4"/></svg>
              <svg id="icon-pause" class="hidden" width="18" height="18" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="4" width="4" height="16"/><rect x="14" y="4" width="4" height="16"/></svg>
            </button>
            <button id="btn-next" type="button" class="t-btn" title="Next">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                <polygon points="5 4 15 12 5 20 5 4"/><line x1="19" y1="5" x2="19" y2="19"/>
              </svg>
            </button>
            <button id="btn-repeat" type="button" class="t-btn" title="Repeat: Off">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <polyline points="17 1 21 5 17 9"/><path d="M3 11V9a4 4 0 0 1 4-4h14"/><polyline points="7 23 3 19 7 15"/><path d="M21 13v2a4 4 0 0 1-4 4H3"/>
              </svg>
            </button>
          </div>

          <div class="transport-extra">
            <button id="btn-speed" type="button" class="speed-btn" title="Playback Speed">1.0x</button>
            <button id="btn-mute" type="button" class="t-btn" style="width:28px;height:28px;" title="Mute / Unmute">
              <svg id="icon-vol-on" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.54 8.46a5 5 0 0 1 0 7.07"/></svg>
              <svg id="icon-vol-off" class="hidden" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>
            </button>
            <input id="vol-bar" class="vol-range" type="range" min="0" max="1" step="0.02" value="1" title="Volume" />
          </div>
        </div>

        <div id="lyrics-section" class="hidden">
          <div class="section-label" style="margin-bottom:8px;">
            <span>Lyrics</span>
            <span id="lyrics-mode-label">Synced</span>
          </div>
          <div id="lyrics-box" class="lyrics-box"></div>
        </div>
      </div>

      <!-- LIBRARY PLAYLIST -->
      <aside class="card">
        <div class="section-label">
          <span id="lib-heading">Library</span>
          <button id="btn-refresh-lib" type="button" class="clear-done-btn">Refresh</button>
        </div>
        <div class="lib-controls">
          <div class="lib-filter-pills">
            <button type="button" class="lib-pill active" data-lf="all">All</button>
            <button type="button" class="lib-pill" data-lf="audio">Audio</button>
            <button type="button" class="lib-pill" data-lf="video">Video</button>
          </div>
          <input id="lib-search" class="lib-search" type="text" placeholder="Filter library..." />
        </div>
        <div id="lib-list" class="lib-list"></div>
      </aside>
    </section>

    <!-- FLOATING MINI NOW-PLAYING BAR (visible in Downloader while playing) -->
    <div id="mini-bar" class="mini-bar hidden">
      <div id="mini-art" class="mini-bar-art">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>
      </div>
      <div id="mini-info" class="mini-bar-info">
        <div id="mini-title" class="mini-bar-title">Not playing</div>
        <div id="mini-sub" class="mini-bar-sub">OmniFetch Player</div>
      </div>
      <div class="mini-bar-btns">
        <button id="mini-prev" type="button" class="t-btn" style="width:32px;height:32px;" title="Previous">&laquo;</button>
        <button id="mini-play" type="button" class="t-btn play" style="width:36px;height:36px;" title="Play / Pause">&#9654;</button>
        <button id="mini-next" type="button" class="t-btn" style="width:32px;height:32px;" title="Next">&raquo;</button>
      </div>
    </div>

  </div>

  <div id="toast-pill" class="toast-pill"></div>

  <!-- MULTI-DEVICE & MOBILE MODAL -->
  <div id="devices-modal" class="modal-backdrop hidden">
    <div class="modal">
      <div class="modal-head">
        <h3>Use OmniFetch on Any Device</h3>
        <button id="btn-close-devices" type="button" class="ghost-btn" style="font-size:18px;">&times;</button>
      </div>

      <div class="qr-row">
        <div class="qr-box">
          <img id="lan-qr-img" src="" alt="QR" onerror="this.parentElement.style.display='none'" />
        </div>
        <div style="min-width:0;flex:1;">
          <div style="font-size:13px;font-weight:700;">Android &amp; iOS (Wi-Fi App)</div>
          <div style="font-size:11.5px;color:var(--text-2);margin-top:2px;">Scan with your phone camera or open this link, then tap <strong>Add to Home Screen</strong>:</div>
          <span id="lan-url-text" class="url-pill">http://127.0.0.1:8080</span>
        </div>
      </div>

      <div class="notice" style="flex-direction:column;gap:8px;">
        <div style="display:flex;align-items:center;justify-content:space-between;width:100%;gap:10px;flex-wrap:wrap;">
          <strong style="font-size:12.5px;">18+ / Sign-In Cookies</strong>
          <select id="cookies-select" style="background:#0e0e14;color:var(--text);border:1px solid var(--border-hi);border-radius:8px;padding:4px 8px;font-size:12px;outline:none;">
            <option value="">Off</option>
          </select>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <label class="clear-done-btn" style="cursor:pointer;color:#a7f3d0;border-color:rgba(52,211,153,0.45);background:rgba(16,185,129,0.14);padding:4px 10px;">
            Import cookies.txt
            <input id="cookies-file-input" type="file" accept=".txt,text/plain" style="display:none;" />
          </label>
          <span id="cookies-file-status" style="font-size:11px;color:var(--text-2);">Best for Brave/Chromium on Linux</span>
        </div>
        <span style="font-size:11px;color:var(--text-2);">Firefox works directly. For Brave/Chromium on Linux, export <code>cookies.txt</code> once with <em>Get cookies.txt LOCALLY</em>. Stored locally only.</span>
      </div>

      <div class="notice">
        <span>
          <strong>Android Share Menu:</strong> Once added to Home Screen on Android Chrome, tap <em>Share &rarr; OmniFetch</em> directly inside YouTube or SoundCloud.<br/><br/>
          <strong>Windows / Mac / Linux:</strong> Download the standalone app from GitHub Releases or run <code>python3 omnifetch.py</code>.
        </span>
      </div>
    </div>
  </div>

  <script>
    const state = {
      media: null,
      mode: 'audio',
      audioFormat: 'original',
      videoHeight: null,
      videoContainer: 'mp4',
      jobs: [],
      deferredInstallPrompt: null,
      isMobile: /Android|iPhone|iPad|iPod/i.test(navigator.userAgent),
      isIOS: /iPhone|iPad|iPod/i.test(navigator.userAgent),
      cookiesBrowser: '',
      useCookiesFile: false,
      hasCookiesFile: false,
      availableBrowsers: [],
      playlist: null,
      plSelected: new Set(),
      batchQueue: [],
      batchRunning: 0,
    };

    const AUDIO_OPTIONS = [
      { id: 'original', title: 'Original', sub: 'Untouched' },
      { id: 'mp3', title: 'MP3', sub: 'VBR 320k' },
      { id: 'm4a', title: 'M4A', sub: 'AAC' },
      { id: 'flac', title: 'FLAC', sub: 'Lossless' },
      { id: 'wav', title: 'WAV', sub: 'PCM' },
    ];
    const CONTAINERS = ['mp4', 'mkv', 'webm'];

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }

    window.addEventListener('beforeinstallprompt', (e) => {
      e.preventDefault();
      state.deferredInstallPrompt = e;
    });

    async function checkHealth() {
      try {
        const res = await fetch('/api/health');
        const data = await res.json();
        const shortPath = data.downloadDir.replace(/^\/home\/[^/]+/, '~');
        document.getElementById('jobs-folder-sub').textContent = state.isMobile ? 'Saves to Phone Downloads' : shortPath;
        document.getElementById('btn-open-folder').title = `Open ${data.downloadDir}`;
        if (data.lanUrl) {
          document.getElementById('lan-url-text').textContent = data.lanUrl;
          document.getElementById('lan-qr-img').src =
            `https://api.qrserver.com/v1/create-qr-code/?size=180x180&data=${encodeURIComponent(data.lanUrl)}`;
        }
        if (state.isMobile) {
          document.getElementById('btn-open-folder').classList.add('hidden');
        }
        state.cookiesBrowser = data.cookiesBrowser || '';
        state.useCookiesFile = !!data.useCookiesFile;
        state.hasCookiesFile = !!data.hasCookiesFile;
        state.availableBrowsers = data.availableBrowsers || [];
        renderCookiesSelect();
        if (!data.deps.yt_dlp || !data.deps.ffmpeg) {
          const warn = document.getElementById('dep-warning');
          warn.classList.remove('hidden');
          warn.innerHTML = '<span><strong>Missing tools:</strong> Install <code>yt-dlp</code> and <code>ffmpeg</code> on the host machine, then reopen.</span>';
        }
      } catch (e) {}
    }

    function setNotice(el, kind, text) {
      el.className = `notice ${kind || ''}`.trim();
      const icon = kind === 'ok'
        ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 6 9 17l-5-5"/></svg>'
        : kind === 'warn'
        ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 9v4m0 4h.01M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/></svg>'
        : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4m0-4h.01"/></svg>';
      el.innerHTML = `${icon}<span>${text}</span>`;
    }

    function renderAudioOptions() {
      const grid = document.getElementById('audio-grid');
      const native = state.media.nativeAudio;
      const nativeM4a = state.media.nativeM4a;
      const sizes = state.media.audioSizes || {};
      grid.innerHTML = AUDIO_OPTIONS.map(o => {
        let sub = o.sub;
        if (o.id === 'original') {
          sub = `${native.ext.toUpperCase()} ${native.abr ? native.abr + 'k' : 'native'}`;
        } else if (o.id === 'm4a' && nativeM4a) {
          sub = `Native ${nativeM4a.abr ? nativeM4a.abr + 'k' : 'M4A'}`;
        }
        const sz = sizes[o.id] || '';
        return `<button type="button" data-af="${o.id}" class="opt ${state.audioFormat === o.id ? 'active' : ''}">
          <span class="opt-title">${o.title}</span>
          <span class="opt-sub">${sub}</span>
          ${sz ? `<span class="opt-size">${sz}</span>` : ''}
        </button>`;
      }).join('');

      grid.querySelectorAll('[data-af]').forEach(btn => {
        btn.addEventListener('click', () => {
          state.audioFormat = btn.dataset.af;
          renderAudioOptions();
          renderDownloadButton();
        });
      });

      const banner = document.getElementById('audio-honesty');
      if (state.audioFormat === 'original') {
        setNotice(
          banner,
          'ok',
          native.lossless
            ? `True lossless source (${native.codec}). Downloading untouched .${native.ext}.`
            : `Zero re-encoding — downloads the exact ${native.codec} (${native.abr || '?'}k) .${native.ext} stream with no fake file bloat.`
        );
      } else if (state.audioFormat === 'm4a' && nativeM4a) {
        setNotice(banner, 'ok', `Native M4A (${nativeM4a.abr || '?'}k) available — saving directly with zero re-encoding.`);
      } else if ((state.audioFormat === 'flac' || state.audioFormat === 'wav') && !native.lossless) {
        setNotice(
          banner,
          'warn',
          `Source is lossy (${native.codec} ${native.abr || '?'}k). Converting to ${state.audioFormat.toUpperCase()} increases file size without adding sound quality.`
        );
      } else if (state.audioFormat === 'mp3') {
        setNotice(banner, '', `Converts to high-bitrate MP3 (~260–320k VBR) for older players (~2x larger than Original ${native.ext.toUpperCase()}).`);
      } else {
        setNotice(banner, '', `Converts cleanly via FFmpeg to ${state.audioFormat.toUpperCase()}.`);
      }
    }

    function renderVideoOptions() {
      const grid = document.getElementById('video-grid');
      const list = state.media.resolutions || [];
      if (list.length === 0) {
        grid.innerHTML = '<div class="notice" style="grid-column:1/-1;">Audio-only link — no video track available.</div>';
      } else {
        if (!state.videoHeight || !list.some(r => r.height === state.videoHeight)) {
          state.videoHeight = list[0].height;
        }
        grid.innerHTML = list.map(r => `
          <button type="button" data-vh="${r.height}" class="opt ${state.videoHeight === r.height ? 'active' : ''}">
            <span class="opt-title">${r.label}</span>
            <span class="opt-sub">${r.detail}</span>
            ${r.sizeText ? `<span class="opt-size">${r.sizeText}</span>` : ''}
          </button>
        `).join('');
        grid.querySelectorAll('[data-vh]').forEach(btn => {
          btn.addEventListener('click', () => {
            state.videoHeight = Number(btn.dataset.vh);
            renderVideoOptions();
            renderDownloadButton();
          });
        });
      }

      const cGrid = document.getElementById('container-grid');
      cGrid.innerHTML = CONTAINERS.map(c => `
        <button type="button" data-vc="${c}" class="opt ${state.videoContainer === c ? 'active' : ''}">
          <span class="opt-title">${c.toUpperCase()}</span>
        </button>
      `).join('');
      cGrid.querySelectorAll('[data-vc]').forEach(btn => {
        btn.addEventListener('click', () => {
          state.videoContainer = btn.dataset.vc;
          renderVideoOptions();
          renderDownloadButton();
        });
      });
    }

    function renderDownloadButton() {
      const btn = document.getElementById('btn-download');
      const lbl = document.getElementById('btn-download-label');
      if (!state.media) return;
      if (state.mode === 'audio') {
        const formatLbl = state.audioFormat === 'original'
          ? `Original ${state.media.nativeAudio.ext.toUpperCase()}`
          : state.audioFormat.toUpperCase();
        const sz = (state.media.audioSizes || {})[state.audioFormat] || '';
        lbl.textContent = `Download Audio · ${formatLbl}${sz ? ' · ' + sz : ''}`;
        btn.disabled = false;
      } else {
        const list = state.media.resolutions || [];
        const hasVid = list.length > 0;
        btn.disabled = !hasVid;
        const sel = list.find(r => r.height === state.videoHeight) || list[0];
        const sz = sel && sel.sizeText ? ' · ' + sel.sizeText : '';
        const qLbl = sel ? (sel.height > 0 ? `${sel.height}p` : sel.label) : 'Best';
        lbl.textContent = hasVid
          ? `Download Video · ${qLbl} ${state.videoContainer.toUpperCase()}${sz}`
          : 'No Video Track';
      }
    }

    function setMode(mode) {
      state.mode = mode;
      document.getElementById('tab-audio').classList.toggle('active', mode === 'audio');
      document.getElementById('tab-video').classList.toggle('active', mode === 'video');
      document.getElementById('panel-audio').classList.toggle('hidden', mode !== 'audio');
      document.getElementById('panel-video').classList.toggle('hidden', mode !== 'video');
      renderDownloadButton();
    }

    function renderMedia() {
      const m = state.media;
      document.getElementById('empty-hint').classList.add('hidden');
      document.getElementById('media-card').classList.remove('hidden');

      const thumb = document.getElementById('m-thumb');
      const thumbWrap = document.getElementById('thumb-wrap');
      const glow = document.getElementById('hero-glow');
      if (m.thumbnail) {
        thumb.src = m.thumbnail;
        thumbWrap.classList.remove('hidden');
        glow.style.backgroundImage = `url("${m.thumbnail.replace(/"/g, '\\"')}")`;
      } else {
        thumbWrap.classList.add('hidden');
        glow.style.backgroundImage = 'none';
      }

      document.getElementById('m-title').textContent = m.title;
      document.getElementById('m-uploader').textContent = m.uploader;
      document.getElementById('m-duration').textContent = m.duration;

      const badge = document.getElementById('m-source-badge');
      badge.textContent = m.nativeAudio.lossless
        ? `LOSSLESS · ${m.nativeAudio.codec.toUpperCase()}`
        : `${m.nativeAudio.codec} · ${m.nativeAudio.abr ? m.nativeAudio.abr + 'k' : 'native'}`;
      badge.className = 'badge' + (m.nativeAudio.lossless ? ' lossless' : '');

      const meta = m.meta || {};
      document.getElementById('tag-title').value = meta.title || m.title || '';
      document.getElementById('tag-artist').value = meta.artist || m.uploader || '';
      document.getElementById('tag-album').value = meta.album || '';
      document.getElementById('tag-year').value = meta.year || '';

      state.audioFormat = 'original';
      renderAudioOptions();
      renderVideoOptions();
      setMode(m.preferVideo ? 'video' : 'audio');
    }

    function isAudioFile(name) {
      return /\.(mp3|m4a|flac|wav|opus|ogg|aac|webm)$/i.test(name || '');
    }

    function escapeHtml(str) {
      return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function triggerBrowserDownload(job) {
      const a = document.createElement('a');
      a.href = `/api/file/${job.id}`;
      a.download = job.filename || 'download';
      document.body.appendChild(a);
      a.click();
      a.remove();
    }

    let _toastTimer = null;
    function showToast(msg) {
      const el = document.getElementById('toast-pill');
      if (!el) return;
      el.textContent = msg;
      el.classList.add('show');
      clearTimeout(_toastTimer);
      _toastTimer = setTimeout(() => el.classList.remove('show'), 2200);
    }

    function setLoadingSkeleton(on) {
      const skel = document.getElementById('skeleton-card');
      if (!skel) return;
      skel.classList.toggle('hidden', !on);
      if (on) {
        document.getElementById('empty-hint').classList.add('hidden');
      }
    }

    function updateTabTitle() {
      const active = state.jobs.find(j => j.status === 'running');
      document.title = active ? `${active.progress}% · OmniFetch` : 'OmniFetch';
    }

    function renderJobs() {
      const list = document.getElementById('jobs-list');
      const titleEl = document.getElementById('jobs-title');
      const clearBtn = document.getElementById('btn-clear-done');
      updateTabTitle();
      const doneCount = state.jobs.filter(j => j.status === 'done' || j.status === 'error' || j.status === 'cancelled').length;
      const failCount = state.jobs.filter(j => (j.status === 'error' || j.status === 'cancelled') && j._payload).length;
      const activeCount = state.jobs.filter(j => j.status === 'running' && !String(j.id).startsWith('q-')).length;
      const queuedCount = state.batchQueue.length;
      const cancelAllBtn = document.getElementById('btn-cancel-all');
      if (cancelAllBtn) cancelAllBtn.classList.toggle('hidden', activeCount === 0 && queuedCount === 0);
      const retryAllBtn = document.getElementById('btn-retry-failed');
      if (retryAllBtn) {
        retryAllBtn.classList.toggle('hidden', failCount === 0);
        retryAllBtn.textContent = failCount > 1 ? `Retry Failed (${failCount})` : 'Retry Failed';
      }
      if (titleEl) {
        if (state.jobs.length === 0) {
          titleEl.textContent = 'Downloads';
        } else {
          const parts = [];
          if (activeCount > 0) parts.push(`${activeCount} active`);
          if (queuedCount > 0) parts.push(`${queuedCount} queued`);
          titleEl.textContent = parts.length ? `Downloads (${parts.join(' · ')})` : `Downloads (${state.jobs.length})`;
        }
      }
      if (clearBtn) {
        clearBtn.classList.toggle('hidden', doneCount === 0);
      }
      if (state.jobs.length === 0) {
        list.innerHTML = `<div class="jobs-empty">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 3v12m0 0l-4-4m4 4l4-4M4 19h16"/>
          </svg>
          <span>No downloads yet — fetch a link and pick a format to start.</span>
        </div>`;
        return;
      }
      list.innerHTML = state.jobs.map(j => {
        const displayName = escapeHtml(j.filename || j.title);
        const dlName = escapeHtml(j.filename || 'download');
        const safeStage = escapeHtml(j.stage);
        const playBtn = j.filename
          ? `<button type="button" class="job-btn accent" onclick="playLibraryByName('${encodeURIComponent(j.filename)}')">Play</button>`
          : '';
        const folderBtn = state.isMobile
          ? ''
          : `<button type="button" class="job-btn" onclick="openFolder('${j.id}')">Open Folder</button>`;
        const saveLabel = state.isMobile ? 'Save to Phone' : 'Save Copy';
        return `
        <div class="job">
          <div class="job-top">
            <span class="job-name">${displayName}</span>
            <div class="job-actions">
              ${j.status === 'done'
                ? `${playBtn}${folderBtn}<a class="job-btn ${state.isMobile ? 'accent' : ''}" href="/api/file/${j.id}" download="${dlName}">${saveLabel}</a>`
                : (j.status === 'error' || j.status === 'cancelled') && j._payload
                ? `<button type="button" class="job-btn accent" onclick="retryJob('${j.id}')">Retry</button>`
                : `<span class="job-pct">${j.progress}%</span>`}
              <button type="button" class="job-btn xbtn" onclick="cancelOrRemoveJob('${j.id}')" title="${j.status === 'running' ? 'Cancel download' : 'Remove'}">&times;</button>
            </div>
          </div>
          <div class="bar"><div class="bar-fill ${j.status === 'error' ? 'err' : ''}" style="width:${j.progress}%"></div></div>
          <div class="job-stage">${safeStage}</div>
          ${j.status === 'done' && j.mode === 'audio' && isAudioFile(j.filename)
            ? `<audio class="mini-player" controls preload="metadata" src="/api/stream/${j.id}"></audio>`
            : ''}
        </div>`;
      }).join('');
    }

    async function openFolder(taskId) {
      try {
        const res = await fetch('/api/open-folder', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ taskId: taskId || '' }),
        });
        if (!res.ok) {
          const err = await res.json().catch(() => ({}));
          const box = document.getElementById('inspect-error');
          setNotice(box, 'err', err.error || 'Could not open Downloads folder.');
          box.classList.remove('hidden');
        }
      } catch (e) {}
    }

    async function pollJob(job, onComplete = null) {
      const timer = setInterval(async () => {
        try {
          const res = await fetch(`/api/status/${job.id}`);
          const data = await res.json();
          const nextStatus = data.status;
          const nextProg = data.progress || 0;
          const nextStage = data.stage || '';
          const nextFile = data.filename || job.filename;
          const changed = (
            job.status !== nextStatus ||
            job.progress !== nextProg ||
            job.stage !== nextStage ||
            job.filename !== nextFile
          );
          if (changed) {
            job.status = nextStatus;
            job.progress = nextProg;
            job.stage = nextStage;
            job.filename = nextFile;
            renderJobs();
          }
          if (nextStatus === 'done' || nextStatus === 'error' || nextStatus === 'cancelled') {
            clearInterval(timer);
            if (nextStatus === 'done') {
              loadLibrary();
            }
            // On mobile / remote devices, automatically push the file to the device Downloads!
            if (nextStatus === 'done' && state.isMobile && !job.autoDownloaded) {
              job.autoDownloaded = true;
              triggerBrowserDownload(job);
            }
            if (onComplete) onComplete();
          }
        } catch {
          clearInterval(timer);
          if (onComplete) onComplete();
        }
      }, 850);
    }

    function syncTogglePills() {
      document.getElementById('pill-tags').classList.toggle('on', document.getElementById('chk-tags').checked);
      document.getElementById('pill-lyrics').classList.toggle('on', document.getElementById('chk-lyrics').checked);
      document.getElementById('pill-lrc').classList.toggle('on', document.getElementById('chk-lrc').checked);
    }
    ['chk-tags', 'chk-lyrics', 'chk-lrc'].forEach(id => {
      document.getElementById(id).addEventListener('change', syncTogglePills);
    });

    let _fetchAbort = null;
    let _navStack = ['home'];
    let _savedVol = 1;

    function currentScreenName() {
      if (playerState && playerState.view === 'player') return 'player';
      if (!document.getElementById('media-card').classList.contains('hidden')) return 'media';
      if (!document.getElementById('playlist-card').classList.contains('hidden')) return 'playlist';
      if (!document.getElementById('search-card').classList.contains('hidden')) return 'search';
      return 'home';
    }

    function syncBackButton() {
      const btn = document.getElementById('btn-global-back');
      if (btn) btn.classList.toggle('hidden', currentScreenName() === 'home');
    }

    function showScreen(name, pushHist = true) {
      if (name === 'player') {
        playerState.view = 'player';
        document.getElementById('downloader-view').classList.add('hidden');
        document.getElementById('player-view').classList.remove('hidden');
        document.getElementById('btn-view-player').classList.add('ok');
        syncMiniBar();
        loadLibrary();
      } else {
        playerState.view = 'downloader';
        document.getElementById('player-view').classList.add('hidden');
        document.getElementById('downloader-view').classList.remove('hidden');
        document.getElementById('btn-view-player').classList.remove('ok');
        document.getElementById('empty-hint').classList.toggle('hidden', name !== 'home');
        document.getElementById('search-card').classList.toggle('hidden', name !== 'search');
        document.getElementById('playlist-card').classList.toggle('hidden', name !== 'playlist');
        document.getElementById('media-card').classList.toggle('hidden', name !== 'media');
        syncMiniBar();
      }
      if (pushHist) {
        if (_navStack[_navStack.length - 1] !== name) {
          _navStack.push(name);
          try { history.pushState({ screen: name }, ''); } catch (e) {}
        }
      }
      syncBackButton();
    }

    function goBack() {
      if (_fetchAbort) {
        _fetchAbort.abort();
        _fetchAbort = null;
      }
      if (_navStack.length > 1) {
        _navStack.pop();
        const prev = _navStack[_navStack.length - 1] || 'home';
        showScreen(prev, false);
        return;
      }
      showScreen('home', false);
    }

    function goHome() {
      if (_fetchAbort) {
        _fetchAbort.abort();
        _fetchAbort = null;
      }
      _navStack = ['home'];
      setLoadingSkeleton(false);
      document.getElementById('inspect-error').classList.add('hidden');
      showScreen('home', false);
    }

    window.addEventListener('popstate', () => {
      if (_navStack.length > 1) _navStack.pop();
      showScreen(_navStack[_navStack.length - 1] || 'home', false);
    });

    document.getElementById('btn-global-back').addEventListener('click', goBack);
    document.getElementById('brand-home').addEventListener('click', goHome);

    // Hide browser context menu on app chrome; keep it inside inputs & links for Copy/Paste
    document.addEventListener('contextmenu', (e) => {
      const t = e.target;
      if (t && ['INPUT', 'TEXTAREA', 'SELECT', 'A'].includes(t.tagName)) return;
      if (t && t.closest && t.closest('input, textarea, a, .selectable')) return;
      e.preventDefault();
    });

    async function cancelOrRemoveJob(jobId) {
      const idx = state.jobs.findIndex(j => j.id === jobId);
      if (idx < 0) return;
      const job = state.jobs[idx];
      const qIdx = state.batchQueue.findIndex(j => j.id === jobId);
      if (qIdx >= 0) state.batchQueue.splice(qIdx, 1);
      state.jobs.splice(idx, 1);
      if (job.status === 'running' && !String(jobId).startsWith('q-')) {
        try {
          await fetch(`/api/cancel/${jobId}`, { method: 'POST' });
        } catch (e) {}
        showToast('Download cancelled');
      }
      renderJobs();
      drainBatchQueue();
    }

    document.getElementById('btn-cancel-all').addEventListener('click', async () => {
      const activeIds = state.jobs
        .filter(j => j.status === 'running' && !String(j.id).startsWith('q-'))
        .map(j => j.id);
      state.batchQueue = [];
      state.jobs = state.jobs.filter(j => j.status === 'done');
      renderJobs();
      for (const id of activeIds) {
        try { await fetch(`/api/cancel/${id}`, { method: 'POST' }); } catch (e) {}
      }
      state.batchRunning = 0;
      showToast('Cancelled active & queued downloads');
    });

    function retryJob(jobId) {
      const job = state.jobs.find(j => j.id === jobId);
      if (!job || !job._payload) return;
      job.status = 'running';
      job.progress = 0;
      job.stage = 'Queued to resume...';
      state.batchQueue.push(job);
      renderJobs();
      drainBatchQueue();
    }

    document.getElementById('btn-retry-failed').addEventListener('click', () => {
      let n = 0;
      state.jobs.forEach(j => {
        if (j.status === 'error' && j._payload) {
          j.status = 'running';
          j.progress = 0;
          j.stage = 'Queued to resume...';
          state.batchQueue.push(j);
          n++;
        }
      });
      if (n > 0) {
        renderJobs();
        showToast(`Retrying ${n} failed download${n > 1 ? 's' : ''}`);
        drainBatchQueue();
      }
    });

    document.getElementById('btn-clear-done').addEventListener('click', () => {
      state.jobs = state.jobs.filter(j => j.status !== 'done' && j.status !== 'error' && j.status !== 'cancelled');
      renderJobs();
    });

    document.getElementById('btn-toggle-tags').addEventListener('click', () => {
      const grid = document.getElementById('meta-grid');
      const hidden = grid.classList.toggle('hidden');
      document.getElementById('btn-toggle-tags').textContent = hidden ? 'Edit tags' : 'Hide tags';
    });

    document.getElementById('tab-audio').addEventListener('click', () => setMode('audio'));
    document.getElementById('tab-video').addEventListener('click', () => setMode('video'));
    document.getElementById('btn-open-folder').addEventListener('click', () => openFolder(''));
    document.getElementById('btn-devices').addEventListener('click', () => {
      document.getElementById('devices-modal').classList.remove('hidden');
    });
    document.getElementById('btn-close-devices').addEventListener('click', () => {
      document.getElementById('devices-modal').classList.add('hidden');
    });
    document.getElementById('devices-modal').addEventListener('click', (e) => {
      if (e.target.id === 'devices-modal') {
        document.getElementById('devices-modal').classList.add('hidden');
      }
    });

    const urlInput = document.getElementById('url-input');
    const clearBtn = document.getElementById('btn-clear');
    const pasteBtn = document.getElementById('btn-paste');

    function looksLikeUrl(text) {
      const s = (text || '').trim();
      if (!s || /\s/.test(s)) return false;
      if (/^https?:\/\//i.test(s)) return true;
      return /^([a-z0-9-]+\.)+[a-z]{2,}(\/|\?|#|$)/i.test(s);
    }

    function syncInputButtons() {
      const val = urlInput.value.trim();
      const hasText = val.length > 0;
      clearBtn.classList.toggle('hidden', !hasText);
      pasteBtn.classList.toggle('hidden', hasText);
      const lbl = document.getElementById('btn-inspect-label');
      if (lbl && !document.getElementById('btn-inspect').disabled) {
        lbl.textContent = (!hasText || looksLikeUrl(val)) ? 'Fetch' : 'Search';
      }
    }
    urlInput.addEventListener('input', syncInputButtons);

    function renderSearchResults(query, results) {
      state.searchResults = results || [];
      state.searchQuery = query || '';
      const card = document.getElementById('search-card');
      const list = document.getElementById('search-list');
      const titleEl = document.getElementById('search-title');
      document.getElementById('empty-hint').classList.add('hidden');
      document.getElementById('playlist-card').classList.add('hidden');
      document.getElementById('media-card').classList.add('hidden');
      card.classList.remove('hidden');
      titleEl.textContent = `Best Matches for "${query}"`;

      if (!results || results.length === 0) {
        list.innerHTML = '<div class="notice">No matching songs or videos found. Try different keywords or paste a direct link.</div>';
        return;
      }

      list.innerHTML = results.map((r, i) => `
        <button type="button" class="sr-item ${r.isBestMatch ? 'best' : ''}" data-sidx="${i}">
          <div class="sr-thumb-wrap">
            ${r.thumbnail ? `<img class="sr-thumb" src="${escapeHtml(r.thumbnail)}" alt="" loading="lazy" />` : ''}
            ${r.duration ? `<span class="sr-dur">${escapeHtml(r.duration)}</span>` : ''}
          </div>
          <div class="sr-meta">
            <div class="sr-title">${escapeHtml(r.title)}</div>
            <div class="sr-sub">
              <span>${escapeHtml(r.uploader)}</span>
              ${r.isBestMatch ? `<span class="sr-pill best">Best Quality Match · ${escapeHtml(r.badge)}</span>` : `<span class="sr-pill">${escapeHtml(r.badge)}</span>`}
            </div>
          </div>
        </button>
      `).join('');

      list.querySelectorAll('[data-sidx]').forEach(el => {
        el.addEventListener('click', () => {
          const item = state.searchResults[Number(el.dataset.sidx)];
          if (item && item.url) {
            inspectTargetUrl(item.url, true);
          }
        });
      });
    }

    function renderCookiesSelect() {
      const sel = document.getElementById('cookies-select');
      const statusEl = document.getElementById('cookies-file-status');
      if (statusEl) {
        statusEl.textContent = state.useCookiesFile
          ? 'Active: using imported cookies.txt'
          : (state.hasCookiesFile ? 'cookies.txt imported (click dropdown to use)' : 'Best for Brave/Chromium on Linux');
      }
      if (!sel) return;
      const all = state.availableBrowsers.length > 0
        ? state.availableBrowsers
        : ['brave', 'firefox', 'chrome', 'chromium', 'edge'];
      const opts = ['<option value="">Off</option>'];
      if (state.hasCookiesFile) {
        opts.push('<option value="__file__">cookies.txt (imported)</option>');
      }
      all.forEach(b => {
        opts.push(`<option value="${escapeHtml(b)}">${escapeHtml(b.charAt(0).toUpperCase() + b.slice(1))}</option>`);
      });
      sel.innerHTML = opts.join('');
      sel.value = state.useCookiesFile ? '__file__' : (state.cookiesBrowser || '');
    }

    async function saveCookiesBrowser(browser) {
      const payload = browser === '__file__'
        ? { useCookiesFile: true }
        : { cookiesBrowser: browser || '', useCookiesFile: false };
      const res = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (res.ok) {
        state.cookiesBrowser = data.cookiesBrowser || '';
        state.useCookiesFile = !!data.useCookiesFile;
        state.hasCookiesFile = !!data.hasCookiesFile;
        if (data.availableBrowsers) state.availableBrowsers = data.availableBrowsers;
        renderCookiesSelect();
        showToast(state.useCookiesFile ? 'Using imported cookies.txt' : (state.cookiesBrowser ? `Cookies enabled: ${state.cookiesBrowser}` : 'Cookies disabled'));
      }
    }

    document.getElementById('cookies-select').addEventListener('change', (e) => {
      saveCookiesBrowser(e.target.value);
    });

    document.getElementById('cookies-file-input').addEventListener('change', async (e) => {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      try {
        const content = await file.text();
        const res = await fetch('/api/cookies/upload', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Could not import cookies.txt');
        state.useCookiesFile = true;
        state.hasCookiesFile = true;
        state.cookiesBrowser = '';
        renderCookiesSelect();
        showToast('Imported cookies.txt! Retrying link...');
        const curUrl = urlInput.value.trim();
        if (curUrl && looksLikeUrl(curUrl)) {
          inspectTargetUrl(curUrl, false, '__file__');
        }
      } catch (err) {
        showToast(err.message);
      } finally {
        e.target.value = '';
      }
    });

    function updatePlaylistToolbar() {
      const entries = (state.playlist && state.playlist.entries) || [];
      const n = state.plSelected.size;
      const cntEl = document.getElementById('pl-sel-count');
      const dlBtn = document.getElementById('btn-pl-download');
      const allBtn = document.getElementById('btn-pl-toggle-all');
      if (cntEl) cntEl.textContent = `${n} selected`;
      if (dlBtn) {
        dlBtn.disabled = n === 0;
        dlBtn.textContent = n > 0 ? `Download Selected (${n})` : 'Download Selected';
      }
      if (allBtn) {
        allBtn.textContent = (entries.length > 0 && n === entries.length) ? 'Select None' : 'Select All';
      }
    }

    function renderPlaylist(data) {
      state.playlist = data;
      state.plSelected = new Set();
      document.getElementById('empty-hint').classList.add('hidden');
      document.getElementById('search-card').classList.add('hidden');
      document.getElementById('media-card').classList.add('hidden');
      const card = document.getElementById('playlist-card');
      card.classList.remove('hidden');

      const entries = data.entries || [];
      document.getElementById('pl-heading').textContent = `Playlist · ${entries.length} items`;
      document.getElementById('pl-title').textContent = data.title || 'Playlist';
      document.getElementById('pl-sub').innerHTML = `${data.uploader ? `<span>${escapeHtml(data.uploader)}</span>` : ''}<span class="badge">${entries.length} videos</span>`;

      const list = document.getElementById('pl-list');
      if (!entries.length) {
        list.innerHTML = '<div class="notice">No playable items found in this playlist.</div>';
        updatePlaylistToolbar();
        return;
      }

      list.innerHTML = entries.map((e, i) => `
        <div class="pl-row ${data.highlightId && e.id === data.highlightId ? 'hl' : ''}" data-pidx="${i}">
          <input type="checkbox" class="pl-chk" data-pchk="${i}" aria-label="Select ${escapeHtml(e.title)}" />
          <button type="button" class="pl-open" data-popen="${i}">
            <span class="pl-idx">${e.index || i + 1}</span>
            <div class="sr-thumb-wrap">
              ${e.thumbnail ? `<img class="sr-thumb" src="${escapeHtml(e.thumbnail)}" alt="" loading="lazy" />` : ''}
              ${e.duration ? `<span class="sr-dur">${escapeHtml(e.duration)}</span>` : ''}
            </div>
            <div class="sr-meta">
              <div class="sr-title">${escapeHtml(e.title)}</div>
              <div class="sr-sub">
                <span>${escapeHtml(e.uploader || '')}</span>
                ${data.highlightId && e.id === data.highlightId ? '<span class="sr-pill best">Linked Episode</span>' : ''}
              </div>
            </div>
          </button>
        </div>
      `).join('');

      list.querySelectorAll('[data-pchk]').forEach(chk => {
        chk.addEventListener('change', () => {
          const idx = Number(chk.dataset.pchk);
          const row = chk.closest('.pl-row');
          if (chk.checked) {
            state.plSelected.add(idx);
            row.classList.add('checked');
          } else {
            state.plSelected.delete(idx);
            row.classList.remove('checked');
          }
          updatePlaylistToolbar();
        });
      });

      list.querySelectorAll('[data-popen]').forEach(btn => {
        btn.addEventListener('click', () => {
          const item = entries[Number(btn.dataset.popen)];
          if (item && item.url) {
            inspectTargetUrl(item.url, false, null, true);
          }
        });
      });
      updatePlaylistToolbar();
    }

    function drainBatchQueue() {
      const MAX_CONCURRENT = 1;
      while (state.batchRunning < MAX_CONCURRENT && state.batchQueue.length > 0) {
        const job = state.batchQueue.shift();
        state.batchRunning += 1;
        job.stage = 'Starting...';
        renderJobs();
        (async (j) => {
          try {
            const res = await fetch('/api/download', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(j._payload),
            });
            const data = await res.json();
            if (!res.ok) throw new Error(data.error || 'Could not start download');
            j.id = data.taskId;
            j.progress = 3;
            renderJobs();
            pollJob(j, () => {
              state.batchRunning = Math.max(0, state.batchRunning - 1);
              drainBatchQueue();
            });
          } catch (err) {
            j.status = 'error';
            j.progress = 0;
            j.stage = err.message;
            renderJobs();
            state.batchRunning = Math.max(0, state.batchRunning - 1);
            drainBatchQueue();
          }
        })(job);
      }
    }

    document.getElementById('btn-pl-toggle-all').addEventListener('click', () => {
      const entries = (state.playlist && state.playlist.entries) || [];
      const selectAll = state.plSelected.size !== entries.length;
      state.plSelected = new Set(selectAll ? entries.map((_, i) => i) : []);
      document.querySelectorAll('#pl-list .pl-row').forEach((row, i) => {
        const chk = row.querySelector('.pl-chk');
        if (chk) chk.checked = selectAll;
        row.classList.toggle('checked', selectAll);
      });
      updatePlaylistToolbar();
    });

    document.getElementById('btn-pl-download').addEventListener('click', () => {
      const entries = (state.playlist && state.playlist.entries) || [];
      const idxs = Array.from(state.plSelected).sort((a, b) => a - b);
      if (!idxs.length) return;
      const preset = document.getElementById('pl-preset').value;
      const parts = preset.split(':');
      const mode = parts[0];
      idxs.forEach(i => {
        const item = entries[i];
        if (!item) return;
        const payload = {
          url: item.url,
          mode,
          height: mode === 'video' ? Number(parts[1]) : null,
          container: mode === 'video' ? (parts[2] || 'mp4') : 'mp4',
          audioFormat: mode === 'audio' ? (parts[1] || 'original') : 'original',
          thumbnail: item.thumbnail || '',
          durationSec: item.durationSec || 0,
          embedTags: true,
          embedLyrics: mode === 'audio',
          saveLrc: mode === 'audio',
          meta: { title: item.title, artist: item.uploader || '', album: state.playlist.title || '', year: '' },
        };
        const job = {
          id: 'q-' + Math.random().toString(36).slice(2, 9),
          mode,
          title: item.title,
          status: 'running',
          progress: 0,
          stage: 'Queued...',
          filename: '',
          _payload: payload,
        };
        state.jobs.push(job);
        state.batchQueue.push(job);
      });
      renderJobs();
      showToast(`Queued ${idxs.length} downloads`);
      if (window.innerWidth < 1020) {
        document.getElementById('jobs-card').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
      drainBatchQueue();
    });

    document.getElementById('btn-close-playlist').addEventListener('click', () => showScreen('home'));

    document.getElementById('btn-back-playlist').addEventListener('click', () => showScreen('playlist'));

    async function inspectTargetUrl(rawUrl, fromSearch = false, overrideCookies = null, fromPlaylist = false) {
      const url = /^https?:\/\//i.test(rawUrl) ? rawUrl : `https://${rawUrl}`;
      const errBox = document.getElementById('inspect-error');
      const btn = document.getElementById('btn-inspect');
      const lbl = document.getElementById('btn-inspect-label');
      if (_fetchAbort) _fetchAbort.abort();
      _fetchAbort = new AbortController();
      const myAbort = _fetchAbort;
      errBox.classList.add('hidden');
      btn.disabled = true;
      lbl.innerHTML = '<span class="spin"></span>';
      document.getElementById('search-card').classList.add('hidden');
      document.getElementById('playlist-card').classList.add('hidden');
      document.getElementById('media-card').classList.add('hidden');
      setLoadingSkeleton(true);
      try {
        const reqBody = { url };
        if (fromPlaylist) reqBody.forceSingle = true;
        if (overrideCookies !== null) reqBody.cookiesBrowser = overrideCookies;
        const res = await fetch('/api/inspect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(reqBody),
          signal: myAbort.signal,
        });
        const data = await res.json();
        if (!res.ok) {
          setLoadingSkeleton(false);
          const rawMsg = data.error || 'Failed to inspect URL';
          if (data.needsCookies) {
            const isAge = /age|confirm your age|18\+|inappropriate/i.test(rawMsg);
            const isShowOrList = /\/(show|playlist)\b|list=/i.test(url);
            const targetWord = isShowOrList ? 'playlist / show' : 'video';
            const titleText = isAge
              ? `18+ Age-Restricted ${isShowOrList ? 'Playlist' : 'Video'}`
              : 'Sign-In Required';
            const bodyText = isAge
              ? `YouTube marked this ${targetWord} as 18+ (age-restricted), so it requires a signed-in, age-verified account to fetch.`
              : `This ${targetWord} requires a signed-in account to fetch.`;
            const cleanRaw = rawMsg.replace(/\.?\s*See https?:\/\/\S+/gi, '').replace(/\.?\s*Also see https?:\/\/\S+/gi, '').trim();
            const activeSource = data.cookiesBrowser || (state.useCookiesFile ? 'cookies.txt' : '');
            const hintLine = activeSource ? ` (Tried with ${escapeHtml(activeSource)} cookies.)` : '';
            setNotice(errBox, 'warn', `<strong>${escapeHtml(titleText)}</strong><br/>${escapeHtml(bodyText)}${hintLine}<div style="margin-top:4px;font-size:11px;opacity:0.72;word-break:break-word;">${escapeHtml(cleanRaw)}</div>`);
            const browsers = (data.availableBrowsers && data.availableBrowsers.length)
              ? data.availableBrowsers
              : (state.availableBrowsers.length ? state.availableBrowsers : ['firefox', 'brave', 'chrome']);
            const row = document.createElement('div');
            row.style.cssText = 'display:flex;flex-wrap:wrap;gap:6px;margin-top:9px;align-items:center;';
            const autoBtn = document.createElement('button');
            autoBtn.type = 'button';
            autoBtn.className = 'clear-done-btn';
            autoBtn.style.cssText = 'color:#04130d;border-color:rgba(52,211,153,0.8);background:#34d399;padding:5px 11px;font-size:11.5px;font-weight:700;';
            autoBtn.textContent = 'Auto-grab cookies.txt from Downloads';
            autoBtn.addEventListener('click', async () => {
              autoBtn.disabled = true;
              autoBtn.textContent = 'Checking...';
              try {
                const ar = await fetch('/api/cookies/auto-find', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
                const ad = await ar.json();
                if (!ar.ok) {
                  showToast(ad.error || 'No cookies.txt found in Downloads');
                  autoBtn.disabled = false;
                  autoBtn.textContent = 'Auto-grab cookies.txt from Downloads';
                  return;
                }
                state.useCookiesFile = true;
                state.hasCookiesFile = true;
                state.cookiesBrowser = '';
                renderCookiesSelect();
                showToast(`Imported ${ad.source} — retrying!`);
                inspectTargetUrl(url, fromSearch, '__file__');
              } catch (e) {
                autoBtn.disabled = false;
                autoBtn.textContent = 'Auto-grab cookies.txt from Downloads';
              }
            });
            row.appendChild(autoBtn);
            const importBtn = document.createElement('button');
            importBtn.type = 'button';
            importBtn.className = 'clear-done-btn';
            importBtn.style.cssText = 'color:#a7f3d0;border-color:rgba(52,211,153,0.45);background:rgba(16,185,129,0.14);padding:5px 11px;font-size:11.5px;font-weight:600;';
            importBtn.textContent = 'Pick file';
            importBtn.addEventListener('click', () => {
              document.getElementById('cookies-file-input').click();
            });
            row.appendChild(importBtn);
            browsers.forEach(b => {
              const rbtn = document.createElement('button');
              rbtn.type = 'button';
              rbtn.className = 'clear-done-btn';
              rbtn.style.cssText = 'color:#fde68a;border-color:rgba(245,158,11,0.45);background:rgba(245,158,11,0.12);padding:5px 10px;font-size:11.5px;';
              rbtn.textContent = `Try ${b.charAt(0).toUpperCase() + b.slice(1)}`;
              rbtn.addEventListener('click', async () => {
                await saveCookiesBrowser(b);
                inspectTargetUrl(url, fromSearch, b);
              });
              row.appendChild(rbtn);
            });
            errBox.querySelector('span').appendChild(row);
          } else {
            const cleanMsg = rawMsg.replace(/\.?\s*See https?:\/\/\S+/gi, '').replace(/\.?\s*Also see https?:\/\/\S+/gi, '').trim();
            setNotice(errBox, 'err', escapeHtml(cleanMsg));
          }
          errBox.classList.remove('hidden');
          return;
        }
        setLoadingSkeleton(false);
        if (data.isPlaylist) {
          renderPlaylist(data);
          showScreen('playlist');
          return;
        }
        state.media = data;
        document.getElementById('btn-back-search').classList.toggle('hidden', !(fromSearch && state.searchResults && state.searchResults.length > 0));
        document.getElementById('btn-back-playlist').classList.toggle('hidden', !(fromPlaylist && state.playlist && state.playlist.entries && state.playlist.entries.length > 0));
        renderMedia();
        showScreen('media');
      } catch (err) {
        if (err && err.name === 'AbortError') {
          setLoadingSkeleton(false);
          return;
        }
        setLoadingSkeleton(false);
        setNotice(errBox, 'err', escapeHtml(err.message));
        errBox.classList.remove('hidden');
      } finally {
        if (_fetchAbort === myAbort) _fetchAbort = null;
        btn.disabled = false;
        syncInputButtons();
      }
    }

    document.getElementById('btn-close-search').addEventListener('click', () => showScreen('home'));

    document.getElementById('btn-back-search').addEventListener('click', () => showScreen('search'));

    clearBtn.addEventListener('click', () => {
      if (_fetchAbort) {
        _fetchAbort.abort();
        _fetchAbort = null;
        setLoadingSkeleton(false);
        showToast('Fetch cancelled');
      }
      urlInput.value = '';
      syncInputButtons();
      urlInput.focus();
    });

    pasteBtn.addEventListener('click', async () => {
      try {
        const text = await navigator.clipboard.readText();
        if (text) {
          urlInput.value = text.trim();
          syncInputButtons();
          document.getElementById('inspect-form').requestSubmit();
        }
      } catch {
        urlInput.focus();
      }
    });

    document.getElementById('btn-install-app').addEventListener('click', async () => {
      const btn = document.getElementById('btn-install-app');
      const toast = document.getElementById('install-toast');

      // 1. Mobile / Browser PWA install prompt (Android Chrome, Desktop Chrome/Edge)
      if (state.deferredInstallPrompt) {
        state.deferredInstallPrompt.prompt();
        const choice = await state.deferredInstallPrompt.userChoice;
        if (choice && choice.outcome === 'accepted') {
          state.deferredInstallPrompt = null;
          setNotice(toast, 'ok', 'OmniFetch added to your Home Screen!');
          toast.classList.remove('hidden');
          btn.classList.add('ok');
          btn.querySelector('span').textContent = 'Installed';
        }
        return;
      }

      // 2. iOS Safari instruction
      if (state.isIOS) {
        setNotice(toast, 'ok', 'On iPhone/iPad: Tap the Share button at the bottom of Safari, then tap "Add to Home Screen".');
        toast.classList.remove('hidden');
        return;
      }

      // 3. Desktop OS App Menu / Shortcut installer (Linux, macOS, Windows)
      btn.disabled = true;
      btn.querySelector('span').textContent = 'Installing...';
      try {
        const res = await fetch('/api/install-app', { method: 'POST' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Install failed');
        setNotice(toast, 'ok', data.message || 'Installed OmniFetch app!');
        toast.classList.remove('hidden');
        btn.classList.add('ok');
        btn.querySelector('span').textContent = 'Installed';
      } catch (err) {
        setNotice(toast, 'err', err.message);
        toast.classList.remove('hidden');
        btn.disabled = false;
        btn.querySelector('span').textContent = 'Install App';
      }
    });

    document.getElementById('inspect-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const raw = urlInput.value.trim();
      const errBox = document.getElementById('inspect-error');
      const btn = document.getElementById('btn-inspect');
      const lbl = document.getElementById('btn-inspect-label');
      errBox.classList.add('hidden');
      if (!raw) return;

      if (looksLikeUrl(raw)) {
        await inspectTargetUrl(raw, false);
        return;
      }

      btn.disabled = true;
      lbl.innerHTML = '<span class="spin"></span>';
      if (_fetchAbort) _fetchAbort.abort();
      _fetchAbort = new AbortController();
      const myAbort = _fetchAbort;
      document.getElementById('media-card').classList.add('hidden');
      document.getElementById('playlist-card').classList.add('hidden');
      document.getElementById('search-card').classList.add('hidden');
      setLoadingSkeleton(true);
      try {
        const res = await fetch('/api/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ query: raw }),
          signal: myAbort.signal,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Search failed');
        setLoadingSkeleton(false);
        renderSearchResults(data.query || raw, data.results || []);
        showScreen('search');
      } catch (err) {
        if (err && err.name === 'AbortError') {
          setLoadingSkeleton(false);
          return;
        }
        setLoadingSkeleton(false);
        setNotice(errBox, 'err', err.message);
        errBox.classList.remove('hidden');
      } finally {
        if (_fetchAbort === myAbort) _fetchAbort = null;
        btn.disabled = false;
        syncInputButtons();
      }
    });

    document.getElementById('btn-download').addEventListener('click', async () => {
      if (!state.media) return;
      try {
        const currentMode = state.mode;
        const res = await fetch('/api/download', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            url: state.media.url,
            mode: currentMode,
            height: state.videoHeight,
            container: state.videoContainer,
            audioFormat: state.audioFormat,
            audioFormatId: state.media.nativeAudio ? state.media.nativeAudio.formatId : '',
            nativeM4aId: state.media.nativeM4a ? state.media.nativeM4a.formatId : '',
            thumbnail: state.media.thumbnail || '',
            durationSec: state.media.durationSec || 0,
            embedTags: document.getElementById('chk-tags').checked,
            embedLyrics: document.getElementById('chk-lyrics').checked,
            saveLrc: document.getElementById('chk-lrc').checked,
            meta: {
              title: document.getElementById('tag-title').value.trim(),
              artist: document.getElementById('tag-artist').value.trim(),
              album: document.getElementById('tag-album').value.trim(),
              year: document.getElementById('tag-year').value.trim(),
            },
          }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Could not start download');
        const job = {
          id: data.taskId,
          mode: currentMode,
          title: state.media.title,
          status: 'running',
          progress: 5,
          stage: 'Starting...',
          filename: '',
        };
        state.jobs.unshift(job);
        renderJobs();
        showToast('Download started');
        if (window.innerWidth < 1020) {
          document.getElementById('jobs-card').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        }
        pollJob(job);
      } catch (err) {
        const errBox = document.getElementById('inspect-error');
        setNotice(errBox, 'err', err.message);
        errBox.classList.remove('hidden');
      }
    });

    // Handle Android Share Sheet / ?url= query parameter automatically
    (function checkSharedParams() {
      const params = new URLSearchParams(window.location.search);
      const shared = params.get('url') || params.get('text') || '';
      const match = shared.match(/https?:\/\/[^\s]+/i);
      if (match) {
        urlInput.value = match[0];
        syncInputButtons();
        setTimeout(() => document.getElementById('inspect-form').requestSubmit(), 250);
      }
    })();

    // =========================================================================
    // BUILT-IN MEDIA PLAYER & LOCAL LIBRARY
    // =========================================================================
    const playerState = {
      view: 'downloader', // 'downloader' | 'player'
      library: [],
      filter: 'all',
      query: '',
      currentIdx: -1,
      currentItem: null,
      shuffle: false,
      repeat: 'off', // 'off' | 'all' | 'one'
      speeds: [1.0, 1.25, 1.5, 2.0, 0.75],
      speedIdx: 0,
      syncedLyrics: [],
      activeLyricIdx: -1,
    };

    const audioEl = document.getElementById('audio-player');
    const videoEl = document.getElementById('video-player');
    const seekBar = document.getElementById('seek-bar');
    const volBar = document.getElementById('vol-bar');

    function fmtTime(sec) {
      if (!sec || !isFinite(sec)) return '00:00';
      const s = Math.floor(sec);
      const m = Math.floor(s / 60);
      const r = s % 60;
      return `${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
    }

    function activeMediaEl() {
      return (playerState.currentItem && playerState.currentItem.kind === 'video') ? videoEl : audioEl;
    }

    function setAppView(view) {
      if (view === 'player') {
        showScreen('player', true);
      } else {
        const lastDl = [..._navStack].reverse().find(s => s !== 'player') || 'home';
        showScreen(lastDl, true);
      }
    }

    function syncMiniBar() {
      const bar = document.getElementById('mini-bar');
      const show = playerState.view === 'downloader' && !!playerState.currentItem;
      bar.classList.toggle('hidden', !show);
      if (!show) return;
      const item = playerState.currentItem;
      document.getElementById('mini-title').textContent = item.title;
      document.getElementById('mini-sub').textContent = `${item.artist} · ${item.ext}`;
      const artEl = document.getElementById('mini-art');
      artEl.innerHTML = item.coverUrl
        ? `<img src="${item.coverUrl}" alt="" />`
        : `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>`;
      const el = activeMediaEl();
      document.getElementById('mini-play').innerHTML = el.paused ? '&#9654;' : '&#10074;&#10074;';
    }

    function syncPlayIcons() {
      const el = activeMediaEl();
      const paused = el.paused;
      document.getElementById('icon-play').classList.toggle('hidden', !paused);
      document.getElementById('icon-pause').classList.toggle('hidden', paused);
      syncMiniBar();
    }

    function getFilteredLibrary() {
      const q = playerState.query.trim().toLowerCase();
      return playerState.library.filter(item => {
        if (playerState.filter !== 'all' && item.kind !== playerState.filter) return false;
        if (q && !item.title.toLowerCase().includes(q) && !item.artist.toLowerCase().includes(q) && !item.filename.toLowerCase().includes(q)) return false;
        return true;
      });
    }

    function renderLibrary() {
      const list = document.getElementById('lib-list');
      const lbl = document.getElementById('btn-player-label');
      const head = document.getElementById('lib-heading');
      const total = playerState.library.length;
      lbl.textContent = total > 0 ? `Player (${total})` : 'Player';
      head.textContent = `Library (${total})`;

      const items = getFilteredLibrary();
      if (items.length === 0) {
        list.innerHTML = `<div class="jobs-empty"><span>${total === 0 ? 'No downloaded files yet in ~/Downloads/OmniFetch.' : 'No matching files in library.'}</span></div>`;
        return;
      }

      const curName = playerState.currentItem ? playerState.currentItem.filename : '';
      list.innerHTML = items.map(item => {
        const isPlaying = item.filename === curName;
        const enc = encodeURIComponent(item.filename);
        const icon = item.kind === 'video'
          ? '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="4" width="20" height="16" rx="2"/><polygon points="10 9 15 12 10 15 10 9" fill="currentColor"/></svg>'
          : '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>';
        return `
          <div class="lib-row">
            <button type="button" class="lib-item ${isPlaying ? 'playing' : ''}" data-fname="${enc}">
              <div class="lib-thumb">${item.coverUrl ? `<img src="${item.coverUrl}" alt="" loading="lazy" />` : icon}</div>
              <div class="lib-meta">
                <div class="lib-title">${escapeHtml(item.title)}</div>
                <div class="lib-sub">${escapeHtml(item.artist)}${item.sizeText ? ' · ' + item.sizeText : ''}</div>
              </div>
              <span class="lib-badge">${isPlaying ? 'PLAYING' : escapeHtml(item.ext)}</span>
            </button>
            <button type="button" class="lib-del" data-del="${enc}" title="Delete from disk">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                <polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/>
              </svg>
            </button>
          </div>`;
      }).join('');

      list.querySelectorAll('[data-fname]').forEach(btn => {
        btn.addEventListener('click', () => {
          const fname = decodeURIComponent(btn.dataset.fname);
          const idx = playerState.library.findIndex(x => x.filename === fname);
          if (idx >= 0) playLibraryIndex(idx);
        });
      });

      list.querySelectorAll('[data-del]').forEach(btn => {
        btn.addEventListener('click', async (e) => {
          e.stopPropagation();
          if (!btn.classList.contains('confirm')) {
            btn.classList.add('confirm');
            btn.textContent = 'Del?';
            setTimeout(() => {
              if (btn.isConnected && btn.classList.contains('confirm')) {
                btn.classList.remove('confirm');
                btn.innerHTML = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>';
              }
            }, 3000);
            return;
          }
          const fname = decodeURIComponent(btn.dataset.del);
          btn.disabled = true;
          btn.textContent = '...';
          try {
            const res = await fetch('/api/library/delete', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ filename: fname }),
            });
            if (res.ok) {
              if (playerState.currentItem && playerState.currentItem.filename === fname) {
                audioEl.pause();
                videoEl.pause();
                audioEl.removeAttribute('src');
                videoEl.removeAttribute('src');
                playerState.currentItem = null;
                playerState.currentIdx = -1;
                document.getElementById('np-title').textContent = 'Select a track or video';
                document.getElementById('np-artist').textContent = 'Your ~/Downloads/OmniFetch library';
                document.getElementById('np-meta-row').innerHTML = '';
                document.getElementById('lyrics-section').classList.add('hidden');
                syncPlayIcons();
              }
              await loadLibrary();
              showToast('Deleted from library');
            }
          } catch (err) {}
        });
      });
    }

    async function loadLibrary() {
      try {
        const res = await fetch('/api/library');
        const data = await res.json();
        playerState.library = data.items || [];
        renderLibrary();
      } catch (e) {}
    }

    function parseLrc(lrcText) {
      const lines = [];
      const re = /\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)/;
      for (const raw of (lrcText || '').split(/\r?\n/)) {
        const m = raw.match(re);
        if (m) {
          const t = parseInt(m[1], 10) * 60 + parseFloat(m[2]);
          const txt = m[3].trim();
          if (txt) lines.push({ time: t, text: txt });
        }
      }
      return lines.sort((a, b) => a.time - b.time);
    }

    async function loadTrackLyrics(item) {
      const sec = document.getElementById('lyrics-section');
      const box = document.getElementById('lyrics-box');
      const modeLbl = document.getElementById('lyrics-mode-label');
      playerState.syncedLyrics = [];
      playerState.activeLyricIdx = -1;
      sec.classList.add('hidden');
      box.innerHTML = '';
      if (!item || item.kind === 'video') return;
      try {
        const res = await fetch(item.lyricsUrl);
        if (!res.ok) return;
        const data = await res.json();
        if (data.synced) {
          const parsed = parseLrc(data.synced);
          if (parsed.length > 0) {
            playerState.syncedLyrics = parsed;
            modeLbl.textContent = 'Synced · click line to seek';
            box.innerHTML = parsed.map((l, i) => `<div class="lyric-line" data-lidx="${i}">${escapeHtml(l.text)}</div>`).join('');
            box.querySelectorAll('[data-lidx]').forEach(el => {
              el.addEventListener('click', () => {
                const line = playerState.syncedLyrics[Number(el.dataset.lidx)];
                if (line) {
                  audioEl.currentTime = line.time;
                  if (audioEl.paused) audioEl.play().catch(() => {});
                }
              });
            });
            sec.classList.remove('hidden');
            return;
          }
        }
        if (data.plain) {
          modeLbl.textContent = 'Plain';
          box.innerHTML = `<div class="lyrics-plain">${escapeHtml(data.plain)}</div>`;
          sec.classList.remove('hidden');
        }
      } catch (e) {}
    }

    function syncLyricsHighlight(currentTime) {
      const lines = playerState.syncedLyrics;
      if (!lines.length) return;
      let idx = -1;
      for (let i = 0; i < lines.length; i++) {
        if (currentTime >= lines[i].time - 0.15) idx = i;
        else break;
      }
      if (idx !== playerState.activeLyricIdx) {
        playerState.activeLyricIdx = idx;
        const box = document.getElementById('lyrics-box');
        box.querySelectorAll('.lyric-line').forEach((el, i) => {
          el.classList.toggle('active', i === idx);
          if (i === idx) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        });
      }
    }

    function playLibraryIndex(idx) {
      if (idx < 0 || idx >= playerState.library.length) return;
      const item = playerState.library[idx];
      playerState.currentIdx = idx;
      playerState.currentItem = item;

      // Stop both players first
      audioEl.pause();
      videoEl.pause();

      const isVideo = item.kind === 'video';
      document.getElementById('np-video-wrap').classList.toggle('hidden', !isVideo);
      document.getElementById('np-audio-stage').classList.toggle('hidden', isVideo);
      document.getElementById('np-audio-controls').classList.toggle('hidden', isVideo);

      document.getElementById('np-title').textContent = item.title;
      document.getElementById('np-artist').textContent = item.artist;
      document.getElementById('np-meta-row').innerHTML = `
        <span class="badge">${escapeHtml(item.ext)}</span>
        ${item.sizeText ? `<span class="badge">${escapeHtml(item.sizeText)}</span>` : ''}
        ${item.hasLyrics ? `<span class="badge lossless">SYNCED LYRICS</span>` : ''}
      `;

      const glow = document.getElementById('np-glow');
      const art = document.getElementById('np-art');
      if (item.coverUrl) {
        art.innerHTML = `<img src="${item.coverUrl}" alt="" />`;
        glow.style.backgroundImage = `url("${item.coverUrl}")`;
      } else {
        art.innerHTML = `<svg width="36" height="36" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/></svg>`;
        glow.style.backgroundImage = 'none';
      }

      const speed = playerState.speeds[playerState.speedIdx];
      if (isVideo) {
        videoEl.src = item.streamUrl;
        videoEl.volume = parseFloat(volBar.value);
        videoEl.playbackRate = speed;
        videoEl.play().catch(() => {});
      } else {
        audioEl.src = item.streamUrl;
        audioEl.volume = parseFloat(volBar.value);
        audioEl.playbackRate = speed;
        audioEl.play().catch(() => {});
      }

      loadTrackLyrics(item);
      renderLibrary();
      syncPlayIcons();

      if ('mediaSession' in navigator) {
        try {
          navigator.mediaSession.metadata = new MediaMetadata({
            title: item.title,
            artist: item.artist,
            album: item.album || 'OmniFetch',
            artwork: item.coverUrl ? [{ src: item.coverUrl, sizes: '600x600', type: 'image/jpeg' }] : [],
          });
          navigator.mediaSession.setActionHandler('play', () => activeMediaEl().play().catch(() => {}));
          navigator.mediaSession.setActionHandler('pause', () => activeMediaEl().pause());
          navigator.mediaSession.setActionHandler('previoustrack', () => playPrev());
          navigator.mediaSession.setActionHandler('nexttrack', () => playNext(false));
        } catch (e) {}
      }
    }

    async function playLibraryByName(encName) {
      const fname = decodeURIComponent(encName);
      await loadLibrary();
      const idx = playerState.library.findIndex(x => x.filename === fname);
      setAppView('player');
      if (idx >= 0) playLibraryIndex(idx);
    }

    function playNext(auto = false) {
      const len = playerState.library.length;
      if (!len) return;
      if (auto && playerState.repeat === 'one') {
        const el = activeMediaEl();
        el.currentTime = 0;
        el.play().catch(() => {});
        return;
      }
      if (playerState.shuffle && len > 1) {
        let next = playerState.currentIdx;
        while (next === playerState.currentIdx) next = Math.floor(Math.random() * len);
        playLibraryIndex(next);
        return;
      }
      const next = playerState.currentIdx + 1;
      if (next < len) {
        playLibraryIndex(next);
      } else if (playerState.repeat === 'all' || !auto) {
        playLibraryIndex(0);
      }
    }

    function playPrev() {
      const el = activeMediaEl();
      if (el.currentTime > 3) {
        el.currentTime = 0;
        return;
      }
      const len = playerState.library.length;
      if (!len) return;
      const prev = playerState.currentIdx > 0 ? playerState.currentIdx - 1 : len - 1;
      playLibraryIndex(prev);
    }

    function togglePlayPause() {
      if (!playerState.currentItem) {
        if (playerState.library.length > 0) playLibraryIndex(0);
        return;
      }
      const el = activeMediaEl();
      if (el.paused) el.play().catch(() => {});
      else el.pause();
    }

    let _lastTimeUi = 0;
    audioEl.addEventListener('timeupdate', () => {
      if (!isFinite(audioEl.duration)) return;
      const now = performance.now();
      if (now - _lastTimeUi < 120) return;
      _lastTimeUi = now;
      seekBar.value = (audioEl.currentTime / audioEl.duration) * 100;
      document.getElementById('time-cur').textContent = fmtTime(audioEl.currentTime);
      document.getElementById('time-dur').textContent = fmtTime(audioEl.duration);
      syncLyricsHighlight(audioEl.currentTime);
    });
    audioEl.addEventListener('play', syncPlayIcons);
    audioEl.addEventListener('pause', syncPlayIcons);
    audioEl.addEventListener('ended', () => playNext(true));

    videoEl.addEventListener('play', syncPlayIcons);
    videoEl.addEventListener('pause', syncPlayIcons);
    videoEl.addEventListener('ended', () => playNext(true));

    seekBar.addEventListener('input', () => {
      if (isFinite(audioEl.duration)) {
        audioEl.currentTime = (parseFloat(seekBar.value) / 100) * audioEl.duration;
      }
    });
    volBar.addEventListener('input', () => {
      const v = parseFloat(volBar.value);
      audioEl.volume = v;
      videoEl.volume = v;
      if (v > 0) _savedVol = v;
      document.getElementById('icon-vol-on').classList.toggle('hidden', v === 0);
      document.getElementById('icon-vol-off').classList.toggle('hidden', v !== 0);
    });
    document.getElementById('btn-mute').addEventListener('click', () => {
      const cur = parseFloat(volBar.value);
      const next = cur > 0 ? 0 : (_savedVol > 0 ? _savedVol : 1);
      volBar.value = next;
      audioEl.volume = next;
      videoEl.volume = next;
      document.getElementById('icon-vol-on').classList.toggle('hidden', next === 0);
      document.getElementById('icon-vol-off').classList.toggle('hidden', next !== 0);
    });

    document.getElementById('btn-play').addEventListener('click', togglePlayPause);
    document.getElementById('btn-next').addEventListener('click', () => playNext(false));
    document.getElementById('btn-prev').addEventListener('click', playPrev);
    document.getElementById('btn-shuffle').addEventListener('click', () => {
      playerState.shuffle = !playerState.shuffle;
      document.getElementById('btn-shuffle').classList.toggle('active', playerState.shuffle);
    });
    document.getElementById('btn-repeat').addEventListener('click', () => {
      const order = ['off', 'all', 'one'];
      playerState.repeat = order[(order.indexOf(playerState.repeat) + 1) % order.length];
      const btn = document.getElementById('btn-repeat');
      btn.classList.toggle('active', playerState.repeat !== 'off');
      btn.title = `Repeat: ${playerState.repeat.toUpperCase()}`;
    });
    document.getElementById('btn-speed').addEventListener('click', () => {
      playerState.speedIdx = (playerState.speedIdx + 1) % playerState.speeds.length;
      const spd = playerState.speeds[playerState.speedIdx];
      audioEl.playbackRate = spd;
      videoEl.playbackRate = spd;
      document.getElementById('btn-speed').textContent = `${spd.toFixed(2).replace(/\.00$/, '.0')}x`;
    });

    document.getElementById('btn-view-player').addEventListener('click', () => {
      setAppView(playerState.view === 'player' ? 'downloader' : 'player');
    });
    document.getElementById('btn-back-downloader').addEventListener('click', () => setAppView('downloader'));
    document.getElementById('btn-refresh-lib').addEventListener('click', loadLibrary);

    document.querySelectorAll('[data-lf]').forEach(btn => {
      btn.addEventListener('click', () => {
        playerState.filter = btn.dataset.lf;
        document.querySelectorAll('[data-lf]').forEach(b => b.classList.toggle('active', b === btn));
        renderLibrary();
      });
    });
    document.getElementById('lib-search').addEventListener('input', (e) => {
      playerState.query = e.target.value;
      renderLibrary();
    });

    document.getElementById('mini-art').addEventListener('click', () => setAppView('player'));
    document.getElementById('mini-info').addEventListener('click', () => setAppView('player'));
    document.getElementById('mini-play').addEventListener('click', togglePlayPause);
    document.getElementById('mini-prev').addEventListener('click', playPrev);
    document.getElementById('mini-next').addEventListener('click', () => playNext(false));

    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        setAppView('downloader');
        urlInput.focus();
        urlInput.select();
        return;
      }
      if (e.key === 'Escape') {
        if (_fetchAbort) {
          _fetchAbort.abort();
          _fetchAbort = null;
          setLoadingSkeleton(false);
          showToast('Fetch cancelled');
        }
        document.getElementById('devices-modal').classList.add('hidden');
        if (document.activeElement === urlInput) urlInput.blur();
        return;
      }
      if (e.altKey && e.key === 'ArrowLeft') {
        e.preventDefault();
        goBack();
        return;
      }
      if (['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) return;
      if (e.key === '/') {
        e.preventDefault();
        setAppView('downloader');
        urlInput.focus();
        return;
      }
      if (!playerState.currentItem) return;
      if (e.code === 'Space') {
        e.preventDefault();
        togglePlayPause();
      } else if (e.code === 'ArrowRight') {
        const el = activeMediaEl();
        if (isFinite(el.duration)) el.currentTime = Math.min(el.duration, el.currentTime + 5);
      } else if (e.code === 'ArrowLeft') {
        const el = activeMediaEl();
        el.currentTime = Math.max(0, el.currentTime - 5);
      }
    });

    checkHealth();
    loadLibrary();
  </script>
</body>
</html>
"""


# =============================================================================
# LOCAL MEDIA LIBRARY (FOR BUILT-IN MEDIA PLAYER)
# =============================================================================

AUDIO_EXTS = {".mp3", ".m4a", ".flac", ".wav", ".opus", ".ogg", ".aac", ".webm"}
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".m4v"}
MEDIA_EXTS = AUDIO_EXTS | VIDEO_EXTS


def resolve_library_file(raw_name: str) -> Path | None:
    """Safely resolve a filename inside DOWNLOAD_DIR with path-traversal protection."""
    decoded = urllib.parse.unquote(raw_name or "").strip()
    if not decoded or "/" in decoded or "\\" in decoded or decoded in (".", ".."):
        return None
    try:
        base = DOWNLOAD_DIR.resolve()
        candidate = (base / decoded).resolve()
        if candidate.parent != base or not candidate.is_file():
            return None
        return candidate
    except Exception:
        return None


def extract_media_meta(fpath: Path, want_cover: bool = False, want_lyrics: bool = False) -> tuple[dict, bytes | None, str]:
    """Read title, artist, album, embedded cover bytes, and embedded lyrics via mutagen."""
    meta = {"title": fpath.stem, "artist": "", "album": "", "hasCover": False}
    cover_bytes = None
    embedded_lyrics = ""
    ext = fpath.suffix.lower()
    if not HAS_MUTAGEN:
        return meta, cover_bytes, embedded_lyrics

    try:
        if ext == ".mp3":
            audio = MP3(str(fpath))
            tags = audio.tags
            if tags:
                if "TIT2" in tags and tags["TIT2"].text:
                    meta["title"] = str(tags["TIT2"].text[0])
                if "TPE1" in tags and tags["TPE1"].text:
                    meta["artist"] = str(tags["TPE1"].text[0])
                if "TALB" in tags and tags["TALB"].text:
                    meta["album"] = str(tags["TALB"].text[0])
                apics = tags.getall("APIC")
                if apics:
                    meta["hasCover"] = True
                    if want_cover:
                        cover_bytes = bytes(apics[0].data)
                if want_lyrics:
                    uslts = tags.getall("USLT")
                    if uslts:
                        embedded_lyrics = str(uslts[0].text or "")
        elif ext in (".m4a", ".mp4", ".aac"):
            audio = MP4(str(fpath))
            if "\xa9nam" in audio and audio["\xa9nam"]:
                meta["title"] = str(audio["\xa9nam"][0])
            if "\xa9ART" in audio and audio["\xa9ART"]:
                meta["artist"] = str(audio["\xa9ART"][0])
            if "\xa9alb" in audio and audio["\xa9alb"]:
                meta["album"] = str(audio["\xa9alb"][0])
            if "covr" in audio and audio["covr"]:
                meta["hasCover"] = True
                if want_cover:
                    cover_bytes = bytes(audio["covr"][0])
            if want_lyrics and "\xa9lyr" in audio and audio["\xa9lyr"]:
                embedded_lyrics = str(audio["\xa9lyr"][0])
        elif ext == ".flac":
            audio = FLAC(str(fpath))
            if audio.get("title"):
                meta["title"] = str(audio["title"][0])
            if audio.get("artist"):
                meta["artist"] = str(audio["artist"][0])
            if audio.get("album"):
                meta["album"] = str(audio["album"][0])
            if audio.pictures:
                meta["hasCover"] = True
                if want_cover:
                    cover_bytes = bytes(audio.pictures[0].data)
            if want_lyrics and audio.get("lyrics"):
                embedded_lyrics = str(audio["lyrics"][0])
        elif ext in (".opus", ".ogg"):
            audio = OggOpus(str(fpath)) if ext == ".opus" else OggVorbis(str(fpath))
            if audio.get("title"):
                meta["title"] = str(audio["title"][0])
            if audio.get("artist"):
                meta["artist"] = str(audio["artist"][0])
            if audio.get("album"):
                meta["album"] = str(audio["album"][0])
            mbp = audio.get("metadata_block_picture")
            if mbp:
                meta["hasCover"] = True
                if want_cover:
                    pic = Picture(base64.b64decode(mbp[0]))
                    cover_bytes = bytes(pic.data)
            if want_lyrics and audio.get("lyrics"):
                embedded_lyrics = str(audio["lyrics"][0])
    except Exception:
        pass
    return meta, cover_bytes, embedded_lyrics


def list_library_items() -> list[dict]:
    """Scan DOWNLOAD_DIR and return all playable audio & video files sorted newest first (dir-mtime cached)."""
    global _LIB_DIR_CACHE
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        dir_mtime = DOWNLOAD_DIR.stat().st_mtime_ns
        if _LIB_DIR_CACHE[0] == dir_mtime:
            return _LIB_DIR_CACHE[1]
    except OSError:
        dir_mtime = None
    files = []
    for p in DOWNLOAD_DIR.iterdir():
        if not p.is_file() or p.name.startswith("."):
            continue
        ext = p.suffix.lower()
        if ext not in MEDIA_EXTS:
            continue
        try:
            st = p.stat()
            files.append((st.st_mtime, st.st_size, p))
        except OSError:
            continue

    files.sort(key=lambda x: x[0], reverse=True)
    items = []
    for mtime, size, p in files[:200]:
        ext = p.suffix.lower()
        kind = "video" if ext in VIDEO_EXTS else "audio"
        cache_key = (p.name, int(mtime), size)
        with META_CACHE_LOCK:
            meta = LIBRARY_META_CACHE.get(cache_key)
        if meta is None:
            meta, _, _ = extract_media_meta(p, want_cover=False, want_lyrics=False)
            with META_CACHE_LOCK:
                if len(LIBRARY_META_CACHE) > 500:
                    LIBRARY_META_CACHE.clear()
                LIBRARY_META_CACHE[cache_key] = meta
        has_lrc = p.with_suffix(".lrc").is_file()
        enc_name = urllib.parse.quote(p.name, safe="")
        items.append({
            "filename": p.name,
            "title": meta["title"] or p.stem,
            "artist": meta["artist"] or ("Video" if kind == "video" else "OmniFetch"),
            "album": meta["album"],
            "ext": ext.lstrip(".").upper(),
            "kind": kind,
            "size": size,
            "sizeText": format_bytes(size),
            "mtime": int(mtime),
            "hasCover": meta["hasCover"],
            "hasLyrics": has_lrc,
            "streamUrl": f"/api/library/stream/{enc_name}",
            "downloadUrl": f"/api/library/file/{enc_name}",
            "coverUrl": f"/api/library/cover/{enc_name}" if meta["hasCover"] else "",
            "lyricsUrl": f"/api/library/lyrics/{enc_name}",
        })
    if dir_mtime is not None:
        _LIB_DIR_CACHE = (dir_mtime, items)
    return items


HTML_BYTES = HTML_PAGE.replace("__APP_VERSION__", APP_VERSION).encode("utf-8")
HTML_GZIP = gzip.compress(HTML_BYTES, compresslevel=6)


# =============================================================================
# BUILT-IN HTTP SERVER
# =============================================================================

class OmniFetchHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def serve_media_file(self, fpath: Path, is_stream: bool):
        ext_mime = {
            ".mp3": "audio/mpeg",
            ".m4a": "audio/mp4",
            ".flac": "audio/flac",
            ".wav": "audio/wav",
            ".opus": "audio/ogg",
            ".ogg": "audio/ogg",
            ".aac": "audio/aac",
            ".webm": "audio/webm",
            ".mp4": "video/mp4",
            ".m4v": "video/mp4",
            ".mov": "video/quicktime",
            ".mkv": "video/x-matroska",
        }
        ctype = ext_mime.get(fpath.suffix.lower(), "application/octet-stream") if is_stream else "application/octet-stream"
        file_size = fpath.stat().st_size
        disp = make_content_disposition("inline" if is_stream else "attachment", fpath.name)

        range_header = self.headers.get("Range") if is_stream else None
        start = 0
        end = file_size - 1
        status_code = 200

        if range_header and range_header.startswith("bytes="):
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                s_str, e_str = m.groups()
                if s_str:
                    start = int(s_str)
                if e_str:
                    end = min(int(e_str), file_size - 1)
                if start <= end < file_size:
                    status_code = 206

        length = max(0, end - start + 1)
        self.send_response(status_code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", disp)
        self.send_header("Accept-Ranges", "bytes")
        if status_code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Content-Length", str(length))
        self.end_headers()

        try:
            with open(fpath, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            accept_enc = (self.headers.get("Accept-Encoding") or "").lower()
            use_gzip = "gzip" in accept_enc
            body = HTML_GZIP if use_gzip else HTML_BYTES
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            if use_gzip:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/sw.js":
            body = SW_JS.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/health":
            port = self.server.server_address[1]
            lan_ip = get_lan_ip()
            cur_s = load_settings()
            self.send_json(200, {
                "app": "omnifetch",
                "version": APP_VERSION,
                "status": "ok",
                "deps": check_dependencies(),
                "downloadDir": str(DOWNLOAD_DIR),
                "lanUrl": f"http://{lan_ip}:{port}",
                "cookiesBrowser": cur_s.get("cookiesBrowser", ""),
                "useCookiesFile": bool(cur_s.get("useCookiesFile", False)),
                "hasCookiesFile": COOKIES_TXT_PATH.is_file(),
                "availableBrowsers": detect_installed_browsers(),
            })
            return

        if path == "/icon.svg":
            body = APP_ICON_SVG.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/manifest.json":
            manifest = {
                "name": "OmniFetch",
                "short_name": "OmniFetch",
                "description": "Download real quality video & lossless audio with cover art and lyrics",
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0b0b0f",
                "theme_color": "#0b0b0f",
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
                "share_target": {
                    "action": "/",
                    "method": "GET",
                    "params": {"title": "title", "text": "text", "url": "url"},
                },
            }
            self.send_json(200, manifest)
            return

        if path.startswith("/api/status/"):
            tid = path.split("/api/status/", 1)[1]
            with TASKS_LOCK:
                task = TASKS.get(tid)
            if not task:
                self.send_json(404, {"error": "Task not found"})
                return
            self.send_json(200, task)
            return

        if path == "/api/library":
            self.send_json(200, {"items": list_library_items()})
            return

        if path.startswith("/api/library/stream/") or path.startswith("/api/library/file/"):
            is_stream = path.startswith("/api/library/stream/")
            raw_name = path.split("/api/library/stream/" if is_stream else "/api/library/file/", 1)[1]
            fpath = resolve_library_file(raw_name)
            if not fpath:
                self.send_json(404, {"error": "File not found"})
                return
            self.serve_media_file(fpath, is_stream=is_stream)
            return

        if path.startswith("/api/library/cover/"):
            raw_name = path.split("/api/library/cover/", 1)[1]
            fpath = resolve_library_file(raw_name)
            if not fpath:
                self.send_response(404)
                self.end_headers()
                return
            _, cover_bytes, _ = extract_media_meta(fpath, want_cover=True, want_lyrics=False)
            if not cover_bytes:
                self.send_response(404)
                self.end_headers()
                return
            mime = "image/png" if cover_bytes[:8].startswith(b"\x89PNG") else "image/jpeg"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Cache-Control", "public, max-age=3600")
            self.send_header("Content-Length", str(len(cover_bytes)))
            self.end_headers()
            self.wfile.write(cover_bytes)
            return

        if path.startswith("/api/library/lyrics/"):
            raw_name = path.split("/api/library/lyrics/", 1)[1]
            fpath = resolve_library_file(raw_name)
            if not fpath:
                self.send_json(404, {"error": "File not found"})
                return
            lrc_path = fpath.with_suffix(".lrc")
            synced = ""
            plain = ""
            if lrc_path.is_file():
                try:
                    synced = lrc_path.read_text(encoding="utf-8", errors="ignore").strip()
                except Exception:
                    pass
            if not synced:
                _, _, emb = extract_media_meta(fpath, want_cover=False, want_lyrics=True)
                if emb:
                    if re.search(r"\[\d+:\d+", emb):
                        synced = emb
                    else:
                        plain = emb
            self.send_json(200, {"synced": synced, "plain": plain})
            return

        if path.startswith("/api/file/") or path.startswith("/api/stream/"):
            is_stream = path.startswith("/api/stream/")
            tid = path.split("/api/stream/" if is_stream else "/api/file/", 1)[1]
            with TASKS_LOCK:
                task = TASKS.get(tid)
            if not task or not task.get("filepath"):
                self.send_json(404, {"error": "File not ready"})
                return
            fpath = Path(task["filepath"])
            if not fpath.is_file():
                self.send_json(404, {"error": "File missing on disk"})
                return
            self.serve_media_file(fpath, is_stream=is_stream)
            return

        self.send_json(404, {"error": "Not found"})

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/api/library/"):
            raw_name = path.split("/api/library/", 1)[1]
            fpath = resolve_library_file(raw_name)
            if not fpath:
                self.send_json(404, {"error": "File not found"})
                return
            try:
                fname = fpath.name
                fpath.unlink()
                lrc = fpath.with_suffix(".lrc")
                if lrc.is_file():
                    try:
                        lrc.unlink()
                    except Exception:
                        pass
                with META_CACHE_LOCK:
                    for k in [k for k in LIBRARY_META_CACHE if k[0] == fname]:
                        LIBRARY_META_CACHE.pop(k, None)
                self.send_json(200, {"ok": True, "deleted": fname})
            except Exception as exc:
                self.send_json(500, {"error": str(exc)})
            return
        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/library/delete":
            try:
                body = self.read_json()
                raw_name = (body.get("filename") or "").strip()
                fpath = resolve_library_file(raw_name)
                if not fpath:
                    self.send_json(404, {"error": "File not found"})
                    return
                fname = fpath.name
                fpath.unlink()
                lrc = fpath.with_suffix(".lrc")
                if lrc.is_file():
                    try:
                        lrc.unlink()
                    except Exception:
                        pass
                with META_CACHE_LOCK:
                    for k in [k for k in LIBRARY_META_CACHE if k[0] == fname]:
                        LIBRARY_META_CACHE.pop(k, None)
                self.send_json(200, {"ok": True, "deleted": fname})
            except Exception as exc:
                self.send_json(500, {"error": str(exc)})
            return

        if path == "/api/search":
            try:
                body = self.read_json()
                query = (body.get("query") or "").strip()
                if not query:
                    self.send_json(400, {"error": "Please enter a song name or search query."})
                    return
                res = search_media(query)
                self.send_json(200, res)
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/cookies/auto-find":
            try:
                dl_dir = Path.home() / "Downloads"
                candidates = []
                if dl_dir.is_dir():
                    for p in dl_dir.iterdir():
                        if p.is_file() and p.suffix.lower() == ".txt" and "cookie" in p.name.lower():
                            try:
                                candidates.append((p.stat().st_mtime, p))
                            except OSError:
                                pass
                if not candidates:
                    self.send_json(404, {"error": "No *cookies*.txt file found in ~/Downloads yet."})
                    return
                candidates.sort(key=lambda x: x[0], reverse=True)
                newest = candidates[0][1]
                content = newest.read_text(encoding="utf-8", errors="ignore")
                if not content.strip() or ("youtube.com" not in content and "google.com" not in content and "# Netscape" not in content and "\t" not in content):
                    self.send_json(400, {"error": f"{newest.name} doesn't look like a Netscape cookies.txt file."})
                    return
                SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
                COOKIES_TXT_PATH.write_text(content, encoding="utf-8")
                saved = save_settings({"useCookiesFile": True})
                with META_CACHE_LOCK:
                    META_CACHE.clear()
                self.send_json(200, {
                    "ok": True,
                    "source": newest.name,
                    "useCookiesFile": True,
                    "hasCookiesFile": True,
                    "cookiesBrowser": saved["cookiesBrowser"],
                })
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/cookies/upload":
            try:
                body = self.read_json()
                content = str(body.get("content") or "")
                if not content.strip() or ("youtube.com" not in content and "google.com" not in content and "# Netscape" not in content and "\t" not in content):
                    self.send_json(400, {"error": "That does not look like a valid Netscape cookies.txt file."})
                    return
                SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
                COOKIES_TXT_PATH.write_text(content, encoding="utf-8")
                saved = save_settings({"useCookiesFile": True})
                with META_CACHE_LOCK:
                    META_CACHE.clear()
                self.send_json(200, {"ok": True, "useCookiesFile": True, "hasCookiesFile": True, "cookiesBrowser": saved["cookiesBrowser"]})
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/settings":
            try:
                body = self.read_json()
                saved = save_settings(body)
                with META_CACHE_LOCK:
                    META_CACHE.clear()
                self.send_json(200, {
                    "ok": True,
                    "cookiesBrowser": saved["cookiesBrowser"],
                    "useCookiesFile": saved["useCookiesFile"],
                    "hasCookiesFile": COOKIES_TXT_PATH.is_file(),
                    "availableBrowsers": detect_installed_browsers(),
                })
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/inspect":
            try:
                body = self.read_json()
                url = (body.get("url") or "").strip()
                if not url:
                    self.send_json(400, {"error": "Please paste a URL first."})
                    return
                cb = body.get("cookiesBrowser")
                force_single = bool(body.get("forceSingle"))
                pl_url = None if force_single else get_playlist_url(url)
                if pl_url:
                    hl_id = extract_sbp_video_id(url)
                    pl_info = inspect_playlist(pl_url, cookies_browser=cb, highlight_id=hl_id)
                    if len(pl_info.get("entries") or []) > 1:
                        self.send_json(200, pl_info)
                        return
                    if len(pl_info.get("entries") or []) == 1:
                        url = pl_info["entries"][0]["url"]
                info = inspect_url(url, cookies_browser=cb)
                self.send_json(200, info)
            except Exception as exc:
                msg = str(exc)
                payload = {"error": msg}
                if is_auth_error(msg):
                    payload["needsCookies"] = True
                    payload["availableBrowsers"] = detect_installed_browsers()
                    payload["cookiesBrowser"] = load_settings().get("cookiesBrowser", "")
                self.send_json(400, payload)
            return

        if path == "/api/download":
            try:
                body = self.read_json()
                url = (body.get("url") or "").strip()
                if not url:
                    self.send_json(400, {"error": "Missing URL"})
                    return
                tid = uuid.uuid4().hex[:10]
                with TASKS_LOCK:
                    TASKS[tid] = {
                        "status": "running",
                        "progress": 2,
                        "stage": "Queued...",
                        "filename": "",
                        "filepath": "",
                    }
                worker = threading.Thread(target=run_download_worker, args=(tid, body), daemon=True)
                worker.start()
                self.send_json(200, {"taskId": tid})
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
            return

        if path == "/api/install-app":
            try:
                res = install_desktop_app()
                self.send_json(200, res)
            except Exception as exc:
                self.send_json(500, {"error": str(exc)})
            return

        if path == "/api/open-folder":
            try:
                body = self.read_json()
                tid = (body.get("taskId") or "").strip()
                target = None
                if tid:
                    with TASKS_LOCK:
                        task = TASKS.get(tid)
                    if task and task.get("filepath"):
                        candidate = Path(task["filepath"])
                        if candidate.is_file():
                            target = candidate
                launched = open_in_file_manager(target)
                self.send_json(200, {"ok": True, "launcher": launched})
            except Exception as exc:
                self.send_json(500, {"error": str(exc)})
            return

        if path.startswith("/api/cancel/"):
            tid = path.split("/api/cancel/", 1)[1].strip()
            ok = cancel_task(tid)
            self.send_json(200 if ok else 404, {"ok": ok, "taskId": tid})
            return

        if path == "/api/shutdown":
            self.send_json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self.send_json(404, {"error": "Not found"})


def start_server(bind_host: str = "0.0.0.0", no_browser: bool = False):
    """Start OmniFetch server (accessible locally and over Wi-Fi for phones)."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{DEFAULT_PORT}/api/health", timeout=0.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("app") == "omnifetch":
                if data.get("version") == APP_VERSION:
                    if not no_browser:
                        open_app_window(f"http://127.0.0.1:{DEFAULT_PORT}")
                    return
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{DEFAULT_PORT}/api/shutdown",
                        data=b"{}",
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=0.5)
                    time.sleep(0.35)
                except Exception:
                    pass
    except Exception:
        pass

    server = None
    port = DEFAULT_PORT
    for candidate in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        try:
            server = ThreadingHTTPServer((bind_host, candidate), OmniFetchHandler)
            port = candidate
            break
        except OSError:
            continue

    if server is None:
        raise RuntimeError("Could not bind to a local port.")

    # Pre-load yt_dlp silently in background so startup window opens instantly
    if HAS_YTDLP_LIB:
        threading.Thread(target=get_ytdlp_lib, daemon=True).start()

    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{get_lan_ip()}:{port}"
    deps = check_dependencies()
    print("\n==================================================")
    print(f"  OmniFetch v{APP_VERSION} ({SYSTEM_OS})")
    print(f"  Desktop App URL:     {local_url}")
    print(f"  Android / iOS URL:   {lan_url}")
    print(f"  Downloads saved to:  {DOWNLOAD_DIR}")
    if not deps["yt_dlp"] or not deps["ffmpeg"]:
        print("  [!] Missing yt-dlp or ffmpeg on this machine.")
    print("  Press Ctrl+C to stop.")
    print("==================================================\n")

    if not no_browser:
        threading.Timer(0.15, lambda: open_app_window(local_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped OmniFetch.")
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OmniFetch — Cross-Platform Media Downloader")
    parser.add_argument("--install-app", action="store_true", help="Install OmniFetch into OS Applications / Desktop")
    parser.add_argument("--local-only", action="store_true", help="Bind only to 127.0.0.1 instead of 0.0.0.0")
    parser.add_argument("--no-browser", action="store_true", help="Run server without opening a window")
    args = parser.parse_args()

    if args.install_app:
        info = install_desktop_app()
        print(info.get("message", "Installed!"))
        sys.exit(0)

    start_server(bind_host="127.0.0.1" if args.local_only else "0.0.0.0", no_browser=args.no_browser)
