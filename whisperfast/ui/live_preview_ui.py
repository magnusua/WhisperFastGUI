"""Live transcript window: original text, AI cleanup, and save beside the recording."""
from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from tkinter import ttk

from whisperfast.core.capture import get_capture_session
from whisperfast.core.live_ai import LiveAiUnavailable, improve_transcript
from whisperfast.core.live_preview import (
    is_running,
    last_error,
    preview_activity,
    preview_generation,
    snapshot_lines,
    snapshot_text,
    stop_preview,
)
from whisperfast.core.live_save import (
    TAB_WORD_THRESHOLD,
    live_folder,
    next_chunk,
    relocate_folder,
    speech_word_count,
    write_live_files,
)
from whisperfast.i18n import t
from whisperfast.ui import toolbar_icons
from whisperfast.ui.dialogs import center_toplevel
from whisperfast.ui.widgets import Tooltip


def show_live_preview(app):
    existing = getattr(app, "_live_preview_ctl", None)
    if existing is not None and existing.alive():
        existing.adopt_current_session()
        existing.lift()
        return existing.dialog
    ctl = LivePreviewWindow(app)
    ctl.open()
    return ctl.dialog


def persist_live(app, bundle: dict, audio_path: str, quiet: bool = False) -> str:
    """Write the bundle next to audio_path. Move a folder saved beside the draft WAV."""
    if not bundle or not audio_path:
        return ""
    folder = live_folder(audio_path)
    previous = str(bundle.get("folder") or "")
    if previous:
        relocate_folder(previous, folder)
    written = write_live_files(folder, bundle)
    if not written:
        return ""
    bundle["folder"] = folder
    bundle["audio"] = audio_path
    app._live_pending_save = bundle
    app._live_save_audio = audio_path
    ctrl = getattr(app, "queue_ctrl", None)
    register = getattr(ctrl, "register_output_paths", None) if ctrl is not None else None
    if callable(register):
        try:
            register(written)
        except Exception:
            pass
    log = getattr(app, "log", None)
    if callable(log) and not quiet:
        try:
            log(t("live_saved", path=folder))
        except Exception:
            pass
    return folder


class LivePreviewWindow:
    def __init__(self, app):
        self.app = app
        self.dialog = None
        self.text = None
        self.ai_text = None
        self.notebook = None
        self.hint = None
        self.err = None
        self.stop_btn = None
        self.pause_btn = None
        self.resume_btn = None
        self.lang_btn = None
        self._tips = []
        self.host = None
        self._closed = False
        self._skip_save = False
        self._tabs = False
        self._pushed_original = ""
        self._pushed_ai = ""
        self._machine_ai = ""
        self._sent_before = -1.0
        self._already_sent = False
        self._ai_busy = False
        self._ai_disabled = False
        self._flush_after = False
        self._retry_after = 0.0
        self._status = ""
        self._bundle = {
            "original": "",
            "original_edited": "",
            "ai": "",
            "ai_edited": "",
            "folder": "",
        }
        self._queue = queue.Queue()
        self._provider = "cursor"
        self._credentials = {}
        self._generation = preview_generation()
        jobs = getattr(app, "ai_jobs", None)
        if jobs is not None and hasattr(jobs, "credentials"):
            try:
                self._credentials = dict(jobs.credentials() or {})
            except Exception:
                self._credentials = {}
        provider = getattr(app, "ai_provider", None)
        if provider is not None:
            try:
                self._provider = provider.get() or "cursor"
            except Exception:
                self._provider = "cursor"
        self._worker = threading.Thread(target=self._ai_loop, daemon=True, name="ftw-live-ai")

    def alive(self) -> bool:
        if self._closed or self.dialog is None:
            return False
        try:
            return bool(self.dialog.winfo_exists())
        except tk.TclError:
            return False

    def adopt_current_session(self) -> None:
        """A new recording reused this window, so AI chunks start over."""
        self._generation = preview_generation()
        self._sent_before = -1.0
        self._already_sent = False
        self._machine_ai = ""
        self._pushed_original = ""
        self._pushed_ai = ""
        self._ai_disabled = False
        self._status = ""
        self._bundle = {
            "original": "",
            "original_edited": "",
            "ai": "",
            "ai_edited": "",
            "folder": "",
        }
        for widget in (self.text, self.ai_text):
            if widget is None:
                continue
            try:
                widget.delete("1.0", "end")
            except tk.TclError:
                pass

    def lift(self) -> None:
        if not self.alive():
            return
        try:
            self.dialog.lift()
        except tk.TclError:
            pass

    def open(self) -> None:
        app = self.app
        dialog = tk.Toplevel(app.root)
        self.dialog = dialog
        dialog.title(t("live_preview_title"))
        dialog.transient(app.root)
        dialog.geometry("640x420")
        dialog.minsize(460, 280)
        frame = ttk.Frame(dialog, padding=8)
        frame.pack(fill="both", expand=True)

        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        photos = getattr(app, "_toolbar_photos", None) or {}
        self.stop_btn = ttk.Button(bar, command=self._stop)
        self.stop_btn.pack(side="left", padx=(0, 4))
        self.pause_btn = ttk.Button(bar, command=self._pause)
        self.pause_btn.pack(side="left", padx=(0, 4))
        self.resume_btn = ttk.Button(bar, command=self._resume)
        self.resume_btn.pack(side="left")
        self.lang_btn = ttk.Button(bar, command=self._choose_language)
        self.lang_btn.pack(side="right")
        toolbar_icons.set_icon(self.stop_btn, photos, "capture_stop")
        toolbar_icons.set_icon(self.pause_btn, photos, "capture_pause")
        toolbar_icons.set_icon(self.resume_btn, photos, "capture_resume")
        self._apply_lang_icon()
        for widget, key in (
            (self.stop_btn, "capture_stop"),
            (self.pause_btn, "capture_pause"),
            (self.resume_btn, "capture_resume"),
            (self.lang_btn, "tooltip_language_switcher"),
        ):
            self._tips.append(Tooltip(widget, key, is_key=True))

        self.hint = ttk.Label(frame, text=t("live_preview_hint"), wraplength=600, justify="left")
        self.hint.pack(anchor="w", pady=(8, 0))
        self.host = ttk.Frame(frame)
        self.host.pack(fill="both", expand=True, pady=(6, 0))
        self.text = tk.Text(self.host, wrap="word", height=12, font=("Segoe UI", 11), undo=True)
        self.text.pack(fill="both", expand=True)
        self.err = ttk.Label(frame, text="", wraplength=600, justify="left")
        self.err.pack(anchor="w", pady=(4, 0))

        dialog.protocol("WM_DELETE_WINDOW", self._on_close)
        center_toplevel(app, dialog)
        app._live_preview_window = dialog
        app._live_preview_ctl = self
        self._worker.start()
        self._tick()

    def bundle_for_save(self) -> dict:
        waiting = t("live_preview_waiting")
        machine = snapshot_text()
        if machine.strip() == waiting.strip():
            machine = ""
        edited = self._widget_text(self.text)
        if edited.strip() == waiting.strip():
            edited = machine
        ai_edited = self._widget_text(self.ai_text) if self.ai_text is not None else self._machine_ai
        if _norm(ai_edited) == _norm(self._pushed_ai) or not self._tabs:
            ai_edited = self._machine_ai
        self._bundle["original"] = machine
        self._bundle["original_edited"] = edited
        self._bundle["ai"] = self._machine_ai
        self._bundle["ai_edited"] = ai_edited
        return self._bundle

    def flush_pending(self) -> None:
        self._flush_after = True
        self._enqueue_chunk(flush=True)

    def close_after_stop(self) -> None:
        self._skip_save = True
        self._closed = True
        self._destroy()

    def _choose_language(self) -> None:
        choose = getattr(self.app, "_show_recog_lang_dialog", None)
        if callable(choose):
            choose()
        self._apply_lang_icon()

    def _apply_lang_icon(self) -> None:
        if self.lang_btn is None:
            return
        label = "RU"
        reader = getattr(self.app, "_recog_lang_label", None)
        var = getattr(self.app, "lang_mode", None)
        if callable(reader) and var is not None:
            try:
                label = str(reader(var.get()) or "RU").upper()
            except tk.TclError:
                label = "RU"
        key = {"RU": "lang_ru", "UK": "lang_uk", "EN": "lang_en"}.get(label, "lang_auto")
        photos = getattr(self.app, "_toolbar_photos", None) or {}
        toolbar_icons.set_icon(self.lang_btn, photos, key)

    def _stop(self) -> None:
        from whisperfast.ui.capture_ui import stop_capture

        stop_capture(self.app)

    def _pause(self) -> None:
        from whisperfast.ui.capture_ui import toggle_pause

        session = get_capture_session()
        if session.running and not session.paused:
            toggle_pause(self.app)
        self._refresh_buttons()

    def _resume(self) -> None:
        from whisperfast.ui.capture_ui import toggle_pause

        session = get_capture_session()
        if session.running and session.paused:
            toggle_pause(self.app)
        self._refresh_buttons()

    def _on_close(self) -> None:
        if self._skip_save:
            self.close_after_stop()
            return
        self.flush_pending()
        bundle = self.bundle_for_save()
        path = ""
        try:
            path = get_capture_session().path or ""
        except Exception:
            path = ""
        if path:
            persist_live(self.app, bundle, path)
        try:
            stop_preview()
        except Exception:
            pass
        self._closed = True
        self._destroy()

    def _destroy(self) -> None:
        dialog = self.dialog
        if dialog is not None:
            try:
                dialog.destroy()
            except tk.TclError:
                pass
        app = self.app
        if getattr(app, "_live_preview_ctl", None) is self:
            app._live_preview_ctl = None
        if getattr(app, "_live_preview_window", None) is dialog:
            app._live_preview_window = None

    def _tick(self) -> None:
        if self._closed or not self.alive():
            return
        self._refresh_text()
        self._refresh_buttons()
        self._maybe_open_tabs()
        self._enqueue_chunk(flush=False)
        self._show_status()
        try:
            self.dialog.after(1000, self._tick)
        except tk.TclError:
            pass

    def _refresh_buttons(self) -> None:
        try:
            session = get_capture_session()
            running = bool(session.running)
            paused = bool(session.paused)
        except Exception:
            running = False
            paused = False
        self._set_state(self.stop_btn, running)
        self._set_state(self.pause_btn, running and not paused)
        self._set_state(self.resume_btn, running and paused)
        self._apply_lang_icon()

    def _refresh_text(self) -> None:
        if self.text is None:
            return
        body = snapshot_text() or t("live_preview_waiting")
        self._replace_if_clean(self.text, body, "_pushed_original")

    def _maybe_open_tabs(self) -> None:
        if self._tabs:
            return
        if speech_word_count(snapshot_lines()) <= TAB_WORD_THRESHOLD:
            return
        self._tabs = True
        current = self._widget_text(self.text)
        edited = _norm(current) != _norm(self._pushed_original)
        body = current if edited else (snapshot_text() or current)
        old = self.text
        try:
            old.pack_forget()
        except tk.TclError:
            pass
        self.notebook = ttk.Notebook(self.host)
        self.notebook.pack(fill="both", expand=True)
        original_tab = ttk.Frame(self.notebook)
        ai_tab = ttk.Frame(self.notebook)
        self.notebook.add(original_tab, text=t("live_tab_original"))
        self.notebook.add(ai_tab, text=t("live_tab_ai"))
        # A text widget cannot move into a notebook tab. Packing it there
        # leaves it behind the notebook, so the Original tab looks empty.
        self.text = tk.Text(original_tab, wrap="word", height=12, font=("Segoe UI", 11), undo=True)
        self.text.pack(fill="both", expand=True)
        if body:
            self.text.insert("1.0", body)
            self.text.see("end")
        if not edited:
            self._pushed_original = body
        try:
            old.destroy()
        except tk.TclError:
            pass
        self.ai_text = tk.Text(ai_tab, wrap="word", height=12, font=("Segoe UI", 11), undo=True)
        self.ai_text.pack(fill="both", expand=True)
        if self._machine_ai:
            self.ai_text.insert("1.0", self._machine_ai)
            self._pushed_ai = self._machine_ai
        try:
            self.hint.config(text=t("live_preview_hint_ai"))
        except tk.TclError:
            pass

    def _stale(self) -> bool:
        return preview_generation() != self._generation

    def _enqueue_chunk(self, flush: bool) -> None:
        if self._stale() or self._ai_disabled:
            return
        if self._ai_busy:
            if flush:
                self._flush_after = True
            return
        if time.time() < self._retry_after and not flush:
            return
        if not self._tabs and not flush:
            return
        if flush and speech_word_count(snapshot_lines()) <= TAB_WORD_THRESHOLD:
            return
        you = t("live_you")
        them = t("live_them")
        text, until = next_chunk(
            snapshot_lines(),
            self._sent_before,
            you,
            them,
            flush=flush,
            already_sent=self._already_sent,
        )
        if not text:
            return
        self._flush_after = False
        self._ai_busy = True
        self._status = t("live_ai_working")
        self._queue.put((text, until, self._generation))

    def _ai_loop(self) -> None:
        while True:
            text, until, generation = self._queue.get()
            try:
                improved = improve_transcript(self._provider, self._credentials, text)
            except LiveAiUnavailable:
                self._post(lambda gen=generation: self._ai_unavailable(gen))
                continue
            except Exception as exc:
                message = str(exc)
                self._post(lambda msg=message, gen=generation: self._ai_failed(msg, gen))
                continue
            self._post(lambda body=improved, mark=until, gen=generation: self._ai_arrived(body, mark, gen))

    def _post(self, fn) -> None:
        root = getattr(self.app, "root", None)
        if root is not None:
            try:
                root.after(0, fn)
                return
            except tk.TclError:
                pass
        try:
            fn()
        except tk.TclError:
            pass

    def _ai_unavailable(self, generation: int) -> None:
        self._ai_busy = False
        if generation != self._generation:
            return
        self._ai_disabled = True
        self._status = t("live_ai_need_key")
        self._log_once(self._status)
        self._show_status()

    def _ai_failed(self, message: str, generation: int) -> None:
        self._ai_busy = False
        if generation != self._generation:
            return
        self._ai_fails = getattr(self, "_ai_fails", 0) + 1
        self._status = t("live_ai_error", error=message)
        self._log_once(self._status)
        self._show_status()
        if self._ai_fails > 2:
            return
        if self._flush_after or not self.alive():
            self._retry_after = 0.0
            self._enqueue_chunk(flush=True)
            return
        self._retry_after = time.time() + 5.0

    def _ai_arrived(self, improved: str, until: float, generation: int) -> None:
        improved = (improved or "").strip()
        self._ai_busy = False
        if generation != self._generation:
            return
        self._ai_fails = 0
        self._retry_after = 0.0
        self._sent_before = until
        self._already_sent = True
        self._status = ""
        if not improved:
            if not self._stale():
                follow = self._flush_after
                self._flush_after = False
                self._enqueue_chunk(flush=follow)
            return
        previous = self._machine_ai
        self._machine_ai = (previous + "\n" + improved).strip() if previous else improved
        if self.alive() and self.ai_text is not None:
            current = self._widget_text(self.ai_text)
            if _norm(current) == _norm(self._pushed_ai):
                self._replace_if_clean(self.ai_text, self._machine_ai, "_pushed_ai", force=True)
            else:
                prefix = "\n" if current.strip() else ""
                self.ai_text.insert("end", prefix + improved)
                self.ai_text.see("end")
        elif self._closed:
            self._bundle["ai"] = self._machine_ai
            edited = str(self._bundle.get("ai_edited") or "")
            if _norm(edited) == _norm(previous) or not edited.strip():
                self._bundle["ai_edited"] = self._machine_ai
            audio = str(self._bundle.get("audio") or "")
            if audio:
                persist_live(self.app, self._bundle, audio, quiet=True)
        self._show_status()
        if self._stale():
            return
        follow = self._flush_after
        self._flush_after = False
        self._enqueue_chunk(flush=follow)

    def _log_once(self, message: str) -> None:
        text = (message or "").strip()
        if not text or text == getattr(self, "_logged_note", ""):
            return
        self._logged_note = text
        log = getattr(self.app, "log", None)
        if callable(log):
            try:
                log(text)
            except Exception:
                pass

    def _show_status(self) -> None:
        if self.err is None or not self.alive():
            return
        parts = []
        if self._status:
            parts.append(self._status)
        err = last_error()
        if err:
            parts.append(err)
            self._log_once(err)
        activity = preview_activity()
        if activity == "load":
            parts.append(t("live_preview_loading"))
        elif activity == "decode":
            parts.append(t("live_preview_decoding"))
        if not parts and not is_running() and not self._closed:
            parts.append("")
        try:
            self.err.config(text="\n".join(parts)[:300])
        except tk.TclError:
            pass

    def _replace_if_clean(self, widget, body: str, pushed_name: str, force: bool = False) -> None:
        if widget is None:
            return
        current = self._widget_text(widget)
        pushed = getattr(self, pushed_name)
        if not force and _norm(current) != _norm(pushed):
            return
        if _norm(current) == _norm(body):
            setattr(self, pushed_name, body)
            return
        try:
            _first, last = widget.yview()
        except tk.TclError:
            last = 1.0
        widget.delete("1.0", "end")
        widget.insert("1.0", body)
        setattr(self, pushed_name, body)
        try:
            if last >= 0.98:
                widget.see("end")
            else:
                widget.yview_moveto(_first)
        except tk.TclError:
            pass

    @staticmethod
    def _widget_text(widget) -> str:
        if widget is None:
            return ""
        try:
            return widget.get("1.0", "end-1c")
        except tk.TclError:
            return ""

    @staticmethod
    def _set_state(button, enabled: bool) -> None:
        if button is None:
            return
        try:
            button.config(state=("normal" if enabled else "disabled"))
        except tk.TclError:
            pass


def _norm(text: str) -> str:
    return (text or "").replace("\r\n", "\n").strip()
