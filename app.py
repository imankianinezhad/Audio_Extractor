"""
Audio Extractor — استخراج صدا با کیفیت اصلی از ویدیو (فایل آپلودی یا لینک یوتیوب)
و دانلود ویدیو از یوتیوب

صدا بدون فشرده‌سازی مجدد (stream copy) از ویدیو جدا می‌شود، پس کیفیت دقیقاً
همان کیفیت منبع است. خروجی روی هارد (پوشه‌ی output) ذخیره و در مرورگر هم
قابل دانلود است.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, abort, jsonify, render_template, request, send_file

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", BASE_DIR / "output")).resolve()
TMP_DIR = Path(os.environ.get("TMP_DIR", BASE_DIR / "tmp")).resolve()
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "4096"))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "5000"))

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
TMP_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

# ---------------------------------------------------------------------------
# کدک صدا -> پسوند فایلی که می‌تواند آن را بدون تبدیل نگه دارد
# ---------------------------------------------------------------------------
CODEC_EXT = {
    "aac": "m4a",
    "alac": "m4a",
    "mp3": "mp3",
    "mp2": "mp2",
    "opus": "opus",
    "vorbis": "ogg",
    "flac": "flac",
    "ac3": "ac3",
    "eac3": "eac3",
    "dts": "dts",
}
FALLBACK_EXT = "mka"  # Matroska Audio هر کدکی را نگه می‌دارد

CONVERT_FORMATS = {"original", "wav", "flac", "mp3"}

# ---------------------------------------------------------------------------
# مدیریت کارها (jobs)
# ---------------------------------------------------------------------------
jobs: dict = {}
jobs_lock = threading.Lock()


def new_job(source: str) -> str:
    job_id = uuid.uuid4().hex
    with jobs_lock:
        jobs[job_id] = {
            "id": job_id,
            "source": source,
            "status": "queued",  # queued | downloading | processing | done | error
            "progress": 0.0,
            "message": "در صف",
            "files": [],
            "error": None,
            "created": time.time(),
        }
    return job_id


def update_job(job_id: str, **kw) -> None:
    with jobs_lock:
        if job_id in jobs:
            jobs[job_id].update(kw)


def public_job(job: dict) -> dict:
    files = [
        {k: v for k, v in f.items() if k != "path"} | {"url": f"/api/files/{job['id']}/{i}"}
        for i, f in enumerate(job["files"])
    ]
    return {k: v for k, v in job.items() if k != "files"} | {"files": files}


# ---------------------------------------------------------------------------
# ابزارها
# ---------------------------------------------------------------------------
_bad_chars = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


def safe_name(name: str, default: str = "audio") -> str:
    """نام امن برای فایل؛ حروف فارسی و یونیکد را نگه می‌دارد."""
    name = _bad_chars.sub("", name or "").strip(" .")
    name = re.sub(r"\s+", " ", name)
    return (name[:150] or default)


def unique_path(directory: Path, stem: str, ext: str) -> Path:
    path = directory / f"{stem}.{ext}"
    n = 1
    while path.exists():
        path = directory / f"{stem} ({n}).{ext}"
        n += 1
    return path


def probe(path: Path) -> tuple[dict, list]:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        raise RuntimeError("فایل قابل خواندن نیست یا فرمت آن پشتیبانی نمی‌شود.")
    data = json.loads(res.stdout or "{}")
    audio = [s for s in data.get("streams", []) if s.get("codec_type") == "audio"]
    return data, audio


def ext_for_codec(codec: str) -> str:
    if codec.startswith("pcm_"):
        return "wav"
    return CODEC_EXT.get(codec, FALLBACK_EXT)


def run_ffmpeg(args: list) -> bool:
    res = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                         capture_output=True, text=True)
    return res.returncode == 0


def stream_info(s: dict, fmt: dict) -> dict:
    bit_rate = s.get("bit_rate") or (fmt.get("bit_rate") if fmt else None)
    return {
        "codec": s.get("codec_name"),
        "sample_rate": int(s["sample_rate"]) if s.get("sample_rate") else None,
        "channels": s.get("channels"),
        "bit_rate": int(bit_rate) if bit_rate and str(bit_rate).isdigit() else None,
        "bits": s.get("bits_per_raw_sample") or s.get("bits_per_sample") or None,
        "language": (s.get("tags") or {}).get("language"),
    }


def extract_audio(job_id: str, src: Path, title: str, out_format: str) -> None:
    """همه‌ی ترک‌های صوتی فایل را استخراج می‌کند."""
    update_job(job_id, status="processing", message="در حال استخراج صدا…", progress=100)
    data, audio_streams = probe(src)
    if not audio_streams:
        raise RuntimeError("این فایل هیچ ترک صوتی ندارد.")

    fmt = data.get("format", {})
    stem_base = safe_name(title)
    results = []
    multi = len(audio_streams) > 1

    for i, s in enumerate(audio_streams):
        codec = s.get("codec_name", "")
        stem = f"{stem_base} (track {i + 1})" if multi else stem_base
        info = stream_info(s, fmt if not multi else {})
        base_args = ["-i", str(src), "-map", f"0:a:{i}", "-vn", "-sn", "-dn",
                     "-map_metadata", "0"]

        if out_format == "original":
            ext = ext_for_codec(codec)
            out = unique_path(OUTPUT_DIR, stem, ext)
            ok = run_ffmpeg([*base_args, "-c:a", "copy", str(out)])
            if not ok:  # اگر کانتینر با کدک سازگار نبود، به MKA برگرد
                out.unlink(missing_ok=True)
                out = unique_path(OUTPUT_DIR, stem, FALLBACK_EXT)
                ok = run_ffmpeg([*base_args, "-c:a", "copy", str(out)])
            mode = "کپی مستقیم (بدون افت کیفیت)"
        elif out_format == "flac":
            out = unique_path(OUTPUT_DIR, stem, "flac")
            ok = run_ffmpeg([*base_args, "-c:a", "flac", "-compression_level", "8", str(out)])
            mode = "FLAC (بدون افت)"
        elif out_format == "wav":
            sf = s.get("sample_fmt", "")
            pcm = "pcm_s24le" if any(x in sf for x in ("s32", "flt", "dbl")) else "pcm_s16le"
            out = unique_path(OUTPUT_DIR, stem, "wav")
            ok = run_ffmpeg([*base_args, "-c:a", pcm, str(out)])
            mode = f"WAV ({'24' if pcm == 'pcm_s24le' else '16'}-bit)"
        else:  # mp3
            out = unique_path(OUTPUT_DIR, stem, "mp3")
            ok = run_ffmpeg([*base_args, "-c:a", "libmp3lame", "-b:a", "320k", str(out)])
            mode = "MP3 320kbps (فشرده با افت)"

        if not ok or not out.exists():
            out.unlink(missing_ok=True)
            raise RuntimeError(f"استخراج ترک {i + 1} با خطا مواجه شد.")

        results.append({
            "name": out.name,
            "path": str(out),
            "size": out.stat().st_size,
            "mode": mode,
            **info,
        })

    update_job(job_id, status="done", message="انجام شد", files=results, progress=100)


# ---------------------------------------------------------------------------
# پردازش در پس‌زمینه
# ---------------------------------------------------------------------------
def process_upload(job_id: str, src: Path, title: str, out_format: str) -> None:
    try:
        extract_audio(job_id, src, title, out_format)
    except Exception as e:  # noqa: BLE001
        update_job(job_id, status="error", error=str(e), message="خطا")
    finally:
        shutil.rmtree(src.parent, ignore_errors=True)


VIDEO_QUALITIES = {"best", "2160", "1440", "1080", "720", "480", "360"}
VIDEO_CONTAINERS = {"mp4", "mkv"}


def video_format(quality: str, container: str) -> str:
    h = "" if quality == "best" else f"[height<={quality}]"
    if container == "mp4":
        # سازگار با همه‌ی پلیرها و گوشی‌ها (H.264/AV1 + AAC)
        fmt = (f"bv*{h}[ext=mp4]+ba[ext=m4a]/b{h}[ext=mp4]/"
               f"bv*{h}+ba/b{h}")
    else:
        # MKV: بهترین کیفیت ممکن، بدون محدودیت کدک (VP9/AV1 + Opus)
        fmt = f"bv*{h}+ba/b{h}"
    # اگر رزولوشن فرمت‌ها نامعلوم بود، بهترین موجود
    return fmt + ("/bv*+ba/b" if h else "")


def video_info(path: Path) -> dict:
    data, audio = probe(path)
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
    a = audio[0] if audio else {}
    fps = None
    if v.get("avg_frame_rate") and "/" in v["avg_frame_rate"]:
        n, d = v["avg_frame_rate"].split("/")
        fps = round(int(n) / int(d)) if int(d) else None
    return {
        "resolution": f"{v.get('width')}x{v.get('height')}" if v.get("height") else None,
        "fps": fps,
        "vcodec": v.get("codec_name"),
        "acodec": a.get("codec_name"),
        "duration": round(float(data.get("format", {}).get("duration", 0) or 0)),
    }


def process_url(job_id: str, url: str, out_format: str, kind: str = "audio",
                quality: str = "best", container: str = "mp4") -> None:
    work = TMP_DIR / job_id
    work.mkdir(parents=True, exist_ok=True)
    try:
        try:
            import yt_dlp
        except ImportError:
            raise RuntimeError("کتابخانه‌ی yt-dlp نصب نیست: pip install -U \"yt-dlp[default]\"")

        label = "ویدیو" if kind == "video" else "صدا"
        part = {"n": 0, "last": None}

        def hook(d):
            if d.get("status") == "downloading":
                fn = d.get("filename")
                if fn != part["last"]:
                    part["last"] = fn
                    part["n"] += 1
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                done = d.get("downloaded_bytes") or 0
                pct = (done / total * 100) if total else 0
                suffix = f" (بخش {part['n']})" if kind == "video" else ""
                update_job(job_id, status="downloading", progress=round(pct, 1),
                           message=f"در حال دانلود {label}{suffix}…")

        def pp_hook(d):
            if d.get("status") == "started" and d.get("postprocessor") in ("Merger", "FFmpegMerger"):
                update_job(job_id, status="processing", progress=100,
                           message="در حال ادغام تصویر و صدا…")

        opts = {
            "outtmpl": str(work / "%(id)s.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "progress_hooks": [hook],
            "postprocessor_hooks": [pp_hook],
        }
        if kind == "video":
            opts["format"] = video_format(quality, container)
            opts["merge_output_format"] = container
        else:
            # بهترین ترک صوتی موجود؛ اگر ترک جدا نبود، بهترین فایل کامل
            opts["format"] = "bestaudio/best"

        update_job(job_id, status="downloading", message="در حال دریافت اطلاعات لینک…")
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)

        src = None
        for rd in info.get("requested_downloads") or []:
            fp = rd.get("filepath")
            if fp and Path(fp).exists():
                src = Path(fp)
        if src is None:
            files = [p for p in work.iterdir() if p.is_file() and not p.name.endswith(".part")]
            if not files:
                raise RuntimeError("دانلود انجام نشد.")
            src = max(files, key=lambda p: p.stat().st_size)

        title = info.get("title") or info.get("id") or kind

        if kind == "audio":
            extract_audio(job_id, src, title, out_format)
            return

        update_job(job_id, status="processing", message="در حال ذخیره‌ی ویدیو…", progress=100)
        out = unique_path(OUTPUT_DIR, safe_name(title, "video"), src.suffix.lstrip(".") or container)
        shutil.move(str(src), out)
        vi = video_info(out)
        mode = "MP4 (سازگار با همه‌ی دستگاه‌ها)" if container == "mp4" else "MKV (بالاترین کیفیت)"
        update_job(job_id, status="done", message="انجام شد", progress=100, files=[{
            "name": out.name, "path": str(out), "size": out.stat().st_size,
            "mode": mode, "type": "video", **vi,
        }])
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "Sign in to confirm" in msg or "not a bot" in msg.lower():
            msg = "یوتیوب درخواست را مسدود کرد (تشخیص ربات). برنامه را روی کامپیوتر شخصی اجرا کنید یا yt-dlp را به‌روز کنید."
        elif "Requested format is not available" in msg:
            msg = "این کیفیت برای این ویدیو موجود نیست. کیفیت «بهترین» را امتحان کنید."
        update_job(job_id, status="error", error=msg, message="خطا")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------------------
# مسیرها (routes)
# ---------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html", max_mb=MAX_UPLOAD_MB, output_dir=str(OUTPUT_DIR))


@app.post("/api/upload")
def api_upload():
    f = request.files.get("file")
    out_format = request.form.get("format", "original")
    if out_format not in CONVERT_FORMATS:
        return jsonify(error="فرمت خروجی نامعتبر است."), 400
    if not f or not f.filename:
        return jsonify(error="فایلی انتخاب نشده است."), 400

    job_id = new_job(f.filename)
    work = TMP_DIR / job_id
    work.mkdir(parents=True, exist_ok=True)
    orig_ext = Path(f.filename).suffix.lower()[:10]
    src = work / f"input{orig_ext}"
    f.save(src)

    title = Path(f.filename).stem
    threading.Thread(target=process_upload, args=(job_id, src, title, out_format),
                     daemon=True).start()
    return jsonify(job_id=job_id)


@app.post("/api/url")
def api_url():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    out_format = data.get("format", "original")
    if out_format not in CONVERT_FORMATS:
        return jsonify(error="فرمت خروجی نامعتبر است."), 400
    if not re.match(r"^https?://", url, re.I):
        return jsonify(error="لینک معتبر نیست."), 400

    kind = data.get("kind", "audio")
    quality = str(data.get("quality", "best"))
    container = data.get("container", "mp4")
    if kind not in ("audio", "video") or quality not in VIDEO_QUALITIES \
            or container not in VIDEO_CONTAINERS:
        return jsonify(error="تنظیمات نامعتبر است."), 400

    job_id = new_job(url)
    threading.Thread(target=process_url,
                     args=(job_id, url, out_format, kind, quality, container),
                     daemon=True).start()
    return jsonify(job_id=job_id)


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job:
            abort(404)
        return jsonify(public_job(job))


@app.get("/api/files/<job_id>/<int:idx>")
def api_file(job_id, idx):
    with jobs_lock:
        job = jobs.get(job_id)
        if not job or idx >= len(job["files"]):
            abort(404)
        path = Path(job["files"][idx]["path"])
    if not path.exists() or OUTPUT_DIR not in path.resolve().parents:
        abort(404)
    return send_file(path, as_attachment=True, download_name=path.name)


@app.errorhandler(413)
def too_large(_):
    return jsonify(error=f"حجم فایل بیشتر از {MAX_UPLOAD_MB} مگابایت است."), 413


def check_deps() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            print(f"⚠️  {tool} پیدا نشد. لطفاً ffmpeg را نصب کنید (راهنما در README).")
    try:
        import yt_dlp
        print(f"✅ yt-dlp {yt_dlp.version.__version__}")
    except ImportError:
        print('⚠️  yt-dlp نصب نیست: pip install -U "yt-dlp[default]"')
    if not shutil.which("deno"):
        print("⚠️  Deno پیدا نشد؛ برای لینک‌های یوتیوب لازم است (راهنما در README).")


if __name__ == "__main__":
    check_deps()
    print(f"🎧 Audio Extractor: http://{HOST}:{PORT}")
    print(f"📁 فایل‌های خروجی در: {OUTPUT_DIR}")
    try:
        from waitress import serve
        serve(app, host=HOST, port=PORT, threads=8,
              max_request_body_size=MAX_UPLOAD_MB * 1024 * 1024)
    except ImportError:
        app.run(host=HOST, port=PORT, threaded=True)
