import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github" / "scripts"))
import bir_ads_packed_copy as packed

def test_full_ads_archive_and_profile_index_are_lossless():
    db=sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE kufar_ads_live(
      ad_id TEXT NOT NULL PRIMARY KEY,
      profile_id TEXT NOT NULL,
      observed_at TEXT,
      list_time TEXT,
      price_eur REAL,
      price_byn REAL,
      area REAL,
      rooms INTEGER,
      floor TEXT,
      address TEXT,
      title TEXT,
      url TEXT,
      raw_json TEXT,
      first_seen TEXT,
      last_seen TEXT,
      present INTEGER NOT NULL
    )""")
    rows=[]
    for i in range(500):
        profile="profile-"+str(i%25)
        rows.append((f"ad-{i:06d}",profile,"2026-12-18T00:00:00Z","2026-12-17",1000+i,3000+i,40.5,2,"3","Minsk","Listing "+str(i),"https://example.test/"+str(i),json.dumps({"description":"x"*300,"i":i}),"2026-12-01","2026-12-18",1 if i%4 else 0))
    for i in range(6500):
        rows.append((f"large-{i:06d}","large-profile","2026-12-18T00:00:00Z","2026-12-17",2000+i,4000+i,50.5,3,"5","Minsk","Large "+str(i),"https://example.test/large/"+str(i),json.dumps({"description":"y"*250,"i":i}),"2026-12-01","2026-12-18",1 if i%5 else 0))
    db.executemany("INSERT INTO kufar_ads_live VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",rows)
    archive=packed.build_ads_archive(db,expected_rows=len(rows))
    assert archive["source_rows"]==7000
    assert archive["active_rows"]+archive["inactive_rows"]==7000
    assert archive["profile_count"]==26
    large_blocks=[r for r in archive["profile_index_rows"] if r[0]=="large-profile"]
    assert len(large_blocks)>=3
    assert sum(r[4] for r in large_blocks)==6500
    assert all(len(r[2])<=packed.INDEX_MAX_COMPRESSED_BYTES for r in archive["profile_index_rows"])
    parts,prepared=packed.make_archive_parts(archive,1000,part_size=17)
    assert parts and len(parts)==len(prepared)
    block_parts=[p for p in parts if p["table"]==packed.BLOCKS]
    index_parts=[p for p in parts if p["table"]==packed.PROFILE_INDEX]
    assert sum(p["source_rows"] for p in block_parts)==7000
    assert all(p["source_rows"]==0 for p in index_parts)
    assert sum(p["rows"] for p in block_parts)==len(archive["block_rows"])
    assert sum(p["rows"] for p in index_parts)==len(archive["profile_index_rows"])
    for part in parts:
        data=prepared[part["part"]]
        assert len(data["lines"])==part["rows"]
        assert len(data["expected"])==part["rows"]
        assert data["table"]==part["table"]
    db.close()

if __name__=="__main__":
    test_full_ads_archive_and_profile_index_are_lossless()
    print("packed ads copy tests passed")
