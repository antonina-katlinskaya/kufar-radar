import unittest
from datetime import datetime, timezone
from rehearsal.stage29.sealed_recovery import validate_sequences, budget


class RecoveryChecks(unittest.TestCase):
    def test_interrupted_sequence(self):
        def seq(n):
            return [{"name": "events", "seq": n}]
        for n in (40, 41, 42):
            validate_sequences(seq(40), seq(n), seq(42))
        for bad in (seq(39), seq(43), [], seq(41)*2, seq(None)):
            with self.assertRaises(RuntimeError):
                validate_sequences(seq(40), bad, seq(42))

    def test_partial_run_budget(self):
        usage = dict(date=datetime.now(timezone.utc).date().isoformat(), read=100, write=40)
        def run(r, w, size=480000000):
            return budget(size, usage, r, w, 200, 500000)
        self.assertFalse(run(20, 2)["authorization_to_activate"])
        # 500 MB minus 7 MB reserve, 1 MB fixed, 3 x 500000 and 200 x 4096.
        self.assertFalse(run(1, 2, 489_680_800)["authorization_to_activate"])
        for args in [(100000, 1), (1, 10000), (1, 2, 489_680_801), (None, 1)]:
            with self.assertRaises(RuntimeError):
                run(*args)


if __name__ == "__main__":
    unittest.main()
