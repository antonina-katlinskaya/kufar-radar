import httpx
from datetime import datetime, timezone
from .config import settings

import atexit
import os
from .radar_raw_storage import RADAR_DATABASE, pack_text, unpack_text, pointer_info, resolve_pointer
import json
import re

_usage = {}

def _report_usage():
    if _usage:
        print(json.dumps({"radarD1Usage": _usage}, ensure_ascii=False), flush=True)

atexit.register(_report_usage)

def _record_usage(database_id, body, results):
    total = _usage.setdefault(database_id, {"rowsRead": 0, "rowsWritten": 0, "missingMeta": 0, "operations": {}})
    for i, statement in enumerate(body.get("batch", [body])):
        sql = statement.get("sql", "")
        verb = re.match(r"\s*(\w+)", sql)
        table = re.search(r"\b(?:FROM|INTO|UPDATE|TABLE(?:\s+IF\s+NOT\s+EXISTS)?)\s+(\w+)", sql, re.I)
        key = (verb.group(1).upper() if verb else "OTHER") + " " + (table.group(1) if table else "other")
        op = total["operations"].setdefault(key, {"queries": 0, "rowsRead": 0, "rowsWritten": 0, "missingMeta": 0})
        op["queries"] += 1
        meta = results[i].get("meta", {}) if i < len(results) and isinstance(results[i], dict) else {}
        if not isinstance(meta, dict) or not all(isinstance(meta.get(k), (int, float)) for k in ("rows_read", "rows_written")):
            total["missingMeta"] += 1
            op["missingMeta"] += 1
            continue
        for source, dest in (("rows_read", "rowsRead"), ("rows_written", "rowsWritten")):
            total[dest] += meta[source]
            op[dest] += meta[source]

class D1:
    supports_kufar_snapshot_guard = True

    def __init__(self, database_id=None):
        missing = [k for k,v in {
            'CF_ACCOUNT_ID': settings.cf_account_id,
            'CF_D1_DATABASE_ID': database_id or settings.cf_database_id,
            'CF_D1_API_TOKEN': settings.cf_token,
        }.items() if not v]
        if missing:
            raise RuntimeError('Missing Cloudflare secrets: ' + ', '.join(missing))
        self.database_id = database_id or settings.cf_database_id
        self.url = f'https://api.cloudflare.com/client/v4/accounts/{settings.cf_account_id}/d1/database/{self.database_id}/query'
        self.headers = {'Authorization': f'Bearer {settings.cf_token}', 'Content-Type': 'application/json'}

    def _post(self, body):
        with httpx.Client(timeout=60) as c:
            r = c.post(self.url, headers=self.headers, json=body)
            if r.status_code >= 400:
                _record_usage(self.database_id, body, [])
                raise RuntimeError(f'D1 API error {r.status_code}: {r.text[:1500]}')
            data = r.json()
        _record_usage(self.database_id, body, data.get('result') or [])
        if not data.get('success'):
            raise RuntimeError(f'D1 error: {data.get("errors")}')
        return data.get('result') or []

    def query(self, sql: str, params=None):
        res = self._post({'sql': sql, 'params': list(params or [])})
        if not res:
            return []
        rows=res[0].get('results') or []
        if self.database_id==RADAR_DATABASE:
            self._decode_radar_rows(rows)
        return rows

    def _decode_radar_rows(self, rows):
        pending=[]; decoded=[]; ids=set()
        for row in rows:
            for key in ('raw_json','kufar_raw_json','bir_raw_json'):
                if key not in row:
                    continue
                value=row[key]; ref=pointer_info(value)
                if ref is None:
                    decoded.append((row,key,unpack_text(value)))
                else:
                    ids.add(ref['version_id']); pending.append((row,key,ref))
        # No extra reads for legacy/packed rows. Resolve unique ids in
        # bounded indexed batches; do not pass references to callers.
        lookup={}
        ordered=sorted(ids)
        for i in range(0,len(ordered),75):
            part=ordered[i:i+75]; marks=','.join('?' for _ in part)
            result=self._post({'sql':f'SELECT id,raw_json FROM kufar_versions WHERE id IN ({marks})','params':part})
            for version in (result[0].get('results') or []) if result else []:
                vid=version['id']
                if vid not in part or vid in lookup:
                    raise ValueError('Unexpected Radar version lookup result')
                lookup[vid]=version['raw_json']
        for row,key,ref in pending:
            decoded.append((row,key,resolve_pointer(ref,lookup.get(ref['version_id']))))
        for row,key,value in decoded:
            row[key]=value

    def encode_raw(self, value):
        if self.database_id==RADAR_DATABASE:
            if pointer_info(value) is not None:
                raise ValueError('Cannot write unresolved Radar payload reference')
            if os.getenv('RADAR_RAW_COMPRESSION')=='1':
                return pack_text(value)
        return value

    def execute(self, sql: str, params=None):
        return self._post({'sql': sql, 'params': list(params or [])})

    def batch(self, statements):
        if not statements:
            return []
        payload = {'batch': [{'sql': sql, 'params': list(params or [])} for sql, params in statements]}
        return self._post(payload)

    def get_state(self, key: str, default=None):
        rows = self.query('SELECT value FROM state WHERE key=? LIMIT 1', [key])
        return rows[0]['value'] if rows else default

    def set_state(self, key: str, value: str):
        now = datetime.now(timezone.utc).isoformat()
        self.execute('INSERT INTO state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at WHERE state.value IS NOT excluded.value', [key, value, now])
