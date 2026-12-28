"""Server entrypoints must not log request targets containing signed URLs."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


TMP = tempfile.TemporaryDirectory(prefix="vod-server-logging-")
os.environ.update(VOD_BASE_DIR=TMP.name, VOD_ENV_FILE="", AI_PARSE_ENABLED="0")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from quark_vod import cli
import runpy


class ServerLoggingTests(unittest.TestCase):
    def test_all_supported_entrypoints_disable_uvicorn_access_logs(self):
        def module():
            with patch.object(sys, "argv", ["quark_vod", "serve"]), self.assertRaises(SystemExit):
                runpy.run_module("quark_vod", run_name="__main__")

        for start in (lambda: cli.main([]), module):
            with self.subTest(entrypoint=start), patch("uvicorn.run") as run:
                start()
                self.assertFalse(run.call_args.kwargs["access_log"])
                self.assertTrue(run.call_args.kwargs["factory"])
                self.assertEqual(run.call_args.args[0], "quark_vod.main:create_app")


if __name__ == "__main__":
    unittest.main()
