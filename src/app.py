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

from flask import Flask, abort, jsonify, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

import updater
import vod

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
OUTPUT = Path(os.environ.get("CLIPS_OUTPUT") or ROOT / "Готовые ролики")
PORT = int(os.environ.get("CLIPS_PORT", "8765"))
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

WORK.mkdir(exist_ok=True)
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
    url = (request.get_json(silent=True) or {}).get("url", "").strip()
    if url and "://" not in url:
        url = "https://" + url
    if not url:
        return jsonify(error="Вставь ссылку на клип Twitch."), 400
    if not is_twitch(url) or not re.search(r"clips\.twitch\.tv/|/clip/", url):
        return jsonify(error=f"Это не ссылка на клип Twitch:\n{url[:150]}\n\nНужна такая: "
                             "https://clips.twitch.tv/… или twitch.tv/канал/clip/…"), 400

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


def vod_error(e):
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
        with yt_dlp.YoutubeDL({"quiet": True, "noprogress": True, "noplaylist": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        streams = vod.pick_streams(info)
    except Exception as e:
        raise RuntimeError(vod_error(e))
    if not streams.get("duration"):
        raise RuntimeError("Не удалось узнать длину записи. Возможно, это идущий сейчас эфир: нужна уже готовая запись.")
    streams["id"] = vid
    STREAMS[vid] = (time.time(), streams)
    return streams


def vod_url_from(data):
    url = (data.get("url") or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    if not url or not is_twitch(url) or not vod.vod_id_from_url(url):
        raise ValueError("Это не ссылка на запись (VOD) Twitch.\n\nНужна такая: "
                         "https://www.twitch.tv/videos/1234567890")
    return url


@app.post("/api/vod/info")
def vod_info():
    data = request.get_json(silent=True) or {}
    try:
        url = vod_url_from(data)
        s = get_streams(url, fresh=True)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except RuntimeError as e:
        return jsonify(error=str(e)), 400
    return jsonify(id=s["id"], title=s["title"], duration=s["duration"], uploader=s["uploader"],
                   thumbnail=s["thumbnail"], url=url)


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
    except (TypeError, ValueError):
        return jsonify(error="Неверные настройки поиска"), 400
    use_chat = bool(data.get("chat", True))
    speech = data.get("speech") if isinstance(data.get("speech"), dict) else None

    def work(job):
        job["message"] = "Открываю запись…"
        streams = get_streams(url)
        duration = float(streams["duration"])
        vid = streams["id"]
        broken = threading.Event()
        cancelled = lambda: bool(job.get("cancel")) or broken.is_set()
        prog = {"chat": 0.0, "audio": 0.0}
        notes = []
        chat_on = [False]

        def update():
            parts = [prog["audio"]] + ([prog["chat"]] if chat_on[0] else [])
            job["progress"] = min(95, int(sum(parts) / len(parts) * 95))
            job["message"] = "Слушаю звук" + (" и читаю чат" if chat_on[0] else "") + "… " + \
                f"звук {int(prog['audio'] * 100)}%" + (f", чат {int(prog['chat'] * 100)}%" if chat_on[0] else "")

        chat = None
        method = None
        if use_chat:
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
            chunks = len(range(0, int(duration) + 1, 900))
            marks = {a: 0.0 for a in range(0, int(duration) + 1, 900)}

            def chat_progress(frac, a):
                marks[a] = frac
                prog["chat"] = sum(marks.values()) / chunks
                update()
            chat_future = pool.submit(vod.read_chat, vid, duration, method, chat_progress, cancelled)

        def audio_progress(frac):
            prog["audio"] = frac
            update()
        model = MODELS / "yamnet.tflite"
        ai, ai_why = vod.load_yamnet(model)
        if not ai:
            notes.append("Нейросеть для распознавания смеха в голосе недоступна (" + str(ai_why) +
                         "). Поиск идёт по громкости и чату, это грубее.")
        try:
            db, br, yam = vod.read_audio(FFMPEG, streams["audio"], duration, audio_progress, cancelled,
                                         model if ai else None)
            if chat_future:
                chat = chat_future.result()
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
        job["message"] = "Выбираю лучшие моменты…"
        job["progress"] = 96
        res = vod.analyze(db, br, yam, chat, mode, length, int(count * 2) if speech else count)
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
        enc = ["-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(out)]
        job["message"] = "Вырезаю момент из записи…"
        for attempt in range(2):
            try:
                run_ffmpeg([*vod.cut_args(streams["video"], a, b), *enc], job, b - a)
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
