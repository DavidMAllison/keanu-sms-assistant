"""add_to_menu_queue tool (2026-12-04): "add it to the queue" had no tool behind it."""

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import tools


class TestAddToMenuQueue(unittest.TestCase):

    def _run(self, result, title="Test Bean Salad", day=""):
        with patch("tools._call_menubuilder_tool", return_value=result) as call:
            reply = tools._tool_add_to_menu_queue(title, day)
        return reply, call

    def test_passes_keyword_args(self):
        _, call = self._run({"status": "added", "title": "Test Bean Salad", "day": "Wed", "queue": []},
                            day="Wed")
        call.assert_called_once_with("add_to_menu_queue", title="Test Bean Salad", day="Wed")

    def test_added_with_day(self):
        reply, _ = self._run({"status": "added", "title": "Test Bean Salad", "day": "Wed", "queue": []})
        self.assertEqual(reply, "Queued 'Test Bean Salad' for Wed. It'll go on the next weekly menu.")

    def test_already_queued(self):
        reply, _ = self._run({"status": "already_queued", "title": "Test Bean Salad", "day": "", "queue": []})
        self.assertEqual(reply, "'Test Bean Salad' was already in the queue.")

    def test_not_found_lists_candidates_without_picking(self):
        reply, _ = self._run({"error": "not_found", "title": "bean salad",
                              "candidates": ["Test Bean Salad", "Test Bean Soup"]})
        self.assertTrue(reply.startswith("not_found:"))
        self.assertIn("Test Bean Salad; Test Bean Soup", reply)

    def test_not_active(self):
        reply, _ = self._run({"error": "not_active", "title": "Test Idea", "recipe_status": "idea"})
        self.assertIn("marked idea", reply)

    def test_invalid_day(self):
        reply, _ = self._run({"error": "invalid_day", "day": "Funday", "allowed": []}, day="Funday")
        self.assertIn("'Funday' isn't a day", reply)

    def test_bridge_failure_is_generic(self):
        reply, _ = self._run({"error": "Traceback ..."})
        self.assertEqual(reply, "something went wrong on my end")

    def test_offered_to_idea_submitters_not_kids(self):
        names = lambda lst: {t["name"] for t in lst}
        self.assertIn("add_to_menu_queue", names(tools.build_tool_list(False, False, True)))
        self.assertNotIn("add_to_menu_queue", names(tools.build_tool_list(True, False, False)))


if __name__ == "__main__":
    unittest.main()
