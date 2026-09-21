# P6-B0 C2A — ATOMIC GIT CLOSEOUT #1 — **STOP**

```yaml
task: TASK-EMH-P6-B0-C2A-GIT-CLOSEOUT-1
goal: GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1
type: ATOMIC_GIT_CLOSEOUT
upstream_result_declared: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
authority: >
  This document records a mechanically-proven boundary that prevents the closeout
  from satisfying its own byte-identity contract.  It is NOT a claim that the C2A
  bytes drifted, NOT a finding against any reviewed file's content, and NOT an
  authorization for anything.
```

---

## 0. VERDICT

```yaml
RESULT: STOP_REVIEWED_BYTE_IDENTITY_LOST

reason_class: >
  git content transformation.  Five of the six candidate files stage byte-for-byte
  identically.  The sixth, tests/console/test_p6b0_real_cli_migration.py, has CRLF
  line endings in the working tree, and .gitattributes (`*.py text eol=lf`) makes
  git's clean filter rewrite it to LF on checkin.  The bytes the reviewer froze and
  the bytes a commit would contain are therefore NOT the same object.

not_the_cause: >
  No reviewed file's bytes drifted.  All six candidate files re-hash to the exact
  values the independent re-review froze (START == NOW).  The blocker is not lost
  identity; it is that the reviewed identity cannot be STAGED as-is.

git_write_performed: false
commit_created: false
push_performed: false
emh_write_performed: false
production_mutation: false
real_index_state: clean (untouched; the probe used a temporary GIT_INDEX_FILE)
```

Per task-card §3, this outcome carries the **stated remedy**: do not re-test and
commit anyway. Nothing was staged and nothing was committed.

---

## 1. EXACT FILE SCOPE (measured, not assumed)

```yaml
WORKTREE:
  path: D:\Engineering-Memory-wt-p6-b0-v3-persistence-1
  branch: codex/p6-b0-v3-persistence-1
  head: 6c901edb382d00139e453f751f27c2731787858a
  head_tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd
  commits_beyond_baseline: 0
  staged: false
  index: clean

changed_paths:   # exactly the six the card declares
  M console/console_runtime/installation.py
  M tests/console/test_candidate_store_maintenance.py
  M tests/console/test_candidate_store_write_fence.py
  M tests/console/test_installation_consistency.py
  ?? tests/console/test_control_record_write_authority.py
  ?? tests/console/test_p6b0_real_cli_migration.py

extra_paths: 0
scope_drift: none      # STOP_SCOPE_DRIFT does NOT apply
```

---

## 2. FROZEN IDENTITY — re-measured, and it MATCHES

```yaml
console/console_runtime/installation.py:
  0E0669EC66A6AB998C51203D873DB30D81CACB39A088B097D772901BD60F9D4A   # == card
tests/console/test_control_record_write_authority.py:
  787A69E7AC7F646ED7D956875A0947E2B96B7C7C8F769A5332D10E6FA9500205   # == card
tests/console/test_candidate_store_maintenance.py:
  77E188BF78DCCD122623C1D6C7BC155A75741A8628982A9702646612BB446566
tests/console/test_candidate_store_write_fence.py:
  FBE60B15B0F2F82B8029C94B4D242BB1810FE49D7CA745AB0BF1CE849CD66765
tests/console/test_installation_consistency.py:
  035B6691FCB397ADA5C53D314088F6192F0CE9285B8C4D76841F59415DAF2120
tests/console/test_p6b0_real_cli_migration.py:
  82BB619D0D9D6494832B61BDFBD15DD95D51F2E525B6D8A44849C4B6A78777DF

frozen_bytes_equal_review_end: true     # every one of the six
raw_file_sha256_drift: NONE
```

The two card-mandated hashes match exactly. **The bytes a reviewer froze are
intact.** The blocker in §5 is a different property: whether those bytes can
become a Git object unchanged.

---

## 3. REVIEW / GATE EVIDENCE BINDING

```yaml
INDEPENDENT_REVIEW:
  result: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
  path: docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
  sha256: 7C1A36841233CAFA9E4E5824CF8774D9C35473321FBDCE87912BDACCA3A1FD63
  re_measured_this_turn: true

FULL_GATE:
  collected: 1991
  passed: 1979
  failed: 0
  skipped: 12
  warnings: 6
  exit_code: 0
  raw_log_path: C:\Users\Administrator\.emh-c2a-rereview-2\full_gate_raw.log
  raw_log_sha256: 3926EF137FD2D7E10360033DE7223826ED9CCE1A9C544AB0E3731538CE0B707B
  re_run_in_this_closeout: false        # per card §4
  roots: EMH_G1_TEST_ROOT / EMH_SC_TEST_ROOT qualified (both assert_acl+path_guard PASS)
```

---

## 4. PRODUCTION INTEGRITY (measured before the stop)

```yaml
selection.json:   4F034E95BE74EA2B8277A7C16C2EFC3B35E07CFEA8615A4D9558FF406EE6D08E  # == expected
candidates.jsonl: 0DCAAE82770140B608FDC6529FF2B5671B59CD8A2972D6FF22392ABA7490FA1D  # == expected
production_mutation: false
primary_head: c497f15895ef2578c10fad362429f4a050db7399   # unchanged
```

---

## 5. THE BLOCKER — machine evidence

### 5.1 Which files survive a stage, and which does not

`raw_blob` is the SHA-1 of `blob <len>\0 + <working-tree bytes>` computed
independently; `git_blob` is what git would store for the same path.

| candidate file | raw_blob | git_blob | preserved |
|---|---|---|---|
| console/console_runtime/installation.py | `f4ef2dd0415f…` | `f4ef2dd0415f…` | **True** |
| tests/console/test_candidate_store_maintenance.py | `668ef7d68b13…` | `668ef7d68b13…` | **True** |
| tests/console/test_candidate_store_write_fence.py | `7dae9d3d7a97…` | `7dae9d3d7a97…` | **True** |
| tests/console/test_installation_consistency.py | `9af5763133ca…` | `9af5763133ca…` | **True** |
| tests/console/test_control_record_write_authority.py | `76323b72f928…` | `76323b72f928…` | **True** |
| **tests/console/test_p6b0_real_cli_migration.py** | **`d5408e97c395…`** | **`854f641c99a6…`** | **False** |

### 5.2 The exact transformation

```yaml
path: tests/console/test_p6b0_real_cli_migration.py
working_tree:
  bytes: 10571
  sha256: 82BB619D0D9D6494832B61BDFBD15DD95D51F2E525B6D8A44849C4B6A78777DF
  line_endings: CRLF x234, no bare LF
staged_blob_854f641c99a66b6cf4a2cae4a8ee309dc4ffe715:
  bytes: 10337
  sha256: 93167C2630EB505D966A94EB4CA665515EDD3BF8DC3E2E82A2DDD914CC9AA9F2
  line_endings: LF x234, no CR
cause:
  .gitattributes: "*.py text eol=lf"
  git_warning: "in the working copy of 'tests/console/test_p6b0_real_cli_migration.py',
                CRLF will be replaced by LF the next time Git touches it"
content_equivalence:
  identical_apart_from_line_endings: true
  every_non_EOL_byte_identical: true
authoring_attribution:
  what_was_done: >
    nothing.  This probe staged into a TEMPORARY index (GIT_INDEX_FILE) and deleted
    it; the real index was verified clean before and after.  git itself performed
    the transformation as a read-only computation.
  blob_hash_identity_confirmed:
    "#(git hash-object --no-filters) == 82BB619D…-file blob == d5408e97c395…"
```

### 5.3 Why this defeats the closeout's own contract

The card requires this closeout to prove only one thing:

> `staged/committed bytes == reviewed bytes`

For five files that proof holds exactly. For
`tests/console/test_p6b0_real_cli_migration.py` it cannot hold: `git add` stores
`93167C26…` (LF, 10337 B), while every independent record of the reviewed artifact
— `82BB619D…` (CRLF, 10571 B), as frozen by the reviewer and re-confirmed in §2 —
describes a different byte object. Committing would silently replace the reviewed
artifact with an unreviewed byte image whose only difference is line endings.

**A full-gate re-run does not fix this.** `pytest` and CPython treat both line
endings identically, so any re-test result would be the same for either image; the
staging transformation would still occur, and the closeout would still be unable to
show that the committed bytes are the reviewed bytes. Re-testing would therefore
produce false comfort, not a closed contract — which is exactly what card §3
forbids ("不得重新测试后直接提交").

---

## 6. WHAT I DID **NOT** DO

```yaml
git_add:                not run (no path was staged in the real index)
git_add_dot:            not run
git_add_A:              not run
git_commit:             not run
git_commit_a:           not run
git_push:               not run
file_rewrite:           none — no candidate byte was modified to make staging "work"
eol_conversion:         none — the file was NOT converted to LF
options_override:       none — `-c core.autocrlf=false` / `--no-filters` were NOT
                        used to smuggle the reviewed bytes past git
residual_fix:           none — R1..R6 untouched (card §7)
product_scope_change:   none
production_write:       none
```

---

## 7. RESUME CONDITION — the smallest authorized action

The blocker is a **one-file, one-attribute** conflict. Any of the following closes
it; the first is recommended because it makes the reviewed artifact and the stored
artifact the same object *before* the guarantee is asked for.

```yaml
OPTION_A_recommended:
  action: >
    Re-author tests/console/test_p6b0_real_cli_migration.py with LF line endings
    (i.e. adopt the repository's own .gitattributes convention), re-freeze its
    identity, and re-run the named suite for that file.  The bytes then stage
    unchanged and closeout #2 can prove "staged == reviewed" for all six files.
  scope: one file, line endings only; zero logic change
  verification: sha256 of the LF file + the named suite + the 8.3/ACL tests in it
  requires: explicit authorization to touch a reviewed candidate file after review
OPTION_B:
  action: >
    Keep the CRLF bytes and re-freeze identity by evaluating the LF image
    (93167C26…) as the reviewed object — a bounded re-verification round that
    re-runs the named suite against the LF file and records the new hash in the
    review dossier.
  requires: a bounded re-verification package (the re-review PASS is hash-bound)
OPTION_C:
  action: >
    Change .gitattributes so this path is not normalized (e.g. mark it binary or
    exempt it).
  assessment: NOT recommended — it changes repository-wide EOL policy, which is
    outside a C2A closeout's authority
```

Everything else in the closeout is already verified and needs no rework: scope,
frozen hashes, review binding, gate binding and production integrity.

---

## 8. AUTHORITATIVE DOSSIERS (frozen for the eventual closeout)

The reviewer-visible authority for C2A, with supersession marked so no future
reviewer mistakes a historical FAIL for current authority:

```yaml
AUTHORITATIVE (current):
  docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md
    sha256: 01E2E7B7C8F7CE649FC351AC7C3E0F401D8B75082C361BCB110171F2730EBE1C
    RESULT: P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1_READY
    role: the C2A architecture decision (what the boundary IS)
  docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2.md
    sha256: 40E99CDFBA32B9F4BB7BC9A537C022116FE54FA52703A474D568CDC1A4858495
    RESULT: B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2_PASS_CANDIDATE
    role: correction evidence for the exact reviewed bytes
  docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
    sha256: 7C1A36841233CAFA9E4E5824CF8774D9C35473321FBDCE87912BDACCA3A1FD63
    RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
    role: FINAL independent ruling

SUPERSEDED / HISTORICAL — do NOT cite as current authority:
  docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_EVIDENCE_1.md
    sha256: C3FE896446AFB4CEE9FF6F7536E181E136364EA599A6F2C19E502E2728B521F4
    RESULT: B0_C2A_LOWEST_LEVEL_CONTROL_RECORD_WRITE_CAPABILITY_PASS_CANDIDATE
    status: SUPERSEDED by CORRECTION_1 -> CORRECTION_2
  docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_REVIEW_1.md
    sha256: 3EAE13081E57E9C331D21A7EFDD9AD8862B0BA1E463FFBADA79781E3F61D91AD
    RESULT: B0_C2A_INDEPENDENT_REVIEW_FAIL
    status: HISTORICAL FAIL — its grounds were adjudicated and closed by
            CORRECTION_2 + RE_REVIEW_2.  NOT current.
  docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_1.md
    sha256: D2D65C721D9455D3C067054E76917F5C1E1B1EF8B7EE554E8C62D2F1C231CF9F
    RESULT: B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_1_PASS_CANDIDATE
    status: SUPERSEDED by CORRECTION_2
  docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_1.md
    sha256: 31DF49C1EB486C4814B042D75A34756232ACE74F4640F7A6023E82FF6CF7D33E
    RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_FAIL
    status: HISTORICAL FAIL — the direct upstream of CORRECTION_2.  NOT current.

rule_for_future_reviewers: >
  Only the three AUTHORITATIVE entries above state the current C2A rule.  The two
  *_FAIL documents are the historical record of what was wrong and MUST NOT be read
  as the present verdict; RE_REVIEW_2 is the final ruling and it is PASS.
```

---

## 9. RESIDUALS — recorded only, deliberately untouched

```yaml
R1: bounded_8_3_family_heuristic            # NTFS hash-form alias under collision pressure
R2: X3_X5_missing_regression_tests          # two non-permissive mutation survivors
R3: private_sentinel_test_second_use        # KEEP ruling; second use persists under a real lock
R4: misnamed_identity_test                  # does not reach the identity probe
R5: UNC_extended_form_uncovered             # \\?\UNC\<local> not constructible on this host
R6: bare_atomic_record_TOCTOU_resolution_gap # redirect possible only with no guard + dir swap
status: ALL_OPEN, NONE_FIXED_IN_THIS_PACKAGE
```

Card §7 compliance: none of R1–R6 was repaired, and no product-code scope was
widened because of R1 or R6. This dossier records them and stops.

---

## 10. SCOPE DELTA

```yaml
WriteIntent: deferred_to_C2B
transition_policy_engine: deferred_to_C2B
transition_matrix: deferred_to_C2B
save_intent_annotation: deferred_to_C2B
C2B_writer_adaptation: deferred_to_C2B
measured_absent: all five (0 hits each)
```

---

## 11. MANDATED OUTPUT BLOCK (STOP form)

```yaml
RESULT: STOP_REVIEWED_BYTE_IDENTITY_LOST

BASELINE:
  commit: 6c901edb382d00139e453f751f27c2731787858a
  tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd
COMMIT: not created
TREE:   not created
EXACT_FILE_SCOPE:
  files: 6 (4 M + 2 ??)
  outside_scope: 0
  scope_drift: none
REVIEW_RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS (unchanged, hash-bound)
FULL_GATE:
  passed: 1979  failed: 0  skipped: 12  collected: 1991
  raw_log_sha256: 3926EF137FD2D7E10360033DE7223826ED9CCE1A9C544AB0E3731538CE0B707B
FROZEN_FILE_HASHES: all six match the review end (see §2)
PRODUCTION_INTEGRITY:
  selection.json:   unchanged (4F034E95…)
  candidates.jsonl: unchanged (0DCAAE82…)
  production_mutation: false

FAILED_OPERATION: "atomic git closeout of the six reviewed C2A files"
FAILURE_CLASS:    "GIT_CONTENT_TRANSFORMATION_BREAKS_STAGED_EQ_REVIEWED"
EVIDENCE:
  - "raw blob d5408e97c395… vs git blob 854f641c99a6… for
     tests/console/test_p6b0_real_cli_migration.py"
  - "working tree 10571 B / sha256 82BB619D… (CRLF x234) staged as 10337 B /
     sha256 93167C26… (LF x234)"
  - "git warning: CRLF will be replaced by LF the next time Git touches it"
  - "the other five candidate files: raw blob == git blob"
WHY_NOT_RETRY:
  "re-running tests cannot change the clean filter; the failure is not flaky and the
   remedy is not measurement"
WHY_NOT_FIELD_REPAIR:
  "every in-scope repair (convert the file to LF, re-freeze identity, or change
   .gitattributes) modifies either a reviewed candidate byte or repository-wide EOL
   policy — both outside a closeout's authority, and card §3 forbids committing
   after a re-test instead"
BLOCKED_REMAINING_WORK:
  - "git add of the six explicit paths"
  - "the single atomic commit 'Close P6-B0 C2A write authority boundary'"
  - "post-commit freeze record"
RESUME_CONDITION: §7 OPTION_A (or B)

TRACKED_CLEAN: true
INDEX_CLEAN: true
PRODUCTION_STATE_CHANGED: false
PUSH: false
EMH_WRITE: false
C2A_STATUS: REVIEWED_PASS__NOT_CLOSED
C2B_AUTHORIZED: false
NEXT_ACTION: >
  AUTHORIZE EOL NORMALIZATION OF
  tests/console/test_p6b0_real_cli_migration.py (LF), THEN
  B0_C2A_GIT_CLOSEOUT_2
```

---

## 12. CLAIM CEILING

```yaml
c2a_independently_reviewed: true
c2a_git_closeout_complete: false
c2a_closed: false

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

---

## 13. FRICTION_FEEDBACK (AGENTS.md rule 11)

```yaml
FRICTION_FEEDBACK:
  - class: EMH_PRODUCT
    item: >
      .gitattributes declares `*.py text eol=lf`, so on a Windows checkout with
      core.autocrlf=true a Python file authored with CRLF has DIFFERENT working-tree
      bytes and Git-blob bytes.  A hash-bound closeout that must prove
      "committed == reviewed" cannot do so for such a file, and the failure only
      appears at `git add` time — after the entire review and gate budget is spent.
    disposition: >
      machine-proven and blocking for THIS package; the smallest remedy is recorded
      in §7.  Not a product defect (the attribute is deliberate), but the workflow
      does not check the property early.  Recommendation: make a staged-blob ==
      working-tree-byte check a Step-0 precondition of every future closeout card,
      so an EOL conflict surfaces before construction, not after review.
  - class: EXECUTOR_SELF_ERROR
    item: >
      my first blob-identity probe compared `git hash-object` (filter applied)
      against a recomputed raw blob and reported a false "PRESERVED" for five files
      and an unexplained mismatch for the sixth, because I had not yet isolated
      which side applied the filter.
    disposition: >
      fixed in-round by computing both sides for every file and by probing a
      TEMPORARY index (real index verified clean before and after).  Disclosed
      because the first reading would have hidden the blocker.
  - class: ORCHESTRATION_TEMPLATE
    item: >
      the closeout card's STOP conditions cover "reviewed bytes drifted" but not
      "reviewed bytes cannot be stored unchanged".  A closeout can pass every frozen
      hash check and still be unable to satisfy its own proof obligation.
    disposition: >
      recorded so the next card can name the condition explicitly; the STOP verdict
      taken here follows the card's stated remedy (do not re-test and commit anyway)
      even though the literal STOP token for this shape did not exist.
```

---

## 14. DOSSIER IDENTITY

```yaml
path: docs/reviews/P6_B0_C2A_GIT_CLOSEOUT_1.md
sha256: measured over the finished file and reported by the executing task
self_reference_note: >
  A file cannot contain its own SHA-256.  Any consumer must re-measure it.
candidate_worktree_modified: false
scratch: C:\Users\Administrator\.emh-c2a-rereview-2\ (review harness, unchanged)
```
