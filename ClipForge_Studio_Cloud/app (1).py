from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory
from werkzeug.utils import secure_filename
from pathlib import Path
import subprocess, sys, os, re, socket, uuid, threading, time, json, shutil
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
UPLOADS = BASE / "data" / "uploads"
CLIPS = BASE / "data" / "clips"
UPLOADS.mkdir(parents=True, exist_ok=True)
CLIPS.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = os.environ.get("CLIPFORGE_SECRET", "change-this-local-secret")
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_MB", "500")) * 1024 * 1024
JOBS = {}
LOCK = threading.Lock()
ALLOWED_HOSTS = {"youtube.com","www.youtube.com","youtu.be","m.youtube.com","twitch.tv","www.twitch.tv","clips.twitch.tv","kick.com","www.kick.com","vimeo.com","www.vimeo.com"}

# So verteilt sich der Balken (in Prozent):
# Mit Link:  Download 0-40, Analyse 40-45, Clips 45-100
# Mit Datei: Analyse 0-5, Clips 5-100
DOWNLOAD_SHARE = 40
CLIPS_START_URL = 45
CLIPS_START_FILE = 5

def ffmpeg_path():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"

def valid_video_url(url):
    try:
        p = urlparse(url.strip())
        host = (p.hostname or "").lower()
        return p.scheme in ("http", "https") and (host in ALLOWED_HOSTS or any(host.endswith("." + h) for h in ALLOWED_HOSTS))
    except Exception:
        return False

def probe_duration(path):
    # 1) ffprobe aus dem System (im Docker-Image zusammen mit ffmpeg installiert)
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        try:
            out = subprocess.check_output([ffprobe, "-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(path)], stderr=subprocess.STDOUT, text=True)
            value = float(out.strip())
            if value > 0:
                return value
        except Exception as e:
            print(f"FFprobe-Fehler: {e}", flush=True)
    # 2) Ersatz: ffmpeg gibt die Länge in der Ausgabe aus (ffmpeg -i endet mit Fehlercode 1, das ist normal)
    try:
        result = subprocess.run([ffmpeg_path(), "-i", str(path)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="ignore")
        m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", result.stdout)
        if m:
            return int(m.group(1))*3600 + int(m.group(2))*60 + float(m.group(3))
        print("Länge nicht gefunden. ffmpeg sagt: " + result.stdout[-500:], flush=True)
    except Exception as e:
        print(f"ffmpeg-Fehler: {e}", flush=True)
    return 0

def format_eta(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} Sek."
    return f"{seconds // 60} Min. {seconds % 60} Sek."

def update_job(job_id, percent=None, text=None):
    """Setzt Prozent (geht nie rückwärts) und/oder den Statustext."""
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            return
        if percent is not None:
            job["percent"] = max(job.get("percent", 0), min(99.0, round(float(percent), 1)))
        if text is not None:
            job["status"] = text

def download_url(url, dest, job_id=None):
    if not valid_video_url(url):
        raise ValueError("Bitte einen unterstützten Video-Link von YouTube, Twitch, Kick oder Vimeo eingeben.")
    try:
        import yt_dlp
    except Exception:
        raise RuntimeError("yt-dlp fehlt. Bitte STARTEN.bat erneut ausführen, damit die Pakete installiert werden.")

    def progress_hook(d):
        if job_id is None:
            return
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            pct = None
            if total:
                pct = min(100, done * 100 / total)
                text = f"Download läuft: {int(pct)}%"
            else:
                text = f"Download läuft: {done / 1024 / 1024:.0f} MB geladen"
            eta = d.get("eta")
            if eta is not None:
                text += f" – noch ca. {format_eta(eta)}"
            speed = d.get("speed")
            if speed:
                text += f" ({speed / 1024 / 1024:.1f} MB/s)"
            update_job(job_id, percent=(pct * DOWNLOAD_SHARE / 100) if pct is not None else None, text=text)
        elif d.get("status") == "finished":
            update_job(job_id, text="Download fertig, Video wird zusammengesetzt…")

    opts = {
        "outtmpl": str(dest),
        # Höchstens 1080p: viel schneller geladen, reicht für die fertigen Clips
        "format": "bv*[height<=1080]+ba/b[height<=1080]/bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": 30,
        # Mehrere Teile des Videos gleichzeitig laden = deutlich schneller
        "concurrent_fragment_downloads": 8,
        "progress_hooks": [progress_hook],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    found = [f for f in dest.parent.glob(dest.stem + "*") if f.suffix not in (".part", ".ytdl")]
    if not found:
        raise RuntimeError("Der Link wurde nicht heruntergeladen. Der Anbieter blockiert möglicherweise den Zugriff oder benötigt eine Anmeldung.")
    if job_id is not None:
        update_job(job_id, percent=DOWNLOAD_SHARE)
    if dest.exists():
        return dest
    return max(found, key=lambda f: f.stat().st_size)

def make_clip(cmd, clip_seconds, on_progress):
    """Startet ffmpeg und meldet den Fortschritt (0.0 bis 1.0) zurück."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="ignore")
    tail = []
    for line in proc.stdout:
        line = line.strip()
        if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
            try:
                t = int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                continue
            on_progress(min(1.0, max(0.0, t / max(0.1, clip_seconds))))
        elif line and not re.match(r"^[a-z_0-9]+=", line):
            tail.append(line)
            tail = tail[-5:]
    proc.wait()
    if proc.returncode != 0:
        raise RuntimeError("Clip konnte nicht erstellt werden. " + " ".join(tail))

def run_job(job_id, source_path, length, count, aspect, url=None):
    try:
        if url:
            update_job(job_id, text="Download wird gestartet…")
            source_path = download_url(url, UPLOADS / f"{job_id}_source.mp4", job_id)
            clips_start = CLIPS_START_URL
            update_job(job_id, percent=DOWNLOAD_SHARE, text="Video wird analysiert…")
        else:
            clips_start = CLIPS_START_FILE
            update_job(job_id, text="Video wird analysiert…")
        duration = probe_duration(source_path)
        if duration <= 0:
            raise RuntimeError("Videolänge konnte nicht gelesen werden. Bitte anderes Video versuchen.")
        if duration <= length:
            starts = [0]
        else:
            # Evenly spaced segments with a small safety margin
            usable = max(0, duration - length)
            count = min(count, max(1, int(duration // max(1, length))))
            starts = [usable * (i + 0.5) / count for i in range(count)]
        ff = ffmpeg_path()
        outdir = CLIPS / job_id
        outdir.mkdir(parents=True, exist_ok=True)
        n = len(starts)
        update_job(job_id, percent=clips_start)
        phase_started = time.time()
        for i, start in enumerate(starts, 1):
            outfile = outdir / f"Bojan_{i:02d}.mp4"
            vf = "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920" if aspect == "9:16" else ("scale=1080:1080:force_original_aspect_ratio=increase,crop=1080:1080" if aspect == "1:1" else "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2")
            # veryfast statt medium: viel schneller, gleiche Qualitätsstufe (crf)
            cmd = [ff, "-y", "-loglevel", "error", "-nostats", "-progress", "pipe:1",
                   "-ss", str(start), "-i", str(source_path), "-t", str(length), "-vf", vf,
                   "-c:v","libx264","-preset","veryfast","-crf","19",
                   "-c:a","aac","-b:a","160k","-movflags","+faststart",str(outfile)]
            clip_seconds = min(length, max(1, duration - start))

            def on_progress(f, i=i):
                done_frac = ((i - 1) + f) / n
                percent = clips_start + (100 - clips_start) * done_frac
                text = f"Clip {i} von {n} wird erstellt: {int(f * 100)}%"
                if done_frac > 0.03:
                    elapsed = time.time() - phase_started
                    text += f" – noch ca. {format_eta(elapsed * (1 - done_frac) / done_frac)}"
                update_job(job_id, percent=percent, text=text)

            make_clip(cmd, clip_seconds, on_progress)
            with LOCK:
                JOBS[job_id]["done"] = i
        with LOCK:
            JOBS[job_id]["percent"] = 100
            JOBS[job_id]["status"] = "Fertig"
            JOBS[job_id]["files"] = [p.name for p in sorted(outdir.glob("*.mp4"))]
    except Exception as e:
        with LOCK:
            JOBS[job_id]["status"] = "Fehler: " + str(e)[:500]

@app.route("/", methods=["GET"])
def index():
    return render_template("index.html", jobs=JOBS)

@app.route("/create", methods=["POST"])
def create():
    url = request.form.get("video_url","").strip()
    upload = request.files.get("video_file")
    try:
        length = int(request.form.get("length","60"))
        count = int(request.form.get("count","5"))
        aspect = request.form.get("aspect","9:16")
        if length not in (30,45,60,75,90): length = 60
        if count not in (1,3,5,10): count = 5
        if aspect not in ("9:16","1:1","16:9"): aspect = "9:16"
        if bool(url) == bool(upload and upload.filename):
            flash("Bitte entweder einen Video-Link einfügen oder eine Videodatei auswählen.")
            return redirect(url_for("index"))
        job_id = uuid.uuid4().hex[:10]
        if url:
            if not valid_video_url(url):
                flash("Bitte einen unterstützten Video-Link von YouTube, Twitch, Kick oder Vimeo eingeben.")
                return redirect(url_for("index"))
            # Der Download läuft im Hintergrund, damit man den Fortschritt sieht
            with LOCK:
                JOBS[job_id] = {"status":"Download wird gestartet…","done":0,"percent":0,"files":[]}
            threading.Thread(target=run_job,args=(job_id,None,length,count,aspect,url),daemon=True).start()
            return redirect(url_for("job", job_id=job_id))
        else:
            ext = Path(secure_filename(upload.filename)).suffix.lower()
            if ext not in (".mp4",".mov",".mkv",".webm",".m4v"):
                flash("Bitte eine MP4-, MOV-, MKV- oder WEBM-Datei auswählen.")
                return redirect(url_for("index"))
            source = UPLOADS / f"{job_id}{ext}"
            upload.save(source)
        with LOCK:
            JOBS[job_id] = {"status":"Wird gestartet…","done":0,"percent":0,"files":[]}
        threading.Thread(target=run_job,args=(job_id,source,length,count,aspect),daemon=True).start()
        return redirect(url_for("job", job_id=job_id))
    except Exception as e:
        flash("Fehler: " + str(e))
        return redirect(url_for("index"))

@app.route("/job/<job_id>")
def job(job_id):
    if job_id not in JOBS: return redirect(url_for("index"))
    return render_template("job.html", job_id=job_id)

@app.route("/status/<job_id>")
def status(job_id):
    with LOCK:
        return app.response_class(json.dumps(JOBS.get(job_id,{"status":"Unbekannter Auftrag","done":0,"percent":0,"files":[]})), mimetype="application/json")

@app.route("/clips/<job_id>/<path:filename>")
def clips(job_id, filename):
    return send_from_directory(CLIPS / job_id, filename, as_attachment=True)

def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8",80)); ip=s.getsockname()[0]
    except Exception: ip="127.0.0.1"
    finally: s.close()
    return ip

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    print(f"ClipForge Studio läuft auf Port {port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
