# st2-herdr

`st2-herdr` is a host adapter and Herdr plugin for ST2 fleets. ST2 remains authoritative for
declarations, desired state, terminal sessions, and reconciliation. Herdr supplies the operating
surface: workspace-grouped live attachments, a popup view of the complete declared hierarchy, and
an operator-approved new-agent workflow.

Agent creation is proposal based. The bridge stores the exact KDL first, and only publishes it with
ST2's digest-bound, create-only transaction after explicit operator approval. Managed agents do not
receive this mutation capability.

## Requirements

- A version of ST2 that provides `st2 graph --json` (`st2.agent-graph.v1`).
- `pty`, available to attach to ST2's durable terminal sessions.
- Herdr 0.8.0 or newer.
- Nix with flakes enabled.

## Install and configure

```sh
nix profile add .#default
herdr plugin link . --enabled

config_dir="$(herdr plugin config-dir compoundingtech.st2-herdr)"
mkdir -p "$config_dir"
$EDITOR "$config_dir/config.json"
```

Use an explicit catalog rather than relying on an agent's ambient environment:

```json
{
  "catalog": "/absolute/path/to/catalog",
  "host": "optional-host-override",
  "pollInterval": 5,
  "st2Bin": "/absolute/path/to/st2",
  "herdrBin": "/absolute/path/to/herdr",
  "stateDir": "/absolute/path/to/plugin-state",
  "allowedWorkspaceRoots": ["/absolute/path/to/workspaces"],
  "harnessCommands": {
    "codex": ["codex", "{prompt}"]
  },
  "maxChildrenPerAgent": 5,
  "maxAgentDepth": 6
}
```

The binary fields are optional in an interactive shell, but recommended for a user service whose
`PATH` is intentionally small.

Run one reconciliation or start the resident adapter:

```sh
st2-herdr --config "$config_dir/config.json" sync
st2-herdr --config "$config_dir/config.json" watch
```

The plugin startup hook performs one reconciliation after a Herdr server restore. Continuous
operation belongs in the adapter process, not that one-shot hook. A sample user unit is included at
`systemd/st2-herdr.service`; a NixOS/Home Manager module is a sensible follow-up once deployment
conventions settle.

Reconciliation takes a host-local lock scoped by canonical catalog and host. The resident loop,
plugin startup hook, and manual sync action can therefore overlap without racing to create duplicate
workspaces or panes.

## Workspace contract

A Herdr workspace is a UI container; an ST2 workspace is the effective filesystem path used to
launch an Agent Spec. The bridge binds them with the tuple `(canonical catalog, canonical
workspace)` and publishes its stable binding ID as Herdr workspace metadata. Labels are only for
display and may be renamed.

Ordinary and ST2-managed Herdr workspaces can coexist. A workspace becomes ST2-managed only when
the bridge materializes or recognizes that binding. Shell panes may coexist there, but any pane
Herdr recognizes as an agent must carry a declared ST2 identity. A foreign agent marks the binding
`mixed`; the new-agent workflow then fails closed until the diagnostic is resolved.

The declared supervisor tree is independent of this mapping: several parent/child agents may share
one filesystem workspace, and a child may instead use another explicitly approved workspace.

## Operate

Open the graph through the Herdr plugin action, or from a shell:

```sh
herdr plugin action invoke graph --plugin compoundingtech.st2-herdr
herdr plugin action invoke new-agent --plugin compoundingtech.st2-herdr
st2-herdr --config "$config_dir/config.json" graph
st2-herdr --config "$config_dir/config.json" workspaces
st2-herdr --config "$config_dir/config.json" get-graph
st2-herdr capabilities
st2-herdr --config "$config_dir/config.json" focus <host.agent>
st2-herdr --config "$config_dir/config.json" read <host.agent>
st2-herdr --config "$config_dir/config.json" prompt <host.agent> "Please report status."
```

The graph keeps four observations separate: declared desired state, task runtime evidence, ST2
presence, and Herdr attachment. Live ST2 PTYs are attached with `pty attach --no-restart`; closing a
Herdr pane therefore does not stop the ST2-owned session.

Inside Herdr, the suggested bindings are `prefix+alt+g` for the declaration graph and
`prefix+alt+n` for the new-agent wizard. The wizard operates only in the active ST2-managed
workspace. It asks for the declared parent, identity, role, display metadata, allowed harness, and
boot prompt; shows the exact KDL; and requires typing `PUBLISH` before changing the catalog.
Published agents include ST2's compact `ding` companion task so durable inbox messages notify an
idle agent terminal. The wizard's default boot prompt tells agents to archive each message after
fully handling it and replying when appropriate; reading alone intentionally does not acknowledge it.

The same reviewed flow is available non-interactively:

```sh
st2-herdr --config "$config_dir/config.json" propose-agent \
  --identity researcher \
  --supervisor host.root \
  --workspace /absolute/workspace \
  --role worker \
  --name "Research worker" \
  --description "Investigates one bounded question." \
  --harness codex \
  --boot-prompt "Wait for an explicit operator task."

st2-herdr --config "$config_dir/config.json" proposals
st2-herdr --config "$config_dir/config.json" publish-proposal <proposal-id> --approve
```

Publication is not a claim that the agent is live. A resident `st2 up` service must reconcile the
new declaration; the bridge attaches the ST2-owned PTY after it appears.

## Development and sharing

```sh
nix flake check
nix build
herdr plugin link "$(pwd)" --enabled
```

This repository is intentionally independent from ST2. Install a compatible ST2 build first, then
install this plugin directly from GitHub:

```sh
herdr plugin install slashv/st2-herdr --yes
```

The repository does not need to be listed in the Herdr marketplace for direct installation. Its
manifest build step runs `nix build .#default`, and plugin launchers use the resulting package when
no profile-installed `st2-herdr` is present.
