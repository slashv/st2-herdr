#!/usr/bin/env python3
"""Host-side, read-only adapter between ST2 and Herdr."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any


VIEW_SCHEMA = "st2-herdr.view.v1"
CAPABILITIES_SCHEMA = "st2-herdr.capabilities.v1"
METADATA_SOURCE = "st2-herdr"
PANE_MARKER = re.compile(r"\[st2:(?P<identity>[^]]+)]$")
KNOWN_AGENT_KINDS = {
    "agy",
    "amp",
    "claude",
    "cline",
    "codex",
    "copilot",
    "cursor",
    "devin",
    "droid",
    "gemini",
    "grok",
    "hermes",
    "kilo",
    "kimi",
    "kiro",
    "maki",
    "mastracode",
    "omp",
    "opencode",
    "pi",
    "qodercli",
}


class BridgeError(RuntimeError):
    """An external read or reconciliation operation could not be completed."""


def _json_output(command: list[str], *, allow_failure: bool = False) -> Any:
    process = subprocess.run(command, text=True, capture_output=True, check=False)
    try:
        value = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        detail = process.stderr.strip() or process.stdout.strip() or "no output"
        raise BridgeError(f"{' '.join(command[:2])} returned non-JSON output: {detail}") from error
    if process.returncode != 0 and not allow_failure:
        detail = process.stderr.strip() or f"exit {process.returncode}"
        raise BridgeError(f"{' '.join(command[:2])} failed: {detail}")
    return value


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    process = subprocess.run(command, text=True, capture_output=True, check=False)
    if process.returncode != 0:
        detail = process.stderr.strip() or process.stdout.strip() or f"exit {process.returncode}"
        raise BridgeError(f"{' '.join(command[:2])} failed: {detail}")
    return process


def load_config(path: Path) -> dict[str, Any]:
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError as error:
        raise BridgeError(
            f"configuration is missing at {path}; create it with an explicit catalog path"
        ) from error
    except json.JSONDecodeError as error:
        raise BridgeError(f"configuration at {path} is not valid JSON: {error}") from error
    catalog = config.get("catalog")
    if not isinstance(catalog, str) or not Path(catalog).is_absolute():
        raise BridgeError("configuration field `catalog` must be an absolute path")
    interval = config.get("pollInterval", 5)
    if not isinstance(interval, (int, float)) or not 1 <= interval <= 300:
        raise BridgeError("configuration field `pollInterval` must be between 1 and 300 seconds")
    host = config.get("host")
    if host is not None and (not isinstance(host, str) or not host):
        raise BridgeError("configuration field `host` must be a non-empty string when present")
    return config


def default_config_path() -> Path:
    configured = os.environ.get("ST2_HERDR_CONFIG")
    if configured:
        return Path(configured)
    plugin_config = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    if plugin_config:
        return Path(plugin_config) / "config.json"
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    return xdg / "st2-herdr" / "config.json"


def workspace_label(workspace: str) -> str:
    canonical = str(Path(workspace).resolve())
    basename = Path(canonical).name or "root"
    suffix = hashlib.sha256(canonical.encode()).hexdigest()[:6]
    return f"st2 · {basename} [{suffix}]"


def pane_label(identity: str, display_name: str | None) -> str:
    return f"{display_name or identity} [st2:{identity}]"


def terminal_agent_kind(command: Any) -> str | None:
    if isinstance(command, list):
        word = str(command[0]) if command else ""
    else:
        try:
            words = shlex.split(str(command))
        except ValueError:
            words = str(command).split()
        word = words[0] if words else ""
    kind = Path(word).name.lower()
    return kind if kind in KNOWN_AGENT_KINDS else None


class Adapter:
    def __init__(self, config: dict[str, Any]):
        self.catalog = str(Path(config["catalog"]).resolve())
        self.host = config.get("host")
        self.interval = float(config.get("pollInterval", 5))
        self.st2 = config.get("st2Bin") or os.environ.get("ST2_HERDR_ST2_BIN") or "st2"
        self.herdr = (
            config.get("herdrBin")
            or os.environ.get("HERDR_BIN_PATH")
            or os.environ.get("ST2_HERDR_HERDR_BIN")
            or "herdr"
        )

    def _st2(self, command: str, *arguments: str, allow_failure: bool = False) -> Any:
        argv = [self.st2, "--catalog", self.catalog, command, *arguments]
        if self.host and command in {"graph", "tasks"}:
            argv.extend(["--host", self.host])
        return _json_output(argv, allow_failure=allow_failure)

    def graph(self) -> dict[str, Any]:
        graph = self._st2("graph", "--json", allow_failure=True)
        if not isinstance(graph, dict) or graph.get("schema") != "st2.agent-graph.v1":
            raise BridgeError("ST2 graph response is not st2.agent-graph.v1")
        return graph

    def roster(self) -> list[dict[str, Any]]:
        value = self._st2("agents", "--json", "--enrich")
        if not isinstance(value, list):
            raise BridgeError("ST2 roster response is not an array")
        return value

    def tasks(self) -> dict[str, Any]:
        value = self._st2("tasks", "--json", allow_failure=True)
        if not isinstance(value, dict) or value.get("schema") != "st2.task-inventory.v1":
            raise BridgeError("ST2 task response is not st2.task-inventory.v1")
        return value

    def sessions(self) -> list[dict[str, Any]]:
        value = self._st2("pty", "list", "--json")
        if not isinstance(value, list):
            raise BridgeError("PTY response is not an array")
        return value

    def _herdr_json(self, *arguments: str) -> Any:
        return _json_output([self.herdr, *arguments])

    def _herdr(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return _run([self.herdr, *arguments])

    def panes(self) -> list[dict[str, Any]]:
        result = self._herdr_json("pane", "list")
        return result.get("result", {}).get("panes", [])

    def workspaces(self) -> list[dict[str, Any]]:
        result = self._herdr_json("workspace", "list")
        return result.get("result", {}).get("workspaces", [])

    def view(self) -> dict[str, Any]:
        graph = self.graph()
        errors: list[dict[str, str]] = []

        def sampled(name: str, function: Any, fallback: Any) -> Any:
            try:
                return function()
            except BridgeError as error:
                errors.append({"source": name, "message": str(error)})
                return fallback

        roster = sampled("roster", self.roster, [])
        tasks = sampled("tasks", self.tasks, {"complete": False, "tasks": []})
        sessions = sampled("pty", self.sessions, [])
        panes = sampled("herdr", self.panes, [])
        presence_by_id = {row.get("identity"): row for row in roster}
        tasks_by_id: dict[str, list[dict[str, Any]]] = {}
        for task in tasks.get("tasks", []):
            tasks_by_id.setdefault(task.get("agent"), []).append(task)
        sessions_by_id = {row.get("name"): row for row in sessions}
        attachments: dict[str, dict[str, Any]] = {}
        for pane in panes:
            match = PANE_MARKER.search(str(pane.get("label", "")))
            if match:
                attachments.setdefault(match.group("identity"), pane)

        agents = []
        for declaration in graph.get("agents", []):
            identity = declaration.get("identity")
            agents.append(
                {
                    "identity": identity,
                    "declaration": declaration,
                    "presence": presence_by_id.get(identity),
                    "tasks": tasks_by_id.get(identity, []),
                    "pty": sessions_by_id.get(identity),
                    "attachment": attachments.get(identity),
                }
            )
        return {
            "schema": VIEW_SCHEMA,
            "observedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
            "complete": bool(graph.get("complete")) and not errors,
            "errors": errors,
            "sources": {
                "graph": graph,
                "roster": {"schema": "st2.agent-roster.v1", "agents": roster},
                "tasks": tasks,
                "pty": {"schema": "pty.session-list.v1", "sessions": sessions},
                "herdr": {"schema": "herdr.pane-list.v1", "panes": panes},
            },
            "agents": agents,
        }

    def _pane_has_pty(self, pane_id: str) -> bool:
        try:
            value = self._herdr_json("pane", "process-info", "--pane", pane_id)
        except BridgeError:
            return False
        processes = value.get("result", {}).get("process_info", {}).get(
            "foreground_processes", []
        )
        return any(process.get("name") == "pty" for process in processes)

    def _attach_command(self, session: dict[str, Any]) -> str:
        argv = ["env"]
        kind = terminal_agent_kind(session.get("command"))
        if kind:
            argv.append(f"HERDR_AGENT={kind}")
        pty_root = str(Path(self.catalog) / "pty")
        argv.extend(
            [f"PTY_ROOT={pty_root}", "pty", "attach", "--no-restart", session["name"]]
        )
        return shlex.join(argv)

    def _publish_metadata(
        self,
        pane_id: str,
        workspace_id: str,
        declaration: dict[str, Any],
        presence: dict[str, Any] | None,
        kind: str | None,
    ) -> None:
        identity = declaration["identity"]
        parent = declaration.get("supervisor", {}).get("resolved") or "-"
        display = declaration.get("name") or declaration.get("shortIdentity") or identity
        role = declaration.get("role") or "-"
        status = (presence or {}).get("status") or "unknown"
        tokens = {
            "st2_id": identity,
            "st2_role": role,
            "st2_parent": parent,
            "st2_desired": declaration.get("desiredState") or "unknown",
            "st2_presence": status,
        }
        arguments = [
            "pane",
            "report-metadata",
            pane_id,
            "--source",
            METADATA_SOURCE,
            "--display-agent",
            display,
        ]
        if kind:
            arguments.extend(["--agent", kind])
        for name, value in tokens.items():
            arguments.extend(["--token", f"{name}={value}"])
        self._herdr(*arguments)
        self._herdr(
            "workspace",
            "report-metadata",
            workspace_id,
            "--source",
            METADATA_SOURCE,
            "--token",
            f"st2_catalog={self.catalog}",
            "--token",
            f"st2_workspace={declaration.get('workspace') or self.catalog}",
        )

    def sync(self, only: str | None = None) -> dict[str, Any]:
        runtime = Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp"))
        scope = hashlib.sha256(f"{self.catalog}\0{self.host or ''}".encode()).hexdigest()[:16]
        lock_path = runtime / f"st2-herdr-{os.getuid()}-{scope}.lock"
        flags = os.O_RDWR | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(lock_path, flags, 0o600)
        try:
            with os.fdopen(descriptor, "w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                return self._sync_locked(only)
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            raise

    def _sync_locked(self, only: str | None = None) -> dict[str, Any]:
        self._herdr("status", "server")
        graph = self.graph()
        if not graph.get("complete") or not graph.get("valid"):
            raise BridgeError("refusing attachment reconciliation from an incomplete or invalid graph")
        roster = {row.get("identity"): row for row in self.roster()}
        declarations = {row["identity"]: row for row in graph.get("agents", [])}
        sessions = [
            row
            for row in self.sessions()
            if row.get("status") == "running" and row.get("tags", {}).get("role") == "agent"
        ]
        if only:
            sessions = [row for row in sessions if row.get("name") == only]
            if not sessions:
                raise BridgeError(f"no running ST2 agent PTY found for {only}")
        panes = self.panes()
        workspaces = self.workspaces()
        result: dict[str, Any] = {
            "schema": "st2-herdr.sync.v1",
            "catalog": self.catalog,
            "attached": [],
            "reused": [],
            "warnings": [],
        }

        for session in sessions:
            identity = session.get("name")
            declaration = declarations.get(identity)
            if declaration is None:
                result["warnings"].append(f"running PTY {identity!r} has no graph declaration")
                continue
            cwd = str(Path(session.get("cwd") or declaration.get("workspace") or self.catalog).resolve())
            label = pane_label(identity, declaration.get("name") or session.get("displayName"))
            matches = [pane for pane in panes if pane.get("label") == label]
            if len(matches) > 1:
                result["warnings"].append(
                    f"multiple Herdr panes have marker {label!r}; reusing {matches[0]['pane_id']}"
                )
            pane = matches[0] if matches else None
            if pane is None:
                workspace_name = workspace_label(cwd)
                workspace_matches = [
                    workspace for workspace in workspaces if workspace.get("label") == workspace_name
                ]
                if workspace_matches:
                    created = self._herdr_json(
                        "tab",
                        "create",
                        "--workspace",
                        workspace_matches[0]["workspace_id"],
                        "--cwd",
                        cwd,
                        "--label",
                        declaration.get("name") or declaration.get("shortIdentity") or identity,
                        "--no-focus",
                    )
                else:
                    created = self._herdr_json(
                        "workspace",
                        "create",
                        "--cwd",
                        cwd,
                        "--label",
                        workspace_name,
                        "--no-focus",
                    )
                    workspaces.append(created["result"]["workspace"])
                pane = created["result"]["root_pane"]
                self._herdr("pane", "rename", pane["pane_id"], label)
                pane["label"] = label
                panes.append(pane)

            pane_id = pane["pane_id"]
            if self._pane_has_pty(pane_id):
                result["reused"].append({"identity": identity, "paneId": pane_id})
            else:
                self._herdr("pane", "run", pane_id, self._attach_command(session))
                result["attached"].append({"identity": identity, "paneId": pane_id})
            kind = terminal_agent_kind(session.get("command"))
            self._publish_metadata(
                pane_id,
                pane["workspace_id"],
                declaration,
                roster.get(identity),
                kind,
            )
        return result

    def attachment(self, identity: str) -> dict[str, Any]:
        label_suffix = f"[st2:{identity}]"
        matches = [
            pane for pane in self.panes() if str(pane.get("label", "")).endswith(label_suffix)
        ]
        if not matches:
            raise BridgeError(f"ST2 agent {identity!r} has no Herdr attachment")
        if len(matches) > 1:
            raise BridgeError(f"ST2 agent {identity!r} has multiple Herdr attachments")
        return matches[0]

    def focus(self, identity: str) -> Any:
        pane = self.attachment(identity)
        return self._herdr_json("agent", "focus", pane["pane_id"])

    def read(self, identity: str, lines: int) -> Any:
        pane = self.attachment(identity)
        return self._herdr_json(
            "agent", "read", pane["pane_id"], "--source", "recent", "--lines", str(lines)
        )

    def prompt(self, identity: str, text: str) -> Any:
        pane = self.attachment(identity)
        return self._herdr_json("agent", "prompt", pane["pane_id"], text)


def runtime_summary(agent: dict[str, Any]) -> str:
    states = [task.get("runtime", {}).get("state", "?") for task in agent.get("tasks", [])]
    if not states:
        return "unknown"
    if "running" in states:
        return "running"
    return ",".join(sorted(set(states)))


def render_view(view: dict[str, Any]) -> str:
    graph = view["sources"]["graph"]
    generation = graph.get("catalogGeneration")
    condition = "valid" if graph.get("valid") else "INVALID"
    coverage = "complete" if view.get("complete") else "INCOMPLETE"
    lines = [
        f"ST2 catalog: {graph.get('catalog')}",
        f"generation: {generation if generation is not None else '-'}  {coverage}, {condition}",
        "",
    ]
    agents = {agent["identity"]: agent for agent in view.get("agents", [])}
    children: dict[str | None, list[str]] = {}
    for identity, agent in agents.items():
        parent = agent["declaration"].get("supervisor", {}).get("resolved")
        children.setdefault(parent, []).append(identity)
    for identities in children.values():
        identities.sort()

    rendered: set[str] = set()

    def walk(identity: str, prefix: str, last: bool) -> None:
        agent = agents[identity]
        declaration = agent["declaration"]
        rendered.add(identity)
        branch = "└─ " if last else "├─ "
        name = declaration.get("name")
        heading = f"{name} ({identity})" if name else identity
        role = declaration.get("role") or "-"
        presence = (agent.get("presence") or {}).get("status", "unknown")
        attached = (agent.get("attachment") or {}).get("pane_id", "-")
        pty_state = (agent.get("pty") or {}).get("status", "missing")
        lines.append(f"{prefix}{branch}{heading}  role={role}")
        extension = "   " if last else "│  "
        lines.append(
            f"{prefix}{extension}desired={declaration.get('desiredState')} "
            f"runtime={runtime_summary(agent)} pty={pty_state} "
            f"presence={presence} attached={attached}"
        )
        descendants = children.get(identity, [])
        for index, child in enumerate(descendants):
            if child in rendered:
                lines.append(f"{prefix}{extension}└─ {child} [cycle]")
            else:
                walk(child, prefix + extension, index == len(descendants) - 1)

    roots = children.get(None, [])
    for index, root in enumerate(roots):
        walk(root, "", index == len(roots) - 1)
    unresolved = sorted(set(agents) - rendered)
    if unresolved:
        lines.extend(["", "Unresolved/cyclic nodes:"])
        for index, identity in enumerate(unresolved):
            if identity not in rendered:
                walk(identity, "", index == len(unresolved) - 1)
    issues = graph.get("issues", [])
    if issues or view.get("errors"):
        lines.extend(["", "Diagnostics:"])
        for issue in issues:
            lines.append(
                f"- {issue.get('severity', 'error')}: {issue.get('code', 'unknown')}: "
                f"{issue.get('message', '')}"
            )
        for error in view.get("errors", []):
            lines.append(f"- error: {error['source']}: {error['message']}")
    return "\n".join(lines)


def capabilities() -> dict[str, Any]:
    return {
        "schema": CAPABILITIES_SCHEMA,
        "read": ["get_capabilities", "get_graph", "watch_events"],
        "operate": ["attach_agent", "focus_agent", "read_agent", "prompt_agent"],
        "mutateCatalog": [],
        "proposalOperations": [],
        "catalogReadOnly": True,
    }


def watch(adapter: Adapter) -> None:
    last_report: str | None = None
    while True:
        try:
            result = adapter.sync()
            report = json.dumps(result, sort_keys=True)
            if report != last_report:
                print(report, flush=True)
            last_report = report
        except BridgeError as error:
            report = f"st2-herdr: {error}"
            if report != last_report:
                print(report, file=sys.stderr, flush=True)
            last_report = report
        time.sleep(adapter.interval)


def watch_graph(adapter: Adapter, interval: float) -> None:
    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    previous_terminal = termios.tcgetattr(sys.stdin) if interactive else None
    if interactive:
        tty.setcbreak(sys.stdin.fileno())
    try:
        while True:
            if interactive:
                print("\033[2J\033[H", end="")
            print(render_view(adapter.view()))
            if not interactive:
                return
            print("\n[r] refresh  [q] close", flush=True)
            readable, _, _ = select.select([sys.stdin], [], [], interval)
            if readable:
                key = os.read(sys.stdin.fileno(), 1).lower()
                if key == b"q":
                    return
    finally:
        if previous_terminal is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, previous_terminal)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=default_config_path())
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("capabilities", help="print the versioned capability envelope")
    subcommands.add_parser("get-graph", help="print the composed read-only view as JSON")
    graph = subcommands.add_parser("graph", help="render the complete declared graph")
    graph.add_argument("--watch", type=float, metavar="SECONDS")
    sync = subcommands.add_parser("sync", help="idempotently attach running ST2 agent PTYs")
    sync.add_argument("identity", nargs="?")
    focus = subcommands.add_parser("focus", help="focus one attached ST2 agent")
    focus.add_argument("identity")
    read = subcommands.add_parser("read", help="read one attached ST2 agent terminal")
    read.add_argument("identity")
    read.add_argument("--lines", type=int, default=80)
    prompt = subcommands.add_parser("prompt", help="submit a prompt to one attached ST2 agent")
    prompt.add_argument("identity")
    prompt.add_argument("text")
    subcommands.add_parser("watch", help="continuously reconcile attachments and metadata")
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = build_parser().parse_args(argv)
    if arguments.command == "capabilities":
        print(json.dumps(capabilities(), indent=2))
        return 0
    try:
        config = load_config(arguments.config)
        adapter = Adapter(config)
        if arguments.command == "get-graph":
            print(json.dumps(adapter.view(), indent=2))
        elif arguments.command == "graph":
            if arguments.watch:
                watch_graph(adapter, arguments.watch)
            else:
                print(render_view(adapter.view()))
        elif arguments.command == "sync":
            print(json.dumps(adapter.sync(arguments.identity), indent=2))
        elif arguments.command == "focus":
            print(json.dumps(adapter.focus(arguments.identity), indent=2))
        elif arguments.command == "read":
            print(json.dumps(adapter.read(arguments.identity, arguments.lines), indent=2))
        elif arguments.command == "prompt":
            print(json.dumps(adapter.prompt(arguments.identity, arguments.text), indent=2))
        elif arguments.command == "watch":
            watch(adapter)
        return 0
    except (BridgeError, KeyboardInterrupt) as error:
        if isinstance(error, KeyboardInterrupt):
            return 130
        print(f"st2-herdr: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
