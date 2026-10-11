# P6-B0 C2A — BOUNDED CORRECTION #2 (ANCHORED RECORD IDENTITY + LOCK LEASE RELEASE)

```yaml
task: TASK-EMH-P6-B0-C2A-WRITE-AUTHORITY-BOUNDED-CORRECTION-2
goal: GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1
type: BOUNDED_CORRECTION
mode: WORKTREE_CONSTRUCTION (no commit, no push, no EMH write)
baseline: {commit: 6c901edb382d00139e453f751f27c2731787858a, tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd}
authority:
  design: {path: docs/reviews/P6_B0_WRITE_AUTHORITY_CLOSURE_DESIGN_CORRECTION_1.md, sha256: 01E2E7B7C8F7CE649FC351AC7C3E0F401D8B75082C361BCB110171F2730EBE1C}
  review_1: {path: docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_REVIEW_1.md, sha256: 3EAE13081E57E9C331D21A7EFDD9AD8862B0BA1E463FFBADA79781E3F61D91AD}
  correction_1: {path: docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_1.md, sha256: D2D65C721D9455D3C067054E76917F5C1E1B1EF8B7EE554E8C62D2F1C231CF9F}
  re_review: {path: docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_1.md, sha256: 31DF49C1EB486C4814B042D75A34756232ACE74F4640F7A6023E82FF6CF7D33E, verdict: B0_C2A_INDEPENDENT_RE_REVIEW_FAIL}
human_ruling:
  C1_C2_C3: "fix record identity, especially the 8.3 fail-open when canonical is absent"
  C4: >
    the external-directory hard link must NOT be required to be refused.  It is an
    ordinary non-record write; the assertion becomes "authoritative selection.json
    remains untouched".  Add the control: an alias inside, or resolving into,
    record_root must be classified as the record and require capability + same-root
    lock.
  C5: "downgraded from a lock-leak blocker to a cleanup / error-taxonomy fix"
candidate_worktree: D:\Engineering-Memory-wt-p6-b0-v3-persistence-1
candidate_commits: 0
```

## 0. What the agent re-measured BEFORE building (grounds re-verified, not inherited)

```yaml
G1_confirmed_core: >
  on a root whose record does NOT exist, `atomic_record(<root>/SELECT~1.JSO, forged)`
  was ADMITTED with no capability and no lock, creating a literal SELECT~1.JSO
  (measured twice, in two different worlds).
G1_wording_corrected: >
  the re-review's phrase "the record is replaced and renamed away" was NOT
  reproduced here.  The five plain spellings are refused in every state by the
  spelling rule; only the 8.3 form escaped, and only while the canonical was
  absent.  No measurement in this workstream shows an existing valid record being
  replaced or renamed away.
G2_confirmed: "M09 (branch-1-only) and M11 (str() root compare) SURVIVED on a clean
  0-failure lab baseline; the earlier '9/9 killed' was computed against a BROADER
  M9 and a lab whose missing .git produced 3 phantom failures."
G3_confirmed_bounded: "a foreign-directory hard link was ADMITTED and the
  authoritative record's bytes were unchanged."
G4_REFUTED_AS_STATED: >
  "the writer lock is leaked when the region is finalised from a foreign context"
  is NOT reproducible.  Measured three ways: foreign `__exit__` -> lock held=false,
  lock file inactive, an independent CHILD PROCESS acquires it; GC finalisation in
  a foreign context -> same; a suspended never-exited region holds the lock by
  construction (that is what the original leak report measured).  The real defect is
  narrower: `reset(token)` raises a spurious ValueError to a caller whose cleanup
  otherwise succeeded, and in the GC shape Python prints "Exception ignored".
  Recorded as the reason C5 is a cleanup fix, per the human ruling.
```

## 1. The correction

```yaml
C1_ANCHOR_THE_DISCRIMINATOR:
  before: "reference record derived as `<path under test>.parent / RECORD`"
  after: >
    `_is_control_record_path(path, record_root=None)` anchors on the RECORD of a
    root; `record_root` defaults to the path's own parent, and `save()` passes
    `self.root` explicitly through the new keyword-only `record_root` argument of
    `atomic_record`.
C2_FAIL_CLOSED_WHEN_IDENTITY_IS_UNPROVABLE:
  after: >
    the two record-shaped rules are pure SPELLING and consult no filesystem state,
    so `same_file_identity` returning None for an absent canonical can no longer
    mean "not the record".  For non-record-shaped names None still means an
    ordinary file, which is what keeps the non-record writers working.
C3_REJECT_NON_CANONICAL_SPELLINGS:
  after: >
    `_win32_component()` folds case and strips the trailing dots/spaces Win32
    discards; `_short_name_family()` derives the 8.3 alias family of RECORD
    (`SELECT~1.JSO` .. `SELECT~9.JSO`); `_without_extended_prefix()` removes the
    `\\?\` / `\\?\UNC\` prefix; `_same_directory()` resolves a relative spelling
    against the process CWD and a junction/symlink alias by real identity.
  confinement: >
    both spelling rules are confined to the record's own root, so an unrelated
    directory's own `SELECT~n.JSO` stays an ordinary write when an explicit anchor
    is declared.
C4_TESTS: see section 3
C5_LOCK_LEASE_RELEASE:
  after: >
    `reset(token)` and `lock.release()` now run in the same frame, with the release
    in a non-skippable `finally`; a ValueError from a foreign-context finalisation
    is recognised as contextvar bookkeeping and neither surfaces nor delays the
    physical release.
```

Net product delta for this correction: `installation.py` grows from 66FF6807… (341
insertions) to the hash in section 5.

## 2. Closure evidence (fresh probe, real ACL world)

`c2a_correction2_probe.py` → `c2a_correction2_evidence.json`, run under
`C:\Users\Administrator\.emh-c2a-correction2-1` with real `path_guard` /
`assert_acl` / `WriterLock` / `MoveFileEx`; nothing inside the mechanism is
monkeypatched.

```yaml
G1_pristine_root_9_spellings: CLOSED
  selection.json / SELECTION.JSON / Selection.Json / "selection.json." /
  "selection.json " / "selection.json. " / SELECT~1.JSO / select~2.jso /
  SELECT~9.JSO  ->  all REFUSED CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED
  record_exists: false      dir_listing: ["artifacts"]   (NO decoy created)
  reader: null
G1_extended_prefix: CLOSED      G1_relative_spelling: CLOSED
G1_directory_alias_junction: CLOSED
G1_record_present_9_spellings: CLOSED   + the real GetShortPathName alias: REFUSED
  reader after: EMH_INSTALLATION_SELECTION_V1 / release_floor 1 (healthy)

C4_aliasing:
  alias INSIDE record_root (hard link, symlink)  -> REFUSED AUTHORITY_REQUIRED
  external-directory hard link                   -> ADMITTED, and:
      authoritative_bytes_unchanged: true
      authoritative_identity_unchanged: true
      authoritative_path_unchanged: true
      reader_unchanged: true
  root normalization (case-swapped spelling of the SAME root) -> ADMITTED
  foreign-root lock does not authorize                        -> REFUSED WITHOUT_LOCK

G4_C5:
  foreign-context finalisation -> no exception surfaced, held_after=false,
  lock file inactive, INDEPENDENT CHILD PROCESS: BUSY before -> ACQUIRED after

PRESERVED:
  sanctioned save() -> on-disk bytes == canonical recipe
  direct / getattr(__call__) / double getattr / partial / alias -> REFUSED
  __eq__-truthy forgery -> REFUSED
  capability without an owned lock -> REFUSED WITHOUT_LOCK
  non-record files (incarnation.json, controller-child.json, launch-intent.json,
  tunnel-generation.json) -> UNCHANGED
  spent lease (copy_context) -> REFUSED      foreign root -> REFUSED, bytes unchanged
  all four readers healthy at the end
```

## 3. Mutation matrix — 10/10 KILLED, 0 survivors

Lab: `c2a_mutation_lab2.py` → `c2a_mutation_results.json`, clean lab (the candidate
is copied INCLUDING `.git`, so the baseline is genuinely 0-failure), candidate
never mutated (`candidate_untouched: true`).

```yaml
kill_criterion: >
  a mutant must introduce a failure absent from the unmutated clean baseline, OR
  lose tests (a mutant that breaks collection produces no FAILED lines at all).
baseline: "397 passed, 1 skipped, 0 failed"
mutants:
  M09_branch1_name_compare_only            KILLED  new_failures=7
  M11_str_root_compare                     KILLED  new_failures=1
  M12_branch1_without_abspath              KILLED  new_failures=1
  M13_reset_without_guard                  KILLED  new_failures=1
  M14_drop_8_3_family_rule                 KILLED  new_failures=5
  M15_short_family_matches_any_directory   KILLED  new_failures=1
  M01_delete_capability_check              KILLED  new_failures=34
  M02_delete_ownership_check_in_save       KILLED  new_failures=1
  M07_atomic_record_without_lock           KILLED  new_failures=1
  M04_identity_to_equality                 KILLED  new_failures=1
survivors: []
```

### 3.1 Harness self-corrections during this round (disclosed, not hidden)

```yaml
S1_my_first_correction2_lab_reported_three_survivors:
  M09: real.  Root cause found: the first redesign made rule 1 (`path_key(path) ==
       path_key(canonical)`) redundant with the new canonical-component rule, so
       reverting rule 1 was observationally equivalent.  The design was changed to
       pure spelling rules, and M09 then died with 7 new failures.
  M12: real.  My tripwire used the DEFAULT anchor, where `_same_directory` compares
       the path's parent with itself and therefore proves nothing.  The test now
       declares `record_root=root` explicitly and neutralises identity, so only the
       path key can decide -- M12 then died.
  M15: real.  My confinement test asserted the wrong contract: with no explicit
       anchor EVERY directory is a potential record root, so refusing its
       SELECT~1.JSO is correct.  Two tests replaced it: confinement under a declared
       anchor, and "every directory is a potential record root" for the default.
S2_first_run_of_this_lab_had_a_dirty_baseline:
  cause: a newly added test failed, so `returncode != 0` could no longer be
         distinguished from a kill.  Fixed by repairing the test, not the criterion.
S3_criterion_hole_found_by_M13:
  the first M13 patch produced a syntax error, the suite collected 0 tests, and the
  mutant was reported SURVIVED.  The criterion now also treats a LOST-TEST count as
  a kill.
```

## 4. Test-suite changes

```yaml
tests/console/test_control_record_write_authority.py: 42 -> 62 tests
added:
  - test_record_spellings_are_refused_while_the_record_does_not_exist[6]   # kills M09
  - test_the_8_3_alias_family_is_refused_while_the_record_does_not_exist[3]
  - test_the_8_3_alias_family_is_a_spelling_rule_not_a_state_rule
  - test_a_relative_spelling_is_anchored_through_the_normalized_path_key   # kills M12
  - test_the_extended_length_prefix_cannot_be_used_to_respell_the_record
  - test_the_8_3_family_is_anchored_on_the_declared_record_root            # kills M15
  - test_every_directory_is_treated_as_a_potential_record_root
  - test_a_directory_alias_of_the_record_root_is_classified_as_the_record
  - test_an_alias_inside_the_record_root_is_classified_as_the_record       # C4 control
  - test_an_external_hard_link_write_leaves_the_authoritative_record_untouched
  - test_the_root_binding_compares_normalized_path_keys                     # kills M11
  - test_finalising_the_lock_region_from_a_foreign_context_raises_nothing   # kills M13
```

## 5. Suites and machine facts

```yaml
named_suites: "397 passed, 1 skipped"
  log: c2a_named_suites.log
related_scope: "pytest tests/console -> 1609 passed, 12 skipped, 26 subtests passed"
  log: c2a_tests_console_related.log
full_gate: NOT_RUN   # still PASS-gated on a product review PASS

candidate:
  head: 6c901edb382d00139e453f751f27c2731787858a
  head_tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd
  commits_ahead: 0
  git_status: "4 M + 2 ?? (same file set as correction #1)"
  sha256:
    console/console_runtime/installation.py: 0E0669EC66A6AB998C51203D873DB30D81CACB39A088B097D772901BD60F9D4A
    tests/console/test_control_record_write_authority.py: 787A69E7AC7F646ED7D956875A0947E2B96B7C7C8F769A5332D10E6FA9500205
    tests/console/test_candidate_store_write_fence.py: FBE60B15B0F2F82B8029C94B4D242BB1810FE49D7CA745AB0BF1CE849CD66765
    tests/console/test_candidate_store_maintenance.py: 77E188BF78DCCD122623C1D6C7BC155A75741A8628982A9702646612BB446566
    tests/console/test_installation_consistency.py: 035B6691FCB397ADA5C53D314088F6192F0CE9285B8C4D76841F59415DAF2120
    tests/console/test_p6b0_real_cli_migration.py: 82BB619D0D9D6494832B61BDFBD15DD95D51F2E525B6D8A44849C4B6A78777DF
production_integrity_unchanged:
  selection.json: 4F034E95BE74EA2B8277A7C16C2EFC3B35E07CFEA8615A4D9558FF406EE6D08E
  candidates.jsonl: 0DCAAE82770140B608FDC6529FF2B5671B59CD8A2972D6FF22392ABA7490FA1D
  commit: false
  push: false
  emh_write: false
  fuse_lifted: false
```

## 6. Claim ceiling after this correction

```yaml
C2A_MAY_CLAIM:
  - "one sanctioned writer, one capability-presenting persistence call site"
  - "a control-record write requires the exact module-private capability AND an
     owned, still-held lock whose root matches the declared record root"
  - "the record is recognized by anchored spelling -- case, trailing dot/space, the
     8.3 alias family, the \\?\ prefix, relative spellings -- INDEPENDENT of whether
     the record currently exists, plus real file identity for arbitrary-named aliases"
  - "an alias inside, or resolving into, the record root is classified as the record"
  - "identity that cannot be proven DENIES"
  - "finalising a lock region from a foreign execution context releases the physical
     lock and surfaces no spurious exception"
C2A_MUST_NOT_CLAIM:
  - "that an external-directory hard link to the record is REFUSED.  It is an
     ordinary write; the invariant is that the authoritative record's bytes,
     identity, path and readability are unchanged (measured)."
  - "absolute execution-context ownership"    # inert-but-not-revoked marker
  - "that module privacy is a security boundary"
  - "zero filesystem writes"                  # WriterLock leaves a 99-byte writer.lock
  - "request()/select() safety on a pristine V3"   # C2B
  - "any WriteIntent / policy-engine property"     # C2B (scope delta, human-accepted)
```

## 7. Residual items

```yaml
R1_inert_marker: "the marker value outlives the lease; every authorization point
   re-reads `held` and the root binding, so it grants nothing. Carried over from
   correction #1; the re-review ruled 'inert, not revoked' accurate and sufficient."
R2_module_privacy: "the sentinel is still reachable by getattr, but it is inert
   without an owned, root-bound lock."
R3_default_anchor: >
   with no explicit `record_root`, the anchor is the path's own parent, so a
   record-shaped spelling is refused in ANY directory.  That is the pre-existing
   contract for `selection.json` itself; the 8.3 family simply inherits it. Callers
   that know their root should pass `record_root` (the sanctioned writer does).
R4_pre_c2a_snapshot_absent: "still no byte snapshot of the C2A boundary; the D4
   provenance claim rests on three independent lines, not on a snapshot."
R5_request_select_v3: "DEFERRED_TO_C2B (unchanged)"
```

## 8. Mandated output block

```yaml
RESULT: B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2_PASS_CANDIDATE

GROUNDS_CLOSED:
  G1_state_dependent_fail_open: CLOSED     # 9 spellings x 2 states, no decoy created
  G2_mutation_survivors: CLOSED            # M09/M11/M12 all die on a clean baseline
  G3_identity_claim: RECAST                # external hard link = authoritative untouched
  G4_lock_lease: RECAST_AND_CLOSED         # no leak reproduced; spurious exception removed
  C5_cleanup_semantics: CLOSED

AGENT_SIDE_REVERSALS:
  earlier_9_of_9_killed: "WRONG (broader mutant + phantom lab failures)"
  earlier_G4_leak_confirmation: "WRONG (harness never exited the region)"
  earlier_review_1_section_4_5_rebuttal: "WITHDRAWN -- the outer finally does release"

MUTATION_TESTS:
  kill_criterion: "new failure absent from the clean unmutated baseline, or lost tests"
  mutants: 10
  killed: 10
  survivors: []

SUITES:
  named: "see c2a_named_suites.log"
  related: "see c2a_tests_console_related.log"
  full_gate: NOT_RUN

SCOPE_DELTA:
  accepted_by_human: true
  C2B_required: true

PRODUCTION_STATE_CHANGED: false
C2A_REVIEW_PASS: false
C2A_CLOSEOUT_AUTHORIZED: false
C2B_AUTHORIZED: false
NEXT_ACTION: B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2
```

### DOSSIER_IDENTITY

```yaml
path: docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2.md
sha256: measured over the finished file and reported by the executing task
self_reference_note: >
  A file cannot contain its own SHA-256. Any consumer must re-measure the file
  rather than trust an embedded copy.
```
