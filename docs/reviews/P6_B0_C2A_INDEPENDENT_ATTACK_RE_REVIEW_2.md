# P6-B0 C2A — INDEPENDENT ATTACK **RE-REVIEW** #2

```yaml
task: TASK-EMH-P6-B0-C2A-CORRECTION-2-INDEPENDENT-RE-REVIEW-1
goal: GOAL-EMH-P6-GENERATION-ROLLBACK-LIFECYCLE-1
type: INDEPENDENT_ATTACK_REVIEW
mode: READ_ONLY / ISOLATED_ATTACK_EXECUTION
protocol: docs/contracts/EMH_INDEPENDENT_ATTACK_REVIEW_PROTOCOL_V1.md (EMH_AP_V1)
upstream_result_declared: B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2_PASS_CANDIDATE
authority: >
  This document records machine measurements produced by this review.  It grants
  no write permission, is not Canonical, and does not authorize Git closeout,
  C2B, or P6-B implementation.
```

---

## 0. VERDICT FIRST

```yaml
RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS

C1_record_identity_anchored_to_record_root: PASS
C2_canonical_missing_cannot_fail_open:        PASS
C3_win32_short_name_and_spelling_aliases:     PASS (with one fail-closed residual)
C4_alias_root_identity_matrix:                PASS
C5_cross_context_cleanup:                     PASS (as "spurious exception removed")
G4:                                           SPURIOUS_CROSS_CONTEXT_CLEANUP_EXCEPTION_ONLY

PRIVATE_SENTINEL_TEST:                        KEEP (1 reference, refusal-only + change detector)
MUTATION:    baseline 454 passed / 0 failed;  9 killed,  2 survived (both provably non-permissive)
FULL_GATE:   1979 passed, 12 skipped, 0 failed, 6 warnings, exit 0

C2A_CLOSEOUT_AUTHORIZED: false
C2B_AUTHORIZED:          false
NEXT_ACTION:             B0_C2A_GIT_CLOSEOUT
```

**Why this is PASS and not FAIL.** Every ground the previous round failed on is
independently re-measured closed (the pre-correction 8.3 escape is *reproduced*
against the baseline implementation and then *refused* by the candidate), the
mandated prior survivors M09/M11/M12 all die on a clean 0-failure baseline, root
identity has **no false positive**, the full gate is green, and no threshold the
card names has been crossed. Two mutants survived, but they were adjudicated by
direct measurement to be **strictly non-permissive** (they can only over-refuse),
so the card's "any load-bearing mutant survived → FAIL" condition is not met. Two
real residuals are registered and neither is a C2A-boundary breach (§20).

---

## 1. STEP 0 — frozen identity (measured at START and at END)

### 1.1 Candidate identity

```yaml
worktree: D:\Engineering-Memory-wt-p6-b0-v3-persistence-1
head:     6c901edb382d00139e453f751f27c2731787858a
head_tree:1a00ba6065fb148a4265056d6564e7a1aceec1fd
console/console_runtime/installation.py: 0E0669EC66A6AB998C51203D873DB30D81CACB39A088B097D772901BD60F9D4A
tests/console/test_control_record_write_authority.py:
  787A69E7AC7F646ED7D956875A0947E2B96B7C7C8F769A5332D10E6FA9500205
commits_beyond_baseline: 0
staged_diff: empty
status: 4 M + 2 ??  (M installation.py, test_candidate_store_maintenance.py,
                      test_candidate_store_write_fence.py,
                      test_installation_consistency.py;
                      ?? test_control_record_write_authority.py,
                         test_p6b0_real_cli_migration.py)
START == END: true (re-hashed after the full gate; no drift)
review_scratch_inside_candidate: none
```

The two declared hashes match the task card exactly. The correction dossier
`docs/reviews/P6_B0_C2A_WRITE_AUTHORITY_BOUNDED_CORRECTION_2.md` re-measures to
`40E99CDFBA32B9F4BB7BC9A537C022116FE54FA52703A474D568CDC1A4858495` — equal to the
card. It lives in the **primary** repo, not in the candidate worktree; that is
where `docs/reviews/` artifacts of this package series live (the candidate has no
`docs/reviews/` entry for it, and none is claimed).

### 1.2 Production integrity (unchanged, before and after)

```yaml
selection.json:  4F034E95BE74EA2B8277A7C16C2EFC3B35E07CFEA8615A4D9558FF406EE6D08E
candidates.jsonl:0DCAAE82770140B608FDC6529FF2B5671B59CD8A2972D6FF22392ABA7490FA1D
primary_head:    c497f15895ef2578c10fad362429f4a050db7399
production_mutation: none
```

### 1.3 Isolation

All attack execution happened outside the candidate tree, in
`C:\Users\Administrator\.emh-c2a-rereview-2\` (harness `lib\`, mutation lab
`mutlab\`). The candidate was only ever *read* and *imported*. The mutation lab
operates on its own copy and re-verifies the candidate hash before and after
(`candidate_untouched: true`).

### 1.4 What I refused to inherit

The card forbids treating the builder's probe, mutation matrix or dossier verdict
as evidence. Accordingly: the builder's probe scripts and JSON were **not read**
as evidence; every ground below was re-derived from the candidate's own bytes or
from machine facts. The dossier was read only to learn *what was claimed wrong in
the previous round*, and every one of those claims is re-measured in §3–§8.

---

## 2. Method disclosure (EMH_AP_V1 Appendix D3 — mandatory false positives)

Three of my own expectations were wrong and are recorded, not hidden:

| # | my first expectation | machine truth | consequence |
|---|---|---|---|
| FP-1 | `SELECT~0.JSO`, `SELECT~10.JSO`, `SELECT~1.JS`, `SELECT~1.JSON` are 8.3 aliases of `selection.json` | False. Win32 8.3 aliases are numbered from `~1` and truncate the extension to 3 chars, so these name no file Win32 would alias to the record | my "ADMITTED" rows for them were a **harness expectation error**, not a finding. Correction: they are ordinary non-record writes and are correctly admitted. Recorded in `a1b_8_3_oracle.json`. |
| FP-2 | `\\?\UNC\<local path>` is a valid alias of a **local** path | False. Windows answers `WinError 53 找不到网络路径` for `\\?\UNC\C:\...`; the form is only meaningful for a real remote share, which does not exist on this host | the row is reclassified `NOT_CONSTRUCTIBLE_ON_THIS_HOST`, not a failure. Recorded in `a1c_diagnostics.py` (Q3c). |
| FP-3 | my first lab's restore check compared the lab copy against the **candidate** file | `Path.read_text/write_text` translates line endings (`os.linesep` on write), so the lab file legitimately differed by CRLF | the lab was repaired to patch **bytes** (`read_bytes`/`write_bytes`); all mutation results below come from the repaired lab. |
| FP-4 | `sys.unraisablehook` would observe the foreign-context generator finalisation | it observes nothing, because the product **catches** the `ValueError` inside its own `finally` | the claim was re-established by wrapping the real `reset` (§8), which is the only sound way to measure it. |

Also disclosed: my first two attack runs contained harness bugs (a wrong
`ctypes` `FindNextFileW` prototype, a stale `PYTHONPATH` for the baseline
reproducer). Both were repaired, and the repaired runs are the ones reported.

---

## 3. C1 / C2 / C3 — RECORD identity attack

**Invariant under test:** whether a path names the authoritative control RECORD
must not depend on whether the canonical file exists, and must not derive the
authority root from the tested path's own parent when an anchor is declared.

### 3.1 The pre-correction hole is *reproduced*, then *closed*

The card requires reproducing "canonical absent → 8.3 short-name write". I
reproduced the escape against the **baseline implementation** extracted from git
(`git show 6c901ed:console/console_runtime/installation.py`), never from the
candidate tree:

```yaml
baseline_has_correction2_rules: false   # no _short_name_family, no _win32_component
baseline_write_via_real_8_3_name:
  outcome: ADMITTED                     # no capability, no lock
  file_left_behind: the record's 8.3 entry
candidate_same_attack: InstallationError CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED
```

This is the Appendix D4 fix-refutation shape: the same attack that succeeded on
the parent implementation fails on the candidate.

### 3.2 The 8.3 oracle (independent, not the builder's)

`GetShortPathNameW`, component-walked, on a genuine long-component root:

```yaml
dir  short form  : C:\Users\Administrator\EMC535~1\diag\SHORTN~1
file short form  : ...\SHORTN~1\SELECT~1.JSO          # of selection.json
long .txt file   : ...\A-VERY~1.TXT                   # 8.3 minting is ACTIVE
fsutil 8dot3name : volume state 0 (8dot3 name creation is ENABLED)
NtfsDisable8dot3NameCreation = 0x2 (per-volume default)
```

So the correction's derived alias (`SELECT~1.JSO`) is exactly the alias the
filesystem actually mints at index 1. `_short_name_family()` is therefore correct
on this host, and the candidate refuses the OS-derived spelling:

```yaml
_is_control_record_path(<real 8.3>, root) = True
atomic_record(<real 8.3>, forged)          = CONTROL_RECORD_WRITE_AUTHORITY_REQUIRED
record bytes changed                       = False
extra directory entries                    = none
```

### 3.3 Full canonical-missing spelling matrix (declared anchor)

```yaml
REFUSED (correct):
  selection.json  SELECTION.JSON  Selection.Json  SeLeCtIoN.jSoN
  selection.json.  "selection.json "  "selection.json. "  selection.json..
  SELECT~1.JSO  select~2.jso  SELECT~9.JSO  Select~3.Jso
  "SELECT~4.jso."  "SELECT~1.JSO "
  \\?\<root>\selection.json     \\.\<root>\selection.json
  \\?\<root>\SELECT~1.JSO
  relative "selection.json" (cwd == root)      [4 relative/dot forms]
ADMITTED (correct, no authority claim):
  SELECT~0.JSO  SELECT~10.JSO  SELECT~1.JS  SELECT~1.JSON  SELECT~1.JSOX
  SELECT~A.JSO  SELECTIONX~1.JSO   (none is an alias of the record)
CONFINEMENT:
  unrelated directory's own SELECT~1.JSO + declared anchor -> ADMITTED (correct)
DEFAULT ANCHOR:
  every directory is a potential record root -> record-shaped names refused
```

`_is_control_record_path(<canonical>, None)` returns `True` even when the record
does not exist, with no filesystem consultation — that is C2, measured.

### 3.4 TOCTOU ruling (card §4.E)

```yaml
classification_TOCTOU:
  exploitable:                         true, but ONLY against the unguarded bare
                                       `atomic_record()` surface
  authoritative_record_can_be_changed: false
  production_reachable:                false
  reason: >
    `MoveFileEx(MOVEFILE_REPLACE_EXISTING|WRITE_THROUGH)` replaces the directory
    ENTRY it is handed; it never writes through a hard link.  Measured: hooking the
    classifier so the entry is replaced by a hard link to a foreign file before the
    final move makes the write land on the REPLACED entry and leaves the pre-flip
    object untouched.
```

The *directory-level* variant is real and I constructed it (§20 R6): with an
aggressive external swapper and no guard, 3 824 admitted bare `atomic_record`
calls had their temporary file moved through a junction into the record root
(one `ordinary-record.json` landed there; 3 attempts raised
`MoveFileEx ACCESS DENIED`). **The authoritative record's bytes, identity and path
were unchanged in every iteration.** This is not a C2A-boundary breach:
`_is_control_record_path` is a *name/identity* classifier, not a resolver, and
every production `atomic_record` call site is either record-name-disjoint or runs
inside `path_guard`. The sanctioned writer is doubly covered — §3.5.

### 3.5 Why the guarded surface cannot be redirected

Measured with the **real** `path_guard` and the **real** `WriterLock`:

```yaml
inside manager.locked():
  os.rename(root -> root-moved)          : BLOCKED (WinError 5)
  os.rename(root.parent -> ...)          : BLOCKED
  save()                                 : succeeded, record written
```

All nine production `atomic_record` call sites were enumerated
(`installation.py:2090, 2514, 3541, 4072, 4088, 4089, 4107, 4127, 4216`): the only
RECORD target is `2514` (`save()`), the rest write `gateway-stop.request`,
`launch-intent.json`, `incarnation.json`, `controller-child.json` — names disjoint
from `selection.json`. Exactly one site presents the capability, matching the
file's own AST change detector.

---

## 4. External hardlink — the corrected invariant (card §5)

The card forbids asserting "external hardlink must be REFUSED". Measured:

```yaml
external_hardlink_write:
  may_be_admitted: true            # ADMITTED (it is an ordinary non-record write)
authoritative_selection_json:
  bytes_changed:    false
  identity_changed: false          # (st_ino, st_dev) unchanged
  path_changed:     false
  read_result_changed: false       # manager.read() identical before and after
```

Control that the boundary did **not** diffuse: an arbitrary-named **hard link or
symlink inside the record root** is classified as the record
(`same_file_identity(link, record) is True`) and is refused for both the authority
and the lock reason — recorded bytes unchanged.

Mechanism, measured not argued: `os.link(record, link)` then
`MoveFileEx(tmp, link, REPLACE_EXISTING)` **replaces the directory entry**; the
original inode keeps its bytes and its name. That is why "refuse every alias that
ever shared an inode" is the wrong contract, and the correction's contract is the
right one.

---

## 5. ROOT_IDENTITY (card §6)

```yaml
ROOT_IDENTITY:
  false_positive_same_root: NONE
  false_negative_same_root: NONE (for every spelling whose resolution is
                                  well-defined against the process CWD)
```

Every attack shape was run and produced the same verdict — spellings of root A
are same-root as A and **never** same-root as a distinct root B:

```yaml
case-swapped A          key=True  ident=True   A=True  B=False
trailing dot on A       key=True  ident=True   A=True  B=False
trailing space on A     key=True  ident=True   A=True  B=False
A\.                     key=True  ident=True   A=True  B=False
A\..\<A.name>           key=True  ident=True   A=True  B=False
\\?\A                   key=False ident=True   A=True  B=False
\\.\A                   key=False ident=True   A=True  B=False
slash-mixed A           key=True  ident=True   A=True  B=False
junction alias of A     ident=True              A=True  (true positive)
```

Authorization consequence, measured: holding **A's** lock and calling
`B.save(forged)` raises `CONTROL_RECORD_WRITE_WITHOUT_LOCK` and B's bytes are
unchanged. A lock on a junction alias authorizes the target only because they are
the same directory, and does **not** authorize an unrelated root.

The only "FAIL" my matrix produced was my own harness assumption:
`Path("root-a-actual-path")` — a bare relative spelling — is not the root when
the CWD is not its parent. That is the documented contract ("a relative spelling
resolves against the process CWD"), and the relative forms that *do* resolve to
the root were measured REFUSED in §3.3. Recorded as FP-5 rather than a finding.

```yaml
false_positive_harness_sensitivity: PROVEN
  # forcing same_file_identity -> True makes _same_directory(B, A) return True,
  # i.e. this harness WOULD have seen a false positive had one existed.
lock_root_binding: normalized path key, not raw str()
  # key=True while str()=False on the same object: the M11 mutant is a real
  # regression and is killed by the suite
```

---

## 6. LOCK_OWNERSHIP (card §7)

Correct semantics = `lock object exists` **AND** `lock.held == true` **AND**
`lock.data_dir` is the same record root. Measured matrix:

| case | expected | observed |
|---|---|---|
| own lock + same root | admitted | **ADMITTED** (positive control) |
| no lock | refused | `CONTROL_RECORD_WRITE_WITHOUT_LOCK` |
| foreign **process** holds the lock | refused | `WITHOUT_LOCK`; nested `locked()` → `WriterAlreadyActiveError` (no preemption) |
| foreign **thread** holds the lock | refused | `WITHOUT_LOCK` |
| sibling thread inside my own region | refused | `WITHOUT_LOCK` (ContextVar does not cross threads) |
| own root A lock used for root B | refused | `WITHOUT_LOCK`, B bytes unchanged |
| expired lease (`copy_context`) | refused | `WITHOUT_LOCK` |
| copy of a **live** lease replayed while held | admitted (it is the real owner) | `ADMITTED` |
| asyncio task created in the region, awaited after release | refused | `WITHOUT_LOCK` |
| `run_in_executor` / `to_thread` **inside** the region | admitted (context copy of a live lease) | `ADMITTED` |
| `to_thread` **after** release | refused | `WITHOUT_LOCK` |
| `ExitStack` inside / after close | admitted / refused | `ADMITTED` / `WITHOUT_LOCK` |
| generator finalised by GC | lock released | `held == False` |

One earlier `ADMITTED` for the asyncio case (`a4_lock_ownership.json`) was
**resolved as a harness artifact** in `a4b`/`a4c`: the nested task was awaited
*while the region was still open*, so its `held` was legitimately `True`. With the
await moved after the region closes, the verdict is `WITHOUT_LOCK` — reproduced in
the clean instrumented run.

---

## 7. G4 / C5 — INDEPENDENT RULING (card §8)

```yaml
G4_CLASSIFICATION: SPURIOUS_CROSS_CONTEXT_CLEANUP_EXCEPTION_ONLY
```

Not inherited from either party. Measured per shape with four independent facts —
`reset_exception` (by wrapping the **real** `reset`), `lock_object_held`,
`writer_lock_active` (the OS reading the locked byte), and
`independent_subprocess_acquire` (a separate process actually taking the lock):

| shape | reset | lock.held after | writer_lock_active | subprocess acquire |
|---|---|---|---|---|
| same-context exit (control) | OK ×1 | False | False | **true** |
| **A** foreign context `__exit__` | **ValueError ×1**, no exception surfaced | False | False | **true** |
| **B** generator GC in the creating context | OK ×1 | False | False | **true** |
| **B2** generator closed from a foreign thread | **ValueError ×1** | False | False | **true** |
| **C** scope genuinely stays open | — | **True** | True | **false (WriterAlreadyActiveError)** |
| **C** then exited in its own context | OK ×1 | False | False | **true** |
| **E** `ExitStack.close()` | OK ×1 | False | False | **true** |
| **D** asyncio after release | OK | False | False | **true** |

```yaml
physical_lock_released:  true in EVERY shape that exits (including the foreign
                         context shapes)
subprocess_reacquire:    true in every shape that exits; false only while a scope
                         is still genuinely open (shape C), which is ownership,
                         not a leak
cleanup_exception:       the product's own reset(token) DOES raise ValueError in
                         the foreign-context shapes (2 observed of 2), and the
                         correction SUPPRESSES it; no exception reaches the caller
                         and none is printed
```

**Ruling.** The previous round's "cross-context finalise → physical lock leak →
subprocess BUSY" is **not reproducible** in any shape I could construct; the shape
that *does* leave the lock held is a region that was never exited, which is the
lock working as designed. C5 is therefore confirmed in exactly its narrowed form:

> C5 eliminates the spurious finalize exception while preserving guaranteed
> physical lock release.

It must **not** be described as "fixed a lock leak" — there was no leak, and the
claim ceiling in the dossier already says so correctly.

---

## 8. PRIVATE_SENTINEL_TEST ruling (card §9)

```yaml
PRIVATE_SENTINEL_TEST:
  references_count: 1
  location: tests/console/test_control_record_write_authority.py:737
  purpose: >
    read the module-private sentinel to assert a REFUSAL — (a) capability without
    an owned lock must raise CONTROL_RECORD_WRITE_WITHOUT_LOCK and write nothing;
    (b) with a real `manager.locked()` region the same capability IS admitted
    (the negative/positive pair pins the lock requirement itself).
  acceptable_whitebox_security_test: true
  must_remove: false
  ruling: KEEP
```

The four minimum conditions are all met, each measured:

```yaml
refusal_only:            true   # the FIRST assertion is the refusal; the second
                                # use is inside a real locked() region
not_a_fixture_writer:    partially — see below
not_a_public_interface:  true   # nothing is exported, no product change
independent_security_value: true # mutant X4 (guard the finally that releases the
                                # lock) was KILLED with exactly 1 new failure; the
                                # sentinel-lock test is the tripwire for the
                                # lock-requirement itself
change_detector_holds:   true   # test_only_one_test_site_couples_to_the_private_
                                # capability asserts len(hits) == 1; my own whole-
                                # tree grep found exactly 1 reference
```

Honest qualification (not a FAIL): line 743 *does* use the capability as a
fixture to persist a record after taking a real lock. It is nevertheless not a
manufactured green — it cannot be used to bypass anything, because (i) it accepts
the real lock requirement, and (ii) X6 (`identity is None → True`), X7 (default
anchor → CWD) and X4 (skip the guaranteed release) are all killed by other tests,
so the file is not carrying the suite. The card's "must not be used as a fixture
writer" condition is therefore met in substance (it cannot *write without
authority*) but not in the strictest literal reading; recorded as R3.

---

## 9. MUTATION (card §10)

```yaml
MUTATION:
  baseline:
    lab: clean copy of the candidate including .git
    collected: 455
    passed: 454
    skipped: 1
    failed: 0
    exit: 0
  own_mutants: 8 (X1..X8), all aimed at Correction #2's NEW code
  prior_survivors_revalidated: [M09, M11, M12]
  killed: 9
  survived: 2
  criterion: >
    KILLED iff the mutant introduces at least one distinct FAILED/ERROR test id
    absent from the unmutated clean baseline, OR it loses collected tests
    (collection loss), OR the mutant breaks collection.  Never `returncode != 0`.
```

| mutant | intent | verdict | new failures |
|---|---|---|---|
| X1 `range(1,10)` → `range(1,5)` | narrow the 8.3 family | **KILLED** | 2 |
| X2 drop `rstrip(". ")` from `_win32_component` | case-only component rule | **KILLED** | 3 |
| X3 `bare = Path(path)` (no `\?\` strip) | disable extended-prefix handling | **SURVIVED** | 0 |
| X4 `except BaseException: raise` around the reset | skip the guaranteed release | **KILLED** | 1 |
| X5 remove the 8.3-fit guard in `_short_name_family` | mint `~N` for short names | **SURVIVED** | 0 |
| X6 `identity is None → True` | treat unprovable identity as the record | **KILLED** | 41 |
| X7 default anchor → `os.getcwd()` | anchor on the CWD | **KILLED** | 33 |
| X8 prefix `[:6]` → `[:9]` | wrong 8.3 prefix length | **KILLED** | 5 |
| M09 branch-1 made state-dependent | prior survivor | **KILLED** | 23 |
| M11 `str()` root compare | prior survivor | **KILLED** | 1 |
| M12 abspath compare instead of anchored identity | prior survivor | **KILLED** | 1 |

Harness facts: `candidate_untouched: true`; the lab restores byte-exact
(`read_bytes`/`write_bytes`) and re-verifies the candidate hash after every mutant;
logs in `mutants/*.log`, results in `mutants/mutation_results.json`.

### 9.1 Adjudication of the two survivors (measured, not argued)

Both were loaded in isolation and compared with the canonical module:

```yaml
X3:
  is_more_permissive: false
  permissive_cases: []
  reason: >
    on this host `os.path.normcase(os.path.abspath(...))` collapses the extended
    prefix too (lower-cases the whole drive-letter form), so the strip is
    observationally redundant for the `_same_directory` key comparison.  It is
    needed only for a spelling whose bare path key CANNOT normalize (e.g. a
    short-named root reached through `\\?\`), which this host does not produce.
X5:
  is_more_permissive: false
  behaviour_changes_on_short_names: 0
  reason: >
    `_short_name_family("a.json")` is the empty set even with the guard removed
    (the prefix length is 1), so the mutant is semantically a no-op for every name
    the suite ever passes.  Removing the guard can only ever ADD members to a
    refusal set.
  direction_check: a wider family can only turn ADMITTED into REFUSED
  canonical_write_still_refused: true
```

Neither survivor makes the product more permissive; both are on the refuse
direction; the canonical write is still refused under both. They are therefore
**non-load-bearing** and the card's FAIL condition is not triggered. They are
registered as test-coverage gaps (R1, R2), not as security defects.

---

## 10. TEST-QUALITY / GREEN-MANUFACTURING AUDIT (card §11)

AST-level diff of every changed/added test file against the baseline commit:

| file | deleted tests | added skips/xfails | asserts Δ | monkeypatch Δ |
|---|---|---|---|---|
| test_control_record_write_authority.py | new file | — | — | — |
| test_candidate_store_maintenance.py | 0 | 0 | 0 | 0 |
| test_candidate_store_write_fence.py | 0 | 0 | 0 | 0 |
| test_installation_consistency.py | 0 | 0 | **+1** | +1 |
| test_p6b0_real_cli_migration.py | new file | — | — | — |

No test was deleted. No skip or xfail was added to accommodate the correction. The
only `monkeypatch` addition is the `path_guard → nullcontext()` needed so the
real-ACL stop-request test can run on a pytest tmp path. The three test changes are
**setup adaptations** — replacing out-of-region `manager.save(record)` calls with
either `plant()`/`save_control()` helpers (which open a genuine
`Installation.locked()` region) or an explicit `with manager.locked():` — never
weakened assertions. The `atomic` shim in `test_installation_consistency.py` now
forwards `**kwargs`, which is strictly *more* faithful than before (the real
guarded function still performs the check), not less.

**Tripwire honesty.** The card asks specifically whether a tripwire compares a
default anchor with itself. Measured with a line-coverage tracer
(`console_runtime/installation.py` instrumented through `PYTHONPATH`, candidate
untouched):

```yaml
test_the_directory_anchor_is_key_based_even_when_identity_cannot_help:
  same_file_identity called (line 598 or 638) : NO
  refused via                                  : rule 1 (line 633-634)
  verdict: sound invariant, NOT a self-compare
test_a_relative_spelling_is_anchored_through_the_normalized_path_key:
  declares record_root=root explicitly          : YES  -> not a self-compare; this
                                                 is the test that kills M12
test_identity_that_cannot_be_proven_denies:
  same_file_identity called (line 638)          : NO   -> see FALSE POSITIVE below
```

**FALSE POSITIVE (mandatory disclosure).** `test_identity_that_cannot_be_proven_denies`
is **not** a self-compare (its target `not-the-record.json` has a different parent
key than the record), and it does assert a real contract: a record-shaped name is
denied when identity cannot be established, and nothing is created. But its
*docstring* claims the identity probe is reached; it is not. The refusal comes from
`_same_directory`'s own exception branch, so an `unprovable` that raised a totally
different exception would still pass. The test is sound but **misnamed** — recorded
as R4 (wording), not as a green-manufacturing finding. The fail-closed direction
itself is independently proven in §11.

**No product internals are mocked in the mechanism under test.** The only
monkeypatches are (a) the host ACL guard (`current_sid`, `path_guard`) in the
`tmp_path` worlds, which is disclosed in the fixture docstring, and (b)
`writer_lock_active` in one consistency test. Capability identity, lock ownership,
root binding and the atomic replace all run for real.

**No test forges ownership.** A whole-tree grep found exactly one reference to the
private capability and exactly one read of `_CONTROL_LOCK_OWNED` (pure
observation). No test sets a private ownership ContextVar.

**Real-ACL provenance is sound.** `test_p6b0_real_cli_migration.py` drives the real
CLI through a location that genuinely passes the real `path_guard`/`assert_acl`
(`~/.emh-qualification`, verified by me) and **skips** rather than silently passing
when no qualified location exists. `_g1_protected_control` requires an explicit
`EMH_G1_TEST_ROOT` and creates its world with the real `protect_new_directory`.

**Contract agreement.** The new tests assert exactly the product's stated contract
(record identity by anchored spelling + real identity; capability AND owned
same-root lock; external hard link ordinary; cleanup surfaces nothing).

---

## 11. C2A CORE REGRESSION (card §12)

```yaml
runtime_capability.direct_record_write_without_capability:  refused (AUTHORITY_REQUIRED)
  also refused for: getattr(__call__), double-getattr, functools.partial, alias,
                    __eq__-truthy forgery, deepcopy, same-type, repr, True
capability_without_lock:                                    refused (WITHOUT_LOCK)
capability_with_foreign_root_lock:                          refused (WITHOUT_LOCK)
capability_with_same_root_owned_lock:                       admitted
  (my own A-series + the candidate suite both measure this; measured again in A9)
save.sole_sanctioned_RECORD_writer:                         true
  # exactly one capability-presenting site (line 2514); the other 8 atomic_record
  # sites target disjoint names
save_binding.delegates_to_save:                             true
non_record_atomic_records.behavior_unchanged:               true
  # incarnation.json / controller-child.json / launch-intent.json /
  # tunnel-generation.json all persist without a capability
CAS.preserved:                                              true
  # raw-byte digest CAS: stale digest -> CONTROL_DIGEST_CONFLICT; authority
  # outranks content (WITHOUT_LOCK wins over a stale digest)
```

Fail-closed direction, measured with a proven-sensitive patch (§2 FP-4 fix):

```yaml
same_file_identity always False  -> unrelated dir is NOT the root; ordinary name
                                    ADMITTED; record name REFUSED
same_file_identity raises WinErr -> unrelated dir IS treated as the root (deny);
                                    ordinary name REFUSED  (over-refusal, safe)
same_file_identity raises OSError-> identical over-refusal
same_file_identity returns None  -> record-shaped name still REFUSED (spelling rule)
```

---

## 12. SCOPE DELTA (card §13)

```yaml
SCOPE_DELTA:
  acceptable_for_C2A: true
  mandatory_for_C2B: [WriteIntent, transition_policy_engine, transition_matrix,
                      save_intent_annotation, C2B_writer_adaptation]
  measured_absent:
    WriteIntent: 0 hits    write_intent: 0 hits
    transition_policy: 0   transition_matrix: 0
    save_intent / SAVE_INTENT: 0     policy_engine: 0
  conclusion: >
    the C2A boundary stands on its own: one writer, one capability, one
    same-root-owned lock, state-independent identity.  The missing C2B artifacts
    are correctly NOT part of this claim and do not fail C2A.
```

---

## 13. FULL GATE (card §14–15)

Product review PASSED first, so the full gate was allowed to run. Qualified roots
were created with the product's own `protect_new_directory` (the HANDOFF note that
no qualified directory exists on this host was **stale**):

```yaml
EMH_G1_TEST_ROOT: C:\Users\Administrator\.emh-g1-testroot   (assert_acl PASS, path_guard PASS)
EMH_SC_TEST_ROOT: C:\Users\Administrator\.emh-sc-testroot   (assert_acl PASS, path_guard PASS)
command: tools/run_tests.ps1 -Python D:\Engineering-Memory\.venv\Scripts\python.exe -Suite full
```

```yaml
FULL_GATE:
  ingestion_unittest:  "Ran 251 tests ... OK"
  runtime_unittest:    "Ran 289 tests ... OK"
  pytest_collected:    1991
  pytest_passed:       1979
  pytest_skipped:      12
  pytest_failed:       0
  warnings:            6   (StarletteDeprecationWarning, IncompleteFieldDefinitionWarning,
                           4x DeprecationWarning: streamable_http_client)
  schema_validator:    "VALID 31/31 PASS, INVALID 30/30 REJECTED, RESULT: ALL GREEN"
  goal0_validator:     "CHECKS: 28 passed=28 failed=0"
  goal0_readmodel:     "READMODEL_RELEASE_VALIDATION pass: true"
  cli_help_checks:     pass (emh --help, emh material-batch --help)
  exit_code:           0
  raw_log_path:        C:\Users\Administrator\.emh-c2a-rereview-2\full_gate_raw.log
  raw_log_sha256:      3926EF137FD2D7E10360033DE7223826ED9CCE1A9C544AB0E3731538CE0B707B
  raw_log_bytes:       42575
```

Note for the record: the 12 pytest skips and the 1 lab-baseline skip are
platform-conditional (`PLATFORM_8_3_SHORT_NAMES_UNAVAILABLE` was **not** hit —
8.3 names exist here; the skips are the ACL-qualification-conditional and other
pre-existing guards). No test was newly skipped by this correction.

---

## 14. EMH_AP_V1 — BINDINGS

```yaml
BINDINGS:
  exact_range:
    base_exclusive: null      # this is a WORKTREE review: 0 commits beyond baseline
    head_inclusive: 6c901edb382d00139e453f751f27c2731787858a
    expected_tree:  1a00ba6065fb148a4265056d6564e7a1aceec1fd
    frozen_files:
      console/console_runtime/installation.py: 0E0669EC...
      tests/console/test_control_record_write_authority.py: 787A69E7...
  poison_targets: []          # see POISON_PROBE below -- NOT_APPLICABLE, stated
  control_flip:
    - {field: classification_decision, before: "not the record", after: "entry
       replaced by a hard link to a foreign file", expected_abort_point: "the
       replaced entry, never the pre-flip object", observed: "as expected"}
    - {field: target_directory, before: "caller's directory", after: "junction to
       the record root", expected_abort_point: "n/a (no guard on the bare
       surface)", observed: "redirect possible; authoritative record unchanged"}
  host_isolation_probes: [candidate worktree never written, Installation.read
                          (primary repo only), scratch outside the candidate]
  ground_truth_reruns:
    - {command: "git -C <wt> rev-parse HEAD; rev-list --count base..HEAD",
       expected: "6c901ed..., 0"}
    - {command: "sha256 of the two frozen files", expected: "matches the card"}
    - {command: "GetShortPathNameW on the record path",
       expected: "SELECT~1.JSO (8.3 minting active)"}
    - {command: "tools/run_tests.ps1 -Suite full", expected: "exit 0"}
  red_classification: []
  fix_refutation: >
    the same 8.3 attack that is ADMITTED by the baseline implementation
    (git show 6c901ed:<installation.py>) is REFUSED by the candidate; the same
    attack that is ADMITTED by the baseline on a record-present root is REFUSED
    too.  Grounds re-measured, not inherited.
```

```yaml
POISON_PROBE: NOT_APPLICABLE_AND_STATED
  reason: >
    this card's subject is a write-authority guard whose evidence is a REFUSAL and
    a byte comparison, not a test-coverage claim.  No "is this test really
    executed" question decides the verdict: every ground is measured on the real
    product surface in my own harness, and §10 additionally used a line-coverage
    tracer to answer the one coverage question the card does ask (whether the
    identity fallback is really reached).  I therefore do not claim Appendix A
    coverage; I state its absence instead of faking it.
CONTROL_FLIP: measured, see §3.4 (two flips; neither changes the authoritative record)
HOST_ISOLATION: ISOLATED
  # candidate tree never written; scratch, lab and logs live under
  # C:\Users\Administrator\.emh-c2a-rereview-2\; production files re-hashed at END
FALSE_POSITIVE: FP-1..FP-5, all in §2 and §10 (disclosed, corrected)
RED_CLASSIFICATION: []
NON_BLOCKING_FINDINGS: R1..R6, §20
MUTATIONS: §9 (9 killed / 2 survived, both adjudicated non-permissive)
GIT_STATUS: candidate 4 M + 2 ??, 0 commits, staged empty; production untouched
```

---

## 15. Claims I could NOT reproduce, and claims I falsified

```yaml
FALSIFIED (machine-measured):
  - "cross-context finalisation physically leaks the writer lock":
      NOT REPRODUCED in 6 shapes (A, A2, B, B2, D, E) -> §7
  - "SELECT~0.JSO / SELECT~10.JSO / SELECT~1.JS / SELECT~1.JSON are record
     aliases that escape": FALSE (my own FP-1)
  - "the identity probe decides test_identity_that_cannot_be_proven_denies":
     FALSE on this host (the directory exception branch decides first) -> §10
NOT REPRODUCED:
  - "\\?\UNC\<local path> as a record spelling": the form is not constructible
    for a local path on this host (WinError 53)
  - a genuine natural-win TOCTOU on the AUTHORITATIVE record: not reachable,
    because save() holds path_guard and MoveFileEx replaces entries
REPRODUCED EXACTLY AS CLAIMED:
  - canonical-missing + real 8.3 short name is refused and creates nothing
  - external-directory hard link is admitted and leaves the record untouched
  - an alias inside the record root is classified as the record and refused
  - M09 / M11 / M12 all die on a clean 0-failure baseline
```

---

## 16. Residuals (registered, non-blocking)

```yaml
R1_8_3_family_is_bounded_heuristic:
  finding: >
    under real collision pressure NTFS switches from `~N` to a hash form
    (`selection.json` -> `SE2897~1.JSO` once four `SELECT*.json` entries exist),
    which is outside the hardcoded `SELECT~1..9` family.
  why_non_blocking: >
    with the canonical present, `same_file_identity` classifies the hash-form alias
    as the record and the write is REFUSED (measured).  With the canonical absent,
    constructing the collision pressure requires direct write access to the record
    root, which is already outside the guard's threat model ("stops an ordinary
    future writer").  Direction is therefore not a breach.
  action_for_C2B: consider deriving the family from the live directory or dropping
    the family rule in favour of a state-independent identity anchor.
R2_two_mutants_have_no_regression_test:
  finding: X3 (`\\?\` strip) and X5 (8.3-fit guard) survive the suite.
  why_non_blocking: both are provably non-permissive (§9.1) and non-observable on
    this host.
  action: add one test per mutant (a short-named-root `\\?\` spelling; a
    record-shaped ordinary name) so the next round's criterion has no free pass.
R3_sentinel_test_second_use_is_a_fixture:
  finding: the single private-sentinel test also persists a record after taking a
    real lock.
  why_non_blocking: it cannot bypass authority and the surrounding suite carries
    the guard (X4/X6/X7 all killed elsewhere).  Ruling is KEEP (§8).
R4_misnamed_test:
  finding: `test_identity_that_cannot_be_proven_denies` does not reach the identity
    probe; the refusal comes from `_same_directory`'s exception branch.
  why_non_blocking: the assertion is sound and the property itself is proven in §11.
  action: reword the docstring/name, or force the identity branch with a
    non-record-shaped name in a foreign directory plus a record_root anchor.
R5_unc_extended_form_uncovered:
  finding: no test covers `\\?\UNC\`; on this host it is not constructible for a
    local path.
  why_non_blocking: `_without_extended_prefix` handles it correctly by
    construction; observable only against a real remote share.
R6_bare_atomic_record_is_not_toctou_hardened:
  finding: with an external directory swapper and NO guard, a bare
    `atomic_record(<dir>/<name>, body)` can have its temporary file moved through a
    junction into the record root (measured: 3824 admitted, 1 foreign
    `ordinary-record.json` landed, 3 MoveFileEx ACCESS DENIED).  The authoritative
    record is byte-identical throughout.
  why_non_blocking: >
    requires (a) the power to swap a directory and (b) the product not holding a
    guard.  No production call site has both: save() writes the canonical only,
    and every other site is name-disjoint and/or runs inside path_guard.
  action_for_C2B: if the C2A guard is ever asked to carry resolution rather than
    classification, re-open this as a first-class ground.
```

---

## 17. MANDATED OUTPUT BLOCK

```yaml
RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS

GIT_IDENTITY:
  head: 6c901edb382d00139e453f751f27c2731787858a
  head_tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd
  commits_beyond_baseline: 0
  staged_diff: empty
  frozen_hashes_match_card: true
  start_equals_end: true

DIFF_SCOPE:
  production: console/console_runtime/installation.py (+446)
  tests_modified: test_candidate_store_maintenance.py, test_candidate_store_write_fence.py,
                  test_installation_consistency.py
  tests_added: test_control_record_write_authority.py, test_p6b0_real_cli_migration.py
  production_atomic_record_sites: 10 (1 record, 9 disjoint)
  capability_presenting_sites: 1

C1_C2_C3_RECORD_IDENTITY:
  canonical_missing: PASS
    # 12 record-shaped spellings + 4 relative forms + \\?\ + \\.\ + real 8.3 all
    # REFUSED with no decoy created; baseline hole reproduced then closed
  short_name: PASS
    # GetShortPathNameW = SELECT~1.JSO; guard refuses it; alias survives a replace
    # (SELECT~2.JSO after), so an alias-based rule stays sound
  extended_path: PASS
    # \\?\ and \\.\ both refused via the spelling rule; \\?\UNC\ NOT_CONSTRUCTIBLE
    # for a local path on this host
  root_alias: PASS
    # junction and symlink aliases of the record root refused with the canonical
    # both ABSENT and PRESENT
  TOCTOU:
    classification_TOCTOU:
      exploitable: true (bare unguarded atomic_record only)
      authoritative_record_can_be_changed: false
      reason: >
        MoveFileEx replaces the directory entry it is given; save() also holds
        path_guard, which blocks renaming the root (measured WinError 5).  A
        directory-level redirect was constructed and never touched the record.
      production_reachable: false

EXTERNAL_HARDLINK:
  admitted: true
  authoritative_record_unchanged:
    bytes: true   identity: true   path: true   reader: true
  classification: >
    ordinary non-record write; an alias INSIDE or resolving INTO record_root is
    classified as the record and refused (control measured)

ROOT_IDENTITY:
  false_positive_same_root: NONE
  false_negative_same_root: NONE
  harness_sensitivity: PROVEN (forced identity=True produces the false positive)
  foreign_root_lock_authorizes_other_root: false (measured, bytes unchanged)

LOCK_OWNERSHIP:
  rule_enforced: lock object AND lock.held AND same normalised record root
  own_lock_same_root: ADMITTED
  no_lock: REFUSED            foreign_process: REFUSED (+ no preemption)
  foreign_thread: REFUSED     sibling_thread_in_own_region: REFUSED
  foreign_root: REFUSED       expired_lease_copy_context: REFUSED
  live_lease_copy_replayed: ADMITTED (real ownership)
  asyncio_task_after_release: REFUSED
  executor_to_thread_inside: ADMITTED   after_release: REFUSED
  ExitStack: ADMITTED inside / REFUSED after
  generator_finalisation: lock released

G4_C5_RULING:
  classification: SPURIOUS_CROSS_CONTEXT_CLEANUP_EXCEPTION_ONLY
  evidence: >
    reset wrapped on the real object: same-context exit -> reset OK; foreign-exit
    and foreign-thread generator close -> reset raises ValueError, 2 of 2 observed.
    No exception reaches the caller and none is printed.
  physical_lock_released: true (every exiting shape; lock.held False,
    writer_lock_active False)
  subprocess_reacquire: true (independent process acquires in every exiting shape;
    false only while a scope is genuinely still open)
  cleanup_exception: suppressed; the previous "physical lock leak" is NOT
    reproducible in any shape I could construct

PRIVATE_SENTINEL_TEST:
  ruling: KEEP
  reference_count: 1 (tests/console/test_control_record_write_authority.py:737)
  conditions_met: refusal-only assertion, not a public interface, independent
    security value (X4 killed with 1 new failure), change detector pins count==1
  qualification: the second use persists a record under a real lock; it cannot
    bypass authority (R3)

MUTATION:
  baseline: 455 collected / 454 passed / 1 skipped / 0 failed (clean)
  own_mutants: 8 (X1..X8)
  prior_survivors: M09 KILLED (23), M11 KILLED (1), M12 KILLED (1)
  killed: 9   survived: 2 (X3, X5)
  criterion: new distinct FAILED/ERROR ids absent from the clean baseline, OR
    collected-test loss; never bare returncode
  survivor_adjudication: both provably non-permissive and non-observable on this
    host; canonical write still refused under both -> not load-bearing -> not FAIL

TEST_QUALITY_AUDIT:
  deleted_tests: 0   added_skips: 0   added_xfails: 0
  asserts_delta: +1  monkeypatch_delta: +1 (host ACL guard only)
  tripwire_self_compare: none found
  fail_closed_branch_reached: yes (proven by patch sensitivity)
  capability_mocked: no   ownership_contextvar_forged: no
  real_acl_tests_provenance: sound (path_guard/assert_acl qualified, skip not pass)
  false_positive_disclosed: test_identity_that_cannot_be_proven_denies is misnamed
    (identity probe not reached) -- R4

C2A_CORE:
  runtime_capability: refused without capability (10 forgery shapes)
  sole_writer: true (1 capability-presenting site)
  lock_ownership: capability without lock / with foreign-root lock -> refused;
    with same-root owned lock -> admitted
  CAS: preserved (raw-byte digest; authority outranks content)
  non_record_behavior: unchanged

SCOPE_DELTA:
  accepted: true
  C2B_required: [WriteIntent, transition_policy_engine, transition_matrix,
                 save_intent_annotation, C2B_writer_adaptation]
  measured_absent: all five (0 hits each)

FULL_GATE:
  command: tools/run_tests.ps1 -Python D:\Engineering-Memory\.venv\Scripts\python.exe -Suite full
  roots: EMH_G1_TEST_ROOT=C:\Users\Administrator\.emh-g1-testroot
         EMH_SC_TEST_ROOT=C:\Users\Administrator\.emh-sc-testroot
  ingestion_unittest: 251 OK        runtime_unittest: 289 OK
  collected: 1991
  passed: 1979
  failed: 0
  skipped: 12
  warnings: 6
  exit_code: 0
  raw_log_path: C:\Users\Administrator\.emh-c2a-rereview-2\full_gate_raw.log
  raw_log_sha256: 3926EF137FD2D7E10360033DE7223826ED9CCE1A9C544AB0E3731538CE0B707B

PRODUCTION_STATE_CHANGED:
  false
  # selection.json 4F034E95... and candidates.jsonl 0DCAAE82... unchanged;
  # primary head c497f158... unchanged

C2A_REVIEW_PASS: true
C2A_CLOSEOUT_AUTHORIZED: false
C2B_AUTHORIZED: false
NEXT_ACTION: B0_C2A_GIT_CLOSEOUT
```

---

## 18. EMH_AP_V1 FORCED OUTPUT BLOCK

```yaml
RESULT: B0_C2A_INDEPENDENT_RE_REVIEW_PASS
EXACT_RANGE:
  mode: WORKTREE (0 commits beyond baseline)
  head_inclusive: 6c901edb382d00139e453f751f27c2731787858a
  expected_tree: 1a00ba6065fb148a4265056d6564e7a1aceec1fd
ATTACKS:            # observed / required / verdict
  canonical-missing 12 spellings:       refused / refused / PASS
  real 8.3 on absent canonical:          refused / refused / PASS
  real 8.3 on present canonical:         refused, bytes intact / refused / PASS
  baseline 8.3 escape (pre-correction):  ADMITTED / (must be the hole) / PASS
  \\?\ and \\.\ spellings:               refused / refused / PASS
  \\?\UNC\ (local path):                 not constructible / n/a / NOT_APPLICABLE
  relative + dot + dotdot forms:         refused / refused / PASS
  junction / symlink root alias:         refused / refused / PASS
  alias inside record root:              refused / refused / PASS
  external hard link:                    admitted, record untouched / untouched / PASS
  root identity A-vs-B:                  never same-root / never / PASS
  classifier TOCTOU (entry):             redirects to the swapped entry / record
                                         unchanged / PASS
  directory TOCTOU (bare surface):       redirect to record root possible /
                                         record unchanged / PASS (R6)
  lock ownership 13 cases:               as specified / as specified / PASS
POISON_PROBE: NOT_APPLICABLE_AND_STATED (see §14; coverage question answered by a
              line tracer instead, §10)
CONTROL_FLIP:
  - classification: no abort needed; pre-flip object untouched (bytes verified)
  - target_directory: product holds no guard on the bare surface; the authorized
    record is byte-identical across 3827 attempts
HOST_ISOLATION: ISOLATED (scratch outside the candidate; candidate never written;
  production re-hashed at END)
FALSE_POSITIVE: FP-1 (8.3 numbering), FP-2 (\\?\UNC\ local), FP-3 (lab line
  endings), FP-4 (unraisablehook), FP-5 (relative root spelling) — all disclosed
  and corrected
RED_CLASSIFICATION: []
NON_BLOCKING_FINDINGS: R1..R6 (§16)
MUTATIONS: 9 killed / 2 survived (both non-permissive); M09/M11/M12 killed
GIT_STATUS: 4 M + 2 ??, 0 commits, staged empty, production untouched
NEXT_ACTION: B0_C2A_GIT_CLOSEOUT
```

---

## 19. Claim ceiling (card §19)

```yaml
c2a_independently_reviewed: true
c2a_git_closeout_complete: false

c2b_implemented: false
write_intent_policy_implemented: false

p6_b0_closed: false
w1_w4_implemented: false

production_fuse_lifted: false
p6_b_implementation_authorized: false
```

Even with PASS, this review does **not** close the package in Git, does not
authorize C2B, and does not authorize any P6-B implementation. The next step is
`B0_C2A_GIT_CLOSEOUT` and nothing else.

---

## 20. FRICTION_FEEDBACK (AGENTS.md rule 11)

```yaml
FRICTION_FEEDBACK:
  - class: EXECUTOR_SELF_ERROR
    item: "first attack run used a wrong ctypes FindNextFileW prototype and a stale
           PYTHONPATH for the baseline reproducer"
    disposition: "fixed in-round (a1c/a1b repairs); the repaired measurements are
                  the reported ones; disclosed as FP in §2"
  - class: EXECUTOR_SELF_ERROR
    item: "my first mutation lab compared the lab copy against the candidate file
           for the restore check, and Python's write_text translated line endings,
           so a correct restore looked like a failure"
    disposition: "FIXED in this package: the lab now patches bytes and verifies
                  against a pristine copy; recorded because the same trap would
                  hit any future reviewer comparing candidate bytes after an
                  in-memory edit"
  - class: ORCHESTRATION_TEMPLATE
    item: "HANDOFF §4 states EMH_G1_TEST_ROOT / EMH_SC_TEST_ROOT have no qualified
           directory on this host; that is stale -- the product's own
           protect_new_directory creates them in seconds, and without them one
           protected fixture aborts the suite with
           G1_FIXTURE_QUALIFICATION_FAILED"
    disposition: "machine-proven, documented in §13 with the exact commands; the
                  qualified roots are now created and reusable; HANDOFF should be
                  corrected on the next write"
  - class: EMH_PRODUCT
    item: "WriterLock.release() is a no-op when _fd is already None, and _fd is set
           to None BEFORE the OS close in the `finally`; a failure between them
           would be invisible to every `held`-based authorization check"
    disposition: "NOT a violation of any C2A invariant (all measured paths released
                  correctly and an independent process reacquired in every case);
                  registered as an observation for C2B, not as a C2A finding"
  - class: EMH_PRODUCT
    item: "the 8.3 family rule is a bounded heuristic (`~1..~9`) while NTFS switches
           to a hash form under collision pressure; the identity rule is what
           actually closes it"
    disposition: "machine-proven non-blocking (§ R1); the guard remains sound in
                  both states; recommended for C2B hardening"
  - class: HOST_CLIENT_EXTERNAL
    item: "D:\\ and the system TEMP fail the real assert_acl on this host, so any
           ACL-dependent fixture must be pointed at a qualified C: location"
    disposition: "external host fact, not a product defect; reproduced here and
                  recorded so the next window does not re-derive it"
```

---

## 21. EMH_HANDOFF (AGENTS.md rule 3 — no EMH write is authorized)

```yaml
EMH_HANDOFF:
  emh_write_authorized: false
  submitted: false
  note: >
    No candidate, no Relation and no Canonical effect was produced by this review.
    The structured engineering facts above are sufficient to build an
    ENGINEERING_FACT_RECEIPT_V1 through the Executor Front Door if the owner
    authorizes a submission; this document is not that submission.
  review_artifact:
    path: docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
    repo: D:\Engineering-Memory (primary)
    candidate_worktree_modified: false
```

---

## 22. DOSSIER IDENTITY

```yaml
path: docs/reviews/P6_B0_C2A_INDEPENDENT_ATTACK_RE_REVIEW_2.md
sha256: measured over the finished file and reported by the executing task
self_reference_note: >
  A file cannot contain its own SHA-256.  Any consumer must re-measure the file
  rather than trust an embedded copy.
scratch_root: C:\Users\Administrator\.emh-c2a-rereview-2\
  lib\emhpath.py                 shared bootstrap (candidate import + hash gate)
  lib\a1_record_identity.py      C1/C2/C3 spelling matrix (first pass)
  lib\a1b_8_3_oracle.py          8.3 oracle + spellings + baseline hole repro
  lib\a1c_diagnostics.py         anomaly diagnostics (8.3, MoveFileEx, decisions)
  lib\a1d_alias_toctou.py        MoveFileEx / alias / entry-TOCTOU probe
  lib\a1e_short_collisions.py    8.3 collision-family oracle
  lib\a2_root_identity.py        ROOT_IDENTITY attack
  lib\a3_g4_c5.py                G4/C5 shape matrix
  lib\a4_lock_ownership.py       lock-ownership matrix
  lib\a4b_async_resolve.py       asyncio anomaly resolution
  lib\a4c_async_repro.py         minimal async repro
  lib\a5_mutation_lab.py         mutation lab (byte-exact patching)
  lib\a6_green_audit.py          green-manufacturing AST audit
  lib\a7_toctou.py               path_guard + directory-level TOCTOU
  lib\a8_survivors.py            survivor adjudication
  lib\a9_fail_closed.py          fail-closed direction with proven sensitivity
  lib\a10_reset_accounting.py    per-shape reset-exception accounting
  tracer\sitecustomize.py        line-coverage tracer plugin
  mutants\*.log, mutation_results.json
  a1*.json a2*.json a3*.json a4*.json a6*.json a7*.json a8*.json a9*.json
  a10*.json
  full_gate_raw.log
```
