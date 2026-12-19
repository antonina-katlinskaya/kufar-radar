"""Build a shadow of current retention that refuses old deletes in archive mode."""
import sys
from pathlib import Path
src=Path(sys.argv[1]).read_text()
guard="NOT EXISTS(SELECT 1 FROM sqlite_schema WHERE name IN ('compact_profile_lookup','compact_profile_blocks','compact_profile_buckets'))"
old="return (\"DELETE FROM kufar_profiles WHERE source='market_discovery' AND profile_id IN (\""
new="return (\"DELETE FROM kufar_profiles WHERE "+guard+" AND source='market_discovery' AND profile_id IN (\""
assert src.count(old)==1;src=src.replace(old,new)
anchor='    day=now.date().isoformat()'
assert src.count(anchor)==1
src=src.replace(anchor,'    if sql("SELECT count(*) AS n FROM sqlite_schema WHERE name IN (\'compact_profile_lookup\',\'compact_profile_blocks\',\'compact_profile_buckets\')")["results"][0]["n"]!=0:\n        return stop("profile archive present; legacy deletion disabled")\n'+anchor)
Path(sys.argv[2]).write_text(src)
