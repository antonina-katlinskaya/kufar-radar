"""Independent encrypted supplement for the changed cold archive only.
No live baseline export, no D1 mutations, no private key on CI.
"""
import gzip,json,os,sys
from pathlib import Path
from rehearsal.stage27.envelope import canonical,sha
from rehearsal.stage29.sparse_checkpoint import archive_index,write_db,write_asset,publish_atomic
from datetime import datetime,timezone

def main():
    root,out=map(Path,sys.argv[1:3])
    assert os.getenv("GITHUB_REPOSITORY")=="antonina-katlinskaya/kufar-radar"
    pack=json.loads((root/"packets.json").read_bytes())
    packets=[(x["metadata"],gzip.compress(canonical(x["packet"]))) for x in pack]
    archive=root/"bir-raw-history-01.sqlite"
    index,report=archive_index(packets,{"bir-raw-history-01":archive})
    assert report["unique_payloads"]==3700 and report["packets"]==19
    recipients=json.loads(Path("rehearsal/stage27/recipients.json").read_bytes())["recipients"]
    parent="472285f0002b6937d850b8f044e9134b9c1c654765cf9b16a7d711021dd9a400"
    meta={"snapshot_kind":"archive-supplement","previous_precut_manifest_sha256":parent,"created_at":datetime.now(timezone.utc).isoformat()}
    def build(folder):
        assets=[write_db(folder,"bir-raw-history-01",archive,meta,recipients),
                write_asset(folder,"packets.krb",canonical(pack),{**meta,"kind":"archive-supplement-packets"},recipients)]
        return {"version":1,"type":"archive-supplement",**meta,"packet_report":report,"files":assets}
    m=publish_atomic(out,build)
    print("STAGE29_ARCHIVE_SUPPLEMENT "+json.dumps({"manifest_sha256":sha((out/"manifest.json").read_bytes()),"rows":report["unique_payloads"],"packets":report["packets"],"ciphertext_bytes":sum(x["bytes"] for x in m["files"]),"production_writes":0}))
if __name__=="__main__":main()
