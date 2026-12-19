"""Audit all tracked references; retain only code locations, not actual data."""
import json,re,subprocess
from collections import defaultdict
r=subprocess.run(["git","grep","-n","-I","-e","kufar_profiles","--"],capture_output=True,text=True,check=True)
files=defaultdict(list)
for line in r.stdout.splitlines():
    match=re.match(r"(.+?):(\d+):(.*)",line)
    if not match:continue
    path,n,content=match.groups()
    if path.startswith(".github/profile-archive/"):continue
    kind=[]
    if re.search(r"\b(SELECT|JOIN|FROM)\b",content,re.I):kind.append("read_or_join")
    if re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b",content,re.I):kind.append("write")
    if re.search(r"\b(CREATE|ALTER|DROP)\b",content,re.I):kind.append("schema")
    files[path].append({"line":int(n),"types":kind or ["reference"]})
report={p:v for p,v in sorted(files.items())}
print("PROFILE_REFERENCE_AUDIT",json.dumps({p:len(v) for p,v in report.items()}))
open("profile-reference-audit.json","w").write(json.dumps(report,indent=2))
