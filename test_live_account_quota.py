import json,tempfile,time,unittest
from pathlib import Path
from unittest.mock import patch,MagicMock
import quota_badge as q

class LiveQuotaTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'runtime-port.json').write_text('{"pid":123,"port":10100}')
        (self.root/'admin-api-token').write_text('fixture-only')
        q._LIVE_STATE.clear()
        self.rows=[{'id':'__main__','isMain':True,'quota':{'updatedAt':time.time()*1000,'weeklyPercent':48,'weeklyResetAt':time.time()+86400}},
                   {'id':'secondary','isMain':False,'quota':{'updatedAt':time.time()*1000,'weeklyPercent':55,'weeklyResetAt':time.time()+99999}}]
    def connection(self,status=200):
        c=MagicMock();r=c.getresponse.return_value;r.status=status;r.read.return_value=json.dumps({'accounts':self.rows}).encode();return c
    def test_roles_and_shared_throttle(self):
        c=self.connection()
        with patch('quota_badge.http.client.HTTPConnection',return_value=c) as factory:
            self.assertEqual(q._live_account_quota(self.root,'__main__')['weeklyPercent'],48)
            self.assertEqual(q._live_account_quota(self.root,'secondary')['weeklyPercent'],55)
            factory.assert_called_once_with('127.0.0.1',10100,timeout=8)
            self.assertEqual(c.request.call_args.args[:2],('GET','/api/codex-auth/accounts?refresh=1'))
            c.close.assert_called_once()
    def test_failure_backoff_and_no_wrong_account_fallback(self):
        with patch('quota_badge.http.client.HTTPConnection',return_value=self.connection(503)) as factory:
            for _ in range(2):
                with self.assertRaises(ValueError):q._live_account_quota(self.root,'__main__')
            factory.assert_called_once()
    def test_stale_timestamp_not_renewed_by_success(self):
        self.rows[0]['quota']['updatedAt']=(time.time()-2000)*1000
        with patch('quota_badge.http.client.HTTPConnection',return_value=self.connection()):
            with self.assertRaises(ValueError):q._live_account_quota(self.root,'__main__')
    def test_main_flag_conflict_is_rejected(self):
        self.rows[0]['isMain']=False
        with patch('quota_badge.http.client.HTTPConnection',return_value=self.connection()):
            with self.assertRaises(ValueError):q._live_account_quota(self.root,'__main__')

    def test_same_gateway_after_sign_in_never_relabels_old_live_quota(self):
        import os
        import hashlib
        path=self.root/'codex-quota-cache.json'
        def login(name):
            path.write_text(json.dumps({'mainPolicyQuota':{'identityKey':name}}))
        login('owner-a')
        self.rows[0]['quota']['weeklyPercent']=28
        first=self.connection()
        self.rows[0]['quota']['weeklyPercent']=91
        second=self.connection()
        with patch.dict(os.environ,OPENCODEX_HOME=str(self.root)), \
                patch('quota_badge.http.client.HTTPConnection',side_effect=[first,second]) as call:
            self.assertEqual(q.fetch_quota()['remaining'],72)
            login('owner-b-changed')
            b=q.fetch_quota()
            self.assertEqual(b['remaining'],9)
            self.assertEqual(b['quotaIdentity'],hashlib.sha256(b'owner-b-changed').hexdigest())
            self.assertNotIn('_owner',b)
            self.assertEqual(call.call_count,2)

    def test_identity_changes_during_http_read_reject_the_entire_old_row(self):
        path=self.root/'codex-quota-cache.json'
        path.write_text('{"mainPolicyQuota":{"identityKey":"original"}}')
        conn=self.connection()
        body=conn.getresponse.return_value.read.return_value
        def replace_login(limit):
            path.write_text('{"mainPolicyQuota":{"identityKey":"different"}}')
            return body
        conn.getresponse.return_value.read.side_effect=replace_login
        with patch('quota_badge.http.client.HTTPConnection',return_value=conn):
            with self.assertRaises(ValueError):q._live_account_quota(self.root,'__main__')
        self.rows[0]['quota']['weeklyPercent']=91
        with patch('quota_badge.http.client.HTTPConnection',return_value=self.connection()) as call:
            self.assertEqual(q._live_account_quota(self.root,'__main__')['weeklyPercent'],91)
            call.assert_called_once()

    def test_first_network_failure_still_schedules_disk_cache_retry(self):
        import os
        cache={'quotas':{'__main__':self.rows[0]['quota']}}
        (self.root/'codex-quota-cache.json').write_text(json.dumps(cache))
        with patch.dict(os.environ,OPENCODEX_HOME=str(self.root)), \
                patch('quota_badge.http.client.HTTPConnection',return_value=self.connection(503)), \
                patch('quota_badge.time.monotonic',return_value=20):
            state={}
            self.assertEqual(q.fetch_quota(refresh_status=state)['remaining'],52)
            self.assertEqual(state,{'due':35,'failed':True})

    def test_cached_read_reports_real_deadline_and_failure(self):
        import os
        with patch.dict(os.environ,OPENCODEX_HOME=str(self.root)), \
                patch('quota_badge.http.client.HTTPConnection',side_effect=[self.connection(),self.connection(503)]) as call, \
                patch('quota_badge.time.monotonic',return_value=0) as clock:
            state={}
            q.fetch_quota(refresh_status=state)
            self.assertEqual(state,{'due':300,'failed':False})
            clock.return_value=299
            q.fetch_quota(refresh_status=state)
            self.assertEqual(state,{'due':300,'failed':False})
            clock.return_value=300
            q.fetch_quota(refresh_status=state)
            self.assertEqual(state,{'due':315,'failed':True})
            self.assertEqual(call.call_count,2)

if __name__=='__main__':unittest.main()
