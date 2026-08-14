"""Formal ST2 catalog/workspace bindings projected into Herdr workspaces."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any


BINDING_SCHEMA = "st2-herdr.workspace-binding.v1"


def workspace_path(declaration: dict[str, Any], catalog: str) -> str:
    """Return ST2's canonical workspace when available, with a legacy-safe fallback."""
    value = declaration.get("canonicalWorkspace") or declaration.get("effectiveWorkspace")
    if not value:
        authored = declaration.get("workspace")
        source = Path(declaration.get("sourcePath") or catalog)
        value = source.parent / authored if authored else source.parent
    path = Path(value)
    if not path.is_absolute():
        path = Path(catalog) / path
    return str(path.resolve(strict=False))


def binding_id(catalog: str, workspace: str) -> str:
    canonical_catalog = str(Path(catalog).resolve(strict=False))
    canonical_workspace = str(Path(workspace).resolve(strict=False))
    digest = hashlib.sha256(
        f"{canonical_catalog}\0{canonical_workspace}".encode("utf-8")
    ).hexdigest()[:20]
    return f"st2w_{digest}"


def workspace_label(catalog: str, workspace: str) -> str:
    canonical = str(Path(workspace).resolve(strict=False))
    basename = Path(canonical).name or "root"
    suffix = binding_id(catalog, canonical).removeprefix("st2w_")[:6]
    return f"st2 · {basename} [{suffix}]"


def legacy_workspace_label(workspace: str) -> str:
    canonical = str(Path(workspace).resolve(strict=False))
    basename = Path(canonical).name or "root"
    suffix = hashlib.sha256(canonical.encode()).hexdigest()[:6]
    return f"st2 · {basename} [{suffix}]"


def _workspace_matches(
    workspace: dict[str, Any], catalog: str, path: str, identifier: str
) -> bool:
    tokens = workspace.get("tokens") or {}
    if tokens.get("st2_binding") == identifier:
        return True
    return tokens.get("st2_catalog") == catalog and tokens.get("st2_workspace") == path


def build_bindings(
    graph: dict[str, Any],
    herdr_workspaces: list[dict[str, Any]],
    panes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    catalog = str(Path(graph["catalog"]).resolve(strict=False))
    agents_by_workspace: dict[str, list[str]] = {}
    for declaration in graph.get("agents", []):
        path = workspace_path(declaration, catalog)
        agents_by_workspace.setdefault(path, []).append(declaration["identity"])

    bindings = []
    for path, identities in sorted(agents_by_workspace.items()):
        identifier = binding_id(catalog, path)
        matches = [
            workspace
            for workspace in herdr_workspaces
            if _workspace_matches(workspace, catalog, path, identifier)
        ]
        if not matches:
            accepted_labels = {workspace_label(catalog, path), legacy_workspace_label(path)}
            matches = [
                workspace
                for workspace in herdr_workspaces
                if workspace.get("label") in accepted_labels
            ]
        issues: list[dict[str, Any]] = []
        if len(matches) > 1:
            issues.append(
                {
                    "severity": "error",
                    "code": "duplicate-herdr-workspace-binding",
                    "message": f"multiple Herdr workspaces claim binding {identifier}",
                    "workspaceIds": [workspace["workspace_id"] for workspace in matches],
                }
            )
        selected = matches[0] if matches else None
        foreign_panes = []
        if selected:
            declared = set(identities)
            for pane in panes:
                if pane.get("workspace_id") != selected.get("workspace_id") or not pane.get("agent"):
                    continue
                tokens = pane.get("tokens") or {}
                identity = tokens.get("st2_id")
                if identity not in declared:
                    foreign_panes.append(pane["pane_id"])
            if foreign_panes:
                issues.append(
                    {
                        "severity": "warn",
                        "code": "foreign-agent-in-st2-workspace",
                        "message": "Herdr detected a non-ST2 agent in an ST2-managed workspace",
                        "paneIds": foreign_panes,
                    }
                )
        state = "dormant" if selected is None else "mixed" if foreign_panes else "linked"
        bindings.append(
            {
                "schema": BINDING_SCHEMA,
                "bindingId": identifier,
                "mode": "st2-managed",
                "catalog": catalog,
                "workspace": path,
                "label": workspace_label(catalog, path),
                "state": state,
                "herdrWorkspaceId": selected.get("workspace_id") if selected else None,
                "declaredAgents": sorted(identities),
                "issues": issues,
            }
        )
    return bindings


def binding_for_workspace(bindings: list[dict[str, Any]], workspace_id: str) -> dict[str, Any]:
    matches = [binding for binding in bindings if binding.get("herdrWorkspaceId") == workspace_id]
    if not matches:
        raise KeyError(workspace_id)
    if len(matches) != 1:
        raise ValueError(f"workspace {workspace_id} has multiple ST2 bindings")
    return matches[0]
