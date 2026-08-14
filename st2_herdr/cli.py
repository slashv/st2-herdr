#!/usr/bin/env python3
"""Host-side ST2 control-plane adapter for Herdr."""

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

from .proposals import ProposalError, ProposalStore, build_agent
from .workspace import (
    binding_for_workspace,
    binding_id,
    build_bindings,
    legacy_workspace_label,
    workspace_label as binding_workspace_label,
    workspace_path,
)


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


def default_boot_prompt(name: str, role: str) -> str:
    return (
        f"You are {name}, an ST2-managed {role} agent. Wait for explicit work. "
        "After fully handling an ST2 inbox message and replying when appropriate, "
        "archive it so it is not handled again."
    )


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
    roots = config.get("allowedWorkspaceRoots")
    if roots is not None and (
        not isinstance(roots, list)
        or not roots
        or not all(isinstance(root, str) and Path(root).is_absolute() for root in roots)
    ):
        raise BridgeError(
            "configuration field `allowedWorkspaceRoots` must be a non-empty array of absolute paths"
        )
    commands = config.get("harnessCommands")
    if commands is not None and (
        not isinstance(commands, dict)
        or not commands
        or not all(
            isinstance(name, str)
            and name
            and isinstance(command, list)
            and command
            and all(isinstance(argument, str) and argument for argument in command)
            for name, command in commands.items()
        )
    ):
        raise BridgeError(
            "configuration field `harnessCommands` must map names to non-empty argument arrays"
        )
    for field, default in (("maxChildrenPerAgent", 5), ("maxAgentDepth", 6)):
        value = config.get(field, default)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
            raise BridgeError(f"configuration field `{field}` must be an integer from 1 to 100")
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


def workspace_label(workspace: str, catalog: str = "") -> str:
    """Compatibility helper; new callers should always supply the catalog."""
    return binding_workspace_label(catalog or "catalog", workspace)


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
        state_dir = config.get("stateDir") or os.environ.get("HERDR_PLUGIN_STATE_DIR")
        if not state_dir:
            xdg_state = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state"))
            state_dir = str(xdg_state / "st2-herdr")
        self.proposals = ProposalStore(Path(state_dir).resolve())
        self.harness_commands = config.get("harnessCommands") or {
            "codex": ["codex", "{prompt}"]
        }
        self.allowed_workspace_roots = config.get("allowedWorkspaceRoots") or [
            str(Path(self.catalog).parent)
        ]
        self.max_children = int(config.get("maxChildrenPerAgent", 5))
        self.max_depth = int(config.get("maxAgentDepth", 6))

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
        workspaces = sampled("herdr-workspaces", self.workspaces, [])
        presence_by_id = {row.get("identity"): row for row in roster}
        tasks_by_id: dict[str, list[dict[str, Any]]] = {}
        for task in tasks.get("tasks", []):
            tasks_by_id.setdefault(task.get("agent"), []).append(task)
        sessions_by_id = {row.get("name"): row for row in sessions}
        attachments: dict[str, dict[str, Any]] = {}
        for pane in panes:
            identity = (pane.get("tokens") or {}).get("st2_id")
            if not identity:
                match = PANE_MARKER.search(str(pane.get("label", "")))
                identity = match.group("identity") if match else None
            if identity:
                attachments.setdefault(identity, pane)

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
        bindings = build_bindings(graph, workspaces, panes)
        workspace_issues = [
            {**issue, "bindingId": binding["bindingId"]}
            for binding in bindings
            for issue in binding["issues"]
        ]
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
                "herdr": {
                    "schema": "herdr.session-projection.v1",
                    "panes": panes,
                    "workspaces": workspaces,
                },
            },
            "workspaceValid": not any(
                issue.get("severity") == "error" for issue in workspace_issues
            ),
            "workspaceIssues": workspace_issues,
            "workspaceBindings": bindings,
            "agents": agents,
        }

    def workspace_bindings(self) -> list[dict[str, Any]]:
        graph = self.graph()
        return build_bindings(graph, self.workspaces(), self.panes())

    def propose_agent(
        self,
        *,
        identity: str,
        supervisor: str,
        workspace: str,
        role: str,
        name: str,
        description: str,
        harness: str,
        boot_prompt: str,
    ) -> dict[str, Any]:
        graph = self.graph()
        agent = build_agent(
            graph,
            identity=identity,
            supervisor=supervisor,
            workspace=workspace,
            role=role,
            name=name,
            description=description,
            harness=harness,
            boot_prompt=boot_prompt,
            harness_commands=self.harness_commands,
            allowed_workspace_roots=self.allowed_workspace_roots,
            max_children=self.max_children,
            max_depth=self.max_depth,
        )
        return self.proposals.create(
            catalog=self.catalog,
            generation=graph.get("catalogGeneration"),
            agent=agent,
        )

    def publish_proposal(self, proposal_id: str) -> dict[str, Any]:
        proposal = self.proposals.load(proposal_id)
        if proposal.get("status") != "pending":
            raise ProposalError(
                f"proposal {proposal_id!r} is {proposal.get('status')!r}, not pending"
            )
        if str(Path(proposal.get("catalog", "")).resolve()) != self.catalog:
            raise ProposalError("proposal catalog does not match the configured ST2 catalog")
        graph = self.graph()
        if not graph.get("complete") or not graph.get("valid"):
            raise ProposalError("refusing publication from an incomplete or invalid ST2 graph")
        expected_generation = proposal.get("catalogGeneration")
        if expected_generation != graph.get("catalogGeneration"):
            raise ProposalError(
                "catalog generation changed after review; create a fresh proposal against the current graph"
            )
        bus_id = proposal["agent"]["busId"]
        if any(agent.get("identity") == bus_id for agent in graph.get("agents", [])):
            raise ProposalError(f"agent {bus_id!r} is already declared")
        bundle = proposal["bundle"]
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        try:
            digest = _json_output(
                [self.st2, "agent", "digest", "--bundle", bundle, "--json"]
            )
            if digest.get("schema") != "st2.agent-source-digest.v1" or not digest.get(
                "sha256"
            ):
                raise BridgeError("ST2 returned an invalid agent source-digest receipt")
            proposal["digest"] = digest
            proposal["approvedAt"] = now
            proposal["failure"] = None
            self.proposals.save(proposal)
            publication = _json_output(
                [
                    self.st2,
                    "agent",
                    "publish",
                    "--catalog",
                    self.catalog,
                    "--bundle",
                    bundle,
                    "--input-sha256",
                    digest["sha256"],
                    "--expect-absent",
                    "--json",
                ]
            )
            if publication.get("schema") != "st2.agent-publish.v2":
                raise BridgeError("ST2 returned an invalid agent publication receipt")
        except (BridgeError, OSError) as error:
            proposal["failure"] = {"at": now, "message": str(error)}
            self.proposals.save(proposal)
            raise
        proposal["status"] = "published"
        proposal["publishedAt"] = dt.datetime.now(dt.timezone.utc).isoformat()
        proposal["publication"] = publication
        proposal["failure"] = None
        self.proposals.save(proposal)
        return proposal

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
        binding: dict[str, Any],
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
            f"st2_workspace={binding['workspace']}",
            "--token",
            f"st2_binding={binding['bindingId']}",
            "--token",
            "st2_mode=managed",
            "--token",
            f"st2_state={binding['state']}",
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
        bindings = build_bindings(graph, workspaces, panes)
        bindings_by_path = {binding["workspace"]: binding for binding in bindings}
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
            cwd = workspace_path(declaration, self.catalog)
            binding = bindings_by_path[cwd]
            label = pane_label(identity, declaration.get("name") or session.get("displayName"))
            matches = [
                pane
                for pane in panes
                if (pane.get("tokens") or {}).get("st2_id") == identity
                or pane.get("label") == label
            ]
            if len(matches) > 1:
                result["warnings"].append(
                    f"multiple Herdr panes have marker {label!r}; reusing {matches[0]['pane_id']}"
                )
            pane = matches[0] if matches else None
            if pane is None:
                workspace_name = binding["label"]
                workspace_matches = [
                    workspace
                    for workspace in workspaces
                    if (workspace.get("tokens") or {}).get("st2_binding")
                    == binding["bindingId"]
                    or (
                        (workspace.get("tokens") or {}).get("st2_catalog") == self.catalog
                        and (workspace.get("tokens") or {}).get("st2_workspace") == cwd
                    )
                    or workspace.get("label")
                    in {workspace_name, legacy_workspace_label(cwd)}
                ]
                if workspace_matches:
                    binding["herdrWorkspaceId"] = workspace_matches[0]["workspace_id"]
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
                    binding["herdrWorkspaceId"] = created["result"]["workspace"][
                        "workspace_id"
                    ]
                pane = created["result"]["root_pane"]
                self._herdr("pane", "rename", pane["pane_id"], label)
                pane["label"] = label
                panes.append(pane)

            if binding["state"] == "dormant":
                binding["state"] = "linked"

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
                binding,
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
        "read": ["get_capabilities", "get_graph", "get_workspace_bindings", "watch_events"],
        "operate": ["attach_agent", "focus_agent", "read_agent", "prompt_agent"],
        "mutateCatalog": ["create_agent"],
        "proposalOperations": ["propose_agent", "review_kdl", "publish_agent"],
        "catalogReadOnly": False,
        "operatorApprovalRequired": True,
        "agentOriginatedMutations": [],
    }


def render_workspace_bindings(bindings: list[dict[str, Any]]) -> str:
    lines = ["ST2-managed Herdr workspace bindings", ""]
    if not bindings:
        lines.append("No ST2 workspace declarations were found.")
        return "\n".join(lines)
    for binding in bindings:
        workspace_id = binding.get("herdrWorkspaceId") or "not materialized"
        lines.append(
            f"- {binding['label']}  state={binding['state']}  herdr={workspace_id}"
        )
        lines.append(f"  {binding['workspace']}")
        lines.append(f"  agents: {', '.join(binding['declaredAgents'])}")
        for issue in binding.get("issues", []):
            lines.append(
                f"  {issue.get('severity', 'error')}: {issue.get('code')}: {issue.get('message')}"
            )
    return "\n".join(lines)


def _answer(prompt: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default is not None else ""
    value = input(f"{prompt}{suffix}: ").strip()
    return value or (default or "")


def new_agent_wizard(adapter: Adapter, active_workspace_id: str | None) -> None:
    graph = adapter.graph()
    bindings = build_bindings(graph, adapter.workspaces(), adapter.panes())
    if active_workspace_id:
        try:
            binding = binding_for_workspace(bindings, active_workspace_id)
        except KeyError as error:
            raise ProposalError(
                "the active Herdr workspace is not bound to ST2; switch to an ST2-managed workspace"
            ) from error
    else:
        available = [binding for binding in bindings if binding.get("herdrWorkspaceId")]
        if not available:
            raise ProposalError("no materialized ST2-managed Herdr workspace is available")
        print("ST2-managed Herdr workspaces:")
        for index, candidate in enumerate(available, start=1):
            print(
                f"  {index}. {candidate['label']} ({candidate['state']}) "
                f"{candidate['workspace']}"
            )
        selected = _answer("Workspace number", "1")
        try:
            binding = available[int(selected) - 1]
        except (ValueError, IndexError) as error:
            raise ProposalError("workspace selection is not valid") from error
    if binding["state"] == "mixed":
        raise ProposalError(
            "the selected ST2 workspace contains a foreign agent; resolve that diagnostic first"
        )
    if binding["state"] != "linked":
        raise ProposalError("the selected ST2 workspace is not linked in Herdr")

    declarations = {agent["identity"]: agent for agent in graph.get("agents", [])}
    supervisors = [
        identity
        for identity in binding["declaredAgents"]
        if declarations[identity].get("desiredState") == "running"
    ]
    if not supervisors:
        raise ProposalError("the selected workspace has no running declared supervisor")
    print(f"\nNew ST2 agent in {binding['label']}")
    print(f"Workspace: {binding['workspace']}")
    print("Supervisors:")
    for index, identity in enumerate(supervisors, start=1):
        declaration = declarations[identity]
        print(f"  {index}. {identity} ({declaration.get('name') or declaration.get('role') or '-'})")
    selected = _answer("Supervisor number", "1")
    try:
        supervisor = supervisors[int(selected) - 1]
    except (ValueError, IndexError) as error:
        raise ProposalError("supervisor selection is not valid") from error
    identity = _answer("Short identity (lowercase letters, digits, _ or -)")
    role = _answer("Role", "worker")
    name = _answer("Display name", identity)
    description = _answer("Description", f"ST2 agent {identity}")
    harnesses = sorted(adapter.harness_commands)
    print("Harnesses: " + ", ".join(harnesses))
    harness = _answer("Harness", harnesses[0])
    boot_prompt = _answer("Initial prompt", default_boot_prompt(name, role))
    proposal = adapter.propose_agent(
        identity=identity,
        supervisor=supervisor,
        workspace=binding["workspace"],
        role=role,
        name=name,
        description=description,
        harness=harness,
        boot_prompt=boot_prompt,
    )
    print("\nExact declaration to publish:\n")
    print(proposal["renderedKdl"])
    print(f"Proposal receipt: {proposal['proposalId']}")
    confirmation = input("Type PUBLISH to approve this exact declaration, or Enter to keep it pending: ")
    if confirmation != "PUBLISH":
        print("Proposal kept pending; the ST2 catalog was not changed.")
        return
    published = adapter.publish_proposal(proposal["proposalId"])
    receipt = published["publication"]
    print(
        f"Published {receipt.get('busId')} ({receipt.get('status')}); "
        "the resident ST2 service will reconcile its terminal session."
    )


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
    workspaces = subcommands.add_parser(
        "workspaces", help="show formal ST2-to-Herdr workspace bindings"
    )
    workspaces.add_argument("--json", action="store_true")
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
    propose = subcommands.add_parser(
        "propose-agent", help="create a durable, unapproved agent declaration proposal"
    )
    propose.add_argument("--identity", required=True)
    propose.add_argument("--supervisor", required=True)
    propose.add_argument("--workspace", required=True)
    propose.add_argument("--role", default="worker")
    propose.add_argument("--name", required=True)
    propose.add_argument("--description", required=True)
    propose.add_argument("--harness", required=True)
    propose.add_argument("--boot-prompt", required=True)
    publish = subcommands.add_parser(
        "publish-proposal", help="publish one reviewed proposal transactionally"
    )
    publish.add_argument("proposal_id")
    publish.add_argument(
        "--approve", action="store_true", help="confirm operator approval of the rendered KDL"
    )
    subcommands.add_parser("proposals", help="list durable agent proposals as JSON")
    wizard = subcommands.add_parser(
        "new-agent-wizard", help="run the interactive Herdr new-agent workflow"
    )
    wizard.add_argument("--workspace-id")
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
        elif arguments.command == "workspaces":
            bindings = adapter.workspace_bindings()
            print(
                json.dumps(bindings, indent=2)
                if arguments.json
                else render_workspace_bindings(bindings)
            )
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
        elif arguments.command == "propose-agent":
            print(
                json.dumps(
                    adapter.propose_agent(
                        identity=arguments.identity,
                        supervisor=arguments.supervisor,
                        workspace=arguments.workspace,
                        role=arguments.role,
                        name=arguments.name,
                        description=arguments.description,
                        harness=arguments.harness,
                        boot_prompt=arguments.boot_prompt,
                    ),
                    indent=2,
                )
            )
        elif arguments.command == "publish-proposal":
            if not arguments.approve:
                raise ProposalError("publication requires the explicit --approve flag")
            print(json.dumps(adapter.publish_proposal(arguments.proposal_id), indent=2))
        elif arguments.command == "proposals":
            print(json.dumps(adapter.proposals.list(), indent=2))
        elif arguments.command == "new-agent-wizard":
            workspace_id = (
                arguments.workspace_id
                or os.environ.get("ST2_HERDR_ACTIVE_WORKSPACE_ID")
                or os.environ.get("HERDR_WORKSPACE_ID")
            )
            new_agent_wizard(adapter, workspace_id)
        elif arguments.command == "watch":
            watch(adapter)
        return 0
    except (BridgeError, ProposalError, EOFError, KeyboardInterrupt) as error:
        if isinstance(error, (EOFError, KeyboardInterrupt)):
            return 130
        print(f"st2-herdr: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
