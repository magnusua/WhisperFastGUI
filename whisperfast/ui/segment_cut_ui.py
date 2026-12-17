"""Non-modal cutter: one window per queue file, any number of ranges."""
from __future__ import annotations

import os
import threading
import tkinter as tk
from tkinter import messagebox, ttk

from whisperfast.core.segment_cut import (
    cut_media,
    find_sibling_srt,
    folder_name,
    prompts_already_used,
    select_ranges,
    slice_cues,
    write_sliced_transcript,
)
from whisperfast.i18n import t
from whisperfast.srt_parse import parse_srt_file
from whisperfast.ui.dialogs import center_toplevel
from whisperfast.utils import format_timestamp, get_audio_duration_seconds


def _window_key(path: str) -> str:
    try:
        return os.path.normcase(os.path.abspath(path))
    except OSError:
        return os.path.normcase(path or "")


def show_segment_cut_window(app, index: int):
    if index < 0 or index >= len(app.queue):
        return None
    path = app.queue[index].get("path") or ""
    if not path or not os.path.isfile(path):
        messagebox.showinfo(t("cut_window_title", name=""), t("file_skipped", name=os.path.basename(path or "?")), parent=app.root)
        return None
    key = _window_key(path)
    windows = getattr(app, "_segment_cut_windows", None)
    if windows is None:
        windows = {}
        app._segment_cut_windows = windows
    existing = windows.get(key)
    if existing is not None:
        try:
            if existing.winfo_exists():
                existing.lift()
                existing.focus_force()
                return existing
        except tk.TclError:
            windows.pop(key, None)

    duration = get_audio_duration_seconds(path) or 0.0
    if duration <= 0:
        stored = app.queue[index].get("end") or ""
        from whisperfast.utils import parse_timestamp_to_seconds

        duration = parse_timestamp_to_seconds(stored) or 0.0
    if duration <= 0:
        messagebox.showinfo(t("cut_window_title", name=os.path.basename(path)), t("cut_invalid_time"), parent=app.root)
        return None

    name = os.path.basename(path)
    dialog = tk.Toplevel(app.root)
    dialog.title(t("cut_window_title", name=name))
    dialog.transient(app.root)
    dialog.minsize(520, 220)
    dialog.geometry("640x280")

    header = ttk.Frame(dialog, padding=(10, 8, 10, 0))
    header.pack(fill="x")
    ttk.Label(header, text=name).pack(side="left")
    ttk.Label(header, text=format_timestamp(duration)).pack(side="right")

    rows_frame = ttk.Frame(dialog, padding=(10, 6, 10, 0))
    rows_frame.pack(fill="both", expand=True)

    full_start = format_timestamp(0)
    full_end = format_timestamp(duration)
    row_vars = []

    def _add_row():
        row_vars.append((tk.StringVar(value=full_start), tk.StringVar(value=full_end)))
        _rebuild()

    def _remove_row(idx):
        if len(row_vars) <= 1:
            return
        del row_vars[idx]
        _rebuild()

    def _rebuild():
        for child in rows_frame.winfo_children():
            child.destroy()
        for i, (start_var, end_var) in enumerate(row_vars):
            line = ttk.Frame(rows_frame)
            line.pack(fill="x", pady=2)
            ttk.Label(line, text=t("cut_segment", n=i + 1), width=14).pack(side="left")
            ttk.Label(line, text=t("col_start")).pack(side="left", padx=(4, 2))
            ttk.Entry(line, textvariable=start_var, width=16).pack(side="left")
            ttk.Label(line, text=t("col_end")).pack(side="left", padx=(8, 2))
            ttk.Entry(line, textvariable=end_var, width=16).pack(side="left")
            if len(row_vars) > 1:
                ttk.Button(line, text="\u00d7", width=3, command=lambda n=i: _remove_row(n)).pack(
                    side="left", padx=(6, 0)
                )
        ttk.Button(rows_frame, text="+", width=3, command=_add_row).pack(anchor="w", pady=(6, 0))

    _add_row()

    also = tk.BooleanVar(value=True)
    bottom = ttk.Frame(dialog, padding=10)
    bottom.pack(fill="x")
    ttk.Checkbutton(bottom, text=t("cut_also_text"), variable=also).pack(side="left")
    run_btn = ttk.Button(bottom, text=t("cut_execute"))
    run_btn.pack(side="right")

    def _finish(messages, txt_paths, prompts, failed):
        for msg in messages:
            try:
                app.log(msg)
            except Exception:
                pass
        if txt_paths:
            try:
                app.ai_jobs.start_cut_texts(txt_paths, prompts)
            except Exception as e:
                app.log(t("cut_failed", name=name, error=str(e)))
        try:
            if dialog.winfo_exists():
                run_btn.config(state="normal")
                if failed and not messages:
                    messagebox.showinfo(
                        dialog.title(),
                        t("cut_failed", name=name, error=failed),
                        parent=dialog,
                    )
        except tk.TclError:
            pass

    def _worker(jobs, cues, prompts):
        messages = []
        txt_paths = []
        failed = ""
        written = []
        try:
            for job in jobs:
                audio_out = job["audio"]
                err = cut_media(path, audio_out, job["start"], job["end"])
                if err:
                    failed = err
                    messages.append(t("cut_failed", name=os.path.basename(audio_out), error=err))
                    continue
                written.append(audio_out)
                if job.get("srt") and job.get("txt"):
                    sliced = slice_cues(cues, job["start"], job["end"])
                    write_sliced_transcript(sliced, job["srt"], job["txt"])
                    written.extend([job["srt"], job["txt"]])
                    txt_paths.append(job["txt"])
                messages.append(t("cut_saved", name=os.path.basename(audio_out)))
            if written:
                try:
                    app.queue_ctrl.register_output_paths(written)
                except Exception:
                    pass
        except Exception as e:
            failed = str(e)
            messages.append(t("cut_failed", name=name, error=failed))
        app.root.after(0, lambda: _finish(messages, txt_paths, prompts, failed))

    def _execute():
        rows = [(start.get(), end.get()) for start, end in row_vars]
        status, ranges = select_ranges(rows, duration)
        if status == "unchanged":
            messagebox.showinfo(dialog.title(), t("cut_need_change"), parent=dialog)
            return
        if status == "invalid":
            messagebox.showinfo(dialog.title(), t("cut_invalid_time"), parent=dialog)
            return
        with_text = bool(also.get())
        srt_src = find_sibling_srt(path) if with_text else ""
        if with_text and not srt_src:
            app.log(t("cut_no_srt", name=name))
        cues = parse_srt_file(srt_src) if srt_src else []
        prompts = prompts_already_used(path) if srt_src else []
        stem = os.path.splitext(name)[0]
        ext = os.path.splitext(path)[1]
        parent = os.path.dirname(os.path.abspath(path))
        jobs = []
        for start, end in ranges:
            folder = os.path.join(parent, folder_name(start, end))
            audio_dest = os.path.join(folder, stem + ext)
            group = [audio_dest]
            srt_dest = os.path.join(folder, stem + ".srt")
            txt_dest = os.path.join(folder, stem + ".txt")
            if srt_src:
                group.extend([srt_dest, txt_dest])
            try:
                resolved = app.resolve_output_paths(group)
            except Exception:
                resolved = group
            if not resolved or not resolved[0]:
                app.log(t("file_exists_skipped", name=os.path.basename(audio_dest)))
                continue
            job = {"start": start, "end": end, "audio": resolved[0], "srt": "", "txt": ""}
            if srt_src and len(resolved) >= 3 and resolved[1] and resolved[2]:
                job["srt"] = resolved[1]
                job["txt"] = resolved[2]
            jobs.append(job)
        if not jobs:
            return
        run_btn.config(state="disabled")
        threading.Thread(target=_worker, args=(jobs, cues, prompts), daemon=True).start()

    run_btn.config(command=_execute)

    def _on_close():
        windows.pop(key, None)
        try:
            dialog.destroy()
        except tk.TclError:
            pass

    dialog.protocol("WM_DELETE_WINDOW", _on_close)
    windows[key] = dialog
    center_toplevel(app, dialog)
    return dialog
