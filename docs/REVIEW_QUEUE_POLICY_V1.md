# EMH Review Queue Health Policy V1

## Purpose

Candidate queue health is an operational, read-only signal for human review.
It does not grant approval authority and does not alter Canonical state.

## Pending domain

The pending queue contains candidates whose operational status is one of:

- `DETECTED`
- `PREPARED`
- `READY_FOR_REVIEW`

Age is measured from the candidate's immutable `created_at` timestamp. The
default stale threshold is seven days (`604800` seconds).

## Status metrics

`emh status` and the shared health report expose:

- `total_pending`: number of pending candidates.
- `oldest_pending`: candidate ID with the earliest valid `created_at`, or null.
- `oldest_pending_age`: whole elapsed seconds, clamped to zero, or null.
- `stale_candidates`: pending candidates at least `604800` seconds old.

Malformed timestamps remain counted in `total_pending` but are excluded from
age ordering and stale counts. This preserves observation without inventing a
timestamp.

## Authority and lifecycle boundary

Stale is a health metric and a human reminder only. Queue health never:

- approves or commits a candidate;
- deletes, rejects, or archives a candidate;
- retries ingestion or writes Journal, checkpoint, projection, or Canonical;
- changes candidate lifecycle state.

All approval remains digest-bound and human-controlled through the existing
trusted local boundary.
