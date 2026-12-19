"""
Voice profiles for Srijana: who is speaking, and what to remember about them.
Runs on this computer. Install:   pip install sherpa-onnx numpy

Speed-up in this version: each person's average voiceprint is calculated once and
kept in memory, instead of being recalculated every time someone speaks.
"""
import json
import os
import threading

import requests

try:
    import numpy as np
    import sherpa_onnx
except ImportError:
    np = sherpa_onnx = None

HERE = os.path.dirname(os.path.abspath(__file__))
MODEL_FILE = os.path.join(HERE, "speaker_model.onnx")
MODEL_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/"
             "speaker-recongition-models/wespeaker_en_voxceleb_resnet34_LM.onnx")
PROFILE_FILE = os.path.join(HERE, "voices.json")

THRESHOLD = 0.50     # raise if strangers are accepted, lower if you are not recognised
MARGIN = 0.05        # best match must beat the second best by this much
MIN_SPEECH = 1.2     # seconds of speech needed to try recognising
MAX_FACTS = 30
RATE = 16000

_lock = threading.RLock()
_extractor = None
profiles = {}        # name -> {"samples": [[float]], "facts": [str]}
_means = {}          # name -> unit-length average voiceprint (cache)


def _rebuild_means():
    """Recalculate the cached average voiceprints. Call with the lock held."""
    _means.clear()
    for name, p in profiles.items():
        if p.get("samples"):
            m = np.mean(p["samples"], axis=0).astype(np.float32)
            _means[name] = m / np.linalg.norm(m)


def _save():
    tmp = PROFILE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(profiles, f, ensure_ascii=False)
    os.replace(tmp, PROFILE_FILE)


def load():
    """Load saved profiles and the model (downloaded once, about 26 MB)."""
    global _extractor
    if sherpa_onnx is None:
        raise RuntimeError("Voice recognition needs:  pip install sherpa-onnx numpy")
    with _lock:
        if os.path.exists(PROFILE_FILE):
            with open(PROFILE_FILE, encoding="utf-8") as f:
                profiles.update(json.load(f))
        _rebuild_means()
    if not os.path.exists(MODEL_FILE):
        r = requests.get(MODEL_URL, timeout=120)
        r.raise_for_status()
        with open(MODEL_FILE + ".part", "wb") as f:
            f.write(r.content)
        os.replace(MODEL_FILE + ".part", MODEL_FILE)
    _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=MODEL_FILE, num_threads=2))


def ready():
    return _extractor is not None


def _trim_silence(x):
    n = RATE // 50                                   # 20 ms frames
    if len(x) < n:
        return x[:0]
    frames = x[:len(x) // n * n].reshape(-1, n)
    level = np.sqrt((frames ** 2).mean(axis=1))
    keep = level > max(0.005, 0.1 * np.percentile(level, 95))
    return frames[keep].reshape(-1)


def embed(audio, min_speech=MIN_SPEECH):
    """speech_recognition.AudioData -> unit voiceprint, or None if too short."""
    if not ready():
        return None
    raw = audio.get_raw_data(convert_rate=RATE, convert_width=2)
    x = _trim_silence(np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0)
    if len(x) < min_speech * RATE:
        return None
    with _lock:
        s = _extractor.create_stream()
        s.accept_waveform(RATE, x)
        s.input_finished()
        v = np.array(_extractor.compute(s), dtype=np.float32)
    return v / np.linalg.norm(v)


def identify(audio):
    """Return (name or None, score)."""
    v = embed(audio)
    if v is None:
        return None, 0.0
    with _lock:
        scores = [(float(v @ m), name) for name, m in _means.items()]   # cached means: no recalculation
    if not scores:
        return None, 0.0
    scores.sort(reverse=True)
    best, name = scores[0]
    if best < THRESHOLD or (len(scores) > 1 and best - scores[1][0] < MARGIN):
        return None, best
    return name, best


def enroll(name, voiceprints):
    with _lock:
        facts = profiles.get(name, {}).get("facts", [])
        profiles[name] = {"samples": [v.tolist() for v in voiceprints], "facts": facts}
        _rebuild_means()
        _save()


def delete(name):
    with _lock:
        if profiles.pop(name, None) is None:
            return False
        _rebuild_means()
        _save()
        return True


def names():
    with _lock:
        return sorted(profiles)


def facts(name):
    with _lock:
        return list(profiles.get(name, {}).get("facts", []))


def remember(name, fact):
    with _lock:
        if name not in profiles or not fact.strip():
            return False
        f = profiles[name]["facts"]
        if fact.strip() not in f:
            f.append(fact.strip())
            del f[:-MAX_FACTS]
            _save()
        return True


def forget_facts(name):
    with _lock:
        if name not in profiles:
            return False
        profiles[name]["facts"] = []
        _save()
        return True