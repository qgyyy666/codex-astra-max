"""Command-line entry points for previewing, applying, and inspecting the profile."""

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
import tomllib
from importlib.resources import files

from . import __version__
from .doctor import inspect_runtime
from .storage import apply_plan, build_plan, inspect_guidance, restore_backup


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-astra-max",
        description="Manage a quality-first local Codex profile.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    help_text = {
        "plan": "Preview changes to the configuration and global instructions.",
        "apply": "Back up the affected files and apply the profile.",
        "restore": "Restore the previous contents using a local backup ID.",
        "doctor": "Inspect effective project settings and the Codex model catalog.",
    }
    for name, summary in help_text.items():
        command = commands.add_parser(name, help=summary, description=summary)
        command.add_argument("--home", type=Path, help="Codex home. Defaults to CODEX_HOME or ~/.codex.")
        if name == "restore":
            command.add_argument("backup_id", metavar="BACKUP_ID", help="The backup ID printed by apply.")
        if name == "doctor":
            command.add_argument("--project", type=Path, default=Path.cwd(), help="Project directory to inspect.")
            command.add_argument("--codex", default="codex", help="Codex CLI executable name or path.")
            command.add_argument("--json", action="store_true", help="Print a machine-readable result.")
    return parser


def _leaves(data: dict, prefix: tuple[str, ...] = ()):
    for key, value in data.items():
        path = (*prefix, key)
        if isinstance(value, dict):
            yield from _leaves(value, path)
        else:
            yield path, value


def _preview(home: Path, config_template: str, policy: str) -> None:
    changes = build_plan(home, config_template, policy)
    print(f"Codex home  {home}")
    for change in changes:
        if not change.changed:
            print(f"  Already matches  {change.name}")
            continue
        print(f"  Would {'create' if change.before is None else 'update'}  {change.name}")
        if change.name != "config.toml":
            continue
        original = tomllib.loads((change.before or b"").decode("utf-8-sig"))
        if "max_threads" in original.get("agents", {}):
            print("    Migrate agents.max_threads to agents.max_concurrent_threads_per_session")
        for path, value in _leaves(tomllib.loads(config_template)):
            previous = original
            for key in path:
                previous = previous.get(key) if isinstance(previous, dict) else None
            if type(previous) is not type(value) or previous != value:
                print(f"    {'.'.join(path)} = {json.dumps(value, ensure_ascii=False)}")


def _show_doctor(report: dict) -> None:
    print(f"Codex  {report.get('version') or 'version unavailable'}")
    settings = report.get("settings", {})
    matching = sum(field["status"] == "match" for field in settings.values())
    print(f"Matching effective settings  {matching}/{len(settings)}")
    for name, field in settings.items():
        if field["status"] != "match":
            print(f"  {name}  {field['status']}  expected {field['expected']!r}, effective {field['effective']!r}")
            if field.get("origin"):
                print(f"    Source  {field['origin']}")
    catalog = report.get("catalog", {})
    status = {True: "listed", False: "absent", None: "unreported"}
    print(f"Model  {catalog.get('model') or '?'}  {status[catalog.get('model_listed')]}")
    print(f"Reasoning effort  {catalog.get('effort') or '?'}  {status[catalog.get('effort_listed')]}")
    guidance = report["global_instructions"]
    guidance_status = {True: "matches", False: "missing or different", None: "could not verify"}
    print(f"Global guidance on disk  {guidance.get('file') or '?'}  {guidance_status[guidance['matches']]}")
    for message in report.get("warnings", []):
        print(f"  {message}")
    for message in report.get("errors", []):
        print(f"  {message}")
    if report.get("scope"):
        print(report["scope"])


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configured_home = args.home or os.environ.get("CODEX_HOME") or (Path.home() / ".codex")
    home = Path(configured_home).expanduser().absolute()
    try:
        if args.command == "restore":
            restore_backup(home, args.backup_id)
            print(f"Restored from backup  {args.backup_id}")
            return 0
        resources = files("codex_astra_max").joinpath("data")
        template = resources.joinpath("profile.toml").read_text(encoding="utf-8")
        policy = resources.joinpath("policy.md").read_text(encoding="utf-8")
        if args.command == "doctor":
            report = inspect_runtime(home, args.project.expanduser().absolute(), args.codex, template)
            try:
                active_file, matches = inspect_guidance(home, policy)
            except (ValueError, OSError):
                active_file, matches = None, None
                report["errors"].append("Could not verify the managed block in the global instructions file.")
            report["global_instructions"] = {"file": active_file, "matches": matches, "evidence": "on disk"}
            report["ok"] = report["ok"] and matches is True
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=True))
            else:
                _show_doctor(report)
            return 0 if report["ok"] else 1
        if args.command == "plan":
            _preview(home, template, policy)
            return 0
        backup = apply_plan(home, template, policy)
        if backup is None:
            print("The profile already matches.")
        else:
            print(f"Applied to  {home}")
            print(f"Backup  {backup}")
            if os.name == "nt":
                home_arg = "'" + str(home).replace("'", "''") + "'"
                shell = "PowerShell"
            else:
                home_arg = shlex.quote(str(home))
                shell = "shell"
            print(f"Restore ({shell})  codex-astra-max restore {backup.name} --home {home_arg}")
        return 0
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"codex-astra-max: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
