import json
import os
from importlib.resources import files
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

from codex_astra_max.doctor import inspect_runtime


TEMPLATE = files("codex_astra_max").joinpath("data", "profile.toml").read_text(encoding="utf-8")
MODEL = tomllib.loads(TEMPLATE)["model"]
SECRET = "private-fixture-data-that-must-never-be-reported"
FAKE_SERVER = r'''
import json, os, sys, time
from pathlib import Path

fixture = json.loads(Path("fixture.json").read_text(encoding="utf-8"))
home = os.environ["CODEX_HOME"]
print(fixture["secret"], file=sys.stderr, flush=True)

def emit(message):
    print(json.dumps(message), flush=True)

with Path("calls.jsonl").open("w", encoding="utf-8") as log:
    for line in sys.stdin:
        request = json.loads(line)
        log.write(json.dumps({"request": request, "home": home, "cwd": os.getcwd()}) + "\n")
        log.flush()
        method = request.get("method")
        if method in (None, "initialized"):
            continue
        if method == fixture.get("fault_method"):
            mode = fixture["fault"]
            if mode == "timeout":
                time.sleep(60)
            elif mode == "close":
                break
            elif mode == "invalid":
                print(fixture["secret"], flush=True)
                continue
            else:
                emit({"id": request["id"], "error": {"code": -32603, "message": fixture["secret"]}})
                continue
        if method == "initialize":
            result = fixture.get("initialize", {"userAgent": "codex/0.172.0 " + fixture["secret"],
                                                "codexHome": home})
            if fixture.get("noise"):
                emit({"method": "account/updated", "params": {"private": fixture["secret"]}})
                emit({"id": "server-request", "method": "unsupported", "params": {}})
                emit({"id": 12345, "result": {"ignored": fixture["secret"]}})
        elif method == "config/read":
            result = fixture["config"]
        elif method == "model/list":
            result = fixture["pages"][request["params"].get("cursor", "first")]
        else:
            raise RuntimeError("Unexpected request")
        emit({"id": request["id"], "result": result})
        if method == "model/list" and fixture.get("stop_reading"):
            time.sleep(60)
'''


def leaf_paths(values, prefix=""):
    for key, value in values.items():
        if isinstance(value, dict):
            yield from leaf_paths(value, prefix + key + ".")
        else:
            yield prefix + key


class DoctorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "codex home"
        self.project = self.root / "project with spaces"
        self.home.mkdir()
        self.project.mkdir()
        self.script = self.root / "fake app-server.py"
        self.script.write_text(FAKE_SERVER, encoding="utf-8")
        self.fixture = {
            "secret": SECRET,
            "config": {"config": tomllib.loads(TEMPLATE)},
            "pages": {"first": {"data": [{"id": MODEL, "model": MODEL, "hidden": False,
                                         "supportedReasoningEfforts": [{"reasoningEffort": "max"}]}]}},
        }

    def inspect(self, timeout=5):
        # Launch an actual Python subprocess on every OS. The app-server selected by
        # production code receives exactly one fixed argument and a child-only home.
        (self.project / "fixture.json").write_text(json.dumps(self.fixture), encoding="utf-8")
        popen = subprocess.Popen

        def launch(argv, **kwargs):
            self.assertEqual(argv, [os.path.abspath(sys.executable), "app-server"])
            self.assertNotIn("shell", kwargs)
            self.assertEqual(Path(kwargs["cwd"]), self.project)
            self.child = popen([sys.executable, "-I", "-u", str(self.script)], **kwargs)
            return self.child

        with patch.dict(os.environ, {"CODEX_HOME": "parent-environment-sentinel"}):
            with patch("codex_astra_max.doctor.subprocess.Popen", side_effect=launch):
                report = inspect_runtime(self.home, self.project, sys.executable, TEMPLATE, timeout)
            self.assertEqual(os.environ["CODEX_HOME"], "parent-environment-sentinel")
        self.assertIsNotNone(self.child.poll())
        self.assertNotIn(SECRET, json.dumps(report))
        self.assertFalse(report["inference_request_sent"])
        return report

    def calls(self):
        lines = (self.project / "calls.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines]

    def test_all_preset_fields_and_picker_pagination(self):
        self.fixture["noise"] = True
        self.fixture["config"]["config"].update(
            model_provider="project-provider",
            developer_instructions=SECRET,
            model_providers={"project-provider": {"http_headers": {"Authorization": SECRET}}},
        )
        self.fixture["pages"] = {
            "first": {"data": [{"id": MODEL, "model": "other-model", "hidden": False}],
                      "nextCursor": "next-page"},
            "next-page": {"data": [{"model": MODEL, "supportedReasoningEfforts": [
                {"reasoningEffort": "high", "description": SECRET}, {"reasoningEffort": "max"}]}]},
        }
        report = self.inspect()
        self.assertTrue(report["ok"], report["errors"])
        self.assertTrue(report["home_matches"])
        self.assertEqual(report["version"], "0.172.0")
        self.assertEqual(set(report["settings"]), set(leaf_paths(tomllib.loads(TEMPLATE))))
        self.assertTrue(all(v["status"] == "match" for v in report["settings"].values()))
        self.assertEqual(report["catalog"]["supported_efforts"], ["high", "max"])
        self.assertTrue(report["catalog"]["effort_listed"])
        calls = self.calls()
        self.assertTrue(all(entry["home"] == str(self.home) for entry in calls))
        requests = [entry["request"] for entry in calls if "method" in entry["request"]]
        self.assertEqual([r["method"] for r in requests],
                         ["initialize", "initialized", "config/read", "model/list", "model/list"])
        self.assertEqual(requests[2]["params"]["cwd"], str(self.project))
        self.assertFalse(requests[-1]["params"]["includeHidden"])
        self.assertEqual(requests[-1]["params"]["modelProvider"], "project-provider")
        self.assertEqual(requests[-1]["params"]["cursor"], "next-page")
        self.assertTrue(any(entry["request"].get("id") == "server-request" for entry in calls))

    def test_effective_overrides_types_and_private_origins(self):
        result = self.fixture["config"]
        actual = result["config"]
        actual.update(model="gpt-6.2-sol", model_reasoning_effort="medium", review_model=SECRET)
        actual["agents"]["enabled"] = 1
        actual["plan_mode_reasoning_effort"] = None
        del actual["tools"]["web_search"]["context_size"]
        result["origins"] = {
            "model": {"name": {"type": "project", "dotCodexFolder": str(self.project / ".codex")}},
            "model_reasoning_effort": {"name": {"type": "user", "profile": SECRET}},
            "review_model": {"name": {"type": "enterpriseManaged", "name": SECRET, "id": SECRET}},
        }
        report = self.inspect()
        settings = report["settings"]
        self.assertFalse(report["ok"])
        self.assertEqual(settings["model"]["effective"], "gpt-6.2-sol")
        self.assertIn("project", settings["model"]["origin"])
        self.assertIn("config.toml", settings["model"]["origin"])
        self.assertEqual(settings["model_reasoning_effort"]["origin"], "user (selected profile)")
        self.assertEqual(settings["agents.enabled"]["status"], "different")
        self.assertEqual(settings["plan_mode_reasoning_effort"]["status"], "unset")
        self.assertEqual(settings["tools.web_search.context_size"]["status"], "unreported")
        self.assertTrue(report["catalog"]["effort_listed"])

    def test_private_model_deployments_with_public_prefixes_are_redacted(self):
        cfg = self.fixture["config"]["config"]
        cfg.update(model="gpt-6.2-" + SECRET, review_model="o1-" + SECRET)
        cfg["agents"]["default_subagent_model"] = "gpt-6.2-astra-" + SECRET
        self.fixture["initialize"] = {"userAgent": "custom/0.172.0-" + SECRET}
        report = self.inspect()
        self.assertEqual(report["version"], "0.172.0")
        for name in ("model", "review_model", "agents.default_subagent_model"):
            self.assertEqual(report["settings"][name]["effective"], "<custom or unrecognized value>")

    def test_v2_total_slot_override_respects_feature_and_catalog_selection(self):
        limit = "max_concurrent_threads_per_session"
        cases = [
            (True, "v1", 4, "feature", "different", False),
            (False, "v2", 1, "model_catalog", "different", False),
            (None, "v2", 4, "model_catalog", "different", False),
            (False, "v1", 4, "inactive", "inactive", True),
            (None, None, 4, "unreported", "unverified", False),
            (True, "v2", 17, "feature", "match", True),
            (True, "v2", 0, "feature", "invalid", False),
        ]
        for enabled, version, total, selection, status, ok in cases:
            with self.subTest(enabled=enabled, version=version, total=total):
                v2 = {limit: total, "subagent_developer_instructions": SECRET}
                if enabled is not None:
                    v2["enabled"] = enabled
                self.fixture["config"]["config"]["features"] = {"multi_agent_v2": v2}
                self.fixture["config"]["origins"] = {
                    "features.multi_agent_v2." + limit: {"name": {"type": "user", "file": SECRET}},
                }
                self.fixture["pages"]["first"]["data"][0]["multiAgentVersion"] = version
                report = self.inspect()
                self.assertEqual(report["ok"], ok, report["errors"])
                self.assertEqual(report["settings"]["agents." + limit]["status"], "match")
                cap = report["v2_concurrency"]
                self.assertEqual(cap["origin"], "user")
                self.assertEqual(cap["selection"], selection)
                self.assertEqual(cap["status"], status)
                self.assertEqual(cap["configured_total_slots"], total)
                self.assertEqual(cap["child_slots_if_v2"], total - 1 if total else None)
                self.assertEqual(cap["preset_child_slots"], 16)
                self.assertFalse(cap["capacity_measured"])
                if not ok:
                    self.assertIn("features.multi_agent_v2", report["errors"][0])

    def test_v2_cap_does_not_apply_preset_catalog_row_to_a_different_effective_model(self):
        cfg = self.fixture["config"]["config"]
        cfg.update(model="gpt-6.2-sol", features={"multi_agent_v2": {"max_concurrent_threads_per_session": 2}})
        self.fixture["pages"]["first"]["data"][0]["multiAgentVersion"] = "v2"
        self.assertEqual(self.inspect()["v2_concurrency"]["status"], "unverified")
        self.fixture["pages"]["first"]["nextCursor"] = "project-model"
        self.fixture["pages"]["project-model"] = {"data": [{"model": "gpt-6.2-sol", "multiAgentVersion": "v1"}]}
        report = self.inspect()
        self.assertEqual(report["v2_concurrency"]["status"], "inactive")
        self.assertEqual(report["catalog"]["multi_agent_version"], "v2")
        self.assertTrue(report["catalog"]["effort_listed"])

    def test_older_optional_fields(self):
        self.fixture["initialize"] = {}
        self.fixture["pages"]["first"] = {"data": [{"id": MODEL, "supportedReasoningEfforts": ["max"]}]}
        report = self.inspect()
        self.assertTrue(report["ok"])
        self.assertIsNone(report["home_matches"])
        self.assertIsNone(report["version"])
        self.assertIsNone(report["settings"]["model"]["origin"])

    def test_picker_hidden_missing_effort_and_unsupported(self):
        cases = [
            ({"model": MODEL, "hidden": True, "supportedReasoningEfforts": ["max"]}, False, None),
            ({"model": MODEL, "defaultReasoningEffort": "max"}, True, None),
            ({"model": MODEL, "supportedReasoningEfforts": ["medium", "xhigh"]}, True, False),
        ]
        for row, model_listed, effort_listed in cases:
            with self.subTest(row=row):
                self.fixture["pages"]["first"] = {"data": [row]}
                report = self.inspect()
                self.assertFalse(report["ok"])
                self.assertIs(report["catalog"]["model_listed"], model_listed)
                self.assertIs(report["catalog"]["effort_listed"], effort_listed)

    def test_wrong_home_aborts_before_reading_configuration(self):
        self.fixture["initialize"] = {"codexHome": str(self.root)}
        report = self.inspect()
        self.assertFalse(report["ok"])
        self.assertFalse(report["home_matches"])
        self.assertIn("different Codex home", report["errors"][0])
        self.assertNotIn("config/read", [c["request"].get("method") for c in self.calls()])

    def test_rpc_error_preserves_independent_evidence(self):
        for method in ("config/read", "model/list"):
            with self.subTest(method=method):
                self.fixture.update(fault_method=method, fault="error")
                report = self.inspect()
                self.assertFalse(report["ok"])
                self.assertIn(method, report["errors"][0])
                self.assertIn("-32603", report["errors"][0])
                if method == "config/read":
                    self.assertTrue(report["catalog"]["effort_listed"])
                else:
                    self.assertEqual(report["settings"]["model"]["status"], "match")

    def test_catalog_cursor_cycle_is_inconclusive(self):
        self.fixture["pages"] = {"first": {"data": [], "nextCursor": SECRET},
                                 SECRET: {"data": [], "nextCursor": SECRET}}
        report = self.inspect()
        self.assertFalse(report["ok"])
        self.assertIsNone(report["catalog"]["model_listed"])
        self.assertIn("cursor", report["errors"][0])

    def test_deadline_also_bounds_a_blocked_pipe_write(self):
        self.fixture["pages"] = {"first": {"data": [], "nextCursor": "x" * 1_000_000}}
        self.fixture["stop_reading"] = True
        before = time.monotonic()
        report = self.inspect(timeout=1.5)
        self.assertLess(time.monotonic() - before, 8)
        self.assertFalse(report["ok"])
        self.assertIn("timed out during model/list", report["errors"][0])

    def test_timeout_and_broken_output_close_the_child(self):
        for fault in ("timeout", "close", "invalid"):
            with self.subTest(fault=fault):
                self.fixture.update(fault_method="initialize", fault=fault)
                before = time.monotonic()
                report = self.inspect(timeout=0.4 if fault == "timeout" else 5)
                self.assertLess(time.monotonic() - before, 8)
                self.assertFalse(report["ok"])
                self.assertIn("initialize", report["errors"][0])

    def test_missing_executable_and_invalid_timeout(self):
        missing = inspect_runtime(self.home, self.project, str(self.root / "missing-codex"), TEMPLATE)
        self.assertFalse(missing["ok"])
        self.assertIn("executable", missing["errors"][0])
        for timeout in (0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=timeout):
                report = inspect_runtime(self.home, self.project, sys.executable, TEMPLATE, timeout)
                self.assertFalse(report["ok"])
                self.assertIn("timeout", report["errors"][0])

    def test_absent_directory_remains_absent_and_bad_template_is_sanitized(self):
        missing = self.root / "absent-home"
        report = inspect_runtime(missing, self.project, sys.executable, TEMPLATE)
        self.assertFalse(report["ok"])
        self.assertIn("Codex home", report["errors"][0])
        self.assertFalse(missing.exists())
        invalid = inspect_runtime(self.home, self.project, sys.executable, "invalid " + SECRET)
        self.assertFalse(invalid["ok"])
        self.assertNotIn(SECRET, json.dumps(invalid))
