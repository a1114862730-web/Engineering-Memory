# EMH Distribution Root Contract V1

## Status and scope

This contract defines the Windows x64 Phase 2 foundation boundary between the
existing Python core and a future distribution layer. It does not select a
production packaging route, install Python, migrate user data, modify a third
party client, or define an installer lifecycle.

## Root identities

| Root | Environment identity | Responsibility | Write policy |
| --- | --- | --- | --- |
| Install Root | `EMH_INSTALL_ROOT` | Distribution carrier, private interpreter, application code | Immutable after construction |
| Resource Root | `EMH_RESOURCE_ROOT` | Frozen schemas and packaged static resources | Read-only at runtime |
| Data Root | `EMH_DATA_ROOT` | Canonical and other persistent product data | Product writes only when an authorized operation requires them |
| Runtime Root | `EMH_RUNTIME_ROOT` | PID, logs, backoff and ephemeral runtime state | Runtime-only writes |
| Config Root | `EMH_CONFIG_ROOT` | Product-owned configuration | Configuration workflow only |

The roots are resolved as absolute paths. They may be physically separate and
may contain spaces. Resolution never creates a directory.

## Source-development compatibility

If the new root variables are absent, existing source behavior remains:

- Install, Resource and Data default to the checkout root.
- Canonical defaults to `<checkout>/canonical-main`.
- Runtime defaults to `<checkout>/console/run`.
- Read Model defaults to `<checkout>/readmodel/generated-v0.1`.

In `SOURCE_DEVELOPMENT`, existing narrow overrides (`EMH_CANONICAL_ROOT`,
`EMH_RUN_DIR`, `EMH_READMODEL_DIR` and `EMH_DISCOVERY_LOCATOR`) retain
precedence for compatibility with isolated tests and current deployment
wrappers. Source carrier specs set an explicit child-process `PYTHONPATH`
containing `<install_root>/console` and `<install_root>` and do not use isolated
mode, so all four carriers are independent of the caller's working directory
without changing global environment state.

## Release-candidate behavior

A release candidate supplies all five roots explicitly. Frozen Canonical
schemas resolve from `<resource_root>/schema/v0.1`; Console static resources
resolve from `<resource_root>/console/ui/dist`; Canonical and Read Model paths
derive from Data Root; PID/log state derives from Runtime Root.

Release carrier specs normalize inherited narrow overrides in the child
environment: `EMH_CANONICAL_ROOT` becomes `<data_root>/canonical-main`,
`EMH_READMODEL_DIR` becomes `<data_root>/readmodel/generated-v0.1`, and
`EMH_RUN_DIR` becomes `<runtime_root>`. Parent-process legacy values therefore
cannot redirect those Release-owned locations. This normalization is
Release-only and does not remove Source Development compatibility.

The discovery locator is a separate standard per-user authority, not a sixth
Distribution Root and not necessarily a child of any of the five roots. Its
authoritative location is selected by the existing user-configuration order:
`XDG_CONFIG_HOME`, then `LOCALAPPDATA`, then `APPDATA`, with
`<home>/.config/emh/locator.json` as the fallback. Release carrier specs set
`EMH_DISCOVERY_LOCATOR` to that derived standard path, so an arbitrary inherited
`EMH_DISCOVERY_LOCATOR` cannot redirect either locator publication or discovery
readback. `SOURCE_DEVELOPMENT` continues to honor an explicit locator override.

The distribution entrypoint is represented by an executable identity, not a
shell command. A carrier specification contains:

```yaml
executable_ref: <absolute private interpreter>
shell: false
argv: [<structured arguments>]
environment:
  EMH_INSTALL_ROOT: ...
  EMH_RESOURCE_ROOT: ...
  EMH_DATA_ROOT: ...
  EMH_RUNTIME_ROOT: ...
  EMH_CONFIG_ROOT: ...
```

Release-mode carrier resolution uses Python isolated mode, rejects an
interpreter outside Install Root and never searches global `PATH`. The bounded
carrier set is:

- `CONSOLE`: module `console_runtime.server`;
- `GATEWAY`: module `console_runtime.mcp_server`;
- `WATCHDOG`: script `console/console_runtime/resident.py`;
- `DISCOVERY`: CLI entry `console/emh.py`.

## Non-migration and authority boundaries

This contract does not move Canonical, Candidate, Relation or Goal state. It
does not read or copy credentials. It does not authorize writes, Candidate
approval, Canonical promotion, resident activation, service registration,
Tunnel/OAuth changes, merge or push.
