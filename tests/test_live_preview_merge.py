"""Live transcript lines: time order, window replace, echo drop."""
import unittest

import array

from whisperfast.core.live_preview import (
    format_live_text,
    merge_live_lines,
    next_audio_slice,
    pcm_rms,
    pcm_speech_level,
    text_is_looped,
)


class TestMergeLiveLines(unittest.TestCase):
    def test_interleaves_by_time_and_drops_echo(self):
        existing = [(0.0, "you", "hello")]
        out = merge_live_lines(
            existing,
            5.0,
            [(0.2, "next")],
            [(0.1, "them line"), (0.4, "next")],
        )
        self.assertEqual(out[0], (0.0, "you", "hello"))
        self.assertEqual(out[1], (5.1, "them", "them line"))
        self.assertEqual(out[2], (5.2, "you", "next"))
        self.assertEqual(len(out), 3)

    def test_next_pass_replaces_the_same_window(self):
        first = merge_live_lines([], 5.0, [(0.2, "next")], [(0.1, "them line")])
        again = merge_live_lines(first, 5.0, [(0.2, "revised")], [])
        self.assertEqual(again, [(5.2, "you", "revised")])

    def test_longer_line_replaces_a_repeated_prefix(self):
        existing = [(1.0, "you", "как это написать")]
        out = merge_live_lines(
            existing,
            4.0,
            [(0.2, "как это написать состав предложения")],
            [],
        )
        self.assertEqual(len(out), 1)
        self.assertIn("состав", out[0][2])

    def test_catch_up_reads_older_audio_before_the_tail(self):
        self.assertIsNone(next_audio_slice(5.0, 5.4))
        self.assertEqual(next_audio_slice(10.0, 40.0), (8.0, 20.0))

    def test_format_labels(self):
        text = format_live_text(
            [(1.0, "you", "hi"), (2.0, "them", "ok")],
            "говориш:",
            "говорять:",
        )
        self.assertEqual(text, "говориш: hi\nговорять: ok")

    def test_short_phrase_in_a_long_slice_still_counts(self):
        rate = 48000
        samples = array.array("h", [0] * (rate * 12))
        start = rate * 4
        for i in range(int(rate * 0.3)):
            samples[start + i] = 800
        self.assertGreaterEqual(pcm_speech_level(samples, rate), 180)
        self.assertLess(pcm_rms(samples), 180)

    def test_repeated_sound_is_a_loop(self):
        self.assertTrue(text_is_looped("м" * 40))
        self.assertTrue(text_is_looped("так так так так так так"))
        self.assertFalse(text_is_looped("Есть два звонка, на одном увольняют"))


class TestOriginalTabOwnsItsText(unittest.TestCase):
    def test_opening_tabs_puts_the_text_inside_the_original_page(self):
        import tkinter as tk
        from tkinter import ttk
        from unittest.mock import patch

        from whisperfast.ui.live_preview_ui import LivePreviewWindow

        root = tk.Tk()
        root.withdraw()
        try:
            window = LivePreviewWindow(type("App", (), {})())
            window.host = ttk.Frame(root)
            window.host.pack(fill="both", expand=True)
            window.hint = ttk.Label(window.host, text="")
            window.text = tk.Text(window.host)
            window.text.pack(fill="both", expand=True)
            body = "говориш: один два три чотири п'ять шість"
            window.text.insert("1.0", body)
            window._pushed_original = body
            lines = [(0.0, "you", "один два три чотири п'ять шість")]
            with patch("whisperfast.ui.live_preview_ui.snapshot_lines", return_value=lines), patch(
                "whisperfast.ui.live_preview_ui.snapshot_text", return_value=body
            ):
                window._maybe_open_tabs()
            self.assertIs(window.text.master.master, window.notebook)
            self.assertIn("один два", window.text.get("1.0", "end"))
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
