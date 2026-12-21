import hashlib,json,os,time,urllib.request
from datetime import datetime,timedelta,timezone
ACCOUNT=os.environ["CF_ACCOUNT_ID"]; TOKEN=os.environ["CF_D1_API_TOKEN"]
ROOT=f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}"
MARKER="bir-index-pilot-completed.json"; ROWS=500; PAYLOAD="x"*512
BUDGET_READ=5000; BUDGET_WRITE=10000
def req(url,method="GET",body=None,raw=None,token=None):
 data=raw if raw is not None else (None if body is None else json.dumps(body).encode())
 h={"Authorization":"Bearer "+(token or TOKEN),"Accept":"application/json"}
 if body is not None:h["Content-Type"]="application/json"
 with urllib.request.urlopen(urllib.request.Request(url,data=data,headers=h,method=method),timeout=90) as r:
  return json.load(r) if "json" in r.headers.get("Content-Type","") else (r.status,r.headers)
def api(path,method="GET",body=None):
 x=req(ROOT+path,method,body)
 if isinstance(x,dict) and not x.get("success"):raise RuntimeError("Cloudflare API error: "+str(x.get("errors",[]))[:300])
 return x["result"]
def query(db,sql):
 x=api(f"/d1/database/{db}/query","POST",{"sql":sql,"params":[]})
 if len(x)!=1 or not x[0].get("success"):raise RuntimeError("D1 query failed")
 return x[0]
def analytics(a,b):
 q="""query($accountTag: string!, $start: Time!, $end: Time!) { viewer { accounts(filter:{accountTag:$accountTag}) { d1AnalyticsAdaptiveGroups(limit:1000,filter:{datetime_geq:$start,datetime_lt:$end}) { dimensions { datetimeHour } sum { rowsRead rowsWritten } } } } }"""
 payload={"query":q,"variables":{"accountTag":ACCOUNT,"start":a.isoformat().replace("+00:00","Z"),"end":b.isoformat().replace("+00:00","Z")}}
 errors=[]
 for token_name in ("CF_D1_ANALYTICS_TOKEN","CF_D1_API_TOKEN"):
  token=os.environ.get(token_name)
  if not token:continue
  try:
   x=req("https://api.cloudflare.com/client/v4/graphql","POST",payload,token=token)
   if x.get("errors"):
    errors.append(token_name+": "+str(x["errors"])[:350])
    continue
   groups=x["data"]["viewer"]["accounts"][0]["d1AnalyticsAdaptiveGroups"]
   if not isinstance(groups,list) or not groups:
    raise RuntimeError("empty or invalid analytics result")
   return groups
  except Exception as e:
   errors.append(token_name+": "+type(e).__name__+": "+str(e)[:200])
 raise RuntimeError("Quota telemetry unavailable; "+" | ".join(errors))
def quota():
 now=datetime.now(timezone.utc);day=now.replace(hour=0,minute=0,second=0,microsecond=0)
 cur=analytics(day,now);hist=analytics(day-timedelta(days=7),day)
 if cur:
  latest=max(datetime.fromisoformat(x["dimensions"]["datetimeHour"].replace("Z","+00:00")) for x in cur)
  if latest<now.replace(minute=0,second=0,microsecond=0)-timedelta(hours=1):raise RuntimeError("Stale telemetry; fail closed")
 used=[sum(x["sum"][k] for x in cur) for k in ("rowsRead","rowsWritten")]
 days={}
 for x in hist:
  h=datetime.fromisoformat(x["dimensions"]["datetimeHour"].replace("Z","+00:00"))
  v=days.setdefault(h.date(),[0,0])
  if h.hour>=now.hour:v[0]+=x["sum"]["rowsRead"];v[1]+=x["sum"]["rowsWritten"]
 if set(days)!={(day-timedelta(days=i)).date() for i in range(1,8)}:raise RuntimeError("Incomplete 7-day quota history")
 hours=24-now.hour
 def reserve(v,floor,minimum,buffer):
  s=sorted(v);forecast=s[-2];spike=buffer if s[-1]>2*max(forecast,buffer) else 0
  return max(minimum,(floor*hours+23)//24,forecast+buffer+spike)
 rr=reserve([v[0] for v in days.values()],1000000,300000,300000)
 rw=reserve([v[1] for v in days.values()],30000,5000,5000)
 return {"checked_at":now.isoformat(),"used_reads":used[0],"used_writes":used[1],"reserve_reads":rr,"reserve_writes":rw,"pilot_read_budget":BUDGET_READ,"pilot_write_budget":BUDGET_WRITE,"allowed":used[0]+rr+BUDGET_READ<=5000000 and used[1]+rw+BUDGET_WRITE<=100000}
def import_sql(db,sql):
 etag=hashlib.md5(sql).hexdigest();init=api(f"/d1/database/{db}/import","POST",{"action":"init","etag":etag})
 upload=urllib.request.Request(init["upload_url"],data=sql,method="PUT")
 with urllib.request.urlopen(upload,timeout=90) as response:
  if not 200<=response.status<300:raise RuntimeError("Signed import upload failed")
  if response.headers.get("ETag","").strip('"')!=etag:raise RuntimeError("Upload ETag mismatch")
 result=api(f"/d1/database/{db}/import","POST",{"action":"ingest","etag":etag,"filename":init["filename"]})
 for _ in range(120):
  if result.get("status")!="active":break
  time.sleep(2);result=api(f"/d1/database/{db}/import","POST",{"action":"poll","current_bookmark":result["at_bookmark"]})
 if result.get("status")!="complete" or not result.get("success"):raise RuntimeError("Native D1 import not confirmed")
 return result["result"]["meta"]
def main():
 if os.path.exists(MARKER):print(json.dumps({"status":"already_completed"}));return
 guard=quota()
 if not guard["allowed"]:
  report={"status":"quota_stop","quota":guard,"created_databases":[],"production_writes":0}
  open("bir-index-pilot-report.json","w").write(json.dumps(report,indent=2));print(json.dumps(report));return
 dbs=[];report={"status":"running","quota":guard,"rows_per_database":ROWS,"production_writes":0}
 try:
  for suffix in ("indexed","deferred"):
   name=f"bir-index-pilot-{suffix}-{os.environ['GITHUB_RUN_ID']}"
   meta=api("/d1/database","POST",{"name":name,"primary_location_hint":"enam"})
   dbs.append({"name":name,"uuid":meta["uuid"]})
  def sql(with_index):
   p=["CREATE TABLE pilot_data(id INTEGER PRIMARY KEY,label TEXT NOT NULL,payload TEXT NOT NULL);"]
   if with_index:p.append("CREATE INDEX pilot_data_label ON pilot_data(label);")
   p.extend("INSERT INTO pilot_data VALUES(%d,'group%d','%s');"%(i,i%10,PAYLOAD) for i in range(1,ROWS+1))
   return ("\n".join(p)+"\n").encode()
  im=import_sql(dbs[0]["uuid"],sql(True));dm=import_sql(dbs[1]["uuid"],sql(False))
  ix=query(dbs[1]["uuid"],"CREATE INDEX pilot_data_label ON pilot_data(label)")
  checks={}
  for d in dbs:
   v=query(d["uuid"],"SELECT COUNT(*) AS n,SUM(id) AS id_sum,SUM(length(payload)) AS payload_bytes FROM pilot_data")
   row=v["results"][0]
   if row!={"n":ROWS,"id_sum":ROWS*(ROWS+1)//2,"payload_bytes":ROWS*len(PAYLOAD)}:raise RuntimeError("Pilot verification mismatch")
   checks[d["name"]]={"values":row,"verification_rows_read":v["meta"].get("rows_read")}
  report.update({"status":"success","databases":dbs,
   "indexed_import_meta":{k:im.get(k) for k in ("rows_read","rows_written","size_after","changes")},
   "deferred_import_meta":{k:dm.get(k) for k in ("rows_read","rows_written","size_after","changes")},
   "deferred_index_build_meta":{k:ix["meta"].get(k) for k in ("rows_read","rows_written","size_after","changes")},
   "checks":checks,"comparison":{"indexed_total_rows_written":im.get("rows_written"),"deferred_total_rows_written":(dm.get("rows_written") or 0)+(ix["meta"].get("rows_written") or 0)}})
 finally:
  clean=[]
  for d in dbs:
   try:api(f"/d1/database/{d['uuid']}","DELETE");clean.append({"name":d["name"],"deleted":True})
   except Exception as e:clean.append({"name":d["name"],"deleted":False,"error":str(e)})
  report["cleanup"]=clean
  report["status"]="success" if report.get("status")=="success" and all(x["deleted"] for x in clean) else ("quota_stop" if report.get("status")=="quota_stop" else "failed")
  open("bir-index-pilot-report.json","w").write(json.dumps(report,indent=2));print(json.dumps(report,ensure_ascii=False),flush=True)
 if report["status"]=="success":
  open(MARKER,"w").write(json.dumps({"completed_at":datetime.now(timezone.utc).isoformat(),"run_id":os.environ["GITHUB_RUN_ID"]},indent=2))
 if report["status"] not in ("success","quota_stop"):raise RuntimeError("Pilot failed or cleanup incomplete")
if __name__=="__main__":main()
