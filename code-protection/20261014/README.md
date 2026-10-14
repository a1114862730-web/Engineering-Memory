# Phase 1 frozen source protection

This is an Owner-authorized backup of frozen source candidates. It is not a deployment, runtime build, integration approval, independent PASS, or phase closeout.

The parent commit preserves accepted main cc88. Each ZIP preserves RAW file bytes from its named frozen candidate; paths and SHA256 are listed in CODE_PROTECTION_MANIFEST.json. Unchanged secret-classification test source is referenced by its exact existing base Git blob rather than uploaded again. The original NORMAL ZIP is a 13-path overlay on cc88. Other ZIPs contain the explicitly selected source subset. Historical .repair and derived readmodel materials are excluded and remain in their original locations; original frozen manifests are unchanged.

To recover a code candidate for review, start from the declared base commit, restore the listed RAW archive members, resolve exact_base_references from their existing Git blobs, and verify every listed SHA256. This recovers the protected source subset, not a qualified installation, a full historical evidence directory, Native state, or production permission.

B remains STATIC_EVIDENCE_ACCEPTED_DYNAMIC_PENDING. The Owner permit remains LAB-only with no production issuer. A2 remains A2_LAB_FORWARD_COMPLETE_PRODUCTION_BLOCKED / INDEPENDENT_REVIEW_PENDING. This branch must not be merged into master as product integration.
