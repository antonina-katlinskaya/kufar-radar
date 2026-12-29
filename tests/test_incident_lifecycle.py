import unittest
from datetime import datetime, timezone, timedelta
from notifications.incident_lifecycle import reconcile

class Store:
    def __init__(self): self.data={}
    def save(self): pass

class LifecycleTests(unittest.TestCase):
    def setUp(self):
        self.store=Store()
        self.now=datetime(2026,12,10,10,tzinfo=timezone.utc)
        self.messages=[]
    def send(self,text):
        self.messages.append(text)
        return {"message_id":len(self.messages)}
    def check(self,problems=None,observed=None,recoverable=None,minutes=0,day=True,send=None):
        problems=problems or {}
        reconcile(self.store,problems,set(problems) if observed is None else observed,
                  {"x"} if recoverable is None else recoverable,self.now+timedelta(minutes=minutes),
                  lambda n:day,send or self.send,"test")
    def test_dedup_changed_text(self):
        self.check({"x":"warning 480"})
        self.check({"x":"warning 481"},minutes=60)
        self.assertEqual(len(self.messages),1)
    def test_recovery_once(self):
        self.check({"x":"failure"})
        self.check(minutes=60)
        self.check(minutes=120)
        self.assertEqual(len(self.messages),2)
        self.assertIn("восстановлена",self.messages[1])
        self.assertIn("Контрольная проверка подтвердила",self.messages[1])
        self.assertIn("Предыдущая проблема (устранена): failure",self.messages[1])
    def test_unverified_not_recovered(self):
        self.check({"x":"failure"})
        self.check(recoverable=set(),minutes=60)
        self.assertEqual(len(self.messages),1)
    def test_retry_after_failure(self):
        def fail(text): raise RuntimeError("offline")
        with self.assertRaises(RuntimeError): self.check({"x":"failure"},send=fail)
        self.check({"x":"failure"},minutes=10)
        self.assertEqual(len(self.messages),0)
        self.check({"x":"failure"},minutes=31)
        self.assertEqual(len(self.messages),1)
    def test_quiet_hours(self):
        self.check({"x":"failure"},day=False)
        self.assertEqual(len(self.messages),0)
        self.check({"x":"failure"},minutes=60)
        self.assertEqual(len(self.messages),1)
        self.check(minutes=120,day=False)
        self.check(minutes=180)
        self.assertEqual(len(self.messages),2)
    def test_observed_transient_not_recovery(self):
        self.check({"x":"failure"})
        self.check(observed={"x"},minutes=60)
        self.assertEqual(len(self.messages),1)
    def test_new_incident_after_recovery(self):
        self.check({"x":"failure"})
        self.check(minutes=60)
        self.check({"x":"failure again"},minutes=120)
        self.assertEqual(len(self.messages),3)
    def test_missing_receipt(self):
        with self.assertRaises(RuntimeError): self.check({"x":"failure"},send=lambda t:{})
        self.assertNotIn("receipt",self.store.data["incidents"]["x"])
