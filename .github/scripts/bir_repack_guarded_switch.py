"""Test-only bounded switch. Never accepts a caller-supplied verification token."""
from bir_repack_rehearsal import D1
from bir_repack_epoch import version,epoch_guard,verified_epoch
from bir_repack_schema import switch_sql,guard
from bir_repack_rehearsal import SOURCE,TARGET
class Metered:
    def __init__(self):
        self.reads=self.writes=0
    def query(self,sql,params=()):
        if self.reads+4000>12000 or self.writes+900>1200:
            raise RuntimeError("Operation quota exhausted")
        db=D1()
        rows=db.query(sql,params)
        self.reads+=db.reads
        self.writes+=db.writes
        return rows
def bounded_switch():
    db=Metered()
    epoch,checked=verified_epoch(db)
    full=switch_sql()
    prefix="; ".join(guard(SOURCE,TARGET))+"; "
    if not full.startswith(prefix): raise RuntimeError("Unexpected switch SQL")
    db.query(epoch_guard(epoch)+full[len(prefix):])
    return {"checked":checked,"reads":db.reads,"writes":db.writes}
