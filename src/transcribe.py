"""Распознавание речи. Запускается из app.py отдельным процессом."""
import json
import os
import sys
import sysconfig
from pathlib import Path

GENERAL = {"small": "small", "turbo": "large-v3-turbo", "large": "large-v3"}
RUSSIAN = {"ru": "coriollon/whisper-large-v3-turbo-russian",
           "rucs": "coriollon/whisper-large-v3-turbo-russian-codeswitch"}


def add_cuda_dlls():
    # Библиотеки NVIDIA, установленные через pip, Windows сама не находит.
    base = Path(sysconfig.get_paths()["purelib"]) / "nvidia"
    for folder in base.glob("*/bin"):
        os.environ["PATH"] = str(folder) + os.pathsep + os.environ["PATH"]
        if hasattr(os, "add_dll_directory"):
            os.add_dll_directory(str(folder))


def load_audio(path):
    # Звук уже вырезан в WAV 16 кГц моно, читаем его сами, без библиотеки av.
    import wave

    import numpy as np

    with wave.open(path, "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def load_model(key, device):
    from faster_whisper import WhisperModel

    kwargs = dict(device=device, compute_type="int8_float16" if device == "cuda" else "int8",
                  cpu_threads=max(4, (os.cpu_count() or 8) // 2))
    if key in RUSSIAN:
        try:
            from huggingface_hub import snapshot_download

            folder = snapshot_download(repo_id=RUSSIAN[key], allow_patterns="ct2_int8_float16/*")
            return WhisperModel(os.path.join(folder, "ct2_int8_float16"), **kwargs)
        except Exception as e:
            print(json.dumps({"note": "Русская модель недоступна, беру универсальную…"}), flush=True)
            print("russian model failed:", repr(e), file=sys.stderr, flush=True)
            key = "turbo"
    return WhisperModel(GENERAL.get(key, "large-v3-turbo"), **kwargs)


def main():
    wav, key, lang, device, options = sys.argv[1:6]
    hints = json.loads(Path(options).read_text("utf-8")).get("hints", [])
    add_cuda_dlls()
    model = load_model(key, device)
    segments, _ = model.transcribe(
        load_audio(wav), language=None if lang == "auto" else lang, beam_size=5,
        word_timestamps=True, vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 500, "speech_pad_ms": 300},
        condition_on_previous_text=False, hallucination_silence_threshold=2.0,
        hotwords=", ".join(hints) or None)
    for seg in segments:
        words = [{"s": float(w.start), "e": float(w.end), "w": w.word.strip(),
                  "p": round(float(w.probability), 2)}
                 for w in (seg.words or []) if w.word.strip()]
        print(json.dumps({"words": words, "t": float(seg.end)}), flush=True)
    print(json.dumps({"done": True}), flush=True)


if __name__ == "__main__":
    main()
