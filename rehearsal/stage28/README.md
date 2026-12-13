# Stage 28 — transfer rehearsal and production gate

## Outcome

Full isolated migration and reverse reconciliation: PASS. Actual D1 bounded import and transaction probe: PASS. Full production-sized remote import: NOT AUTHORIZED BY THE FREE-QUOTA SAFETY GATE. Do not execute stage 29 as a bulk copy of the original architecture.

* Source snapshots: 2026-12-11 14:54:39 UTC (587,070 rows), 2026-12-12 01:08:08 UTC (590,309 rows), 17 original tables.
* Initial transfer: 16,783 bounded batches; simulated lost acknowledgement after a committed transaction recovered.
* Real catch-up: 3,239 inserts, 1,473 updates, no deletions. Replaying a committed role made zero logical mutations.
* Cutover gate rejected incomplete roles and a stale writer epoch. This is a local model, NOT a deployed cross-workflow production lock.
* Actual isolated candidate collectors refreshed 1,049 Bir cards; tested recovery, Kufar profile and market transitions.
* Reverse transfer to a disposable monolith: 28 inserts, 1,051 updates, 590,337 rows, 17 table hashes and source sequences matched. Repeating rollback made zero mutations. Five analytics views matched. Split-only queue/versions retained separately.
* Both original source snapshots unchanged. No real Telegram or publication operations.
* Regression: 174 tests passed; stages 24–27 suites repeated.
* Full offline run: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48966711134

## Remote canary

Created one disposable database bir-stage28-canary-20261212 (01b1b46e-818e-446d-89c1-c74764bfd821), imported exactly 128 synthetic rows with two indexes and autoincrement. D1 reported 518 rows written, 262 read for import. Account analytics subsequently reported 528 writes and 908 reads for the entire canary. Verified batch failure rollback, idempotent retry, original row values after reversing the inserted delta. No real records. Scratch database deleted after verification; four original databases remained. Run: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48966156700.

## Blocking constraint

Free account limit: 100,000 rows written/day (all databases). Conservative import estimate including index, sequence and batch journal writes: 2,623,638, not measured for the full import. Existing high recent baseline: 67,480/day. Reserve 10,000/day leaves 22,520/day. About 117 days for initial snapshot only at that budget (81 days without extra reserve). Even assuming no index writes and stopping all other writes, 590,309 rows require at least 6 days. The source grew by 3,239 rows over ~10.225 hours; estimated insert-index work alone would extrapolate to ~34,638 writes/day at this short observed rate, excluding updates. This is a scenario, not a long-term growth forecast, but exceeds the modeled migration budget. Staged full duplication may never catch up. Current Bir History is already ~477.1 MB of 500 MB. Do not consume operational quotas or stop existing scanning.

## Revised free-path candidate

Retain the existing database as an immutable read-only baseline; store only subsequent inserts, updates and explicit tombstones in new role databases, with exact read precedence and event high-water marks. Keep independent backup copies. This avoids initial duplication of unchanged history. The data-layer proof passed: 4,712 overlay rows reconstructed all 590,309 current rows in 17 tables, with no initial duplicated data rows. All 46,591 ad keyed lookups and 25 monitored profiles (5,917 active listings) matched. The test rejected stale base records on disappearance, profile change, and deletion. The real-delta modeled write cost was 21,664 (not a D1 measurement or a full daily quota forecast). Run: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48967344871. The proof is isolated in overlay_proof.py; it is not a production-ready replacement of the currently tested full-copy architecture. Before any real cutover: integrate every collector, snapshot reader, alert, analytics and backup path; prove same results, no false reappearance, queue and sequence safety, actual daily read/write budgets, secure rollback and a real coordinated writer fence. No production source changes or new schedules without the separate stage 29 decision.

## Mandatory stage 29 gates

1. Confirm fresh independent backup and all archive references; verify enough headroom.
2. Select a free-quota-safe migration plan; fail closed if any projected peak or actual account quota leaves insufficient reserve.
3. Prove all runtime bindings use correct roles; prevent legacy and new writers running simultaneously. Verify the coordinated cut across scheduled jobs and workers rather than treating a local gate as a real lock.
4. Validate full data, history, alerts, analytics and publishing independence. No actual publication, deletion, or duplicate notification during rehearsal.
5. Rollback must preserve post-cutover changes, sequences, pending alerts and proposal versions; a pointer-only switch back is insufficient.
6. Only with separate approval switch production. Do not retire original data until the agreed observation period and independent restore checks complete.

Stage 28 is technically verified in isolation but production migration remains blocked under the original full-copy plan. No paid plan enabled.
