"""Offline restore verifier for a Windows recovery recipient.

Usage:
  python -m rehearsal.stage27.recover_windows --manifest-sha SHA256
  python -m rehearsal.stage27.recover_windows --manifest-sha SHA256 --offline
Ciphertext is retained under LOCALAPPDATA, restored plaintext is temporary.
Never reads or requires a Cloudflare token. Never prints private keys.
"""
import argparse, base64, gzip, hashlib, json, os, re, shutil, sqlite3, subprocess, tempfile
import urllib.request
from pathlib import Path
from xml.etree import ElementTree
from cryptography.hazmat.primitives.asymmetric import rsa
from .envelope import recover, sha, canonical
from .verify import database_fingerprint, restore_sql, verify_packets, verify_payloads

BASE="https://github.com/antonina-katlinskaya/kufar-radar/releases/download/bir-recovery-stage27-2026-12-12/"
ROOT=Path(os.environ["LOCALAPPDATA"])/"KufarRadarRecovery"
def load_private_key():
    # Windows DPAPI unprotects the existing key for this Windows user.
    # The XML is captured in this child process only; never echoed or logged.
    ps=r"""$ErrorActionPreference='Stop';Add-Type -AssemblyName System.Security;$p=Join-Path $env:LOCALAPPDATA 'KufarRadarRecovery\stage27-rsa3072.dpapi';$b=[Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($p),$null,[Security.Cryptography.DataProtectionScope]::CurrentUser);[Console]::Write([Convert]::ToBase64String($b))"""
    raw=subprocess.check_output(["powershell.exe","-NoProfile","-NonInteractive","-Command",ps],stderr=subprocess.DEVNULL)
    xml=ElementTree.fromstring(base64.b64decode(raw))
    def n(tag):return int.from_bytes(base64.b64decode(xml.findtext(tag),validate=True),"big")
    pub=rsa.RSAPublicNumbers(n("Exponent"),n("Modulus"))
    return rsa.RSAPrivateNumbers(n("P"),n("Q"),n("D"),n("DP"),n("DQ"),n("InverseQ"),pub).private_key()

def download(name,target,expected_sha,expected_size=None,offline=False):
    if not re.fullmatch(r"[a-zA-Z0-9._-]+",name) or name in (".",".."):raise ValueError("Invalid asset name")
    if target.exists():
        data=target.read_bytes()
        if sha(data)==expected_sha and (expected_size is None or len(data)==expected_size):return data
        raise ValueError("Existing ciphertext checksum mismatch; do not overwrite")
    if offline:raise FileNotFoundError("Required local ciphertext absent: "+name)
    with urllib.request.urlopen(BASE+name,timeout=180) as res: data=res.read()
    if sha(data)!=expected_sha or (expected_size is not None and len(data)!=expected_size):raise ValueError("Downloaded ciphertext checksum mismatch")
    with target.open("xb") as f:f.write(data)
    return data

def check_fp(db,meta):
    fp=database_fingerprint(db)
    assert sha(canonical(fp))==meta["fingerprint_sha256"]
    assert fp["rows"]==meta["rows"] and len(fp["tables"])==meta["table_count"]
    return fp

def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--manifest-sha",required=True)
    parser.add_argument("--offline",action="store_true")
    args=parser.parse_args()
    assert re.fullmatch(r"[0-9a-f]{64}",args.manifest_sha)
    cache=ROOT/"checkpoint-2026-12-12";cache.mkdir(parents=True,exist_ok=True)
    assert shutil.disk_usage(ROOT).free>1_500_000_000,"Not enough free space for safe recovery test"
    m=download("manifest.json",cache/"manifest.json",args.manifest_sha,offline=args.offline)
    manifest=json.loads(m);assert manifest["version"]==2
    private=load_private_key();assert private.key_size==3072
    files=manifest["files"];assert len(files)==31 and len({f["name"] for f in files})==len(files)
    # First download and authenticate every file; then test only local data.
    for item in files:
        download(item["name"],cache/item["name"],item["sha256"],item["bytes"],args.offline)
    def opened(item):
        blob=(cache/item["name"]).read_bytes()
        assert sha(blob)==item["sha256"]
        meta,payload=recover(blob,private)
        assert {k:v for k,v in meta.items() if k!="recipients"}==item["metadata"]
        return meta,payload
    packets=[opened(x) for x in files if x["metadata"]["kind"]=="payload-packet"]
    by_asset,by_hash,packet_report=verify_packets(packets)
    assert packet_report==manifest["archive_packets"]
    reports=[];split={};archive_ok=False;layout=None
    with tempfile.TemporaryDirectory(prefix="stage27-restore-",dir=ROOT) as temp:
        root=Path(temp)
        for item in files:
            meta=item["metadata"];kind=meta["kind"]
            if kind=="payload-packet":continue
            meta,payload=opened(item)
            if kind=="split-layout":
                layout=json.loads(gzip.decompress(payload));continue
            path=root/(item["name"]+".sqlite")
            if kind=="history-sql":
                db=restore_sql(payload,path)
            elif kind in ("split-sqlite","archive-sqlite"):
                raw=gzip.decompress(payload)
                assert sha(raw)==meta["file_sha256"]
                path.write_bytes(raw)
                db=sqlite3.connect(str(path))
            else:raise ValueError("Unknown backup object")
            try:
                fp=check_fp(db,meta)
                if kind=="history-sql":
                    report=verify_payloads(db,by_asset,by_hash)
                    assert report==meta["payloads"]
                    reports.append({"rows":fp["rows"],"tables":len(fp["tables"]),"payloads":report})
                elif kind=="split-sqlite":
                    if meta["role"]=="ads":verify_payloads(db,by_asset,by_hash)
                    split[meta["role"]]={"rows":fp["rows"],"fingerprint_sha256":sha(canonical(fp))}
                elif kind=="archive-sqlite":
                    rows=list(db.execute("SELECT sha256,payload,payload_bytes,created_at FROM raw_payloads ORDER BY sha256"))
                    for h,p,n,_ in rows:assert sha(p.encode())==h and len(p.encode())==n and p==by_hash[(meta["archive"],h)]
                    check={"rows":len(rows),"bytes":sum(r[2] for r in rows),"manifest_sha256":sha("".join(f"{h}:{n}\n" for h,_,n,_ in rows).encode()),"timestamps_sha256":sha("".join(f"{h}:{n}:{c}\n" for h,_,n,c in rows).encode())}
                    assert check==meta["archive_manifest"]==manifest["archive_exact_metadata"]
                    archive_ok=True
            finally:db.close();path.unlink()
    assert len(reports)==7 and set(split)=={"bir","ads","bridge","shared"} and archive_ok
    assert layout and set(layout["roles"])==set(split)
    for role,fp in split.items():
        assert fp["fingerprint_sha256"]==layout["roles"][role]["fingerprint_sha256"] and fp["rows"]==layout["roles"][role]["rows"]
    result={"device":os.environ.get("COMPUTERNAME"),"ciphertext_files_verified":len(files),"history_snapshots_restored":len(reports),"history_rows_each":[r["rows"] for r in reports],"archive_packets_verified":packet_report["packets"],"archive_payloads_verified":packet_report["unique_payloads"],"archive_exact_timestamps":archive_ok,"split_databases_restored":len(split),"split_rows":sum(r["rows"] for r in split.values()),"offline":args.offline,"cloudflare_api_used":False,"manifest_sha256":args.manifest_sha,"local_ciphertext_cache":str(cache)}
    # Only aggregate verification result is persisted; no private or plaintext data.
    (cache/"verification.json").write_text(json.dumps(result,ensure_ascii=True,indent=2)+"\n")
    print("STAGE27_LOCAL_RESTORE "+json.dumps(result,ensure_ascii=True),flush=True)

if __name__=="__main__":main()
