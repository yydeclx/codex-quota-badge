import queue
import unittest
from unittest.mock import MagicMock, patch
import json
import os
from pathlib import Path
import tempfile
from native_badge import Badge
from sidebar_plugin import SidebarPlugin


class AccountRuntimeTests(unittest.TestCase):
    def badge(self):
        b=SidebarPlugin.__new__(SidebarPlugin)
        b.config={'quotaAccount':'main'};b.quota_generation=2
        b.data=None;b.error=False;b.busy=True;b.boundary_busy=True
        b.results=queue.Queue();b.boundary_results=queue.Queue()
        b.quota_history=MagicMock();b.reset_signals=MagicMock();b.reset_signals.data={}
        b.update_visual=MagicMock();b.write_status=MagicMock();b.log_error=MagicMock()
        b.pending_settlement=None;b.last_quota_remaining=None
        return b

    def test_pool_switch_discards_old_balance_and_inflight_result(self):
        b=self.badge()
        b.config['quotaAccount']='secondary'
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, OPENCODEX_HOME=directory):
            path=Path(directory)/'config.json'
            for index, ident in enumerate(('one','two',None)):
                path.write_text(json.dumps({'activeCodexAccountId':ident,'codexAccounts':[
                    {'id':v,'isMain':False} for v in ('one','two')]}))
                os.utime(path,(1800000000+index,1800000000+index))
                old=b.quota_generation
                b.data={'remaining':10}
                b.next_pool_check=0
                b.check_pool_selection()
                self.assertIsNone(b.data)
                self.assertEqual(b.quota_generation,old+1)
                b.results.put(({'remaining':10},False,old))
                Badge.window_proc(b,1,0x8001,0,0)
                self.assertIsNone(b.data)
                b.next_pool_check=0
                b.check_pool_selection()
                self.assertEqual(b.quota_generation,old+1)

    def test_auto_follows_selection_and_rejects_racing_results_including_same_role(self):
        from quota_attribution import account_key
        b=self.badge();b.config['quotaAccount']='auto'
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, OPENCODEX_HOME=directory):
            path=Path(directory)/'config.json'
            previous=None
            for n,ident in enumerate(('__main__','one','two','__main__')):
                path.write_text(json.dumps({'activeCodexAccountId':ident,'activeCodexAccountPinned':ident,
                    'codexAccounts':[{'id':i,'isMain':False} for i in ('one','two')]}))
                os.utime(path,(1800000000+n,1800000000+n))
                if previous:
                    b.next_pool_check=float('inf')
                    self.assertFalse(b.accept_quota(previous))
                    self.assertIsNone(b.data)
                    self.assertEqual(b.next_refresh,0)
                role='main' if ident=='__main__' else 'secondary'
                q={'quotaAccount':role,'quotaAccountKey':account_key(role,ident),
                   'remaining':n*25,'resetsAt':2000000000,'updatedAt':1800000000+n}
                self.assertTrue(b.accept_quota(q))
                self.assertEqual(b.data,q)
                b.quota_history.select.assert_called_with(q['quotaAccountKey'])
                self.assertEqual(b.config['quotaAccount'],'auto')
                previous=q

    def test_visible_background_tracks_manual_switch_without_regular_fetches(self):
        b=self.badge()
        b.config={'quotaAccount':'auto'}
        b.target=11;b.hwnd=22;b.test_host=None;b.win=MagicMock()
        b.win.u.IsIconic.return_value=False
        b.check_for_update=MagicMock();b.refresh_composer=MagicMock()
        b.sync_power_mode=MagicMock(return_value=False)
        b.busy=b.boundary_busy=False
        b.refresh=MagicMock(side_effect=lambda:setattr(b,'next_refresh',123))
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, OPENCODEX_HOME=directory):
            path=Path(directory)/'config.json'
            for n,ident in enumerate(('__main__','one','two','__main__')):
                path.write_text(json.dumps({'activeCodexAccountId':ident,
                    'codexAccounts':[{'id':i,'isMain':False} for i in ('one','two')]}))
                os.utime(path,(1800000000+n,1800000000+n))
                b.next_pool_check=0
                b.win.u.IsIconic.return_value=True
                b.heartbeat()
                self.assertEqual(b.refresh.call_count,n)
                b.win.u.IsIconic.return_value=False
                b.heartbeat()
                self.assertEqual(b.pool_member,ident)
                self.assertEqual(b.refresh.call_count,n+1)
                b.next_pool_check=0
                b.heartbeat()
                self.assertEqual(b.refresh.call_count,n+1)
            b.win.u.SetTimer.assert_not_called()

    def test_late_success_and_failure_never_override_new_selection(self):
        for data,error in (({'remaining':50},False),(None,'TimeoutError')):
            b=self.badge();b.results.put((data,error,1))
            Badge.window_proc(b,1,0x8001,0,0)
            self.assertIsNone(b.data);self.assertFalse(b.busy)
            self.assertEqual(b.next_refresh,0);self.assertFalse(b.error)
            b.quota_history.select.assert_not_called();b.log_error.assert_not_called()

    def test_fixed_login_identity_change_clears_balance_and_rejects_old_worker(self):
        from quota_badge import quota_selection
        b=self.badge()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ,OPENCODEX_HOME=directory):
            path=Path(directory)/'codex-quota-cache.json'
            path.write_text('{"mainPolicyQuota":{"identityKey":"owner-a"}}')
            key=quota_selection(path.parent,'main')[1]
            data={'quotaAccount':'main','quotaAccountKey':'key','quotaIdentity':key,
                  'remaining':72,'updatedAt':1800000000,'resetsAt':2000000000}
            self.assertTrue(b.accept_quota(data))
            path.write_text('{"mainPolicyQuota":{"identityKey":"owner-b-changed"}}')
            self.assertTrue(b.check_pool_selection(force=True))
            self.assertIsNone(b.data)
            self.assertFalse(b.accept_quota(data))
            self.assertIsNone(b.data)

    def test_late_boundary_result_cannot_enter_new_account_history(self):
        b=self.badge();b.boundary_results.put(({'remaining':50},{},True,False,None,1))
        b.window_proc(1,0x8009,0,0)
        b.quota_history.observe.assert_not_called();self.assertIsNone(b.data)
        self.assertFalse(b.boundary_busy);self.assertEqual(b.next_refresh,0)

    def test_mismatched_or_unscoped_observation_is_rejected(self):
        for q in ({'quotaAccount':'secondary','quotaAccountKey':'other'}, {'remaining':50}):
            b=self.badge();self.assertFalse(b.accept_quota(q))
            self.assertIsNone(b.data);b.quota_history.select.assert_not_called()

    def test_matching_account_resets_cross_account_confirmation(self):
        b=self.badge();b.data={'quotaAccountKey':'other'}
        b.reset_signals.data={'quotaAccountKey':'other','accountConfirmation':{'to':100},'accountCandidate':{'to':100},'probability24h':48}
        q={'quotaAccount':'main','quotaAccountKey':'main-key','remaining':63,'resetsAt':2000000000,'updatedAt':1800000000}
        self.assertTrue(b.accept_quota(q));self.assertEqual(b.data,q)
        b.quota_history.select.assert_called_once_with('main-key')
        self.assertNotIn('accountConfirmation',b.reset_signals.data)
        self.assertNotIn('accountCandidate',b.reset_signals.data)
        self.assertEqual(b.reset_signals.data['probability24h'],48)

    def test_startup_does_not_restore_legacy_or_other_account_balance(self):
        b=self.badge();self.assertEqual(b.restore_last_quota(),(None,False))

    def test_alert_same_reset_remains_independent_between_accounts(self):
        import tempfile
        from pathlib import Path
        from sidebar_options import QuotaAlert
        with tempfile.TemporaryDirectory() as d:
            a=QuotaAlert(Path(d)/'alert.json');config={'quotaAlertEnabled':True,'quotaAlertThreshold':20}
            q={'remaining':10,'resetsAt':2000000000,'quotaAccountKey':'main'}
            a.mark(config,q);self.assertFalse(a.due(config,q))
            self.assertTrue(a.due(config,{**q,'quotaAccountKey':'secondary'}))
            a.mark(config,{**q,'quotaAccountKey':'secondary'})
            self.assertFalse(a.due(config,q))
            restored=QuotaAlert(Path(d)/'alert.json')
            self.assertFalse(restored.due(config,q))

if __name__=='__main__':unittest.main()
