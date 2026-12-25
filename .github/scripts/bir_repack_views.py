"""Helpers for rehearsal of dependent SQLite views."""
def quote(name):
    return '"' + name.replace('"','""') + '"'

def preserve_views(views, switch_sql):
    """Caller supplies verified complete dependency list in creation order."""
    drops = ["DROP VIEW " + quote(name) for name, ddl in reversed(views)]
    creates = [ddl.rstrip(";") for name, ddl in views]
    return "; ".join(drops + [switch_sql.rstrip(";")] + creates) + ";"
