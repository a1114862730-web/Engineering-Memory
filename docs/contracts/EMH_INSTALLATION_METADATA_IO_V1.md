# Installation lifecycle metadata I/O V1

Status: native interface implemented for scoped source validation; independent
review, formal management/Owner/Host and production admission remain separate.
Prior reader-only 505P/7F candidate and its contradiction remain sealed history.
This version states the selected tested interface, not the disproven claim that
share7 alone makes the original MoveFileEx replacement succeed.

## Exact responsibility and scope

The closed names are incarnation.json, controller-child.json, launch-intent.json,
tunnel-generation.json and gateway-stop.request. On Windows, atomic_record uses
publish_lifecycle_metadata only for that named subset after the unchanged anchored
control-record/alias detector says it is not RECORD. Selection/control aliases
remain on the original capability, owned-lock, RAW CAS and control retry path.
Unknown/generic files and non-Windows publication retain the original path.
Installation.save, authority/intent policy, WriterLock and control writer are frozen.

read_lifecycle_record is explicitly used for installation runtime/launch/status,
residue and graceful-stop observations. It rejects names outside the closed set
and control aliases before/after open. Generic read_record retains its original
contract. The stop matcher retains generic callers, opting in only for the declared
gateway-stop.request. External tunnel consumers are not rewritten by this change.
The fixed e821 code and artifact bytes are unchanged.

Local readiness hashes controller-child.json and launch-intent.json through
lifecycle_record_digest. Each hash owns one cooperative open and reads at most
128KiB plus one byte; missing is determined by that read attempt, without a prior
is_file check. The digest is SHA-256 of the exact bytes from that object, including
whitespace and encoding, never a parsed/reserialized representation. A later open
may observe a replacement, and the existing before/after runtime snapshot comparison
then rejects the changed view. Closed names, control-alias rejection before/after
open, bounded open errors and handle closure are the same reader boundaries.
Oversize or non-missing I/O errors remain errors, not absent records or success.
This raw identity operation does not validate JSON or grant readiness; existing
read_lifecycle_record parsing and runtime observers retain their corruption checks.
Generic artifact hashes, control hashes/CAS/locks and the native publisher are unchanged.

## Selected Windows primitive and source binding

Microsoft's actual minwinbase.h public enum gives FileRenameInfoEx=22; it is not
the driver's Nt information-class number. The WinBase.h FILE_RENAME_INFO union
contains DWORD Flags, then pointer-aligned HANDLE RootDirectory, DWORD
FileNameLength and UTF16 FileName. On the tested x64 ABI these offsets are
0/8/16/20 and struct size24. UTF16 length is bytes without the trailing NUL;
allocation includes the full struct, name bytes and terminator space. Flags are
only REPLACE_IF_EXISTS(1)|POSIX_SEMANTICS(2). No ignore-readonly/security, deferred,
reboot, copy or cross-volume option is allowed.

Phase A observed actual Windows build26200/NTFS: absent and closed targets work;
share7-held readers retain old complete objects while later opens read the
replacement; a foreign reader without delete sharing refuses with32 and no effect.
RootDirectory != NULL returned87 through this public Win32 path. The selected
implementation uses NULL plus an absolute destination and pins every physical
ancestor against ordinary rename/deletion with read-attribute handles. Reparse
ancestors and reparse/directory targets are refused. No ACL is changed or weakened.
The startup probe's aggregate all-success flag included the intentionally refused
foreign reader; the raw row observations, not that summary, qualify this selection.

The publisher CREATE_NEWs one random temporary in the same pinned directory,
retains its GENERIC_READ|GENERIC_WRITE|DELETE handle with read sharing only, writes
complete bytes and flushes them. The retained handle excludes foreign writes and
name replacement. Preparation identity is checked, then exactly one native rename
acts on that same file object. There is no name-based delete-before-move or in-place
truncate fallback. Temporary UUID collision is an error, not adoption.

Cooperative readers use GENERIC_READ, READ|WRITE|DELETE sharing and OPEN_EXISTING.
One successful open owns one old/new object snapshot; parsing never reopens a
second object. Missing returns None without initialization. Original bounded
read-open contention, malformed/duplicate/non-object JSON and capacity guards
remain. Handles close on success, parse error and transfer failure. The snapshot
contract assumes cooperating atomic publishers; it is not a global multi-file
snapshot or protection from a preauthorized in-place writer.

## Linearization, concurrency and errors

The successful native rename is the linearization point. Concurrent lawful metadata
writers retain the original whole-object last-successful-publication semantics;
there is no application-level CAS or promise both simultaneous writers succeed.
A sharing conflict may refuse one writer. No automatic native write retry, lock
wait, second mechanism or new persistent authority/state machine is introduced.
Pinned ancestry/source handles are immediate OS opens, not a new Installation lock
order. The supplied deadline is checked before preparation and before rename, as
with the prior publication boundary. A blocking native OS call is not a claimed
hard realtime deadline.

MetadataPublicationError exposes this operation's observed effect, phase, native
error, whether data flush completed and cleanup status:

* NO_EFFECT_PROVEN: no source was created, or the retained source still has its
  exact owned temporary link and is not published. This does not assert another
  writer left the destination unchanged.
* KNOWN_COMMITTED: native success is known, or lost-response inspection identifies
  the owned object at the target. Post-rename flush/response failure is not no effect.
* UNKNOWN: required object/effect observations are unavailable or conflicting.
  No replay or new operation identity follows from this exception.

No destination reread turns a successful rename into failure merely because a
later lawful writer published. On failure, only a still-proven owned temporary is
marked delete-on-close by its own retained handle; a changed/unprovable temp is
retained. No path-unlink race can remove a foreign replacement. Published target
objects are never cleaned up. Close errors remain explicit effect uncertainty.

## Durability and platform limits

The original publisher fsyncs prepared bytes and calls MoveFileEx with WRITE_THROUGH.
Microsoft specifies that flag's flush for moves performed as copy/delete; it does
not document a new universal power-cut proof for same-volume metadata replacement.
This native path preserves flushed data preparation and additionally calls
FlushFileBuffers on the same file object after rename. A successful API, file-buffer
flush, native process exit/restart and physical power loss are different evidence.
No volume flush/admin action or fabricated power-loss guarantee is introduced.

Unsupported API/filesystem, permission/read-only refusal and foreign sharing errors
remain classified errors without security override or legacy retry fallback.
Native tests qualify this host/interface for source testing, not arbitrary Windows
filesystems, Native whole-chain, a formal carrier, production Owner permission or
R6. Process-exit tests prove fresh-process persistent readback within that scope.

Primary sources:

* https://raw.githubusercontent.com/microsoft/win32metadata/main/generation/WinSDK/RecompiledIdlHeaders/um/minwinbase.h
* https://raw.githubusercontent.com/microsoft/win32metadata/main/generation/WinSDK/RecompiledIdlHeaders/um/WinBase.h
* https://learn.microsoft.com/en-us/windows/win32/api/winbase/ns-winbase-file_rename_info
* https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntifs/ns-ntifs-_file_rename_information
* https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfileinformationbyhandle
* https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-flushfilebuffers
* https://learn.microsoft.com/en-us/windows/win32/api/winbase/nf-winbase-movefileexw
