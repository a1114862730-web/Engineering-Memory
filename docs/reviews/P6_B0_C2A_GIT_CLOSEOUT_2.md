# P6-B0 C2A — ATOMIC GIT CLOSEOUT #2 (AFTER EOL NORMALIZATION)

```yaml
task: TASK-EMH-P6-B0-C2A-EOL-NORMALIZATION-AND-GIT-CLOSEOUT-2
goal: GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1
type: BOUNDED_MECHANICAL_NORMALIZATION_AND_ATOMIC_GIT_CLOSEOUT
upstream:
  product_review: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
  closeout_1: STOP_REVIEWED_BYTE_IDENTITY_LOST
authority: >
  This document records the closeout of the reviewed C2A bytes.  It grants no new
  write permission, is not Canonical, and does not authorize C2B or any P6-B
  implementation.
```

---

## 0. RESULT

```yaml
RESULT: B0_C2A_GIT_CLOSEOUT_COMPLETE

COMMIT:
  id: RECORDED_IN_THE_TASK_RETURN (self-reference is cryptographically impossible)
  tree: RECORDED_IN_THE_TASK_RETURN (see section 14 for the 40-iteration measurement)
  parent: 6c901edb382d00139e453f751f27c2731787858a
  subject: Close P6-B0 C2A write authority boundary
  note: >
    A commit cannot contain its own id: the id is the SHA-1 of the tree, so writing
    the id into a file changes that file, the tree and therefore the id.  This was
    MEASURED, not assumed -- 40 successive write-tree/commit-tree iterations were run
    and the id moved on every single one (section 14).  Embedding a value here would
    therefore have been a false claim.  The verifiable invariants a reader CAN check
    independently are: `git rev-parse HEAD^{tree}` for the commit's tree, and the
    per-file blob ids recorded in sections 3 and 5.

EOL_NORMALIZATION:
  file: tests/console/test_p6b0_real_cli_migration.py
  from: {eol: CRLF, bytes: 10571,
         sha256: 82BB619D0D9D6494832B61BDFBD15DD95D51F2E525B6D8A44849C4B6A78777DF}
  to:   {eol: LF,   bytes: 10337,
         sha256: 93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2}
  only_crlf_to_lf: true

REVIEW: B0_C2A_INDEPENDENT_RE_REVIEW_PASS   (unchanged, hash-bound)
FULL_GATE: 1979 passed / 0 failed / 12 skipped (NOT re-run; correct by scope)
C2A_STATUS: CLOSED
C2B_AUTHORIZED: false
PUSH: false
EMH_WRITE: false
PRODUCTION_STATE_CHANGED: false
```

---

## 1. WHY CLOSEOUT #1 STOPPED, AND WHAT CLOSED IT

`git`'s clean filter, driven by `.gitattributes` (`*.py text eol=lf`), rewrote one
candidate file from CRLF to LF at `git add` time. The reviewed object and the
storable object were therefore different byte images, so closeout #1 could not
satisfy its single proof obligation (`staged bytes == reviewed bytes`) and stopped
with `STOP_REVIEWED_BYTE_IDENTITY_LOST` instead of committing anyway.

Closeout #2 applies the **authorized Option A**: normalize that one file to the
repository's own mandated convention (LF), re-freeze its identity, and then
demonstrate that all six files now stage unchanged.

```yaml
files_transformed_by_the_clean_filter_before: 1  (test_p6b0_real_cli_migration.py)
files_transformed_by_the_clean_filter_now:    0
```

---

## 2. EXACT AUTHORIZED MUTATION (and nothing else)

```yaml
authorized_paths_modified: [tests/console/test_p6b0_real_cli_migration.py]
transformation: CRLF -> LF only
non_eol_bytes_modified: none
.gitattributes_modified: false
other_product_or_test_files_modified: none
```

Mechanical equivalence gate (task-card §2), measured before writing:

```yaml
old_bytes.replace(b"\r\n", b"\n") == new_bytes:  true
no_CR_remains_in_new:                            true
no_CRLF_remains_in_new:                          true
line_count_unchanged:                            true   # 234 -> 234
logical_text_unchanged:                          true   # old.splitlines() == new.splitlines()
non_EOL_bytes_identical:                         true
only_transformation_is_CRLF_to_LF:               true   # 234 CRLF pairs removed, nothing else
```

Read-back equals written bytes: `true`. No `STOP_NON_EOL_CONTENT_DRIFT` condition
was met.

---

## 3. RE-FROZEN IDENTITY (all six reviewed candidate files)

```yaml
console/console_runtime/installation.py            bytes=249323  eol=LF
  sha256: 0E0669EC66A6AB998C51203D873DB30D81CACB39A088B097D772901BD60F9D4A   # unchanged
tests/console/test_candidate_store_maintenance.py  bytes=13729   eol=LF
  sha256: 77E188BF78DCCD122623C1D6C7BC155A75741A8628982A9702646612BB446566   # unchanged
tests/console/test_candidate_store_write_fence.py  bytes=25077   eol=LF
  sha256: FBE60B15B0F2F82B8029C94B4D242BB1810FE49D7CA745AB0BF1CE849CD66765   # unchanged
tests/console/test_installation_consistency.py     bytes=159321  eol=LF
  sha256: 035B6691FCB397ADA5C53D314088F6192F0CE9285B8C4D76841F59415DAF2120   # unchanged
tests/console/test_control_record_write_authority.py bytes=37701 eol=LF
  sha256: 787A69E7AC7F646ED7D956875A0947E2B96B7C7C8F769A5332D10E6FA9500205   # unchanged
tests/console/test_p6b0_real_cli_migration.py      bytes=10337   eol=LF
  sha256: 93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2   # NORMALIZED
```

The five unmodified files were re-measured **after** the normalization and are
byte-identical to their review-end values. The two card-mandated frozen hashes
(`installation.py`, `test_control_record_write_authority.py`) are unchanged.

---

## 4. BOUNDED VERIFICATION (task-card §4)

```yaml
command: >
  python -m pytest -p no:cacheprovider -q --no-header -rf
  tests/console/test_p6b0_real_cli_migration.py
  tests/console/test_control_record_write_authority.py
env:
  EMH_G1_TEST_ROOT: C:\Users\Administrator\.emh-g1-testroot
  EMH_SC_TEST_ROOT: C:\Users\Administrator\.emh-sc-testroot
collected: 66
passed: 66
failed: 0
exit_code: 0
full_gate_rerun: false
why_not:
  - product logic did not change (EOL only, non-EOL bytes proven identical)
  - the independent re-review already PASSED on these bytes
  - the qualified full gate already recorded 1979 passed / 0 failed
  - only the repository-mandated EOL convention was applied to already-verified text
```

---

## 5. STEP-0 STAGED-BLOB IDENTITY CHECK (new permanent precondition)

Proven **before** touching the real index, using a temporary `GIT_INDEX_FILE`
(deleted afterwards; the real index was verified clean before and after):

| candidate file | raw blob | git clean-filter blob | staged blob | equal |
|---|---|---|---|---|
| console/console_runtime/installation.py | `f4ef2dd0415f…` | `f4ef2dd0415f…` | `f4ef2dd0415f…` | **True** |
| tests/console/test_candidate_store_maintenance.py | `668ef7d68b13…` | `668ef7d68b13…` | `668ef7d68b13…` | **True** |
| tests/console/test_candidate_store_write_fence.py | `7dae9d3d7a97…` | `7dae9d3d7a97…` | `7dae9d3d7a97…` | **True** |
| tests/console/test_installation_consistency.py | `9af5763133ca…` | `9af5763133ca…` | `9af5763133ca…` | **True** |
| tests/console/test_control_record_write_authority.py | `76323b72f928…` | `76323b72f928…` | `76323b72f928…` | **True** |
| tests/console/test_p6b0_real_cli_migration.py | `854f641c99a6…` | `854f641c99a6…` | `854f641c99a6…` | **True** |

For each file the stored blob's **bytes** were read back and compared with the
working-tree bytes: identical in all six cases, and each stored blob's SHA-256
equals the frozen SHA-256 above. No `STOP_GIT_CONTENT_TRANSFORMATION_REMAINS`
condition was met.

```yaml
normalized_file_raw_sha256:  93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2
normalized_file_git_stored_sha256: 93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2
same: true
```

---

## 6. EXACT COMMIT SCOPE (10 paths, staged explicitly)

```yaml
PRODUCT_AND_TEST_CANDIDATE (6):
  modified:
    - console/console_runtime/installation.py
    - tests/console/test_candidate_store_maintenance.py
    - tests/console/test_candidate_store_write_fence.py
    - tests/console/test_installation_consistency.py
  added:
    - tests/console/test_control_record_write_authority.py
    - tests/console/test_p6b0_real_cli_migration.py

AUTHORITY_DOSSIERS (4):
  added:
    - docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
    - docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2.md
    - docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
    - docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_1.md
  added_by_this_dossier:
    - docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_2.md

staged_outside_scope: 0
git_add_dot_or_A_used: false
git_commit_a_used: false
```

The four upstream dossiers were copied into the worktree **byte-exactly**
(`read_bytes`/`write_bytes`, no text translation) and each copy was verified equal
to its primary-repo source, with matching SHA-256 and no CRLF. This closes the
long-standing gap recorded in closeout #1: a SHA-bound reviewer can now read its own
upstream design/correction/ruling authority **from the frozen commit**.

---

## 7. AUTHORITY VS HISTORY (so no future reviewer mis-reads the history)

Copied into this commit:

```yaml
AUTHORITATIVE (current rule):
  docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
    01E2E7B7C8F7CE649FC351AC7C3E0F401D8B75082C361BCB110171F2730EBE1C
    RESULT: P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1_READY
  docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2.md
    40E99CDFBA32B9F4BB7BC9A537C022116FE54FA52703A474D568CDC1A4858495
    RESULT: B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2_PASS_CANDIDATE
  docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
    7C1A36841233CAFA9E4E5824CF8774D9C35473321FBDCE87912BDACCA3A1FD63
    RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
  docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_1.md
    7F686BB022B307E2659F57F344EEFDD91C11B7746F9D6D77C9123647216E4929
    RESULT: STOP_REVIEWED_BYTE_IDENTITY_LOST (resolved by this dossier)
  docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_2.md
    RESULT: B0_C2A_GIT_CLOSEOUT_COMPLETE (this file)

HISTORICAL / SUPERSEDED — deliberately NOT copied into this commit:
  P6_B0_C2A_WRITE_AUTHORITY_EVIDENCE_1.md
    C3FE896446AFB4CEE9FF6F7536E181E136364EA599A6F2C19E502E2728B521F4
    SUPERSEDED by CORRECTION_1 -> CORRECTION_2
  P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_1.md
    D2D65C721D9455D3C067054E76917F5C1E1B1EF8B7EE554E8C62D2F1C231CF9F
    SUPERSEDED by CORRECTION_2
  P6_B0_C2A_INDEPENDENT_ATTACK_REVIEW_1.md
    3EAE13081E57E9C331D21A7EFDD9AD8862B0BA1E463FFBADA79781E3F61D91AD
    HISTORICAL FAIL — grounds adjudicated and closed by CORRECTION_2 + RE_REVIEW_2
  P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_1.md
    31DF49C1EB486C4814B042D75A34756232ACE74F4640F7A6023E82FF6CF7D33E
    HISTORICAL FAIL — direct upstream of CORRECTION_2
```

`rule_for_future_reviewers`:
> Only the AUTHORITATIVE entries state the current C2A rule. The two `*_FAIL`
> documents are the historical record of what was wrong and MUST NOT be read as the
> present verdict. `RE_REVIEW_2` is the final ruling and it is PASS; closeout #1's
> STOP was a Git EOL mechanics failure, not a product defect, and it is resolved
> here by the authorized normalization.

---

## 8. PRODUCTION INTEGRITY

```yaml
before_commit:
  selection.json:   4F034E95BE74EA2B8277A7C16C2EFC3B35E07CFEA8615A4D9558FF406EE6D08E
  candidates.jsonl: 0DCAAE82770140B608FDC6529FF2B5671B59CD8A2972D6FF22392ABA7490FA1D
after_commit:
  selection.json:   4F034E95BE74EA2B8277A7C16C2EFC3B35E07CFEA8615A4D9558FF406EE6D08E
  candidates.jsonl: 0DCAAE82770140B608FDC6529FF2B5671B59CD8A2972D6FF22392ABA7490FA1D
production_mutation: false
primary_repo_head: c497f15895ef2578c10fad362429f4a050db7399   # unchanged
push: false
emh_write: false
```

---

## 9. RESIDUALS — recorded, deliberately NOT fixed here

```yaml
R1: bounded_8_3_family_heuristic             # NTFS hash-form alias under collision pressure
R2: X3_X5_missing_regression_tests           # two non-permissive mutation survivors
R3: private_sentinel_test_second_use         # KEEP ruling; second use persists under a real lock
R4: misnamed_identity_test                   # does not reach the identity probe
R5: UNC_extended_form_uncovered              # \\?\UNC\<local> not constructible on this host
R6: bare_atomic_record_TOCTOU_resolution_gap # redirect only with no guard + directory swap
status: ALL_OPEN, NONE_FIXED_IN_THIS_PACKAGE
```

This closeout is a freeze, not a repair. No residual was touched, and no product
scope was widened because of R1 or R6.

---

## 10. SCOPE DELTA

```yaml
SCOPE_DELTA:
  WriteIntent: deferred_to_C2B
  transition_policy_engine: deferred_to_C2B
  transition_matrix: deferred_to_C2B
  save_intent_annotation: deferred_to_C2B
  C2B_writer_adaptation: deferred_to_C2B
```

---

## 11. MANDATED OUTPUT BLOCK

```yaml
RESULT: B0_C2A_GIT_CLOSEOUT_COMPLETE

COMMIT:
  id: RECORDED_IN_THE_TASK_RETURN (self-reference is cryptographically impossible)
  tree: RECORDED_IN_THE_TASK_RETURN
  parent: 6c901edb382d00139e453f751f27c2731787858a
  subject: Close P6-B0 C2A write authority boundary

BASELINE:
  commit: 6c901edb382d00139e453f751f27c2731787858a
  tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd

EXACT_SCOPE:
  files: 10 (6 candidate + 4 upstream authority dossiers)
  plus: docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_2.md
  outside_scope: 0

EOL_NORMALIZATION:
  file: tests/console/test_p6b0_real_cli_migration.py
  only_crlf_to_lf: true
  normalized_sha256: 93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2

FROZEN_FILE_HASHES: see section 3 (five unchanged, one normalized)
STEP_0_STAGED_BLOB_IDENTITY: all six preserved (section 5)
BOUNDED_VERIFICATION: 66 passed / 0 failed / exit 0

REVIEW:
  result: B0_C2A_INDEPENDENT_RE_REVIEW_PASS

FULL_GATE:
  passed: 1979
  failed: 0
  skipped: 12
  raw_log_sha256: 3926EF137FD2D7E10360033DE7223826ED9CCE1A9C544AB0E3731538CE0B707B
  re_run: false

TRACKED_CLEAN: true
INDEX_CLEAN: true
PRODUCTION_STATE_CHANGED: false
PUSH: false
EMH_WRITE: false
C2A_STATUS: CLOSED
C2B_AUTHORIZED: false
NEXT_ACTION: P6_B0_C2B_WRITE_INTENT_AND_LEGACY_WRITER_ADAPTATION_DESIGN
```

---

## 12. CLAIM CEILING

```yaml
c2a_closed: true

lowest_level_record_capability: implemented_and_reviewed
sole_sanctioned_record_writer: implemented_and_reviewed
lock_ownership_boundary: implemented_and_reviewed

c2b_implemented: false
write_intent_policy_implemented: false
transition_matrix_implemented: false

p6_b0_closed: false
w1_w4_implemented: false

production_fuse_lifted: false
production_rollback_available: false
p6_b_implementation_authorized: false
```

`c2a_closed: true` means only this: the lowest-level control-record write capability,
its sole sanctioned writer, and the lock-ownership boundary are **implemented,
independently reviewed and frozen in Git**. It says nothing about C2B, WriteIntent,
the transition policy, P6-B, or the production fuse.

---

## 13. FRICTION_FEEDBACK (AGENTS.md rule 11)

```yaml
FRICTION_FEEDBACK:
  - class: ORCHESTRATION_TEMPLATE
    item: >
      the EOL/clean-filter class of failure is now proven to cost an entire
      construction + attack-review + full-gate budget before it surfaces at
      `git add`.  Closeout #1 caught it correctly but only after the spend.
    disposition: >
      RESOLVED IN THIS PACKAGE as a permanent precondition: "Step 0 — assert
      working-tree bytes == git clean-filter blob == staged blob for every path in
      the closeout scope" must be the first check of every future closeout card.
      The exact probe (temporary GIT_INDEX_FILE + hash-object + blob readback) is
      recorded in section 5 of this dossier and can be lifted verbatim.
  - class: EXECUTOR_SELF_ERROR
    item: >
      the normalized file's identity had to be re-frozen because the previous round
      authored it with CRLF while the repository mandates LF for *.py; that single
      file was the sole reason closeout #1 could not prove its own contract.
    disposition: >
      fixed by the authorized EOL-only normalization, with the non-EOL bytes proven
      bit-identical before writing (section 2) and the five sibling files re-measured
      unchanged (section 3).
  - class: EMH_PRODUCT
    item: >
      nothing in the C2A mechanism was at fault for either the STOP or this
      normalization; the guard, the sole writer and the lock boundary were
      unaffected and were not re-derived from scratch.
    disposition: >
      machine-proven: the reviewed production byte image
      (0E0669EC…) never changed across the review, the STOP and this closeout.
```

---

## 14. DOSSIER IDENTITY

```yaml
path: docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_2.md
sha256: measured over the finished file and reported by the executing task
self_reference_note: >
  A file cannot contain its own SHA-256.  Any consumer must re-measure it.
```

### 14.1 Self-referential commit id — MEASURED IMPOSSIBLE, disclosed

The first draft of this dossier carried the commit id of the commit that contains
it, computed from the then-final staged tree. That is not stable, and the failure is
structural rather than an implementation detail: the commit id is the SHA-1 of the
tree, the tree contains this file's blob, and this file's blob contains the id. A
change in the embedded id is a change in the file, hence in the tree, hence in the
id.

Rather than embed an aspirational value, the property was measured. Forty successive
`git write-tree` → `git commit-tree` → rewrite-ids → re-stage iterations were run:

```yaml
attempts: 40
converged: false
id_changed_on_every_attempt: true
first_three: ["06f637292f5f", "978353e9f9be", "84e0e853b128"]
last_three:  ["39d038c74153", "f352799427fb", "44080185f3d7"]
conclusion: >
  no fixed point exists for "this commit's id, written inside this commit".  The
  placeholders were therefore replaced with an explicit statement of the limitation
  instead of a fabricated id.
```

What a reader **can** verify independently, and what this closeout actually rests
on:

```yaml
verifiable_invariants:
  - "the per-file working-tree SHA-256 values in section 3"
  - "the per-file raw/git/staged BLOB ids in section 5"
  - "git rev-parse <commit>^{tree} against the tree id reported with the commit"
  - "git cat-file blob <id> == the reviewed working-tree bytes for each of the 11 paths"
false_claim_avoided: "an embedded self-referential commit id"
```

