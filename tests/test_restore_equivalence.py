"""Regression checks for the offline complete-state comparison."""
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import verify_restore_equivalence as verify


class RestoreEquivalenceTests(unittest.TestCase):
    def test_reject_run_directory_inside_source_before_creation(self):
        with tempfile.TemporaryDirectory() as tmp:
            nested = Path(tmp) / "nested"
            with patch.object(sys, "argv", ["verify", tmp, str(nested)]), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    verify.main()
            self.assertEqual(error.exception.code, 2)
            self.assertFalse(nested.exists())

    def test_type_order_and_unlisted_fields_report_first_path(self):
        class State:
            events = [1, 2]

            def to_dict(self):
                return {"events": {"events": list(self.events)}, "future": self.extra}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = State()
            state.extra = 0
            output = io.StringIO()
            with redirect_stdout(output):
                verify.snapshot(state, root / "base")
                state.events = [True, 2]
                verify.snapshot(state, root / "head")
                state.events = [2, 1]
                state.extra = 0.0
                verify.snapshot(state, root / "reloaded")
                self.assertFalse(verify.compare(root))
            self.assertIn("events base != head $.events.events[0]", output.getvalue())
            self.assertIn("events base != reloaded $.events.events[0]", output.getvalue())
            self.assertIn("session base != reloaded $.future", output.getvalue())
