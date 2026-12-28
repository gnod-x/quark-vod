import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from quark_vod.application.playback import coordinator
from quark_vod.application.playback import resolution as playback_resolution
from quark_vod.engine.transfer import transfer_audit
from quark_vod.domain.transfer_errors import TransferFailed
from quark_vod.infrastructure.http.upstream_diagnostics import diagnostic, safe_diagnostic


class Stage2DiagnosticsTests(unittest.TestCase):
    def test_diagnostic_is_allowlisted(self):
        row = diagnostic("official_save", 400, {"status": -1, "errno": 41020,
                         "code": "secret", "data": {}, "error_info": "private"})
        self.assertEqual(row["rejection"], "file_token_rejected")
        self.assertNotIn("secret", json.dumps(row))

    def test_audit_does_not_persist_body(self):
        with tempfile.TemporaryDirectory() as root, patch.object(transfer_audit.config, "DATA_DIR", root):
            transfer_audit.record(9, "submit_save", outcome="unknown", code=400,
                                  diagnostic=diagnostic("official_save", 400,
                                  {"status": -1, "errno": 11001, "error_info": "private"}))
            value = json.loads((Path(root) / "transfer_audits" / "9.json").read_text())
        self.assertEqual(value[0]["rejection"], "oauth_invalid")
        self.assertNotIn("private", json.dumps(value))

    def test_cookie_404_dead_source_requires_documented_business_code(self):
        dead = diagnostic("cookie_token", 404, {"code": 41012, "data": {}})
        ordinary = diagnostic("cookie_token", 404, {"message": "private response"})
        self.assertEqual(dead["rejection"], "share_unavailable")
        self.assertEqual(ordinary["rejection"], "not_found_unclassified")
        self.assertNotIn("private", json.dumps(ordinary))

    def test_cookie_404_marks_only_documented_dead_share(self):
        rejected = TransferFailed("upstream HTTP 404")
        rejected.diagnostic = diagnostic("cookie_token", 404, {"code": 41012})
        ordinary = TransferFailed("upstream HTTP 404")
        ordinary.diagnostic = diagnostic("cookie_token", 404, {})
        with patch.object(coordinator.db, "mark_dead_source") as mark:
            self.assertTrue(playback_resolution._mark_dead_source_if_unavailable(
                "https://pan.quark.cn/s/dead", rejected))
            self.assertFalse(playback_resolution._mark_dead_source_if_unavailable(
                "https://pan.quark.cn/s/unknown", ordinary))
        mark.assert_called_once_with("https://pan.quark.cn/s/dead", "panshare",
                                     "upstream share unavailable")

    def test_audit_allowlist_discards_extra_credentials_and_body(self):
        row = safe_diagnostic({
            "endpoint": "cookie_token", "http_status": 404, "business_code": 41012,
            "rejection": "share_unavailable", "body": "private",
            "cookie": "synthetic-cookie", "refresh_token": "synthetic-refresh",
        })
        self.assertEqual(set(row), {"endpoint", "http_status", "business_code", "rejection"})
        self.assertNotIn("synthetic", json.dumps(row))


if __name__ == "__main__":
    unittest.main()
