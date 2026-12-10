#!/usr/bin/env python3
import argparse
import base64
import json
import os
import re
import shutil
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

# Optional mutagen imports (pre-installed on Kali via python3-mutagen)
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

# =============================================================================
# CONFIGURATION & STATE
# =============================================================================

APP_VERSION = "2.3"
HOST = "127.0.0.1"
DEFAULT_PORT = int(os.environ.get("PORT", "8080"))
DOWNLOAD_DIR = Path.home() / "Downloads" / "OmniFetch"
TMP_ROOT = DOWNLOAD_DIR / ".tmp"
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
TMP_ROOT.mkdir(parents=True, exist_ok=True)

# In-memory job store protected by a lock for thread-safe status polling
TASKS = {}
TASKS_LOCK = threading.Lock()


def check_dependencies():
    """Verify yt-dlp, ffmpeg, and mutagen are available."""
    return {
        "yt_dlp": shutil.which("yt-dlp") is not None,
        "ffmpeg": shutil.which("ffmpeg") is not None,
        "mutagen": HAS_MUTAGEN,
    }


def parse_clean_metadata(info: dict) -> dict:
    """
    Extract clean Title, Artist, Album, and Year from yt-dlp metadata.
    Splits common 'Artist - Song Title (Official Video)' patterns when needed.
    """
    raw_title = (info.get("track") or info.get("title") or "Untitled").strip()
    artist = (info.get("artist") or info.get("creator") or info.get("uploader") or "").strip()
    album = (info.get("album") or "").strip()

    # Clean YouTube "- Topic" suffix from auto-generated music channels
    artist = re.sub(r"\s*-\s*Topic$", "", artist, flags=re.IGNORECASE).strip()

    # If YouTube didn't supply a dedicated track tag, try splitting "Artist - Track"
    title = raw_title
    if not info.get("track") and " - " in raw_title:
        parts = raw_title.split(" - ", 1)
        if len(parts[0]) <= 60 and len(parts[1]) >= 2:
            artist = parts[0].strip()
            title = parts[1].strip()

    # Strip noisy tags like "(Official Music Video)" or "[Lyrics]" for cleaner tagging/lyrics lookup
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
    """
    Fetch real plain & synced (.lrc) lyrics from the free open LRCLIB API.
    Returns (plain_lyrics, synced_lyrics). Never raises on network/not-found errors.
    """
    if not title:
        return "", ""

    headers = {"User-Agent": "OmniFetch/1.0 (Local Linux Media Tool)"}

    # 1. Exact match attempt
    try:
        params = {"track_name": title}
        if artist and artist != "Unknown Artist":
            params["artist_name"] = artist
        if duration_sec and duration_sec > 0:
            params["duration"] = str(int(duration_sec))
        url = "https://lrclib.net/api/get?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            plain = (data.get("plainLyrics") or "").strip()
            synced = (data.get("syncedLyrics") or "").strip()
            if plain or synced:
                return plain or re.sub(r"\[\d+:\d+(?:\.\d+)?\]\s*", "", synced), synced
    except Exception:
        pass

    # 2. Fuzzy search fallback
    try:
        q = f"{artist} {title}".strip() if artist and artist != "Unknown Artist" else title
        url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": q})
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=8) as resp:
            items = json.loads(resp.read().decode("utf-8"))
            if isinstance(items, list) and items:
                # Prefer item with closest duration & synced lyrics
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
    """
    Download thumbnail and center-crop it into a clean 600x600 square JPEG
    using FFmpeg so music players show proper album art without black bars.
    """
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
            res = subprocess.run(cmd, capture_output=True, timeout=15)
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
    """
    Embed Title, Artist, Album, Year, Square Cover Art, and Lyrics directly into
    MP3, M4A, FLAC, Opus, or OGG files using mutagen. Optionally saves a .lrc file.
    """
    result = {"tagged": False, "hasCover": False, "hasLyrics": False, "lrcSaved": False}
    ext = filepath.suffix.lower()
    title = (meta.get("title") or "").strip()
    artist = (meta.get("artist") or "").strip()
    album = (meta.get("album") or "").strip()
    year = (meta.get("year") or "").strip()
    lyrics_to_embed = synced_lyrics or plain_lyrics

    # Save sidecar .lrc file for synced karaoke lyrics in Linux/Android players
    if save_lrc and synced_lyrics:
        try:
            lrc_path = filepath.with_suffix(".lrc")
            lrc_path.write_text(synced_lyrics, encoding="utf-8")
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
# DESKTOP APP INSTALLER & STANDALONE WINDOW LAUNCHER (KALI / LINUX)
# =============================================================================

APP_ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="28" fill="#121216"/>
  <rect x="6" y="6" width="116" height="116" rx="22" fill="none" stroke="#2c2c38" stroke-width="4"/>
  <path d="M64 30v48m0 0l-20-20m20 20l20-20M34 92h60" fill="none" stroke="#34d399" stroke-width="10" stroke-linecap="round" stroke-linejoin="round"/>
</svg>"""


def install_kali_desktop_app() -> dict:
    """
    Installs OmniFetch as a real standalone Linux desktop application:
    - Copies this script to ~/.local/bin/omnifetch (executable)
    - Writes an SVG app icon to ~/.local/share/icons/omnifetch.svg
    - Writes ~/.local/share/applications/omnifetch.desktop so it appears in Kali's App Menu
    """
    src_script = Path(__file__).resolve()
    local_bin = Path.home() / ".local" / "bin"
    apps_dir = Path.home() / ".local" / "share" / "applications"
    icons_dir = Path.home() / ".local" / "share" / "icons"

    local_bin.mkdir(parents=True, exist_ok=True)
    apps_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)

    dest_bin = local_bin / "omnifetch"
    icon_path = icons_dir / "omnifetch.svg"
    desktop_path = apps_dir / "omnifetch.desktop"

    if src_script != dest_bin:
        raw_code = src_script.read_text(encoding="utf-8-sig").replace("\r\n", "\n").lstrip("\n")
        if not raw_code.startswith("#!"):
            raw_code = "#!/usr/bin/env python3\n" + raw_code
        dest_bin.write_text(raw_code, encoding="utf-8")
    dest_bin.chmod(0o755)
    icon_path.write_text(APP_ICON_SVG, encoding="utf-8")

    desktop_entry = (
        "[Desktop Entry]\n"
        "Version=1.0\n"
        "Type=Application\n"
        "Name=OmniFetch\n"
        "Comment=Universal Media Downloader with Cover Art & Lyrics\n"
        f"Exec=python3 {dest_bin}\n"
        f"Icon={icon_path}\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Audio;Video;Network;\n"
        "StartupWMClass=omnifetch\n"
    )
    desktop_path.write_text(desktop_entry, encoding="utf-8")
    desktop_path.chmod(0o755)

    # Refresh desktop database if available
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps_dir)], capture_output=True)

    return {
        "ok": True,
        "binPath": str(dest_bin),
        "desktopPath": str(desktop_path),
    }


def open_app_window(url: str):
    """
    Launch OmniFetch as a clean standalone desktop app window (no address bar or tabs)
    using Chromium/Chrome/Brave --app mode, falling back to default browser.
    """
    for browser in ("chromium", "chromium-browser", "google-chrome", "brave-browser", "microsoft-edge"):
        exe = shutil.which(browser)
        if exe:
            try:
                subprocess.Popen(
                    [exe, f"--app={url}", "--window-size=740,860", "--class=omnifetch"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                return
            except Exception:
                pass
    if shutil.which("xdg-open"):
        subprocess.Popen(
            ["xdg-open", url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    else:
        webbrowser.open(url)


def get_lan_ip() -> str:
    """Return this machine's local Wi-Fi IP address for --lan mode."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def format_bytes(num_bytes):
    """Format byte count into human-readable MB/GB string."""
    if not num_bytes or num_bytes <= 0:
        return ""
    mb = num_bytes / (1024 * 1024)
    if mb >= 1024:
        return f"{mb / 1024:.2f} GB"
    if mb < 1:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{mb:.1f} MB"


def format_duration(seconds):
    """Format duration in seconds into MM:SS or H:MM:SS."""
    if not seconds:
        return "00:00"
    sec = int(seconds)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h > 0 else f"{m:02d}:{s:02d}"


def safe_move_to_downloads(src_path: Path) -> Path:
    """Move completed download from temp staging directory into ~/Downloads/OmniFetch."""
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
    """
    Build an RFC 5987 Content-Disposition header safe for Unicode filenames
    (fixes Python http.server latin-1 UnicodeEncodeError on characters like '：' or 'ç').
    """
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
    """
    Open ~/Downloads/OmniFetch directly in the user's Linux file manager
    (preferring Dolphin/Thunar/Nautilus over flaky xdg-open defaults),
    selecting the exact downloaded file when supported.
    """
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    is_file = target_path is not None and target_path.is_file()
    folder_path = target_path.parent if is_file else DOWNLOAD_DIR
    env = os.environ.copy()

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
            subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return name
        except Exception as exc:
            last_err = exc

    raise RuntimeError(f"Could not launch file manager ({last_err or 'none found'})")


# =============================================================================
# YT-DLP REAL STREAM INSPECTOR & DOWNLOAD WORKER
# =============================================================================

def inspect_url(url: str) -> dict:
    """
    Runs yt-dlp --dump-single-json to fetch REAL metadata and formats
    actually hosted on the given URL (no guessed resolutions or fake specs).
    """
    deps = check_dependencies()
    if not deps["yt_dlp"]:
        raise RuntimeError("yt-dlp is not installed. Run: sudo apt install -y yt-dlp ffmpeg")

    cmd = [
        "yt-dlp",
        "--dump-single-json",
        "--no-playlist",
        "--no-warnings",
        url,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "Could not read link").strip().splitlines()
        raise RuntimeError(err_msg[-1] if err_msg else "yt-dlp failed to analyze URL")

    info = json.loads(proc.stdout)
    formats = info.get("formats") or []

    # Collect unique real video heights available on this source
    video_by_height = {}
    best_audio = None
    native_m4a = None

    for f in formats:
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        ext = (f.get("ext") or "m4a").lower()
        height = f.get("height")
        abr = f.get("abr") or f.get("tbr") or 0
        size = f.get("filesize") or f.get("filesize_approx") or 0
        fmt_id = str(f.get("format_id") or "")

        # Track highest-quality native audio stream (storing exact format_id)
        if vcodec == "none" and acodec != "none":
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

            # Also track best native M4A audio-only stream for zero-reencode M4A downloads
            if ext == "m4a" and (native_m4a is None or candidate["abr"] > native_m4a["abr"]):
                native_m4a = candidate

        # Track best stream per video resolution height
        if vcodec != "none" and height and height >= 144:
            fps = f.get("fps") or 30
            existing = video_by_height.get(height)
            if existing is None or (f.get("tbr") or 0) > (existing.get("tbr") or 0):
                video_by_height[height] = {
                    "height": int(height),
                    "fps": int(round(fps)) if fps else 30,
                    "vcodec": vcodec.split(".")[0],
                    "tbr": f.get("tbr") or 0,
                    "size": size,
                }

    # Fallback if source only provides muxed streams (e.g., direct MP4/MP3 links)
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
        est_total = (v["size"] + audio_size) if v["size"] else 0
        resolutions.append({
            "height": h,
            "label": label,
            "detail": f"{h}p" + (f" {v['fps']}fps" if v["fps"] > 35 else ""),
            "codec": v["vcodec"],
            "sizeText": format_bytes(est_total),
        })

    return {
        "url": url,
        "title": info.get("title") or "Untitled Media",
        "uploader": info.get("uploader") or info.get("channel") or "Unknown",
        "duration": format_duration(info.get("duration")),
        "durationSec": int(info.get("duration") or 0),
        "thumbnail": info.get("thumbnail") or "",
        "extractor": info.get("extractor_key") or "Web",
        "meta": parse_clean_metadata(info),
        "resolutions": resolutions,
        "nativeAudio": {
            "formatId": best_audio["formatId"],
            "codec": best_audio["codec"],
            "ext": best_audio["ext"],
            "abr": best_audio["abr"],
            "lossless": best_audio["lossless"],
            "sizeText": format_bytes(best_audio["size"]),
        },
        "nativeM4a": {
            "formatId": native_m4a["formatId"],
            "abr": native_m4a["abr"],
        } if native_m4a else None,
    }


def update_task(task_id: str, **kwargs):
    with TASKS_LOCK:
        if task_id in TASKS:
            TASKS[task_id].update(kwargs)


def run_download_worker(task_id: str, payload: dict):
    """
    Executes yt-dlp in a background thread inside an isolated temp folder,
    streams live progress percentages, embeds square cover art + tags + lyrics,
    and moves the finished file to ~/Downloads/OmniFetch.
    """
    job_tmp_dir = TMP_ROOT / task_id
    job_tmp_dir.mkdir(parents=True, exist_ok=True)

    url = payload.get("url", "").strip()
    mode = payload.get("mode", "audio")  # "video" | "audio"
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

    out_template = str(job_tmp_dir / "%(title).120B.%(ext)s")
    cmd = ["yt-dlp", "--newline", "--no-playlist", "--no-warnings", "-o", out_template]

    if mode == "video":
        if height:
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
            # Download the exact stream ID shown in the UI (guarantees matching extension)
            if audio_format_id and safe_id_re.match(audio_format_id):
                cmd += ["-f", audio_format_id]
            else:
                cmd += ["-f", "bestaudio/best"]
        elif audio_format == "m4a" and native_m4a_id and safe_id_re.match(native_m4a_id):
            # Source already hosts native M4A audio—grab it directly with zero re-encoding
            cmd += ["-f", native_m4a_id]
        else:
            cmd += ["-f", "bestaudio/best", "-x", "--audio-format", audio_format]
            if audio_format == "mp3":
                cmd += ["--audio-quality", "0"]
            cmd += ["--add-metadata"]

    cmd.append(url)

    update_task(task_id, status="running", progress=5, stage="Starting yt-dlp...")

    progress_re = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
    speed_re = re.compile(r"at\s+([^\s]+/s)")
    eta_re = re.compile(r"ETA\s+([0-9:]+)")

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        last_lines = []
        for raw_line in proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            last_lines.append(line)
            if len(last_lines) > 10:
                last_lines.pop(0)

            m_pct = progress_re.search(line)
            if m_pct:
                pct = min(92, int(float(m_pct.group(1)) * 0.92))
                m_spd = speed_re.search(line)
                m_eta = eta_re.search(line)
                stage = "Downloading"
                if m_spd:
                    stage += f" • {m_spd.group(1)}"
                if m_eta:
                    stage += f" • ETA {m_eta.group(1)}"
                update_task(task_id, progress=pct, stage=stage)
            elif "[Merger]" in line or "[ExtractAudio]" in line or "[Metadata]" in line:
                update_task(task_id, progress=95, stage="FFmpeg finishing file...")

        ret = proc.wait()
        if ret != 0:
            err = last_lines[-1] if last_lines else f"yt-dlp exited with code {ret}"
            raise RuntimeError(err)

        # Find the resulting media file inside the isolated temp directory
        produced = [
            p for p in job_tmp_dir.iterdir()
            if p.is_file() and not p.name.endswith((".part", ".ytdl", ".temp"))
        ]
        if not produced:
            raise RuntimeError("Download finished but no output file was found.")

        # Pick the largest produced file (in case thumbnail/info file exists)
        produced.sort(key=lambda p: p.stat().st_size, reverse=True)
        staged_file = produced[0]

        # Embed rich tags, square cover art, and real lyrics for audio files
        extras_badges = []
        if mode == "audio" and embed_tags:
            update_task(task_id, progress=96, stage="Fetching cover art & lyrics...")
            cover_bytes = fetch_square_cover_art(thumbnail_url, job_tmp_dir)
            plain_lyr, synced_lyr = ("", "")
            if embed_lyrics:
                plain_lyr, synced_lyr = fetch_lyrics(
                    meta.get("title", ""),
                    meta.get("artist", ""),
                    duration_sec,
                )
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
        # Also move generated .lrc sidecar file right next to the final audio file
        staged_lrc = staged_file.with_suffix(".lrc")
        if staged_lrc.is_file():
            try:
                shutil.move(str(staged_lrc), str(final_path.with_suffix(".lrc")))
                extras_badges.append(".lrc")
            except Exception:
                pass

        size_text = format_bytes(final_path.stat().st_size)
        extra_str = f" • {' + '.join(extras_badges)}" if extras_badges else ""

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
        update_task(task_id, status="error", progress=0, stage=str(exc))
    finally:
        # Clean up temporary staging folder
        shutil.rmtree(job_tmp_dir, ignore_errors=True)


# =============================================================================
# MINIMALIST BUILT-IN WEB INTERFACE (WORKS 100% OFFLINE)
# =============================================================================

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="theme-color" content="#0b0b0f" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <title>OmniFetch</title>
  <style>
    :root {
      --bg: #0b0b0f;
      --card: #13131a;
      --card-2: #191923;
      --card-hover: #21212e;
      --border: rgba(255, 255, 255, 0.08);
      --border-hi: rgba(255, 255, 255, 0.17);
      --text: #f5f5f7;
      --text-2: #a4a4b8;
      --muted: #6e6e85;
      --accent: #10b981;
      --accent-2: #34d399;
      --accent-soft: rgba(16, 185, 129, 0.14);
      --accent-border: rgba(16, 185, 129, 0.42);
      --amber: #f59e0b;
      --amber-soft: rgba(245, 158, 11, 0.12);
      --red: #f43f5e;
      --red-soft: rgba(244, 63, 94, 0.13);
      --shadow: 0 24px 60px -24px rgba(0, 0, 0, 0.85);
    }

    * { box-sizing: border-box; margin: 0; padding: 0; }

    html, body {
      min-height: 100vh;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Inter", "Segoe UI", Roboto, sans-serif;
      -webkit-font-smoothing: antialiased;
      line-height: 1.45;
    }

    body {
      background-image:
        radial-gradient(ellipse 80% 40% at 50% -10%, rgba(16, 185, 129, 0.15), transparent 70%),
        radial-gradient(ellipse 45% 30% at 90% 10%, rgba(99, 102, 241, 0.08), transparent 65%);
      padding: 24px 18px 56px;
    }

    .app {
      max-width: 660px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }

    /* ---------- Top App Bar ---------- */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 2px 2px 6px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }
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
    .brand-title {
      font-size: 17px;
      font-weight: 750;
      letter-spacing: -0.03em;
    }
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

    .top-actions {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .chip-btn {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      height: 34px;
      padding: 0 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--text-2);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.15s ease;
    }
    .chip-btn:hover {
      background: var(--card-2);
      border-color: var(--border-hi);
      color: var(--text);
    }
    .chip-btn.ok {
      color: var(--accent-2);
      border-color: var(--accent-border);
      background: var(--accent-soft);
    }
    .chip-btn:disabled { opacity: 0.55; cursor: default; }

    /* ---------- Search Bar ---------- */
    .search-bar {
      display: flex;
      align-items: center;
      gap: 6px;
      padding: 7px 7px 7px 14px;
      border-radius: 16px;
      background: var(--card);
      border: 1px solid var(--border-hi);
      box-shadow: var(--shadow);
      transition: border-color 0.18s ease, box-shadow 0.18s ease;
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
      padding: 0 11px;
      border-radius: 10px;
      border: none;
      background: transparent;
      color: var(--text-2);
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: background 0.15s, color 0.15s;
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
      transition: transform 0.12s ease, filter 0.15s ease, box-shadow 0.15s ease;
      white-space: nowrap;
    }
    .btn-primary:hover { filter: brightness(1.08); box-shadow: 0 8px 24px -8px rgba(16, 185, 129, 0.7); }
    .btn-primary:active { transform: scale(0.985); }
    .btn-primary:disabled { opacity: 0.45; cursor: not-allowed; filter: none; box-shadow: none; }

    .btn-download {
      width: 100%;
      height: 48px;
      border-radius: 13px;
      font-size: 14.5px;
      font-weight: 750;
    }

    /* ---------- Empty Welcome ---------- */
    .welcome {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 36px 24px;
      text-align: center;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 12px;
    }
    .welcome h2 {
      font-size: 17px;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .welcome p {
      font-size: 13px;
      color: var(--text-2);
      max-width: 440px;
    }
    .site-pills {
      display: flex;
      flex-wrap: wrap;
      justify-content: center;
      gap: 7px;
      margin-top: 4px;
    }
    .site-pill {
      font-size: 11.5px;
      font-weight: 500;
      color: var(--text-2);
      padding: 4px 10px;
      border-radius: 999px;
      background: var(--card-2);
      border: 1px solid var(--border);
    }

    /* ---------- Notices ---------- */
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

    /* ---------- Main Card ---------- */
    .card {
      position: relative;
      overflow: hidden;
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 20px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      box-shadow: var(--shadow);
      animation: fadeUp 0.2s ease;
    }
    @keyframes fadeUp {
      from { opacity: 0; transform: translateY(6px); }
      to { opacity: 1; transform: translateY(0); }
    }
    .hero-glow {
      position: absolute;
      inset: -35px -35px auto -35px;
      height: 170px;
      background-size: cover;
      background-position: center;
      filter: blur(55px) saturate(1.5);
      opacity: 0.22;
      pointer-events: none;
      z-index: 0;
    }
    .card > *:not(.hero-glow) { position: relative; z-index: 1; }

    /* ---------- Media Preview ---------- */
    .media-head {
      display: flex;
      gap: 14px;
      align-items: center;
    }
    .thumb-wrap {
      position: relative;
      width: 120px;
      height: 70px;
      border-radius: 12px;
      overflow: hidden;
      flex-shrink: 0;
      background: #0a0a0e;
      border: 1px solid rgba(255, 255, 255, 0.14);
      box-shadow: 0 10px 24px rgba(0, 0, 0, 0.5);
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
    .media-sub {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 12.5px;
      color: var(--text-2);
    }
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
    .badge.lossless {
      color: var(--accent-2);
      border-color: var(--accent-border);
      background: var(--accent-soft);
    }

    /* ---------- Segmented Mode Tabs ---------- */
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
    .seg button:hover { color: var(--text-2); }
    .seg button.active {
      background: var(--card-2);
      border-color: var(--border-hi);
      color: var(--text);
      box-shadow: 0 3px 12px rgba(0, 0, 0, 0.4);
    }

    /* ---------- Option Tiles ---------- */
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
    .opt-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(112px, 1fr));
      gap: 8px;
    }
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
    .opt:hover {
      background: var(--card-hover);
      border-color: var(--border-hi);
    }
    .opt.active {
      background: var(--accent-soft);
      border-color: var(--accent-border);
      box-shadow: inset 0 0 0 1px rgba(16, 185, 129, 0.2);
    }
    .opt-title { font-size: 13px; font-weight: 700; }
    .opt.active .opt-title { color: #ecfdf5; }
    .opt-sub {
      font-size: 11px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, monospace;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .opt.active .opt-sub { color: var(--accent-2); }

    /* ---------- Extras (Cover / Tags / Lyrics) ---------- */
    .extras-box {
      border-radius: 13px;
      border: 1px solid var(--border);
      background: #0e0e14;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .extras-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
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
      transition: all 0.14s ease;
    }
    .pill-toggle input { display: none; }
    .pill-toggle .dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: var(--muted);
    }
    .pill-toggle.on {
      border-color: var(--accent-border);
      background: var(--accent-soft);
      color: #d1fae5;
    }
    .pill-toggle.on .dot {
      background: var(--accent-2);
      box-shadow: 0 0 8px var(--accent);
    }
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

    /* ---------- Downloads Queue ---------- */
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
    .job-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }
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
    .job-btn:hover { background: var(--card-hover); }
    .job-btn.accent {
      color: var(--accent-2);
      background: var(--accent-soft);
      border-color: var(--accent-border);
    }
    .job-stage {
      font-size: 11.5px;
      color: var(--text-2);
      font-family: ui-monospace, SFMono-Regular, monospace;
    }
    .bar {
      height: 5px;
      width: 100%;
      background: rgba(255, 255, 255, 0.07);
      border-radius: 99px;
      overflow: hidden;
    }
    .bar-fill {
      height: 100%;
      border-radius: 99px;
      background: linear-gradient(90deg, var(--accent), var(--accent-2));
      transition: width 0.25s ease;
    }
    .bar-fill.err { background: var(--red); }

    audio.mini-player {
      width: 100%;
      height: 36px;
      margin-top: 2px;
      border-radius: 8px;
      color-scheme: dark;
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

    .hidden { display: none !important; }

    @media (max-width: 540px) {
      .media-head { flex-direction: column; align-items: flex-start; }
      .thumb-wrap { width: 100%; height: 175px; }
      .meta-grid { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <div class="app">

    <!-- TOP BAR -->
    <header class="topbar">
      <div class="brand">
        <div class="logo-box">
          <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <path d="M12 3v12m0 0l-5-5m5 5l5-5M5 20h14"/>
          </svg>
        </div>
        <span class="brand-title">OmniFetch</span>
        <span class="ver-pill">v2.3</span>
      </div>

      <div class="top-actions">
        <button id="btn-open-folder" type="button" class="chip-btn" title="Open Downloads Folder">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>
          </svg>
          <span>Downloads</span>
        </button>
        <button id="btn-install-app" type="button" class="chip-btn" title="Pin to Kali Applications Menu">
          <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="4" width="18" height="14" rx="2"/><path d="M8 21h8M12 18v3"/>
          </svg>
          <span>Install App</span>
        </button>
      </div>
    </header>

    <div id="install-toast" class="notice ok hidden"></div>
    <div id="dep-warning" class="notice err hidden"></div>

    <!-- URL BAR -->
    <form id="inspect-form">
      <div class="search-bar">
        <span class="search-icon">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/>
            <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>
          </svg>
        </span>
        <input id="url-input" class="search-input" type="text" placeholder="Paste any YouTube, SoundCloud, Bandcamp or video link..." autocomplete="off" spellcheck="false" />
        <button id="btn-clear" type="button" class="ghost-btn hidden" title="Clear">&times;</button>
        <button id="btn-paste" type="button" class="ghost-btn" title="Paste link">Paste</button>
        <button id="btn-inspect" type="submit" class="btn-primary">
          <span id="btn-inspect-label">Fetch</span>
        </button>
      </div>
      <div id="inspect-error" class="notice err hidden" style="margin-top:10px;"></div>
    </form>

    <!-- WELCOME EMPTY STATE -->
    <section id="empty-hint" class="welcome">
      <h2>Download real quality — zero fake bloat</h2>
      <p>Paste a link above to see every real resolution &amp; audio stream available, with automatic square cover art, artist tags, and synced lyrics.</p>
      <div class="site-pills">
        <span class="site-pill">YouTube</span>
        <span class="site-pill">YouTube Music</span>
        <span class="site-pill">SoundCloud</span>
        <span class="site-pill">Bandcamp</span>
        <span class="site-pill">Instagram</span>
        <span class="site-pill">1,000+ sites</span>
      </div>
    </section>

    <!-- MEDIA CARD -->
    <section id="media-card" class="card hidden">
      <div id="hero-glow" class="hero-glow"></div>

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

      <!-- AUDIO / VIDEO TABS -->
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

      <!-- AUDIO PANEL -->
      <div id="panel-audio" style="display:flex;flex-direction:column;gap:12px;">
        <div class="section-label">
          <span>Audio Format</span>
          <span style="text-transform:none;font-weight:500;">Original = best real quality</span>
        </div>
        <div id="audio-grid" class="opt-grid"></div>
        <div id="audio-honesty" class="notice"></div>
      </div>

      <!-- VIDEO PANEL -->
      <div id="panel-video" class="hidden" style="display:flex;flex-direction:column;gap:12px;">
        <div class="section-label"><span>Available Resolutions</span></div>
        <div id="video-grid" class="opt-grid"></div>
        <div class="section-label" style="margin-top:2px;"><span>File Format</span></div>
        <div id="container-grid" class="opt-grid cols-3"></div>
      </div>

      <!-- COVER ART, TAGS & LYRICS -->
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
          <div class="field">
            <label for="tag-title">Title</label>
            <input id="tag-title" type="text" placeholder="Song title" />
          </div>
          <div class="field">
            <label for="tag-artist">Artist</label>
            <input id="tag-artist" type="text" placeholder="Artist" />
          </div>
          <div class="field">
            <label for="tag-album">Album</label>
            <input id="tag-album" type="text" placeholder="Optional" />
          </div>
          <div class="field">
            <label for="tag-year">Year</label>
            <input id="tag-year" type="text" placeholder="2026" />
          </div>
        </div>
      </div>

      <!-- DOWNLOAD BUTTON -->
      <button id="btn-download" type="button" class="btn-primary btn-download">
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
          <path d="M12 3v12m0 0l-5-5m5 5l5-5M5 20h14"/>
        </svg>
        <span id="btn-download-label">Download</span>
      </button>
    </section>

    <!-- DOWNLOADS QUEUE -->
    <section id="jobs-card" class="card hidden">
      <div class="section-label">
        <span>Downloads</span>
        <span id="jobs-folder-sub" style="text-transform:none;font-family:ui-monospace,monospace;">~/Downloads/OmniFetch</span>
      </div>
      <div id="jobs-list" class="jobs-list"></div>
    </section>

  </div>

  <script>
    const state = {
      media: null,
      mode: 'audio',
      audioFormat: 'original',
      videoHeight: null,
      videoContainer: 'mp4',
      jobs: [],
    };

    const AUDIO_OPTIONS = [
      { id: 'original', title: 'Original', sub: 'Untouched' },
      { id: 'mp3', title: 'MP3', sub: 'VBR 320k' },
      { id: 'm4a', title: 'M4A', sub: 'AAC' },
      { id: 'flac', title: 'FLAC', sub: 'Lossless' },
      { id: 'wav', title: 'WAV', sub: 'PCM' },
    ];

    const CONTAINERS = ['mp4', 'mkv', 'webm'];

    async function checkHealth() {
      try {
        const res = await fetch('/api/health');
        const data = await res.json();
        const shortPath = data.downloadDir.replace(/^\/home\/[^/]+/, '~');
        document.getElementById('jobs-folder-sub').textContent = shortPath;
        document.getElementById('btn-open-folder').title = `Open ${data.downloadDir}`;
        if (!data.deps.yt_dlp || !data.deps.ffmpeg) {
          const warn = document.getElementById('dep-warning');
          warn.classList.remove('hidden');
          warn.innerHTML = '<span><strong>Missing tools:</strong> Run <code>sudo apt update &amp;&amp; sudo apt install -y yt-dlp ffmpeg</code> in terminal, then reopen.</span>';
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
      grid.innerHTML = AUDIO_OPTIONS.map(o => {
        let sub = o.sub;
        if (o.id === 'original') {
          sub = `${native.ext.toUpperCase()} ${native.abr ? native.abr + 'k' : 'native'}`;
        } else if (o.id === 'm4a' && nativeM4a) {
          sub = `Native ${nativeM4a.abr ? nativeM4a.abr + 'k' : 'M4A'}`;
        }
        return `<button type="button" data-af="${o.id}" class="opt ${state.audioFormat === o.id ? 'active' : ''}">
          <span class="opt-title">${o.title}</span>
          <span class="opt-sub">${sub}</span>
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
            <span class="opt-sub">${r.detail}${r.sizeText ? ' · ' + r.sizeText : ''}</span>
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
        lbl.textContent = `Download Audio · ${formatLbl}`;
        btn.disabled = false;
      } else {
        const hasVid = (state.media.resolutions || []).length > 0;
        btn.disabled = !hasVid;
        lbl.textContent = hasVid
          ? `Download Video · ${state.videoHeight}p ${state.videoContainer.toUpperCase()}`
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
      setMode('audio');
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

    function renderJobs() {
      const card = document.getElementById('jobs-card');
      const list = document.getElementById('jobs-list');
      if (state.jobs.length === 0) {
        card.classList.add('hidden');
        return;
      }
      card.classList.remove('hidden');
      list.innerHTML = state.jobs.map(j => {
        const displayName = escapeHtml(j.filename || j.title);
        const dlName = escapeHtml(j.filename || 'download');
        const safeStage = escapeHtml(j.stage);
        return `
        <div class="job">
          <div class="job-top">
            <span class="job-name">${displayName}</span>
            <div class="job-actions">
              ${j.status === 'done'
                ? `<button type="button" class="job-btn accent" onclick="openFolder('${j.id}')">Open Folder</button><a class="job-btn" href="/api/file/${j.id}" download="${dlName}">Save Copy</a>`
                : `<span class="job-pct">${j.progress}%</span>`}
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

    async function pollJob(job) {
      const timer = setInterval(async () => {
        try {
          const res = await fetch(`/api/status/${job.id}`);
          const data = await res.json();
          job.status = data.status;
          job.progress = data.progress || 0;
          job.stage = data.stage || '';
          if (data.filename) job.filename = data.filename;
          renderJobs();
          if (data.status === 'done' || data.status === 'error') {
            clearInterval(timer);
          }
        } catch {
          clearInterval(timer);
        }
      }, 650);
    }

    function syncTogglePills() {
      document.getElementById('pill-tags').classList.toggle('on', document.getElementById('chk-tags').checked);
      document.getElementById('pill-lyrics').classList.toggle('on', document.getElementById('chk-lyrics').checked);
      document.getElementById('pill-lrc').classList.toggle('on', document.getElementById('chk-lrc').checked);
    }
    ['chk-tags', 'chk-lyrics', 'chk-lrc'].forEach(id => {
      document.getElementById(id).addEventListener('change', syncTogglePills);
    });

    document.getElementById('btn-toggle-tags').addEventListener('click', () => {
      const grid = document.getElementById('meta-grid');
      const hidden = grid.classList.toggle('hidden');
      document.getElementById('btn-toggle-tags').textContent = hidden ? 'Edit tags' : 'Hide tags';
    });

    document.getElementById('tab-audio').addEventListener('click', () => setMode('audio'));
    document.getElementById('tab-video').addEventListener('click', () => setMode('video'));
    document.getElementById('btn-open-folder').addEventListener('click', () => openFolder(''));

    const urlInput = document.getElementById('url-input');
    const clearBtn = document.getElementById('btn-clear');
    const pasteBtn = document.getElementById('btn-paste');

    function syncInputButtons() {
      const hasText = urlInput.value.trim().length > 0;
      clearBtn.classList.toggle('hidden', !hasText);
      pasteBtn.classList.toggle('hidden', hasText);
    }
    urlInput.addEventListener('input', syncInputButtons);

    clearBtn.addEventListener('click', () => {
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
      btn.disabled = true;
      btn.querySelector('span').textContent = 'Installing...';
      try {
        const res = await fetch('/api/install-app', { method: 'POST' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Install failed');
        setNotice(toast, 'ok', 'Installed! Open "OmniFetch" from your Kali Applications Menu anytime.');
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
      const url = urlInput.value.trim();
      const errBox = document.getElementById('inspect-error');
      const btn = document.getElementById('btn-inspect');
      const lbl = document.getElementById('btn-inspect-label');
      errBox.classList.add('hidden');
      if (!url) return;

      btn.disabled = true;
      lbl.innerHTML = '<span class="spin"></span>';
      try {
        const res = await fetch('/api/inspect', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ url }),
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || 'Failed to inspect URL');
        state.media = data;
        renderMedia();
      } catch (err) {
        setNotice(errBox, 'err', err.message);
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        lbl.textContent = 'Fetch';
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
        pollJob(job);
      } catch (err) {
        const errBox = document.getElementById('inspect-error');
        setNotice(errBox, 'err', err.message);
        errBox.classList.remove('hidden');
      }
    });

    checkHealth();
  </script>
</body>
</html>
"""


# =============================================================================
# BUILT-IN HTTP SERVER (SERVES BOTH UI & API ON ONE PORT)
# =============================================================================

class OmniFetchHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Keep terminal output clean and quiet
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

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/health":
            self.send_json(200, {
                "app": "omnifetch",
                "version": APP_VERSION,
                "status": "ok",
                "deps": check_dependencies(),
                "downloadDir": str(DOWNLOAD_DIR),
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
                "start_url": "/",
                "display": "standalone",
                "background_color": "#0b0b0f",
                "theme_color": "#0b0b0f",
                "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}],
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
            ext_mime = {
                ".mp3": "audio/mpeg",
                ".m4a": "audio/mp4",
                ".flac": "audio/flac",
                ".wav": "audio/wav",
                ".opus": "audio/ogg",
                ".ogg": "audio/ogg",
                ".webm": "audio/webm",
                ".mp4": "video/mp4",
                ".mkv": "video/x-matroska",
            }
            ctype = ext_mime.get(fpath.suffix.lower(), "application/octet-stream") if is_stream else "application/octet-stream"
            file_size = fpath.stat().st_size
            disp = make_content_disposition("inline" if is_stream else "attachment", fpath.name)

            # Support HTTP Range requests for smooth audio seeking & proper filename on download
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
            return

        self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/api/inspect":
            try:
                body = self.read_json()
                url = (body.get("url") or "").strip()
                if not url:
                    self.send_json(400, {"error": "Please paste a URL first."})
                    return
                info = inspect_url(url)
                self.send_json(200, info)
            except Exception as exc:
                self.send_json(400, {"error": str(exc)})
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
                res = install_kali_desktop_app()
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

        if path == "/api/shutdown":
            self.send_json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        self.send_json(404, {"error": "Not found"})


def start_server(bind_host: str = HOST, no_browser: bool = False):
    """Find an available port, launch the server, and open in standalone app window mode."""
    # If THIS exact version is already running on default port, reuse it.
    # If an OLDER version is running there, ask it to shut down (or skip its port).
    if bind_host == "127.0.0.1":
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{DEFAULT_PORT}/api/health", timeout=0.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("app") == "omnifetch":
                    if data.get("version") == APP_VERSION:
                        if not no_browser:
                            open_app_window(f"http://127.0.0.1:{DEFAULT_PORT}")
                        return
                    # Older version running: request clean shutdown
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

    local_url = f"http://127.0.0.1:{port}"
    lan_url = f"http://{get_lan_ip()}:{port}" if bind_host == "0.0.0.0" else None
    deps = check_dependencies()
    print("\n==========================================")
    print(f"  OmniFetch running at: {local_url}")
    if lan_url:
        print(f"  Phone / Wi-Fi URL:    {lan_url}")
    print(f"  Downloads saved to:   {DOWNLOAD_DIR}")
    if not deps["yt_dlp"] or not deps["ffmpeg"]:
        print("  [!] Missing yt-dlp or ffmpeg. Run:")
        print("      sudo apt update && sudo apt install -y yt-dlp ffmpeg")
    print("  Press Ctrl+C to stop.")
    print("==========================================\n")

    if not no_browser:
        threading.Timer(0.5, lambda: open_app_window(local_url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped OmniFetch.")
    finally:
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OmniFetch — Local Media Downloader")
    parser.add_argument("--install-app", action="store_true", help="Install OmniFetch into Kali Applications Menu")
    parser.add_argument("--lan", action="store_true", help="Allow access from your phone on the same Wi-Fi")
    parser.add_argument("--no-browser", action="store_true", help="Run server without opening a window")
    args = parser.parse_args()

    if args.install_app:
        info = install_kali_desktop_app()
        print(f"Installed! Launcher: {info['desktopPath']}")
        print(f"Binary: {info['binPath']}")
        sys.exit(0)

    start_server(bind_host="0.0.0.0" if args.lan else HOST, no_browser=args.no_browser)