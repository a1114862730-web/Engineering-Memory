# EMH Local STDIO Connector Contract V1

## 1. Purpose

The Generic Local STDIO Connector is a transport-only adapter from a local
STDIO MCP client to the existing authenticated Streamable HTTP EMH Gateway.
It does not define EMH tools, interpret arbitrary tool arguments, authenticate Actors,
grant Project membership, submit Receipts outside the existing Gateway, or
write Canonical state.

```text
local MCP client -> STDIO connector -> authenticated loopback /mcp Gateway
```

The Gateway, Actor Registry, Actor-to-Project bindings, Receipt Gateway and
Canonical pipeline remain authoritative.

## 2. Fixed profile

A profile is stored below the standard per-user EMH configuration directory
and contains exactly:

```yaml
version: EMH_LOCAL_CONNECTOR_PROFILE_V1
profile_id: <bounded non-secret identifier>
expected_instance_id: <bounded EMH instance identifier>
expected_actor_id: <registered Actor identifier>
expected_project_id: project:<name>
```

Profiles contain no Bearer value, Authorization header, upstream URL,
credential target, provider key or model identity. The Credential Manager
target is deterministically derived by EMH from profile version, expected
instance identity and profile ID. A caller cannot provide a target, URL,
Actor or Project override to the connector process.

## 3. Owner commands

```text
emh local-connector profile provision \
  --profile-id <id> \
  --expected-instance-id <instance> \
  --expected-actor-id <actor> \
  --expected-project-id project:<name>

emh local-connector profile status --profile-id <id>

emh local-connector credential set \
  --profile-id <id> --credential-stdin

emh local-connector credential replace \
  --profile-id <id> --credential-stdin

emh local-connector credential delete --profile-id <id>

emh local-connector client-config render \
  --profile-id <id> [--interpreter <installed-python>]
```

Credential input is stdin-only. `set` refuses an existing entry; `replace`
requires an existing entry. Neither operation returns or logs credential
material.

Before `set` or `replace` persists a value, the connector reads the validated
EMH discovery locator, requires the exact expected instance, refuses redirects,
calls the existing `emh_actor_context`, verifies the expected enabled Actor and
verifies the expected Project binding. A failed validation persists nothing.

Profile creation and Actor Registry credential rotation are deliberately
separate operations. An incomplete combination is `INCOMPLETE_NOT_READY`; it
never falls back to another Actor or an older credential.

## 4. Credential boundary

The product uses a Windows Generic Credential protected for the current
Windows user. It does not claim isolation from malicious software that already
fully controls the same Windows user session.

Plaintext credential material is forbidden from repository files, client JSON,
command arguments, ordinary environment variables, stdout, stderr, logs,
Receipts and exception messages. The runtime holds the selected value only in
process memory for the connector lifetime.

## 5. Gateway binding

The endpoint comes only from the validated `EMH_DISCOVERY_LOCATOR_V1` locator
and must satisfy all of the following:

```yaml
scheme: http
host: 127.0.0.1
path: /mcp
redirects: forbidden
```

HTTP redirects are not followed, so Authorization material is never forwarded
to a redirect location. No connector command, JSON-RPC request or profile field
can override the endpoint.

## 6. MCP behavior

The STDIO client leg and upstream HTTP leg negotiate independently; their
protocol versions need not be equal. `tools/list` is obtained dynamically from
the Gateway, including pagination. No EMH tool is declared manually by the
connector.

`tools/call` is forwarded without connector-owned input-schema or general business
interpretation. The bounded Receipt delivery exception below only requests an
existing result; it never submits another write. A legal upstream `CallToolResult` is returned as the same typed
result, preserving `content`, `structuredContent`, `isError` and the semantic
body. The connector introduces no application-layer automatic retry.

If a call may have reached the Gateway but no determinate result is obtained,
the connector returns:

```json
{
  "result_state": "UNKNOWN",
  "automatic_retry": false,
  "reason_code": "UPSTREAM_RESULT_UNKNOWN"
}
```

Existing Receipt idempotency and exact readback are the recovery path. The
connector never guesses whether a tool is a read or a write.

### Receipt result confirmation

For the exact tool `emh_submit_engineering_receipt`, a full Receipt or Producer
input carrying a stable submission_key can be confirmed after a missing response.
The original write is dispatched once. Before querying, the connector requires
live `RECEIPT_PRODUCER` advertisement of `EMH_RECEIPT_RESULT_QUERY_V1`,
`read_only=true`, and `resubmit=false`. It must not send a status flag to an older
server, whose argument parser might ignore the flag and execute another write.

The query is the same tool with the unchanged `receipt` and `status_only=true`.
Its response is a versioned query envelope: `query_status=RESOLVED` contains
the actual application result body, while `PENDING` contains the observation.
A failed authentication or failed query without this envelope is not the
original write's outcome. The connector unwraps only a verified-version
`RESOLVED` envelope; it never translates a failed query into a rejected write.
The server authenticates every query and rechecks project membership. It uses a
separate read worker so a long write does not block observation. It does not
compile a Receipt, acquire write ownership, initialize an operation ledger,
approve a Candidate, submit, or retry the original write. Other tools and unkeyed
legacy Producer inputs do not gain an automatic replay path.

The live server retains at most 128 replies of at most 32KiB each for 600 seconds.
Entries bind authenticated Actor, Project, stable operation identity and full
caller-input fingerprint. Active writes are not expired or taken over. Retention
is a delivery aid containing the actual result of the original call, including
rejections; it is not durable commit authority. A missing, oversized or expired
reply requires read-only proof from the existing Receipt/Candidate/ingestion
report/verified Journal checkpoint chain. A saved operational response alone is
not proof after server restart. Recovery of a committed result is labeled
`COMMITTED_RESULT_CONFIRMED`, with `idempotent_replay=false`.

After a dispatched uncertainty, confirmation has a 60-second total budget and
0.5-second intervals between completed queries. This is separate from the
existing 30-second transport deadline. Cancellation propagates. The first actual
terminal application result is returned without rewriting success, rejection, review or
other application semantics. `PROCESSING` and `CONFIRMING` are observations, not
successful commits. If the budget expires, the returned diagnostic retains the
last observed state and a digest of the original input; the caller retains the
original Receipt/key for later read-only confirmation. No raw input or arbitrary
caller key is echoed into transport diagnostics. No record found, a dropped
query reply, or a cache miss is never
reported as proof that the original write was not received.

`NOT_SENT` is reserved for failure before the requested tool call begins.
Errors while leaving the HTTP or MCP session do not prove that a dispatched
call had no effect. If a typed upstream result was already received, that
exact result is preserved even if session cleanup subsequently fails. This
applies equally to successful results and upstream rejections.

After dispatch, an absent result is `UNKNOWN / UPSTREAM_RESULT_UNKNOWN`;
an invalid result is `UNKNOWN / UPSTREAM_PROTOCOL_INVALID`. Neither permits
automatic retry. Cancellation continues to propagate to the caller rather
than being converted into a false no-send claim. Existing request identity,
Receipt idempotency and exact readback remain the recovery mechanism.

## 7. Process and launcher

The `STDIO_CONNECTOR` distribution carrier resolves to the sibling
`pythonw.exe`, not `python.exe`. The selected Windows launcher preserves stdin
and stdout pipes without allocating a visible console for both console and
GUI-like parents. EOF, cancellation and upstream failure close the connector
and its HTTP resources; the connector creates no child worker process.

## 8. Closed failure codes

Setup/runtime failures use bounded, secret-free reason codes including:

```text
PROFILE_ID_INVALID
PROFILE_NOT_FOUND
PROFILE_INVALID
PROFILE_CONFLICT
CREDENTIAL_UNAVAILABLE
CREDENTIAL_ALREADY_EXISTS
CREDENTIAL_VALUE_INVALID
EMH_LOCATOR_NOT_AVAILABLE
EMH_LOCATOR_INVALID
GATEWAY_TARGET_INVALID
INSTANCE_MISMATCH
ACTOR_CREDENTIAL_INVALID
ACTOR_DISABLED
PROFILE_ACTOR_MISMATCH
PROJECT_ACCESS_DENIED
UPSTREAM_UNAVAILABLE
UPSTREAM_RESULT_UNKNOWN
UPSTREAM_PROTOCOL_INVALID
```

The connector does not add an MCP tool, a Canonical writer, an authentication
authority, a Project membership source, a tunnel carrier or a brand-specific
authorization path.

## Version switching and Host-owned connection lifecycle

Selected artifact identity, running service generation, Host launch
configuration and the connector process serving the current call are separate
bindings. The installation/controller owns the first two through its existing
qualified operations. EMH client-config render provides public command/argv for
the selected private carrier; it does not apply another application's settings
or reconnect an already-running Host connector.

The Host adapter owns applying its launch configuration and its supported
connection lifecycle. Use only an actually available Host action, such as its
documented disconnect/reconnect or disable/enable. An absent Restart control is
not an automatic refresh facility. Fresh chat, saved configuration, successful
tools/list or enabled Actor/read identity alone does not prove a new carrier
process or production write admission. No Gateway restart, process kill,
credential rotation, Actor switch or alternate transport is implied.

For a version switch, preserve the same instance/profile/Actor and credential
binding. Bind the selected target and public configuration difference; then
prove the actual new caller's executable/module/generation by available
attestation or equivalent bounded process evidence. A missed observation is
NOT_PROVEN. Runtime and ingress guards remain authoritative for each write.
A genuine accepted request and its Receipt/Candidate/Canonical/checkpoint
readback prove that request's effect, not all clients or indefinite health.

Initial onboarding separately establishes its profile and Owner credential
binding. Neither onboarding nor version switching adds an authority, registry,
writer, background refresh service or per-record human approval. Actual
configuration/lifecycle changes still require their applicable effect scope.

A lost response keeps the original input/key and follows the existing Receipt
result-confirmation contract above. Refreshing a connection does not prove the
old request had no effect and never supplies permission to replay UNKNOWN.
