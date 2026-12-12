"""Read-only daily storage and archive health check; technical owner only."""
import os, json
from datetime import datetime, timezone, timedelta
from notifications.radar_technical import api, send, daytime, REPO, Store
from notifications.incident_lifecycle import reconcile
from rehearsal.stage29.storage_health import verified_config,check_inventory,quota_check,check_backup

DATABASES = {
    "Bir History": "d8dd0219-8070-4f48-980d-312eba26209e",
    "Kufar/Bir violations": "43422bcb-fce7-4ddc-adc7-e9bf457f2837",
}
WORKFLOWS = {
    "Резервирование Bir": "bir-backup.yml",
    "Постоянный архив Bir": "bir-permanent-backup.yml",
    "Проверка резервной копии Bir": "bir-backup-readback-audit.yml",
    "Сжатие старых записей Bir": "bir-lossless-migration.yml",
    "Перенос неактивных карточек Bir": "bir-cold-offload.yml",
}
KU_REPO = "katlinskayaantonina-jpg/kufar-novostroyki-radar"
RE_REPO = "antonina-katlinskaya/realt-collector"
EXTERNAL_WORKFLOWS = {
    "Постоянный архив Kufar": (KU_REPO, "permanent-history.yml", 36),
    "Месячные данные Kufar": (KU_REPO, "monthly-history.yml", 36),
    "Ёмкость Kufar": (KU_REPO, "capacity-audit.yml", 36),
    "Браузерная проверка Kufar": (KU_REPO, "live-period-performance.yml", 36),
    "Компактная история Realt": (RE_REPO, "compact-history.yml", 36),
    "Браузерная проверка Realt": (RE_REPO, "live-period-smoke.yml", 36),
}
WARN_BYTES = 480_000_000
CRITICAL_BYTES = 490_000_000

def main():
    if os.getenv("GITHUB_REPOSITORY") != REPO or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("Restricted to production main")
    if os.getenv("STAGE29_RUNTIME_ENABLED")!="1":raise RuntimeError("Stage 29 not enabled")
    cfg=verified_config(os.environ["STAGE29_CONFIG_JSON"])
    now = datetime.now(timezone.utc)
    report = {"database_bytes": {}, "workflow_success": {}, "production_writes": 0}
    problems = []
    incident_keys = {}
    def issue(key, message):
        problems.append(message)
        incident_keys[key] = message
    # Keep both original capacity alerts (including separate Radar) and
    # all independent Kufar/Realt checks. Add the four mutable destinations.
    databases=dict(DATABASES)
    databases.update({cfg["bindings"][r]["name"]:cfg["bindings"][r]["id"] for r in ("bir","ads","bridge","shared")})
    try:
        from radar.archive_shards import inventory, valid_name, FREE_DB_COUNT, RESERVED_SLOTS, ROLLOVER_BYTES
        root=f'https://api.cloudflare.com/client/v4/accounts/{os.environ["CF_ACCOUNT_ID"]}/d1/database'
        all_dbs=inventory(lambda page:api(root+f"?per_page=100&page={page}",token=os.environ["CF_D1_API_TOKEN"]))
        report["overlay_role_bytes"]=check_inventory(cfg,all_dbs)
        shards=[d for d in all_dbs if valid_name(d["name"])]
        if not shards:raise RuntimeError("Archive inventory empty")
        databases.update({d["name"]:d["uuid"] for d in shards})
        report["account_capacity"]={"databases":len(all_dbs),"free_slots":max(0,FREE_DB_COUNT-len(all_dbs)),"reserved_slots":RESERVED_SLOTS,"total_bytes":sum(int(d["file_size"]) for d in all_dbs),"archive_shards":len(shards)}
        if len(all_dbs)>=FREE_DB_COUNT-RESERVED_SLOTS and all(int(d["file_size"])>=ROLLOVER_BYTES-2_000_000 for d in shards):
            issue("bir_archive_capacity", "Bir: архивы приближаются к лимиту, свободный резерв баз исчерпан; требуется новая бесплатная архитектура.")
    except Exception:
        issue("bir_inventory", "Bir: не удалось подтвердить список архивных баз и свободные места.")
    for label, dbid in databases.items():
        try:
            url = f'https://api.cloudflare.com/client/v4/accounts/{os.environ["CF_ACCOUNT_ID"]}/d1/database/{dbid}'
            result = api(url, token=os.environ["CF_D1_API_TOKEN"])
            assert result["success"]
            size = int(result["result"]["file_size"])
            report["database_bytes"][label] = size
            if size >= WARN_BYTES and not label.startswith("bir-raw-history-"):
                level = "КРИТИЧНО" if size >= CRITICAL_BYTES else "Внимание"
                issue("capacity:"+label+":"+level, f"{level}: {label} — {size/1e6:.2f} из 500 МБ. Требуется расширение архитектуры хранения, не удаление истории.")
        except Exception:
            issue("db_read:"+label, f"Не удалось подтвердить размер {label}.")
    # Retired legacy backup/compression jobs are deliberately not counted
    # as current protection. Verify the successful business step AND release.
    try:
        report["workflow_success"]["Резервирование Bir"]=check_backup(api,REPO,os.environ["GITHUB_TOKEN"],cfg,os.environ["STAGE29_ANCHOR_SHA256"],now)
    except Exception:
        issue("workflow:Резервирование Bir","Bir: действующая зашифрованная резервная копия и её проверка не подтверждены за 36 часов.")
    try:
        usage,quota_problems=quota_check(api,os.environ["CF_ACCOUNT_ID"],os.getenv("CF_D1_ANALYTICS_TOKEN") or os.environ["CF_D1_API_TOKEN"],now)
        report["account_quota"]=usage
        for key,message in quota_problems.items():issue(key,message)
    except Exception:
        issue("quota_unavailable","Bir: не удалось подтвердить расход общей бесплатной квоты D1.")
    for label, (repo, filename, hours) in EXTERNAL_WORKFLOWS.items():
        try:
            url=f"https://api.github.com/repos/{repo}/actions/workflows/{filename}/runs?status=success&per_page=1"
            runs=api(url,token=os.environ["GITHUB_TOKEN"])["workflow_runs"]
            if not runs:raise RuntimeError("No verified run")
            latest=runs[0]
            updated=datetime.fromisoformat(latest["updated_at"].replace("Z","+00:00"))
            report["workflow_success"][label]={"run_id":latest["id"],"updated_at":latest["updated_at"]}
            if now-updated>timedelta(hours=hours):issue("workflow:"+label, label+": нет успешной проверки за последние 36 часов.")
        except Exception:
            issue("workflow:"+label, label+": успешная проверка не подтверждена.")
    report["source_health"]={}
    try:
        h=api("https://radar.katlinskaya-antonina.workers.dev/health")
        report["source_health"]["Kufar"]={k:h.get(k) for k in ("state","last_run","age_minutes","watchdog_alive")}
        if h.get("state") not in ("fresh","paused") or not h.get("watchdog_alive"):
            issue("kufar_health", "Kufar: свежесть данных или работа контрольного таймера не подтверждена.")
        last=h.get("last_run")
        if not last or now-datetime.fromtimestamp(last,timezone.utc)>timedelta(hours=12):
            issue("kufar_age", "Kufar: нет подтверждённого сбора за 12 часов.")
    except Exception:
        issue("kufar_read", "Kufar: недоступна независимая диагностика.")
    try:
        state=api("https://raw.githubusercontent.com/"+RE_REPO+"/main/data/collection_state.json")
        stamp=datetime.fromisoformat(state["snapshot_at"].replace("Z","+00:00"))
        report["source_health"]["Realt"]={"complete":state.get("complete"),"snapshot_at":state["snapshot_at"]}
        from zoneinfo import ZoneInfo
        local=now.astimezone(ZoneInfo("Europe/Minsk"))
        expected=local.hour>=9
        if state.get("complete") is not True or now-stamp>timedelta(hours=2 if expected else 12):
            issue("realt_age", "Realt: последний полноценный снимок устарел.")
    except Exception:
        issue("realt_read", "Realt: невозможно подтвердить свежесть.")
    report["problems"] = problems
    print(json.dumps(report, ensure_ascii=False))
    if os.getenv("ALLOW_NOTIFY") == "true":
        store = Store()
        prior = store.data.get("storage_incidents", {})
        # Never declare recovery while a check of that resource is unavailable.
        observed = set(incident_keys)
        recoverable = set(prior) - observed
        for key in list(recoverable):
            if key.startswith("capacity:"):
                label = key[len("capacity:"):].rsplit(":",1)[0]
                if label not in report["database_bytes"] or any(k.startswith("capacity:"+label+":") for k in observed):
                    recoverable.discard(key)
            elif key=="quota_reserve" and "quota_unavailable" in observed:
                recoverable.discard(key)
            elif key in ("workflow:Постоянный архив Bir","workflow:Проверка резервной копии Bir","workflow:Сжатие старых записей Bir","workflow:Перенос неактивных карточек Bir"):
                # No false "recovered" message for retired checks. Keep
                # their historical incident records until explicit review.
                recoverable.discard(key)
            elif key == "bir_archive_capacity" and "bir_inventory" in observed:
                recoverable.discard(key)
            elif key.startswith("kufar_") and "kufar_read" in observed:
                recoverable.discard(key)
            elif key.startswith("realt_") and "realt_read" in observed:
                recoverable.discard(key)
        reconcile(store, incident_keys, observed, recoverable, now, daytime, send,
                  f"https://github.com/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
                  namespace="storage_incidents")
    if problems:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
