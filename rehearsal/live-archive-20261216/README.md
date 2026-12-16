# Archive-first rehearsal — 2026-12-16

This branch is deliberately isolated from production. It introduces a tested candidate for new or changed Kufar payloads, not a deployment. No source rows are deleted.

## Protocol
1. Preserve the complete original UTF-8 bytes using the existing lossless packRaw format. Keep the category/year/account projection needed by existing direct readers.
2. Check fresh account-wide quota and shard capacity, immutable shard identity, batch limits. Write only to an already provisioned raw_payloads table.
3. Read every hash back, compare lengths and exact bytes.
4. Require an independently uploaded, downloaded, authenticated/decrypted permanent encrypted packet, using the existing v1 pointer and release naming scheme.
5. Only then return pointers to the primary writer, which must retain its existing atomic event/profile semantics and guarded cursor advancement. Interrupted archive writes can leave harmless deduplicated payloads, never a dangling primary pointer.

## Open production gates (not yet passed)
- Implement the real independent-packet transport for the scheduled Cloudflare worker and GitHub runner; test actual restore. The current worker has only BIR_DB and a scan secret, not archive or independent backup bindings. The synthetic test adapter is NOT a production encryption/transport adapter.
- Inventory all live readers, other repositories and deployment code, not only main. Verify all outputs with an actual independently restored snapshot. Verify existing v1 pointer reader and audit, including account projection.
- Measure actual D1 read/write amplification, worker subrequests/CPU and account peak cost with a strictly bounded canary. A new database does not increase the daily account quotas. No bulk migration or unrestricted retries.
- Coordinate both producer paths and rollback; preserve old source row until verified archive+packet. Do not change production schedules or the previously agreed small daily profile cleanup.
- Check real free-page reuse and growth rate; do not assume SQLite file_size shrinks when rows become smaller. Current 494.5 MB / 500 MB makes this urgent.

No production credentials, real listing payloads or D1 operations in rehearsal CI.
