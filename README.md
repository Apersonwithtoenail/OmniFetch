<div align="center">

# OmniFetch

**Universal cross-platform media downloader & lossless audio extractor**  
*Download real quality — zero fake bloat.*

[![Latest Release](https://img.shields.io/github/v/release/Apersonwithtoenail/OmniFetch?style=flat-square&color=34d399)](https://github.com/Apersonwithtoenail/OmniFetch/releases/latest)
[![Build Status](https://img.shields.io/github/actions/workflow/status/Apersonwithtoenail/OmniFetch/release.yml?style=flat-square&label=builds)](https://github.com/Apersonwithtoenail/OmniFetch/actions)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue?style=flat-square)](LICENSE)
[![Platforms](https://img.shields.io/badge/platforms-Linux%20%7C%20Windows%20%7C%20macOS%20%7C%20PWA-informational?style=flat-square)](#installation)

</div>

---

## Highlights

- **Built-in Media Player & Synced Lyrics** — Play all downloaded audio & video files from `~/Downloads/OmniFetch` with embedded album cover art, live scrolling `.lrc` lyrics (click any line to seek), shuffle/repeat, playback speed, keyboard shortcuts, and a floating mini now-playing bar.
- **Built-in Song & Video Search** — Type any song name or artist directly (no link needed!) and OmniFetch automatically ranks official `- Topic` masters and Official Audio uploads first while filtering out slowed/reverb/remix spam.
- **1,000+ Supported Sites** — Powered by [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) and `FFmpeg` (YouTube, YouTube Music, SoundCloud, Bandcamp, Instagram, Vimeo, and more).
- **Real Streams Only** — Inspects actual available video resolutions (up to 4K/8K) and native audio codecs/bitrates before downloading.
- **Automatic Music Tagging** — Embeds clean Title, Artist, Album, Year, center-cropped **600×600 square cover art**, and **synced lyrics (`.lrc`)** from [LRCLIB](https://lrclib.net) into MP3, M4A, FLAC, Opus, and OGG files via `mutagen`.
- **Fast Multi-Threaded Engine** — Concurrent fragment downloads (`-N 8`), optional `aria2c` 16-connection acceleration, multi-threaded HTTP server, and a 10-minute RAM metadata cache.
- **Desktop App + Mobile PWA** — Launches as a standalone desktop window and exposes a LAN QR code so Android & iOS devices on the same Wi-Fi can install it to their Home Screen.
- **Single-File Architecture** — Zero database, zero telemetry, zero ads, 100% open source.

---

## Installation

### Prerequisites
OmniFetch uses **`yt-dlp`** and **`ffmpeg`** under the hood (and optionally **`aria2c`** for maximum download speed):

```bash
# Debian / Ubuntu / Kali Linux
sudo apt install yt-dlp ffmpeg aria2

# macOS (Homebrew)
brew install yt-dlp ffmpeg aria2

# Windows (winget)
winget install yt-dlp.yt-dlp Gyan.FFmpeg aria2.aria2
```

### Download Prebuilt Packages
Grab the latest package for your OS from [**GitHub Releases**](https://github.com/Apersonwithtoenail/OmniFetch/releases/latest):

| Platform | Package | How to Run |
| :--- | :--- | :--- |
| **Debian / Ubuntu / Kali** | `OmniFetch-Linux.deb` | `sudo apt install ./OmniFetch-Linux.deb` then open **OmniFetch** from your Applications Menu |
| **Linux (Any Distro)** | `OmniFetch-Linux` | `chmod +x OmniFetch-Linux && ./OmniFetch-Linux` |
| **Windows (64-bit)** | `OmniFetch-Windows.exe` | Double-click `OmniFetch-Windows.exe` *(click "More info → Run anyway" if SmartScreen prompts)* |
| **macOS (Apple Silicon)** | `OmniFetch-macOS.zip` | Unzip and open `OmniFetch.app` *(Right-click → Open on first launch)* |

### Run from Source (Python 3.10+)
```bash
git clone https://github.com/Apersonwithtoenail/OmniFetch.git
cd OmniFetch
pip install mutagen
python3 omnifetch.py --install-app
omnifetch
```

### Run with Docker
```bash
docker build -t omnifetch .
docker run -d -p 8080:8080 -v ~/Downloads/OmniFetch:/downloads -e OMNIFETCH_DIR=/downloads omnifetch
```
Then open `http://localhost:8080` in your browser.

---

## CLI Options

```text
omnifetch [--install-app] [--local-only] [--no-browser]
```

- `--install-app` — Install OmniFetch into your OS Applications Menu / Desktop.
- `--local-only` — Bind to `127.0.0.1` instead of `0.0.0.0` (disables LAN phone access).
- `--no-browser` — Start the server in headless mode without opening a window.

Environment variables: `HOST` (default `127.0.0.1`), `PORT` (default `8080`), `OMNIFETCH_DIR` (default `~/Downloads/OmniFetch`).

---

## Mobile (Android & iOS)

- **Right now (Android & iOS)**: Open OmniFetch on your computer, click **Devices**, scan the QR code on the same Wi-Fi, and tap **Add to Home Screen** to use it as a PWA.
- **Planned**: A native standalone Android `.apk` (targeting **F-Droid** & GitHub Releases).

---

## License

Released under the [MIT License](LICENSE).
