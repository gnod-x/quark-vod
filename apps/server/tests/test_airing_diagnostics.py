"""A normal automation child emits bounded diagnostics without raw exceptions."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from quark_vod.application.automation import automation_events
from quark_vod.integrations.hometheater import airing_chase as child


class AiringDiagnosticsTests(unittest.TestCase):
    def run_child(self, result=None, error=None):
        written = []
        output = io.StringIO()
        with patch.object(child, "airing_chase", return_value=result, side_effect=error), \
             patch.object(child.db, "close") as close, \
             patch.object(automation_events.os, "write", side_effect=lambda fd, data: written.append(data)), \
             redirect_stdout(output):
            status = child.main()
        close.assert_called_once_with()
        events = [json.loads(line[len(automation_events.PREFIX):]) for line in written]
        return status, events, output.getvalue()

    def test_partial_result_preserves_safe_failure_reason_and_counts(self):
        status, events, _output = self.run_child({
            "checked": 20, "added": 2, "errors": 3, "partial": True,
            "error_counts": {"source_incomplete": 2, "upstream_unavailable": 1},
        })
        self.assertEqual(status, 1)
        failures = {event["error_code"]: event["count"] for event in events if "error_code" in event}
        self.assertEqual(failures, {"source_incomplete": 2, "upstream_unavailable": 1})
        self.assertEqual(events[-1]["result"], {
            "status": "partial", "count": 20, "changed": 2, "failed": 3,
        })

    def test_uncaught_error_emits_safe_code_and_hides_exception_text(self):
        status, events, output = self.run_child(error=ValueError(
            "https://private.invalid/?token=synthetic-private /private/account.json"))
        self.assertEqual(status, 1)
        self.assertEqual(events[0]["error_code"], "airing_execution_failed")
        raw = json.dumps(events) + output
        for private in ("private.invalid", "synthetic-private", "/private/account.json"):
            self.assertNotIn(private, raw)
        self.assertEqual(json.loads(output)["error_type"], "ValueError")


if __name__ == "__main__":
    unittest.main()
