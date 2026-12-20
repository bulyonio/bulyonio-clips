"""Автопоиск смешных и ярких моментов в VOD Twitch.

Нейросеть Google YAMNet слушает запись и находит смех, крики и речь. Чат показывает, где зрители
смеялись или писали одно и то же. Моменты выбираются там, где сходятся оба признака;
тишина и музыка без голоса отбрасываются.
"""
import json
import re
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

GQL_URL = "https://gql.twitch.tv/gql"
GQL_HASH = "b70a3591ff0f4e0313d126c6a1502d79a1c02baebb288227c582044aa76adf6a"
CLIENT_IDS = ("kimne78kx3ncx6brgo4mv6wki5h1ko", "kd1unb4b3q4t58fwlpcbzcbnm76a8fp")

SR = 16000           # частота дискретизации для анализа
FRAME = SR // 10     # кадр 100 мс
YAM_LEN = 15600      # окно нейросети YAMNet (≈1 с)
YAM_HOP = SR // 2    # шаг 0,5 с
CHAT_LAG = 4         # чат реагирует на событие примерно через 4 секунды

# группы классов YAMNet (AudioSet)
YAM_GROUPS = {"laugh": (13, 14, 15, 16, 17, 18), "shout": (6, 7, 8, 9, 10, 11),
              "speech": (0, 1, 2, 3), "music": (132, 267), "cheer": (61, 62)}
YAM_ORDER = ("laugh", "shout", "speech", "music", "cheer")


class Cancelled(Exception):
    pass


YT_ID = r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])"


def is_youtube_url(url):
    host = (re.match(r"https?://([^/?#]+)", str(url), re.I) or [None, ""])[1].lower().split(":")[0]
    return host in ("youtu.be", "youtube.com", "youtube-nocookie.com") or host.endswith(
        (".youtube.com", ".youtube-nocookie.com"))


def vod_id_from_url(url):
    """Номер записи: Twitch (число) или YouTube (yt-<11 символов>). None, если ссылка не подходит."""
    if is_youtube_url(url):
        m = re.search(r"youtu\.be/" + YT_ID, url) or \
            re.search(r"[?&]v=" + YT_ID, url) or \
            re.search(r"/(?:live|shorts|embed|v)/" + YT_ID, url)
        return "yt-" + m.group(1) if m else None
    m = re.search(r"twitch\.tv/(?:[^/?#]+/)?(?:v|video|videos)/(\d+)", url) or \
        re.search(r"[?&]video=v?(\d+)", url)
    return m.group(1) if m else None


# ---------- адреса потоков ----------

def pick_streams(info):
    """Из ответа yt-dlp берём аудио-поток (для анализа) и лучшее видео ≤1080p."""
    fmts = [f for f in (info.get("formats") or []) if f.get("url") and
            (f.get("protocol") or "").startswith(("m3u8", "http")) and "dash" not in (f.get("protocol") or "")
            and f.get("format_note") != "storyboard" and f.get("ext") != "mhtml"]
    if not fmts:
        raise RuntimeError("Сайт не отдал потоки этой записи.")
    audio = [f for f in fmts if f.get("vcodec") in (None, "none")]
    video = [f for f in fmts if f.get("vcodec") not in (None, "none")] or fmts
    if audio:
        a = audio[0]
    else:   # звук достаём из самого лёгкого видео
        a = min(video, key=lambda f: (f.get("height") or 9999, f.get("tbr") or 1e9))
    ok = [f for f in video if (f.get("height") or 0) <= 1080] or video
    v = max(ok, key=lambda f: (f.get("height") or 0, f.get("fps") or 0, f.get("tbr") or 0))

    def pack(f):
        return {"url": f["url"], "headers": f.get("http_headers") or {}, "height": f.get("height"),
                "fps": f.get("fps"), "has_audio": f.get("acodec") not in (None, "none")}
    # для самого ролика берём звук получше (у YouTube звук отдельным потоком)
    a_cut = max(audio, key=lambda f: (f.get("abr") or f.get("tbr") or 0)) if audio else a
    return {"audio": pack(a), "audio_cut": pack(a_cut), "video": pack(v), "duration": info.get("duration"),
            "title": info.get("title") or "VOD", "uploader": info.get("uploader"),
            "thumbnail": info.get("thumbnail"), "live": bool(info.get("is_live")),
            "heatmap": [(float(h["start_time"]), float(h["end_time"]), float(h["value"]))
                        for h in (info.get("heatmap") or []) if h.get("value") is not None]}


def input_args(stream):
    """Параметры ffmpeg для входа: переподключения для сети и заголовки."""
    src = stream["url"] if isinstance(stream, dict) else stream
    args = []
    if str(src).startswith("http"):
        args += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
                 "-rw_timeout", "30000000"]
        headers = stream.get("headers") if isinstance(stream, dict) else None
        if headers:
            args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    return args + ["-i", str(src)]


# ---------- звук ----------

def load_yamnet(path):
    """Нейросеть Google YAMNet: узнаёт смех, крики, речь, музыку. None, если её нет."""
    try:
        from ai_edge_litert.interpreter import Interpreter
    except Exception:
        try:
            from tflite_runtime.interpreter import Interpreter
        except Exception:
            return None, "не установлен модуль для нейросети"
    if not path or not Path(path).is_file():
        return None, "нет файла модели"
    try:
        it = Interpreter(model_path=str(path), num_threads=1)
        it.allocate_tensors()
        return it, None
    except Exception as e:
        return None, str(e)[:100]


def yam_scores(it, wave):
    """wave: float32 моно 16 кГц. Возвращает (n, 5): смех, крик, речь, музыка, овации."""
    from numpy.lib.stride_tricks import sliding_window_view as swv
    inp, out = it.get_input_details()[0], it.get_output_details()[0]
    wins = swv(wave, YAM_LEN)[::YAM_HOP]
    res = np.zeros((len(wins), len(YAM_ORDER)), np.float32)
    for i, w in enumerate(wins):
        it.set_tensor(inp["index"], np.ascontiguousarray(w, np.float32))
        it.invoke()
        p = it.get_tensor(out["index"])[0]
        for k, name in enumerate(YAM_ORDER):
            res[i, k] = p[list(YAM_GROUPS[name])].max()
    return res


def decode_chunk(ffmpeg, stream, start, dur, tick, model):
    """Декодирует кусок звука: по 100 мс считает громкость и «яркость», по 0,5 с спрашивает нейросеть."""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{start:.2f}",
           *input_args(stream), "-t", f"{dur:.2f}", "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "pipe:1"]
    err = tempfile.TemporaryFile()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err, creationflags=NO_WINDOW)
    it = load_yamnet(model)[0] if model else None
    db, br, yam, rest = [], [], [], b""
    tail = np.zeros(0, np.float32)
    try:
        while True:
            buf = p.stdout.read(FRAME * 2 * 300)
            if not buf:
                break
            buf = rest + buf
            n = len(buf) // (FRAME * 2)
            rest = buf[n * FRAME * 2:]
            if not n:
                continue
            x = np.frombuffer(buf[:n * FRAME * 2], dtype="<i2").astype(np.float32) / 32768
            fr = x.reshape(n, FRAME)
            pw = (fr * fr).mean(1)
            d = np.diff(fr, axis=1)
            db.append(10 * np.log10(pw + 1e-10))
            br.append(np.clip((d * d).mean(1) / (pw + 1e-10), 0, 4))
            if it is not None:
                tail = np.concatenate([tail, x])
                if len(tail) >= YAM_LEN:
                    k = (len(tail) - YAM_LEN) // YAM_HOP + 1
                    yam.append(yam_scores(it, tail[:(k - 1) * YAM_HOP + YAM_LEN]))
                    tail = tail[k * YAM_HOP:]
            tick(n / 10)
    finally:
        p.stdout.close()
        p.wait()
    err.seek(0)
    msg = err.read().decode("utf-8", "replace")[-300:]
    err.close()
    z = np.zeros(0, np.float32)
    return (np.concatenate(db) if db else z, np.concatenate(br) if br else z,
            np.concatenate(yam) if yam else np.zeros((0, len(YAM_ORDER)), np.float32), msg)


def read_audio(ffmpeg, stream, duration, progress, cancelled, model=None, workers=4, chunk=600, window=None):
    """window=(от, до) в секундах: читаем только эту часть записи, остальное остаётся тишиной."""
    t0, t1 = window if window else (0, duration)
    t0, t1 = max(0.0, float(t0)), min(float(duration), float(t1))
    total = int(duration * 10)
    db = np.full(total, -100, np.float32)
    br = np.zeros(total, np.float32)
    yam = np.zeros((int(duration * 2) + 2, len(YAM_ORDER)), np.float32) if model else None
    done = [0.0]
    lock = threading.Lock()
    errors = []

    def tick(sec):
        with lock:
            done[0] += sec
            progress(min(1.0, done[0] / max(1.0, t1 - t0)))

    def work(start):
        if cancelled():
            raise Cancelled()
        dur = min(chunk, t1 - start)
        want = int(dur * 10)
        for attempt in range(2):
            d, b, y, msg = decode_chunk(ffmpeg, stream, start, dur, tick, model)
            if len(d) >= want * 0.9 or start + dur >= t1 - 1:
                break
        if not len(d):
            errors.append(msg)
        i = int(start * 10)
        n = min(len(d), total - i)
        db[i:i + n] = d[:n]
        br[i:i + n] = b[:n]
        if yam is not None:
            j = int(start * 2)
            m = min(len(y), len(yam) - j)
            yam[j:j + m] = y[:m]

    starts = list(range(int(t0), int(t1), chunk))
    with ThreadPoolExecutor(workers) as ex:
        for f in [ex.submit(work, s) for s in starts]:
            f.result()
    if len(errors) == len(starts):
        raise RuntimeError("Не получилось прочитать звук записи. " + (errors[0] or "")[-200:])
    return db, br, yam


# ---------- чат ----------

class ChatError(Exception):
    pass


# Смех в русском и английском чате. Только то, что реально пишут сейчас.
LAUGH = re.compile(
    r"^(?:(?:а|х|ха|ах|хы|ыы|пх|хп|ы)*(?:ха|ах|хы|ых|пх|хп|ыы){2,}[а-яхпы]*|ха+х+а*|а+х+а+х*|ыыы+х*|"
    r"ржу\w*|ржак\w*|ору+\w*|оруу+|умер\w*|умира\w*|сдох\w*|плач\w*|угар\w*|смешн\w*|хд+|"
    r"(?:a|h)+(?:ha){2,}\w*|ahah\w*|haha\w*|😂|🤣|💀|😭|😹)$", re.I)
# Бурная реакция на происходящее.
REACT = re.compile(
    r"^(?:завоз\w*|легенд\w*|жесть|жестк\w*|имба|красав\w*|гени[ий]\w*|боже|господи|нифига|ого+|вау+|"
    r"пипец|пиздец|ебать|охуе\w*|клип\w*|заклип\w*|кринж\w*|невероятн\w*|не\s*верю|ааа+\w*|аааа+|"
    r"🔥|😱|🤯|‼️)$", re.I)
EMOJI_LAUGH = ("😂", "🤣", "💀", "😭", "😹")


def classify(text, emotes):
    """Что за сообщение: смех, бурная реакция, крик капсом; ключ для поиска «все пишут одно и то же»."""
    toks = [t.strip(".,!?:;()[]\"'«»-") for t in text.split()]
    toks = [t for t in toks if t]
    laugh = (any(LAUGH.match(t) for t in toks) or any(e in text for e in EMOJI_LAUGH)
             or bool(re.search(r"не могу|помогите|я всё\b", text, re.I)))
    react = any(REACT.match(t) for t in toks)
    letters = [c for c in text if c.isalpha()]
    cyr = any("а" <= c.lower() <= "я" or c.lower() == "ё" for c in letters)
    caps = (len(letters) >= 3 and (cyr or len(toks) >= 2)
            and sum(c.isupper() for c in letters) / len(letters) > .7)
    loud = caps or text.count("!") >= 2 or "?!" in text or "!?" in text
    key = re.sub(r"(.)\1+", r"\1\1", re.sub(r"\s+", "", text.lower()))
    if not key or len(key) > 14:
        key = ""
    return laugh, react, loud, key


def _gql(body, client):
    req = urllib.request.Request(GQL_URL, json.dumps(body).encode(), {
        "Client-ID": client, "Content-Type": "text/plain;charset=UTF-8",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.load(r)
    d = data[0] if isinstance(data, list) else data
    if d.get("errors"):
        raise ChatError(str(d["errors"][0].get("message", "ошибка"))[:120])
    return d


RAW_QUERY = ("query($id:ID!,$off:Int,$cur:Cursor){video(id:$id){comments(contentOffsetSeconds:$off,after:$cur)"
             "{edges{cursor node{id contentOffsetSeconds commenter{id login} message{fragments{text emote{emoteID}}}}}"
             "pageInfo{hasNextPage}}}}")


def gql_comments(vod_id, offset=None, cursor=None, client=CLIENT_IDS[0], raw=False):
    if raw:   # запасной вариант, если Twitch поменяет «короткий» запрос
        vars_ = {"id": str(vod_id), "off": None if cursor else int(offset or 0), "cur": cursor}
        d = _gql({"query": RAW_QUERY, "variables": vars_}, client)
    else:
        variables = {"videoID": str(vod_id)}
        if cursor:
            variables["cursor"] = cursor
        else:
            variables["contentOffsetSeconds"] = int(offset or 0)
        d = _gql([{"operationName": "VideoCommentsByOffsetOrCursor", "variables": variables,
                   "extensions": {"persistedQuery": {"version": 1, "sha256Hash": GQL_HASH}}}], client)
    video = (d.get("data") or {}).get("video")
    if not video:
        raise ChatError("запись не найдена")
    comments = video.get("comments") or {}
    return comments.get("edges") or [], bool((comments.get("pageInfo") or {}).get("hasNextPage"))


def probe_chat(vod_id):
    """Находит рабочий способ получить чат. Возвращает ((client, raw), причина_отказа)."""
    last = "нет ответа"
    for raw in (False, True):
        for cid in CLIENT_IDS:
            try:
                gql_comments(vod_id, 0, client=cid, raw=raw)
                return (cid, raw), None
            except ChatError as e:
                last = str(e)
            except Exception as e:
                last = str(e)[:100]
    return None, last


def read_chat(vod_id, duration, method, progress, cancelled, workers=6, span=900, window=None):
    client, raw = method
    t0, t1 = window if window else (0, duration)
    t0, t1 = int(max(0, t0)), int(min(duration, t1))
    n = int(duration) + 2
    msgs, laugh, react, loud = (np.zeros(n, np.float32) for _ in range(4))
    keys = {}       # секунда -> список «ключей» коротких сообщений
    lock = threading.Lock()
    failed = []

    def fetch(a, b):
        cursor = None
        t_last = a
        while True:
            if cancelled():
                raise Cancelled()
            for attempt in range(4):
                try:
                    edges, more = gql_comments(vod_id, a, cursor, client, raw)
                    break
                except Exception as e:
                    if attempt == 3:
                        failed.append(str(e)[:80])
                        return
                    time.sleep(1.5 * (attempt + 1))
            stop = not edges
            local = []
            for e in edges:
                node = e.get("node") or {}
                t = node.get("contentOffsetSeconds")
                if t is None:
                    continue
                if t >= b:
                    stop = True
                    break
                if t < a:
                    continue
                frags = (node.get("message") or {}).get("fragments") or []
                text = "".join(f.get("text") or "" for f in frags)
                who = (node.get("commenter") or {}).get("id") or (node.get("commenter") or {}).get("login") or ""
                local.append((int(t), text, who))
                t_last = max(t_last, t)
            cursor = edges[-1].get("cursor") if edges else None
            with lock:
                for sec, text, who in local:
                    if sec >= n:
                        continue
                    lg, rc, ld, key = classify(text, ())
                    msgs[sec] += 1
                    laugh[sec] += lg
                    react[sec] += rc
                    loud[sec] += ld
                    if key:
                        keys.setdefault(sec, []).append((key, who))
            progress(min(1.0, (t_last - a) / max(1, b - a)), a)
            if stop or not more or not cursor:
                return

    ranges = [(a, min(a + span, t1 + 1)) for a in range(t0, t1 + 1, span)]
    with ThreadPoolExecutor(workers) as ex:
        for f in [ex.submit(fetch, a, b) for a, b in ranges]:
            f.result()
    return {"msgs": msgs, "laugh": laugh, "react": react, "loud": loud, "sync": sync_series(keys, n),
            "failed": len(failed), "ranges": len(ranges), "total": int(msgs.sum())}


def crowd_series(heatmap, n):
    """«Самые пересматриваемые места» YouTube -> значение 0…1 на каждую секунду."""
    out = np.zeros(n, np.float32)
    for a, b, v in heatmap or ():
        out[max(0, int(a)):min(n, max(int(a) + 1, int(np.ceil(b))))] = v
    return out


def sync_series(keys, n, radius=3):
    """Сколько РАЗНЫХ зрителей за несколько секунд написали одно и то же: признак общей реакции."""
    out = np.zeros(n, np.float32)
    for s in range(n):
        if not any((s + d) in keys for d in range(-radius, radius + 1)):
            continue
        seen = {}
        for d in range(-radius, radius + 1):
            for key, who in keys.get(s + d, ()):
                seen.setdefault(key, set()).add(who or id(key))
        out[s] = max((len(v) for v in seen.values()), default=0)
    return out


# ---------- оценка ----------

def box(x, w):
    w = max(1, int(w))
    k = np.ones(w, np.float32) / w
    return np.convolve(np.pad(x, (w // 2, w - 1 - w // 2), mode="edge"), k, "valid")


def roll_med(x, w):
    w |= 1
    return np.median(sliding_window_view(np.pad(x, w // 2, mode="edge"), w), axis=1)


def roll_med_masked(x, mask, w):
    """Скользящая медиана только по «звучащим» секундам: паузы не сбивают фон."""
    import warnings
    w |= 1
    xm = np.where(mask, x, np.nan).astype(np.float64)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        med = np.nanmedian(sliding_window_view(np.pad(xm, w // 2, constant_values=np.nan), w), axis=1)
    fill = np.nanmedian(xm) if np.isfinite(xm).any() else 0.0
    return np.where(np.isfinite(med), med, fill)


def rz(x, cap=12.0):
    """Насколько значение выделяется на общем фоне (робастный z-score, только вверх)."""
    med = np.median(x)
    mad = np.median(np.abs(x - med)) * 1.4826
    scale = max(mad, 0.3 * float(x.std()), 1e-6)
    return np.clip((x - med) / scale, 0, cap)


def sat(x, lo, hi):
    return np.clip((x - lo) / (hi - lo), 0, 1)


def chat_spike(x, win=8):
    s = box(x, win) * win
    base = roll_med(s, 181)
    return (s - base) / np.sqrt(base + 2)


def shift_back(x, lag):
    return np.concatenate([x[lag:], np.zeros(lag, x.dtype)]) if lag else x


def seconds_from_frames(db, br):
    n = len(db) // 10
    f = db[:n * 10].reshape(n, 10)
    level = 10 * np.log10((10 ** (f / 10)).mean(1) + 1e-10)
    burst = f.std(1)
    bright = br[:n * 10].reshape(n, 10).mean(1)
    # тихий фон по минутам -> что считать «есть звук»
    mins = max(1, -(-len(db) // 600))
    floors = np.array([np.percentile(db[i * 600:(i + 1) * 600], 10) for i in range(mins)
                       if len(db[i * 600:(i + 1) * 600])], np.float32)
    xs = (np.arange(len(floors)) * 60 + 30)
    floor = np.interp(np.arange(n), xs, floors) if len(floors) > 1 else np.full(n, floors[0] if len(floors) else -100)
    active = (f > (floor[:, None] + 8)).mean(1)
    return level, burst, bright, active, floor


def per_second(yam, n):
    """Нейросеть выдаёт значения каждые 0,5 с, сводим к секундам (берём максимум)."""
    y = np.zeros((2 * n, yam.shape[1]), np.float32)
    m = min(len(yam), 2 * n)
    y[:m] = yam[:m]
    return y.reshape(n, 2, -1).max(1)


def analyze(db, br, yam, chat, mode="funny", length=40, count=10, crowd=None):
    """Главная функция: возвращает моменты и данные для графика."""
    level, burst, bright, active, floor = seconds_from_frames(db, br)
    n = len(level)
    live = active > .3
    loud_dev = rz(level - roll_med_masked(level, live, 121))
    gate = np.clip((level - floor - 8) / 8, 0, 1)

    y = per_second(yam, n) if yam is not None else None
    if y is not None:
        laugh_a, shout_a, speech_a, music_a, cheer_a = (box(y[:, k], 3) for k in range(5))
        a_funny = np.clip(sat(laugh_a, .15, .65) + .15 * sat(loud_dev, 2, 8) * sat(laugh_a, .05, .3), 0, 1)
        a_hype = np.clip(.6 * sat(np.maximum(shout_a, cheer_a), .15, .6) + .4 * sat(loud_dev, 3, 9), 0, 1)
    else:   # нейросеть недоступна: только громкость и всплески (грубее)
        rough = box(.6 * loud_dev + .25 * rz(burst - roll_med_masked(burst, live, 121))
                    + .15 * rz(bright - roll_med_masked(bright, live, 121)), 5)
        a_funny = a_hype = np.clip(rough / 8, 0, 1) * .8
        laugh_a = shout_a = np.zeros(n, np.float32)
        speech_a = music_a = None
    a_funny, a_hype = a_funny * gate, a_hype * gate

    has_chat = chat is not None and chat["total"] >= 20

    def cs(x, win=8):
        x = x[:n] if len(x) >= n else np.pad(x, (0, n - len(x)))
        return shift_back(chat_spike(x, win), CHAT_LAG)

    if has_chat:
        sync = chat["sync"][:n] if len(chat["sync"]) >= n else np.pad(chat["sync"], (0, n - len(chat["sync"])))
        sync_z = shift_back(np.maximum(sync - roll_med(sync, 181), 0), CHAT_LAG)
        c_funny = np.clip((.55 * rz(cs(chat["laugh"])) + .25 * rz(sync_z) + .2 * rz(cs(chat["msgs"]))) / 6, 0, 1)
        c_hype = np.clip((.35 * rz(cs(chat["loud"])) + .3 * rz(cs(chat["react"])) + .2 * rz(sync_z)
                          + .15 * rz(cs(chat["msgs"]))) / 6, 0, 1)
    else:
        c_funny = c_hype = np.zeros(n, np.float32)

    has_crowd = crowd is not None and len(crowd) and float(np.max(crowd)) > 0
    if has_crowd:
        cr = np.asarray(crowd[:n], np.float32)
        cr = np.pad(cr, (0, n - len(cr)))
        c_crowd = box(sat(cr, .45, 1.0) * .9, 5)       # пик пересмотров: зрители вернулись к этому месту
        c_funny, c_hype = np.maximum(c_funny, c_crowd), np.maximum(c_hype, c_crowd)

    if has_chat or has_crowd:
        def mix(a, c):
            # одного источника мало (×0,7), когда сходятся и звук, и зрители, оценка заметно выше
            return .7 * np.maximum(a, c) + .6 * np.minimum(a, c)
    else:
        def mix(a, c):
            return a * .75                                     # без зрителей уверенность ниже

    s_funny, s_hype = mix(a_funny, c_funny), mix(a_hype, c_hype)
    score = {"funny": s_funny, "hype": s_hype, "mix": np.maximum(s_funny, s_hype)}.get(mode, s_funny)
    score = box(score, 5)
    a_show = {"funny": a_funny, "hype": a_hype}.get(mode, np.maximum(a_funny, a_hype))
    c_show = {"funny": c_funny, "hype": c_hype}.get(mode, np.maximum(c_funny, c_hype))

    length = float(length)
    mind = max(length * .8, 40)
    top = float(score.max()) if n else 0
    thr = max(.4, .4 * top)
    cap_union = max(length * 1.5, 60)
    regions = []          # реакции: каждая со своим пиком
    for idx in np.argsort(-score):
        if score[idx] < thr or len(regions) >= count:
            break
        v = float(score[idx])
        if speech_a is not None:     # у шутки должна быть подводка: перед реакцией кто-то говорит
            v *= .75 + .25 * float(sat(np.array([speech_a[max(0, idx - 14):max(1, idx - 2)].mean()]), .1, .5)[0])
        # где реакция началась и где закончилась
        th = .35 * score[idx]
        a = idx
        while a > 0 and idx - a < 25 and score[a] > th:
            a -= 1
        b = idx
        while b < n - 1 and b - idx < 15 and score[b] > th:
            b += 1
        near = next((r for r in regions if a - r["b"] <= 12 and r["a"] - b <= 12
                     and max(b, r["b"]) - min(a, r["a"]) + 20 <= cap_union), None)
        if near:      # несколько смешков подряд = одна сцена, а не две обрывочные шутки
            near["a"], near["b"] = min(a, near["a"]), max(b, near["b"])
            near["value"] = max(near["value"], v) + .05 * min(near["value"], v)
            continue
        if any(abs(idx - r["peak"]) < mind for r in regions):
            continue
        regions.append({"peak": int(idx), "a": int(a), "b": int(b), "value": v})

    smooth_frames = box(db, 3)
    min_len, max_len = max(25.0, length * .6), length * 1.5
    picks = []
    for r in regions:
        setup = float(np.clip(.4 * length, 10, 22))          # что было ДО: чтобы понять шутку
        start, end = r["a"] - setup, r["b"] + 5.0            # и хвост после смеха
        if end - start < min_len:
            start = end - min_len
        if end - start > max_len:
            start = end - max_len
        start, end = max(0.0, start), min(float(n), end)
        if end - start < 12:
            continue
        start, end = snap(smooth_frames, start, 3), snap(smooth_frames, end, 3)
        ia, ib = int(start), int(end)
        if ib - ia < 10:
            continue
        # в моменте должна быть речь, а не просто музыка или тишина
        if speech_a is not None:
            sp, mu = float(speech_a[ia:ib].mean()), float(music_a[ia:ib].mean())
            if sp < .22 or (mu > .6 and sp < .4):
                continue
        else:
            seg = active[ia:ib]
            if seg.mean() < .3 or (seg > .15).mean() < .55:
                continue
        picks.append({"peak": r["peak"], "start": round(start, 1), "end": round(end, 1),
                      "react": [float(r["a"]), float(r["b"])], "value": r["value"]})
    picks.sort(key=lambda p: p["start"])

    for k, p in enumerate(picks, 1):
        lo, hi = max(0, min(p["peak"] - 8, int(p["react"][0]))), min(n, max(p["peak"] + 9, int(p["react"][1]) + 1))
        ia, ib = int(p["start"]), int(p["end"])
        tags, why = [], []
        if y is not None:
            lp = float(laugh_a[lo:hi].max())
            if lp > .3:
                tags.append("смех в записи"); why.append(f"в звуке слышен смех (уверенность {int(lp * 100)}%)")
            sp_ = float(shout_a[lo:hi].max())
            if sp_ > .3:
                tags.append("крики"); why.append("громкая бурная реакция голосом")
        elif float(loud_dev[lo:hi].max()) > 3:
            tags.append("резкий всплеск громкости")
        if has_chat:
            m = int(chat["msgs"][lo + CHAT_LAG:hi + CHAT_LAG].sum())
            lg = int(chat["laugh"][lo + CHAT_LAG:hi + CHAT_LAG].sum())
            sy = int(sync[max(0, lo + CHAT_LAG):hi + CHAT_LAG].max())
            if lg >= 4 and lg >= .2 * max(m, 1):
                tags.append("смех в чате"); why.append(f"в чате смеются: {lg} из {m} сообщений")
            if sy >= 4:
                tags.append("чат пишет одно и то же"); why.append(f"{sy} зрителей отправили одинаковую реакцию")
            if int(chat["react"][lo + CHAT_LAG:hi + CHAT_LAG].sum()) >= 4 and "смех в чате" not in tags:
                tags.append("бурная реакция чата")
        if has_crowd and float(cr[lo:hi].max()) >= .6:
            tags.append("часто пересматривают"); why.append("зрители чаще всего возвращаются к этому месту")
        p["tags"] = tags or ["заметный всплеск"]
        p["why"] = "; ".join(why)
        p["score"] = int(round(100 * min(1.0, p["value"] / 1.2)))
        p["id"] = k
        p["messages"] = int(chat["msgs"][ia:ib].sum()) if has_chat else 0
        del p["value"]

    # график: максимум по корзинам, чтобы пики не пропадали
    buckets = int(min(900, max(60, n // 8)))
    edges = np.linspace(0, n, buckets + 1).astype(int)

    def down(x):
        x = np.asarray(x[:n], np.float32)
        out = np.array([x[edges[i]:max(edges[i] + 1, edges[i + 1])].max() for i in range(buckets)])
        m = out.max() or 1
        return [round(float(v / m), 3) for v in out]
    chart = {"score": down(score), "audio": down(a_show), "chat": down(c_show) if (has_chat or has_crowd) else None,
             "step": n / buckets}
    return {"moments": picks, "chart": chart, "duration": n, "has_chat": has_chat, "has_ai": y is not None,
            "has_crowd": bool(has_crowd)}


def snap(frames, t, radius):
    """Сдвигает границу в самое тихое место рядом, чтобы не резать на полуслове."""
    lo, hi = int(max(0, (t - radius) * 10)), int(min(len(frames), (t + radius) * 10))
    if hi - lo < 3:
        return float(t)
    return round((lo + int(np.argmin(frames[lo:hi]))) / 10, 1)


# ---------- уточнение по речи ----------

def phrases(words, gap=.7):
    """Разбивает слова на фразы: по паузам и по знакам конца предложения."""
    if not words:
        return []
    out, cur = [], [words[0]]
    for w in words[1:]:
        if w["s"] - cur[-1]["e"] >= gap or cur[-1]["w"].rstrip().endswith((".", "?", "!", "…")):
            out.append(cur)
            cur = [w]
        else:
            cur.append(w)
    out.append(cur)
    return [(c[0]["s"], c[-1]["e"], c) for c in out]


def refine_moment(m, words, total, length):
    """words: слова вокруг момента с абсолютным временем. Двигает границы на начало и конец фраз,
    чтобы ролик не начинался на полуслове и не обрывался. Возвращает (старт, конец, слова внутри)."""
    ph = phrases(words)
    start, end = m["start"], m["end"]
    if ph:
        starts = [p[0] for p in ph if start - 10 <= p[0] <= start + 6]
        if starts:      # лучше начать чуть раньше, чем отрезать начало фразы
            start = min(starts, key=lambda t: abs(t - start) + (3 if t > start else 0))
        ends = [p[1] for p in ph if end - 3 <= p[1] <= end + 9]
        if ends:
            end = min(ends, key=lambda t: abs(t - end) + (3 if t < end else 0))
    start, end = max(0.0, start - .25), min(float(total), end + .5)
    max_len = length * 1.5
    if end - start > max_len:       # слишком длинно: начинаем с более поздней фразы
        later = [p[0] for p in ph if end - max_len <= p[0] < end - 20]
        start = min(later) if later else end - max_len
    inside = [w for w in words if start - .2 <= w["s"] < end]
    return round(start, 1), round(end, 1), inside


def resolve_overlaps(moments):
    """После расширения границ соседние ролики могут наехать друг на друга: подрезаем слабый."""
    ms = sorted(moments, key=lambda m: m["start"])
    out = []
    for m in ms:
        if out and m["start"] < out[-1]["end"]:
            prev = out[-1]
            if prev["score"] >= m["score"]:
                m["start"] = prev["end"]
            else:
                prev["end"] = m["start"]
            if m["end"] - m["start"] < 15:
                continue
            if prev["end"] - prev["start"] < 15:
                out.pop()
        out.append(m)
    return out


def fmt_time(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}"


# ---------- нарезка ----------

def cut_args(stream, start, end):
    """Вырезает отрезок прямо из потока Twitch, ничего лишнего не скачивая."""
    return ["-ss", f"{start:.2f}", *input_args(stream), "-t", f"{end - start:.2f}"]


def cut_inputs(streams, start, end):
    """Входы и карта потоков для вырезки: у YouTube картинка и звук лежат в разных потоках."""
    v, a = streams["video"], streams.get("audio_cut") or streams["audio"]
    t = ["-t", f"{end - start:.2f}"]
    if v.get("has_audio", True) or not a:
        return ["-ss", f"{start:.2f}", *input_args(v), *t], ["-map", "0:v:0", "-map", "0:a:0?"]
    return (["-ss", f"{start:.2f}", *input_args(v), "-ss", f"{start:.2f}", *input_args(a), *t],
            ["-map", "0:v:0", "-map", "1:a:0?"])
