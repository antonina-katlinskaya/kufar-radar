"""Explicit runtime routing for the selected sparse architecture.

No implicit production config, no initialization on startup, no fallback to
legacy writes. Physical identities and baseline cut are verified before any
application operation. A gate owner is held for an entire process.
"""
import contextlib, hashlib, json, os, re, sqlite3, uuid
from pathlib import Path
from rehearsal.stage28.overlay_runtime import Overlay,metadata,ROLES
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage29.d1_cutover_gate import RemoteGate
from rehearsal.stage29.baseline_freeze import verify as verify_seal,SEAL
from rehearsal.stage24.source_snapshot import history_db

ORIGINAL={"bir_events","bir_excluded","bir_objects","bir_scans","kufar_ads_live","kufar_bridge_events","kufar_bridge_seen_state","kufar_bridge_state","kufar_employee_profile_map","kufar_import_scans","kufar_match_proposals","kufar_price_alert_queue","kufar_price_alert_state","kufar_profile_cycle_seen","kufar_profiles","kufar_reference_snapshot","service_state"}
PROTECTED_IDS={"d8dd0219-8070-4f48-980d-312eba26209e","43422bcb-fce7-4ddc-adc7-e9bf457f2837","fdb1168b-6b59-4c78-8986-8b1b68c36929","9799b529-da66-482b-a725-3b8cd036f935"}
def canonical(x):return json.dumps(x,ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
def digest(x):return hashlib.sha256(canonical(x)).hexdigest()
SCHEMA_SQL="SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' AND name<>'_cf_KV' ORDER BY type,name"
def schema_metadata(base,schema=None):
    # Rebuild the original DDL and AUTOINCREMENT values from metadata only.
    # Seal objects are not copied as operational schema or considered roles.
    if schema is None:schema=base.query(SCHEMA_SQL)
    original=[r for r in schema if r["tbl_name"] in ORIGINAL and not r["name"].startswith("stage29_")]
    if {r["name"] for r in original if r["type"]=="table"}!=ORIGINAL:raise RuntimeError("Unexpected baseline schema")
    seq=base.query("SELECT name,seq FROM sqlite_sequence ORDER BY name")
    if any(r["name"] not in ORIGINAL for r in seq):raise RuntimeError("Unexpected baseline sequence")
    with contextlib.closing(sqlite3.connect(":memory:")) as c:
        for kind in ("table","index","trigger"):
            for row in original:
                if row["type"]==kind:c.execute(row["sql"])
        for row in seq:c.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)",[row["name"],row["seq"]])
        c.commit()
        meta=metadata(c)
    return meta,digest({"schema":original,"sequences":seq})
def validate_config(cfg):
    if set(cfg)!={"version","cut_id","epoch","schema_digest","bindings"} or cfg["version"]!=1:raise ValueError("Invalid runtime config")
    if not isinstance(cfg["cut_id"],str) or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}",cfg["cut_id"]):raise ValueError("Invalid cut ID")
    if not isinstance(cfg["epoch"],int) or cfg["epoch"]<1:raise ValueError("Invalid epoch")
    if not re.fullmatch(r"[0-9a-f]{64}",cfg["schema_digest"]):raise ValueError("Invalid schema fingerprint")
    bindings=cfg["bindings"]
    if set(bindings)!={"baseline",*ROLES}:raise ValueError("Missing or unexpected physical role")
    ids=set()
    for role,entry in bindings.items():
        if set(entry)!={"id","name"}:raise ValueError("Invalid physical binding")
        if str(uuid.UUID(entry["id"]))!=entry["id"] or not entry["name"]:raise ValueError("Invalid database identity")
        if entry["id"] in ids:raise ValueError("Physical roles must be independent")
        if role!="baseline" and entry["id"] in PROTECTED_IDS:raise ValueError("Refuse protected database as delta")
        if role!="baseline" and not entry["name"].startswith("bir-overlay-"):raise ValueError("Unexpected delta name")
        ids.add(entry["id"])
    return cfg
class Runtime:
    def __init__(self,cfg,clients):
        self.cfg=validate_config(cfg)
        if set(clients)!={"baseline",*ROLES}:raise ValueError("Wrong client roles")
        self.clients=clients;self.base=clients["baseline"]
        schema=self.base.query(SCHEMA_SQL)
        seal=verify_seal(self.base,ORIGINAL,schema=schema)
        if len(seal)!=1 or seal[0]["cut_id"]!=cfg["cut_id"]:raise RuntimeError("Baseline not sealed for this cut")
        meta,fingerprint=schema_metadata(self.base,schema=schema)
        if fingerprint!=cfg["schema_digest"]:raise RuntimeError("Baseline schema/sequence fingerprint differs")
        self.dbs={}
        for role in ROLES:
            d=clients[role]
            identity=d.query("SELECT role,cut_id,schema_digest FROM overlay_identity WHERE id=1")
            if identity!=[{"role":role,"cut_id":cfg["cut_id"],"schema_digest":fingerprint}]:raise RuntimeError("Physical delta identity differs")
            self.dbs[role]=Overlay(self.base,d,meta,role)
            self.dbs[role].rev()
        self.gate=RemoteGate(clients["shared"])
        scope=clients["shared"].query("SELECT sql FROM sqlite_schema WHERE name='cutover_single_scope'")
        if len(scope)!=1 or "cutover scope already active" not in scope[0]["sql"]:raise RuntimeError("Scoped admission guard missing")
        self.trial_meta=meta if cfg["cut_id"].startswith("trial-") else None
        self.owner=None
    def acquire(self,run_id):
        if self.owner is not None:raise RuntimeError("Already admitted")
        state,_=self.gate.state()
        if state!={"mode":"overlay","epoch":self.cfg["epoch"],"closed":0}:raise RuntimeError("Runtime epoch unavailable")
        if self.trial_meta is not None:
            from .trial_meter import for_cut
            from .trial_bundle import validate_trial
            validate_trial(self.clients,self.cfg,self.trial_meta,for_cut(self.trial_meta,self.cfg))
        self.gate.enter(run_id,"overlay",self.cfg["epoch"])
        self.owner=run_id
    def release(self):
        if self.owner is None:raise RuntimeError("Runtime not admitted")
        if any(getattr(c,"uncertain_write",False) for c in self.clients.values()):raise RuntimeError("Uncertain write acknowledgement; owner retained for reconciliation")
        self.gate.leave(self.owner,"overlay",self.cfg["epoch"])
        if any(x["run_id"]==self.owner for x in self.gate.state()[1]):raise RuntimeError("Gate release not confirmed")
        self.owner=None
    def role(self,role):
        if self.owner is None:raise RuntimeError("Runtime not admitted")
        return self.dbs[role]
    def reader(self):
        return history_db(bir_db=self.role("bir"),ads_db=self.role("ads"),bridge_db=self.role("bridge"))
    def metrics(self):
        return {r:dict(d.metrics) if hasattr(d,"metrics") else {"local_queries":d.queries,"local_rows_returned":d.reads,"local_row_changes":d.writes,**({"read_proxy":d.stats["read_proxy"],"bytes_returned":d.stats["bytes_returned"]} if hasattr(d,"stats") else {})} for r,d in self.clients.items()}
def remote_runtime(path):
    cfg=validate_config(json.loads(Path(path).read_text()))
    account=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    allowed={v["id"] for v in cfg["bindings"].values()}
    clients={r:D1Rest(account,token,v["id"],readonly=r=="baseline",expected_name=v["name"],allowed_ids=allowed) for r,v in cfg["bindings"].items()}
    return Runtime(cfg,clients)
SCOPED_GATE_DDL="""CREATE TRIGGER cutover_single_scope BEFORE INSERT ON cutover_owners
WHEN instr(NEW.run_id,':')=0 OR EXISTS(
 SELECT 1 FROM cutover_owners
 WHERE substr(run_id,1,instr(run_id,':')-1)=substr(NEW.run_id,1,instr(NEW.run_id,':')-1))
BEGIN SELECT RAISE(ABORT,'cutover scope already active'); END"""
def new_run_id(kind):
    if kind not in ("bir","nightly","bridge","radar","alerts","export","checkpoint","analytics"):raise ValueError("Unknown runtime scope")
    scope="bir" if kind=="nightly" else kind
    return scope+":"+os.getenv("GITHUB_RUN_ID","manual")+":"+str(uuid.uuid4())
