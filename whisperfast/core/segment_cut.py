"""Cut a media file into time ranges without running Whisper again.

Each changed range becomes a folder named by its timecode, next to the source.
Optional text is sliced from the sibling SRT and written as SRT + TXT.
"""
from __future__ import annotations

import os
import subprocess
from typing import List, Optional, Sequence, Tuple

from whisperfast.config import FULL_VIDEO_SEGMENT_EPS_S
from whisperfast.platform_util import win_no_window_kwargs
from whisperfast.utils import (
    format_timestamp_filename,
    format_timestamp_srt,
    parse_timestamp_to_seconds,
)

Range = Tuple[float, float]
Cue = dict

_AUDIO_CODEC = {
    ".wav": "pcm_s16le",
    ".mp3": "libmp3lame",
    ".opus": "libopus",
    ".ogg": "libvorbis",
    ".oga": "libvorbis",
    ".m4a": "aac",
    ".aac": "aac",
    ".flac": "flac",
    ".wma": "wmav2",
}
_LOSSLESS = {"pcm_s16le", "flac"}


def select_ranges(
    rows: Sequence[Tuple[str, str]],
    duration: float,
) -> Tuple[str, List[Range]]:
    """Return (status, ranges).

    status is "" when at least one row is not the whole file,
    "unchanged" when every row is still the full duration, or "invalid".
    """
    duration = float(duration or 0)
    if duration <= 0 or not rows:
        return "invalid", []
    changed: List[Range] = []
    for start_s, end_s in rows:
        start = parse_timestamp_to_seconds(start_s)
        end = parse_timestamp_to_seconds(end_s)
        if start is None or end is None:
            return "invalid", []
        if start < -0.001 or end > duration + 0.05 or start >= end:
            return "invalid", []
        start = max(0.0, start)
        end = min(duration, end)
        if start <= FULL_VIDEO_SEGMENT_EPS_S and (duration - end) <= FULL_VIDEO_SEGMENT_EPS_S:
            continue
        changed.append((start, end))
    if not changed:
        return "unchanged", []
    return "", changed


def folder_name(start: float, end: float) -> str:
    return f"{format_timestamp_filename(start)}_{format_timestamp_filename(end)}"


def slice_cues(cues: Sequence[Cue], start: float, end: float) -> List[Cue]:
    """Cues that overlap [start, end], with times shifted so the slice starts at 0."""
    out: List[Cue] = []
    for cue in cues:
        c0 = float(cue.get("start") or 0)
        c1 = float(cue.get("end") or c0)
        if c1 <= start or c0 >= end:
            continue
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        ns = max(c0, start) - start
        ne = min(c1, end) - start
        if ne <= ns:
            continue
        out.append({"start": ns, "end": ne, "text": text})
    return out


def write_sliced_transcript(cues: Sequence[Cue], srt_path: str, txt_path: str) -> None:
    lines = []
    blocks = []
    for i, cue in enumerate(cues, 1):
        text = str(cue.get("text") or "").strip()
        if not text:
            continue
        lines.append(text)
        stamp = (
            f"{format_timestamp_srt(float(cue.get('start') or 0))}"
            f" --> {format_timestamp_srt(float(cue.get('end') or 0))}"
        )
        blocks.append(f"{i}\n{stamp}\n{text}\n")
    parent = os.path.dirname(os.path.abspath(srt_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        if lines:
            f.write("\n")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(blocks))
        if blocks:
            f.write("\n")


def find_sibling_srt(media_path: str) -> str:
    folder = os.path.dirname(os.path.abspath(media_path))
    stem = os.path.splitext(os.path.basename(media_path))[0]
    path = os.path.join(folder, stem + ".srt")
    return path if os.path.isfile(path) else ""


def prompts_already_used(media_path: str):
    """Prompt tuples whose markdown already sits next to this file's transcript."""
    from whisperfast.postprocess.cursor_postprocess import (
        edited_output_path,
        parse_redactor_prompts,
    )

    folder = os.path.dirname(os.path.abspath(media_path))
    stem = os.path.splitext(os.path.basename(media_path))[0]
    txt = os.path.join(folder, stem + ".txt")
    found = []
    for num, name, text in parse_redactor_prompts():
        out = edited_output_path(txt, num, name)
        if os.path.isfile(out):
            found.append((num, name, text))
    return found


def cut_media(src: str, dest: str, start: float, end: float) -> Optional[str]:
    """Re-encode [start, end] into dest. Returns an error string, or None."""
    try:
        from whisperfast.setup.external_tools import find_tool_exe
    except Exception as e:
        return str(e)
    exe = find_tool_exe("ffmpeg")
    if not exe:
        return "ffmpeg not found"
    if end <= start:
        return "empty range"
    parent = os.path.dirname(os.path.abspath(dest))
    if parent:
        os.makedirs(parent, exist_ok=True)
    preroll = 15.0
    fast = max(0.0, float(start) - preroll)
    delta = float(start) - fast
    ext = os.path.splitext(dest)[1].lower()
    cmd = [
        exe,
        "-y",
        "-ss",
        f"{fast:.3f}",
        "-i",
        src,
        "-ss",
        f"{delta:.3f}",
        "-to",
        f"{float(end) - fast:.3f}",
        "-sn",
    ]
    codec = _AUDIO_CODEC.get(ext)
    if codec:
        cmd += ["-vn", "-c:a", codec]
        if codec not in _LOSSLESS:
            cmd += ["-b:a", "128k"]
    elif ext == ".webm":
        cmd += ["-c:v", "libvpx-vp9", "-deadline", "realtime", "-b:v", "1M", "-c:a", "libopus"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k"]
    cmd.append(dest)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=3600,
            **win_no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return str(e)
    if result.returncode != 0 or not os.path.isfile(dest) or os.path.getsize(dest) <= 0:
        err = (result.stderr or result.stdout or "").strip().splitlines()
        return err[-1] if err else f"ffmpeg exit {result.returncode}"
    return None
