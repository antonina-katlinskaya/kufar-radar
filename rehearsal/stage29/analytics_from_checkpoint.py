"""Analytics from an independently recovered sparse checkpoint.

Only local recovered files are read. Original five view definitions are
preserved, and overridden/deleted rows are merged before running the SQL.
This is a point-in-time analytical database, not the live publication source.
"""
import contextlib,tempfile
from pathlib import Path
import pysqlite3 as sqlite
from rehearsal.stage28.overlay_proof import merged_rows
from rehearsal.stage28.cutover_rehearsal import colinfo,ddl_for,statement
from rehearsal.stage29.sparse_checkpoint import open_db,restore
from rehearsal.stage27.verify import q
TABLES={"bir":("bir_objects",),"ads":("kufar_ads_live",),"bridge":("kufar_reference_snapshot","kufar_match_proposals","kufar_employee_profile_map")}
VIEWS={"bir_current_residential","bir_kufar_comparison","bir_kufar_live_comparison","bir_kufar_strong_candidates","kufar_ad_employee"}
def build(recovered,destination):
    root=Path(recovered);dest=Path(destination)
    if dest.exists():raise FileExistsError("Refuse to replace analytics database")
    dest.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sparse-analytics-",dir=dest.parent) as tmp:
        target=Path(tmp)/"analytics.sqlite"
        with contextlib.closing(open_db(root/"baseline.sqlite")) as base,contextlib.closing(sqlite.connect(str(target))) as out:
            views=dict(base.execute("SELECT name,sql FROM sqlite_schema WHERE type='view'"))
            if set(views)!=VIEWS:raise RuntimeError("Unexpected analytics schema")
            counts={}
            for role,names in TABLES.items():
                with contextlib.closing(open_db(root/(role+".sqlite"))) as delta:
                    for name in names:
                        cols,_=colinfo(base,name)
                        out.execute(ddl_for(base,"table",name)[0])
                        cur=out.executemany(statement(name,cols),merged_rows(base,delta,name))
                        counts[name]=out.execute("SELECT COUNT(*) FROM "+q(name)).fetchone()[0]
                        for sql in ddl_for(base,"index",name):out.execute(sql)
            for name in sorted(views,key=lambda n:n!="bir_current_residential"):out.execute(views[name])
            out.commit()
            if out.execute("PRAGMA integrity_check").fetchone()[0]!="ok":raise RuntimeError("Analytics integrity failure")
        target.rename(dest)
    return counts
def from_encrypted(anchor,anchor_sha,delta,private,destination):
    # All ciphertext, archive references and physical role fingerprints are
    # verified first; temporary recovered plaintext is removed afterwards.
    with tempfile.TemporaryDirectory(prefix="analytics-recovery-") as tmp:
        recovered=Path(tmp)/"verified"
        restore(anchor,anchor_sha,delta,private,recovered)
        return build(recovered,destination)
