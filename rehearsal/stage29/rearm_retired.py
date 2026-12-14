"""One-time reset of the four preserved inactive roles. Shared gate goes last."""
import base64,json,os,subprocess,tempfile
from pathlib import Path
from rehearsal.stage27.envelope import sha
from rehearsal.stage28.d1_overlay_transport import D1Rest
from rehearsal.stage28.overlay_runtime import ident
from .capture_delta import Budget,dump_db
from .daily_checkpoint import account_usage
from .prepare_inactive_roles import BINDINGS,SCHEMA,plan,verify
from .runtime_entry import schema_metadata
from .retire_trial import guards,installed,require
from .preserve_roles import CUT,OWNER,MANIFEST,read,DDL
from .writer_control import REPO,NEW,OLD,CHILD,schedules,public,request
from .ads_recovery import DEST

ORDER=("ads","bir","bridge","shared")
def run(root):
    require(os.environ["GITHUB_REPOSITORY"]==REPO and os.environ["GITHUB_REF"]=="refs/heads/main" and
            os.environ["GITHUB_RUN_ATTEMPT"]=="1" and os.environ["GITHUB_EVENT_NAME"]=="push","Wrong controller")
    a=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    u=account_usage(a,os.environ["CF_D1_ANALYTICS_TOKEN"])
    require(u["read"]+25000+500000<5000000 and u["write"]+5000+20000<100000,"Account reserve")
    subprocess.run(["gh","release","download","bir-stage29-retired-preserved-"+OWNER,"-p","manifest.json","-R",REPO,"-D",str(root)],check=True)
    raw=(root/"manifest.json").read_bytes()
    require(sha(raw)==MANIFEST,"Wrong preserved manifest")
    m=json.loads(raw)
    require(m["cut_id"]==CUT and m["role_rows"]==dict(ads=247,bir=29,bridge=113,shared=5),"Foreign cut")
    def db(r,write=False):
        require(not write or r in ORDER,"Protected source")
        b=BINDINGS[r]
        return D1Rest(a,token,b["id"],readonly=not write,expected_name=b["name"],allowed_ids={b["id"]})
    require(len({x["id"] for x in BINDINGS.values()}|{DEST})==6,"Overlapping bindings")
    base=db("baseline")
    backup=D1Rest(a,token,DEST,readonly=True,expected_name="bir-stage29-ads-recovery",allowed_ids={DEST})
    require({r["name"]:r["sql"] for r in backup.query("SELECT name,sql FROM sqlite_schema WHERE name GLOB 'retired_parts*'")}==DDL,"Copy locks changed")
    meta,_=schema_metadata(base)
    clients={r:db(r) for r in ORDER}
    budget=Budget(clients,20000)
    shared=clients["shared"]
    def exclusive():
        require(request("https://api.github.com/repos/"+REPO+"/commits/main",os.environ["GH_TOKEN"])["sha"]==os.environ["GITHUB_SHA"],"Head changed")
        require(all(not schedules(n) and not public(n) for n in set(NEW)|{CHILD}) and all(schedules(n)==v for n,v in OLD.items()),"Route changed")
        require(shared.query("SELECT cut_id,owner,phase,anchor,plan FROM stage29_session")==[dict(cut_id=CUT,owner=OWNER,phase="restored",anchor=m["anchor_sha256"],plan=m["replay_plan_sha256"])],"Wrong session")
        require(shared.query("SELECT mode,closed,epoch FROM cutover_control")==[dict(mode="overlay",closed=1,epoch=1)] and not shared.query("SELECT run_id FROM cutover_owners LIMIT 1"),"Gate drift")
        budget.check()
    exclusive()
    ops={}
    for r,d in clients.items():
        parts=read(backup,r)
        archived=b"".join(base64.b64decode(parts[i],validate=True) for i in range(len(parts)))
        info,=[f["metadata"] for f in m["files"] if f["name"]==r+".krb"]
        require(sha(archived)==info["file_sha256"],"Backup mismatch")
        create,expected=plan(meta,r)
        actual=d.query(SCHEMA)
        if actual==expected:
            verify(d,expected,r,meta)
            continue
        require(installed(d)==guards(d,r),"Fence mismatch")
        file=root/(r+".sqlite")
        dump_db(d,file,budget)
        require(file.read_bytes()==archived,"Source changed since preservation")
        tables=[x["name"] for x in actual if x["type"]=="table"]
        rev,=m["revisions"][r]
        cond="(SELECT rev FROM overlay_revision WHERE id=1)=? AND (SELECT cut_id FROM overlay_identity WHERE id=1)=?"
        if r=="shared":
            cond+=" AND (SELECT phase FROM stage29_session WHERE id=1)='restored' AND (SELECT closed FROM cutover_control WHERE id=1)=1 AND NOT EXISTS(SELECT 1 FROM cutover_owners)"
        batch=[("CREATE TABLE reset_guard(ok INTEGER NOT NULL CHECK(ok=1))",[]),
               ("INSERT INTO reset_guard SELECT CASE WHEN "+cond+" THEN 1 ELSE 0 END",[rev["rev"],CUT]),
               ("DROP TABLE reset_guard",[])]+[("DROP TABLE "+ident(t),[]) for t in tables]+create
        require(len(batch)<=100,"Role exceeds atomic batch")
        ops[r]=(batch,expected)
    written=0
    for r,(batch,expected) in ops.items():
        exclusive()
        d=db(r,True)
        require(installed(d)==guards(d,r) and written<4000,"Uncertain role")
        d.batch(batch)
        written+=d.metrics["rows_written"]
        verify(clients[r],expected,r,meta)
        print("REARMED",r,written,flush=True)
    require(base.metrics["rows_written"]==backup.metrics["rows_written"]==0,"Source write")
    print("REARMED_VERIFIED",len(clients),written,"closed legacy epoch 0",flush=True)

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:run(Path(tmp))
