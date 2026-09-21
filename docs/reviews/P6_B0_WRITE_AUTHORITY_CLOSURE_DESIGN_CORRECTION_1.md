# P6-B0 CONTROL-RECORD WRITE-AUTHORITY CLOSURE — DESIGN CORRECTION #1

```yaml
task: TASK-EMH-P6-B0-WRITE-AUTHORITY-CLOSURE-DESIGN-CORRECTION-1
goal: GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1
type: DESIGN_CORRECTION
mode: READ_ONLY
supersedes: the design snapshot delivered with P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_READY
             (that snapshot predates the select() reproduction and is STALE)
BASELINE: {commit: 6c901edb382d00139e453f751f27c2731787858a, tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd}
authority: >
  本文件是冻结的设计权威，供后续施工包与 reviewer 使用。不是 Canonical，不授予写权限，
  不授权 C2A/C2B 施工，也不解除 production fuse。
```

## 0. Why this correction exists

Three decisive reasons, all accepted:

1. **C2A/C2B as previously split was self-contradictory.** Making `intent` a required keyword on
   `save()` breaks all 31 `save` + 1 `save_binding` call sites at once, so "land C2A alone and pass,
   then annotate in C2B" was not achievable. Measured: 32 call sites.
2. **Runtime closure did not reach the lowest persistence layer.** A future direct
   `atomic_record(...RECORD...)` bypasses `save()` entirely; AST is only a change detector and was
   measured to miss `getattr(..., "__call__")`.
3. **The design snapshot was stale**: it still said `SELECT_ATTACK: NOT_YET_CONSTRUCTED` after the
   destructive reproduction had completed.

---

## 1. SELECT_ATTACK — reproduced destructive (supersedes the stale snapshot)

```yaml
SELECT_ATTACK:
  status: REPRODUCED_DESTRUCTIVE
  pre_state: pristine_V3
  result: "RETURNED {'status': 'PENDING_TRANSFER', 'operation_id': 'd1b159a2...'}"
  authoritative_record_changed: true
  pending_created: true
  subsequent_read: V3_GENERATION_AUTHORITY_NOT_ENABLED      # BRICKED
  select_version_gate: 'if existing and existing["version"] == VERSION_V2:'   # pristine V3 passes
  stale_conclusion_deleted: "SELECT_ATTACK: NOT_YET_CONSTRUCTED"
```

### 1.1 Method disclosure (required by the card)

To reach the version-relevant decision, the synthetic probe **neutralised two incidental
observation guards** through the product's own seams:

- `Installation.read` returns a *fresh* dict each call, so `self.read() != before_record` is
  incidental-false in a synthetic world;
- `Installation.observe` returned `None` from the stub scheduler, so
  `self.observe(current) != before_observed` was incidental-false.

Both comparisons are about **observation stability**, not control version, and in production their
compared values are equal. **No version gate was patched.** The finding is therefore: `select()`'s
only version test is `== VERSION_V2`, a pristine V3 passes it, and every subsequent gate is
version-agnostic, so the write is reached.

Three confirmed instances of one defect class, all verified ungated in the frozen candidate:

| writer | line | has `require_v1_or_v2_control` |
|---|---|---|
| `establish_guard` | 2412 | no |
| `request` | 3279 | no |
| `select` | 3186 | no |

---

## 2. LOWEST_LEVEL_RUNTIME_CLOSURE — prototyped and verified

`atomic_record` is module-level, has no class context, and its only RECORD-vs-other discriminator is
the file name (`selection.json`). Record file names are disjoint: `RECORD="selection.json"`,
`RUNTIME_RECORD="incarnation.json"`, `RUNTIME_RECORD_V2="controller-child.json"`,
`LAUNCH_INTENT="launch-intent.json"`, `TUNNEL_RUNTIME_ATTESTATION="tunnel-generation.json"`.

```python
# C2A prototype (verified in a temp copy, not applied to the candidate)
_CONTROL_RECORD_CAPABILITY = object()

def issue_control_record_capability():
    return _CONTROL_RECORD_CAPABILITY

def atomic_record(path, body, *, capability=None):
    path = Path(path)
    if path.name == RECORD and capability is not _CONTROL_RECORD_CAPABILITY:
        raise InstallationError("CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED")
    ...
```

Measured results:

| probe | result |
|---|---|
| direct `atomic_record(RECORD, ...)` | **refused** `CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED` |
| `atomic_record(RUNTIME_RECORD, ...)` | **WROTE** — non-record behaviour unchanged |
| `getattr(atomic_record, "__call__")(RECORD, ...)` — the AST evader | **refused** — blocked at runtime |
| sanctioned `save()` after patching | **OK** — still writes |

```yaml
LOWEST_LEVEL_RUNTIME_CLOSURE:
  mechanism: "module-private sentinel capability, required only when path.name == RECORD"
  direct_record_bypass_blocked: true
  getattr_evasion_blocked_at_runtime: true
  non_record_atomic_write_unchanged: true
  sanctioned_path_still_works: true
  generic_persistence_infrastructure_modified: false   # one function, one keyword-only parameter
  RESULT_IS_READY_NOT_BLOCKED: true
```

**Threat-model boundary (frozen):** this defends against *a future writer accidentally bypassing the
authority boundary*. It does **not** defend against an author who can edit the source and delete the
guard — under that threat model Python capabilities and private types are not security boundaries
either. That is explicitly out of scope.

### 2.1 Bypass surface, closed

Production `atomic_record` call sites: **11**. RECORD-targeting: **2** (`save` 2298, `save_binding`
2320). Non-RECORD: 9 (`gateway-stop.request` ×3, `LAUNCH_INTENT` ×2, `RUNTIME_RECORD` ×3,
`RUNTIME_RECORD_V2` ×1). Tests call `atomic_record(control / install.RECORD, ...)` directly in 4
places; those become capability-taking and are part of C2A's disclosure, not a silent break.

---

## 3. LOCK_OWNERSHIP — mechanically established, no implicit contract

```yaml
writer_count: 32 save/save_binding call sites across 16 methods
lexically_inside_with_self_locked: 23
NOT_lexically_inside: 9
  _rollback_rollout x4, _prepare_rollback_rollout x3, _writer_checkpoint x1, _publish_writer_suppression x1
transitively_under_caller_lock: true   # proven by call graph
  _rollback_rollout / _prepare_rollback_rollout  <- continue_v2_rollout (locked)
  _writer_checkpoint                             <- _suppress_writers <- continue_v2_rollout (locked)
  _publish_writer_suppression                    <- block_writes (locked), _prepare_rollback_rollout
all_lock_safe: true
lock_is_reentrant: false    # locked() builds a FRESH WriterLock each call
required_change: >
  The sanctioned writer must NOT acquire the lock itself; the caller owns it.
  To remove the implicit contract, save() asserts ownership mechanically rather than assuming it.
```

**Ownership is detectable from the same process** (verified): `windows.writer_lock_active(root/"writer.lock")`
returned `False` before acquire and `True` while held by a `WriterLock` in the *same* process. So the
assertion is implementable without reacquiring (which would deadlock on the non-reentrant lock):

```yaml
decision:
  lock_ownership: caller_holds
  central_writer_acquires_lock: false
  central_writer_asserts_lock: true
  new_reason_code: CONTROL_RECORD_WRITE_WITHOUT_LOCK
  deadlock_risk: none    # assert-only, never reacquire
```

---

## 4. Runtime transition rule — preserved and re-frozen

```text
DENY unless ALL hold:
  next.version == current.version
  v3_pristine(next) == v3_pristine(current)
  intent in the closed set
  intent permitted for current.version
  next passes the version-specific reader validator
  current on-disk bytes satisfy CAS when required

EXCEPTION: an explicit migration intent that DECLARES source->target versions
           may traverse exactly that declared edge.
```

Measured verdicts: `request('stop')` on pristine V3 → `WRITE_INTENT_CANNOT_CHANGE_PRISTINE_STATE`;
`establish_guard` V3→V2 relabel → `WRITE_INTENT_CANNOT_CHANGE_CONTROL_VERSION`; legitimate V1→blocked
V2 requires the declaring intent; **V3→V3 writes are denied outright**, which is achievable because
`migrate_v3_state`'s idempotent path already returns without persisting.

```yaml
authoritative_pre_state: "re-read INSIDE the sanctioned write path under the caller's lock"
caller_supplied_current_trusted: false
```

---

## 5. Revised decomposition — C2A/C2B are REVIEW LAYERS, not independent landings

### B0-C2A — lowest-level RECORD write capability + policy engine

```yaml
scope:
  - "capability-gated atomic_record for the authoritative RECORD"
  - "closed WriteIntent enum/type"
  - "PURE transition-authority policy engine (no I/O)"
  - "transition matrix tests"
  - "direct / alias / multiline / getattr bypass attacks at RUNTIME"
  - "lock-ownership assertion (CONTROL_RECORD_WRITE_WITHOUT_LOCK)"
  - "test-suite adaptation for the 4 direct RECORD atomic_record calls"
  - "AST test as CHANGE DETECTOR only"
does_not_change: "the 31 save + 1 save_binding call signatures"
independently_landable: true    # business writers keep working unchanged
closes_request_select_defects: false    # explicitly NOT claimed
```

### B0-C2B — save() intent integration + call-site annotation + perimeter gates

```yaml
scope:
  - "make save(..., intent=) mandatory"
  - "route save_binding through the sanctioned boundary"
  - "annotate ALL 32 call sites with their exact intent"
  - "integrate the transition policy into save()"
  - "perimeter version gates for diagnostics only"
  - "close the request / select / resume / abort attacks"
atomic_integration_required: true
save_signature_and_callsites_same_candidate: true    # MUST NOT be split
```

**Why this is now coherent:** C2A changes only the *lowest* layer and leaves every business writer's
call shape intact, so it compiles, tests, reviews and commits on its own. C2B is the single package
where the required-keyword signature and all 32 annotations land together — because that is the only
way the tree is ever valid.

---

## 6. AST role — formally demoted

```yaml
AST:
  role: CHANGE_DETECTOR
  security_boundary: false
checks:
  - "RECORD direct writers"
  - "missing-intent call sites (after C2B)"
  - "unexpected new persistence primitives"
invariant: "any AST miss must NOT result in an unauthorized RECORD write"
proven: "the capability guard refuses direct and getattr-evaded writes at runtime, independent of AST"
```

---

## 7. Preserved previously-verified properties (must not regress)

```yaml
KEEP:
  - direct V1->V3 refused (MIGRATE_TO_V2_FIRST_REQUIRED)
  - V1 -> blocked V2 -> pristine V3
  - migration requires V2 WRITE_BLOCKED
  - pending must be null
  - migration mode-neutral (8/8 authority fields identical)
  - raw-byte CAS (stale / same-revision-different-bytes / concurrent single-winner)
  - owner_sid preservation
  - release_floor preservation
  - real ACL + real CLI E2E
  - atomic_record RECIPE unchanged (the capability is an added guard, not a rewrite)
```

`MoveFileEx(REPLACE_EXISTING)` vs external `os.stat` `WinError 5` remains
`availability / error taxonomy`, `atomic_integrity_break: false`, **not fixed here** — registered to
W4 / persistence robustness.

---

## 8. C2B mandatory attacks

```yaml
REQUEST_ATTACK: {reproduced: true, path: "pristine V3 -> request('stop')"}
SELECT_ATTACK:  {reproduced: true, path: "pristine V3 + valid select inputs -> select(...)"}
required_after_C2B:
  authoritative_control_record_bytes_changed: false
  record_remains_readable: true
  explicit_fail_closed: true
terminology: "authoritative control record bytes unchanged"
  # NOT 'zero filesystem writes': WriterLock leaves a 99-byte writer.lock
```

---

## 9. Git closeout dossier strategy

```yaml
INTO_COMMIT:
  - "authoritative design/review dossiers for the closed package (docs/reviews/*_DESIGN_*.md, *_REVIEW_*.md)"
  - "docs/reviews/HANDOFF.md (pointer only)"
OUTSIDE_AS_EVIDENCE_HASH:
  - "raw gate logs, qualification worlds, reviewer scratch -> referenced by path + sha256"
RULE:
  - "a reviewer must be able to obtain its upstream authority from the frozen commit/tree"
  - "KNOWN GAP: the frozen B0 rulings exist only as an UNTRACKED file in D:\\Engineering-Memory and
     are absent from commit 6c901edb, so a SHA-bound reviewer cannot see its own authority"
  - "closeout commit messages must carry: package id, baseline commit/tree, evidence hashes"
```

---

## 10. Mandated output block

```yaml
RESULT: P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1_READY

LOWEST_LEVEL_RUNTIME_CLOSURE:
  mechanism: "module-private sentinel capability required by atomic_record when path.name == RECORD"
  direct_record_bypass_blocked: true
  getattr_evasion_blocked_at_runtime: true
  non_record_atomic_write_unchanged: true
  generic_persistence_infrastructure_unchanged: true

LOCK_OWNERSHIP:
  writer_count: 32
  all_lock_safe: true
  lock_reentrant: false
  required_change: "central writer asserts lock ownership; never reacquires; CONTROL_RECORD_WRITE_WITHOUT_LOCK"

C2A:
  independently_landable: true
  closes_request_select_defects: false
  scope: "capability guard + WriteIntent enum + pure policy engine + matrix tests + bypass attacks + lock assertion + AST change detector"

C2B:
  atomic_integration_required: true
  save_signature_and_callsites_same_candidate: true
  scope: "save(intent=) mandatory + 32 annotations + policy integration + perimeter gates + attack closure"

SELECT_ATTACK:  {reproduced: true, destructive: true}
REQUEST_ATTACK: {reproduced: true, destructive: true}

AST_ROLE:
  change_detector_only: true
  security_boundary: false

UPDATED_DESIGN_AUTHORITY:
  path: docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
  sha256: recorded in DOSSIER_IDENTITY below

P6_B0_IMPLEMENTATION_AUTHORIZED: false
P6_B_IMPLEMENTATION_AUTHORIZED: false
PRODUCTION_FUSE_LIFTED: false
NEXT_TASK: B0_C2A_LOWEST_LEVEL_CONTROL_RECORD_WRITE_CAPABILITY_CONSTRUCTION
```

### DOSSIER_IDENTITY

```yaml
path: docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
sha256: recorded in the task closing report (measured after the final byte of this file)
self_reference_note: >
  A file cannot contain its own SHA-256. The authoritative digest of this dossier is
  therefore the value measured over the finished file and reported by the executing
  task; any consumer must re-measure the file rather than trust an embedded copy.
note: >
  该文件当前是 primary worktree 中的新未跟踪文件。它不会自动进入任何 commit；
  §9 的 closeout 策略要求它在 P6-B0 最终 closeout 时被纳入 commit，使后续 reviewer
  能从冻结 commit/tree 取得本裁决。
```
