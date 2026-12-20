"""Собирает файлы обновления для репозитория: update/update.zip и update/update.json.
Запуск: python make_update.py <папка_с_кодом> <папка_назначения> "что нового" """
import hashlib, json, re, sys, zipfile
from pathlib import Path

src, dst, notes = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
version = re.search(r'^VERSION = "([\d.]+)"', (src / "updater.py").read_text("utf-8"), re.M).group(1)
files = ["app.py", "vod.py", "updater.py", "transcribe.py", "launcher.pyw"]
files += sorted(str(p.relative_to(src)).replace("\\", "/") for d in ("static", "models", "libs", "bin") if (src / d).is_dir() for p in (src / d).rglob("*") if p.is_file() and "__pycache__" not in p.parts)
dst.mkdir(parents=True, exist_ok=True)
with zipfile.ZipFile(dst / "update.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for f in files:
        z.write(src / f, f)
digest = hashlib.sha256((dst / "update.zip").read_bytes()).hexdigest()
(dst / "update.json").write_text(json.dumps({"version": version, "min_base": 1, "notes": notes, "sha256": digest},
                                            ensure_ascii=False, indent=2), "utf-8")
print(version, len(files), "файлов,", round((dst / "update.zip").stat().st_size / 1e6, 1), "МБ")
