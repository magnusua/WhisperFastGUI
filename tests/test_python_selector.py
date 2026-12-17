"""When several Pythons exist, ask unless the user already confirmed the same set."""
import os
import sys
import unittest
from unittest.mock import patch

from whisperfast.setup.python_selector import (
    _discovered_ids,
    _should_prompt_python_choice,
    ensure_preferred_python,
)


def _cand(path):
    return {"path": path}


class TestShouldPromptPythonChoice(unittest.TestCase):
    def test_single_python_never_prompts(self):
        c = [_cand(os.path.join("py", "3.12", "python.exe"))]
        self.assertFalse(_should_prompt_python_choice(c, c[0]["path"], {}))

    def test_two_pythons_prompt_if_never_chosen(self):
        c = [
            _cand(os.path.join("py", "3.12", "python.exe")),
            _cand(os.path.join("py", "3.13", "python.exe")),
        ]
        self.assertTrue(_should_prompt_python_choice(c, c[1]["path"], {
            "python_path_chosen": False,
        }))

    def test_two_pythons_no_prompt_after_confirm_same_set(self):
        c = [
            _cand(os.path.join("py", "3.12", "python.exe")),
            _cand(os.path.join("py", "3.13", "python.exe")),
        ]
        ids = _discovered_ids(c)
        self.assertFalse(_should_prompt_python_choice(c, c[0]["path"], {
            "python_path_chosen": True,
            "python_discovered": ids,
        }))

    def test_prompts_again_when_new_install_appears(self):
        old = [_cand(os.path.join("py", "3.13", "python.exe"))]
        now = [
            _cand(os.path.join("py", "3.12", "python.exe")),
            _cand(os.path.join("py", "3.13", "python.exe")),
        ]
        self.assertTrue(_should_prompt_python_choice(now, old[0]["path"], {
            "python_path_chosen": True,
            "python_discovered": _discovered_ids(old),
        }))


class TestStartupSkipsConsoleSearch(unittest.TestCase):
    def test_saved_python_with_same_installs_does_not_search(self):
        settings = {
            "python_path": sys.executable,
            "python_discovered": ["same-dir"],
        }
        with patch("whisperfast.setup.python_selector.load_app_settings", return_value=settings):
            with patch("whisperfast.setup.python_selector._same_install", return_value=True):
                with patch("whisperfast.setup.python_selector._silent_python_ids", return_value=["same-dir"]):
                    with patch("whisperfast.setup.python_selector.discover_pythons") as discover:
                        ensure_preferred_python()
        discover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
