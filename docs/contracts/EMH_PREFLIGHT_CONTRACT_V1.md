# EMH Preflight Contract V1

## Purpose

Preflight is an independent, deterministic inspection of an explicit
distribution target. It is not composed from current Health or Bootstrap and
does not imply Core lifecycle state. Its machine schema is
`schemas/EMH_PREFLIGHT_CONTRACT_V1.schema.json`. A Release resource candidate
must package that file at
`<resource_root>/schemas/EMH_PREFLIGHT_CONTRACT_V1.schema.json`; validation
must not fall back to the source checkout.

## Closed status model

Only these top-level outcomes are valid:

- `SATISFIED`: all evaluated requirements are satisfied;
- `DEGRADED`: one or more non-blocking requirements are unavailable;
- `BLOCKED`: a requirement that blocks the selected target is unsatisfied;
- `ERROR`: a blocking verification could not be evaluated safely.

`READY` is intentionally absent. Readiness belongs to a later lifecycle.

## Explicit target

The target consists of distribution mode (`SOURCE_DEVELOPMENT` or `RELEASE`),
one bounded deployment profile (`CORE_ONLY`, `LOCAL_CONSOLE`, `GATEWAY_ONLY`
or `REMOTE_TUNNEL`), and an explicit list of requested integrations.

Each requirement has `id`, `owner`, `status`, `blocks`, target-derived
`blocking`, and `verification`. Owners are restricted to `EMH`,
`HOST_ENVIRONMENT`, `USER`, `USER_AI` and `EXTERNAL_PLATFORM`.

## Side-effect prohibition

Preflight must not create Data, Runtime or Config roots; initialize Candidate,
Relation or Goal stores; obtain WriterLock; create PID/lock metadata; create or
modify SQLite/WAL/SHM; write token/configuration; or invoke remediation.

An existing SQLite projection is inspected with SQLite URI `mode=ro` and
`immutable=1`, followed by `PRAGMA query_only=ON`. A missing projection is a
reported unavailable field, not an instruction to create it. Credential
contents are never accepted or emitted.

## Determinism

For the same filesystem state, root contract and target, the decision-bearing
output is byte-stable after canonical JSON serialization. `evaluation_id` is a
SHA-256-derived identity over that output. No wall-clock field participates in
the decision.

## GatewayOnly boundary

The current combined legacy installer checks the existing Tunnel
`RuntimeKeyFile` before its `GatewayOnly` branch. Preflight reports this as
`LEGACY_GATEWAY_ONLY_TUNNEL_KEY_COUPLING`, owned by `EXTERNAL_PLATFORM` and
blocking only the `GATEWAY_ONLY` deployment profile. It does not classify this
as a Canonical Core failure and does not inspect the key content. The legacy
installer is unchanged by this package.

## Recipe boundary

This foundation produces verification facts only. Candidate recipes may remain
at three and verified remediation recipe count remains zero. No remediation
command, shell authority or product configuration mutation is added.
