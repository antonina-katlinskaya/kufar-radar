"""Sparse D1 overlay candidate. No default connection or production IDs.

The immutable baseline is queried independently. Only changed rows and
explicit deletions are stored in the new databases. SQL is restricted to the
known collector/snapshot/notification shapes. A per-role revision protects
copy-on-write transactions against concurrent writers.
"""
import contextlib, re, json, sqlite3, collections
from rehearsal.stage28.cutover_rehearsal import groups_for,ddl_for,colinfo,sequence_map
from rehearsal.stage24.schema_additions import ADDITIONS

ROLES=("bir","ads","bridge","shared")
APPEND={"bir_events","bir_scans","kufar_bridge_events","kufar_import_scans","bir_excluded"}
IDENT=re.compile(r"^[A-Za-z_][A-Za-z_0-9]*$")
def ident(s):
    if not IDENT.fullmatch(s):raise ValueError("Invalid identifier")
    return '"'+s+'"'
def tomb(t):return "overlay_deleted_"+t
def chunks(a,n=75):
    a=list(a)
    for i in range(0,len(a),n):yield a[i:i+n]
def values_sql(t,cols,replace=False):
    return ("INSERT OR REPLACE" if replace else "INSERT")+" INTO "+ident(t)+"("+",".join(map(ident,cols))+") VALUES("+",".join("?" for _ in cols)+")"
def upsert_sql(t,cols,pk):
    other=[c for c in cols if c not in pk]
    return values_sql(t,cols)+" ON CONFLICT("+",".join(map(ident,pk))+") "+("DO UPDATE SET "+",".join(ident(c)+"=excluded."+ident(c) for c in other) if other else "DO NOTHING")
class LocalDB:
    def __init__(self,c):self.c=c;self.reads=0;self.writes=0;self.queries=0
    def query(self,s,p=None):
        self.queries+=1
        cur=self.c.execute(s,p or []);names=[x[0] for x in cur.description]
        a=[dict(zip(names,r)) for r in cur]
        self.reads+=len(a);return a
    def batch(self,stmts):
        self.queries+=1
        old=self.c.total_changes
        with self.c:
            for s,p in stmts:self.c.execute(s,p)
        self.writes+=self.c.total_changes-old
    def execute(self,s,p=None):return self.batch([(s,p or [])])
def metadata(source):
    groups=groups_for(source);meta={}
    for role,ts in groups.items():
        for t in ts:
            cols,pk=colinfo(source,t)
            info={r[1]:r[2] for r in source.execute("PRAGMA table_info("+ident(t)+")")}
            meta[t]={"role":role,"cols":cols,"pk":pk,"types":info,"ddl":ddl_for(source,"table",t)[0],"indexes":ddl_for(source,"index",t),"triggers":ddl_for(source,"trigger",t),"base":True,"seq":sequence_map(source).get(t)}
    # Additional tables are delta-only; no historical rows to consult.
    with contextlib.closing(sqlite3.connect(":memory:")) as d:
        for role,ddls in ADDITIONS.items():
            for sql in ddls:
                if sql.startswith("CREATE TABLE"):
                    d.execute(sql)
                    t=re.search(r"EXISTS (\w+)",sql)[1]
                    if t in meta:continue
                    cols,pk=colinfo(d,t)
                    meta[t]={"role":role,"cols":cols,"pk":pk,"types":{r[1]:r[2] for r in d.execute("PRAGMA table_info("+ident(t)+")")},"ddl":ddl_for(d,"table",t)[0],"indexes":[],"triggers":[],"base":False,"seq":None}
    for role,ddls in ADDITIONS.items():
        for sql in ddls:
            if sql.startswith("CREATE INDEX"):
                t=re.search(r"\bON (\w+)",sql)[1];meta[t]["indexes"].append(sql)
    return meta
def initialize(db,meta,role):
    # This is a new EMPTY delta database. Never run on an existing baseline.
    if db.query("SELECT name FROM sqlite_schema WHERE type='table' AND name<>'_cf_KV'"):raise ValueError("Delta target must be empty")
    stmts=[]
    for t,m in meta.items():
        if m["role"]!=role:continue
        stmts.append((m["ddl"],[]))
        stmts.extend((s,[]) for s in m["indexes"])
        if m["base"] and t not in APPEND:
            cols=m["pk"]
            stmts.append(("CREATE TABLE "+ident(tomb(t))+"("+",".join(ident(k)+" "+m["types"][k]+" NOT NULL" for k in cols)+", PRIMARY KEY("+",".join(map(ident,cols))+")) WITHOUT ROWID",[]))
        if m["seq"] is not None:
            stmts.append(("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",[t,m["seq"]]))
    stmts.extend([("CREATE TABLE overlay_revision(id INTEGER PRIMARY KEY CHECK(id=1),rev INTEGER NOT NULL,expected INTEGER NOT NULL)",[]),
                  ("INSERT INTO overlay_revision VALUES(1,0,0)",[]),
                  ("CREATE TRIGGER overlay_revision_guard BEFORE UPDATE ON overlay_revision WHEN NEW.expected<>OLD.rev OR NEW.rev<>OLD.rev+1 BEGIN SELECT RAISE(ABORT,'overlay revision conflict'); END",[])])
    for part in chunks(stmts,30):db.batch(part)

class Overlay:
    def __init__(self,base,delta,meta,role):
        self.base=base;self.delta=delta;self.meta={k:v for k,v in meta.items() if v["role"]==role};self.role=role
        self.metrics=collections.Counter()
        # The baseline is immutable for this entire runtime, unlike the
        # logical overlay. Keep exact baseline rows (including misses) across
        # local revisions. Bounded separately from the overlay cache.
        self._base_rows={}
        self._base_bytes=0
        self.reset_read_cache()
    def reset_read_cache(self):
        self._cache_rev=None
        self._cache={}
        self._tombs={}
        self._cache_bytes=0
    def cache_at(self,rev):
        if self._cache_rev!=rev:
            self.reset_read_cache()
            self._cache_rev=rev
    def remember(self,t,k,row):
        if t in APPEND or not self.meta[t]["base"]:return
        key=(t,k)
        if key in self._cache:return
        size=len(json.dumps(row,ensure_ascii=False,default=str).encode()) if row is not None else 32
        if len(self._cache)<4096 and self._cache_bytes+size<=32_000_000:
            self._cache[key]=row
            self._cache_bytes+=size
    def deleted_keys(self,t,keys):
        if not keys:return set()
        pk=self.meta[t]["pk"];fields=",".join(map(ident,pk))
        if t not in self._tombs:
            small=self.delta.query("SELECT "+fields+" FROM "+ident(tomb(t))+" LIMIT 513")
            self._tombs[t]={self.key(t,r) for r in small} if len(small)<=512 else None
        known=self._tombs[t]
        if known is not None:return set(keys)&known
        dead=[]
        for part in chunks(sorted(set(keys)),max(1,75//len(pk))):
            cond=" OR ".join("("+" AND ".join(ident(k)+"=?" for k in pk)+")" for _ in part)
            if len(pk)==1:cond=ident(pk[0])+" IN ("+",".join("?" for _ in part)+")"
            dead+=self.delta.query("SELECT "+fields+" FROM "+ident(tomb(t))+" WHERE "+cond,[x for k in part for x in k])
        return {self.key(t,r) for r in dead}
    def rev(self):return self.delta.query("SELECT rev FROM overlay_revision WHERE id=1")[0]["rev"]
    def key(self,t,row):return tuple(row[k] for k in self.meta[t]["pk"])
    def fetch_keys(self,db,t,keys,fields="*"):
        pk=self.meta[t]["pk"];out=[]
        for part in chunks(sorted(set(keys)),max(1,75//len(pk))):
            cond=" OR ".join("("+ " AND ".join(ident(k)+"=?" for k in pk)+")" for _ in part)
            # Single key IN is significantly cheaper than OR expansion.
            if len(pk)==1:cond=ident(pk[0])+" IN ("+",".join("?" for _ in part)+")"
            out+=db.query("SELECT "+fields+" FROM "+ident(t)+" WHERE "+cond,[x for k in part for x in k])
        return out
    def base_keys(self,t,keys):
        keys=set(keys)
        known={k:self._base_rows[t,k] for k in keys if (t,k) in self._base_rows}
        todo=keys-set(known)
        fresh=self.fetch_keys(self.base,t,todo)
        bykey={self.key(t,r):r for r in fresh}
        for k in todo:
            row=bykey.get(k)
            size=len(json.dumps(row,ensure_ascii=False,default=str).encode()) if row is not None else 32
            if len(self._base_rows)<4096 and self._base_bytes+size<=32_000_000:
                self._base_rows[t,k]=row;self._base_bytes+=size
        self.metrics["immutable_cache_hits"]+=len(known)
        return [r for r in known.values() if r is not None]+fresh
    def merged(self,t,where="",params=(),tail=""):
        m=self.meta[t];query="SELECT * FROM "+ident(t)+where+tail
        if not m["base"]:return self.delta.query(query,list(params))
        a=self.base.query(query,list(params));b=self.delta.query(query,list(params))
        if t in APPEND:return a+b
        newkeys={self.key(t,r) for r in b}
        fields=",".join(map(ident,m["pk"]))
        blocked=set(newkeys)
        unknown=[]
        for r in a:
            k=self.key(t,r)
            if k in blocked:continue
            if (t,k) in self._cache:
                if self._cache[t,k]!=r:blocked.add(k)
            else:unknown.append(k)
        if t=="bir_objects" and re.fullmatch(r"\s*WHERE\s+present\s*=\s*1\s*",where,re.I) and not params:
            # present is NOT NULL and CHECK IN (0,1) in the verified schema.
            # Existing present index retrieves only excluded overrides.
            blocked.update(self.key(t,r) for r in self.delta.query("SELECT id FROM bir_objects WHERE present=0"))
        elif where:
            blocked.update(self.key(t,r) for r in self.fetch_keys(self.delta,t,unknown,fields))
        blocked.update(self.deleted_keys(t,unknown))
        out=[r for r in a if self.key(t,r) not in blocked]+b
        if len(out)!=len({self.key(t,r) for r in out}):raise RuntimeError("Duplicate merged key")
        for r in out:self.remember(t,self.key(t,r),r)
        return out
    def read_keys(self,t,keys):
        m=self.meta[t]
        if not keys:return []
        keys=set(keys)
        known={k:self._cache[t,k] for k in keys if (t,k) in self._cache}
        todo=keys-set(known)
        new=self.fetch_keys(self.delta,t,todo)
        if not m["base"]:return new
        remaining=todo-{self.key(t,r) for r in new}
        if t not in APPEND:remaining-=self.deleted_keys(t,remaining)
        found=new+self.base_keys(t,remaining)
        bykey={self.key(t,r):r for r in found}
        for k in todo:self.remember(t,k,bykey.get(k))
        return [r for r in known.values() if r is not None]+found
    def stage(self,tables,rows,*,triggers=False):
        c=sqlite3.connect(":memory:");c.row_factory=sqlite3.Row
        for t in tables:
            m=self.meta[t];c.execute(m["ddl"])
            records=rows.get(t,[])
            if records:c.executemany(values_sql(t,m["cols"]),[tuple(r[k] for k in m["cols"]) for r in records])
            for ddl in m["indexes"]:c.execute(ddl)
            if triggers and m["seq"] is not None:
                seq=self.delta.query("SELECT seq FROM sqlite_sequence WHERE name=?",[t])[0]["seq"]
                c.execute("DELETE FROM sqlite_sequence WHERE name=?",(t,));c.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",(t,seq))
            if triggers:
                for ddl in m["triggers"]:c.execute(ddl)
        c.commit();return c
    BIR_MATCH_SQL="SELECT id,house,CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) AS area FROM bir_objects WHERE present=1 AND json_extract(detail_json,'$.comnat')=? AND json_extract(detail_json,'$.etaj')=? AND CAST(json_extract(detail_json,'$.obschPloschad') AS REAL) BETWEEN ? AND ?"
    def bir_candidate_query(self,sql,params):
        # The real baseline has an efficient matching index. Push the exact
        # predicate AND projection to each physical database instead of
        # reading whole inventory. A changed row suppresses its baseline
        # version even if its new values no longer satisfy this predicate.
        old=self.base.query(sql,params)
        new=self.delta.query(sql,params)
        newids={r["id"] for r in new}
        keys=[(r["id"],) for r in old if r["id"] not in newids]
        blocked=newids|{r["id"] for r in self.fetch_keys(self.delta,"bir_objects",keys,"id")}
        blocked.update(k[0] for k in self.deleted_keys("bir_objects",keys))
        self.metrics["bir_indexed_lookups"]+=1
        return [r for r in old if r["id"] not in blocked]+new
    def _query(self,sql,params):
        if not re.match(r"^\s*SELECT\b",sql,re.I) or ";" in sql:raise ValueError("Unsupported read")
        if self.role=="bir" and sql==self.BIR_MATCH_SQL:
            matched=self.bir_candidate_query(sql,params)
            if matched is not None:return matched
        # Only known census join. Everything else is a single-table statement.
        if re.search(r"\bJOIN\b",sql,re.I):
            expected="SELECT p.profile_id,s.last_success_at FROM kufar_profiles p LEFT JOIN kufar_bridge_state s ON s.profile_id=p.profile_id WHERE p.enabled=1 AND p.source='v7_census' ORDER BY p.profile_id"
            if sql!=expected:raise ValueError("Unsupported join")
            tables=["kufar_profiles","kufar_bridge_state"]
            data={tables[0]:self.merged(tables[0]," WHERE enabled=1 AND source='v7_census'"),tables[1]:self.merged(tables[1])}
        else:
            match=re.search(r"\bFROM\s+(\w+)(?:\s+INDEXED BY\s+\w+)?(.*)$",sql,re.I|re.S)
            if not match or match[1] not in self.meta:raise ValueError("Unsupported table or role")
            t,rest=match[1],match[2].strip();tables=[t]
            if not self.meta[t]["base"]:return self.delta.query(sql,params)
            # Candidate discovery on append-only history needs only projected
            # IDs, not complete historical payloads.
            if t in APPEND and re.fullmatch(r"SELECT (?:DISTINCT )?(?:ad_id|object_id) FROM "+t+r"(?: INDEXED BY \w+)? WHERE observed_at > \?",sql,re.I):
                # The baseline has its original indexes; the delta has them too.
                a=self.base.query(sql,params);b=self.delta.query(sql,params)
                if "DISTINCT" in sql.upper():return list({tuple(x.items()):x for x in a+b}.values())
                return a+b
            # Do not push LIMIT into mutable tables: an override can suppress
            # the newest baseline row. Append-only logs safely take top N.
            tail=""
            suffix=re.search(r"\bORDER BY\b|\bLIMIT\b|\bGROUP BY\b",rest,re.I)
            cond=rest[:suffix.start()].strip() if suffix else rest
            if cond and not cond.upper().startswith("WHERE "):raise ValueError("Unsupported SELECT suffix")
            if t in APPEND and suffix and re.match(r"ORDER BY \w+ DESC LIMIT 1$",rest[suffix.start():],re.I):
                tail=" "+rest[suffix.start():]
            # The actual consumers never bind projection placeholders except
            # the Bir freshness aggregate; those belong to the local SQL.
            before=sql[:match.start()].count("?")
            n=cond.count("?")
            pk=self.meta[t]["pk"]
            point=re.match(r"WHERE "+pk[0]+r"\s*=\s*\?",cond,re.I) if len(pk)==1 else None
            points=re.match(r"WHERE "+pk[0]+r"\s+IN\s*\(([?,\s]+)\)",cond,re.I) if len(pk)==1 else None
            if point:data={t:self.read_keys(t,[(params[before],)])}
            elif points:
                size=points[1].count("?")
                data={t:self.read_keys(t,[(x,) for x in params[before:before+size] if x is not None])}
            else:data={t:self.merged(t," "+cond if cond else "",params[before:before+n],tail)}
        with contextlib.closing(self.stage(tables,data)) as c:return [dict(r) for r in c.execute(sql,params)]
    def query(self,sql,params=None):
        params=list(params or [])
        # A query confined to a delta-only table is already an atomic D1
        # read. No multi-database consistency check or local SQLite staging.
        if re.match(r"^\s*SELECT\b",sql,re.I) and ";" not in sql and not re.search(r"\b(?:JOIN|UNION|WITH|SELECT\s+.*\bSELECT)\b",sql,re.I|re.S):
            m=re.search(r"\bFROM\s+(\w+)\b",sql,re.I)
            if m and m[1] in self.meta and not self.meta[m[1]]["base"] and len(re.findall(r"\bFROM\b",sql,re.I))==1:
                return self.delta.query(sql,params)
        for _ in range(3):
            rev=self.rev();self.cache_at(rev);out=self._query(sql,list(params or []))
            if self.rev()==rev:return out
        raise RuntimeError("Concurrent overlay changes; retry read")
    def _write_keys(self,sql,p):
        # Extract exact affected PK for the known SQL shapes. Unknown writes
        # fail closed instead of silently scanning or modifying the baseline.
        insert=re.match(r"INSERT(?: OR (?:IGNORE|REPLACE))? INTO (\w+)\(([^)]+)\)\s*(VALUES\(|SELECT\s+)",sql,re.I)
        if insert:
            t=insert[1];m=self.meta[t];cols=insert[2].split(",")
            if t in APPEND and m["seq"] is not None and m["pk"][0] not in cols:return t,[]
            if len(m["pk"])!=1:raise ValueError("Unsupported composite insert")
            pk=m["pk"][0]
            if pk not in cols and m["seq"] is not None:return t,[]
            i=cols.index(pk)
            expr=sql[insert.end():].split(")",1)[0] if insert[3].upper().startswith("VALUES") else sql[insert.end():].split(" WHERE ",1)[0]
            vals=expr.split(",");v=vals[i].strip()
            if v=="?":return t,[(p[sum(x.strip()=="?" for x in vals[:i])],)]
            if re.fullmatch(r"'[^']*'",v):return t,[(v[1:-1],)]
            raise ValueError("Unsupported insert key")
        update=re.match(r"(?:UPDATE|DELETE FROM)\s+(\w+)\b",sql,re.I)
        if update:
            t=update[1];m=self.meta[t]
            if len(m["pk"])!=1:raise ValueError("Unsupported composite mutation")
            pk=m["pk"][0]
            where=re.search(r"\bWHERE\s+"+pk+r"\s*=\s*(\?|'[^']*')",sql,re.I)
            if not where:raise ValueError("Mutation requires explicit key")
            v=where[1]
            return t,[(p[sql[:where.start(1)].count("?")],)] if v=="?" else [(v[1:-1],)]
        raise ValueError("Unknown mutation")
    def batch(self,stmts):
        # DDL statements emitted by old collectors are no-ops only if already
        # initialized. Nothing else is accepted here.
        stmts=[(s,list(p or [])) for s,p in stmts if not re.match(r"CREATE (?:TABLE|INDEX) IF NOT EXISTS (?:pending_proposals|pending_proposals_version_ad|proposal_applied_versions|kufar_bridge_seen_state)\b",s)]
        if not stmts:return []
        rev=self.rev();self.cache_at(rev);keys=collections.defaultdict(set)
        for sql,p in stmts:
            t,k=self._write_keys(sql,p);keys[t].update(k)
            if "FROM proposal_applied_versions" in sql:
                keys["proposal_applied_versions"].update(k)
        before={t:self.read_keys(t,k) for t,k in keys.items()}
        with contextlib.closing(self.stage(keys,before,triggers=True)) as c:
            oldseqs={t:c.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(t,)).fetchone()[0] for t in keys if self.meta[t]["seq"] is not None}
            with c:
                for sql,p in stmts:c.execute(sql,p)
            physical=[("UPDATE overlay_revision SET rev=?,expected=? WHERE id=1",[rev+1,rev])]
            logical=0
            committed_rows={}
            for t,old in before.items():
                m=self.meta[t]
                a={self.key(t,r):r for r in old};b={self.key(t,r):dict(r) for r in c.execute("SELECT * FROM "+ident(t))}
                for k,r in b.items():
                    if a.get(k)==r:continue
                    logical+=1
                    committed_rows[t,k]=r
                    if m["base"] and t not in APPEND:
                        # Only delete tombstone if one exists, not on every update.
                        pk=m["pk"];cond=" AND ".join(ident(x)+"=?" for x in pk)
                        if k in self.deleted_keys(t,[k]):
                            physical.append(("DELETE FROM "+ident(tomb(t))+" WHERE "+cond,list(k)))
                    physical.append((upsert_sql(t,m["cols"],m["pk"]),[r[x] for x in m["cols"]]))
                for k in a.keys()-b.keys():
                    logical+=1
                    committed_rows[t,k]=None
                    cond=" AND ".join(ident(x)+"=?" for x in m["pk"])
                    physical.append(("DELETE FROM "+ident(t)+" WHERE "+cond,list(k)))
                    if m["base"] and t not in APPEND:physical.append((values_sql(tomb(t),m["pk"],True),list(k)))
                # Explicit AUTOINCREMENT values in the physical INSERT update
                # sqlite_sequence automatically. Sequence gaps from ignored
                # inserts are retained as well.
                if m["seq"] is not None:
                    seq=c.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(t,)).fetchone()[0]
                    oldseq=oldseqs[t]
                    if seq!=oldseq and not any(r[m["pk"][0]]==seq for r in b.values()):physical.append(("UPDATE sqlite_sequence SET seq=? WHERE name=?",[seq,t]))
            if len(physical)>100:raise RuntimeError("Overlay atomic batch exceeds safe statement bound")
            if logical or len(physical)>1:
                # Revision guard is the first statement of the atomic batch.
                try:self.delta.batch(physical)
                except Exception:
                    self.reset_read_cache()
                    raise
                else:
                    # The CAS guard proves no intervening commit before ours.
                    # Retain exact unaffected rows; a subsequent external
                    # revision still invalidates the entire logical cache.
                    # Tombstone lists may have changed; re-read lazily.
                    self._cache_rev=rev+1
                    self._tombs={}
                    for (t,k),row in committed_rows.items():
                        key=(t,k)
                        if key in self._cache:
                            old=self._cache.pop(key)
                            self._cache_bytes-=len(json.dumps(old,ensure_ascii=False,default=str).encode()) if old is not None else 32
                        self.remember(t,k,row)
            elif self.rev()!=rev:raise RuntimeError("Concurrent overlay changes; retry write")
            self.metrics["logical_mutations"]+=logical;self.metrics["physical_statements"]+=len(physical) if logical or len(physical)>1 else 0
            self.metrics["batches"]+=1
        return []
    def execute(self,sql,params=None):return self.batch([(sql,params or [])])
