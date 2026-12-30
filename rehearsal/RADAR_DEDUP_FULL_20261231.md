# Radar full-copy dedup rehearsal — 31 December 2026 (Minsk)
 
## Result: verified in isolation, NOT enabled in production
 
- Base: `1c06ead51feb70e452250c319b19844d7d96be98` (main at check).
- Exact encrypted backup: release `radar-history-2026-12`, `radar-20261227T092833Z-52088180073-23e4a95c4da8c486.enc`, SHA-256 `23e4a95c4da8c486a0833fd364e93a147ae8598d9a4d9c399fef82d3d95a0467`.
- Full isolated job: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/52854190014
- Regression suite: https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/52854189819 (264 Python tests passed; Node checks successful).
 
| Measurement | Bytes |
|---|---:|
| Restored and compacted baseline | 302411776 |
| Eligible original payloads | 33876496 |
| Replacement references | 1170485 |
| Net payload reduction | 32706011 |
| Reusable space after updates | 24346624 |
| Allocated space immediately after updates | 302411776 |
| Compacted SQLite candidate | 264048640 |
| Physical SQLite-file saving after VACUUM INTO | 38363136 |
| After rollback and VACUUM | 302411776 |
 
All 11 tables' row contents matched after reference resolution and after rollback. Count checks: bir_objects 1714, bir_versions 5136, kufar_ads 32134, kufar_versions 36722, events 5237. Initial packed payloads verified: 72783. 8935 eligible inactive Kufar ads processed in 45 batches; 8935 references verified; rollback 8935; repeated forward/reverse no-ops; injected failure rollback and pin deletion protection passed. Integrity check and schema restored. No Cloudflare API calls and zero production writes in this job.
 
## Cloudflare D1 isolated pilot
 
A temporary database named `radar-dedup-isolated-20261231` (UUID `39fb623e-8636-4a6b-ae6d-f5b18f58dbc9`) was created for 50 synthetic rows under the current production table/index/trigger structure plus the proposed version-pin migration. Production schema was read only (46 rows read, zero writes). The exact D1 SQL update/verify path rejected a conflicting active fixture without modifying payloads, applied all 50 references, and repeated forward was a no-op. A direct delete of a pinned version was blocked with SQLITE_CONSTRAINT_TRIGGER. The connector raised the expected HTTP 400, so the first call ended before reporting aggregate telemetry. A second call confirmed 50/50 references, reversed exactly 50, repeated reverse with zero writes, and verified all 50 original stored byte strings. Second-call usage: 2394 rows read, 50 written, only in the temporary DB. The temporary database was deleted and absence verified; all previous eight D1 DBs remain. No production D1 writes.
 
## Production status and next gate
 
2026-12-31 check (bytes): live Bir History 348631040, Radar 331882496, Bir archive 56463360, old retained Bir backup 476803072. The production Radar schema does **not** yet have version-pin triggers; no reference pilot should run before their installation and verification, a freshly restored encrypted backup, quota admission, and an explicit bounded rollback plan. The 38363136-byte saving is measured on the 27 December SQLite backup; it is not a reduction of the production D1 physical allocation. Updating references alone left the local allocation unchanged until compaction. No production cutover or schedule changes.
 
Archive and Task 7 checks: storage watchdog run https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/52757044261 reported no problems and Kufar permanent archive success run 52671623464 at 2026-12-30 03:32 UTC. Bir backup audit https://github.com/antonina-katlinskaya/kufar-radar/actions/runs/52780335474 verified 32 tables, 31591 compressed payloads and 14772 archive references. Natural Radar runs 52809515043 and 52849813976 reported 22 and 19 local snapshot reuses out of 25 profiles, respectively. The bridge-source read remained approximately 5383/5324 live rows; do not claim that all redundant upstream reads were removed. The state timestamp is updated after bridge writes and is not a complete mutation certificate. Do not force a new scan.
