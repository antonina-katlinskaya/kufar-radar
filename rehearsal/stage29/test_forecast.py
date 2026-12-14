import unittest
from rehearsal.stage29.trial_capacity import forecast_hours

class ForecastTest(unittest.TestCase):
    def test_only_verified_drill_is_nonrecurring(self):
        stamp="2026-12-14T07:00:00Z"
        rows=[dict(dimensions=dict(datetimeHour=stamp),sum=dict(rowsWritten=15367,rowsRead=128735))]
        def item(uid,n):
            return dict(dimensions=dict(databaseId=uid),sum=dict(rowsWritten=n))
        test=item("b2920091-e888-4288-8e36-d4a01d9b2d65",13365)
        live=item("other",2002)
        self.assertEqual(forecast_hours(rows,[stamp],[test,live]),[dict(rowsWritten=2002,rowsRead=128735)])
        self.assertEqual(rows[0]["sum"]["rowsWritten"],15367)
        for detail in (None,[test],[item("unknown",13365),live],[test,live,live],
                       [item(test["dimensions"]["databaseId"],13364),item("other",2003)]):
            self.assertEqual(forecast_hours(rows,[stamp],detail),[rows[0]["sum"]])
        with self.assertRaises(RuntimeError):
            forecast_hours(rows,[],[test,live])
