# ClipKit ✂️

A clipping website with five tools:

- ✨ **Auto clips** – paste a link and get several ready-to-post clips automatically (optionally vertical 9:16 for Shorts/Reels/TikTok)
- 🔗 **From link** – paste a video link, pick start/end, download MP4 or MP3 (uses the server)
- 🎬 **Video & audio** – trim a local file in the browser
- 🖼️ **Image crop** – crop with aspect-ratio presets
- 🖥️ **Screen clip** – record your screen

The last three run entirely in the browser; the link tool needs the Flask server below.

**How it works:** a small Flask server fetches the video with [yt-dlp](https://github.com/yt-dlp/yt-dlp), streams it to your browser for preview, and cuts the selected section with [ffmpeg](https://ffmpeg.org).

> ⚠️ Only use this with videos you own or have permission to download and edit. Many sites' terms of service forbid downloading their videos.

## Easiest start
1. Install [Python](https://www.python.org/downloads/) (Windows: tick **Add python.exe to PATH**) and ffmpeg (Windows: `winget install Gyan.FFmpeg`, Mac: `brew install ffmpeg`, Linux: `sudo apt install ffmpeg`).
2. **Windows:** double-click `run.bat`. **Mac/Linux:** run `./run.sh`.
3. Your browser opens at http://127.0.0.1:5000. Use the **From link** tab.

The launcher creates a virtual environment, installs the dependencies and starts the server for you.

## Manual setup
### Requirements
- Python 3.9+
- [ffmpeg](https://ffmpeg.org/download.html) on your PATH (`brew install ffmpeg`, `sudo apt install ffmpeg`, or `winget install ffmpeg`)

## Run
```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python app.py
```
Open http://127.0.0.1:5000

## Run with Docker
```bash
docker build -t link-clipper .
docker run -p 5000:5000 link-clipper
```

## Troubleshooting "Couldn't fetch that link"
The error now ends with `[Details: …]` showing the real reason. Common fixes:

| Problem | Fix |
|---------|-----|
| YouTube link fails (403, "not available", signature/JS errors) | Install a JavaScript runtime: Windows `winget install DenoLand.Deno`, Mac `brew install deno`, Linux `curl -fsSL https://deno.land/install.sh \| sh` (Node 20+ also works). Restart ClipKit. |
| "Sign in to confirm you're not a bot" | Set `COOKIES_FROM_BROWSER` to a browser you're logged in with (`chrome`, `edge`, `firefox`) and restart. Windows: `set COOKIES_FROM_BROWSER=chrome` then run `run.bat` from that terminal. |
| Any site stopped working | Restart with `run.bat`/`run.sh` (it updates yt-dlp each time), or run `pip install -U "yt-dlp[default]"`. |
| "Unsupported URL" | Use the link of the video page itself, not a search or channel page. |
| Private / members-only video | Not downloadable without cookies. |

Quick test that your setup works: try a direct file link such as any public `https://…/video.mp4`.

## How Auto clips works
1. The server downloads the video (yt-dlp).
2. It measures loudness for every second of audio (ffmpeg) and scores every possible window of your chosen length by energy, so lively, emphatic moments rank above quiet stretches.
3. It picks the best non-overlapping windows and nudges each cut to the quietest nearby second so clips don't stop mid-word.
4. It cuts each clip (optionally centre-cropped to 9:16), makes a thumbnail, and lets you preview and download them one by one or as a `.zip`.

This works with no account or API key. It can't understand what is *said*, so it is best for talks, podcasts, streams and reactions where excitement shows up in the audio. Short videos may produce fewer clips than requested, because clips can't overlap.

### Optional: smarter AI highlights
If you set an Anthropic API key, ClipKit also downloads the video's captions and asks Claude to choose the moments (and write titles) from the transcript. It falls back to audio analysis if captions are missing or anything fails.

```bash
export ANTHROPIC_API_KEY=your-key      # Windows: set ANTHROPIC_API_KEY=your-key
export CLIP_MODEL=claude-haiku-5-5     # optional: pick another model
export SUB_LANGS="en.*,hi.*"           # optional: caption languages to fetch
./run.sh
```
Note: this sends the transcript text to the Anthropic API and may incur API costs.

## Clip modes
| Mode | Speed | Notes |
|------|-------|-------|
| MP4 – fast | very fast | No re-encode; start snaps to the nearest keyframe |
| MP4 – precise | slower | Re-encodes for frame-accurate cuts |
| MP3 | fast | Audio only |

## Settings (environment variables)
`ANTHROPIC_API_KEY`, `CLIP_MODEL`, `SUB_LANGS`, `COOKIES_FROM_BROWSER`, `MAX_SECONDS` (default 7200), `MAX_BYTES` (default 800 MB), `MAX_HEIGHT` (default 720), `HOST`, `PORT`.

Downloaded files and clips are stored in `data/` and deleted after 1 hour.

## Keep it updated
Sites change often. If a link stops working: `pip install -U yt-dlp`.

## Deploying publicly
The built-in server is for local use. If you host it, run it behind gunicorn (see the Dockerfile), add rate limiting and authentication, and keep it to content you have rights to.

## License
MIT
