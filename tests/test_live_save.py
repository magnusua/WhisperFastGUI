"""Live transcript chunks and the folder saved next to a recording."""
import os
import tempfile
import unittest

from whisperfast.core.live_ai import reply_keeps_transcript
from whisperfast.core.live_preview import (
    normalize_preview_language,
    preview_language,
    set_preview_language,
)
from whisperfast.core.live_save import (
    live_folder,
    next_chunk,
    planned_files,
    speech_word_count,
    write_live_files,
)


def _lines(*rows):
    return [(float(i), channel, text) for i, (channel, text) in enumerate(rows)]


class TestLiveLanguage(unittest.TestCase):
    def tearDown(self):
        set_preview_language("ru")

    def test_missing_value_is_russian(self):
        self.assertEqual(normalize_preview_language(None), "ru")
        self.assertEqual(normalize_preview_language(""), "ru")

    def test_summary_is_not_a_cleanup(self):
        source = "говориш: " + " ".join(["слово"] * 12)
        self.assertFalse(reply_keeps_transcript(source, "Короткий підсумок."))
        self.assertTrue(reply_keeps_transcript(source, source.replace("слово", "слово,")))

    def test_auto_and_codes(self):
        self.assertEqual(normalize_preview_language("None"), "")
        self.assertEqual(normalize_preview_language("AUTO"), "")
        self.assertEqual(normalize_preview_language("UK"), "uk")
        set_preview_language("en")
        self.assertEqual(preview_language(), "en")


class TestLiveChunks(unittest.TestCase):
    def test_word_count_ignores_labels(self):
        lines = _lines(("you", "one two"), ("them", "three four five six"))
        self.assertEqual(speech_word_count(lines), 6)

    def test_first_chunk_waits_for_five_words_and_skips_the_open_line(self):
        lines = _lines(
            ("you", "one two three"),
            ("them", "four five"),
            ("you", "still changing"),
        )
        text, until = next_chunk(lines, -1.0, "you:", "they:", already_sent=False)
        self.assertIn("one two three", text)
        self.assertIn("four five", text)
        self.assertNotIn("changing", text)
        self.assertEqual(until, 1.0)

    def test_later_chunk_waits_for_a_fuller_piece(self):
        lines = _lines(("you", "one two three"), ("them", "four"))
        text, until = next_chunk(lines, -1.0, "you:", "they:", already_sent=True)
        self.assertEqual(text, "")
        self.assertEqual(until, -1.0)

    def test_flush_includes_the_last_line(self):
        lines = _lines(("you", "hello there"))
        text, until = next_chunk(lines, -1.0, "you:", "they:", flush=True, already_sent=True)
        self.assertIn("hello there", text)
        self.assertEqual(until, 0.0)


class TestLiveFiles(unittest.TestCase):
    def test_folder_sits_next_to_the_recording(self):
        folder = live_folder(r"D:\audio\Meeting 2026.opus")
        self.assertTrue(folder.endswith(os.path.join("audio", "Meeting 2026 — live")))

    def test_edited_copies_are_written_only_when_the_text_changed(self):
        same = {
            "original": "you: hello",
            "original_edited": "you: hello",
            "ai": "you: hello.",
            "ai_edited": "you: hello.",
        }
        self.assertEqual(set(planned_files(same)), {"original.txt", "ai.txt"})
        changed = dict(same)
        changed["original_edited"] = "you: hello world"
        changed["ai_edited"] = "you: hello there."
        names = set(planned_files(changed))
        self.assertIn("original-edited.txt", names)
        self.assertIn("ai-edited.txt", names)

    def test_write_removes_an_edit_that_was_reverted(self):
        with tempfile.TemporaryDirectory() as folder:
            write_live_files(
                folder,
                {
                    "original": "you: hello",
                    "original_edited": "you: changed",
                    "ai": "",
                    "ai_edited": "",
                },
            )
            self.assertTrue(os.path.isfile(os.path.join(folder, "original-edited.txt")))
            write_live_files(
                folder,
                {
                    "original": "you: hello",
                    "original_edited": "you: hello",
                    "ai": "",
                    "ai_edited": "",
                },
            )
            self.assertFalse(os.path.isfile(os.path.join(folder, "original-edited.txt")))
            with open(os.path.join(folder, "original.txt"), encoding="utf-8") as handle:
                self.assertIn("hello", handle.read())
