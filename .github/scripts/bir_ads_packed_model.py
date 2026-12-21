"""Offline packed-block proof for kufar_ads_live. No D1 API calls or production writes."""
import gzip, hashlib, json, os, tempfile, time, collections
try:
    import pysqlite3 as sqlite
except ImportError:
    import sqlite3 as sqlite
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import bir_compact_copy_bootstrap as b
import bir_compact_copy_plan as p
import bir_compact_profile_model as m

TABLE = "kufar_ads_live"
BUCKET_BITS = 10
KEY_BYTES = 8
MAX_ROWS = 128
MAX_COMPRESSED_BYTES = 38000

def pack_block(rows):
    raw = json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    payload = gzip.compress(raw, compresslevel=9, mtime=0)
    return payload, hashlib.sha256(raw).hexdigest()

def fingerprint(value):
    digest = hashlib.sha256(str(value).encode()).digest()
    return int.from_bytes(digest[:2], "big") >> (16-BUCKET_BITS), digest[:KEY_BYTES]

def load_snapshot():
    raw = Path("backup/bir-backup.enc").read_bytes()
    manifest = json.loads(Path("plan/compact-copy-plan.json").read_text())
    assert raw[:4] == b"BIR1"
    source_hash = hashlib.sha256(raw).hexdigest()
    assert source_hash == manifest["encrypted_backup_sha256"] == b.SOURCE_HASH
    assert manifest["verified_local_replay"] is True
    assert manifest["backup_run_id"] == b.BACKUP_RUN
    key = hashlib.scrypt(os.environ["CF_D1_API_TOKEN"].encode(), salt=raw[4:20],
                         n=2**17, r=8, p=1, maxmem=256*1024*1024, dklen=32)
    dump = gzip.decompress(AESGCM(key).decrypt(raw[20:32], raw[32:], b"bir-backup-v1"))
    db = sqlite.connect(":memory:")
    db.executescript(dump.decode())
    assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    return db, manifest, source_hash

def run():
    db, manifest, source_hash = load_snapshot()
    fields, keys, fp_fields, nindexes = p.shape(db, TABLE)
    assert "ad_id" in fields and "rowid" in fp_fields
    source_rows = list(p.ordered(db, TABLE, fields, keys))
    planned = next(x for x in manifest["tables"] if x["table"] == TABLE)
    assert len(source_rows) == planned["rows"]
    ddl = ("CREATE TABLE packed_ads(bucket_id INTEGER NOT NULL,block_no INTEGER NOT NULL,"
           "membership BLOB NOT NULL,payload BLOB NOT NULL,sha256 TEXT NOT NULL,"
           "row_count INTEGER NOT NULL,PRIMARY KEY(bucket_id,block_no)) WITHOUT ROWID")
    with tempfile.TemporaryDirectory() as tmp:
        target_path = Path(tmp) / "packed.sqlite"
        target = sqlite.connect(str(target_path))
        target.execute(ddl)
        buckets = collections.defaultdict(list)
        ad_pos = fields.index("ad_id")
        for row in source_rows:
            bucket, tag = fingerprint(row[ad_pos])
            buckets[bucket].append(row)
        blocks = 0
        packed_bytes = 0
        max_payload = 0
        expected_blocks = {}
        for bucket, rows in sorted(buckets.items()):
            start = 0
            block_no = 0
            while start < len(rows):
                end = min(start + MAX_ROWS, len(rows))
                while True:
                    part = rows[start:end]
                    payload, digest = pack_block(part)
                    if len(payload) <= MAX_COMPRESSED_BYTES:
                        break
                    end = start + max(1, (end-start)//2)
                membership = b"".join(sorted(fingerprint(r[ad_pos])[1] for r in part))
                assert len(membership) == len(part) * KEY_BYTES
                target.execute("INSERT INTO packed_ads VALUES(?,?,?,?,?,?)",
                               (bucket, block_no, membership, payload, digest, len(part)))
                expected_blocks[(bucket, block_no)] = (part, membership, payload, digest)
                blocks += 1
                packed_bytes += len(payload) + len(membership)
                max_payload = max(max_payload, len(payload))
                start = end
                block_no += 1
        target.commit()
        assert target.execute("PRAGMA integrity_check").fetchone() == ("ok",)

        # Full ordered readback, checksums, row counts and exact source equality.
        rebuilt = []
        by_bucket = collections.defaultdict(list)
        for row in target.execute("SELECT bucket_id,block_no,membership,payload,sha256,row_count "
                                  "FROM packed_ads ORDER BY bucket_id,block_no"):
            bucket, block_no, membership, payload, digest, count = row
            assert hashlib.sha256(gzip.decompress(payload)).hexdigest() == digest
            restored = [tuple(x) for x in json.loads(gzip.decompress(payload))]
            assert len(restored) == count <= MAX_ROWS
            assert membership == b"".join(sorted(fingerprint(x[ad_pos])[1] for x in restored))
            by_bucket[bucket].append((membership, restored))
            rebuilt.extend(restored)
        assert sorted(rebuilt, key=lambda x: x[0]) == [tuple(r) for r in source_rows]
        assert len(rebuilt) == len(source_rows)

        # Exercise the actual SQLite lookup shape used by the future runtime adapter.
        # The bucket prefix uses the WITHOUT ROWID primary key; instr() filters the
        # compact membership BLOB, then exact identity is checked after decompression.
        checked = 0
        for row in source_rows:
            bucket, tag = fingerprint(row[ad_pos])
            found = target.execute(
                "SELECT block_no,membership,payload,sha256,row_count FROM packed_ads "
                "WHERE bucket_id=? AND instr(membership,?)>0 ORDER BY block_no",
                (bucket, tag)).fetchall()
            exact = []
            for block_no, membership, payload, digest, count in found:
                raw = gzip.decompress(payload)
                assert hashlib.sha256(raw).hexdigest() == digest
                restored = [tuple(x) for x in json.loads(raw)]
                assert len(restored) == count
                exact.extend(x for x in restored if x[ad_pos] == row[ad_pos])
            assert exact == [tuple(row)]
            checked += 1

        # Missing IDs must never become false matches after exact identity check.
        false_positives = 0
        for i in range(10000):
            value = "synthetic-absent-" + str(i)
            bucket, tag = fingerprint(value)
            found = target.execute(
                "SELECT payload,sha256 FROM packed_ads WHERE bucket_id=? AND instr(membership,?)>0",
                (bucket, tag)).fetchall()
            for payload, digest in found:
                raw = gzip.decompress(payload)
                assert hashlib.sha256(raw).hexdigest() == digest
                assert not any(x[ad_pos] == value for x in json.loads(raw))
            false_positives += len(found)

        source_objects = [r[0] for r in db.execute(
            "SELECT name FROM sqlite_schema WHERE tbl_name=? OR name=?", (TABLE, TABLE))]
        source_pages = {}
        target_pages = {}
        try:
            source_pages = dict(db.execute(
                "SELECT name,SUM(pgsize) FROM dbstat WHERE name IN ("+
                ",".join("?" for _ in source_objects)+") GROUP BY name", source_objects))
            target_pages = dict(target.execute(
                "SELECT name,SUM(pgsize) FROM dbstat GROUP BY name"))
        except Exception:
            source_pages, target_pages = {}, {}
        source_index_bytes = sum(v for k,v in source_pages.items() if k != TABLE)
        source_table_and_index_bytes = sum(source_pages.values())
        packed_table_bytes = target_pages.get("packed_ads")

        baseline_per_row = 1 + nindexes
        present_pos = fields.index("present")
        active_rows = [r for r in source_rows if r[present_pos] == 1]
        inactive_rows = [r for r in source_rows if r[present_pos] == 0]
        inactive_buckets = collections.defaultdict(list)
        for row in inactive_rows:
            inactive_buckets[fingerprint(row[ad_pos])[0]].append(row)
        inactive_blocks = 0
        for rows in inactive_buckets.values():
            start = 0
            while start < len(rows):
                end = min(start + MAX_ROWS, len(rows))
                while True:
                    payload, _ = pack_block(rows[start:end])
                    if len(payload) <= MAX_COMPRESSED_BYTES:
                        break
                    end = start + max(1, (end-start)//2)
                inactive_blocks += 1
                start = end
        mixed_hot_cold_writes = len(active_rows) * baseline_per_row + inactive_blocks
        direct_prefix_rows = 24000
        assert len(source_rows) > direct_prefix_rows
        remaining_rows = source_rows[direct_prefix_rows:]
        remaining_active = [r for r in remaining_rows if r[present_pos] == 1]
        remaining_inactive = [r for r in remaining_rows if r[present_pos] == 0]
        remaining_buckets = collections.defaultdict(list)
        for row in remaining_inactive:
            remaining_buckets[fingerprint(row[ad_pos])[0]].append(row)
        remaining_inactive_blocks = 0
        for rows in remaining_buckets.values():
            start = 0
            while start < len(rows):
                end = min(start + MAX_ROWS, len(rows))
                while True:
                    payload, _ = pack_block(rows[start:end])
                    if len(payload) <= MAX_COMPRESSED_BYTES:
                        break
                    end = start + max(1, (end-start)//2)
                remaining_inactive_blocks += 1
                start = end
        remaining_mixed_writes = len(remaining_active) * baseline_per_row + remaining_inactive_blocks
        report = {
            "status": "offline_packed_block_verified",
            "source_sha256": source_hash,
            "table": TABLE,
            "source_rows": len(source_rows),
            "secondary_and_pk_indexes_counted_by_sqlite": nindexes,
            "baseline_estimated_writes": len(source_rows) * baseline_per_row,
            "baseline_writes_per_source_row": baseline_per_row,
            "active_rows_kept_in_indexed_table": len(active_rows),
            "inactive_rows_packable_as_cold_blocks": len(inactive_rows),
            "inactive_cold_block_writes": inactive_blocks,
            "mixed_active_plus_cold_estimated_writes": mixed_hot_cold_writes,
            "mixed_active_plus_cold_writes_per_source_row": round(mixed_hot_cold_writes / len(source_rows), 6),
            "mixed_active_plus_cold_reduction_factor": round((len(source_rows)*baseline_per_row) / mixed_hot_cold_writes, 2),
            "already_loaded_direct_prefix_rows": direct_prefix_rows,
            "remaining_rows_to_transfer": len(remaining_rows),
            "remaining_active_rows_direct": len(remaining_active),
            "remaining_inactive_rows_packed": len(remaining_inactive),
            "remaining_inactive_block_writes": remaining_inactive_blocks,
            "remaining_mixed_transfer_write_model": remaining_mixed_writes,
            "remaining_mixed_writes_per_row": round(remaining_mixed_writes / len(remaining_rows), 6),
            "remaining_mixed_reduction_vs_four_per_row": round((len(remaining_rows)*baseline_per_row) / remaining_mixed_writes, 2),
            "bucket_count_used": len(buckets),
            "packed_block_rows_max": MAX_ROWS,
            "max_compressed_payload_limit": MAX_COMPRESSED_BYTES,
            "packed_block_writes": blocks,
            "packed_writes_per_source_row": round(blocks / len(source_rows), 6),
            "estimated_write_reduction_factor": round((len(source_rows)*baseline_per_row)/blocks, 2),
            "packed_payload_and_membership_bytes": packed_bytes,
            "source_table_and_index_bytes": source_table_and_index_bytes or None,
            "source_secondary_and_pk_index_bytes": source_index_bytes or None,
            "packed_table_bytes": packed_table_bytes,
            "maximum_blocks_in_one_bucket": max(len(v) for v in by_bucket.values()),
            "average_rows_per_packed_block": round(len(source_rows)/blocks, 2),
            "max_compressed_block_bytes": max_payload,
            "exact_real_id_lookups_verified": checked,
            "synthetic_missing_id_checks": 10000,
            "synthetic_candidate_blocks_after_sql_filter": false_positives,
            "source_order_and_all_values_exact": True,
            "sqlite_integrity_check": "ok",
            "production_reads": 0,
            "production_writes": 0,
            "remote_d1_writes": 0,
            "runtime_adapter_required_before_cutover": True
        }
        target.close()
    db.close()
    print("ADS_PACKED_MODEL_REPORT", json.dumps(report), flush=True)
    Path("ads-packed-model-report.json").write_text(json.dumps(report, indent=2))
    return report

if __name__ == "__main__":
    run()
