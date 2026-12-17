"""AI-постпроцесинг: вибір промптів (кілька вікон одночасно), API/fallback, finish hooks.

Черга промптів незалежна від черги Whisper (`_process_queue_lock`):
транскрибація лише ставить AI-job і йде далі; виконання промптів іде
в окремому серійному воркері. Збій/зависання Cursor не блокує Whisper.
"""

from __future__ import annotations

import os
import queue
import threading
import time
import uuid
import tkinter as tk
from tkinter import messagebox

from whisperfast.i18n import t
from whisperfast.postprocess.ai_postprocess import start_ai_postprocess_async

_PROMPT_INPUT_EXTS = (".txt", ".md")


def _abspath_if(path: str) -> str:
    path = (path or "").strip()
    return os.path.abspath(path) if path else ""


def prompt_input_from_outputs(outputs, require_file: bool = False) -> str:
    """First transcript (.txt then .md) from a log/library outputs list."""
    ranked = []
    for out in outputs or []:
        if isinstance(out, str):
            path, role = out, ""
        elif isinstance(out, dict):
            path, role = (out.get("path") or ""), (out.get("role") or "").lower()
        else:
            continue
        path = str(path).strip()
        if not path:
            continue
        ext = os.path.splitext(path)[1].lower()
        if role not in ("txt", "md") and ext not in _PROMPT_INPUT_EXTS:
            continue
        rank = 0 if role == "txt" or ext == ".txt" else 1
        ranked.append((rank, path))
    ranked.sort(key=lambda item: item[0])
    for _, path in ranked:
        if not require_file or os.path.isfile(path):
            return _abspath_if(path)
    return ""


def prompt_input_from_entry(entry, require_file: bool = False) -> str:
    if not entry:
        return ""
    found = prompt_input_from_outputs(entry.get("outputs"), require_file=require_file)
    if found:
        return found
    src = (entry.get("source") or "").strip()
    if os.path.splitext(src)[1].lower() in _PROMPT_INPUT_EXTS:
        if not require_file or os.path.isfile(src):
            return _abspath_if(src)
    return ""


def prompt_input_from_archive_job(job, require_file: bool = True) -> str:
    if not job:
        return ""
    txt = (job.get("txt_path") or "").strip()
    if txt and (not require_file or os.path.isfile(txt)):
        return _abspath_if(txt)
    found = prompt_input_from_outputs(job.get("extra_outputs"), require_file=require_file)
    if found:
        return found
    return prompt_input_from_source(job.get("source") or "", require_file=require_file)


def prompt_input_from_source(
    path,
    library=None,
    log_store=None,
    require_file: bool = True,
) -> str:
    """Resolve a .txt/.md next to a queue/archive source file."""
    path = (path or "").strip()
    if not path:
        return ""
    path = os.path.abspath(path)
    ext = os.path.splitext(path)[1].lower()
    if ext in _PROMPT_INPUT_EXTS and (not require_file or os.path.isfile(path)):
        return path
    if library is not None:
        finder = getattr(library, "find_by_source", None)
        job = finder(path) if callable(finder) else None
        if job:
            found = prompt_input_from_archive_job(job, require_file=require_file)
            if found:
                return found
    if log_store is not None:
        entry = log_store.find_file_by_source(path) or log_store.find_file_by_output(path)
        found = prompt_input_from_entry(entry, require_file=require_file)
        if found:
            return found
    stem, _ = os.path.splitext(path)
    for cand in (stem + ".txt", stem + ".md"):
        if os.path.isfile(cand):
            return cand
    return ""
from whisperfast.postprocess.cursor_postprocess import (
    ensure_redactor_file,
    is_one_liner_output,
    open_redactor_file,
    parse_redactor_prompts,
    edited_output_path,
    prompt_label_from_output_path,
)


def _prompts_without_output(txt_path: str, prompts):
    """Prompts whose result file is not on disk yet, plus names already written."""
    pending = []
    existing_names = []
    for item in prompts or []:
        num = item[0]
        name = item[1] if len(item) > 1 else ""
        out = edited_output_path(txt_path, num, name)
        if out and os.path.isfile(out):
            existing_names.append(str(name or num))
        else:
            pending.append(item)
    return pending, existing_names
from whisperfast.postprocess.providers import (
    PROVIDER_CURSOR,
    get_provider,
    normalize_provider_id,
)
from whisperfast.setup.installer import install_dependencies
from whisperfast.ui import dialogs as ui_dialogs
from whisperfast.utils import play_finish_sound

# Зсув cascade для кількох вікон «Промты», щоб не накривали одне одне
_PROMPT_CASCADE_DX = 28
_PROMPT_CASCADE_DY = 28

# Верхня межа self._jobs у довгій tray-сесії; звільняємо найстаріші
# завершені job, щойно поріг перевищено (running/selecting/open-dialog не чіпаємо).
_MAX_RETAINED_JOBS = 2000


def apply_one_liner_brief(app, file_id, summary, source_path="") -> bool:
    """Copy one_liner text into archive, work-log header, and empty queue Brief."""
    from whisperfast.utils import normalize_queue_note

    text = normalize_queue_note(summary)
    if not text:
        return False
    lib = getattr(app, "library", None)
    if lib and file_id:
        existing = ((lib.get_job(file_id) or {}).get("summary") or "").strip()
        if existing:
            return False
        try:
            lib.set_meta(file_id, summary=text)
        except Exception:
            pass
    apply_note = getattr(app, "apply_file_note", None)
    if callable(apply_note) and file_id:
        try:
            apply_note(file_id, text, log_event=False)
        except Exception:
            pass
    else:
        panel = getattr(app, "log_panel", None)
        setter = getattr(panel, "set_file_note", None) if panel is not None else None
        if callable(setter) and file_id:
            try:
                setter(file_id, text)
            except Exception:
                pass
    media = source_path
    if lib and file_id:
        media = ((lib.get_job(file_id) or {}).get("source") or source_path or media)
    ctrl = getattr(app, "queue_ctrl", None)
    fill = getattr(ctrl, "set_note_if_empty_for_path", None)
    if callable(fill):
        for candidate in (media, source_path):
            if candidate:
                try:
                    fill(candidate, text)
                except Exception:
                    pass
    folder = os.path.dirname(source_path) if source_path else ""
    if folder:
        try:
            from whisperfast.core.session_store import write_summary

            written = write_summary(folder, text, source=source_path)
            reg = getattr(ctrl, "register_output_paths", None) if ctrl is not None else None
            if written and callable(reg):
                reg([written])
        except Exception:
            pass
    win = getattr(app, "_archive_window", None)
    if win is not None:
        refresh = getattr(win, "_wf_refresh", None)
        if callable(refresh):
            try:
                refresh()
            except Exception:
                pass
    return True


class AiJobQueue:
    """Оркестрація AI після TXT/MD: діалог промптів на кожен файл, finish hooks.

    Виконання провайдера (Cursor SDK тощо) — лише через `_submit_ai_work`
    (одна job за раз). Це окрема черга від `app._process_queue_lock` (Whisper).
    """

    def __init__(self, app):
        self.app = app
        self._lock = threading.Lock()
        self._pending = 0
        self._finish_sound_deferred = False
        self._all_complete_deferred = False
        self._jobs = {}
        # job_id з відкритим вікном «Промты» (кілька одночасно — норма)
        self._open_prompt_job_ids = set()
        # Сумісність зі старим кодом / overwrite-check
        self._prompt_dialog_job_id = None
        # Окрема серійна черга виконання промптів (не Whisper)
        self._run_q: queue.Queue = queue.Queue()
        self._worker_started = False
        self._worker_lock = threading.Lock()
        self._ai_active = 0

    def edit_redactor_file(self):
        open_redactor_file(log_func=self.app.log)

    def show_prompts_overview(self):
        """Вікно зі списком промптів; галочка = за замовчуванням; Змінити редагує body через тимчасовий MD."""
        dialog = getattr(self, "_overview_dialog", None)
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    refresh = getattr(dialog, "_wf_refresh_prompts", None)
                    if callable(refresh):
                        refresh()
                    dialog.lift()
                    dialog.focus_force()
                    return
            except tk.TclError:
                self._overview_dialog = None
        ensure_redactor_file()
        dialog = ui_dialogs.show_ai_prompts_overview_dialog(self.app)

        def _clear(event=None, dlg=dialog):
            if event is not None and event.widget is not dlg:
                return
            if getattr(self, "_overview_dialog", None) is dlg:
                self._overview_dialog = None

        dialog.bind("<Destroy>", _clear, add="+")
        self._overview_dialog = dialog
        return dialog

    def has_open_prompt_dialog(self) -> bool:
        """True, якщо хоча б одне вікно «Промты» відкрите."""
        return bool(self._open_prompt_job_ids)

    def whisper_queue_busy(self) -> bool:
        """True, поки крутиться черга транскрибації (окремий lock від AI)."""
        lock = getattr(self.app, "_process_queue_lock", None)
        try:
            return bool(lock is not None and lock.locked())
        except Exception:
            return False

    def _ensure_ai_worker(self) -> None:
        with self._worker_lock:
            if self._worker_started:
                return
            self._worker_started = True
            threading.Thread(
                target=self._ai_worker_loop,
                name="ftw-ai-queue",
                daemon=True,
            ).start()

    def _ai_worker_loop(self) -> None:
        while True:
            work = self._run_q.get()
            if work is None:
                self._run_q.task_done()
                break
            try:
                with self._lock:
                    self._ai_active += 1
                work()
            except Exception:
                pass
            finally:
                with self._lock:
                    self._ai_active = max(0, self._ai_active - 1)
                self._run_q.task_done()

    def _submit_ai_work(self, work) -> None:
        """Поставити виконання промптів у AI-чергу (або inline для тестів)."""
        # Юніт-тести: FakeApp._ai_inline=True — без фонового воркера.
        if getattr(self.app, "_ai_inline", False):
            work()
            return
        self._ensure_ai_worker()
        self._run_q.put(work)

    def wait_ai_idle(self, timeout: float = 5.0) -> bool:
        """Дочекатися порожньої AI-черги (для тестів)."""
        if getattr(self.app, "_ai_inline", False):
            return True
        self._ensure_ai_worker()
        deadline = time.monotonic() + max(0.05, float(timeout))
        while time.monotonic() < deadline:
            if self._run_q.unfinished_tasks == 0:
                with self._lock:
                    if self._ai_active == 0:
                        return True
            time.sleep(0.02)
        return False

    def maybe_log_all_complete(self, send_txt_to_ai, will_continue):
        """Лог «всі завдання виконано» лише після черги і (за потреби) після AI."""
        if will_continue:
            return
        if send_txt_to_ai:
            with self._lock:
                if self._pending > 0:
                    self._all_complete_deferred = True
                    return
        self.app.log(f"\n{t('all_tasks_complete')}")

    def maybe_play_finish_sound(self, play_requested, send_txt_to_ai, will_continue):
        """Звук лише після всієї транскрибації і (якщо увімкнено) усієї AI-постобробки."""
        if not play_requested or will_continue:
            return
        if send_txt_to_ai:
            with self._lock:
                if self._pending > 0:
                    self._finish_sound_deferred = True
                    return
        play_finish_sound()

    def _mark_queue_ai(self, job):
        fid = job.get("log_file_id")
        store = getattr(getattr(self.app, "log_panel", None), "_store", None)
        entry = store.get_file(fid) if store is not None and fid else None
        source = str((entry or {}).get("source") or "")
        ctrl = getattr(self.app, "queue_ctrl", None)
        if source and ctrl is not None:
            ctrl.set_result(source, ai_done=True, error="")

    def _job_begin(self):
        with self._lock:
            self._pending += 1

    def _job_end(self):
        play_now = False
        log_complete = False
        with self._lock:
            self._pending = max(0, self._pending - 1)
            if self._pending == 0:
                if self._all_complete_deferred:
                    self._all_complete_deferred = False
                    log_complete = True
                if self._finish_sound_deferred:
                    self._finish_sound_deferred = False
                    play_now = True
        if log_complete:
            self.app.log(f"\n{t('all_tasks_complete')}")
        if play_now:
            will_continue = (
                self.app.queue_ctrl.watch_pending_continue
                and any(not q.get("processed") for q in self.app.queue)
            )
            if not will_continue:
                play_finish_sound()
        try:
            from whisperfast.telegram.gui_bridge import maybe_deliver_telegram

            for job in list(self._jobs.values()):
                txt = job.get("txt_path")
                if str(job.get("status") or "") == "done":
                    self._mark_queue_ai(job)
                if txt:
                    maybe_deliver_telegram(self.app, source_path=None, file_id=job.get("log_file_id"))
        except Exception:
            pass
        self._prune_old_jobs()

    def _prune_old_jobs(self):
        """Evict the oldest resolved jobs once self._jobs exceeds _MAX_RETAINED_JOBS.

        Only "done"/"skipped" jobs with no open dialog are eligible, so this
        never touches a job the user could still be actively interacting with.
        """
        excess = len(self._jobs) - _MAX_RETAINED_JOBS
        if excess <= 0:
            return
        for job_id, job in list(self._jobs.items()):
            if excess <= 0:
                break
            if job.get("status") not in ("done", "skipped"):
                continue
            if job.get("dialog") is not None or job_id in self._open_prompt_job_ids:
                continue
            del self._jobs[job_id]
            excess -= 1

    def register_job(self, txt_path, export_md_to_docx=None, log_file_id=None):
        """Створює pending AI-job без логу/діалогу. Повертає job_id."""
        app = self.app
        do_export = (
            app.export_md_to_docx.get()
            if export_md_to_docx is None
            else bool(export_md_to_docx)
        )
        txt_path = os.path.abspath(txt_path)
        file_id = log_file_id or app.find_file_log_id(txt_path)
        job_id = uuid.uuid4().hex
        self._jobs[job_id] = {
            "id": job_id,
            "txt_path": txt_path,
            "export_md_to_docx": do_export,
            "provider_id": normalize_provider_id(app.ai_provider.get()),
            "status": "pending",  # pending | selecting | skipped | running | done
            "dialog": None,
            "log_file_id": file_id,
            "prompts": None,
        }
        self._job_begin()
        return job_id

    def log_select_prompt_action(self, msg, job_id):
        """Кнопка «Обрати промти» в секції Created files (або action-рядок без file-сесії)."""
        job = self._jobs.get(job_id) or {}
        file_id = job.get("log_file_id")
        cb = lambda jid=job_id: self.open_prompt_dialog(jid)
        if file_id:
            self.app.set_file_prompt_callback(file_id, cb)
        else:
            self.app.log_action(msg, cb)

    def _job_for_txt_path(self, txt_path: str):
        want = os.path.normcase(os.path.abspath(txt_path))
        for job in self._jobs.values():
            have = os.path.normcase(os.path.abspath(job.get("txt_path") or ""))
            if have == want:
                return job
        return None

    def start_prompts_for_path(self, source_or_txt, log_file_id=None, force_dialog=True) -> bool:
        """Open the prompt picker for a transcript (or a source that has one)."""
        app = self.app
        panel = getattr(app, "log_panel", None)
        store = getattr(panel, "_store", None) if panel is not None else None
        path = prompt_input_from_source(
            source_or_txt,
            library=getattr(app, "library", None),
            log_store=store,
            require_file=True,
        )
        if not path:
            return False
        existing = self._job_for_txt_path(path)
        if existing:
            if log_file_id and not existing.get("log_file_id"):
                existing["log_file_id"] = log_file_id
            if existing.get("status") == "running":
                return True
            if force_dialog:
                self.open_prompt_dialog(existing["id"])
                return True
            if self._maybe_autorun(existing):
                return True
            self.open_prompt_dialog(existing["id"])
            return True
        fid = log_file_id or (
            app.find_file_log_id(path) if hasattr(app, "find_file_log_id") else None
        )
        self.schedule_postprocess(path, log_file_id=fid, force_dialog=force_dialog)
        return True

    def start_prompts_for_log_file(self, file_id) -> bool:
        panel = getattr(self.app, "log_panel", None)
        entry = panel._store.get_file(file_id) if panel is not None else None
        path = prompt_input_from_entry(entry, require_file=True)
        if not path and entry:
            path = prompt_input_from_source(
                entry.get("source") or "",
                library=getattr(self.app, "library", None),
                log_store=getattr(panel, "_store", None),
                require_file=True,
            )
        if not path:
            if file_id and hasattr(self.app, "log_file_event"):
                self.app.log_file_event(t("ai_no_transcript"), file_id=file_id)
            else:
                self.app.log(t("ai_no_transcript"))
            return False
        return self.start_prompts_for_path(path, log_file_id=file_id)

    def schedule_postprocess(
        self,
        txt_path,
        cursor_api_key="",
        export_md_to_docx=None,
        job_id=None,
        log_file_id=None,
        force_dialog=False,
    ):
        """Після TXT/MD: клікабельний «Передаю в AI» + одразу вікно промптів для цього файлу."""
        del cursor_api_key  # сумісність виклику; ключі з settings / env
        app = self.app
        if job_id and job_id in self._jobs:
            job = self._jobs[job_id]
            txt_path = job["txt_path"]
            if export_md_to_docx is not None:
                job["export_md_to_docx"] = bool(export_md_to_docx)
            if log_file_id and not job.get("log_file_id"):
                job["log_file_id"] = log_file_id
        else:
            job_id = self.register_job(
                txt_path, export_md_to_docx=export_md_to_docx, log_file_id=log_file_id
            )
            job = self._jobs[job_id]
            txt_path = job["txt_path"]
        if job.get("log_file_id"):
            app.log_panel.attach_file(job["log_file_id"])
        file_name = os.path.basename(txt_path)
        self.log_select_prompt_action(t("ai_handoff", name=file_name), job_id)
        if not force_dialog and self._maybe_autorun(job):
            return
        # Одразу вікно для цього файлу (паралельно з іншими відкритими «Промты»)
        app.root.after(0, lambda jid=job_id: self.open_prompt_dialog(jid))

    def _auto_process_enabled(self, settings) -> bool:
        flag = getattr(self.app, "ai_auto_process", None)
        if flag is None:
            return bool(settings.get("ai_auto_process"))
        if hasattr(flag, "get"):
            return bool(flag.get())
        return bool(flag)

    def _maybe_autorun(self, job) -> bool:
        """Run matching prompt rules without a dialog. Returns True if handled."""
        from whisperfast.postprocess.cursor_postprocess import parse_redactor_prompts
        from whisperfast.postprocess.prompt_rules import first_matching_rule, select_prompts
        from whisperfast.postprocess.usage import budget_exceeded
        from whisperfast.settings import load_app_settings, normalize_default_prompt_nums
        from whisperfast.telegram.prompts_ask import resolve_prompt_nums_for_txt

        app = self.app
        settings = load_app_settings()
        if budget_exceeded(settings):
            fid = job.get("log_file_id")
            msg = t("ai_budget_paused")
            if fid:
                app.log_file_event(msg, file_id=fid)
            else:
                app.log(msg)
            job["status"] = "skipped"
            self._job_end()
            return True
        tg_nums = job.get("telegram_prompt_nums")
        if tg_nums is None:
            tg_nums = resolve_prompt_nums_for_txt(app, job.get("txt_path") or "")
            if tg_nums is not None:
                job["telegram_prompt_nums"] = list(tg_nums)
        if tg_nums is not None:
            nums = [int(n) for n in tg_nums if int(n) > 0]
            if not nums:
                # Explicit empty list from Telegram (e.g. social link, no reply).
                job["status"] = "skipped"
                fid = job.get("log_file_id")
                msg = t("telegram_ai_skipped_no_reply")
                if fid:
                    app.log_file_event(msg, file_id=fid)
                else:
                    app.log(msg)
                self._job_end()
                return True
        else:
            rules = getattr(app, "ai_prompt_rules", None)
            if rules is None:
                rules = settings.get("ai_prompt_rules") or []
            source = job.get("txt_path") or ""
            watch_dirs = []
            try:
                from whisperfast.core.queue_manager import parse_watch_dirs

                watch_dirs = parse_watch_dirs(app.watch_dir.get())
            except Exception:
                pass
            rule = first_matching_rule(rules, source, watch_dirs=watch_dirs)
            if rule:
                if not rule.get("skip_dialog"):
                    return False
                nums = rule.get("prompt_nums") or []
            elif not self._auto_process_enabled(settings):
                return False
            else:
                stored = getattr(app, "ai_default_prompt_nums", None)
                if stored is None:
                    stored = settings.get("ai_default_prompt_nums")
                nums = normalize_default_prompt_nums(stored)
        if not nums:
            return False
        ensure_redactor_file()
        selected = select_prompts(parse_redactor_prompts(), nums)
        if not selected:
            return False
        job["status"] = "running"
        provider_id = job.get("provider_id") or app.ai_provider.get()
        app.root.after(
            0,
            lambda: self.start_after_prompt_choice(job, selected, provider_id),
        )
        return True

    def pump_prompt_queue(self):
        """Сумісність: відкрити вікна для всіх pending/skipped без діалогу."""
        for job_id, job in list(self._jobs.items()):
            if job.get("status") in ("pending", "skipped") and not job.get("dialog"):
                self.open_prompt_dialog(job_id)

    def _unregister_open_dialog(self, job_id):
        self._open_prompt_job_ids.discard(job_id)
        if self._prompt_dialog_job_id == job_id:
            self._prompt_dialog_job_id = next(iter(self._open_prompt_job_ids), None)

    def _cascade_offset(self) -> tuple[int, int]:
        n = len(self._open_prompt_job_ids)
        return (n * _PROMPT_CASCADE_DX, n * _PROMPT_CASCADE_DY)

    def start_cut_texts(self, txt_paths, prompts=None):
        """Run the same prompts on each cut transcript, one after another.

        An empty prompt list opens one chooser; that choice is applied to every path.
        """
        paths = [os.path.abspath(p) for p in (txt_paths or []) if p]
        if not paths:
            return
        prompts = list(prompts or [])
        if prompts:
            provider = normalize_provider_id(self.app.ai_provider.get())
            for path in paths:
                job_id = self.register_job(path)
                job = self._jobs[job_id]
                job["status"] = "running"
                self.start_after_prompt_choice(job, prompts, provider)
            return
        job_id = self.register_job(paths[0])
        self.open_prompt_dialog(job_id, also_paths=paths[1:])

    def open_prompt_dialog(self, job_id, also_paths=None):
        """Відкриває (або піднімає) вікно вибору промптів для job. Кілька вікон — ОК."""
        app = self.app
        job = self._jobs.get(job_id)
        if not job:
            return
        if job["status"] == "running":
            return

        dialog = job.get("dialog")
        if dialog is not None:
            try:
                if dialog.winfo_exists():
                    dialog.lift()
                    dialog.focus_force()
                    return
            except tk.TclError:
                job["dialog"] = None
                self._unregister_open_dialog(job_id)

        # Повторний вибір після skip / після завершення AI
        if job["status"] in ("skipped", "done"):
            job["status"] = "pending"
            self._job_begin()

        ensure_redactor_file()
        prompts = parse_redactor_prompts()
        file_name = os.path.basename(job["txt_path"])
        if not prompts:
            fid = job.get("log_file_id")
            if fid:
                app.log_file_event(t("cursor_no_prompts"), file_id=fid)
            else:
                app.log(t("cursor_no_prompts"))
            job["status"] = "done"
            self._job_end()
            return

        job["status"] = "selecting"
        offset_x, offset_y = self._cascade_offset()
        self._open_prompt_job_ids.add(job_id)
        self._prompt_dialog_job_id = job_id

        def on_result(selected, provider_id):
            job["dialog"] = None
            self._unregister_open_dialog(job_id)
            provider_id = normalize_provider_id(provider_id)
            job["provider_id"] = provider_id
            app.ai_provider.set(provider_id)
            app._persist_settings()
            if selected is None:
                job["status"] = "skipped"
                fid = job.get("log_file_id")
                if fid:
                    app.log_file_event(t("ai_skipped", name=file_name), file_id=fid)
                else:
                    app.log(t("ai_skipped", name=file_name))
                self.log_select_prompt_action(t("ai_select_prompts_again"), job_id)
                self._job_end()
                return
            job["status"] = "running"
            self.start_after_prompt_choice(job, selected, provider_id)
            for extra in also_paths or []:
                extra_id = self.register_job(extra)
                extra_job = self._jobs[extra_id]
                extra_job["status"] = "running"
                self.start_after_prompt_choice(extra_job, selected, provider_id)

        dialog = ui_dialogs.show_ai_prompts_dialog(
            app,
            file_name,
            prompts,
            on_result,
            provider_id=job.get("provider_id") or app.ai_provider.get(),
            cascade_offset=(offset_x, offset_y),
            default_nums=getattr(app, "ai_default_prompt_nums", None),
        )
        job["dialog"] = dialog

    def credentials(self):
        app = self.app
        return {
            "cursor_api_key": (app.cursor_api_key.get() or "").strip(),
            "gemini_api_key": (app.gemini_api_key.get() or "").strip(),
            "gemini_model": (app.gemini_model.get() or "").strip() or "gemini-2.0-flash",
            "gemini_oauth_refresh_token": (
                getattr(app, "gemini_oauth_refresh_token", None) and app.gemini_oauth_refresh_token.get() or ""
            ).strip(),
            "gemini_oauth_email": (
                getattr(app, "gemini_oauth_email", None) and app.gemini_oauth_email.get() or ""
            ).strip(),
            "google_oauth_client_id": (
                getattr(app, "google_oauth_client_id", None) and app.google_oauth_client_id.get() or ""
            ).strip()
            or str((getattr(app, "capture_cfg", None) or {}).get("google_calendar_client_id") or "").strip(),
            "google_oauth_client_secret": (
                getattr(app, "google_oauth_client_secret", None) and app.google_oauth_client_secret.get() or ""
            ).strip()
            or str((getattr(app, "capture_cfg", None) or {}).get("google_calendar_client_secret") or "").strip(),
            "google_calendar_client_id": str(
                (getattr(app, "capture_cfg", None) or {}).get("google_calendar_client_id") or ""
            ).strip(),
            "google_calendar_client_secret": str(
                (getattr(app, "capture_cfg", None) or {}).get("google_calendar_client_secret") or ""
            ).strip(),
            "google_cloud_project_id": (
                getattr(app, "google_cloud_project_id", None) and app.google_cloud_project_id.get() or ""
            ).strip(),
            "anthropic_api_key": (app.anthropic_api_key.get() or "").strip(),
            "claude_model": (app.claude_model.get() or "").strip() or "claude-sonnet-4-5",
            "azure_openai_endpoint": (app.azure_openai_endpoint.get() or "").strip(),
            "azure_openai_api_key": (app.azure_openai_api_key.get() or "").strip(),
            "azure_openai_deployment": (app.azure_openai_deployment.get() or "").strip(),
            "azure_openai_api_version": (
                (app.azure_openai_api_version.get() or "").strip()
                or "2024-08-01-preview"
            ),
            "ollama_base_url": (getattr(app, "ollama_base_url", None) and app.ollama_base_url.get() or "").strip(),
            "ollama_model": (getattr(app, "ollama_model", None) and app.ollama_model.get() or "").strip(),
            "openai_compatible_base_url": (
                getattr(app, "openai_compatible_base_url", None)
                and app.openai_compatible_base_url.get()
                or ""
            ).strip(),
            "openai_compatible_api_key": (
                getattr(app, "openai_compatible_api_key", None)
                and app.openai_compatible_api_key.get()
                or ""
            ).strip(),
            "openai_compatible_model": (
                getattr(app, "openai_compatible_model", None)
                and app.openai_compatible_model.get()
                or ""
            ).strip(),
        }

    def _clear_ai_retry(self, job):
        """Прибрати кнопку «Перезапустити завдання» для цього job."""
        fid = job.get("log_file_id")
        setter = getattr(self.app, "set_file_retry_callback", None)
        if fid and callable(setter):
            setter(fid, None)

    def _offer_ai_retry(self, job):
        """Показати кнопку повторного запуску після помилки AI (ті самі промпти)."""
        job_id = job.get("id")
        if not job_id:
            return
        cb = lambda jid=job_id: self.retry_job(jid)
        fid = job.get("log_file_id")
        setter = getattr(self.app, "set_file_retry_callback", None)
        if fid and callable(setter):
            setter(fid, cb)
        else:
            self.app.log_action(t("log_file_retry_ai_btn"), cb)

    def retry_job(self, job_id):
        """Повторити лише ті промпти, для яких файлу результату ще немає."""
        job = self._jobs.get(job_id)
        if not job:
            return
        if job.get("status") == "running":
            return
        prompts = job.get("prompts")
        if not prompts:
            self.open_prompt_dialog(job_id)
            return
        pending, existing_names = _prompts_without_output(job.get("txt_path") or "", prompts)
        file_name = os.path.basename(job["txt_path"])
        fid = job.get("log_file_id")

        def _note(msg):
            if fid:
                self.app.log_file_event(msg, file_id=fid)
            else:
                self.app.log(msg)

        if not pending:
            self._clear_ai_retry(job)
            _note(t("ai_retry_nothing_pending", name=file_name))
            return
        if job.get("status") in ("skipped", "done"):
            self._job_begin()
        job["status"] = "running"
        self._clear_ai_retry(job)
        _note(t("ai_retrying", name=file_name))
        if existing_names:
            _note(t("ai_retry_skip_done", names=", ".join(existing_names)))
        self.start_after_prompt_choice(
            job,
            pending,
            job.get("provider_id") or PROVIDER_CURSOR,
            delay_s=0,
        )

    def start_after_prompt_choice(self, job, prompts, provider_id, delay_s=None):
        """Після вибору промптів/провайдера → асинхронний постпроцесинг."""
        app = self.app
        txt_path = job["txt_path"]
        do_export = job["export_md_to_docx"]
        credentials = self.credentials()
        provider_id = normalize_provider_id(provider_id)
        job["provider_id"] = provider_id
        job["prompts"] = list(prompts)
        file_id = job.get("log_file_id")
        log_func = app.make_file_logger(file_id) if file_id else app.log
        used_api = get_provider(provider_id).has_api_credentials(credentials)
        expected = len(prompts)
        self._clear_ai_retry(job)

        from whisperfast.postprocess.usage import (
            apply_usage,
            budget_exceeded,
        )
        from whisperfast.settings import load_app_settings, save_app_settings

        if budget_exceeded(load_app_settings()):
            log_func(t("ai_budget_paused"))
            job["status"] = "skipped"
            self._job_end()
            return

        # Mark intended AI outputs before write so folder-watch cannot re-queue them.
        try:
            from whisperfast.postprocess.cursor_postprocess import edited_output_path

            intended = [
                edited_output_path(txt_path, num, name)
                for num, name, _text in (prompts or [])
            ]
            app.queue_ctrl.register_output_paths(intended)
        except Exception:
            pass

        def on_usage(pid, prompt_tokens, completion_tokens, usd):
            data = load_app_settings()
            apply_usage(data, pid, prompt_tokens, completion_tokens, usd=usd)
            save_app_settings(
                {
                    "ai_spend_month": data.get("ai_spend_month"),
                    "ai_spend_usd": data.get("ai_spend_usd"),
                    "ai_prompt_tokens": data.get("ai_prompt_tokens"),
                    "ai_completion_tokens": data.get("ai_completion_tokens"),
                }
            )
            try:
                log_func(
                    t(
                        "ai_usage_line",
                        prompt=prompt_tokens,
                        completion=completion_tokens,
                        usd=f"{usd:.4f}",
                    )
                )
            except Exception:
                pass

        def on_created(path):
            app.queue_ctrl.register_output_paths([path])
            txt_p = job.get("txt_path") or txt_path
            label = prompt_label_from_output_path(path, source_path=txt_p)
            if file_id:
                app.add_file_output("ai", path, label=label, file_id=file_id)
                if is_one_liner_output(path, label=label):
                    try:
                        with open(path, "r", encoding="utf-8", errors="replace") as f:
                            summary = f.read().strip().splitlines()[0][:200]
                        apply_one_liner_brief(app, file_id, summary, source_path=txt_p)
                    except Exception:
                        pass
                if label.lower() in ("names",):
                    try:
                        with open(path, "r", encoding="utf-8", errors="replace") as f:
                            llm_text = f.read()
                        txt_p = job.get("txt_path") or txt_path
                        if txt_p and os.path.isfile(txt_p):
                            from whisperfast.core.speakers import (
                                apply_llm_names,
                                load_speakers,
                                parse_llm_speaker_names,
                                save_speakers,
                                speakers_json_path,
                            )

                            with open(txt_p, "r", encoding="utf-8", errors="replace") as tf:
                                transcript = tf.read()
                            sp_path = speakers_json_path(txt_p)
                            current = load_speakers(sp_path)
                            updated, _skipped = apply_llm_names(
                                current, parse_llm_speaker_names(llm_text), transcript
                            )
                            save_speakers(sp_path, updated)
                            if file_id:
                                app.add_file_output("speakers", sp_path, file_id=file_id)
                    except Exception:
                        pass
            if do_export and os.path.splitext(path)[1].lower() in (".md", ".markdown"):
                app._export_markdown_to_docx(path, log_file_id=file_id)

        def on_complete(created=None):
            job["status"] = "done"
            n = len(created) if created is not None else 0
            if used_api and expected and n < expected:
                self._offer_ai_retry(job)
            else:
                self._clear_ai_retry(job)
            self._job_end()

        def resolve_ai_output(path):
            """Поки Whisper у черзі — без діалогів (суфікс часу), щоб AI не чіпав UI."""
            if self.whisper_queue_busy():
                if path and os.path.isfile(path):
                    from whisperfast.core.output_conflict import make_timed_alt_path

                    return make_timed_alt_path(path)
                return path
            resolver = getattr(app, "resolve_output_path", None)
            if not callable(resolver):
                return path
            try:
                return resolver(path, force_ask=True)
            except TypeError:
                return resolver(path)

        def start():
            kwargs = {}
            if delay_s is not None:
                kwargs["delay_s"] = delay_s

            def work():
                """Один AI-job; воркер чекає завершення → наступний у черзі промптів."""
                done = threading.Event()

                def _complete(created=None):
                    try:
                        on_complete(created)
                    finally:
                        done.set()

                start_ai_postprocess_async(
                    txt_path,
                    provider_id=provider_id,
                    credentials=credentials,
                    log_func=log_func,
                    on_file_created=on_created,
                    on_complete=_complete,
                    resolve_output_path=resolve_ai_output,
                    prompts=prompts,
                    on_usage=on_usage,
                    **kwargs,
                )
                done.wait()

            self._submit_ai_work(work)

        def maybe_install_then_start():
            if provider_id != PROVIDER_CURSOR:
                start()
                return
            if not credentials.get("cursor_api_key"):
                start()
                return
            try:
                import cursor_sdk  # noqa: F401
                start()
                return
            except ImportError:
                pass
            if messagebox.askyesno(t("installation"), t("cursor_sdk_install_prompt")):
                def install_then():
                    try:
                        install_dependencies(
                            log_func=log_func,
                            packages_to_update=[("cursor-sdk", None, None)],
                            include_nvidia=False,
                        )
                        start()
                    except Exception:
                        on_complete()
                        raise
                # Інсталяція — у фоні; Whisper при цьому вже не чекає.
                threading.Thread(target=install_then, daemon=True).start()
            else:
                log_func(t("cursor_sdk_missing"))
                start()

        app.root.after(0, maybe_install_then_start)

    def start_cursor_after_prompt_choice(self, job, prompts):
        """Сумісність: Cursor за замовчуванням."""
        self.start_after_prompt_choice(
            job, prompts, job.get("provider_id") or PROVIDER_CURSOR
        )
