# Management Defender origin V1

Owner card 0c39c377f5aeaa7fb4b5d840ff5a2adcc9fa6b235d4923be3fecb8f364603e65.
Development base dddcc58f34903c98cd7da58ed76e1b619dd93f7f;
cumulative independent review base 6d511956e2f0fae47a0333eaaa84284ae3f75306.
This contract is frozen before implementation. No production activation authority.

## Exact write set and call graph

- console/console_runtime/management_defender_origin.py (new): read-only fixed
  Defender AMSI/COM origin, registry security, known-folder location, and loaded
  image/code binding helpers, used only by management Admission.
- console/console_runtime/management_system_images.py: dedicated origin dispatch,
  retained source/object binding, existing native trust and bounded census.
- console/console_runtime/committed_upgrade.py: necessary native read observations
  before qualification; final preflight census, never a reusable permit.
- console/console_runtime/installation.py: retain its existing final management
  census; additionally fix the proven module-entry duplication described below.
- console/console_runtime/native_startup_diagnostics.py and
  tests/console/test_native_run_failure_diagnostics.py: retain the newly proven
  fixed WRITE_INTENT_UNKNOWN code and verify canonical module-entry delegation.
- console/console_runtime/rollout_handoff.py: the shared predecessor preflight
  also completes operation-specific read checks before its final image census.
- tests/console/test_management_defender_origin.py (new): paired positive/negative
  origin, ACL, mapped image, signature, drift and bounded-census cases.
- tests/console/test_management_system_images.py and
  tests/console/test_committed_v2_upgrade.py: shared checks/preflight regressions.
- tests/console/test_private_runtime_distribution.py and
  runtime/private_runtime_manifest.json: exact new application member closure.
- This contract. Warehouse harness, fixture manifests and evidence are outside Git.

No other paths initially allowed. Directly necessary additions must first be
recorded here with their call graph. No WriteIntent changes (65 remain exact),
no Canonical/Candidate/schema/credential/security-policy/global ACL changes.
The non-management Recovery origin branch remains unchanged.

## Check table

| Boundary | Required proof | Failure/update behavior |
| --- | --- | --- |
| Role | MpOav only, fixed Defender provider CLSID 2781761E-28E0-4109-99FE-B9D127C57AFE; documented in-process AMSI category and observed WMI dependency | No arbitrary Microsoft/COM/AV DLL enrollment |
| Registration | Native 64-bit HKLM AMSI provider plus Classes/CLSID/InprocServer32; ThreadingModel Both; no HKCU class override or registry link | Read only; leaf and ancestors security checked, retained source snapshot rechecked |
| Source security | Existing trusted OS owners/writers SYSTEM, Administrators, TrustedInstaller; no newly trusted service SID; creator-owner ACE resolves to already checked owner | Null/unknown/cross-user-writable ACL refuses; Defender InstallLocation is corroboration only, not authority |
| Location | ProgramData from native known-folder API; exact Microsoft/Windows Defender/Platform/one-version/MpOav.dll; registry supplies that one version, not a directory scan | No environment expansion, prefix test, highest-version guess or historical-directory fallback |
| Physical object | Existing dependency_file_guard ancestry/file pins, no reparse, final handle path/volume/file index, size and SHA256 | No write/delete sharing; sharing failure refuses; identities/source rechecked, never rebound inside one Admission |
| Native trust | Existing WinVerifyTrust file/catalog and verified Microsoft Windows leaf relationship, AMD64 PE, fixed resource bounds | Existing revocation/offline behavior; no signature display-name-only admission |
| Loaded object | Enumerated actual module at the qualified path, native mapped file path, PE layout and all non-writable executable bytes matched to pinned disk bytes after bounded base-relocation adjustment | No raw memory export; mismatch/unsupported executable relocation refuses; module reference held only for the management scope |
| Preflight | Real required task/process/listener/boot read observations, then carrier qualification and final bounded census | No permit; missing MpOav does not cause load or require provider presence |
| Writer | Existing leases/CAS/proofs plus active management Admission checked after necessary proof work and before durable write | Later module/source/object drift refuses corresponding write; preflight is not cached authority |
| Resources | Existing 4 census rounds / 512 images; one Defender component, <=32 MiB file/image, <=96 PE sections, bounded registry depth and relocations | Refuse excess or nonconvergence; release all handles on error/exit; no long-lived service pins |

Loaded binding proves the mapped path and executable image match the pinned
signed object at checks, not arbitrary mutable process data or historical loader
execution. It does not protect against a compromised administrator/kernel or an
attacker already able to alter the checking process. Windows update may invalidate
the registration snapshot; the operation refuses rather than switching to a new
version. It does not delay or disable updates. A census cannot promise that no
future concurrent load ever occurs; repeated checks cover the documented writer
checkpoints only.

Native evidence refinement (guest-request-10): COM's raw server value is
REG_EXPAND_SZ with a leading %ProgramData%, whereas PowerShell had displayed the
expanded path. Only that exact leading placeholder may be resolved using the
native Known Folder result. Process environment expansion is never used; other
placeholders, nested expansion and caller paths refuse. Both literal REG_SZ and
this constrained REG_EXPAND_SZ form are supported and bound in the snapshot.

Native mapping refinement (guest-request-12): the loader replaces the PE
ImageBase field with the actual module address. Header comparison permits only
the original preferred base or that exact observed address at the one defined
8-byte field. All other header bytes still match; executable relocation handling
uses the signed disk preferred base and actual module address. The successful
development probe (guest-request-13) is not final packaged/native acceptance.

## Declared native experiment start

### Native startup defect discovered within this package

The 327ec6c artifact's actual Scheduler Gateway task reached run_controller and
failed at Installation.authorize_control_write with WRITE_INTENT_UNKNOWN before
SPAWN_RESERVED. Evidence: native task instance/PID/creation-time-bound failure
record and an immutable-private-interpreter type-identity reproduction. Running
installation with `-m` defines a second WriteIntent in `__main__`; upgrade.commit
imports the canonical package module's WriteIntent. Their names match but their
class identities differ. The same duplication also splits module-private tokens
and ContextVars. Do not weaken identity checks or change the 65 intents.

Owner card section 6 explicitly permits direct deterministic startup defects.
The surgical correction delegates the module entry to the canonical package
module's main. The tested runtime then uses one set of classes and scopes. Keep
the actual Scheduler action unchanged. Preserve the failed artifact and fixture;
qualify new bytes and instantiate a separate test root rather than hot patching
its selected carrier. The production historical reason remains UNKNOWN.

The previous ff native apply refusal is preserved. Reuse a complete original
nonproduction TASKS_READY state only if its original identities are usable.
Otherwise construct a new, explicitly REINSTANTIATED_FIXTURE in an independent
guest root. Record every changed path/SID/physical identity/digest, historical
PREPARED/completion source, old-reader validation and synthetic initialization.
The initializer is not packaged and is never a production recovery entry.
From the new formal launcher onward all image/signature/authority/task/process/
writer/lock/MCP/approval/Canonical checks execute for real. Do not call this the
full old42-to-ff-to-new native chain in this VM.

## Official API references

- https://learn.microsoft.com/en-us/windows/win32/amsi/dev-audience
- https://learn.microsoft.com/en-us/windows/win32/api/wintrust/ns-wintrust-wintrust_file_info
- https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetknownfolderpath
- https://learn.microsoft.com/en-us/windows/win32/api/psapi/nf-psapi-getmappedfilenamew
- https://learn.microsoft.com/en-us/windows/win32/debug/pe-format

These define API/category semantics; actual local registration and file evidence
is required separately. Review remains required before any live use.
