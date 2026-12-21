"""Offline end-to-end model for the packed ads candidate transfer."""
import json, os
from pathlib import Path
import bir_compact_copy_plan as p
from bir_ads_packed_model import load_snapshot
from bir_ads_packed_copy import build_ads_archive, make_archive_parts, BLOCKS, PROFILE_INDEX

def main():
    assert os.environ["GITHUB_REPOSITORY"]=="antonina-katlinskaya/kufar-radar"
    db,manifest,source_hash=load_snapshot()
    expected=next(x["rows"] for x in manifest["tables"] if x["table"]=="kufar_ads_live")
    archive=build_ads_archive(db,expected_rows=expected)
    parts,prepared=make_archive_parts(archive,100000,part_size=100)
    assert len(parts)==len(prepared)
    assert sum(x["source_rows"] for x in parts if x["table"]==BLOCKS)==expected
    assert all(x["source_rows"]==0 for x in parts if x["table"]==PROFILE_INDEX)
    assert len({x["part"] for x in parts})==len(parts)
    max_sql=max(len(line.encode()) for part in prepared.values() for line in part["lines"])
    assert max_sql<=p.MAX_SQL_BYTES
    block_count=len(archive["block_rows"])
    index_count=len(archive["profile_index_rows"])
    part_count=len(parts)
    write_model=block_count+index_count+2*part_count
    report={
      "status":"full_packed_ads_copy_model_verified",
      "source_sha256":source_hash,
      "source_rows":archive["source_rows"],
      "active_rows":archive["active_rows"],
      "inactive_rows":archive["inactive_rows"],
      "profile_count":archive["profile_count"],
      "archive_block_rows":block_count,
      "profile_index_block_rows":index_count,
      "copy_parts":part_count,
      "source_rows_covered_by_archive_blocks":sum(x["source_rows"] for x in parts if x["table"]==BLOCKS),
      "maximum_sql_statement_bytes":max_sql,
      "maximum_archive_block_bytes":max(len(x[3]) for x in archive["block_rows"]),
      "maximum_profile_index_block_bytes":max(len(x[2]) for x in archive["profile_index_rows"]),
      "estimated_archive_and_index_writes":block_count+index_count,
      "estimated_progress_ledger_writes":2*part_count,
      "total_conservative_write_model":write_model,
      "conservative_writes_per_source_ad":round(write_model/archive["source_rows"],6),
      "reduction_vs_four_writes_per_source_ad":round(4*archive["source_rows"]/write_model,2),
      "live_ads_table_rows_in_candidate":0,
      "production_reads":0,
      "production_writes":0,
      "remote_d1_writes":0
    }
    Path("bir-ads-packed-copy-model-report.json").write_text(json.dumps(report,indent=2))
    print("BIR_ADS_PACKED_COPY_MODEL_REPORT",json.dumps(report),flush=True)
    db.close()

if __name__=="__main__":main()
