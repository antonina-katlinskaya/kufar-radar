"""Age-based destructive maintenance is intentionally disabled.

All historical records and source parameters must be retained. The separate
bounded lossless migration performs reversible compression of Bir payloads.
"""
import json

TASKS = ()

def run():
    print(json.dumps({"maintenance": "disabled", "reason": "retain all history", "rows_written": 0, "rows_deleted": 0}))

if __name__ == "__main__":
    run()
