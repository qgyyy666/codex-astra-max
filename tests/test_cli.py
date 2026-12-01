import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from codex_astra_max.cli import main


class CommandLineTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / "profile"

    def invoke(self, *args):
        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = main([*args, "--home", str(self.home)])
        return result, output.getvalue(), errors.getvalue()

    def test_clean_install_and_restore_using_cli(self):
        status, preview, errors = self.invoke("plan")
        self.assertEqual((status, errors), (0, ""))
        self.assertIn("model_reasoning_effort", preview)
        self.assertFalse(self.home.exists())

        status, applied, _ = self.invoke("apply")
        self.assertEqual(status, 0)
        self.assertIn("--home ", applied)
        self.assertIn(str(self.home), applied)
        settings = tomllib.loads((self.home / "config.toml").read_text(encoding="utf-8-sig"))
        self.assertEqual(settings["service_tier"], "default")
        self.assertEqual(settings["agents"]["max_concurrent_threads_per_session"], 16)
        backup_parent = self.home / "backups" / "codex-astra-max"
        backup_ids = sorted(p.name for p in backup_parent.iterdir() if p.is_dir())
        self.assertEqual(len(backup_ids), 1)
        self.assertIn("already matches", self.invoke("apply")[1])
        self.assertEqual(self.invoke("restore", backup_ids[0])[0], 0)
        self.assertFalse((self.home / "config.toml").exists())
        self.assertFalse((self.home / "AGENTS.md").exists())

    def test_failure_is_reported_before_changes(self):
        self.home.mkdir()
        config = self.home / "config.toml"
        config.write_bytes(b"a = [\n")
        status, _, errors = self.invoke("apply")
        self.assertNotEqual(status, 0)
        self.assertTrue(errors)
        self.assertEqual(config.read_bytes(), b"a = [\n")
        self.assertFalse((self.home / "AGENTS.md").exists())

    def test_environment_home_works_without_default_user_writes(self):
        with patch.dict(os.environ, {"CODEX_HOME": str(self.home)}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["plan"]), 0)
        self.assertFalse(self.home.exists())

    def test_json_doctor_propagates_mismatch(self):
        sample = {"ok": False, "errors": ["Unavailable fixture model"], "inference_request_sent": False}
        with patch("codex_astra_max.cli.inspect_runtime", return_value=sample) as inspector:
            status, output, _ = self.invoke("doctor", "--json", "--project", str(self.home.parent))
        self.assertEqual(status, 1)
        report = json.loads(output)
        self.assertFalse(report["inference_request_sent"])
        self.assertFalse(report["global_instructions"]["matches"])
        self.assertEqual(report["errors"], ["Unavailable fixture model"])
        self.assertEqual(inspector.call_args.args[0], self.home)

    def test_doctor_requires_matching_guidance_even_if_native_fields_match(self):
        with patch("codex_astra_max.cli.inspect_runtime", side_effect=lambda *_: {"ok": True, "errors": []}):
            status, output, _ = self.invoke("doctor", "--json")
            self.assertEqual(status, 1)
            self.assertFalse(json.loads(output)["global_instructions"]["matches"])
            self.assertEqual(self.invoke("apply")[0], 0)
            status, output, _ = self.invoke("doctor", "--json")
            self.assertEqual(status, 0)
            self.assertTrue(json.loads(output)["global_instructions"]["matches"])


if __name__ == "__main__":
    unittest.main()
