"""Обновления Bulyonio Clips: проверка, загрузка, проверка целостности, откат."""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
import urllib.request
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
VERSION = "1.8.0"      # версия кода (растёт с каждым обновлением)
BASE = 1               # поколение установщика (меняется, когда нужны новые библиотеки)
REPO = "bulyonio/bulyonio-clips"   # GitHub-репозиторий с обновлениями
RAW = f"https://raw.githubusercontent.com/{REPO}/main/update/"
RELEASES = f"https://github.com/{REPO}/releases/latest"   # здесь лежит полный установщик
ALLOWED = {"app.py", "transcribe.py", "launcher.pyw", "updater.py", "vod.py"}
BACKUP = ROOT / "backup"
PENDING = ROOT / "update.pending"


def fetch(url, limit):
    req = urllib.request.Request(url, headers={"User-Agent": "BulyonioClips/" + VERSION,
                                               "Accept": "application/vnd.github+json, */*"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = r.read(limit + 1)
    if len(data) > limit:
        raise RuntimeError("Файл обновления слишком большой.")
    return data


def vtuple(text):
    out = []
    for part in str(text).split("."):
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out)


def manifest():
    """Описание последнего обновления (update.json) и ссылка на архив с кодом (update.zip)."""
    try:
        stamp = "?t=" + str(int(time.time() // 60))      # чтобы не получить устаревшую копию из кэша
        m = json.loads(fetch(RAW + "update.json" + stamp, 200_000).decode("utf-8-sig"))
        m["zip_url"] = RAW + "update.zip" + stamp
        m["installer_url"] = RELEASES
        return m
    except Exception:
        raise RuntimeError("Не получилось связаться с сервером обновлений. Проверь интернет.")


def info():
    return {"version": VERSION, "base": BASE, "can_rollback": (BACKUP / "meta.json").exists()}


def check():
    m = manifest()
    latest = str(m.get("version", "0"))
    newer = vtuple(latest) > vtuple(VERSION)
    res = {"current": VERSION, "latest": latest, "notes": m.get("notes", ""), "available": newer}
    if newer and int(m.get("min_base", 1)) > BASE:
        res.update(need_full=True, installer_url=m["installer_url"])
    return res


def apply(job):
    job["message"] = "Проверяю обновление…"
    m = manifest()
    if vtuple(m.get("version", "0")) <= vtuple(VERSION):
        raise RuntimeError("У тебя уже последняя версия.")
    if int(m.get("min_base", 1)) > BASE:
        raise RuntimeError("Это обновление нужно ставить новым полным установщиком.")
    job["message"] = "Скачиваю обновление…"
    data = fetch(m["zip_url"], 80_000_000)
    if hashlib.sha256(data).hexdigest() != str(m["sha256"]).lower():
        raise RuntimeError("Файл обновления скачался повреждённым. Попробуй ещё раз.")
    z = zipfile.ZipFile(io.BytesIO(data))
    names = [n for n in z.namelist() if not n.endswith("/")]
    for n in names:
        p = PurePosixPath(n)
        if p.is_absolute() or ".." in p.parts or "\\" in n or ":" in n or not (n in ALLOWED or p.parts[0] in ("static", "models", "libs", "bin")):
            raise RuntimeError("В обновлении лишние файлы, оно не установлено: " + n)

    job["message"] = "Устанавливаю…"
    shutil.rmtree(BACKUP, ignore_errors=True)
    BACKUP.mkdir()
    for n in names:                      # копия того, что будет заменено
        src = ROOT / n
        if src.exists():
            (BACKUP / n).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, BACKUP / n)
    added = [n for n in names if not (ROOT / n).exists()]
    (BACKUP / "meta.json").write_text(json.dumps({"version": VERSION, "added": added}), encoding="utf-8")
    try:
        for n in names:
            dst = ROOT / n
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".new")
            tmp.write_bytes(z.read(n))
            os.replace(tmp, dst)
    except Exception:
        rollback()
        raise
    PENDING.write_text(json.dumps({"to": m["version"], "from": VERSION}), encoding="utf-8")
    return {"version": m["version"], "restart": os.environ.get("CLIPS_LAUNCHER") == "1"}


def rollback():
    """Возвращает файлы, которые заменило последнее обновление."""
    meta_file = BACKUP / "meta.json"
    if not meta_file.exists():
        return False
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    for f in BACKUP.rglob("*"):
        if f.is_file() and f != meta_file:
            dst = ROOT / f.relative_to(BACKUP)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, dst)
    for n in meta.get("added", []):
        (ROOT / n).unlink(missing_ok=True)
    PENDING.unlink(missing_ok=True)
    shutil.rmtree(BACKUP, ignore_errors=True)
    return True


def confirm_started():
    """Вызывается, когда после обновления программа запустилась нормально."""
    PENDING.unlink(missing_ok=True)


def restart():
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    env = dict(os.environ, CLIPS_RESTART="1")
    subprocess.Popen([sys.executable, str(ROOT / "launcher.pyw")], cwd=str(ROOT), env=env,
                     creationflags=flags, close_fds=True)
    threading.Timer(0.7, os._exit, [0]).start()
