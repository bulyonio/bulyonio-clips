"""Bulyonio Clips: локальный редактор нарезок из клипов Twitch."""
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from urllib.parse import urlparse

import numpy as np

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

import updater
import vod

ROOT = Path(__file__).resolve().parent
if (ROOT / "libs").is_dir():          # дополнительные пакеты (например, решатель задач YouTube для yt-dlp)
    sys.path.insert(0, str(ROOT / "libs"))
WORK = ROOT / "work"
OUTPUT = Path(os.environ.get("CLIPS_OUTPUT") or ROOT / "Готовые ролики")
PORT = int(os.environ.get("CLIPS_PORT", "8765"))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

CACHE = ROOT / "cache"                 # прочитанный звук и чат записей: смена настроек поиска считается мгновенно
WORK.mkdir(exist_ok=True)
CACHE.mkdir(exist_ok=True)
OUTPUT.mkdir(parents=True, exist_ok=True)


def find_ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        exe = shutil.which("ffmpeg")
        if not exe:
            sys.exit("Не найден ffmpeg. Запустите программу через start.bat.")
        return exe


FFMPEG = find_ffmpeg()
app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 ** 3
app.config["MAX_FORM_MEMORY_SIZE"] = 20 * 1024 ** 2
app.config["MAX_FORM_PARTS"] = 30000
JOBS = {}
CLIPS = {}


# ---------- служебное ----------

@app.before_request
def only_local():
    # Чтобы посторонние сайты в браузере не могли управлять программой.
    if request.host not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
        abort(403)
    if request.method == "POST" and request.headers.get("X-Clips") != "1":
        abort(403)


@app.errorhandler(Exception)
def on_error(e):
    # Интерфейс ждёт JSON, а не html-страницу с ошибкой.
    if isinstance(e, HTTPException):
        return jsonify(error=e.description or e.name), e.code
    import traceback
    traceback.print_exc()
    return jsonify(error="Внутренняя ошибка: " + str(e)[-300:]), 500


def clean_error(e):
    return re.sub(r"\x1b\[[0-9;]*m", "", str(e))


# ---------- загрузка через yt-dlp (общие настройки) и YouTube ----------

BROWSERS = ("firefox", "edge", "chrome", "brave", "opera")
COOKIES = [None]            # из какого браузера брать вход в YouTube (если сайт просит войти)
YT_MAX = 1800               # самый длинный кусок YouTube, который открываем в редакторе, секунд
YT_FORMAT = ("bv*[vcodec^=avc1][height<=1080]+ba[acodec^=mp4a]/bv*[height<=1080]+ba/"
             "b[height<=1080]/b")


DENO_URL = "https://github.com/denoland/deno/releases/latest/download/deno-x86_64-pc-windows-msvc.zip"


def ensure_js(job=None):
    """YouTube просит JavaScript-движок (Deno). Если его нет рядом с программой, один раз скачиваем
    официальную сборку с GitHub и проверяем контрольную сумму."""
    exe = ROOT / "bin" / "deno.exe"
    if os.name != "nt" or exe.is_file():
        return
    import hashlib
    import urllib.request
    import zipfile
    if job is not None:
        job["message"] = "Скачиваю движок для YouTube (около 45 МБ, один раз)…"
    (ROOT / "bin").mkdir(exist_ok=True)
    tmp = WORK / f"deno_{uuid.uuid4().hex[:8]}.zip"
    try:
        def get(url):
            return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "BulyonioClips"}),
                                          timeout=60)
        want = re.search(r"\b[0-9a-fA-F]{64}\b", get(DENO_URL + ".sha256sum").read().decode("utf-8", "replace"))
        if not want:
            raise RuntimeError("не удалось получить контрольную сумму")
        h = hashlib.sha256()
        with get(DENO_URL) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                got += len(chunk)
                if job is not None and total:
                    job["progress"] = int(got / total * 100)
        if h.hexdigest().lower() != want.group(0).lower():
            raise RuntimeError("контрольная сумма не совпала")
        with zipfile.ZipFile(tmp) as z:
            if "deno.exe" not in z.namelist():
                raise RuntimeError("в архиве нет deno.exe")
            with z.open("deno.exe") as src, open(exe.with_suffix(".part"), "wb") as dst:
                shutil.copyfileobj(src, dst)
        exe.with_suffix(".part").replace(exe)
    except Exception as e:
        exe.with_suffix(".part").unlink(missing_ok=True)
        raise RuntimeError("Не получилось скачать движок для YouTube (" + clean_error(e)[-120:] +
                           "). Проверь интернет или VPN и попробуй ещё раз.")
    finally:
        tmp.unlink(missing_ok=True)
        if job is not None:
            job["progress"] = 0


def remember_cookies(data):
    c = data.get("cookies") if isinstance(data, dict) else None
    COOKIES[0] = c if c in BROWSERS else None


def js_runtimes():
    """Движок JavaScript для YouTube: свой из папки bin или тот, что есть в системе."""
    found = {}
    for name, exe in (("deno", "deno.exe"), ("quickjs", "qjs.exe"), ("node", "node.exe")):
        if (ROOT / "bin" / exe).is_file():
            found[name] = {"path": str(ROOT / "bin" / exe)}
    return {**found, "deno": found.get("deno", {})} if found else None


def use_ffmpeg():
    # yt-dlp проверяет «есть ли ffmpeg» мимо параметра ffmpeg_location,
    # поэтому путь надо положить в его внутреннюю переменную (в каждом потоке свою).
    try:
        from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor
        FFmpegPostProcessor._ffmpeg_location.set(FFMPEG)
    except Exception:
        pass


def ydl_opts(extra=None):
    use_ffmpeg()
    opts = {"quiet": True, "noprogress": True, "noplaylist": True, "ffmpeg_location": FFMPEG,
            "socket_timeout": 30, "retries": 5, "fragment_retries": 5}
    rt = js_runtimes()
    if rt:
        opts["js_runtimes"] = rt
    if COOKIES[0]:
        opts["cookiesfrombrowser"] = (COOKIES[0],)
    opts.update(extra or {})
    return opts


def is_youtube(url):
    u = urlparse(url)
    return u.scheme in ("http", "https") and vod.is_youtube_url(url)


def youtube_error(e):
    text = clean_error(e)
    low = text.lower()
    if "not a bot" in low or "sign in to confirm" in low or "cookies" in low and "sign in" in low:
        return ("YouTube просит подтвердить, что ты не робот. Открой настройки, в блоке «Вход в YouTube» "
                "выбери браузер, в котором ты залогинен на YouTube (лучше Firefox), и попробуй снова.")
    if "private video" in low:
        return "Это приватное видео, скачать его нельзя."
    if "members-only" in low or "members only" in low or "join this channel" in low:
        return "Видео только для участников канала, скачать его нельзя."
    if "age" in low and ("restricted" in low or "confirm your age" in low or "inappropriate" in low):
        return ("Видео с возрастным ограничением: YouTube отдаёт его только залогиненным. "
                "В настройках выбери браузер, где ты вошёл в YouTube.")
    if "live event will begin" in low or "premieres in" in low:
        return "Эфир или премьера ещё не началась. Подожди и открой ссылку позже."
    if "is live" in low or "live stream" in low and "ended" not in low:
        return "Это идущий сейчас прямой эфир. Дождись, когда он закончится и появится запись."
    if "video unavailable" in low or "has been removed" in low or "no longer available" in low \
            or "does not exist" in low or "unavailable" in low:
        return "Видео недоступно: его удалили, закрыли или оно недоступно в твоей стране."
    if any(k in low for k in ("getaddrinfo", "timed out", "connection", "urlopen", "ssl", "proxy",
                              "unable to download", "network")):
        return "Нет связи с YouTube. Проверь интернет или VPN и попробуй ещё раз."
    if "requested format is not available" in low or "javascript" in low or "challenge" in low \
            or "nsig" in low or "player" in low:
        return ("YouTube изменил защиту, и загрузчик не смог получить видео. Нажми «Обновить загрузчик» "
                "в настройках, перезапусти программу и попробуй ещё раз.\n\n" + text[-200:])
    return ("Не получилось открыть видео на YouTube. Нажми «Обновить загрузчик» в настройках: "
            "YouTube часто меняет правила.\n\n" + text[-300:])


def watch_url(raw):
    """Приводит ссылку к нормальному виду; ValueError с понятным текстом, если это не видео."""
    url = (raw or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    if not url or not is_youtube(url) or not vod.vod_id_from_url(url):
        raise ValueError("Это не ссылка на видео YouTube.\n\nНужна такая: https://www.youtube.com/watch?v=… "
                         "или https://youtu.be/…")
    return url


@app.post("/api/yt/info")
def yt_info():
    data = request.get_json(silent=True) or {}
    remember_cookies(data)
    try:
        url = watch_url(data.get("url"))
    except ValueError as e:
        return jsonify(error=str(e)), 400

    def work(job):
        import yt_dlp
        ensure_js(job)
        job["message"] = "Открываю видео…"
        try:
            with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as e:
            raise RuntimeError(youtube_error(e))
        if info.get("is_live"):
            raise RuntimeError(youtube_error("is live"))
        return {"id": info.get("id"), "title": info.get("title") or "YouTube", "duration": info.get("duration"),
                "uploader": info.get("uploader"), "thumbnail": info.get("thumbnail"), "max": YT_MAX}
    return start_job(work)


def load_youtube(job, url, start, end):
    import yt_dlp
    from yt_dlp.utils import download_range_func
    folder = new_folder()
    ensure_js(job)
    job["message"] = "Открываю видео…"
    ranged = end is not None
    if ranged:
        if start is None or not (0 <= start < end):
            raise RuntimeError("Неверный отрезок: «от» должно быть меньше «до».")
        if end - start > YT_MAX:
            raise RuntimeError(f"Отрезок слишком длинный: можно не больше {YT_MAX // 60} минут за раз.")

    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if d["status"] == "downloading" and total:
            job["progress"] = int(d["downloaded_bytes"] / total * 100)

    opts = ydl_opts({"outtmpl": str(folder / "source.%(ext)s"), "format": YT_FORMAT,
                     "merge_output_format": "mp4", "progress_hooks": [hook]})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info.get("is_live"):
                raise RuntimeError(youtube_error("is live"))
            dur = info.get("duration") or 0
            if not ranged and dur > YT_MAX:
                raise RuntimeError(f"Видео длинное ({int(dur // 60)} мин). Выбери отрезок до {YT_MAX // 60} минут "
                                   "или нарежь его во вкладке VOD.")
            if ranged:
                if dur and start >= dur:
                    raise RuntimeError("Начало отрезка позже конца видео.")
                end = min(end, dur) if dur else end
                ydl.params["download_ranges"] = download_range_func(None, [(start, end)])
                ydl.params["force_keyframes_at_cuts"] = True
                job["message"] = "Скачиваю отрезок…"
            else:
                job["message"] = "Скачиваю видео…"
            ydl.process_ie_result(info, download=True)
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(youtube_error(e))
    files = [p for p in folder.glob("source.*") if p.suffix not in (".part", ".ytdl")]
    if not files:
        raise RuntimeError("YouTube не отдал файл видео.")
    title = info.get("title") or "YouTube"
    return register(folder, max(files, key=lambda p: p.stat().st_size), title, job)


def start_job(fn):
    job_id = uuid.uuid4().hex[:12]
    job = JOBS[job_id] = {"state": "run", "progress": 0, "message": "", "result": None}

    def runner():
        try:
            job["result"] = fn(job)
            job["state"] = "done"
        except Exception as e:
            job["state"] = "error"
            job["message"] = clean_error(e)[-600:]

    threading.Thread(target=runner, daemon=True).start()
    return jsonify(job=job_id)


def probe(path):
    out = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True,
                         text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW).stderr
    video = re.search(r"Stream #.*Video: (\w+)[^\n]*?(\d{2,5})x(\d{2,5})", out)
    dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", out)
    if not video or not dur:
        raise RuntimeError("Не получилось прочитать видео из этого файла.")
    audio = re.search(r"Stream #.*Audio: (\w+)", out)
    rate = re.search(r"Stream #.*Video:[^\n]*?([\d.]+) fps", out)
    h, m, s = dur.groups()
    return {"vcodec": video[1], "width": int(video[2]), "height": int(video[3]),
            "duration": int(h) * 3600 + int(m) * 60 + float(s),
            "acodec": audio[1] if audio else None, "fps": float(rate[1]) if rate else 30.0}


def run_ffmpeg(args, job=None, duration=None):
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-nostats",
           "-progress", "pipe:1", *args]
    log = WORK / f"ffmpeg_{uuid.uuid4().hex[:8]}.log"
    with open(log, "wb") as err:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, text=True,
                             creationflags=NO_WINDOW)
        for line in p.stdout:
            if job is not None and duration and line.startswith("out_time_us="):
                value = line.split("=", 1)[1].strip()
                if value.isdigit():
                    job["progress"] = min(99, int(int(value) / 1e6 / duration * 100))
        p.wait()
    text = log.read_text("utf-8", "replace")
    log.unlink(missing_ok=True)
    if p.returncode:
        raise RuntimeError("Ошибка ffmpeg: " + text[-500:])


def register(folder, source, title, job=None):
    info = probe(source)
    playable = (source.suffix.lower() in (".mp4", ".mov", ".m4v") and info["vcodec"] == "h264"
                and info["acodec"] in (None, "aac", "mp3"))
    if not playable:
        if job is not None:
            job["message"] = "Конвертирую в формат, который открывается в браузере…"
        converted = folder / "converted.mp4"
        run_ffmpeg(["-i", str(source), "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", str(converted)], job, info["duration"])
        source = converted
        info = probe(source)
    clip_id = folder.name
    CLIPS[clip_id] = {"path": source, "title": title, **info}
    return {"id": clip_id, "title": title, "duration": info["duration"],
            "audio": bool(info["acodec"]), "fps": info["fps"]}


def new_folder():
    folder = WORK / uuid.uuid4().hex[:12]
    folder.mkdir()
    return folder


def get_clip(clip_id):
    clip = CLIPS.get(clip_id)
    if not clip:
        abort(404, "Клип не найден, загрузите его заново.")
    return clip


# ---------- маршруты ----------

@app.get("/")
def index():
    return send_file(ROOT / "static" / "index.html", max_age=0)


@app.get("/fonts/<path:name>")
def fonts(name):
    return send_from_directory(ROOT / "static" / "fonts", name, max_age=86400)


@app.get("/api/job/<job_id>")
def job_status(job_id):
    return jsonify(JOBS.get(job_id) or {"state": "error", "message": "Задача не найдена"})


def is_twitch(url):
    u = urlparse(url)
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and (host == "twitch.tv" or host.endswith(".twitch.tv"))


def load_error(e):
    text = clean_error(e)
    low = text.lower()
    if any(k in low for k in ("getaddrinfo", "timed out", "connection", "urlopen", "ssl", "proxy")):
        return "Нет связи с Twitch. Проверь интернет или VPN и попробуй ещё раз."
    if "404" in low or "not found" in low or "does not exist" in low:
        return "Клип не найден: возможно, его удалили, или ссылка скопирована не полностью."
    return ("Не получилось скачать клип. Если ссылка точно верная, нажми «Обновить загрузчик» "
            "ниже: Twitch иногда меняет правила.\n\n" + text[-300:])


@app.get("/api/version")
def version():
    return jsonify(updater.info())


@app.post("/api/update/check")
def update_check():
    try:
        return jsonify(updater.check())
    except Exception as e:
        return jsonify(error=str(e)), 200


@app.post("/api/update/apply")
def update_apply():
    return start_job(updater.apply)


@app.post("/api/update/rollback")
def update_rollback():
    if not updater.rollback():
        return jsonify(error="Нет сохранённой прошлой версии."), 400
    return jsonify(ok=True, restart=os.environ.get("CLIPS_LAUNCHER") == "1")


@app.post("/api/restart")
def restart():
    if os.environ.get("CLIPS_LAUNCHER") != "1":
        return jsonify(error="Закрой программу и открой её снова."), 400
    updater.restart()
    return jsonify(ok=True)


@app.get("/api/log")
def read_log():
    # Для отправки автору, если что-то сломалось.
    text = ""
    try:
        text = (ROOT / "log.txt").read_text(encoding="utf-8", errors="replace")[-12000:]
    except OSError:
        pass
    import platform
    head = f"Bulyonio Clips {updater.VERSION}, {platform.platform()}\n"
    return jsonify(text=head + text)


@app.post("/api/update-ytdlp")
def update_ytdlp():
    def work(job):
        job["message"] = "Обновляю загрузчик клипов (нужен интернет)…"
        p = subprocess.run([console_python(), "-m", "pip", "install", "-U", "yt-dlp",
                            "--disable-pip-version-check", "--default-timeout=30", "--retries", "3"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           creationflags=NO_WINDOW, timeout=300)
        if p.returncode:
            raise RuntimeError("Не получилось обновить. Проверь интернет.\n" + (p.stderr or p.stdout)[-300:])
        return {}
    return start_job(work)


@app.post("/api/load")
def load():
    data = request.get_json(silent=True) or {}
    remember_cookies(data)
    url = str(data.get("url", "")).strip()
    if url and "://" not in url:
        url = "https://" + url
    if not url:
        return jsonify(error="Вставь ссылку на клип Twitch или видео YouTube."), 400
    if is_youtube(url):
        try:
            url = watch_url(url)
            start, end = (None if data.get(k) in (None, "") else float(data[k]) for k in ("start", "end"))
        except ValueError as e:
            return jsonify(error=str(e)), 400
        return start_job(lambda job: load_youtube(job, url, start, end))
    if not is_twitch(url) or not re.search(r"clips\.twitch\.tv/|/clip/", url):
        return jsonify(error=f"Это не ссылка на клип Twitch или видео YouTube:\n{url[:150]}\n\nНужна такая: "
                             "https://clips.twitch.tv/… или twitch.tv/канал/clip/… или youtube.com/watch?v=…"), 400

    def work(job):
        import yt_dlp
        folder = new_folder()

        def hook(d):
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if d["status"] == "downloading" and total:
                job["progress"] = int(d["downloaded_bytes"] / total * 100)

        job["message"] = "Скачиваю клип…"
        opts = {"outtmpl": str(folder / "source.%(ext)s"), "format": "best", "quiet": True,
                "noprogress": True, "noplaylist": True, "progress_hooks": [hook]}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
        except Exception as e:
            raise RuntimeError(load_error(e))
        files = [p for p in folder.glob("source.*") if p.suffix != ".part"]
        if not files:
            raise RuntimeError("Twitch не отдал файл клипа.")
        return register(folder, files[0], info.get("title") or "clip", job)

    return start_job(work)


@app.post("/api/upload")
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify(error="Файл не выбран"), 400
    folder = new_folder()
    suffix = Path(f.filename).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", suffix):
        suffix = ".mp4"
    source = folder / ("source" + suffix)
    f.save(source)
    title = Path(f.filename).stem
    return start_job(lambda job: register(folder, source, title, job))


# ---------- VOD: поиск моментов и нарезка ----------

STREAMS = {}
MODELS = ROOT / "models"


def vod_error(e, url=""):
    if vod.is_youtube_url(url):
        return youtube_error(e)
    text = clean_error(e)
    low = text.lower()
    if "subscriber" in low or "sub-only" in low or "subscribers" in low:
        return "Эта запись только для подписчиков канала, скачать её нельзя."
    if any(k in low for k in ("getaddrinfo", "timed out", "connection", "urlopen", "ssl", "proxy")):
        return "Нет связи с Twitch. Проверь интернет или VPN и попробуй ещё раз."
    if "404" in low or "not found" in low or "does not exist" in low or "unavailable" in low:
        return ("Запись не найдена. Twitch хранит записи эфиров недолго (обычно 7–60 дней), "
                "возможно, её уже удалили.")
    return ("Не получилось открыть запись. Если ссылка точно верная, нажми «Обновить загрузчик» "
            "в настройках: Twitch иногда меняет правила.\n\n" + text[-300:])


def get_streams(url, fresh=False):
    vid = vod.vod_id_from_url(url)
    hit = STREAMS.get(vid)
    if hit and not fresh and time.time() - hit[0] < 1200:
        return hit[1]
    import yt_dlp
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = ydl.extract_info(url, download=False)
        streams = vod.pick_streams(info)
    except Exception as e:
        raise RuntimeError(vod_error(e, url))
    if streams.get("live"):
        raise RuntimeError("Это идущий сейчас прямой эфир: нужна уже готовая запись.")
    if not streams.get("duration"):
        raise RuntimeError("Не удалось узнать длину записи. Возможно, это идущий сейчас эфир: нужна уже готовая запись.")
    streams["id"] = vid
    streams["source"] = "youtube" if vod.is_youtube_url(url) else "twitch"
    STREAMS[vid] = (time.time(), streams)
    return streams


def vod_url_from(data):
    remember_cookies(data)
    url = (data.get("url") or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    ok = url and (is_youtube(url) or is_twitch(url)) and vod.vod_id_from_url(url)
    if not ok:
        raise ValueError("Это не ссылка на запись Twitch или видео YouTube.\n\nНужна такая: "
                         "https://www.twitch.tv/videos/1234567890 или https://www.youtube.com/watch?v=…")
    return url


@app.post("/api/vod/info")
def vod_info():
    data = request.get_json(silent=True) or {}
    try:
        url = vod_url_from(data)
        if is_youtube(url):
            ensure_js()
        s = get_streams(url, fresh=True)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except RuntimeError as e:
        return jsonify(error=str(e)), 400
    return jsonify(id=s["id"], title=s["title"], duration=s["duration"], uploader=s["uploader"],
                   thumbnail=s["thumbnail"], url=url, source=s["source"], crowd=bool(s.get("heatmap")))


# ---------- кэш: прочитанный звук и чат записи ----------

def cache_key(*parts):
    import hashlib
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:20]


def cache_prune(keep=16, days=14):
    files = sorted(CACHE.glob("*.npz"), key=lambda p: p.stat().st_mtime, reverse=True)
    for i, p in enumerate(files):
        if i >= keep or time.time() - p.stat().st_mtime > days * 86400:
            p.unlink(missing_ok=True)


def audio_cache_load(key):
    try:
        with np.load(CACHE / f"a_{key}.npz", allow_pickle=False) as z:
            return z["db"], z["br"], (z["yam"] if "yam" in z.files else None)
    except Exception:
        return None


def audio_cache_save(key, db, br, yam):
    try:
        np.savez_compressed(CACHE / f"a_{key}.npz", db=db, br=br, **({"yam": yam} if yam is not None else {}))
        cache_prune()
    except Exception:
        pass


def chat_cache_load(key):
    try:
        with np.load(CACHE / f"c_{key}.npz", allow_pickle=False) as z:
            total, failed, ranges = (int(v) for v in z["meta"])
            return {"msgs": z["msgs"], "laugh": z["laugh"], "react": z["react"], "loud": z["loud"],
                    "sync": z["sync"], "total": total, "failed": failed, "ranges": ranges}
    except Exception:
        return None


def chat_cache_save(key, chat):
    try:
        np.savez_compressed(CACHE / f"c_{key}.npz", msgs=chat["msgs"], laugh=chat["laugh"], react=chat["react"],
                            loud=chat["loud"], sync=chat["sync"],
                            meta=np.array([chat["total"], chat["failed"], chat["ranges"]]))
        cache_prune()
    except Exception:
        pass


@app.post("/api/vod/analyze")
def vod_analyze():
    data = request.get_json(silent=True) or {}
    try:
        url = vod_url_from(data)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    mode = data.get("mode") if data.get("mode") in ("funny", "hype", "mix") else "funny"
    try:
        length = min(120, max(15, float(data.get("length", 40))))
        count = min(40, max(1, int(data.get("count", 10))))
        part = tuple(None if data.get(k) in (None, "") else float(data[k]) for k in ("from", "to"))
    except (TypeError, ValueError):
        return jsonify(error="Неверные настройки поиска"), 400
    use_chat = bool(data.get("chat", True))
    speech = data.get("speech") if isinstance(data.get("speech"), dict) else None

    def work(job):
        if is_youtube(url):
            ensure_js(job)
        job["message"] = "Открываю запись…"
        streams = get_streams(url)
        duration = float(streams["duration"])
        vid = streams["id"]
        t0 = min(max(0.0, part[0] or 0.0), duration)
        t1 = min(duration, part[1]) if part[1] else duration
        if t1 - t0 < 120:
            raise RuntimeError("Выбранная часть записи слишком короткая: нужно хотя бы 2 минуты.")
        window = None if (t0 <= 1 and t1 >= duration - 1) else (t0, t1)
        broken = threading.Event()
        cancelled = lambda: bool(job.get("cancel")) or broken.is_set()
        prog = {"chat": 0.0, "audio": 0.0}
        notes = []
        chat_on = [False]
        has_ai = (MODELS / "yamnet.tflite").is_file()
        model = MODELS / "yamnet.tflite"

        def update():
            parts = [prog["audio"]] + ([prog["chat"]] if chat_on[0] else [])
            job["progress"] = min(95, int(sum(parts) / len(parts) * 95))
            job["message"] = "Слушаю звук" + (" и читаю чат" if chat_on[0] else "") + "… " + \
                f"звук {int(prog['audio'] * 100)}%" + (f", чат {int(prog['chat'] * 100)}%" if chat_on[0] else "")

        a_key = cache_key("a", vid, int(t0), int(t1), int(has_ai))
        c_key = cache_key("c", vid, int(t0), int(t1))
        cached_audio = audio_cache_load(a_key)
        chat = None
        is_yt = streams.get("source") == "youtube"
        cached_chat = chat_cache_load(c_key) if (use_chat and not is_yt) else None
        method = None
        if use_chat and not is_yt and cached_chat is None:
            method, why = vod.probe_chat(vid)
            if method:
                chat_on[0] = True
            else:
                notes.append("Чат записи не загрузился (" + why + "). Без чата смешное находится заметно хуже: "
                             "зрители лучше всего показывают, где было смешно. Попробуй ещё раз или обнови программу.")
        pool = ThreadPoolExecutor(2)
        chat_future = None
        if chat_on[0]:
            # доля считается по всем кускам чата, даже если часть ещё не началась
            starts = list(range(int(t0), int(t1) + 1, 900))
            marks = {a: 0.0 for a in starts}

            def chat_progress(frac, a):
                marks[a] = frac
                prog["chat"] = sum(marks.values()) / len(starts)
                update()
            chat_future = pool.submit(vod.read_chat, vid, duration, method, chat_progress, cancelled, 6, 900, (t0, t1))

        def audio_progress(frac):
            prog["audio"] = frac
            update()
        ai, ai_why = (True, None) if cached_audio else vod.load_yamnet(model)
        if not ai and not cached_audio:
            notes.append("Нейросеть для распознавания смеха в голосе недоступна (" + str(ai_why) +
                         "). Поиск идёт по громкости и чату, это грубее.")
        used_cache = False
        try:
            if cached_audio:
                db, br, yam = cached_audio
                used_cache = True
                prog["audio"] = 1.0
                update()
            else:
                db, br, yam = vod.read_audio(FFMPEG, streams["audio"], duration, audio_progress, cancelled,
                                             model if ai else None, window=window)
                audio_cache_save(a_key, db, br, yam)
            if chat_future:
                chat = chat_future.result()
                if chat and chat["failed"] == 0 and chat["total"] >= 20:
                    chat_cache_save(c_key, chat)
            elif cached_chat is not None:
                chat = cached_chat
                used_cache = True
        except vod.Cancelled:
            raise RuntimeError("Остановлено.")
        except BaseException:
            broken.set()              # если что-то упало, чтение чата тоже останавливаем
            raise
        finally:
            pool.shutdown(wait=False)
        if chat is not None:
            if chat["total"] < 20:
                notes.append("В чате этой записи почти нет сообщений, поэтому смешное ищу только по звуку.")
                chat = None
            elif chat["failed"]:
                notes.append(f"Часть чата не загрузилась ({chat['failed']} из {chat['ranges']} кусков), "
                             "точность там ниже.")
        crowd = None
        if is_yt:
            heat = streams.get("heatmap")
            if heat:
                crowd = vod.crowd_series(heat, int(duration))
                crowd[:int(min(10, duration))] = 0          # начало видео пересматривают всегда
                notes.append("У YouTube нет чата записи. Использую «самые пересматриваемые места» как реакцию "
                             "зрителей, вместе со звуком.")
            else:
                notes.append("У этого видео нет чата и данных о пересмотрах, поэтому смешное ищется только по "
                             "звуку: это заметно грубее, чем для записей Twitch.")
        if used_cache:
            notes.append("Звук и чат этой записи уже были прочитаны раньше, поэтому поиск занял секунды.")
        if window:       # анализируем только выбранную часть, а времена потом возвращаем на место
            i0, i1 = int(t0), int(t1)
            db, br = db[i0 * 10:i1 * 10], br[i0 * 10:i1 * 10]
            yam = yam[i0 * 2:i1 * 2] if yam is not None else None
            if chat is not None:
                chat = {k: (v[i0:i1] if isinstance(v, np.ndarray) else v) for k, v in chat.items()}
            if crowd is not None:
                crowd = crowd[i0:i1]
        job["message"] = "Выбираю лучшие моменты…"
        job["progress"] = 96
        res = vod.analyze(db, br, yam, chat, mode, length, int(count * 2) if speech else count, crowd)
        if window:
            step = res["chart"]["step"] or 1
            pre, post = int(t0 / step), int(max(0, duration - t1) / step)
            for k in ("score", "audio", "chat"):
                if res["chart"][k] is not None:
                    res["chart"][k] = [0.0] * pre + res["chart"][k] + [0.0] * post
            for m in res["moments"]:
                m["start"], m["end"] = round(m["start"] + t0, 1), round(m["end"] + t0, 1)
                m["peak"] += int(t0)
                m["react"] = [m["react"][0] + t0, m["react"][1] + t0]
        moments = res["moments"]
        if speech and moments:
            try:
                moments = check_speech(job, streams, moments, speech, cancelled, duration, length)
            except RuntimeError as e:
                if str(e) == "Остановлено.":
                    raise
                notes.append("Речь распознать не удалось, поэтому границы моментов не уточнены (" +
                             str(e)[-120:].replace("\n", " ") + ").")
                moments = res["moments"]
            dropped = len(res["moments"]) - len(moments)
            if dropped:
                notes.append(f"Убрано моментов без речи: {dropped}. Из них нечего собрать в ролик.")
            moments = sorted(sorted(moments, key=lambda m: -m["score"])[:count], key=lambda m: m["start"])
        if moments:
            moments = vod.resolve_overlaps(moments)
            for i, m in enumerate(moments, 1):
                m["id"] = i
        res["moments"] = moments
        res["notes"] = notes
        res["title"] = streams["title"]
        res["uploader"] = streams.get("uploader")
        res["thumbnail"] = streams.get("thumbnail")
        res["length"] = duration
        res["chat_messages"] = chat["total"] if chat else 0
        res["id"] = vid
        res["source"] = streams.get("source")
        res["window"] = [t0, t1] if window else None
        res["cached"] = used_cache
        return res

    return start_job(work)


def check_speech(job, streams, moments, speech, cancelled, total, length):
    """Распознаёт речь вокруг каждого момента: ролик начинается с начала фразы и кончается на конце,
    выкидываются «пустые» моменты, где почти никто не говорит."""
    model = speech.get("model") if speech.get("model") in ("small", "turbo", "large", "ru", "rucs") else "small"
    lang = speech.get("lang") if speech.get("lang") in ("ru", "en") else "auto"
    if model in ("ru", "rucs") and lang != "ru":
        model = "turbo"
    # Все отрезки склеиваем в один звуковой файл (с паузами), чтобы модель загружалась один раз.
    import wave
    PAD = 12.0
    joined = WORK / f"{uuid.uuid4().hex[:12]}.wav"
    gap = b"\0" * (16000 * 2 * 2)
    spans, pos = [], 0.0
    try:
        with wave.open(str(joined), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(16000)
            for i, m in enumerate(moments):
                if cancelled():
                    raise RuntimeError("Остановлено.")
                job["message"] = f"Готовлю звук моментов: {i + 1} из {len(moments)}…"
                a, b = max(0.0, m["start"] - PAD), min(float(total), m["end"] + PAD)
                piece = WORK / f"{uuid.uuid4().hex[:12]}.wav"
                try:
                    run_ffmpeg([*vod.cut_args(streams["audio"], a, b), "-vn",
                                "-af", "highpass=f=80,lowpass=f=8000,loudnorm=I=-16:TP=-1.5:LRA=11",
                                "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(piece)])
                    with wave.open(str(piece), "rb") as w:
                        frames = w.readframes(w.getnframes())
                finally:
                    piece.unlink(missing_ok=True)
                out.writeframes(frames + gap)
                length_s = len(frames) / 32000
                spans.append((pos, a))
                pos += length_s + 2
        sub = {"message": "", "progress": 0}
        done = threading.Event()

        def mirror():      # переносим сообщения распознавания в общую задачу
            while not done.wait(1):
                job["message"] = "Слушаю речь, чтобы точно выбрать начало и конец… " + sub["message"][-60:]
                job["progress"] = 96 + int(sub["progress"] * .03)
        threading.Thread(target=mirror, daemon=True).start()
        try:
            words = transcribe(joined, model, lang, pos, sub, ())
        finally:
            done.set()
    finally:
        joined.unlink(missing_ok=True)
    keep = []
    for k, m in enumerate(moments):
        off, a = spans[k]
        nxt = spans[k + 1][0] if k + 1 < len(spans) else pos + 10
        ws = [{**w, "s": w["s"] - off + a, "e": w["e"] - off + a} for w in words if off <= w["s"] < nxt - 1]
        start, end, inside = vod.refine_moment(m, ws, total, length)
        dur = end - start
        if len(inside) < max(12, .3 * dur):     # почти никто не говорит: для ролика нет смысла
            continue
        m["start"], m["end"] = start, end
        m["words"] = len(inside)
        ph = vod.phrases(inside)
        m["hook"] = " ".join(w["w"] for w in ph[0][2])[:120] if ph else ""
        full = " ".join(w["w"] for w in inside)
        m["text"] = full if len(full) <= 260 else full[:260].rsplit(" ", 1)[0] + "…"
        keep.append(m)
    return keep


@app.post("/api/vod/cancel")
def vod_cancel():
    job = JOBS.get((request.get_json(silent=True) or {}).get("job"))
    if job:
        job["cancel"] = True
    return jsonify(ok=True)


@app.post("/api/vod/cut")
def vod_cut():
    data = request.get_json(silent=True) or {}
    try:
        url = vod_url_from(data)
        start, end = float(data["start"]), float(data["end"])
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except (KeyError, TypeError):
        return jsonify(error="Не указан отрезок."), 400
    if not (0 <= start < end) or end - start < 1:
        return jsonify(error="Отрезок указан неверно."), 400
    if end - start > 1800:
        return jsonify(error="Слишком длинный отрезок: максимум 30 минут."), 400
    save = data.get("save") is True
    title = re.sub(r"[^\w .-]", "", str(data.get("title") or "VOD"), flags=re.U).strip()[:60] or "VOD"

    def work(job):
        if is_youtube(url):
            ensure_js(job)
        job["message"] = "Открываю запись…"
        streams = get_streams(url)
        duration = float(streams["duration"])
        end2 = min(end, duration)
        pad = 0 if save else 3
        a, b = max(0.0, start - pad), min(duration, end2 + pad)
        if b - a < 1:
            raise RuntimeError("Этот отрезок за пределами записи.")
        folder = new_folder()
        out = folder / "source.mp4"
        enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
        job["message"] = "Вырезаю момент из записи…"
        for attempt in range(2):
            try:
                inputs, maps = vod.cut_inputs(streams, a, b)
                run_ffmpeg([*inputs, *maps, *enc], job, b - a)
                break
            except RuntimeError:
                if attempt:
                    raise
                streams = get_streams(url, fresh=True)   # ссылки на потоки могли устареть
        if save:
            name = f"{title} {vod.fmt_time(start).replace(':', '-')}.mp4"
            target = OUTPUT / name
            shutil.move(str(out), target)
            shutil.rmtree(folder, ignore_errors=True)
            return {"name": name, "path": str(target)}
        info = register(folder, out, f"{title} {vod.fmt_time(start)}", job)
        info["trim"] = [start - a, start - a + (end2 - start)]
        return info

    return start_job(work)


@app.get("/media/<clip_id>")
def media(clip_id):
    return send_file(get_clip(clip_id)["path"], mimetype="video/mp4", conditional=True)


@app.post("/api/subtitles")
def subtitles():
    data = request.get_json(silent=True) or {}
    clip = get_clip(data.get("id"))
    try:
        start = max(0.0, float(data["start"]))
        end = min(clip["duration"], float(data["end"]))
    except (KeyError, TypeError, ValueError):
        return jsonify(error="Неверный отрезок"), 400
    if end - start < 0.3:
        return jsonify(error="Отрезок слишком короткий"), 400
    model = data.get("model") if data.get("model") in ("small", "turbo", "large", "ru", "rucs") else "ru"
    lang = data.get("lang") if data.get("lang") in ("ru", "en") else "auto"
    if model in ("ru", "rucs") and lang != "ru":
        model = "turbo"   # русские модели хуже понимают другие языки
    clean = bool(data.get("clean", True))
    hints = [str(h).strip()[:60] for h in (data.get("hints") or []) if str(h).strip()][:40]

    def work(job):
        if not clip["acodec"]:
            raise RuntimeError("В этом видео нет звука.")
        wav = WORK / f"{uuid.uuid4().hex[:12]}.wav"
        voice = ["-af", "highpass=f=80,lowpass=f=8000,loudnorm=I=-16:TP=-1.5:LRA=11"] if clean else []
        run_ffmpeg(["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(clip["path"]),
                    "-vn", *voice, "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)])
        try:
            words = transcribe(wav, model, lang, end - start, job, hints)
        finally:
            wav.unlink(missing_ok=True)
        return [{"s": round(w["s"] + start, 3), "e": round(w["e"] + start, 3), "w": w["w"],
                 "p": w.get("p", 1)} for w in words]

    return start_job(work)


def console_python():
    # Окно программы запускается через pythonw, а распознаванию нужен обычный python.
    exe = Path(sys.executable)
    plain = exe.with_name("python.exe")
    return str(plain) if exe.name.lower() == "pythonw.exe" and plain.exists() else str(exe)


def gpu_ready():
    return (Path(sysconfig.get_paths()["purelib"]) / "nvidia" / "cublas" / "bin").is_dir()


def transcribe(wav, model, lang, duration, job, hints=()):
    """Отдельный процесс: если видеокарта не заведётся, программа не упадёт."""
    errors = ""
    options = wav.with_suffix(".json")
    options.write_text(json.dumps({"hints": list(hints)}), "utf-8")
    for device in (("cuda", "cpu") if gpu_ready() else ("cpu",)):
        job["message"] = ("Распознаю речь на видеокарте…" if device == "cuda"
                          else "Распознаю речь на процессоре (медленнее)…")
        job["message"] += " В первый раз скачивается модель, это долго."
        log = wav.with_suffix(".log")
        words, done = [], False
        with open(log, "wb") as err:
            p = subprocess.Popen(
                [console_python(), str(ROOT / "transcribe.py"), str(wav), model, lang, device,
                 str(options)],
                stdout=subprocess.PIPE, stderr=err, text=True, encoding="utf-8",
                creationflags=NO_WINDOW)
            for line in p.stdout:
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "note" in msg:
                    job["message"] = msg["note"]
                if "words" in msg:
                    words += msg["words"]
                    job["progress"] = min(99, int(msg["t"] / max(duration, 1) * 100))
                done = done or msg.get("done", False)
            p.wait()
        errors = log.read_text("utf-8", "replace")[-500:]
        log.unlink(missing_ok=True)
        if done:
            options.unlink(missing_ok=True)
            return words
    options.unlink(missing_ok=True)
    raise RuntimeError("Не получилось распознать речь: " + errors)


_gpu_encoder = None
QUALITY = {"normal": ("p5", 20, "medium", 20), "high": ("p6", 17, "slow", 17),
           "max": ("p7", 14, "slower", 14)}


def video_encoder(quality):
    """Видеокарта NVIDIA кодирует быстро, если нет, то процессор."""
    global _gpu_encoder
    if _gpu_encoder is None:
        test = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=s=640x360:d=0.1", "-c:v", "h264_nvenc", "-f", "null", "-"],
            capture_output=True, creationflags=NO_WINDOW)
        _gpu_encoder = test.returncode == 0
    preset, cq, x_preset, crf = QUALITY.get(quality, QUALITY["high"])
    if _gpu_encoder:
        return ["-c:v", "h264_nvenc", "-preset", preset, "-rc", "vbr", "-cq", str(cq), "-b:v", "0",
                "-profile:v", "high"]
    return ["-c:v", "libx264", "-preset", x_preset, "-crf", str(crf), "-profile:v", "high"]


SHARPEN = {1: "unsharp=5:5:0.6:5:5:0.0", 2: "unsharp=5:5:1.1:5:5:0.0"}


def even(v):
    return max(2, int(round(v / 2)) * 2)


def build_filter(layout, fps, sharp):
    layers = layout["layers"][:4]
    n = len(layers) + 1
    parts = [f"[0:v]fps={fps},setsar=1,split={n}" + "".join(f"[s{i}]" for i in range(n))]
    cover = "force_original_aspect_ratio=increase"
    if layout.get("blur"):
        parts.append(f"[s0]scale=270:480:{cover},crop=270:480,gblur=sigma=8,"
                     "scale=1080:1920,drawbox=color=black@0.3:t=fill,setsar=1[b0]")
    else:
        parts.append("[s0]scale=1080:1920,drawbox=color=black:t=fill,setsar=1[b0]")
    for i, layer in enumerate(layers, 1):
        c, d = layer["crop"], layer["dst"]
        cx, cy, cw, ch = (min(1.0, max(0.0, float(c[k]))) for k in ("x", "y", "w", "h"))
        parts.append(f"[s{i}]crop=iw*{cw:.6f}:ih*{ch:.6f}:iw*{cx:.6f}:ih*{cy:.6f},"
                     f"scale={even(d['w'])}:{even(d['h'])}:flags=lanczos,setsar=1"
                     f"{',' + SHARPEN[sharp] if sharp in SHARPEN else ''}[l{i}]")
        parts.append(f"[b{i - 1}][l{i}]overlay={int(round(d['x']))}:{int(round(d['y']))}[b{i}]")
    parts.append("[1:v]format=rgba[ov]")
    parts.append(f"[b{n - 1}][ov]overlay=0:0:eof_action=repeat,format=yuv420p[v]")
    return ";".join(parts)


@app.post("/api/export")
def export():
    try:
        data = json.loads(request.form["settings"])
        clip = get_clip(data.get("id"))
        start = max(0.0, float(data["start"]))
        end = min(clip["duration"], float(data["end"]))
        build_filter(data["layout"], 60 if int(data.get("fps", 30)) == 60 else 30,
                             int(data.get("sharp", 0)))
        data["timeline"] = list(data["timeline"])
    except HTTPException:
        raise
    except (KeyError, TypeError, ValueError, IndexError):
        return jsonify(error="Не удалось прочитать настройки экспорта."), 400
    if end - start < 0.5:
        return jsonify(error="Отрезок слишком короткий"), 400
    if end - start > 600:
        return jsonify(error="Отрезок длиннее 10 минут, обрежьте его."), 400

    fps = 60 if int(data.get("fps", 30)) == 60 else 30
    sharp = int(data.get("sharp", 0))
    folder = new_folder()
    frames = request.files.getlist("overlay")
    for i, f in enumerate(frames):
        f.save(folder / f"ov{i}.png")
    lines = ["ffconcat version 1.0"]
    last = 0
    for item in data["timeline"]:
        last = int(item["frame"])
        if not 0 <= last < len(frames):
            shutil.rmtree(folder, ignore_errors=True)
            abort(400, "Не все кадры текста дошли до программы, попробуй ещё раз.")
        lines += [f"file ov{last}.png", f"option framerate {fps}",
                  f"duration {int(item['frames']) / fps:.6f}"]
    lines += [f"file ov{last}.png", f"option framerate {fps}"]
    concat = folder / "overlay.txt"
    concat.write_text("\n".join(lines), "utf-8")

    volume = min(3.0, max(0.0, float(data.get("volume", 1))))
    audio_filter = f"volume={volume:.2f}"
    if data.get("normalize"):
        audio_filter = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000," + audio_filter

    def work(job):
        job["message"] = "Собираю ролик…"
        name = re.sub(r"[^\w\- ]+", "", clip["title"]).strip()[:50] or "clip"
        target = OUTPUT / f"{name} {time.strftime('%d-%m %H-%M-%S')}.mp4"

        def make_args():
            args = ["-ss", f"{start:.3f}", "-t", f"{end - start:.3f}", "-i", str(clip["path"]),
                    "-f", "concat", "-safe", "0", "-i", str(concat),
                    "-filter_complex", build_filter(data["layout"], fps, sharp), "-map", "[v]"]
            if clip["acodec"]:
                args += ["-map", "0:a:0", "-af", audio_filter, "-c:a", "aac", "-b:a", "192k"]
            return args + [*video_encoder(data.get("quality")), "-t", f"{end - start:.3f}",
                           "-movflags", "+faststart", str(target)]

        global _gpu_encoder
        try:
            try:
                run_ffmpeg(make_args(), job, end - start)
            except RuntimeError:
                if not _gpu_encoder:
                    raise
                # видеокарта не потянула: пробуем процессором
                _gpu_encoder = False
                job["message"] = "Видеокарта не справилась, собираю процессором…"
                job["progress"] = 0
                run_ffmpeg(make_args(), job, end - start)
        except Exception:
            target.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        return {"name": target.name, "path": str(target)}

    return start_job(work)


@app.get("/api/result/<name>")
def result(name):
    path = OUTPUT / Path(name).name
    if not path.is_file():
        abort(404)
    return send_file(path, mimetype="video/mp4", conditional=True)


@app.post("/api/open-folder")
def open_folder():
    if sys.platform == "win32":
        os.startfile(OUTPUT)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(OUTPUT)])
    return jsonify(ok=True)


def cleanup():
    limit = time.time() - 3 * 86400
    for item in WORK.iterdir():
        if item.stat().st_mtime < limit:
            shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink()


if __name__ == "__main__":
    cleanup()
    address = f"http://127.0.0.1:{PORT}"
    print(f"\n  Bulyonio Clips запущен: {address}\n  Не закрывайте это окно, пока работаете.\n")
    if not os.environ.get("CLIPS_NO_BROWSER"):
        threading.Timer(1.0, webbrowser.open, [address]).start()
    app.run("127.0.0.1", PORT, threaded=True)
