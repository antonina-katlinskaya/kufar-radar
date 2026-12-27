"""Experimental fail-closed admission and portable backup helpers."""
from .history_archive import reference, restore_exact, TABLES

READ_BUDGET=12000
WRITE_BUDGET=1200

def admit(telemetry, spent_reads=0, spent_writes=0):
    if not isinstance(telemetry,dict) or telemetry.get('fresh') is not True:
        return False
    keys=('reads','writes','reserved_reads','reserved_writes')
    vals=[telemetry.get(k) for k in keys]+[spent_reads,spent_writes]
    if any(type(v) is not int or v<0 for v in vals):
        return False
    r,w,rr,rw,sr,sw=vals
    return (sr<=READ_BUDGET and sw<=WRITE_BUDGET and
            r+rr+READ_BUDGET<=5000000 and w+rw+WRITE_BUDGET<=100000)

def portable_backup_rows(table, rows, reader):
    if table not in TABLES:
        raise ValueError('Invalid history table')
    return [dict(row,raw_json=restore_exact(row['raw_json'],reader)) for row in rows]

def require_self_contained(connection):
    for table in sorted(TABLES):
        for (raw,) in connection.execute('SELECT raw_json FROM '+table):
            if reference(raw) is not None:
                raise ValueError('Backup contains external archive reference')
