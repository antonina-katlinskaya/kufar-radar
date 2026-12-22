import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / ".github" / "scripts" / "bir_compact_copy_bootstrap.py"
SPEC = importlib.util.spec_from_file_location("bir_compact_copy_bootstrap", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_dynamic_reserve_uses_median_and_spike_contingency():
    days = {
        f"day-{i}": (reads, writes)
        for i, (reads, writes) in enumerate([
            (100_000, 1_000), (200_000, 2_000), (300_000, 3_000),
            (400_000, 4_000), (500_000, 5_000), (600_000, 6_000),
            (7_000_000, 80_000),
        ])
    }
    reserve_reads, reserve_writes, detail = MODULE.dynamic_reserve(days, 6)
    assert reserve_reads == 1_000_000
    assert reserve_writes == 22_500
    assert detail["read_forecast"]["median"] == 400_000
    assert detail["read_forecast"]["spike_contingency"] == 300_000
    assert detail["write_forecast"]["median"] == 4_000
    assert detail["write_forecast"]["spike_contingency"] == 5_000
    assert detail["read_forecast"]["forecast_basis"] == "median_7d"


def test_dynamic_reserve_time_scaled_floor_after_daily_reset():
    days = {f"day-{i}": (0, 0) for i in range(7)}
    reserve_reads, reserve_writes, detail = MODULE.dynamic_reserve(days, 0)
    assert reserve_reads == 1_000_000
    assert reserve_writes == 30_000
    assert detail["remaining_hours_rounded_up"] == 24


def test_dynamic_reserve_rejects_incomplete_or_invalid_history():
    try:
        MODULE.dynamic_reserve({"only-one-day": (1, 1)}, 0)
    except RuntimeError as exc:
        assert "Incomplete reserve history" in str(exc)
    else:
        raise AssertionError("Incomplete history must fail closed")
    days = {f"day-{i}": (0, -1) for i in range(7)}
    try:
        MODULE.dynamic_reserve(days, 0)
    except RuntimeError as exc:
        assert "Invalid quota history" in str(exc)
    else:
        raise AssertionError("Invalid quota values must fail closed")
