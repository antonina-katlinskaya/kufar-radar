"""Offline lossless model for a compact per-profile active/inactive ad index.
Reads only the verified encrypted snapshot. No D1 API calls or production writes.
"""
import gzip, hashlib, json, os, collections
from pathlib import Path
import bir_compact_copy_plan as p
from bir_ads_packed_model import load_snapshot, fingerprint, pack_block, MAX_ROWS, MAX_COMPRESSED_BYTES

TABLE = "kufar_ads_live"
VERSION = 1

def main():
    assert os.environ["GITHUB_REPOSITORY"] == "antonina-katlinskaya/kufar-radar"
    db, manifest, source_hash = load_snapshot()
    fields, keys, fp_fields, nindexes = p.shape(db, TABLE)
    rows = list(p.ordered(db, TABLE, fields, keys))
    planned = next(x for x in manifest["tables"] if x["table"] == TABLE)
    assert len(rows) == planned["rows"] == 50497
    ad_pos, profile_pos, present_pos = (fields.index(x) for x in ("ad_id","profile_id","present"))

    profiles = collections.defaultdict(lambda: {"active": [], "inactive": []})
    buckets = collections.defaultdict(list)
    for row in rows:
        ad_id = str(row[ad_pos])
        profile_id = str(row[profile_pos])
        assert ad_id and profile_id
        status = "active" if int(row[present_pos]) == 1 else "inactive"
        profiles[profile_id][status].append(ad_id)
        buckets[fingerprint(ad_id)[0]].append(row)

    index_bytes = 0
    index_rows = 0
    max_index_bytes = 0
    max_profile_ads = 0
    total_active = total_inactive = 0
    for profile_id, state in profiles.items():
        active = sorted(state["active"])
        inactive = sorted(state["inactive"])
        assert len(active) == len(set(active)) and len(inactive) == len(set(inactive))
        assert not set(active).intersection(inactive)
        entries = [(True, value) for value in active] + [(False, value) for value in inactive]
        for start in range(0, len(entries), 3000):
            part = entries[start:start+3000]
            block_active = [value for is_active,value in part if is_active]
            block_inactive = [value for is_active,value in part if not is_active]
            raw = json.dumps({"v": VERSION, "active": block_active, "inactive": block_inactive},
                             ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
            payload = gzip.compress(raw, compresslevel=9, mtime=0)
            restored = json.loads(gzip.decompress(payload))
            assert restored == {"v": VERSION, "active": block_active, "inactive": block_inactive}
            assert hashlib.sha256(gzip.decompress(payload)).hexdigest() == hashlib.sha256(raw).hexdigest()
            assert len(payload) <= 30000
            index_bytes += len(payload)
            index_rows += 1
            max_index_bytes = max(max_index_bytes, len(payload))
        max_profile_ads = max(max_profile_ads, len(active)+len(inactive))
        total_active += len(active)
        total_inactive += len(inactive)

    archive_blocks = 0
    max_bucket_blocks = 0
    for bucket_rows in buckets.values():
        start = 0
        count = 0
        while start < len(bucket_rows):
            end = min(start + MAX_ROWS, len(bucket_rows))
            while True:
                payload, _ = pack_block(bucket_rows[start:end])
                if len(payload) <= MAX_COMPRESSED_BYTES:
                    break
                end = start + max(1, (end-start)//2)
            count += 1
            archive_blocks += 1
            start = end
        max_bucket_blocks = max(max_bucket_blocks, count)

    assert total_active + total_inactive == len(rows)
    estimated_writes = archive_blocks + index_rows
    report = {
        "status": "offline_profile_index_verified",
        "source_sha256": source_hash,
        "table": TABLE,
        "source_rows": len(rows),
        "active_rows": total_active,
        "inactive_rows": total_inactive,
        "profile_count": len(profiles),
        "profile_index_rows": index_rows,
        "profile_index_compressed_bytes": index_bytes,
        "maximum_profile_index_bytes": max_index_bytes,
        "maximum_ads_in_one_profile": max_profile_ads,
        "profile_index_round_trip": True,
        "archive_blocks": archive_blocks,
        "estimated_archive_plus_profile_index_writes": estimated_writes,
        "estimated_writes_per_source_row": round(estimated_writes/len(rows), 6),
        "estimated_reduction_vs_four_writes_per_row": round((4*len(rows))/estimated_writes, 2),
        "production_reads": 0,
        "production_writes": 0,
        "remote_d1_writes": 0,
        "runtime_adapter_required_before_cutover": True
    }
    db.close()
    print("ADS_PROFILE_INDEX_MODEL_REPORT", json.dumps(report), flush=True)
    Path("ads-profile-index-model-report.json").write_text(json.dumps(report, indent=2))

if __name__ == "__main__":
    main()
