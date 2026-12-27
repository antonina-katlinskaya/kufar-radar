# Radar archive experiment — 27 December 2026

Base: e637e3d83918741915a60bc34e73abcbe6f24e6b

Static exact-name dependency scan: 251 source/workflow files; zero fetch failures. Physical D1 schema check: two tables and two indexes, no referencing views/triggers/foreign keys found (38 reads, 0 writes).

- `.github/scripts/radar_raw_compaction.py`: 13, 74
- `.github/workflows/radar-raw-backup.yml`: 59, 65
- `.github/workflows/radar-permanent-backup.yml`: 64, 68
- `radar/audit.py`: 137
- `radar/store.py`: 335, 376
- `radar/main.py`: 208, 706
- `rehearsal/stage25/system_rehearsal.py`: 153
- `schema.sql`: 26, 40, 60, 72
- `tests/test_audit_policy.py`: 173, 183
- `tests/test_kufar_snapshot_guard.py`: 15, 95
- `tests/test_radar_bounded_reads.py`: 20
- `tests/test_runtime_policy.py`: 395
- `tests/test_store_policy.py`: 158, 183, 196

Candidate preserves exact stored UTF-8 bytes and all row identities, verifies archive and backup readback, CAS and reverse restore. No production writer, schedule or quota admission implemented. Backup callback is only a contract; local tests use simulated backup. Existing backup and compression jobs need explicit archive-reference support before rollout. External consumers and dynamically constructed names not proven absent.

Six SQLite unit tests passed locally. GitHub Tests workflow 52123105365 succeeded. The existing D1 smoke workflow 52123105369 was unexpectedly triggered by editing radar/d1.py on the experiment branch; its code writes and deletes two temporary state keys. Restrict its job to main in this branch to prevent recurrence.
