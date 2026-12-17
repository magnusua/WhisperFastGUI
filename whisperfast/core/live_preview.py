"""Live transcript while recording. Mic and speakers stay on separate lines.

The text is a draft on a small CPU model. The window saves it next to the
recording. Closing the window stops only this draft; the recording continues.
"""
from __future__ import annotations

import array
import os
import re
import tempfile
import threading
import wave
from typing import List, Optional, Sequence, Tuple

LiveLine = Tuple[float, str, str]  # absolute start, "you"|"them", text
TimedText = Tuple[float, str]  # time relative to the chunk, text

_SILENCE_RMS = 180.0
_MAX_LINES = 400

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_model = None
_model_name = ""
_lines: List[LiveLine] = []
_error = ""
_running = False
_generation = 0
_language = "ru"
_activity = ""


def is_running() -> bool:
    return _running


def preview_generation() -> int:
    return _generation


def normalize_preview_language(code) -> str:
    """Whisper language code. Empty string means auto-detect. Missing value is Russian."""
    value = ("" if code is None else str(code)).strip().lower()
    if value in ("none", "auto"):
        return ""
    if value in ("ru", "uk", "en"):
        return value
    return "ru"


def preview_language() -> str:
    return _language


def set_preview_language(code) -> None:
    global _language
    _language = normalize_preview_language(code)


def snapshot_lines() -> List[LiveLine]:
    with _lock:
        return list(_lines)


def snapshot_text() -> str:
    from whisperfast.i18n import t

    return format_live_text(snapshot_lines(), t("live_you"), t("live_them"))


def last_error() -> str:
    return _error


def preview_activity() -> str:
    """``load`` while the model opens, ``decode`` while a slice is recognized."""
    return _activity


def _set_activity(value: str) -> None:
    global _activity
    _activity = value


def start_preview(session, *, model_name: str = "tiny", device_mode: str = "CPU") -> None:
    global _thread, _running, _error, _model_name, _lines, _generation
    stop_preview()
    _generation += 1
    _stop.clear()
    _error = ""
    with _lock:
        _lines = []
    _model_name = (model_name or "tiny").strip() or "tiny"
    if _model_name not in ("tiny", "base", "small"):
        _model_name = "tiny"
    _running = True
    _thread = threading.Thread(
        target=_loop,
        args=(session, _model_name, device_mode),
        daemon=True,
        name="ftw-live-preview",
    )
    _thread.start()


def stop_preview() -> None:
    global _thread, _running
    _stop.set()
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout=3.0)
    if thread is not None and thread.is_alive():
        # A decode may still be finishing. That thread unloads the model
        # only if this session is still the current one.
        _running = False
        return
    _unload_model()
    _running = False
    _thread = None


def _unload_model() -> None:
    global _model
    with _lock:
        _model = None
    try:
        import gc

        gc.collect()
    except Exception:
        pass


def _norm(text: str) -> str:
    s = (text or "").strip().casefold()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"[^\w\s]+", "", s, flags=re.UNICODE)
    return s


def format_live_text(lines: Sequence[LiveLine], you_label: str, them_label: str) -> str:
    parts = []
    for _start, channel, text in lines:
        label = you_label if channel == "you" else them_label
        parts.append(f"{label} {text}".rstrip())
    return "\n".join(parts)


def merge_live_lines(
    existing: Sequence[LiveLine],
    window_start: float,
    you_segments: Sequence[TimedText],
    them_segments: Sequence[TimedText],
) -> List[LiveLine]:
    """Replace lines that start inside this window, then interleave by time.

    The same phrase on both channels in one window stays only as «you»
    (the microphone picking up the speakers).
    """
    kept = [row for row in existing if row[0] < window_start - 1e-3]
    you_norms = set()
    fresh: List[LiveLine] = []
    for rel, text in you_segments:
        body = (text or "").strip()
        if not body:
            continue
        you_norms.add(_norm(body))
        fresh.append((window_start + float(rel), "you", body))
    for rel, text in them_segments:
        body = (text or "").strip()
        if not body:
            continue
        folded = _norm(body)
        if folded and folded in you_norms:
            continue
        fresh.append((window_start + float(rel), "them", body))
    fresh.sort(key=lambda row: (row[0], 0 if row[1] == "you" else 1))
    fresh = _collapse_runs(fresh)
    kept, fresh = _stitch_boundary(kept, fresh)
    out = kept + fresh
    if len(out) > _MAX_LINES:
        out = out[-_MAX_LINES:]
    return out


def _longer_if_overlap(old: str, new: str) -> Optional[str]:
    """The longer line when the next decode repeats or extends the previous one."""
    folded_old = _norm(old)
    folded_new = _norm(new)
    if not folded_old or not folded_new:
        return None
    if folded_old == folded_new or folded_old in folded_new or folded_new in folded_old:
        return new if len(folded_new) >= len(folded_old) else old
    old_words = folded_old.split()
    new_words = folded_new.split()
    shorter = min(len(old_words), len(new_words))
    shared = 0
    for left, right in zip(old_words, new_words):
        if left != right:
            break
        shared += 1
    if shared >= 4 or (shorter >= 3 and shared / shorter >= 0.6):
        return new if len(new_words) >= len(old_words) else old
    return None


def _collapse_runs(lines: Sequence[LiveLine]) -> List[LiveLine]:
    out: List[LiveLine] = []
    for row in lines:
        if out and out[-1][1] == row[1]:
            chosen = _longer_if_overlap(out[-1][2], row[2])
            if chosen is not None:
                out[-1] = (out[-1][0], out[-1][1], chosen)
                continue
        out.append(row)
    return out


def _stitch_boundary(kept: List[LiveLine], fresh: List[LiveLine]) -> Tuple[List[LiveLine], List[LiveLine]]:
    if not kept or not fresh or kept[-1][1] != fresh[0][1]:
        return kept, fresh
    chosen = _longer_if_overlap(kept[-1][2], fresh[0][2])
    if chosen is None:
        return kept, fresh
    merged = (kept[-1][0], kept[-1][1], chosen)
    return kept[:-1] + [merged], fresh[1:]


def next_audio_slice(
    covered_until: float,
    audio_end: float,
    *,
    overlap: float = 2.0,
    max_len: float = 12.0,
    min_new: float = 1.0,
):
    """Seconds [start, end) still to transcribe. When behind, take the older audio first."""
    audio_end = max(0.0, float(audio_end))
    covered = max(0.0, float(covered_until))
    if audio_end - covered < min_new:
        return None
    start = 0.0 if covered <= 0 else max(0.0, covered - overlap)
    end = audio_end
    if end - start > max_len:
        end = start + max_len
    if end - start < 0.4:
        return None
    return (start, end)


def split_stereo_pcm(raw: bytes) -> Tuple[array.array, array.array]:
    """16-bit stereo PCM to left and right sample arrays."""
    samples = array.array("h")
    usable = len(raw) - (len(raw) % 4)
    if usable <= 0:
        return array.array("h"), array.array("h")
    samples.frombytes(raw[:usable])
    return array.array("h", samples[0::2]), array.array("h", samples[1::2])


def pcm_rms(samples: array.array) -> float:
    n = len(samples)
    if n <= 0:
        return 0.0
    acc = 0.0
    for value in samples:
        acc += float(value) * float(value)
    return (acc / n) ** 0.5


def pcm_speech_level(samples: array.array, rate: int = 48000, win_sec: float = 0.3) -> float:
    """Loudest short window. A phrase in a long quiet slice still counts."""
    n = len(samples)
    if n <= 0:
        return 0.0
    import numpy as np

    arr = np.frombuffer(samples, dtype=np.int16).astype(np.float32)
    win = max(1, int(int(rate) * float(win_sec)))
    if n < win:
        return float(np.sqrt(np.mean(arr * arr)))
    count = n // win
    frames = arr[: count * win].reshape(count, win)
    return float(np.sqrt(np.mean(frames * frames, axis=1)).max())


def _write_mono_wav(path: str, samples: array.array, rate: int) -> None:
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(rate))
        wf.writeframes(samples.tobytes())


def _pcm_seconds(path: str, rate: int, channels: int = 2, width: int = 2) -> float:
    try:
        size = os.path.getsize(path)
    except OSError:
        return 0.0
    data = max(0, size - 44)
    bps = int(rate) * channels * width
    if bps <= 0:
        return 0.0
    return data / bps


def _loop(session, model_name: str, device_mode: str) -> None:
    global _error, _lines
    token = preview_generation()
    covered = 0.0
    _set_activity("load")
    try:
        _get_model(model_name, device_mode)
        _error = ""
    except Exception as e:
        _error = str(e)
    finally:
        _set_activity("")
    while True:
        stopping = _stop.is_set()
        if not getattr(session, "running", False) and not stopping:
            if _stop.wait(0.3):
                break
            continue
        if getattr(session, "paused", False) and not stopping:
            if _stop.wait(0.3):
                break
            continue
        rate = int(getattr(session, "samplerate", 48000) or 48000)
        audio_end = _pcm_seconds(getattr(session, "path", "") or "", rate)
        sl = next_audio_slice(
            covered,
            audio_end,
            overlap=1.0,
            max_len=6.0,
            min_new=0.4 if stopping else 0.6,
        )
        if sl is None:
            if stopping or _stop.wait(0.4):
                break
            continue
        start, end = sl
        chunk = ""
        left_path = ""
        right_path = ""
        try:
            chunk = session.copy_time_range(start, end)
            if not chunk or not os.path.isfile(chunk):
                covered = end
                continue
            mode = str(getattr(session, "channel_mode", "mic") or "mic")
            with wave.open(chunk, "rb") as wf:
                frames = wf.readframes(wf.getnframes())
                rate = int(wf.getframerate() or rate)
                if wf.getnchannels() >= 2 and wf.getsampwidth() == 2:
                    left, right = split_stereo_pcm(frames)
                else:
                    left = array.array("h")
                    if frames:
                        left.frombytes(frames[: len(frames) - (len(frames) % 2)])
                    right = array.array("h")
            parent = tempfile.gettempdir()
            left_path = os.path.join(parent, f"ftw_live_L_{threading.get_ident()}.wav")
            right_path = os.path.join(parent, f"ftw_live_R_{threading.get_ident()}.wav")
            you_segs: List[TimedText] = []
            them_segs: List[TimedText] = []
            model = None
            heard = False
            if mode == "system":
                if pcm_speech_level(left, rate) >= _SILENCE_RMS:
                    heard = True
                    _write_mono_wav(left_path, left, rate)
                    _set_activity("decode")
                    model = _get_model(model_name, device_mode)
                    them_segs = _transcribe_wav(model, left_path)
            else:
                if pcm_speech_level(left, rate) >= _SILENCE_RMS:
                    heard = True
                    _write_mono_wav(left_path, left, rate)
                    _set_activity("decode")
                    model = _get_model(model_name, device_mode)
                    you_segs = _transcribe_wav(model, left_path)
                if mode == "split" and pcm_speech_level(right, rate) >= _SILENCE_RMS:
                    heard = True
                    _write_mono_wav(right_path, right, rate)
                    _set_activity("decode")
                    model = model or _get_model(model_name, device_mode)
                    them_segs = _transcribe_wav(model, right_path)
            if heard:
                with _lock:
                    _lines = merge_live_lines(_lines, start, you_segs, them_segs)
            covered = end
            _error = ""
        except Exception as e:
            _error = str(e)
            if _stop.wait(2.0):
                break
        finally:
            _set_activity("")
            for path in (chunk, left_path, right_path):
                if path:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
        if stopping:
            break
    _set_activity("")
    if preview_generation() == token:
        _unload_model()


def text_is_looped(text: str) -> bool:
    """True when Whisper is stuck repeating one sound, like a long «мммм»."""
    folded = _norm(text)
    chars = [ch for ch in folded if ch.isalnum()]
    if len(chars) >= 12 and len(set(chars)) == 1:
        return True
    words = folded.split()
    return len(words) >= 6 and len(set(words)) == 1


def _transcribe_wav(model, path: str) -> List[TimedText]:
    kwargs = {
        "vad_filter": False,
        "beam_size": 1,
        "best_of": 1,
        "temperature": 0.0,
        "repetition_penalty": 1.15,
        "max_new_tokens": 80,
        "condition_on_previous_text": False,
        "no_speech_threshold": 0.8,
        "log_prob_threshold": -1.0,
        "compression_ratio_threshold": 2.4,
    }
    lang = preview_language()
    if lang:
        kwargs["language"] = lang
    segments, _info = model.transcribe(path, **kwargs)
    out: List[TimedText] = []
    for seg in segments:
        text = (getattr(seg, "text", None) or "").strip()
        if text and not text_is_looped(text):
            out.append((float(getattr(seg, "start", 0) or 0), text))
    return out


def _live_device(device_mode: str) -> Tuple[str, str]:
    mode = (device_mode or "").strip().upper()
    if mode in ("GPU", "AUTO"):
        try:
            import ctranslate2

            if ctranslate2.get_cuda_device_count() > 0:
                return "cuda", "float16"
        except Exception:
            pass
    return "cpu", "int8"


def _get_model(name: str, device_mode: str):
    global _model
    with _lock:
        if _model is not None:
            return _model
    from faster_whisper import WhisperModel

    device, compute = _live_device(device_mode)
    try:
        model = WhisperModel(name, device=device, compute_type=compute)
    except Exception:
        if device == "cpu":
            raise
        model = WhisperModel(name, device="cpu", compute_type="int8")
    with _lock:
        _model = model
    return model
