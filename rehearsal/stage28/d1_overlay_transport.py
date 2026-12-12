"""D1 REST transport for explicit, independently assigned physical bindings.

No credential or database defaults. The base binding is read-only by design.
Real production use still requires a coordinated writer fence and quota gate.
"""
import json,re,urllib.request,urllib.error,collections
from uuid import UUID
class D1Rest:
    def __init__(self,account,token,db_id,*,readonly,expected_name,allowed_ids):
        if str(UUID(db_id))!=db_id or db_id not in allowed_ids:raise ValueError("Database not explicitly allowlisted")
        if not re.fullmatch(r"[a-f0-9]{32}",account) or not token:raise ValueError("Invalid explicit credentials")
        self.url=f"https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{db_id}"
        self.headers={"Authorization":"Bearer "+token,"Content-Type":"application/json"}
        self.readonly=readonly;self.metrics=collections.Counter();self.uncertain_write=False
        info=self._req("",None)
        if info["uuid"]!=db_id or info["name"]!=expected_name:raise ValueError("Unexpected physical database")
    def _req(self,suffix,body):
        raw=None if body is None else json.dumps(body,ensure_ascii=False).encode()
        if raw is not None and len(raw)>20_000_000:raise ValueError("Request too large")
        try:
            with urllib.request.urlopen(urllib.request.Request(self.url+suffix,data=raw,headers=self.headers),timeout=60) as f:r=json.load(f)
        except urllib.error.HTTPError as e:
            # Do not log full responses: they may contain source records.
            try:codes=[int(x["code"]) for x in json.load(e).get("errors",[]) if "code" in x]
            except Exception:codes=[]
            raise RuntimeError(f"D1 HTTP {e.code}; error codes {codes}") from None
        if not r.get("success"):raise RuntimeError("D1 returned failure")
        return r["result"]
    def _statements(self,stmts):
        if not 0<len(stmts)<=100:raise ValueError("Invalid batch length")
        for s,p in stmts:
            if len(p)>100 or len(s.encode())>100_000:raise ValueError("D1 statement limit")
            if self.readonly and not re.match(r"^\s*(SELECT|EXPLAIN QUERY PLAN SELECT)\b",s,re.I):raise ValueError("Baseline writes forbidden")
        payload={"sql":stmts[0][0],"params":stmts[0][1]} if len(stmts)==1 else {"batch":[{"sql":s,"params":p} for s,p in stmts]}
        self.metrics["http_requests"]+=1
        mutating=any(not re.match(r"^\s*(SELECT|EXPLAIN QUERY PLAN SELECT)\b",s,re.I) for s,p in stmts)
        try:
            rows=self._req("/query",payload)
            if len(rows)!=len(stmts) or any(x.get("success") is False for x in rows):raise RuntimeError("D1 batch failure")
        except Exception:
            # Even an error response can be ambiguous at the network boundary.
            # Do not let a process report a clean cutover release afterward.
            if mutating:self.uncertain_write=True
            raise
        for x in rows:
            m=x.get("meta",{})
            self.metrics["rows_read"]+=m.get("rows_read",0)
            self.metrics["rows_written"]+=m.get("rows_written",0)
            if self.readonly and (m.get("rows_written",0) or m.get("changed_db")):raise RuntimeError("Baseline write detected")
        return rows
    def query(self,s,p=None):
        if not re.match(r"^\s*(SELECT|EXPLAIN QUERY PLAN SELECT)\b",s,re.I) or ";" in s:raise ValueError("Read-only statement required")
        return self._statements([(s,list(p or []))])[0].get("results") or []
    def batch(self,stmts):
        if self.readonly:raise ValueError("Baseline writes forbidden")
        return self._statements([(s,list(p or [])) for s,p in stmts])
    def execute(self,s,p=None):return self.batch([(s,p or [])])
