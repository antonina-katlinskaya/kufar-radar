# Sparse overlay runtime — stage 28 alternative

## Verified outcome

Selected architecture: original Bir History is retained as the immutable baseline; four new role databases store only changed/new rows, explicit tombstones, new events and service state. Zero initial duplicate data rows. Do not copy all 590,309 records into new D1s.

Implementation: overlay_runtime.py (independent reads, exact key precedence, restricted SQL, original write guards evaluated before physical mutations, atomic per-role revision), overlay_rpc.py and overlay_node.mjs (local actual-worker binding), d1_overlay_transport.py (explicit read-only baseline and allowlisted D1 IDs).

### Full real-backup integration

Run: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48970742833

Two pinned snapshots: 587,070 and 590,309 rows. Stored 4,712 changed/new rows; exact reconstruction of 17 tables. Identical current snapshots for 25 profiles (5,917 active ads). Actual candidate Bir/Kufar programs exercised against sparse storage, 1,049 detail cards updated, injected failure recovered, price/category/return transitions and versioned queue verified. Actual price-alert detector tested with three controlled real records: below/equal/above, one mock delivery and zero duplicate delivery on retry. Four physical sparse files encrypted, restored and verified independently. Baseline snapshots unchanged. Latest generic test suite: 174 passed (https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48970742972).

Physical test file sizes after additional simulated collector changes: ads 4,313,088 bytes; bir 5,148,672; bridge 1,044,480; shared 20,480. These are isolated snapshot sizes, not a long-term storage forecast.

### Actual D1 bounded canary

Run: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/48970501432

Two explicitly named temporary D1s, 12 synthetic base ads, one original event. Zero initial data copy; three changed delta rows and one deletion marker. Preserved history sequence (50 then 51), verified read-only baseline, stale revision rejected with atomic rollback, reopened remote state correct. Reported D1 usage: baseline seed 48 writes, delta operations 38 writes; 10+55+146 reported reads across the three metric groups. Small canary only, not a full daily quota measurement. Initial empty-target guard failed due to Cloudflare's _cf_KV internal table; corrected to exclude only that table. Both temporary D1s deleted and absence verified. Four production D1s remained, no writes by the test to them.

## Safety gates not yet passed for production

- The tested runtime is a candidate, not a deployed system. The Node RPC bridge was exercised locally; all scheduled GitHub entrypoints, Worker bindings, technical notifications, exports, analytics and backup jobs must be explicitly routed and tested before any switch. A real coordinated writer fence across every existing producer must be enforced; per-role revision protects target writes but does not freeze the old baseline or globally coordinate independent readers.
- Full-day actual D1 billed read/write usage of the overlay has not been measured. Initial duplication barrier is removed, but repeated reads from both layers and per-batch revision updates add cost. The previous stage 26 full-copy estimate is not a guarantee for this design. Preserve frequency and no paid upgrade.
- Baseline is close to 500 MB; never reverse-write all new data into it or assume it can accept a reconstructed monolith. Recovery is an independently restored baseline + all four verified delta files (including tombstones, sequence/revision, pending queue, matching versions). Stage 28 earlier full-copy local rollback does not by itself prove a live sparse rollback.
- Preserve all current and historical encrypted backups. Do not deploy, alter schedules, delete old databases, activate compression/offload, change publication logic, or revoke tokens before separate cutover authorization.

Latest code applied only in rehearsal/stage28-overlay-runtime. No production switch.
