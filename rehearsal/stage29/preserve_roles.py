"""One-time, byte-verified relocation copy. Four source clients are read-only."""
import base64,json,os,subprocess,tempfile
from pathlib import Path
from rehearsal.stage27.envelope import sha,canonical
from rehearsal.stage28.d1_overlay_transport import D1Rest
from .capture_delta import Budget,dump_db
from .daily_checkpoint import account_usage
from .prepare_inactive_roles import BINDINGS
from .retire_trial import ROLES,guards,installed,require
from .recovery_journal import connect
from .writer_control import REPO,NEW,CHILD,schedules,public

OWNER="49290372471-1"
CUT="trial-1250000-"+OWNER
MANIFEST="4b1c47a565731f3176fdfdafbb8952a790d80ba1bd12ccf3b0265f89bc0d6206"
DDL={"retired_parts":"CREATE TABLE retired_parts(cut TEXT NOT NULL,role TEXT NOT NULL,n INTEGER NOT NULL,body TEXT NOT NULL,PRIMARY KEY(cut,role,n)) WITHOUT ROWID"}
for op in ("UPDATE","DELETE"):
    name="retired_parts_no_"+op.lower()
    DDL[name]=f"CREATE TRIGGER {name} BEFORE {op} ON retired_parts BEGIN SELECT RAISE(ABORT,'sealed retired copy'); END"

def read(dst,role):
    return {x["n"]:x["body"] for x in dst.query("SELECT n,body FROM retired_parts WHERE cut=? AND role=? ORDER BY n",[CUT,role])}

def preserve(root):
    require(os.environ["GITHUB_REPOSITORY"]==REPO and os.environ["GITHUB_REF"]=="refs/heads/main","Wrong target")
    a=os.environ["CF_ACCOUNT_ID"];token=os.environ["CF_D1_API_TOKEN"]
    usage=account_usage(a,os.environ["CF_D1_ANALYTICS_TOKEN"])
    require(usage["read"]<3500000 and usage["write"]<69000,"Account reserve")
    subprocess.run(["gh","release","download","bir-stage29-retired-preserved-"+OWNER,"-p","manifest.json","-R",REPO,"-D",str(root)],check=True)
    raw=(root/"manifest.json").read_bytes()
    require(sha(raw)==MANIFEST,"Manifest mismatch")
    m=json.loads(raw)
    require(m["cut_id"]==CUT and m["role_rows"]==dict(ads=247,bir=29,bridge=113,shared=5),"Wrong cut")
    dbs={r:D1Rest(a,token,BINDINGS[r]["id"],readonly=True,expected_name=BINDINGS[r]["name"],allowed_ids={BINDINGS[r]["id"]}) for r in ROLES}
    budget=Budget(dbs,15000)
    def guard():
        shared=dbs["shared"]
        require(all(not schedules(n) and not public(n) for n in set(NEW)|{CHILD}),"Workers active")
        require(shared.query("SELECT cut_id,owner,phase,anchor,plan FROM stage29_session")==[dict(cut_id=CUT,owner=OWNER,phase="restored",anchor=m["anchor_sha256"],plan=m["replay_plan_sha256"])],"Session drift")
        require(shared.query("SELECT mode,closed,epoch FROM cutover_control")==[dict(mode="overlay",closed=1,epoch=1)] and not shared.query("SELECT run_id FROM cutover_owners LIMIT 1"),"Gate drift")
        for r,d in dbs.items():
            require(installed(d)==guards(d,r) and d.query("SELECT rev,expected FROM overlay_revision WHERE id=1")==m["revisions"][r],"Retired role changed")
        budget.check()
    guard()
    files={}
    for r,d in dbs.items():
        path=root/(r+".sqlite")
        fp=dump_db(d,path,budget)
        meta,=[x["metadata"] for x in m["files"] if x["name"]==r+".krb"]
        require(sha(canonical(fp))==meta["fingerprint"] and fp["rows"]==m["role_rows"][r],"Logical fingerprint mismatch")
        files[r]=path.read_bytes()
        require(sha(files[r])==meta["file_sha256"],"SQLite byte mismatch")
    guard()
    dst=connect(a,token)
    require(dst._req("",None)["file_size"]<20000000 and sum(map(len,files.values()))<5000000,"Unexpected size")
    def schema():
        return {v["name"]:v["sql"] for v in dst.query("SELECT name,sql FROM sqlite_schema WHERE name GLOB 'retired_parts*'")}
    if not schema():dst.batch([(sql,[]) for sql in DDL.values()])
    require(schema()==DDL,"Wrong recovery schema")
    for role,data in files.items():
        chunks={i//48000:base64.b64encode(data[i:i+48000]).decode() for i in range(0,len(data),48000)}
        old=read(dst,role)
        require(all(chunks.get(k)==v for k,v in old.items()),"Conflicting copy")
        missing=[("INSERT INTO retired_parts VALUES(?,?,?,?)",[CUT,role,k,v]) for k,v in chunks.items() if k not in old]
        for i in range(0,len(missing),8):dst.batch(missing[i:i+8])
        result=read(dst,role)
        require(result==chunks and b"".join(base64.b64decode(result[i],validate=True) for i in range(len(result)))==data,"Readback mismatch")
    guard()
    print("PRESERVED_VERIFIED",sum(m["role_rows"].values()),budget.used(),dst.metrics["rows_written"])

if __name__=="__main__":
    with tempfile.TemporaryDirectory() as t:preserve(Path(t))
