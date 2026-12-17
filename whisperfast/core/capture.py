"""Meeting capture: microphone + WASAPI loopback → stereo WAV, then the queue.

Windows-first. sounddevice is optional; if it is missing the UI shows an install
hint. Left channel = microphone, right channel = system playback (loopback).

PCM is written to disk as it arrives so a crash still leaves a recoverable WAV.
Pause drops incoming audio but keeps the file open.
"""
from __future__ import annotations

import os
import struct
import threading
import wave
import time
from datetime import datetime
from typing import Callable, List, Optional, Tuple

LogFunc = Callable[..., None]

_WAV_HEADER_BYTES = 44
_INPROGRESS_SUFFIX = ".inprogress"


def capture_available() -> bool:
    try:
        import numpy  # noqa: F401
        import sounddevice  # noqa: F401

        return True
    except ImportError:
        return False


def repair_wav_header(path: str) -> bool:
    """Fix RIFF/data sizes when the process died before wave.close().

    Returns True if the header was rewritten.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    if size < _WAV_HEADER_BYTES:
        return False
    try:
        with open(path, "r+b") as f:
            header = f.read(_WAV_HEADER_BYTES)
            if header[:4] != b"RIFF" or header[8:12] != b"WAVE":
                return False
            data_size = size - _WAV_HEADER_BYTES
            current = struct.unpack_from("<I", header, 40)[0]
            if current == data_size and struct.unpack_from("<I", header, 4)[0] == size - 8:
                return False
            f.seek(4)
            f.write(struct.pack("<I", size - 8))
            f.seek(40)
            f.write(struct.pack("<I", data_size))
    except OSError:
        return False
    return True


def recover_captures(directory: str, recursive: bool = True) -> List[str]:
    """Repair interrupted capture_*.wav files. Returns recovered paths."""
    recovered: List[str] = []
    if not directory or not os.path.isdir(directory):
        return recovered
    folders = [directory]
    if recursive:
        try:
            for name in os.listdir(directory):
                child = os.path.join(directory, name)
                if os.path.isdir(child):
                    folders.append(child)
        except OSError:
            pass
    for folder in folders:
        recovered.extend(_recover_in_dir(folder))
    return recovered


def _recover_in_dir(directory: str) -> List[str]:
    recovered: List[str] = []
    try:
        names = os.listdir(directory)
    except OSError:
        return recovered
    for name in names:
        if not name.lower().startswith("capture_") or not name.lower().endswith(".wav"):
            continue
        path = os.path.join(directory, name)
        if not os.path.isfile(path):
            continue
        marker = path + _INPROGRESS_SUFFIX
        needs = os.path.isfile(marker)
        if not needs:
            try:
                with open(path, "rb") as f:
                    header = f.read(_WAV_HEADER_BYTES)
                if len(header) >= 44:
                    declared = struct.unpack_from("<I", header, 40)[0]
                    actual = os.path.getsize(path) - _WAV_HEADER_BYTES
                    needs = declared != actual
            except OSError:
                continue
        if not needs:
            continue
        if repair_wav_header(path):
            recovered.append(os.path.abspath(path))
        try:
            if os.path.isfile(marker):
                os.remove(marker)
        except OSError:
            pass
    return recovered


def list_loopback_devices() -> List[Tuple[str, str]]:
    """[(endpoint id, friendly name)] playback devices for WASAPI loopback."""
    from whisperfast.core.wasapi_loopback import list_render_devices

    return list_render_devices()


class CaptureSession:
    """Background stereo recorder. start() / pause() / resume() / stop() from any thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._path = ""
        self._error = ""
        self._running = False
        self._samplerate = 48000
        self._started_at = 0.0
        self._last_sound_at = 0.0
        self._last_rms = 0.0
        self.trigger = "manual"
        self._include_mic = True
        self._include_system = True
        self._channel_mode = "mic"
        self._loopback_device = None
        self.calendar_title = ""
        self.calendar_attendees: List[str] = []
        self.log_file_id = ""
        self._log: Optional[LogFunc] = None
        self._warnings: List[str] = []

    @property
    def running(self) -> bool:
        return self._running

    @property
    def paused(self) -> bool:
        return self._running and self._paused.is_set()

    @property
    def channel_mode(self) -> str:
        """split = mic left and speakers right; mic or system = one source duplicated."""
        return self._channel_mode

    @property
    def path(self) -> str:
        return self._path

    @property
    def error(self) -> str:
        return self._error

    @property
    def samplerate(self) -> int:
        return int(self._samplerate)

    @property
    def started_at(self) -> float:
        return float(self._started_at)

    def elapsed_seconds(self) -> float:
        if not self._running or self._started_at <= 0:
            return 0.0
        return max(0.0, time.time() - self._started_at)

    def last_sound_age(self) -> float:
        if not self._running or self._last_sound_at <= 0:
            return 0.0
        return max(0.0, time.time() - self._last_sound_at)

    def set_log(self, log_func: Optional[LogFunc]) -> None:
        self._log = log_func
        if not log_func:
            return
        for msg in self.take_warnings():
            try:
                log_func(msg)
            except Exception:
                pass

    def take_warnings(self) -> List[str]:
        out = list(self._warnings)
        self._warnings.clear()
        return out

    def _note(self, msg: str) -> None:
        if not msg:
            return
        self._warnings.append(msg)
        log = self._log
        if log:
            try:
                log(msg)
            except Exception:
                pass

    def start(
        self,
        out_dir: str,
        log_func: Optional[LogFunc] = None,
        *,
        trigger: str = "manual",
        include_mic: bool = True,
        include_system: bool = True,
        loopback_device=None,
        calendar_title: str = "",
        calendar_attendees: Optional[List[str]] = None,
    ) -> str:
        if not capture_available():
            from whisperfast.i18n import t

            raise RuntimeError(t("capture_need_sounddevice"))
        with self._lock:
            if self._running:
                return self._path
            os.makedirs(out_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._path = os.path.join(out_dir, f"capture_{stamp}.wav")
            self._error = ""
            self._stop.clear()
            self._paused.clear()
            self._running = True
            self._started_at = time.time()
            self._last_sound_at = self._started_at
            self.trigger = (trigger or "manual").strip() or "manual"
            self._include_mic = bool(include_mic)
            self._include_system = bool(include_system)
            if self._include_mic and self._include_system:
                self._channel_mode = "split"
            elif self._include_system:
                self._channel_mode = "system"
            else:
                self._channel_mode = "mic"
            self._loopback_device = loopback_device
            self.calendar_title = calendar_title or ""
            self.calendar_attendees = list(calendar_attendees or [])
            self.log_file_id = ""
            self._log = log_func
            self._warnings = []
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        if log_func:
            try:
                from whisperfast.i18n import t

                log_func(t("capture_started", path=self._path))
            except Exception:
                pass
        return self._path

    def pause(self, log_func: Optional[LogFunc] = None) -> None:
        if not self._running:
            return
        self._paused.set()
        if log_func:
            try:
                from whisperfast.i18n import t

                log_func(t("capture_paused"))
            except Exception:
                pass

    def resume(self) -> None:
        self._paused.clear()

    def toggle_pause(self, log_func: Optional[LogFunc] = None) -> bool:
        """Returns True if now paused."""
        if not self._running:
            return False
        if self._paused.is_set():
            self.resume()
            return False
        self.pause(log_func=log_func)
        return True

    def stop(self, log_func: Optional[LogFunc] = None) -> str:
        with self._lock:
            self._stop.set()
            thread = self._thread
            path = self._path
        if thread is not None:
            thread.join(timeout=8.0)
        self._running = False
        self._paused.clear()
        if log_func:
            try:
                from whisperfast.i18n import t

                if self._error:
                    log_func(t("capture_error", error=self._error))
                elif path and os.path.isfile(path):
                    log_func(t("capture_saved", path=path))
            except Exception:
                pass
        return path

    def copy_last_seconds(self, seconds: float, dest_path: Optional[str] = None) -> str:
        """Copy the last N seconds of the growing PCM WAV. Session keeps recording."""
        seconds = max(0.1, float(seconds or 0))
        src = self._path
        if not src or not os.path.isfile(src):
            raise RuntimeError("no capture file")
        if dest_path is None:
            parent = os.path.dirname(src)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            dest_path = os.path.join(parent, f"capture_clip_{stamp}.wav")
        channels = 2
        width = 2
        frame = channels * width
        bps = int(self._samplerate) * frame
        take = int(seconds * bps)
        take = take - (take % frame)
        with self._write_lock:
            try:
                size = os.path.getsize(src)
            except OSError as e:
                raise RuntimeError(str(e)) from e
            data_len = max(0, size - _WAV_HEADER_BYTES)
            take = min(data_len, take)
            take = take - (take % frame)
            with open(src, "rb") as f:
                header = f.read(_WAV_HEADER_BYTES)
                f.seek(_WAV_HEADER_BYTES + data_len - take)
                pcm = f.read(take)
        parent = os.path.dirname(dest_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with wave.open(dest_path, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(width)
            wf.setframerate(int(self._samplerate))
            wf.writeframes(pcm)
        del header
        return dest_path

    def copy_time_range(self, start_sec: float, end_sec: float, dest_path: Optional[str] = None) -> str:
        """Copy one time span of the growing PCM WAV. The session keeps recording."""
        start_sec = max(0.0, float(start_sec or 0))
        end_sec = max(start_sec, float(end_sec or 0))
        src = self._path
        if not src or not os.path.isfile(src):
            raise RuntimeError("no capture file")
        if dest_path is None:
            parent = os.path.dirname(src)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            dest_path = os.path.join(parent, f"capture_span_{stamp}.wav")
        channels = 2
        width = 2
        frame = channels * width
        bps = int(self._samplerate) * frame
        start_b = int(start_sec * bps)
        end_b = int(end_sec * bps)
        start_b -= start_b % frame
        end_b -= end_b % frame
        with self._write_lock:
            try:
                size = os.path.getsize(src)
            except OSError as e:
                raise RuntimeError(str(e)) from e
            data_len = max(0, size - _WAV_HEADER_BYTES)
            end_b = min(data_len, max(0, end_b))
            start_b = min(start_b, end_b)
            with open(src, "rb") as handle:
                handle.seek(_WAV_HEADER_BYTES + start_b)
                pcm = handle.read(end_b - start_b)
        parent = os.path.dirname(dest_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with wave.open(dest_path, "wb") as wf:
            wf.setnchannels(channels)
            wf.setsampwidth(width)
            wf.setframerate(int(self._samplerate))
            wf.writeframes(pcm)
        return dest_path

    def _note_energy(self, samples) -> None:
        try:
            rms = float((samples * samples).mean()) ** 0.5
        except Exception:
            return
        self._last_rms = rms
        if rms >= 0.008:
            self._last_sound_at = time.time()

    def _run(self) -> None:
        try:
            self._record_loop()
        except Exception as e:
            self._error = str(e)
        finally:
            self._running = False
            marker = self._path + _INPROGRESS_SUFFIX
            try:
                if os.path.isfile(marker):
                    os.remove(marker)
            except OSError:
                pass

    def _open_wav(self, path: str, samplerate: int):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        wf = wave.open(path, "wb")
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(samplerate)
        try:
            with open(path + _INPROGRESS_SUFFIX, "w", encoding="utf-8") as marker:
                marker.write("recording\n")
        except OSError:
            pass
        return wf

    def _write_float_stereo(self, wf, stereo, write_lock: threading.Lock) -> None:
        import numpy as np

        if stereo is None or getattr(stereo, "size", 0) == 0:
            return
        clipped = np.clip(stereo, -1.0, 1.0)
        self._note_energy(clipped)
        pcm = (clipped * 32767.0).astype("<i2")
        with write_lock:
            wf.writeframes(pcm.tobytes())
            handle = getattr(wf, "_file", None)
            if handle is not None:
                try:
                    handle.flush()
                except Exception:
                    pass

    def _record_loop(self) -> None:
        import numpy as np
        import sounddevice as sd

        from whisperfast.i18n import t

        samplerate = int(self._samplerate)
        blocksize = 2048
        loopback = None
        loopback_err = ""
        if self._include_system:
            try:
                from whisperfast.core.wasapi_loopback import (
                    LoopbackMix,
                    WasapiLoopback,
                    resolve_endpoint_id,
                )

                endpoint = resolve_endpoint_id(self._loopback_device)
                if endpoint:
                    loopback = WasapiLoopback(endpoint_id=endpoint, samplerate=samplerate)
                else:
                    loopback = LoopbackMix(samplerate=samplerate)
                loopback.open()
            except Exception as e:
                loopback = None
                loopback_err = str(e) or e.__class__.__name__
        mic_dev = None
        if self._include_mic:
            try:
                mic_dev = sd.default.device[0]
            except Exception:
                mic_dev = None

        if loopback is not None and self._include_mic:
            try:
                self._record_two_streams(sd, np, mic_dev, loopback, samplerate, blocksize)
                return
            except RuntimeError as e:
                if str(e) == "no audio captured":
                    raise
                loopback_err = str(e)
            except Exception as e:
                loopback_err = str(e) or e.__class__.__name__
            finally:
                loopback.close()
                loopback = None
        if loopback is not None and not self._include_mic:
            try:
                self._record_system_only(np, loopback, samplerate)
                return
            except RuntimeError as e:
                if str(e) == "no audio captured":
                    raise
                loopback_err = str(e)
            except Exception as e:
                loopback_err = str(e) or e.__class__.__name__
            finally:
                loopback.close()
                loopback = None
        if loopback is not None:
            loopback.close()
        if self._include_system:
            self._note(t("capture_loopback_failed", error=loopback_err or "unknown"))
        self._channel_mode = "mic"
        self._record_mic_only(sd, np, mic_dev, samplerate, blocksize)

    def _record_mic_only(self, sd, np, mic_dev, samplerate, blocksize) -> None:
        write_lock = self._write_lock
        wf = self._open_wav(self._path, samplerate)
        wrote = False

        def mix_callback(indata, frames_n, time_info, status):
            nonlocal wrote
            del frames_n, time_info, status
            if self._paused.is_set():
                return
            mono = indata[:, :1] if indata.ndim > 1 else indata.reshape(-1, 1)
            stereo = np.repeat(mono, 2, axis=1)
            self._write_float_stereo(wf, stereo, write_lock)
            wrote = True

        try:
            kwargs = {"samplerate": samplerate, "blocksize": blocksize, "dtype": "float32"}
            with sd.InputStream(device=mic_dev, channels=1, callback=mix_callback, **kwargs):
                while not self._stop.wait(0.1):
                    pass
        finally:
            with write_lock:
                wf.close()
        if not wrote and os.path.isfile(self._path) and os.path.getsize(self._path) <= _WAV_HEADER_BYTES:
            try:
                os.remove(self._path)
            except OSError:
                pass
            raise RuntimeError("no audio captured")

    def _record_system_only(self, np, loopback, samplerate) -> None:
        self._channel_mode = "system"
        write_lock = self._write_lock
        wf = self._open_wav(self._path, samplerate)
        wrote = False
        try:
            while not self._stop.wait(0.05):
                chunk = loopback.read()
                if self._paused.is_set() or chunk.size == 0:
                    continue
                stereo = np.column_stack((chunk, chunk))
                self._write_float_stereo(wf, stereo, write_lock)
                wrote = True
        finally:
            with write_lock:
                wf.close()
        if not wrote and os.path.isfile(self._path) and os.path.getsize(self._path) <= _WAV_HEADER_BYTES:
            try:
                os.remove(self._path)
            except OSError:
                pass
            raise RuntimeError("no audio captured")

    def _record_two_streams(self, sd, np, mic_dev, loopback, samplerate, blocksize):
        self._channel_mode = "split"
        write_lock = self._write_lock
        state_lock = threading.Lock()
        mic_buf = np.zeros(0, dtype=np.float32)
        loop_buf = np.zeros(0, dtype=np.float32)
        wf = self._open_wav(self._path, samplerate)
        wrote = False

        def flush_aligned():
            nonlocal mic_buf, loop_buf, wrote
            with state_lock:
                n = min(len(mic_buf), len(loop_buf))
                if n <= 0:
                    return
                stereo = np.column_stack((mic_buf[:n], loop_buf[:n]))
                mic_buf = mic_buf[n:]
                loop_buf = loop_buf[n:]
            self._write_float_stereo(wf, stereo, write_lock)
            wrote = True

        def cb_mic(indata, frames, time_info, status):
            del frames, time_info, status
            if self._paused.is_set():
                return
            chunk = indata[:, 0] if indata.ndim > 1 else indata.reshape(-1)
            with state_lock:
                nonlocal mic_buf
                mic_buf = np.concatenate((mic_buf, chunk.astype(np.float32, copy=False)))
            flush_aligned()

        try:
            with sd.InputStream(
                device=mic_dev,
                channels=1,
                samplerate=samplerate,
                blocksize=blocksize,
                dtype="float32",
                callback=cb_mic,
            ):
                while not self._stop.wait(0.05):
                    chunk = loopback.read()
                    if self._paused.is_set() or chunk.size == 0:
                        continue
                    with state_lock:
                        loop_buf = np.concatenate((loop_buf, chunk.astype(np.float32, copy=False)))
                    flush_aligned()
            flush_aligned()
        finally:
            with write_lock:
                wf.close()
        if not wrote and os.path.isfile(self._path) and os.path.getsize(self._path) <= _WAV_HEADER_BYTES:
            try:
                os.remove(self._path)
            except OSError:
                pass
            raise RuntimeError("no audio captured")


_session: Optional[CaptureSession] = None
_session_lock = threading.Lock()


def get_capture_session() -> CaptureSession:
    global _session
    with _session_lock:
        if _session is None:
            _session = CaptureSession()
        return _session


def default_capture_dir() -> str:
    from whisperfast.config import BASE_DIR

    return os.path.join(BASE_DIR, "captures")
