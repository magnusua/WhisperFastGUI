"""Which queue hover shows a tooltip."""
import unittest

from whisperfast.ui.widgets import queue_hover_tip_key


class TestQueueHoverTip(unittest.TestCase):
    def test_headers(self):
        self.assertEqual(queue_hover_tip_key("heading", "duration"), "tooltip_col_duration")
        self.assertEqual(queue_hover_tip_key("heading", "remove"), "tooltip_clear_queue")
        self.assertEqual(queue_hover_tip_key("heading", "note"), "tooltip_col_note")

    def test_duration_cell(self):
        self.assertEqual(queue_hover_tip_key("cell", "duration"), "tooltip_duration_value")

    def test_other_cells_have_no_tip(self):
        self.assertEqual(queue_hover_tip_key("cell", "filename"), "")
        self.assertEqual(queue_hover_tip_key("cell", "status"), "")
        self.assertEqual(queue_hover_tip_key("", "duration"), "")


if __name__ == "__main__":
    unittest.main()
