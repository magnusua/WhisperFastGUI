import os
import sys
import glob
import subprocess
import pygame

from whisperfast.config import BASE_DIR, DEFAULT_START_TIMESTAMP, RESOURCES_DIR
from whisperfast.platform_util import win_no_window_kwargs

def format_timestamp(seconds):
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds % 1) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_timestamp_srt(seconds):
    """Формат времени для SRT: HH:MM:SS.mmm (точка вместо запятой)."""
    return format_timestamp(seconds).replace(",", ".")


def format_timestamp_filename(seconds):
    """Формат для имени файла (суффикс отрезка): HH-MM-SS, без миллисекунд."""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    return f"{h:02d}-{m:02d}-{s:02d}"


def normalize_display_path(path):
    """
    Приводит путь к виду, принятому на текущей ОС (\\ на Windows, / на Linux/macOS).
    Пустая строка возвращается без изменений.
    """
    if not path or not isinstance(path, str):
        return ""
    path = path.strip()
    if not path:
        return ""
    return os.path.normpath(path)


def normalize_queue_path(path):
    """
    Нормализует путь из элемента очереди (может быть строкой или list/tuple из JSON).
    Возвращает os.path.normpath(str) или None, если путь пустой или невалидный.
    """
    if path is None:
        return None
    if isinstance(path, (list, tuple)):
        path = path[0] if len(path) > 0 else None
    if not path or not isinstance(path, str):
        return None
    path = str(path).strip()
    if not path:
        return None
    return os.path.normpath(path)


def normalize_queue_note(text) -> str:
    """One-line brief for the queue / log / archive (max 200 chars)."""
    return " ".join(str(text or "").split())[:200]


def queue_status_text(item) -> str:
    """Final state: error, AI + TG, AI, TG, a check mark, or a waiting mark."""
    error = str(item.get("error") or "").strip()
    if error:
        return error[:80]
    if not item.get("processed"):
        return "⏳"
    parts = []
    if item.get("ai_done"):
        parts.append("AI")
    if item.get("tg_sent"):
        parts.append("TG")
    if parts:
        return " + ".join(parts)
    return "✓"


# Locale-independent cell markers (do not go through i18n / OS language).
QUEUE_AI_RUN_MARK = "\u25B6"  # ▶
QUEUE_TG_RUN_MARK = "\u27A4"  # ➤


def queue_tree_values(num, item):
    """Treeview row: #, remove, filename, note, AI, Telegram, full duration, status."""
    path = item.get("path") or ""
    ext = os.path.splitext(path)[1].lower()
    ai_text = QUEUE_AI_RUN_MARK if item.get("processed") or ext in (".txt", ".md") else ""
    tg_text = QUEUE_TG_RUN_MARK if item.get("processed") else ""
    return (
        num,
        "\u00d7",  # ×
        os.path.basename(path),
        normalize_queue_note(item.get("note")),
        ai_text,
        tg_text,
        item.get("end") or "",
        queue_status_text(item),
    )


def make_queue_item(path, **overrides):
    """
    Элемент очереди (dict) с полями path, note, start, end_segment_1, end_segment_2, end, processed.
    path должен быть уже нормализованной строкой. overrides подставляются поверх умолчаний.
    A saved end timestamp is kept. Probing it again launches ffprobe for every row at startup.
    """
    saved_end = str(overrides.get("end") or "").strip()
    if saved_end and parse_timestamp_to_seconds(saved_end) is not None:
        end_ts = saved_end
    else:
        duration = get_audio_duration_seconds(path) or 0.0
        end_ts = format_timestamp(duration) if duration > 0 else DEFAULT_START_TIMESTAMP
    item = {
        "path": path,
        "note": "",
        "start": DEFAULT_START_TIMESTAMP,
        "end_segment_1": "",
        "end_segment_2": "",
        "end": end_ts,
        "processed": False,
    }
    item.update(overrides)
    if "note" in item:
        item["note"] = normalize_queue_note(item.get("note"))
    return item


def parse_timestamp_to_seconds(s):
    """
    Парсит строку времени в секунды (float).
    Форматы: HH:MM:SS или HH:MM:SS,mmm (запятая/точка для миллисекунд).
    Пустая строка или неверный формат -> None.
    """
    if s is None or not str(s).strip():
        return None
    s = str(s).strip().replace(",", ".")
    parts = s.split(":")
    if len(parts) != 3:
        return None
    try:
        h, m, sec = float(parts[0]), float(parts[1]), float(parts[2])
        if h < 0 or m < 0 or sec < 0 or m >= 60 or sec >= 60:
            return None
        return h * 3600 + m * 60 + sec
    except ValueError:
        return None

def get_audio_duration_seconds(path):
    """
    Возвращает длительность медиафайла в секундах без полной загрузки в память.
    Только ffprobe и только для аудио/видео. pydub на txt/pdf открывает ещё несколько окон.
    """
    ext = os.path.splitext(str(path or ""))[1].lower()
    from whisperfast.config import AUDIO_EXTENSIONS, VIDEO_EXTENSIONS

    if ext not in AUDIO_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
        return 0.0
    try:
        kwargs = {"capture_output": True, "text": True, "timeout": 30, **win_no_window_kwargs()}
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", path
            ],
            **kwargs,
        )
        if result.returncode == 0 and result.stdout.strip():
            return float(result.stdout.strip())
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError, OSError):
        pass
    return 0.0


def play_finish_sound():
    try:
        if not pygame.mixer.get_init():
            pygame.mixer.init()
        mp3 = glob.glob(os.path.join(RESOURCES_DIR, "*.mp3"))
        if not mp3:
            mp3 = glob.glob(os.path.join(BASE_DIR, "*.mp3"))
        if mp3:
            pygame.mixer.music.load(mp3[0])
        elif sys.platform == "win32":
            pygame.mixer.music.load(r"C:\Windows\Media\Alarm03.wav")
        else:
            # Linux/macOS: системный звук или пропуск, если нет локального mp3
            for path in ("/usr/share/sounds/freedesktop/stereo/complete.oga",
                         "/usr/share/sounds/freedesktop/stereo/bell.oga"):
                if os.path.exists(path):
                    pygame.mixer.music.load(path)
                    break
            else:
                return
        pygame.mixer.music.play()
    except Exception:
        pass