"""Check the installed Codex app-server's merged defaults and visible model catalog."""

import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import subprocess
import threading
import time
import tomllib

from . import __version__


# config/read can also return provider credentials, private instructions and project
# records. Only the public preset's typed fields belong in a diagnostic report.
_FIELDS = (
    "model", "model_reasoning_effort", "plan_mode_reasoning_effort", "review_model",
    "model_context_window", "service_tier", "model_reasoning_summary", "model_verbosity",
    "web_search", "agents.enabled", "agents.default_subagent_model",
    "agents.default_subagent_reasoning_effort", "agents.max_concurrent_threads_per_session",
    "tools.web_search.context_size",
)
_MISSING = object()
_END = object()
_INVALID = object()
_WRITE_FAILED = object()
_ORIGINS = {
    "packagedDefaults", "mdm", "system", "enterpriseManaged", "user", "project",
    "sessionFlags", "legacyManagedConfigTomlFromFile", "legacyManagedConfigTomlFromMdm",
}
_EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
_PUBLIC_MODELS = {
    "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol", "gpt-6-astra",
    "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.6-terra", "gpt-5.6-luna",
    "o1", "o3", "o4-mini",
}
_MODEL_FIELDS = {"model", "review_model", "agents.default_subagent_model"}
_INTEGER_FIELDS = {"model_context_window", "agents.max_concurrent_threads_per_session"}
_OPTIONS = _EFFORTS | {
    "default", "priority", "fast", "flex", "auto", "concise", "detailed", "live", "cached", "indexed", "disabled",
}
_VERSION = re.compile(r"/(\d+\.\d+\.\d+(?:-(?:alpha|beta|rc|dev|nightly)(?:\.\d+)*)?)(?=[\s+-]|$)")
_SCOPE = (
    "Checks merged defaults for the selected project and the Codex model picker, which "
    "may use cached or bundled data. Verifying account access or the model and effort "
    "used for a turn requires evidence from an actual model request."
)


class _Failure(Exception):
    """A diagnostic message safe to display verbatim."""


class _RpcError(_Failure):
    """A method failed, but the connection may still serve independent requests."""


def _get(config, dotted):
    value = config
    for key in dotted.split("."):
        if not isinstance(value, dict) or key not in value:
            return _MISSING
        value = value[key]
    return value


def _display(key, value):
    if value is None or value is _MISSING:
        return None
    if key == "agents.enabled" and type(value) is bool:
        return value
    if key in _INTEGER_FIELDS and type(value) is int:
        return value
    choices = _PUBLIC_MODELS if key in _MODEL_FIELDS else _OPTIONS
    if isinstance(value, str) and value in choices:
        return value
    # Custom model names, unknown strings and unexpected objects can contain private data.
    return "<custom or unrecognized value>"


def _origin(origins, key, cwd):
    if not isinstance(origins, dict) or not isinstance(origins.get(key), dict):
        return None
    source = origins[key].get("name")
    if not isinstance(source, dict) or not isinstance(source.get("type"), str):
        return None
    kind = source["type"]
    if kind == "user" and source.get("profile"):
        return "user (selected profile)"
    if kind == "project" and isinstance(source.get("dotCodexFolder"), str):
        folder = Path(source["dotCodexFolder"])
        if folder.name == ".codex" and cwd.is_relative_to(folder.parent):
            location = os.path.relpath(folder / "config.toml", cwd)
            return f"project ({location})"
    return kind if kind in _ORIGINS else "other layer"


def _read_stdout(stream, inbox):
    # Notifications can arrive between any two responses and may contain private data.
    try:
        with stream:
            for line in stream:
                if not line.strip():
                    continue
                message = json.loads(line)
                if not isinstance(message, dict):
                    raise ValueError
                if "id" in message:
                    inbox.put(message)
    except (ValueError, OSError, RecursionError):
        inbox.put(_INVALID)
    finally:
        inbox.put(_END)


def _write_stdin(stream, outbox, inbox):
    # A stalled process may stop reading mid-request. Keep the calling thread free
    # to enforce the same deadline on writes and reads, including on Windows pipes.
    try:
        with stream:
            while (message := outbox.get()) is not _END:
                stream.write(json.dumps(message).encode("utf-8") + b"\n")
                stream.flush()
    except OSError:
        inbox.put(_WRITE_FAILED)


class _AppServer:
    def __init__(self, executable, home, cwd, deadline):
        self.deadline = deadline
        self.sequence = 0
        self.inbox = queue.SimpleQueue()
        self.outbox = queue.SimpleQueue()
        self.process = subprocess.Popen(
            [executable, "app-server"], cwd=cwd, env={**os.environ, "CODEX_HOME": str(home)},
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            start_new_session=(os.name == "posix"),
        )
        self.reader = threading.Thread(
            target=_read_stdout, args=(self.process.stdout, self.inbox), daemon=True,
        )
        self.writer = threading.Thread(
            target=_write_stdin, args=(self.process.stdin, self.outbox, self.inbox), daemon=True,
        )
        self.reader.start()
        self.writer.start()

    def send(self, message):
        self.outbox.put(message)

    def request(self, method, params):
        self.sequence += 1
        self.send({"method": method, "id": self.sequence, "params": params})
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise _Failure(f"The Codex app-server timed out during {method}.")
            try:
                message = self.inbox.get(timeout=min(remaining, threading.TIMEOUT_MAX))
            except queue.Empty:
                raise _Failure(f"The Codex app-server timed out during {method}.") from None
            if message is _END:
                raise _Failure(f"The Codex app-server closed its output during {method}.")
            if message is _WRITE_FAILED:
                raise _Failure(f"The Codex app-server closed its input during {method}.")
            if message is _INVALID:
                raise _Failure(f"The Codex app-server returned invalid JSON during {method}.")
            if type(message["id"]) not in (str, int):
                raise _Failure(f"The Codex app-server returned an invalid request ID during {method}.")
            if "method" in message:
                # This read-only client implements no server-initiated methods.
                self.send({"id": message["id"], "error": {"code": -32601, "message": "Method unavailable"}})
                continue
            if message["id"] != self.sequence:
                continue
            if "error" in message:
                error = message["error"]
                code = error.get("code") if isinstance(error, dict) else None
                suffix = f" (JSON-RPC {code})" if type(code) is int and abs(code) <= 2**31 else ""
                raise _RpcError(f"The Codex app-server rejected {method}{suffix}.")
            if not isinstance(message.get("result"), dict):
                raise _Failure(f"The Codex app-server returned an invalid result for {method}.")
            return message["result"]

    def close(self):
        self.outbox.put(_END)
        try:
            # An npm launcher can briefly outlive its native child after stdin reaches EOF.
            self.process.wait(timeout=max(0.0, min(1.0, self.deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                self.process.kill()
            self.process.wait(timeout=2)
        # Each worker owns its pipe. A descendant could have inherited a handle.
        self.reader.join(timeout=0.2)
        self.writer.join(timeout=0.2)


def _read_catalog(server, catalog, expected, config):
    model = expected["model"]
    wanted_effort = expected["model_reasoning_effort"]
    params = {"limit": 100, "includeHidden": False}
    provider = config.get("model_provider")
    if isinstance(provider, str) and provider:
        params["modelProvider"] = provider
    # A project can select a different model than the preset. Only its *own* row
    # can establish catalog selection of the specialized thread limit.
    selected_model = None
    v2 = _get(config, "features.multi_agent_v2")
    if (isinstance(v2, dict) and "max_concurrent_threads_per_session" in v2
            and v2.get("enabled") is not True and _get(config, "agents.enabled") is not False):
        selected_model = config.get("model")
    selected_version = None
    seen_cursors = set()
    unknown_efforts = False
    while True:
        page = server.request("model/list", params)
        if not isinstance(page.get("data"), list):
            raise _Failure("The model/list response did not contain a model list.")
        for entry in page["data"]:
            if not isinstance(entry, dict):
                raise _Failure("The model/list response contained an invalid model entry.")
            if entry.get("hidden", False):
                continue
            slug = entry.get("model") or entry.get("id")
            version = entry.get("multiAgentVersion")
            if version not in ("disabled", "v1", "v2"):
                version = None
            if selected_model is not None and slug == selected_model and version is not None:
                selected_version = version
            if slug != model:
                continue
            catalog["model_listed"] = True
            if version is not None:
                catalog["multi_agent_version"] = version
            options = entry.get("supportedReasoningEfforts")
            if not isinstance(options, list):
                unknown_efforts = True
                continue
            for option in options:
                effort = option.get("reasoningEffort") if isinstance(option, dict) else option
                if not isinstance(effort, str):
                    unknown_efforts = True
                    continue
                if effort in _EFFORTS and effort not in catalog["supported_efforts"]:
                    catalog["supported_efforts"].append(effort)
                if effort == wanted_effort:
                    catalog["effort_listed"] = True
        if catalog["effort_listed"] is True and (selected_model is None or selected_version is not None):
            return selected_version
        cursor = page.get("nextCursor")
        if cursor is None:
            if catalog["model_listed"] is None:
                catalog["model_listed"] = False
            elif catalog["effort_listed"] is None and not unknown_efforts:
                catalog["effort_listed"] = False
            return selected_version
        if not isinstance(cursor, str) or cursor in seen_cursors:
            raise _Failure("The model/list response contained an invalid or repeated pagination cursor.")
        seen_cursors.add(cursor)
        params["cursor"] = cursor


def _v2_concurrency(result, expected, model_version, cwd):
    config = result.get("config")
    v2 = _get(config, "features.multi_agent_v2")
    limit = "max_concurrent_threads_per_session"
    wanted = expected.get("agents." + limit)
    if not isinstance(v2, dict) or limit not in v2 or type(wanted) is not int:
        return None
    # Codex 0.172.0 core/src/config/mod.rs: a feature flag can force V2; otherwise
    # enabled agents can use the model's catalog version, even with the flag false.
    if v2.get("enabled") is True:
        selection = "feature"
    elif _get(config, "agents.enabled") is False or model_version in ("disabled", "v1"):
        selection = "inactive"
    elif model_version == "v2":
        selection = "model_catalog"
    else:
        selection = "unreported"
    key = "features.multi_agent_v2." + limit
    origin = _origin(result.get("origins"), key, cwd)
    label = f"{key} ({origin})" if origin else key
    total = v2[limit]
    children = total - 1 if type(total) is int and total >= 1 else None
    message = None
    if children is None:
        status = "invalid"
        message = f"{label} requires a positive integer including the primary thread."
    elif selection == "inactive":
        status = "inactive"
    elif children == wanted:
        status = "match"
    else:
        status = "unverified" if selection == "unreported" else "different"
        message = (f"{label} configures {total} total V2 slots ({children} for children). "
                   f"The preset requests {wanted} child slots.")
        if status == "unverified":
            message += " The effective model's multi-agent version is unreported."
        message += " Measuring runtime capacity requires a separate execution test."
    return {
        "setting": key, "origin": origin, "selection": selection, "status": status,
        "configured_total_slots": total if type(total) is int else None,
        "child_slots_if_v2": children, "preset_child_slots": wanted, "capacity_measured": False,
        "message": message,
    }


def inspect_runtime(home: Path, cwd: Path, executable: str, config_template: str,
                    timeout: float = 20.0) -> dict:
    """Read preset fields and picker support using a separate Codex process in the given home.

    The timeout covers the complete RPC sequence. Missing optional evidence is represented
    by None. The result contains only selected values and sanitized diagnostics.
    """
    catalog = {"model": None, "effort": None, "model_listed": None,
               "effort_listed": None, "supported_efforts": [], "multi_agent_version": None}
    report = {"ok": False, "version": None, "home_matches": None, "settings": {},
              "catalog": catalog, "v2_concurrency": None, "errors": [],
              "inference_request_sent": False, "scope": _SCOPE}
    server = None
    try:
        try:
            template = tomllib.loads(config_template)
        except (ValueError, TypeError):
            raise _Failure("The preset template is invalid TOML.") from None
        expected = {key: value for key in _FIELDS if (value := _get(template, key)) is not _MISSING}
        model, effort = expected.get("model"), expected.get("model_reasoning_effort")
        if not all(isinstance(value, str) and value for value in (model, effort)):
            raise _Failure("The preset must specify a model and a reasoning effort.")
        catalog.update(model=_display("model", model), effort=_display("model_reasoning_effort", effort))
        settings = report["settings"]
        for key, value in expected.items():
            settings[key] = {"expected": _display(key, value), "effective": None,
                             "status": "unreported", "origin": None}
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise _Failure("The diagnostic timeout must be a positive, finite number of seconds.")
        home, cwd = Path(home).expanduser().resolve(), Path(cwd).expanduser().resolve()
        if not home.is_dir():
            raise _Failure("The selected Codex home directory does not exist.")
        if not cwd.is_dir():
            raise _Failure("The selected project directory does not exist.")
        command = shutil.which(os.path.expanduser(executable))
        if command is None:
            raise _Failure("The Codex executable was not found. Supply the path to an installed Codex CLI.")
        server = _AppServer(os.path.abspath(command), home, cwd, time.monotonic() + timeout)
        init = server.request("initialize", {"clientInfo": {"name": "codex_astra_max", "version": __version__}})
        server.send({"method": "initialized", "params": {}})
        agent = init.get("userAgent")
        version = _VERSION.search(agent[:256]) if isinstance(agent, str) else None
        if version:
            report["version"] = version.group(1)
        reported_home = init.get("codexHome")
        if reported_home is not None:
            report["home_matches"] = isinstance(reported_home, str) and Path(reported_home).resolve() == home
            if not report["home_matches"]:
                raise _Failure("The app-server reported a different Codex home. Check the selected executable and home.")
        result = {}
        config = {}
        try:
            result = server.request("config/read", {"cwd": str(cwd), "includeLayers": False})
            if not isinstance(result.get("config"), dict):
                raise _RpcError("The config/read response did not contain a configuration.")
            config = result["config"]
            for key, wanted in expected.items():
                actual = _get(config, key)
                if actual is _MISSING:
                    status = "unreported"
                elif actual is None:
                    status = "unset"
                else:
                    status = "match" if type(actual) is type(wanted) and actual == wanted else "different"
                settings[key].update(effective=_display(key, actual), status=status,
                                     origin=_origin(result.get("origins"), key, cwd))
        except _RpcError as exc:
            report["errors"].append(str(exc))
        selected_version = None
        try:
            selected_version = _read_catalog(server, catalog, expected, config)
        except _Failure as exc:
            report["errors"].append(str(exc))
            if config.get("model") == model:
                selected_version = catalog["multi_agent_version"]
        concurrency = _v2_concurrency(result, expected, selected_version, cwd)
        report["v2_concurrency"] = concurrency
        if concurrency and concurrency["message"]:
            report["errors"].append(concurrency["message"])
        report["ok"] = (not report["errors"] and all(v["status"] == "match" for v in settings.values())
                        and catalog["model_listed"] is True and catalog["effort_listed"] is True)
    except _Failure as exc:
        report["errors"].append(str(exc))
    except (OSError, ValueError, RuntimeError):
        report["errors"].append("Codex could not start or access the selected executable or directories.")
    finally:
        if server is not None:
            try:
                server.close()
            except (OSError, subprocess.TimeoutExpired):
                report["ok"] = False
                report["errors"].append("The Codex app-server could not be shut down cleanly.")
    return report
