"""Durable, reviewed ST2 agent-creation proposals."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any


PROPOSAL_SCHEMA = "st2-herdr.agent-proposal.v1"
IDENTITY = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
ROLE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


class ProposalError(ValueError):
    pass


def _bounded_line(field: str, value: str, maximum: int, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ProposalError(f"{field} must be a string")
    if (not allow_empty and not value) or value != value.strip():
        raise ProposalError(f"{field} must be non-empty with no surrounding whitespace")
    if len(value) > maximum:
        raise ProposalError(f"{field} exceeds {maximum} characters")
    if any(character in "\r\n" or ord(character) < 32 for character in value):
        raise ProposalError(f"{field} must be a single line without control characters")
    return value


def _kdl_string(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_agent_kdl(agent: dict[str, Any]) -> str:
    lines = [
        "// Proposed by st2-herdr; publish only through the reviewed proposal receipt.",
        f"agent {_kdl_string(agent['identity'])} {{",
        f"  host {_kdl_string(agent['host'])}",
        f"  workspace {_kdl_string(agent['workspace'])}",
        f"  supervisor {_kdl_string(agent['supervisor'])}",
        f"  role {_kdl_string(agent['role'])}",
        f"  name {_kdl_string(agent['name'])}",
        f"  description {_kdl_string(agent['description'])}",
        "",
        "  argv " + " ".join(_kdl_string(argument) for argument in agent["argv"]),
        "  ding",
        "}",
        "",
    ]
    return "\n".join(lines)


def _workspace_allowed(workspace: Path, roots: list[str]) -> bool:
    for raw_root in roots:
        root = Path(raw_root).resolve(strict=False)
        try:
            workspace.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def build_agent(
    graph: dict[str, Any],
    *,
    identity: str,
    supervisor: str,
    workspace: str,
    role: str,
    name: str,
    description: str,
    harness: str,
    boot_prompt: str,
    harness_commands: dict[str, list[str]],
    allowed_workspace_roots: list[str],
    max_children: int,
    max_depth: int,
) -> dict[str, Any]:
    if not graph.get("complete") or not graph.get("valid"):
        raise ProposalError("agent creation requires a complete, valid ST2 graph")
    identity = _bounded_line("identity", identity, 64)
    if not IDENTITY.fullmatch(identity):
        raise ProposalError("identity must match [a-z][a-z0-9_-]{0,63}")
    role = _bounded_line("role", role, 64)
    if not ROLE.fullmatch(role):
        raise ProposalError("role must match [a-z][a-z0-9_-]{0,63}")
    name = _bounded_line("name", name, 160)
    description = _bounded_line("description", description, 1_000)
    boot_prompt = _bounded_line("boot prompt", boot_prompt, 8_000)
    declarations = {agent["identity"]: agent for agent in graph.get("agents", [])}
    if supervisor not in declarations:
        raise ProposalError(f"supervisor {supervisor!r} is not an exact declared ST2 identity")
    parent = declarations[supervisor]
    if parent.get("desiredState") != "running":
        raise ProposalError(f"supervisor {supervisor!r} is not declared running")
    host = parent["resolvedHost"]
    bus_id = f"{host}.{identity}"
    if bus_id in declarations:
        raise ProposalError(f"agent {bus_id!r} is already declared")
    children = [
        declaration
        for declaration in declarations.values()
        if declaration.get("supervisor", {}).get("resolved") == supervisor
    ]
    if len(children) >= max_children:
        raise ProposalError(
            f"supervisor {supervisor!r} already has the configured maximum of {max_children} children"
        )
    depth = 1
    current = parent
    visited = {supervisor}
    while current.get("supervisor", {}).get("resolved"):
        parent_id = current["supervisor"]["resolved"]
        if parent_id in visited:
            raise ProposalError("cannot establish proposal depth because the graph contains a cycle")
        visited.add(parent_id)
        depth += 1
        current = declarations[parent_id]
    proposed_depth = depth + 1
    if proposed_depth > max_depth:
        raise ProposalError(
            f"proposed agent depth {proposed_depth} exceeds configured maximum {max_depth}"
        )
    workspace_path = Path(workspace)
    if not workspace_path.is_absolute():
        raise ProposalError("workspace must be an absolute path")
    if not workspace_path.is_dir():
        raise ProposalError(f"workspace does not exist as a directory: {workspace}")
    workspace_path = workspace_path.resolve()
    if not _workspace_allowed(workspace_path, allowed_workspace_roots):
        raise ProposalError(
            f"workspace {workspace_path} is outside configured allowed workspace roots"
        )
    template = harness_commands.get(harness)
    if not template or not isinstance(template, list) or not all(
        isinstance(argument, str) and argument for argument in template
    ):
        raise ProposalError(f"harness {harness!r} is not allowed or has no command template")
    argv = [argument.replace("{prompt}", boot_prompt) for argument in template]
    return {
        "identity": identity,
        "busId": bus_id,
        "host": host,
        "supervisor": supervisor,
        "workspace": str(workspace_path),
        "workspaceStrategy": (
            "shared"
            if str(workspace_path)
            == (parent.get("canonicalWorkspace") or parent.get("effectiveWorkspace"))
            else "explicit"
        ),
        "role": role,
        "name": name,
        "description": description,
        "harness": harness,
        "bootPrompt": boot_prompt,
        "argv": argv,
        "depth": proposed_depth,
    }


class ProposalStore:
    def __init__(self, state_dir: Path):
        self.root = state_dir / "proposals"

    def _directory(self, proposal_id: str) -> Path:
        if not re.fullmatch(r"p_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{10}", proposal_id):
            raise ProposalError("invalid proposal id")
        return self.root / proposal_id

    def create(
        self, *, catalog: str, generation: int | None, agent: dict[str, Any]
    ) -> dict[str, Any]:
        created = dt.datetime.now(dt.timezone.utc)
        material = json.dumps(
            {"catalog": catalog, "generation": generation, "agent": agent}, sort_keys=True
        )
        suffix = hashlib.sha256(f"{material}\0{time.time_ns()}".encode()).hexdigest()[:10]
        proposal_id = f"p_{created.strftime('%Y%m%dT%H%M%SZ')}_{suffix}"
        directory = self._directory(proposal_id)
        bundle = directory / "bundle"
        bundle.mkdir(parents=True, mode=0o700)
        kdl = render_agent_kdl(agent)
        spec = bundle / "agent.kdl"
        spec.write_text(kdl)
        os.chmod(spec, 0o600)
        proposal = {
            "schema": PROPOSAL_SCHEMA,
            "proposalId": proposal_id,
            "status": "pending",
            "requestedBy": "operator",
            "createdAt": created.isoformat(),
            "catalog": catalog,
            "catalogGeneration": generation,
            "agent": agent,
            "renderedKdl": kdl,
            "bundle": str(bundle),
            "digest": None,
            "publication": None,
            "failure": None,
        }
        self.save(proposal)
        return proposal

    def save(self, proposal: dict[str, Any]) -> None:
        directory = self._directory(proposal["proposalId"])
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(
            mode="w", dir=directory, prefix="proposal.", delete=False
        ) as temporary:
            json.dump(proposal, temporary, indent=2, sort_keys=True)
            temporary.write("\n")
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, directory / "proposal.json")

    def load(self, proposal_id: str) -> dict[str, Any]:
        path = self._directory(proposal_id) / "proposal.json"
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError as error:
            raise ProposalError(f"proposal {proposal_id!r} does not exist") from error
        if value.get("schema") != PROPOSAL_SCHEMA or value.get("proposalId") != proposal_id:
            raise ProposalError(f"proposal {proposal_id!r} has an invalid durable envelope")
        return value

    def list(self) -> list[dict[str, Any]]:
        if not self.root.is_dir():
            return []
        proposals = []
        for path in sorted(self.root.glob("p_*/proposal.json"), reverse=True):
            try:
                proposal = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            if proposal.get("schema") == PROPOSAL_SCHEMA:
                proposals.append(proposal)
        return proposals
