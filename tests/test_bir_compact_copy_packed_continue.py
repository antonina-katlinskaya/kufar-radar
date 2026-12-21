import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import bir_compact_copy_bootstrap as bootstrap
import bir_compact_copy_continue as continuation
import bir_ads_packed_copy as packed

def test_packed_bootstrap_keeps_live_ads_empty_and_creates_archive_tables():
    assert bootstrap.TARGET_TABLES == ("kufar_profiles",)
    assert any("CREATE TABLE kufar_ads_cold_blocks" in sql for sql in bootstrap.ADS_ARCHIVE_DDL)
    assert any("CREATE TABLE kufar_ads_profile_index" in sql for sql in bootstrap.ADS_ARCHIVE_DDL)
    assert {x[1] for x in bootstrap.ADS_ARCHIVE_OBJECTS} == {
        "kufar_ads_cold_blocks","kufar_ads_profile_index"
    }

def test_progress_ledger_counts_source_ads_not_archive_index_rows():
    block_part={"part":10,"table":packed.BLOCKS,"rows":4,"source_rows":500,"sha256":"a"}
    index_part={"part":11,"table":packed.PROFILE_INDEX,"rows":7,"source_rows":0,"sha256":"b"}
    profile_part={"part":12,"table":"kufar_profiles","rows":20,"sha256":"c"}
    tables=[packed.BLOCKS,packed.PROFILE_INDEX,"kufar_profiles"]
    ledger=[continuation.descriptor(x) for x in (block_part,index_part,profile_part)]
    sums=continuation.validate_ledger(ledger,[block_part,index_part,profile_part],tables)
    assert sums=={packed.BLOCKS:500,packed.PROFILE_INDEX:0,"kufar_profiles":20}
    assert ledger[0][4:6]==(500,500)
    assert ledger[1][4:6]==(0,0)

def test_archive_prepared_part_uses_exact_precomputed_sql_and_verify_rows():
    row=(3,0,b"\x01\x02",b"\x03\x04","digest",2)
    verify=(3,0,"0102","0304","digest",2)
    lines=["INSERT INTO kufar_ads_cold_blocks VALUES(3,0,X'0102',X'0304','digest',2)"]
    prepared={99:{"keys":list(packed.BLOCK_KEYS),"verify_fields":list(packed.BLOCK_VERIFY_FIELDS),"lines":lines,"expected":[verify]}}
    part={"part":99,"table":packed.BLOCKS,"rows":1,"sha256":continuation.b.sha(continuation.b.sql_bytes(lines))}
    result=continuation.prepared_part(None,[],part,{},prepared)
    assert result[0]==packed.BLOCKS
    assert result[1]==list(packed.BLOCK_KEYS)
    assert result[2]==list(packed.BLOCK_VERIFY_FIELDS)
    assert result[3]==lines and result[4]==[verify]

def test_verify_range_uses_hex_projection_for_archive_blobs(monkeypatch):
    expected=[(3,0,"0102","0304","digest",2)]
    prepared=(packed.BLOCKS,list(packed.BLOCK_KEYS),list(packed.BLOCK_VERIFY_FIELDS),[],expected)
    calls=[]
    def fake_query(sql,params=()):
        calls.append(sql)
        return {"results":[{"c0":3,"c1":0,"c2":"0102","c3":"0304","c4":"digest","c5":2}]}
    monkeypatch.setattr(continuation.b,"query",fake_query)
    continuation.verify_range(prepared)
    assert "hex(membership) AS c2" in calls[0]
    assert "hex(payload) AS c3" in calls[0]
