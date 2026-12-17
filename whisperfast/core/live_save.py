"""Save the live transcript in a folder next to the recording."""
from __future__ import annotations

import os
import shutil
from typing import Dict, List, Sequence, Tuple

from whisperfast.core.live_preview import LiveLine, format_live_text

# More than this many spoken words opens the original / improved tabs.
TAB_WORD_THRESHOLD = 5
# First AI request can be short; later ones wait for a fuller chunk.
FIRST_CHUNK_WORDS = 5
NEXT_CHUNK_WORDS = 20
MAX_CHUNK_WORDS = 80

_FILE_ORIGINAL = "original.txt"
_FILE_ORIGINAL_EDITED = "original-edited.txt"
_FILE_AI = "ai.txt"
_FILE_AI_EDITED = "ai-edited.txt"
_KNOWN_FILES = (_FILE_ORIGINAL, _FILE_ORIGINAL_EDITED, _FILE_AI, _FILE_AI_EDITED)


def speech_word_count(lines: Sequence[LiveLine]) -> int:
    return sum(len((text or "").split()) for _start, _channel, text in lines)


def _same(left: str, right: str) -> bool:
    return (left or "").replace("\r\n", "\n").strip() == (right or "").replace("\r\n", "\n").strip()


def _with_newline(text: str) -> str:
    body = (text or "").replace("\r\n", "\n").strip("\n")
    if not body.strip():
        return ""
    return body + "\n"


def next_chunk(
    lines: Sequence[LiveLine],
    sent_before: float,
    you_label: str,
    them_label: str,
    *,
    flush: bool = False,
    already_sent: bool = False,
) -> Tuple[str, float]:
    """Return the next stable chunk and the timestamp of its last line.

    The last line is still being revised, so it stays out until flush.
    """
    pending = [row for row in lines if row[0] > sent_before + 1e-4]
    if not flush and lines and pending and pending[-1] is lines[-1]:
        pending = pending[:-1]
    if not pending:
        return "", sent_before
    need = 1 if flush else (FIRST_CHUNK_WORDS if not already_sent else NEXT_CHUNK_WORDS)
    if not flush and speech_word_count(pending) < need:
        return "", sent_before
    taken: List[LiveLine] = []
    words = 0
    for row in pending:
        taken.append(row)
        words += len((row[2] or "").split())
        if words >= MAX_CHUNK_WORDS:
            break
    if not taken:
        return "", sent_before
    return format_live_text(taken, you_label, them_label), taken[-1][0]


def live_folder(audio_path: str) -> str:
    directory, name = os.path.split(os.path.abspath(audio_path))
    stem, _ext = os.path.splitext(name)
    return os.path.join(directory, f"{stem} — live")


def planned_files(bundle: dict) -> Dict[str, str]:
    """Map file name to contents. Edited copies are written only when they differ."""
    original = _with_newline(str(bundle.get("original") or ""))
    edited = _with_newline(str(bundle.get("original_edited") or ""))
    ai = _with_newline(str(bundle.get("ai") or ""))
    ai_edited = _with_newline(str(bundle.get("ai_edited") or ""))
    out: Dict[str, str] = {}
    if original.strip():
        out[_FILE_ORIGINAL] = original
    if edited.strip() and not _same(edited, original):
        out[_FILE_ORIGINAL_EDITED] = edited
    if ai.strip():
        out[_FILE_AI] = ai
    if ai_edited.strip() and ai.strip() and not _same(ai_edited, ai):
        out[_FILE_AI_EDITED] = ai_edited
    return out


def write_live_files(folder: str, bundle: dict) -> List[str]:
    planned = planned_files(bundle)
    if not planned:
        return []
    os.makedirs(folder, exist_ok=True)
    written: List[str] = []
    for name in _KNOWN_FILES:
        path = os.path.join(folder, name)
        body = planned.get(name)
        if body is None:
            if os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            continue
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
        written.append(path)
    return written


def relocate_folder(src: str, dest: str) -> None:
    if not src or not os.path.isdir(src):
        return
    src_abs = os.path.abspath(src)
    dest_abs = os.path.abspath(dest)
    if os.path.normcase(src_abs) == os.path.normcase(dest_abs):
        return
    os.makedirs(dest_abs, exist_ok=True)
    for name in os.listdir(src_abs):
        target = os.path.join(dest_abs, name)
        source = os.path.join(src_abs, name)
        if os.path.exists(target):
            try:
                os.remove(target)
            except OSError:
                pass
        shutil.move(source, target)
    try:
        os.rmdir(src_abs)
    except OSError:
        pass
