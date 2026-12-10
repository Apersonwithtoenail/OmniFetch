# OmniFetch

Self-contained Universal Media Downloader & Lossless Audio Extractor for Linux (`yt-dlp` + `FFmpeg` + `mutagen`).

## Features
- Native stream extraction without fake upscaling
- Automatic square-cropped cover art, metadata tags, and synced LRCLIB lyrics (`.lrc` + embedded)
- Built-in audio player, Dolphin file selection, and standalone Linux desktop app installer (`--install-app`)

## Quick Start (Kali / Debian)
```bash
sudo apt install -y yt-dlp ffmpeg python3-mutagen
python3 omnifetch_kali.py --install-app
omnifetch
```
