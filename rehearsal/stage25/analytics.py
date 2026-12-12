"""Independent-database analytics readback for the isolated system test.
Uses paged key reads on each source, not SQLite ATTACH or cross-D1 SQL.
The local staging database is disposable, not a proposed production cache.
"""
def quote(s):
    return '"'+s.replace('"','""')+'"'

def copy_table(src,dst,name,*,batch=200):
    ddl=src.execute("SELECT sql FROM sqlite_schema WHERE type='table' AND name=?",(name,)).fetchone()[0]
    dst.execute(ddl)
    cols=[r[1] for r in src.execute("PRAGMA table_info("+quote(name)+")")]
    # rowid paging avoids a growing OFFSET and keeps large payloads bounded.
    last=None
    n=0
    while True:
        where=" WHERE rowid>?" if last is not None else ""
        args=(last,batch) if last is not None else (batch,)
        rows=src.execute("SELECT rowid,* FROM "+quote(name)+where+" ORDER BY rowid LIMIT ?",args).fetchall()
        if not rows:break
        dst.executemany("INSERT INTO "+quote(name)+"("+",".join(quote(c) for c in cols)+") VALUES("+",".join("?" for _ in cols)+")",(tuple(r)[1:] for r in rows))
        n+=len(rows)
        last=rows[-1][0]
    for sql, in src.execute("SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",(name,)):
        dst.execute(sql)
    return n

def build_analytics_stage(conns,dst,views):
    tables={
        "bir":("bir_objects",),
        "ads":("kufar_ads_live",),
        "bridge":("kufar_reference_snapshot","kufar_match_proposals","kufar_employee_profile_map"),
    }
    copied={}
    for role, names in tables.items():
        for name in names:
            copied[name]=copy_table(conns[role],dst,name)
    allowed={"bir_current_residential","bir_kufar_comparison","bir_kufar_live_comparison","bir_kufar_strong_candidates","kufar_ad_employee"}
    if set(views)!=allowed:
        raise RuntimeError("Unexpected analytics view inventory; review schema before proceeding")
    for name in sorted(views,key=lambda n:n!="bir_current_residential"):
        dst.execute(views[name])
    dst.commit()
    return copied
