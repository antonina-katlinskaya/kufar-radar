"""Read-only daily storage and archive health check; technical owner only."""
import os, json
from datetime import datetime, timezone, timedelta
from notifications.radar_technical import api, send, daytime, REPO

DATABASES = {
    "Bir History": "d8dd0219-8070-4f48-980d-312eba26209e",
    "Kufar/Bir violations": "43422bcb-fce7-4ddc-adc7-e9bf457f2837",
}
WORKFLOWS = {
    "Резервирование Bir": "bir-encrypted-backup.yml",
    "Постоянный архив Bir": "bir-permanent-backup.yml",
    "Проверка резервной копии Bir": "bir-backup-readback-audit.yml",
    "Сжатие старых записей Bir": "bir-lossless-migration.yml",
}
WARN_BYTES = 480_000_000
CRITICAL_BYTES = 490_000_000

def main():
    if os.getenv("GITHUB_REPOSITORY") != REPO or os.getenv("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("Restricted to production main")
    now = datetime.now(timezone.utc)
    report = {"database_bytes": {}, "workflow_success": {}, "production_writes": 0}
    problems = []
    for label, dbid in DATABASES.items():
        try:
            url = f'https://api.cloudflare.com/client/v4/accounts/{os.environ["CF_ACCOUNT_ID"]}/d1/database/{dbid}'
            result = api(url, token=os.environ["CF_D1_API_TOKEN"])
            assert result["success"]
            size = int(result["result"]["file_size"])
            report["database_bytes"][label] = size
            if size >= WARN_BYTES:
                level = "КРИТИЧНО" if size >= CRITICAL_BYTES else "Внимание"
                problems.append(f"{level}: {label} — {size/1e6:.2f} из 500 МБ. Требуется расширение архитектуры хранения, не удаление истории.")
        except Exception:
            problems.append(f"Не удалось подтвердить размер {label}.")
    for label, filename in WORKFLOWS.items():
        try:
            url = f"https://api.github.com/repos/{REPO}/actions/workflows/{filename}/runs?status=success&per_page=1"
            runs = api(url, token=os.environ["GITHUB_TOKEN"])["workflow_runs"]
            if not runs:
                raise RuntimeError("No verified run")
            latest = runs[0]
            updated = datetime.fromisoformat(latest["updated_at"].replace("Z","+00:00"))
            report["workflow_success"][label] = {"run_id":latest["id"], "updated_at":latest["updated_at"]}
            if now - updated > timedelta(hours=36):
                problems.append(label+": нет успешного запуска за последние 36 часов.")
        except Exception:
            problems.append(label+": успешный запуск не подтверждён.")
    report["problems"] = problems
    print(json.dumps(report, ensure_ascii=False))
    if problems and os.getenv("ALLOW_NOTIFY") == "true" and daytime(now):
        send("🔧 Контроль хранилищ радаров\n\n"+"\n".join(problems)+
             "\n\nИстория не удалялась. Платные услуги не подключены.\n"+
             f"https://github.com/{REPO}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
    if problems:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
