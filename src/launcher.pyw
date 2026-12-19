"""Открывает Bulyonio Clips в отдельном окне."""
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def free_port():
    # После перезапуска старая копия ещё секунду держит порт: ждём, чтобы сохранить настройки.
    wait = 10 if os.environ.get("CLIPS_RESTART") else 0
    deadline = time.time() + wait
    while True:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", 8765))
                return 8765
            except OSError:
                pass
        if time.time() >= deadline:
            break
        time.sleep(0.3)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def videos_dir():
    """Папка «Видео» из Windows (учитывает перенос в OneDrive)."""
    try:
        import ctypes
        import uuid

        get = ctypes.windll.shell32.SHGetKnownFolderPath
        get.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        get.restype = ctypes.c_long
        guid = ctypes.create_string_buffer(uuid.UUID("18989B1D-99B5-455B-841C-AB7C74E4DDFC").bytes_le)
        ptr = ctypes.c_void_p()
        if get(guid, 0, None, ctypes.byref(ptr)) == 0:
            path = ctypes.wstring_at(ptr.value)
            ctypes.windll.ole32.CoTaskMemFree(ptr)
            if path:
                return Path(path)
    except Exception:
        pass
    return Path.home() / "Videos"


def message(text):
    import ctypes
    ctypes.windll.user32.MessageBoxW(None, text, "Bulyonio Clips", 0x40)


SPLASH = """<!doctype html><meta charset="utf-8"><title>Bulyonio Clips</title>
<style>
*{margin:0;box-sizing:border-box}
body{height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:22px;overflow:hidden;
  background:radial-gradient(600px 400px at 80% 100%,#3a1f6b55,transparent),radial-gradient(500px 300px at 0 0,#1d3f7a33,transparent),#0b0b0d;
  color:#ececf0;font:15px "Segoe UI Variable Text","Segoe UI",sans-serif;user-select:none}
.logo{width:104px;height:104px;border-radius:26px;background:#141417;display:flex;align-items:center;justify-content:center;
  box-shadow:0 0 0 1px #ffffff12,0 18px 50px -12px #a970ff88;animation:float 2.4s ease-in-out infinite}
.logo i{width:34px;height:62px;border:6px solid #a970ff;border-radius:10px;position:relative}
.logo i::after{content:"";position:absolute;left:5px;top:50%;margin-top:-10px;border-left:17px solid #fff;border-top:10px solid transparent;border-bottom:10px solid transparent}
h1{font-size:28px;font-weight:700;letter-spacing:.3px}h1 span{color:#a970ff}
.bar{width:220px;height:4px;border-radius:9px;background:#26262c;overflow:hidden}
.bar b{display:block;width:40%;height:100%;border-radius:9px;background:linear-gradient(90deg,#a970ff,#d8c0ff);animation:run 1.3s cubic-bezier(.45,0,.25,1) infinite}
p{color:#8b8b95;font-size:13px;margin-top:-8px}
.ds{position:fixed;bottom:22px;color:#5d5d68;font-size:12px;letter-spacing:.3px}
@keyframes run{from{transform:translateX(-110%)}to{transform:translateX(260%)}}
@keyframes float{50%{transform:translateY(-6px)}}
</style>
<div class="logo"><i></i></div><h1>Bulyonio <span>Clips</span></h1><div class="bar"><b></b></div><p>Запускаю редактор…</p><div class="ds">DS: socialmelancholy</div>"""


def start_server():
    """Поднимает сервер редактора, возвращает адрес."""
    port = free_port()
    os.environ["CLIPS_PORT"] = str(port)
    os.environ["CLIPS_OUTPUT"] = str(videos_dir() / "Bulyonio Clips")
    sys.path.insert(0, str(ROOT))
    import app

    app.cleanup()
    threading.Thread(target=app.app.run, args=("127.0.0.1", port),
                     kwargs={"threaded": True}, daemon=True).start()
    for _ in range(150):   # ждём, пока сервер начнёт отвечать (до 15 секунд)
        with socket.socket() as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    return port


def main():
    # У pythonw нет консоли: всё пишем в журнал.
    log = open(ROOT / "log.txt", "w", encoding="utf-8", buffering=1)
    sys.stdout = sys.stderr = log
    os.environ["CLIPS_LAUNCHER"] = "1"
    state = {}

    def failed():
        """Не запустилось после обновления: вернуть прошлую версию и открыть заново."""
        try:
            sys.path.insert(0, str(ROOT))
            import updater
            if (ROOT / "update.pending").exists() and updater.rollback():
                subprocess.Popen([sys.executable, str(ROOT / "launcher.pyw")], cwd=str(ROOT), close_fds=True)
                return True
        except Exception:
            traceback.print_exc()
        return False

    def boot(window):
        # Идёт в фоне, пока в окне крутится заставка.
        try:
            state["port"] = start_server()
            window.load_url(f"http://127.0.0.1:{state['port']}")
            try:
                import updater
                updater.confirm_started()
            except Exception:
                pass
        except Exception:
            traceback.print_exc()
            if not failed():
                message("Программа не запустилась. Пришлите файл:\n" + str(ROOT / "log.txt"))
            window.destroy()

    try:
        import webview

        window = webview.create_window("Bulyonio Clips", html=SPLASH, width=1440, height=900,
                                       min_size=(1100, 700), background_color="#0b0b0d")
        storage = ROOT / "profile"   # здесь хранятся настройки и тема
        webview.start(boot, window, gui="edgechromium", private_mode=False, storage_path=str(storage))
        return
    except Exception:
        traceback.print_exc()

    # Запасной путь: обычный браузер.
    try:
        port = state.get("port") or start_server()
    except Exception:
        traceback.print_exc()
        if failed():
            return
        message("Программа не запустилась. Пришлите файл:\n" + str(ROOT / "log.txt"))
        return
    import webbrowser

    webbrowser.open(f"http://127.0.0.1:{port}")
    message("Редактор открыт в браузере.\nНажмите OK, когда закончите, чтобы закрыть программу.")


if __name__ == "__main__":
    main()
