# Current native maintenance baseline — 2026-12-07

This record supersedes the November 8 document as a description of observed
infrastructure facts, not as a release admission or replacement trust policy.
The historical target evaluator remains available for its original release
reference. Its diagnostic output distinguishes historical identity drift,
release-evidence blockers and technical-observation blockers. All original
checks and authorization outputs remain unchanged.

## Independently observed current maintenance state

TetherBound read-only receipt `480067d8df90b1559341b580`:
- Host van-trading-core; native vati-supabase.service active, no drop-ins.
- Compose base Git blob fb1946c770de3dd7522fec4424deefb5ca1b681e;
  SHA-256 4eb7c1901802e26e4b31e584f34f05de53292c9a666d98b44b03af807257b29b.
- Override Git blob 2507bbece5cd5a56ca27258a18f37adad867bbc9;
  SHA-256 de8835f62315e4f9e2f2e3a38896f5b8e0dea3eb85391f46af6465f2fa69b993.
- Unit SHA-256 ebadc3c846ace0bbfb85e4a7b72635c7f40b09c52ed8e1c8daa8677057598a14.
- PostgreSQL 17.12, max_connections=100, 27 observed connections.
- Logical WAL, six replication slots, zero occupied, 512 MB slot WAL limit.
- Actual plugin setting: pgoutput, test_decoding, wal2json. Do not infer
  a narrower allowlist from the isolated test.
- Original databases _supabase and postgres; zero invalid HBA rules.
- Eleven healthy original Supabase containers; 7,298,273,280 free bytes;
  7,809,396 KiB available memory. These are point-in-time observations.

The Compose change is explained by the separately executed image-only
PostgreSQL maintenance receipt djob_011caaecde81e65f7bfc8cf5. Its retained
evidence manifest is 93c28d5509f58488d9572bbe8d5f9b942f306aee03509e50c7dc789c1014e5ee.
Persistent six-slot maintenance receipt djob_9900f0726d8d3993e8e0db6a has
manifest 9a81f13b4560e53dff4ffadfc652913f432092d39c7b327cd9a90fd3983df6e0.
Both local cold backup archive checksums were freshly rechecked. These
observations do not establish a fresh verified off-host recovery copy.

## Current candidate versus historical release

The independent ARM64 corrections are locally committed as
aefa372bbe4182d41d7288f219d61d8a9f530b34 and
e06ff9d308747af1be803617772ca10e98c62057. The portable source patch was
independently applied to its pristine base; manifest
f91dd93169ddbb4c21cfff99616face3abd640031a8f15fb58cb374667ac07f0.
This is source and focused runtime evidence, not an admission of the
complete changed production release.

Private clean-account recovery candidate SHA-256:
fb6c725642cb559d2641ca2da1ae18e8d6add18fbba6a7ecea94b6c6db824b86.
Independent archive restoration passed 26 checks; application HR and POS
rehearsal passed 30 checks. These do not prove live tenant coexistence.

## Maintenance, evidence and release requirements

Ordinary Supabase operation uses native PostgreSQL, Docker Compose and
systemd; verified maintenance has operated through TetherBound without
Global DIAL. There is no demonstrated application-runtime requirement for
DIAL. Keep this separate from operation-specific release admission.

A historical reference mismatch means the release reference needs
requalification, not that PG17.12 is incompatible. Do not treat a caller's
own observation, an updated document, or matching self-supplied hashes as
a new trusted release receipt. Do not replay a refused operation.

The current source, target and backup identities must be reconciled with
the applicable release authorization by its authorized owner. Preserve
credential protection, tenant isolation, complete Compose lifecycle,
rollback/recovery evidence, independently verified off-host backup, and
full live service coexistence. The old reference cannot automatically
admit a changed release. The read-only tool cannot confer that authority.


## Status clarification — 2026-12-08

The recorded owner direction is to complete Nissan GTR deployment using native infrastructure independently of DIAL runtime services. TetherBound is the established route for independently permitted host administration. An unavailable DIAL endpoint is not itself evidence of a native runtime dependency or a new authorization refusal. The current review did not identify a pending approval request or verify a signed release admission for the exact conversion. Do not conflate these distinct facts, or reclassify already verified preparation as untested.

See [canonical lifecycle status reporting](CANONICAL_LIFECYCLE.md#deployment-status-reporting--2026-12-08). This clarification preserves existing release-control requirements and historical dispositions; it does not establish a replacement authority, issue a release receipt, authorize a previously non-admitted effect, or modify any technical control.

## Evidence timing

The historical preflight is a read-only comparison against a specific old
release. Its source, donor and backup reference mismatches require review of
the changed release, not repetition of the already verified database
maintenance. Installation and live coexistence are observations of a
transition's outcome; they cannot be obtained by a read-only inspection of
a not-yet-installed release. They remain required for completed production
qualification. The diagnostic now lists those pending outcomes separately
from pre-transition technical observations, without changing the original
blocker lists, readiness flags or authorization outputs. Neither the absence
of pre-transition technical faults nor a matching maintenance baseline
constitutes authorization to execute a release.
