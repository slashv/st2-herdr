# st2-herdr

`st2-herdr` is a read-only host adapter and Herdr plugin for ST2 fleets. ST2 remains authoritative
for declarations, desired state, terminal sessions, and reconciliation. Herdr supplies the operating
surface: workspace-grouped live attachments plus a popup view of the complete declared hierarchy.

The initial release deliberately has no catalog mutation capability.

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
  "herdrBin": "/absolute/path/to/herdr"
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

## Operate

Open the graph through the Herdr plugin action, or from a shell:

```sh
herdr plugin action invoke graph --plugin compoundingtech.st2-herdr
st2-herdr --config "$config_dir/config.json" graph
st2-herdr --config "$config_dir/config.json" get-graph
st2-herdr capabilities
st2-herdr --config "$config_dir/config.json" focus <host.agent>
st2-herdr --config "$config_dir/config.json" read <host.agent>
st2-herdr --config "$config_dir/config.json" prompt <host.agent> "Please report status."
```

The graph keeps four observations separate: declared desired state, task runtime evidence, ST2
presence, and Herdr attachment. Live ST2 PTYs are attached with `pty attach --no-restart`; closing a
Herdr pane therefore does not stop the ST2-owned session.

## Development and sharing

```sh
nix flake check
nix build
herdr plugin link "$(pwd)" --enabled
```

This repository is intentionally independent from ST2. Publish the ST2 graph change first (or point
users at a compatible ST2 fork), then publish this repository with the GitHub topic `herdr-plugin`.
Herdr can install it as `herdr plugin install owner/st2-herdr --yes`; its manifest build step runs
`nix build .#default`, and plugin launchers use the resulting package when no profile-installed
`st2-herdr` is present.
