"""Repository-wide code audit for profile archive safety; emits code locations only."""
import json,re,subprocess
from collections import defaultdict

PATTERNS={
 "profile_table": "kufar_profiles",
 "market_source": "market_discovery",
 "profile_lookup": r"profile_id",
 "account_lookup": r"account_id",
}
EXCLUDE=(".github/profile-archive/audit_references.py",)
records=defaultdict(list)
for label,pattern in PATTERNS.items():
    result=subprocess.run(["git","grep","-n","-I","-E","-e",pattern,"--"],capture_output=True,text=True)
    if result.returncode not in (0,1):
        raise SystemExit("git grep failed for "+label)
    for line in result.stdout.splitlines():
        m=re.match(r"(.+?):(\d+):(.*)",line)
        if not m: continue
        path,number,content=m.groups()
        if path in EXCLUDE or path.startswith(".git/"): continue
        if path.endswith((".md",".json",".lock",".svg",".html")): continue
        kinds=[]
        if re.search(r"\b(SELECT|JOIN|FROM|WHERE)\b",content,re.I): kinds.append("read")
        if re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b",content,re.I): kinds.append("write")
        if re.search(r"\b(CREATE|ALTER|DROP)\b",content,re.I): kinds.append("schema")
        records[path].append({"pattern":label,"line":int(number),"kind":kinds or ["reference"]})
for path in records:
    seen=set();unique=[]
    for item in sorted(records[path],key=lambda x:(x["line"],x["pattern"])):
        key=(item["line"],item["pattern"])
        if key not in seen: seen.add(key);unique.append(item)
    records[path]=unique
summary={p:{"matches":len(v),"kinds":sorted({k for x in v for k in x["kind"]}),"patterns":sorted({x["pattern"] for x in v})} for p,v in sorted(records.items())}
out={"files":summary,"total_matches":sum(x["matches"] for x in summary.values()),"profile_table_files":[p for p,v in summary.items() if "profile_table" in v["patterns"]]}
print("PROFILE_ARCHIVE_REFERENCE_AUDIT",json.dumps(out,sort_keys=True))
with open("profile-archive-reference-audit.json","w") as f: json.dump({"summary":out,"locations":records},f,indent=2)
