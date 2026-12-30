import unittest
import base64
import copy
import json
from unittest.mock import patch
from datetime import datetime, timezone, timedelta
from notifications.radar_technical import daytime, bir_bot_problem, pipeline_problem, observe_pipeline, Store, merge_technical_state


class TechnicalTests(unittest.TestCase):
    def test_minsk_quiet_hours(self):
        for utc_hour, expected in [(4, False), (5, True), (18, True), (19, False), (23, False)]:
            self.assertEqual(daytime(datetime(2026,11,18,utc_hour,tzinfo=timezone.utc)),expected)

    def test_quota_has_human_reason(self):
        key,text=pipeline_problem({'BIR_REFRESH_OUTCOME':'failure'}, {'codes':[7500], 'quotaKind':'read'})
        self.assertEqual(key,'bir_database')
        self.assertIn('03:00',text)
        self.assertIn('квота',text)

    def test_generic_7500_is_not_quota(self):
        _, text = pipeline_problem({'BIR_REFRESH_OUTCOME':'failure'}, {'codes':[7500]})
        self.assertNotIn('квота', text)

    def test_skipped_scan_is_not_an_error(self):
        self.assertIsNone(pipeline_problem({'BIR_REFRESH_OUTCOME':'success','RADAR_SCAN_OUTCOME':'skipped'},{}))

    def test_parent_failure_takes_priority(self):
        self.assertEqual(pipeline_problem({'BIR_REFRESH_OUTCOME':'failure','RADAR_SCAN_OUTCOME':'failure'}, {})[0], 'bir_database')

    def test_bridge_failure(self):
        self.assertEqual(pipeline_problem({'BIR_REFRESH_OUTCOME':'success','KUFAR_BRIDGE_OUTCOME':'failure'}, {})[0], 'kufar_source')

    def test_pipeline_transient_failure_then_success(self):
        state={}
        now=datetime(2026,11,26,12,tzinfo=timezone.utc)
        problem=('radar','temporary failure')
        self.assertEqual(observe_pipeline(state,problem,now),(None,True))
        self.assertEqual(observe_pipeline(state,None,now+timedelta(minutes=15),True),(None,True))
        self.assertNotIn('pipeline_observation',state)

    def test_pipeline_persistent_failure(self):
        state={}
        now=datetime(2026,11,26,12,tzinfo=timezone.utc)
        problem=('radar','failure')
        self.assertEqual(observe_pipeline(state,problem,now),(None,True))
        self.assertEqual(observe_pipeline(state,problem,now+timedelta(seconds=60)),(None,False))
        self.assertEqual(observe_pipeline(state,problem,now+timedelta(minutes=15)),(problem,True))

    def test_pipeline_skipped_not_recovery(self):
        state={}
        now=datetime(2026,11,26,12,tzinfo=timezone.utc)
        problem=('radar','failure')
        observe_pipeline(state,problem,now)
        self.assertEqual(observe_pipeline(state,None,now+timedelta(minutes=5)),(None,False))
        self.assertIn('pipeline_observation',state)

    def test_pipeline_quota_immediate(self):
        now=datetime(2026,11,26,12,tzinfo=timezone.utc)
        problem=('bir_database','quota')
        self.assertEqual(observe_pipeline({},problem,now,quota=True),(problem,True))


class TechnicalStateConflictTests(unittest.TestCase):
    def test_three_way_merge_preserves_separate_receipts(self):
        base = {'schema': 1, 'incidents': {'x': {'active': True}}}
        local = copy.deepcopy(base)
        local['incidents']['x']['receipt'] = {'message_id': 14}
        remote = copy.deepcopy(base)
        remote['storage_incidents'] = {'archive': {'receipt': {'message_id': 31}}}
        merged = merge_technical_state(base, local, remote)
        self.assertEqual(merged['incidents']['x']['receipt']['message_id'], 14)
        self.assertEqual(merged['storage_incidents']['archive']['receipt']['message_id'], 31)

    def test_three_way_merge_refuses_conflicting_receipts(self):
        base = {'incidents': {'x': {'active': True}}}
        local = {'incidents': {'x': {'active': False}}}
        remote = {'incidents': {'x': {'active': 'unknown'}}}
        with self.assertRaisesRegex(RuntimeError, 'Concurrent'):
            merge_technical_state(base, local, remote)

    def test_retry_409_persists_merged_state_and_future_changes(self):
        base = {'schema': 1, 'incidents': {'x': {'active': True}}}
        current = copy.deepcopy(base)
        current['storage_incidents'] = {'archive': {'receipt': {'message_id': 81}}}
        successful = []
        requests = []
        def encoded(value):
            return base64.b64encode(json.dumps(value).encode()).decode()
        def fake_api(url, body=None, token=None, method=None, missing=False):
            if method == 'PUT':
                requests.append(json.loads(base64.b64decode(body['content'])))
                if len(requests) == 1:
                    raise RuntimeError('Remote request failed, HTTP 409')
                successful.append(copy.deepcopy(requests[-1]))
                return {'content': {'sha': 'written-' + str(len(successful))}}
            if url.endswith('?ref=realt-state'):
                if len(requests) == 0:
                    return {'sha': 'base-sha', 'content': encoded(base)}
                return {'sha': 'remote-sha', 'content': encoded(current)}
            raise AssertionError(url)
        with patch('notifications.radar_technical.api', side_effect=fake_api), patch('notifications.radar_technical.time.sleep'):
            with patch.dict('os.environ', {'GITHUB_TOKEN': 'test-token'}):
                store = Store()
                entry = store.data['incidents']['x']
                entry['receipt'] = {'message_id': 21}
                store.save()
                self.assertEqual(successful[0]['incidents']['x']['receipt']['message_id'], 21)
                self.assertEqual(successful[0]['storage_incidents']['archive']['receipt']['message_id'], 81)
                self.assertEqual(store.remote_baseline, successful[0])
                self.assertIs(entry, store.data['incidents']['x'])
                self.assertEqual(store.baseline, store.data)
                entry['recovery_pending'] = {'text': 'recovered'}
                store.save()
                self.assertEqual(successful[1]['storage_incidents']['archive']['receipt']['message_id'], 81)
                self.assertEqual(successful[1]['incidents']['x']['recovery_pending']['text'], 'recovered')
                self.assertEqual(store.remote_baseline, successful[1])
                self.assertEqual(store.baseline, store.data)
                self.assertIs(entry, store.data['incidents']['x'])
                entry['active'] = False
                self.assertTrue(store.baseline['incidents']['x']['active'])
                store.save()
                self.assertFalse(successful[2]['incidents']['x']['active'])


class BirBotDiagnosticTests(unittest.TestCase):
    def test_bir_error_categories_are_safe(self):
        now=datetime(2026,12,29,12,tzinfo=timezone.utc)
        for category, label in [('timeout','время ожидания'),('source_validation','целостности'),
                                ('source_http','HTTP'),('telegram','Telegram'),
                                ('runtime_limit','лимит'),('network','Сетевая'),
                                ('unknown','не классифицирована')]:
            with self.subTest(category=category):
                _, message=bir_bot_problem({'ok':False,'now':now.isoformat(),'reason':'last_error','errorKind':category},now)
                self.assertIn(label,message)
        _, message=bir_bot_problem({'ok':False,'now':now.isoformat(),'reason':'last_error','errorKind':'private-token'},now)
        self.assertNotIn('private-token',message)
        self.assertIn('не раскрыта',message)

    def test_recent_success_does_not_hide_last_error(self):
        now=datetime(2026,12,29,15,tzinfo=timezone.utc)
        key,text=bir_bot_problem({'ok':False,'now':now.isoformat(),'reason':'last_error','ageSeconds':180,'maxAgeSeconds':300},now)
        self.assertEqual(key,'bir_bot_error')
        self.assertIn('180',text)
        self.assertIn('пределах допустимой свежести',text)
        self.assertIn('не раскрыта',text)

    def test_metadata_is_distinguished(self):
        now=datetime(2026,12,29,15,tzinfo=timezone.utc)
        key,text=bir_bot_problem({'ok':False,'now':now.isoformat(),'reason':'metadata_error'},now)
        self.assertEqual(key,'bir_bot_error')
        self.assertIn('метаданных',text)
