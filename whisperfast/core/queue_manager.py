"""
Черга файлів і слідкування за каталогами.
Persist request_queue.json, додавання/видалення, DirectoryWatcher з pending/стабільністю.

DirectoryWatcher і QueueController у цьому модулі — чиста логіка без прямої
залежності від Tkinter (treeview передається ззовні як duck-typed об'єкт з
.insert()/.delete()/.get_children(), той самий підхід, що й у
add_files_to_queue_controller). Діалог вибору каталогів слідкування
(open_watch_dirs_dialog) — це UI-дія, тому він винесений у
whisperfast/ui/dialogs.py. Див. docs/INTERNAL-ARCHITECTURE.uk.md і
docs/CODE-REVIEW.md, розділ 1.
"""
from __future__ import annotations

import os
import json
import threading
import time

from whisperfast.config import BASE_DIR, VALID_EXTS, DEFAULT_START_TIMESTAMP
from whisperfast.i18n import t
from whisperfast.core.input_files import add_files_to_queue_controller, is_valid_file
from whisperfast.utils import (
    make_queue_item,
    normalize_display_path,
    normalize_queue_path,
    queue_tree_values,
)

# --- Константи слідкування ---
WATCH_POLL_INTERVAL_S = 10.0
WATCH_MIN_AGE_S = 10.0
WATCH_STABLE_S = 15.0  # у діапазоні ~10–20 с
WATCH_MAX_DECODE_RETRIES = 2


def parse_watch_dirs(raw):
    """Розбирає рядок каталогів з settings (через кому) у список нормалізованих шляхів."""
    if not raw:
        return []
    if isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        parts = str(raw).split(",")
    result = []
    seen = set()
    for part in parts:
        path = normalize_display_path(part.strip().strip('"').strip("'"))
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def serialize_watch_dirs(dirs):
    """Зберігає список каталогів у рядок через кому для settings.json."""
    parts = []
    seen = set()
    for d in dirs or []:
        path = normalize_display_path((d or "").strip().strip('"').strip("'"))
        if not path:
            continue
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        parts.append(path)
    return ", ".join(parts)


def valid_watch_dirs(dirs):
    """Повертає лише існуючі каталоги."""
    out = []
    for d in parse_watch_dirs(dirs) if isinstance(dirs, str) else (dirs or []):
        path = normalize_display_path(d)
        if path and os.path.isdir(path):
            out.append(path)
    return out


def _watch_filename_is_program_output(name):
    """True for files FTW writes next to a source (must not re-enter the watch queue)."""
    lower = (name or "").lower()
    if lower.endswith("_audio.mp3"):
        return True
    # Transcript / subtitles written beside the media
    if lower.endswith(".srt"):
        return True
    # Session sidecars: Interview.meta.json, Interview.summary.md (and legacy names)
    if lower == "meta.json" or lower.endswith(".meta.json"):
        return True
    if lower == "summary.md" or lower.endswith(".summary.md"):
        return True
    # Default AI names when the prompt has no title; timed conflict → *_HHMM.md etc.
    stem, ext = os.path.splitext(lower)
    if ext not in (".md", ".markdown"):
        return False
    if stem.endswith("_edited") or "_edited_" in stem:
        return True
    return False


def _watch_entries(watch_path):
    """Supported files placed directly in the watched folder. Subfolders are ignored."""
    entries = []
    try:
        names = list(os.listdir(watch_path))
    except OSError:
        return entries
    for name in names:
        full = os.path.normpath(os.path.abspath(os.path.join(watch_path, name)))
        try:
            if not os.path.isfile(full):
                continue
        except OSError:
            continue
        lower = name.lower()
        if _watch_filename_is_program_output(name) or lower.endswith(VALID_EXTS):
            entries.append((full, name))
    return entries


def _file_age_seconds(path):
    try:
        return max(0.0, time.time() - os.path.getmtime(path))
    except OSError:
        return 0.0


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _file_openable(path):
    """Чи можна відкрити файл на читання (не заблокований записом)."""
    try:
        with open(path, "rb") as f:
            f.read(1)
        return True
    except OSError:
        return False


def _path_match_keys(path):
    keys = set()
    n = normalize_queue_path(path)
    if not n:
        return keys
    keys.add(n)
    try:
        keys.add(os.path.normpath(os.path.abspath(n)))
    except OSError:
        pass
    return keys


class DirectoryWatcher:
    """
    Опитує каталоги кожні 10 с.
    Новий файл → pending → мін. вік ≥ 10 с → size стабільний ~15 с і open ok → callback.
    При помилці декодування — до 2 retry з pending.
    """

    def __init__(self, on_file_ready, log_func=None, get_dirs=None):
        self._on_file_ready = on_file_ready
        self._log = log_func or (lambda *_a, **_k: None)
        self._get_dirs = get_dirs or (lambda: [])
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._seen = set()  # вже враховані / віддані в чергу / вичерпані retry
        self._pending = {}  # path -> state dict
        self._decode_retries = {}  # path -> int
        self._cached_dirs = []
        self._dirs_ready = False
        self._last_error = ""

    def register_output_paths(self, paths):
        norm = []
        for p in paths:
            if not p:
                continue
            try:
                norm.append(os.path.normpath(os.path.abspath(p)))
            except OSError:
                continue
        if not norm:
            return
        with self._lock:
            self._seen.update(norm)
            # If watch already started pending before the write finished, drop it.
            for path in norm:
                self._pending.pop(path, None)

    def notify_decode_failed(self, path):
        """Повертає файл у pending для повторної спроби (макс. WATCH_MAX_DECODE_RETRIES)."""
        path = normalize_queue_path(path) or path
        if not path:
            return False
        try:
            path = os.path.normpath(os.path.abspath(path))
        except OSError:
            path = os.path.normpath(path)
        with self._lock:
            retries = self._decode_retries.get(path, 0) + 1
            self._decode_retries[path] = retries
            self._seen.discard(path)
            if retries > WATCH_MAX_DECODE_RETRIES:
                self._seen.add(path)
                self._pending.pop(path, None)
                self._log(t("watch_decode_give_up", name=os.path.basename(path), count=retries))
                return False
            size = _file_size(path)
            self._pending[path] = {
                "first_seen": time.time(),
                "last_size": size,
                "stable_since": None,
                "retries": retries,
            }
            self._log(t("watch_decode_retry", name=os.path.basename(path), attempt=retries))
            return True

    def start(self):
        self.stop()
        self._stop.clear()
        # Read the folder list on this thread. The poll thread must not call
        # back into Tk (StringVar.get raises "main thread is not in main loop").
        dirs = valid_watch_dirs(self._get_dirs())
        self._cached_dirs = list(dirs)
        self._dirs_ready = True
        initial = set()
        for watch_path in dirs:
            for full, _name in _watch_entries(watch_path):
                initial.add(full)
        with self._lock:
            self._seen = initial
            self._pending = {}
            self._last_error = ""
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ftw-watch")
        self._thread.start()
        paths_str = "; ".join(dirs) if dirs else ""
        self._log(t("watch_started", path=paths_str or "—"))

    def stop(self):
        self._stop.set()
        self._thread = None

    def is_running(self):
        return self._thread is not None and self._thread.is_alive() and not self._stop.is_set()

    def _log_watch_error(self, exc):
        text = f"{type(exc).__name__}: {exc}"
        with self._lock:
            if text == self._last_error:
                return
            self._last_error = text
        try:
            self._log(t("watch_tick_failed", error=text))
        except Exception:
            pass

    def _scan_current_files(self, dirs):
        current = set()
        for watch_path in dirs:
            for full, name in _watch_entries(watch_path):
                if _watch_filename_is_program_output(name):
                    with self._lock:
                        self._seen.add(full)
                    continue
                current.add(full)
        return current

    def _loop(self):
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:
                self._log_watch_error(exc)
            for _ in range(int(WATCH_POLL_INTERVAL_S / 0.25)):
                if self._stop.is_set():
                    break
                time.sleep(0.25)

    def _tick(self):
        if self._dirs_ready:
            dirs = list(self._cached_dirs)
        else:
            dirs = valid_watch_dirs(self._get_dirs())
        if not dirs:
            return
        current = self._scan_current_files(dirs)
        now = time.time()
        ready = []

        with self._lock:
            for path in current:
                if path in self._seen:
                    continue
                if path not in self._pending:
                    self._pending[path] = {
                        "first_seen": now,
                        "last_size": _file_size(path),
                        "stable_since": None,
                        "retries": self._decode_retries.get(path, 0),
                    }
                    self._log(t("watch_pending", name=os.path.basename(path)))

            gone = [p for p in self._pending if p not in current]
            for p in gone:
                self._pending.pop(p, None)

            for path, state in list(self._pending.items()):
                if path in self._seen:
                    self._pending.pop(path, None)
                    continue
                age = now - state["first_seen"]
                if age < WATCH_MIN_AGE_S:
                    continue
                if _file_age_seconds(path) < WATCH_MIN_AGE_S:
                    continue
                size = _file_size(path)
                if size is None:
                    state["stable_since"] = None
                    continue
                if not _file_openable(path):
                    state["stable_since"] = None
                    state["last_size"] = size
                    continue
                if state["last_size"] != size:
                    state["last_size"] = size
                    state["stable_since"] = None
                    continue
                if state["stable_since"] is None:
                    state["stable_since"] = now
                    continue
                if now - state["stable_since"] < WATCH_STABLE_S:
                    continue
                self._pending.pop(path, None)
                self._seen.add(path)
                ready.append(path)

        for path in ready:
            self._log(t("watch_new_file", name=os.path.basename(path)))
            try:
                self._on_file_ready(path)
            except Exception:
                with self._lock:
                    self._seen.discard(path)


class QueueController:
    """Керування чергою (request_queue.json) і зв’язок зі слідкуванням."""

    def __init__(self, request_queue_file=None, log_func=None, root_after=None):
        self.queue = []
        self._request_queue_file = request_queue_file or os.path.join(BASE_DIR, "request_queue.json")
        self._log = log_func or (lambda *_a, **_k: None)
        self._root_after = root_after  # callable(ms_or_0, fn) — Tk after
        self.queue_list = None
        self.watch_pending_continue = False
        self._save_pending = False
        self.watcher = DirectoryWatcher(
            on_file_ready=self._on_watch_file_ready_threadsafe,
            log_func=self._log,
            get_dirs=lambda: [],
        )
        self._start_processing = None  # set by GUI: fn(mode, target_idx=None, from_watch=False)
        self._is_processing = None  # set by GUI: fn() -> bool

    def configure(self, *, get_watch_dirs, start_processing, is_processing, log_func=None, root_after=None):
        self.watcher._get_dirs = get_watch_dirs
        self._start_processing = start_processing
        self._is_processing = is_processing
        if log_func:
            self._log = log_func
            self.watcher._log = log_func
        if root_after:
            self._root_after = root_after

    def bind_treeview(self, treeview):
        self.queue_list = treeview

    # --- Persist ---

    def load_from_file(self):
        if not os.path.exists(self._request_queue_file):
            return
        try:
            with open(self._request_queue_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                return
            self.queue.clear()
            for item in data:
                path = normalize_queue_path(item.get("path"))
                if not path or not os.path.isfile(path):
                    continue
                overrides = {
                    "note": item.get("note") or "",
                    "start": item.get("start") or DEFAULT_START_TIMESTAMP,
                    "end_segment_1": item.get("end_segment_1") or "",
                    "end_segment_2": item.get("end_segment_2") or "",
                    "processed": item.get("processed", False),
                }
                if item.get("end"):
                    overrides["end"] = item.get("end")
                for key in ("telegram_chat_id", "telegram_message_id"):
                    if item.get(key) is not None:
                        try:
                            overrides[key] = int(item.get(key))
                        except (TypeError, ValueError):
                            pass
                raw_nums = item.get("telegram_prompt_nums")
                if isinstance(raw_nums, list):
                    nums = []
                    seen = set()
                    for value in raw_nums:
                        try:
                            n = int(value)
                        except (TypeError, ValueError):
                            continue
                        if n > 0 and n not in seen:
                            seen.add(n)
                            nums.append(n)
                    overrides["telegram_prompt_nums"] = nums
                overrides["ai_done"] = bool(item.get("ai_done"))
                overrides["tg_sent"] = bool(item.get("tg_sent"))
                overrides["error"] = str(item.get("error") or "")
                self.queue.append(make_queue_item(path, **overrides))
            self.refresh_treeview()
        except (json.JSONDecodeError, OSError):
            pass

    def save_to_file(self):
        self._save_pending = False
        try:
            data = []
            for q in self.queue:
                row = {
                    "path": q["path"],
                    "note": q.get("note") or "",
                    "start": q["start"],
                    "end_segment_1": q.get("end_segment_1", ""),
                    "end_segment_2": q.get("end_segment_2", ""),
                    "end": q["end"],
                    "processed": q.get("processed", False),
                }
                for key in ("telegram_chat_id", "telegram_message_id"):
                    if q.get(key) is not None:
                        row[key] = q.get(key)
                if isinstance(q.get("telegram_prompt_nums"), list):
                    row["telegram_prompt_nums"] = list(q.get("telegram_prompt_nums"))
                if q.get("ai_done"):
                    row["ai_done"] = True
                if q.get("tg_sent"):
                    row["tg_sent"] = True
                if q.get("error"):
                    row["error"] = str(q.get("error"))
                data.append(row)
            with open(self._request_queue_file, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def schedule_save(self):
        """Debounced save_to_file(): coalesces bursts (e.g. a batch of files
        completing back-to-back) into a single write instead of one full
        request_queue.json rewrite per file. Falls back to an immediate save
        when there's no Tk event loop to debounce against (e.g. in tests)."""
        if self._root_after is None:
            self.save_to_file()
            return
        if self._save_pending:
            return
        self._save_pending = True
        self._root_after(500, self.save_to_file)

    def ensure_file_exists(self):
        if not os.path.exists(self._request_queue_file):
            self.save_to_file()

    def refresh_treeview(self):
        if self.queue_list is None:
            return
        self.queue_list.delete(*self.queue_list.get_children())
        for i, q in enumerate(self.queue):
            self.queue_list.insert(
                "",
                "end",
                iid=str(i),
                values=queue_tree_values(i + 1, q),
            )
        self._notify_tree_refreshed()

    def _update_treeview_row(self, idx: int) -> None:
        """Update one row's displayed values in place instead of rebuilding
        the whole Treeview. Falls back to a full refresh if the positional
        iid scheme from refresh_treeview()/add_files() doesn't line up
        (e.g. widget rebuilt or item filtered out by the real Tk widget)."""
        if self.queue_list is None:
            return
        if not (0 <= idx < len(self.queue)):
            return
        iid = str(idx)
        try:
            exists = self.queue_list.exists(iid)
        except AttributeError:
            self.refresh_treeview()
            return
        if not exists:
            self.refresh_treeview()
            return
        q = self.queue[idx]
        self.queue_list.item(
            iid,
            values=queue_tree_values(idx + 1, q),
        )
        self._notify_tree_refreshed()

    # --- Mutations ---

    def add_files(self, file_paths):
        if not file_paths:
            return 0, 0
        added, skipped = add_files_to_queue_controller(
            file_paths, self.queue, self.queue_list, log_func=self._log
        )
        if added:
            self.save_to_file()
            new_paths = [q.get("path") for q in self.queue[-added:] if q.get("path")]
            if new_paths:
                self.register_output_paths(new_paths)
            try:
                self.refresh_treeview()
            except Exception:
                pass
        return added, skipped

    def clear(self):
        self.queue.clear()
        if self.queue_list is not None:
            self.queue_list.delete(*self.queue_list.get_children())
        self.save_to_file()
        self._notify_tree_refreshed()

    def _notify_tree_refreshed(self):
        cb = getattr(self, "on_tree_refreshed", None)
        if not callable(cb):
            return
        try:
            cb()
        except Exception:
            pass

    def delete_indices(self, indices):
        for idx in sorted(set(indices), reverse=True):
            if 0 <= idx < len(self.queue):
                del self.queue[idx]
        self.refresh_treeview()
        self.save_to_file()

    def reorder(self, from_idx, to_idx):
        if from_idx == to_idx:
            return
        if not (0 <= from_idx < len(self.queue) and 0 <= to_idx < len(self.queue)):
            return
        item = self.queue.pop(from_idx)
        self.queue.insert(to_idx, item)
        self.refresh_treeview()
        self.save_to_file()

    def mark_done_by_path(self, path):
        keys = _path_match_keys(path)
        for idx, q in enumerate(self.queue):
            if _path_match_keys(q.get("path")) & keys:
                q["processed"] = True
                q["error"] = ""
                self._update_treeview_row(idx)
                break
        self.schedule_save()

    def set_result(self, path, **flags):
        """Remember AI, Telegram, or an error on the queue row that owns this file."""
        keys = _path_match_keys(path)
        if not keys:
            return False
        for idx, q in enumerate(self.queue):
            if not (_path_match_keys(q.get("path")) & keys):
                continue
            for name, value in flags.items():
                q[name] = value
            self._update_treeview_row(idx)
            self.schedule_save()
            return True
        return False

    def update_path(self, old_path, new_path):
        """Оновлює path у черзі після переносу файлу. Повертає True якщо знайдено."""
        keys = _path_match_keys(old_path)
        new_norm = normalize_queue_path(new_path) or new_path
        if not keys or not new_norm:
            return False
        for idx, q in enumerate(self.queue):
            if _path_match_keys(q.get("path")) & keys:
                q["path"] = new_norm
                self._update_treeview_row(idx)
                self.schedule_save()
                return True
        return False

    def relocate_and_mark_done(self, old_path, new_path):
        """Оновлює шлях (якщо змінився) і позначає елемент обробленим."""
        keys = _path_match_keys(old_path) | _path_match_keys(new_path)
        new_norm = normalize_queue_path(new_path) or new_path
        if not keys:
            return
        for idx, q in enumerate(self.queue):
            if _path_match_keys(q.get("path")) & keys:
                if new_norm:
                    q["path"] = new_norm
                q["processed"] = True
                q["error"] = ""
                self._update_treeview_row(idx)
                break
        self.schedule_save()

    def mark_done(self, idx):
        if 0 <= idx < len(self.queue):
            self.queue[idx]["processed"] = True
            self.queue[idx]["error"] = ""
            self._update_treeview_row(idx)
            self.schedule_save()

    def find_index_by_path(self, path):
        """Queue index for this path, or None."""
        keys = _path_match_keys(path)
        if not keys:
            return None
        for idx, q in enumerate(self.queue):
            if _path_match_keys(q.get("path")) & keys:
                return idx
        return None

    def prepare_retry(self, path):
        """Clear error / processed so this row can run again. Returns index or None."""
        idx = self.find_index_by_path(path)
        if idx is None:
            return None
        self.queue[idx]["processed"] = False
        self.queue[idx]["error"] = ""
        self._update_treeview_row(idx)
        self.schedule_save()
        return idx

    def remove_paths(self, paths):
        skipped = set()
        for p in paths or []:
            skipped |= _path_match_keys(p)
        if not skipped:
            return
        self.queue[:] = [q for q in self.queue if not (_path_match_keys(q.get("path")) & skipped)]
        self.refresh_treeview()
        self.save_to_file()

    def update_row(self, idx, **fields):
        if 0 <= idx < len(self.queue):
            if "note" in fields:
                from whisperfast.utils import normalize_queue_note

                fields["note"] = normalize_queue_note(fields.get("note"))
            self.queue[idx].update(fields)
            self._update_treeview_row(idx)
            self.schedule_save()

    def set_note_for_path(self, path, note, *, only_if_empty=False) -> bool:
        """Write queue «Кратко» for this file (same path or same folder/stem)."""
        from whisperfast.utils import normalize_queue_note

        text = normalize_queue_note(note)
        if not path:
            return False
        if only_if_empty and not text:
            return False
        keys = _path_match_keys(path)
        try:
            stem = os.path.splitext(os.path.basename(path))[0].lower()
            dirn = os.path.normcase(os.path.dirname(os.path.abspath(path)))
        except OSError:
            stem = os.path.splitext(os.path.basename(path))[0].lower()
            dirn = ""
        for idx, q in enumerate(self.queue):
            qp = q.get("path") or ""
            matched = bool(keys & _path_match_keys(qp))
            if not matched:
                q_stem = os.path.splitext(os.path.basename(qp))[0].lower()
                if q_stem != stem:
                    continue
                try:
                    q_dir = os.path.normcase(os.path.dirname(os.path.abspath(qp)))
                except OSError:
                    q_dir = ""
                matched = (not dirn) or (not q_dir) or q_dir == dirn
            if not matched:
                continue
            if only_if_empty and (q.get("note") or "").strip():
                return False
            self.update_row(idx, note=text)
            return True
        return False

    def set_note_if_empty_for_path(self, path, note) -> bool:
        """Fill queue «Кратко» for this file when the user has not typed one."""
        return self.set_note_for_path(path, note, only_if_empty=True)

    # --- Watch integration ---

    def start_watch(self):
        self.watcher.start()

    def stop_watch(self):
        self.watcher.stop()

    def register_output_paths(self, paths):
        self.watcher.register_output_paths(paths)

    def notify_decode_failed(self, path):
        return self.watcher.notify_decode_failed(path)

    def _on_watch_file_ready_threadsafe(self, path):
        after = self._root_after
        if after:
            after(0, lambda p=path: self._add_watch_file_to_queue(p))
        else:
            self._add_watch_file_to_queue(path)

    def _add_watch_file_to_queue(self, path):
        if not os.path.isfile(path) or not is_valid_file(path):
            return
        before = len(self.queue)
        self.add_files([path])
        if len(self.queue) <= before:
            return
        busy = False
        if self._is_processing:
            try:
                busy = bool(self._is_processing())
            except Exception:
                busy = False
        if busy:
            self.watch_pending_continue = True
            self._log(t("watch_queued_for_later", name=os.path.basename(path)))
        elif self._start_processing:
            # only_new: новий файл + увесь необроблений хвіст черги.
            # Раніше було single → backlog стояв, поки відкриті «Промты».
            self._start_processing(mode="only_new", from_watch=True)

    def continue_after_processing(self, cancel_requested=False, from_watch=False):
        """Після Whisper — далі дренити чергу (не чекає вікна «Промты»).

        Продовжуємо якщо:
        - під час зайнятості прийшли файли зі слідкування (`watch_pending_continue`), або
        - щойно закінчився прогін зі слідкування (`from_watch`) і лишився backlog.

        Наступний авто-прогін стартує з from_watch=False, щоб failed/skipped
        не крутились вічно (щонайбільше один доп. прохід).
        """
        if cancel_requested:
            self.watch_pending_continue = False
            return False
        has_unprocessed = any(not q.get("processed") for q in self.queue)
        if not has_unprocessed:
            self.watch_pending_continue = False
            return False
        if not (self.watch_pending_continue or from_watch):
            return False
        self.watch_pending_continue = False
        self._log(t("watch_continue_queue"))
        if self._start_processing:
            self._start_processing(mode="only_new", from_watch=False)
        return True
