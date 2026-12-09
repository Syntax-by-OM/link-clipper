"""ClipKit server: link -> video -> (manual or automatic) clips.

Flask + yt-dlp (fetch) + ffmpeg (cut/analyse). Optional AI highlight picking via the
Anthropic API when ANTHROPIC_API_KEY is set. Only use with videos you have rights to.
"""
import io, ipaddress, json, os, re, shutil, socket, subprocess, threading, time
import urllib.request, uuid, zipfile
from urllib.parse import urlparse

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
import yt_dlp

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
os.makedirs(DATA, exist_ok=True)

MAX_SECONDS = int(os.environ.get("MAX_SECONDS", 2 * 3600))
MAX_BYTES = int(os.environ.get("MAX_BYTES", 800 * 1024 * 1024))
MAX_HEIGHT = int(os.environ.get("MAX_HEIGHT", 720))
KEEP_SECONDS = 3600
MAX_JOBS = 2
SUB_LANGS = [s.strip() for s in os.environ.get("SUB_LANGS", "en.*").split(",") if s.strip()]
ID_RE = re.compile(r"^[0-9a-f]{32}$")
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".flv", ".avi"}

app = Flask(__name__, static_folder="static", static_url_path="")
JOBS = {}
URL_CACHE = {}
URL_LOCKS = {}
CACHE_LOCK = threading.Lock()


class ClipError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def fmt(t):
    t = max(0, int(t))
    return f"{t // 60}:{t % 60:02d}"


def _fmt_speed(bps):
    if not bps:
        return ""
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MiB/s"
    return f"{bps / 1024:.0f} KiB/s"


def _url_lock(url):
    with CACHE_LOCK:
        return URL_LOCKS.setdefault(url, threading.Lock())


def _get_cached_video(url, subs=False):
    with CACHE_LOCK:
        entry = URL_CACHE.get(url)
        if not entry:
            return None
        mp4 = os.path.join(DATA, entry["vid"] + ".mp4")
        if not os.path.exists(mp4) or time.time() - entry["t"] > KEEP_SECONDS - 60:
            URL_CACHE.pop(url, None)
            return None
        if subs and not entry["subs"]:
            return None
        try:
            os.utime(mp4, None)
        except OSError:
            pass
        entry["t"] = time.time()
        return entry["vid"], entry["title"], entry["dur"]


def cleanup():
    now = time.time()
    for f in os.listdir(DATA):
        p = os.path.join(DATA, f)
        try:
            if now - os.path.getmtime(p) > KEEP_SECONDS:
                os.remove(p)
        except OSError:
            pass
    for k in [k for k, j in JOBS.items() if now - j["t"] > KEEP_SECONDS]:
        JOBS.pop(k, None)
    with CACHE_LOCK:
        for u in [u for u, e in URL_CACHE.items()
                  if now - e["t"] > KEEP_SECONDS or not os.path.exists(os.path.join(DATA, e["vid"] + ".mp4"))]:
            URL_CACHE.pop(u, None)


def safe_url(url):
    """Allow only public http(s) URLs (blocks localhost / private network access)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        for info in socket.getaddrinfo(u.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
    except socket.gaierror:
        return False
    return True


def js_runtimes():
    """yt-dlp needs a JavaScript runtime (Deno or Node 20+) to read YouTube."""
    found = {}
    for name in ("deno", "node"):
        p = shutil.which(name)
        if p:
            found[name] = {"path": p}
    return found


def friendly_error(msg):
    m = msg.lower()
    if "javascript runtime" in m or "n challenge" in m or "signature" in m or "http error 403" in m:
        return "YouTube needs a JavaScript runtime: install Deno (winget install DenoLand.Deno / brew install deno), then restart ClipKit."
    if "not a bot" in m or "sign in" in m or "cookies" in m:
        return ("The site wants a logged-in browser. Set COOKIES_FROM_BROWSER (chrome, edge, firefox, safari) "
                "and restart. See the README.")
    if "unsupported url" in m:
        return "That link isn't a video page. Open the video itself and copy its link."
    if "private" in m or "members-only" in m or "not available" in m:
        return "The video is private, removed, blocked in your region, or needs an updated yt-dlp (restart run.bat/run.sh)."
    if "getaddrinfo" in m or "timed out" in m or "connection" in m:
        return "Network problem: check your internet connection."
    return "Try restarting ClipKit (it updates yt-dlp on start), or try another link."


def probe_duration(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", path], capture_output=True, text=True, timeout=60).stdout
        return float(out.strip())
    except Exception:
        return 0.0


# ---------------------------------------------------------------- download
def download(url, subs=False, on_progress=None):
    """Download a video into DATA. Returns (id, title, duration)."""
    if not safe_url(url):
        raise ClipError("Please enter a valid public http(s) link.")
    with _url_lock(url):
        cached = _get_cached_video(url, subs=subs)
        if cached:
            return cached
        vid = uuid.uuid4().hex
        rejected_reason = None
        seen_files = []

        def check_duration(info, *, incomplete):
            nonlocal rejected_reason
            if (info.get("duration") or 0) > MAX_SECONDS:
                rejected_reason = f"Video is too long (max {MAX_SECONDS // 60} min)."
                return rejected_reason
            return None

        def hook(d):
            if not on_progress:
                return
            st_name = d.get("status")
            fname = d.get("filename") or ""
            if fname and fname not in seen_files:
                seen_files.append(fname)
            idx = len(seen_files)
            if st_name == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0
                raw_frac = min(1.0, max(0.0, downloaded / total)) if total > 0 else 0.0
                # Video stream usually dominates size (~85%); second stream (audio) is ~15%.
                frac = raw_frac * 0.85 if idx <= 1 else min(0.99, 0.85 + raw_frac * 0.15)
                parts = [f"Downloading video… {int(frac * 100)}%"]
                meta = []
                spd = _fmt_speed(d.get("speed"))
                if spd:
                    meta.append(spd)
                eta = d.get("eta")
                if isinstance(eta, (int, float)) and eta >= 0:
                    meta.append(f"~{fmt(eta)} left")
                if meta:
                    parts.append(f"({', '.join(meta)})")
                on_progress(frac, " ".join(parts))
            elif st_name == "finished":
                on_progress(0.95 if idx <= 1 else 1.0, "Processing downloaded media…")

        opts = {
            "outtmpl": os.path.join(DATA, vid + ".%(ext)s"),
            "format": (f"bv*[height<={MAX_HEIGHT}][ext=mp4]+ba[ext=m4a]/"
                       f"b[height<={MAX_HEIGHT}][ext=mp4]/b[height<={MAX_HEIGHT}]/b"),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "max_filesize": MAX_BYTES,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "socket_timeout": 20,
            "retries": 3,
            "http_chunk_size": 10 * 1024 * 1024,
            "concurrent_fragment_downloads": 4,
            "match_filter": check_duration,
            "remote_components": ["ejs:github"],
        }
        if on_progress:
            opts["progress_hooks"] = [hook]
        rt = js_runtimes()
        if rt:
            opts["js_runtimes"] = rt
        browser = os.environ.get("COOKIES_FROM_BROWSER")
        if browser:
            opts["cookiesfrombrowser"] = (browser,)
        if subs:
            opts.update(writesubtitles=True, writeautomaticsub=True,
                        subtitleslangs=SUB_LANGS, subtitlesformat="vtt")
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            if rejected_reason:
                raise ClipError(rejected_reason)
            if not info:
                raise ClipError("Download failed.")
        except ClipError:
            raise
        except Exception as e:
            raw = re.sub(r"\x1b\[[0-9;]*m", "", str(e)).strip().split("\n")[0][:300]
            app.logger.error("fetch failed for %s: %s", url, raw)
            raise ClipError("Couldn't fetch that link. " + friendly_error(raw) + "  [Details: " + raw + "]")

        path = next((os.path.join(DATA, f) for f in sorted(os.listdir(DATA))
                     if f.startswith(vid + ".") and os.path.splitext(f)[1].lower() in VIDEO_EXT), None)
        if not path:
            raise ClipError("Download failed.")
        if not path.endswith(".mp4"):  # normalise so every browser can play it
            out = os.path.join(DATA, vid + ".mp4")
            subprocess.run(["ffmpeg", "-y", "-i", path, "-c:v", "libx264", "-preset", "veryfast",
                            "-c:a", "aac", "-movflags", "+faststart", out], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.remove(path)
        src = os.path.join(DATA, vid + ".mp4")
        dur = float(info.get("duration") or probe_duration(src))
        title = info.get("title") or "video"
        with CACHE_LOCK:
            URL_CACHE[url] = dict(vid=vid, title=title, dur=dur, subs=subs, t=time.time())
        return vid, title, dur


# ---------------------------------------------------------------- cutting
def cut(src, start, end, out, mode="fast", vertical=False):
    t = ["-ss", f"{start:.3f}", "-i", src, "-t", f"{end - start:.3f}"]
    enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-movflags", "+faststart"]
    if mode == "mp3":
        args = ["-vn", "-c:a", "libmp3lame", "-q:a", "2"]
    elif mode == "precise" or vertical:
        args = enc
        if vertical:  # centre-crop to 9:16 for Shorts / Reels / TikTok
            args = ["-vf", "crop=min(iw\\,trunc(ih*9/16/2)*2):ih,scale=720:1280"] + enc
    else:
        args = ["-c", "copy", "-movflags", "+faststart"]
    subprocess.run(["ffmpeg", "-y", *t, *args, out], check=True, timeout=900,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def thumbnail(clip, out):
    try:
        subprocess.run(["ffmpeg", "-y", "-ss", "1", "-i", clip, "-frames:v", "1",
                        "-vf", "scale=-2:360", "-q:v", "4", out], check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return os.path.exists(out)
    except Exception:
        return False


# ---------------------------------------------------------------- highlight detection
def audio_levels(src):
    """RMS loudness (dB) for every second of audio. Empty list if there is no audio."""
    cmd = ["ffmpeg", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-af",
           "aresample=16000,asetnsamples=n=16000:p=0,astats=metadata=1:reset=1,"
           "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
           "-f", "null", "-"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1800).stdout
    except Exception:
        return []
    levels = []
    for line in out.splitlines():
        if "RMS_level=" in line:
            v = line.split("=", 1)[1].strip()
            try:
                levels.append(max(-90.0, float(v)))
            except ValueError:
                levels.append(-90.0)
    return levels


def quiet_near(levels, t, span=3):
    """Move a cut point to the quietest nearby second, so clips don't cut mid-word."""
    lo, hi = max(0, int(t) - span), min(len(levels) - 1, int(t) + span)
    if hi < lo:
        return t
    return min(range(lo, hi + 1), key=lambda k: levels[k]) + 0.5


def even_windows(dur, length, count):
    if dur <= length + 1:
        return [dict(start=0.0, end=dur, title="Full video", score=50)]
    step = (dur - length) / max(1, count - 1) if count > 1 else 0
    return [dict(start=i * step, end=i * step + length, title=f"Part {i + 1}", score=50)
            for i in range(count)]


def pick_windows(levels, dur, length, count):
    """Pick the most energetic, non-overlapping windows (no AI needed)."""
    L = int(length)
    if dur <= length + 1:
        return [dict(start=0.0, end=dur, title="Full video", score=100)]
    if len(levels) < L + 2:
        return even_windows(dur, length, count)
    floor = sorted(levels)[len(levels) // 4]
    act = [max(0.0, x - floor) for x in levels]
    sm = [sum(act[max(0, i - 1):i + 2]) / len(act[max(0, i - 1):i + 2]) for i in range(len(act))]
    pre = [0.0]
    for x in sm:
        pre.append(pre[-1] + x)
    cands = []
    for i in range(0, len(sm) - L + 1):
        score = (pre[i + L] - pre[i]) / L + 0.25 * max(sm[i:i + L])
        if i < len(sm) * 0.03:
            score *= 0.8  # intros are rarely the best part
        cands.append((score, i))
    cands.sort(reverse=True)
    chosen = []
    for sc, i in cands:
        if all(abs(i - j) >= L for _, j in chosen):
            chosen.append((sc, i))
        if len(chosen) >= count:
            break
    best = max(sc for sc, _ in chosen) or 1.0
    out = []
    for sc, i in sorted(chosen, key=lambda c: c[1]):
        s, e = quiet_near(levels, i), quiet_near(levels, i + L)
        if not (L * 0.6 <= e - s <= L * 1.5):
            s, e = float(i), float(i + L)
        out.append(dict(start=max(0.0, s), end=min(dur, e), title="", score=round(sc / best * 100)))
    for n, c in enumerate(sorted(out, key=lambda c: -c["score"]), 1):
        c["title"] = f"Highlight {n}"
    return out


def read_vtt(vid):
    """Return the transcript as '[m:ss] text' lines, or '' if there are no subtitles."""
    files = [f for f in os.listdir(DATA) if f.startswith(vid + ".") and f.endswith(".vtt")]
    if not files:
        return ""
    txt = open(os.path.join(DATA, files[0]), encoding="utf-8", errors="ignore").read()
    cue = re.compile(r"(?:(\d+):)?(\d+):(\d+)[.,]\d+\s+-->")
    rows, last, t0 = [], "", 0
    for block in re.split(r"\n\s*\n", txt):
        lines = block.strip().split("\n")
        m = next((cue.match(l) for l in lines if "-->" in l), None)
        if not m:
            continue
        t0 = int(m.group(1) or 0) * 3600 + int(m.group(2)) * 60 + int(m.group(3))
        body = " ".join(re.sub(r"<[^>]+>", "", l).strip() for l in lines if "-->" not in l
                        and not l.strip().isdigit() and not l.startswith(("WEBVTT", "Kind:", "Language:")))
        body = re.sub(r"\s+", " ", body).strip()
        if body and body != last:
            rows.append(f"[{fmt(t0)}] {body}")
            last = body
    return "\n".join(rows)[:60000]


def ai_highlights(transcript, dur, length, count):
    """Ask Claude to choose the best moments. Returns [] on any problem (we then fall back)."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not transcript:
        return []
    prompt = (
        f"Below is a timestamped transcript of a {int(dur)}-second video. Choose up to {count} of the most "
        f"engaging, self-contained moments for short social clips. Each clip should be about {int(length)} "
        f"seconds (between {int(length * 0.7)} and {int(length * 1.5)}), must not overlap another, and should "
        "start at the beginning of a sentence and end at the end of one. Reply with ONLY a JSON array like "
        '[{"start": 12.0, "end": 41.5, "title": "short catchy title", "score": 90}] where start/end are '
        "seconds from the beginning of the video and score is 0-100.\n\nTRANSCRIPT:\n" + transcript)
    body = {"model": os.environ.get("CLIP_MODEL", "claude-haiku-5-5"), "max_tokens": 1500,
            "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            text = json.load(r)["content"][0]["text"]
        arr = json.loads(re.search(r"\[.*\]", text, re.S).group(0))
    except Exception as e:
        app.logger.warning("AI highlight step failed, using audio analysis: %s", e)
        return []
    out = []
    for c in arr:
        try:
            s, e = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        s, e = max(0.0, s), min(dur, e)
        if e - s < 5 or e - s > length * 1.8 or any(s < o["end"] and e > o["start"] for o in out):
            continue
        out.append(dict(start=s, end=e, title=str(c.get("title") or "Highlight")[:90],
                        score=int(c.get("score") or 80)))
        if len(out) >= count:
            break
    return sorted(out, key=lambda c: c["start"])


# ---------------------------------------------------------------- auto job
def run_job(jid, url, count, length, vertical):
    job = JOBS[jid]

    def st(stage, pct):
        job.update(stage=stage, pct=int(pct))

    try:
        use_ai = bool(os.environ.get("ANTHROPIC_API_KEY"))
        st("Downloading video…", 5)
        vid, title, dur = download(url, subs=use_ai, on_progress=lambda frac, txt: st(txt, 5 + 30 * frac))
        src = os.path.join(DATA, vid + ".mp4")
        job["title"] = title
        st("Listening for the best moments…", 35)
        plan, method = [], "audio"
        if use_ai:
            plan = ai_highlights(read_vtt(vid), dur, length, count)
            method = "ai" if plan else "audio"
        if not plan:
            plan = pick_windows(audio_levels(src), dur, length, count)
        for i, c in enumerate(plan, 1):
            st(f"Cutting clip {i} of {len(plan)}…", 40 + 58 * (i - 1) / len(plan))
            name = f"{jid}_{i}"
            out = os.path.join(DATA, name + ".mp4")
            cut(src, c["start"], c["end"], out, mode="precise", vertical=vertical)
            has_thumb = thumbnail(out, os.path.join(DATA, name + ".jpg"))
            job["clips"].append(dict(
                n=i, title=c["title"], start=round(c["start"], 1), end=round(c["end"], 1),
                label=f"{fmt(c['start'])} – {fmt(c['end'])}", score=c["score"],
                url=f"/clips/{name}.mp4", thumb=f"/clips/{name}.jpg" if has_thumb else "",
                size=os.path.getsize(out)))
        job.update(state="done", stage="Done", pct=100, method=method)
    except ClipError as e:
        job.update(state="error", error=str(e))
    except (subprocess.SubprocessError, FileNotFoundError):
        job.update(state="error", error="ffmpeg failed. Is ffmpeg installed?")
    except Exception as e:  # never leave a job hanging
        app.logger.exception("auto job failed")
        job.update(state="error", error="Something went wrong: " + str(e)[:200])


# ---------------------------------------------------------------- routes
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/ping")
def ping():
    return jsonify(ok=True, ai=bool(os.environ.get("ANTHROPIC_API_KEY")))


def _storage_meta():
    """Map stored file stems to friendly titles and durations from active caches."""
    titles, durs, clip_titles = {}, {}, {}
    with CACHE_LOCK:
        for e in URL_CACHE.values():
            titles[e["vid"]] = e["title"]
            durs[e["vid"]] = e["dur"]
    for jid, j in JOBS.items():
        for c in j.get("clips", []):
            stem = os.path.splitext(os.path.basename(c["url"]))[0]
            clip_titles[stem] = c.get("title") or f"Clip {c.get('n', '')}"
            durs[stem] = max(0.0, float(c.get("end", 0)) - float(c.get("start", 0)))
    return titles, durs, clip_titles


@app.get("/api/storage")
def list_storage():
    cleanup()
    now = time.time()
    titles, durs, clip_titles = _storage_meta()
    items, total_bytes = [], 0
    for name in sorted(os.listdir(DATA), key=lambda f: os.path.getmtime(os.path.join(DATA, f)), reverse=True):
        p = os.path.join(DATA, name)
        if not os.path.isfile(p):
            continue
        size = os.path.getsize(p)
        total_bytes += size
        if not re.match(r"^[0-9a-f_]+\.(mp4|mp3)$", name):
            continue
        stem, ext = os.path.splitext(name)
        mtime = os.path.getmtime(p)
        is_source = bool(ID_RE.match(stem))
        kind = "audio" if ext == ".mp3" else ("video" if is_source else "clip")
        title = titles.get(stem) if is_source else clip_titles.get(stem)
        if not title:
            title = "Source video" if is_source else ("Audio clip" if ext == ".mp3" else "Video clip")
        thumb = f"/clips/{stem}.jpg" if os.path.exists(os.path.join(DATA, stem + ".jpg")) else ""
        items.append(dict(
            name=name,
            id=stem if is_source else "",
            kind=kind,
            ext=ext.lstrip("."),
            title=title,
            size=size,
            duration=durs.get(stem, 0.0),
            mtime=int(mtime),
            expires_in=max(0, int(KEEP_SECONDS - (now - mtime))),
            url=f"/clips/{name}",
            preview_url=f"/media/{stem}" if is_source else f"/clips/{name}?inline=1",
            thumb=thumb,
        ))
    limit_bytes = int(os.environ.get("STORAGE_LIMIT_BYTES", 2 * 1024 * 1024 * 1024))
    return jsonify(items=items, total_bytes=total_bytes, limit_bytes=limit_bytes, keep_seconds=KEEP_SECONDS)


@app.delete("/api/storage/<name>")
def delete_storage(name):
    if not re.match(r"^[0-9a-f_]+\.(mp4|mp3)$", name):
        abort(404)
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return jsonify(error="File not found."), 404
    stem = os.path.splitext(name)[0]
    for path in (p, os.path.join(DATA, stem + ".jpg")):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    if ID_RE.match(stem):
        with CACHE_LOCK:
            for u in [u for u, e in URL_CACHE.items() if e["vid"] == stem]:
                URL_CACHE.pop(u, None)
    return jsonify(ok=True)


@app.post("/api/fetch")
def fetch():
    cleanup()
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    try:
        vid, title, dur = download(url)
    except ClipError as e:
        return jsonify(error=str(e)), 400
    return jsonify(id=vid, title=title, duration=dur)


@app.get("/media/<vid>")
def media(vid):
    if not ID_RE.match(vid):
        abort(404)
    p = os.path.join(DATA, vid + ".mp4")
    if not os.path.exists(p):
        abort(404)
    return send_file(p, mimetype="video/mp4", conditional=True)  # conditional => seeking works


@app.post("/api/clip")
def clip():
    d = request.get_json(silent=True) or {}
    vid, mode = str(d.get("id", "")), d.get("mode", "fast")
    try:
        start, end = float(d["start"]), float(d["end"])
    except (KeyError, TypeError, ValueError):
        return jsonify(error="Invalid start/end."), 400
    src = os.path.join(DATA, vid + ".mp4")
    if not ID_RE.match(vid) or not os.path.exists(src):
        return jsonify(error="Video expired. Load the link again."), 404
    if start < 0 or end <= start:
        return jsonify(error="End must be after start."), 400
    ext = "mp3" if mode == "mp3" else "mp4"
    name = f"{vid}_{int(start)}_{int(end)}_{uuid.uuid4().hex[:6]}.{ext}"
    try:
        cut(src, start, end, os.path.join(DATA, name), mode=mode)
    except (subprocess.SubprocessError, FileNotFoundError):
        return jsonify(error="ffmpeg failed. Is ffmpeg installed?"), 500
    return jsonify(url="/clips/" + name, size=os.path.getsize(os.path.join(DATA, name)))


@app.post("/api/auto/start")
def auto_start():
    cleanup()
    d = request.get_json(silent=True) or {}
    url = str(d.get("url") or "").strip()
    try:
        count = min(12, max(1, int(d.get("count", 5))))
        length = min(180, max(10, int(d.get("length", 30))))
    except (TypeError, ValueError):
        return jsonify(error="Invalid options."), 400
    opts = (count, length, bool(d.get("vertical")))
    for existing_jid, j in list(JOBS.items()):
        if j["state"] == "running" and j.get("url") == url and j.get("opts") == opts:
            return jsonify(job=existing_jid)
    if sum(1 for j in JOBS.values() if j["state"] == "running") >= MAX_JOBS:
        return jsonify(error="The server is busy with other jobs. Try again in a minute."), 429
    jid = uuid.uuid4().hex
    JOBS[jid] = dict(state="running", stage="Starting…", pct=1, clips=[], title="", method="", error="",
                     url=url, opts=opts, t=time.time())
    threading.Thread(target=run_job, args=(jid, url, count, length, opts[2]), daemon=True).start()
    return jsonify(job=jid)


@app.get("/api/auto/status/<jid>")
def auto_status(jid):
    j = JOBS.get(jid) if ID_RE.match(jid) else None
    if not j:
        return jsonify(error="Job not found or expired."), 404
    return jsonify({k: v for k, v in j.items() if k not in ("t", "url", "opts")})


@app.get("/api/auto/<jid>/zip")
def auto_zip(jid):
    j = JOBS.get(jid) if ID_RE.match(jid) else None
    if not j or not j["clips"]:
        abort(404)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for c in j["clips"]:
            p = os.path.join(DATA, os.path.basename(c["url"]))
            if os.path.exists(p):
                z.write(p, f"clip-{c['n']:02d}.mp4")
    buf.seek(0)
    return send_file(buf, mimetype="application/zip", as_attachment=True, download_name="clipkit-clips.zip")


@app.get("/clips/<name>")
def clips(name):
    if not re.match(r"^[0-9a-f_]+\.(mp4|mp3|jpg)$", name):
        abort(404)
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        abort(404)
    ext = os.path.splitext(name)[1]
    if ext == ".jpg" or request.args.get("inline"):
        return send_file(p, conditional=True)
    return send_file(p, as_attachment=True, download_name="clip" + ext)


if __name__ == "__main__":
    if not shutil.which("ffmpeg"):
        print("WARNING: ffmpeg was not found. Install it, then restart.")
    if not js_runtimes():
        print("NOTE: no Deno/Node found. YouTube links may fail. Install Deno: winget install DenoLand.Deno")
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("AI highlight picking is ON (transcripts are sent to the Anthropic API).")
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", 5000)), threaded=True)
