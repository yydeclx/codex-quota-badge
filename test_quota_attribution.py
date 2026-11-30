import copy
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from quota_attribution import estimate, sample, METHOD, prepare, account_key
from quota_accounting import quota_breakdown, reconcile_cycle
from sidebar_modules import AccountQuotaHistory


class AttributionTests(unittest.TestCase):
    def setUp(self):
        self.start=dt.datetime(2026,11,1,12).timestamp();self.reset=self.start+604800

    def q(self,used=10,offset=600):
        return {'remaining':100-used,'updatedAt':self.start+offset,'resetsAt':self.reset,'quotaAccountKey':'main-key','quotaAccount':'main'}

    def s(self,used=0,offset=0,source='cache'):
        return sample(self.start+offset,100-used,self.reset,source)

    def requests(self,rows,complete=True):
        return {'requests':[{'at':self.start+at,'weight':weight,'account':account} for at,weight,account in rows],
                'complete':complete,'start':self.start,'end':self.reset}

    def closed(self,c):
        self.assertAlmostEqual(c['localUsed']+c['otherUsed'],100-c['lastRemaining'],places=4)
        for aggregate,daily in (('localUsed','localDays'),('otherUsed','otherDays')):
            self.assertAlmostEqual(sum(x['points'] for x in c[daily].values()),c[aggregate],places=4)
            self.assertGreaterEqual(c[aggregate],0)
        view=quota_breakdown(c,c['lastRemaining'],c['reset'],sample_at=c['lastAt'])
        self.assertEqual(int(view['labels']['local'])+int(view['labels']['other']),int(view['labels']['total']))
        self.assertNotIn('unknown',view)

    def test_later_log_gap_preserves_earlier_calibration(self):
        requests=self.requests([(300,100,'__main__')],False)
        requests.update(start=self.start+1000,coverageComplete=True,
                        coverageRanges=[[self.start,self.start+600],[self.start+1000,self.start+1200]])
        c=estimate(self.q(10,1200),'__main__',{'__main__':[self.s(source='native-response'),self.s(10,600)]},requests)
        self.assertEqual(c['localUsed'],10);self.assertEqual(c['calibrationIntervals'],1);self.closed(c)
        requests['coverageRanges']=[[self.start,self.start+200],[self.start+400,self.start+1200]]
        c=estimate(self.q(10,1200),'__main__',{'__main__':[self.s(source='native-response'),self.s(10,600)]},requests)
        self.assertEqual(c['calibrationIntervals'],0)

    def test_live_main_observation_does_not_identify_unlabelled_requests(self):
        quota=self.q();quota['quotaSource']='opencodex live account quota'
        c=estimate(quota,'__main__',{'__main__':[self.s()]},self.requests([(300,100,None)]))
        self.assertEqual(c['localUsed'],0);self.closed(c)

    def test_small_local_request_during_large_shared_drop(self):
        times = (300, 600, 900, 1200)
        rows = [self.s(i, i * 300, 'native-response') for i in range(4)]
        requests = self.requests([(at - 60, 100, '__main__') for at in times])
        cycle = estimate(self.q(13, 1200), '__main__', {'__main__': rows}, requests)
        self.assertEqual((cycle['localUsed'], cycle['otherUsed']), (4, 9))
        self.closed(cycle)

    def test_history_pressure_keeps_drop_boundaries(self):
        from quota_attribution import retain_samples
        rows = [self.s(int(i >= 20), i * 60) for i in range(600)]
        saved = retain_samples(rows)
        self.assertEqual(len(saved), 256)
        for i in (0, 19, 20, 599):
            self.assertIn(rows[i], saved)

    def test_missing_data_has_no_fifty_fifty_prior(self):
        c=estimate(self.q(40),'main',{'main':[]},{'requests':[],'complete':False})
        self.assertEqual((c['localUsed'],c['otherUsed']),(0,40))
        self.assertEqual(c['workloadRate'],0);self.assertIn('暂估',c['attributionNote']);self.closed(c)

    def test_account_bound_request_and_drop_calibrate_local(self):
        c=estimate(self.q(),'main',{'main':[self.s()]},self.requests([(300,100,'main')]))
        self.assertEqual((c['localUsed'],c['otherUsed']),(10,0));self.assertEqual(c['calibrationIntervals'],1);self.closed(c)

    def test_other_accounts_requests_cannot_claim_this_accounts_drop(self):
        c=estimate(self.q(),'main',{'main':[self.s()]},self.requests([(300,100,'secondary')]))
        self.assertEqual(c['localUsed'],0);self.closed(c)

    def test_exact_pool_requests_correlate_without_unrelated_observations(self):
        rows = [self.s(), self.s(1, 300), self.s(2, 600)]
        requests = self.requests([(240, 100, 'pool-a'), (540, 200, 'pool-a'),
                                  (840, 50, 'pool-a'), (840, 99999, 'pool-b')])
        for unrelated in ([], [self.s(), self.s(80, 900)]):
            c = estimate(self.q(3, 900), 'pool-a', {'pool-a': rows, 'pool-b': unrelated}, requests)
            self.assertEqual((c['localUsed'], c['otherUsed']), (3, 0))
            self.closed(c)

    def test_exact_pool_correlation_still_bounds_abnormal_drop(self):
        rows = [self.s(i, i * 300) for i in range(4)]
        requests = self.requests([(at - 60, 100, 'pool-a') for at in (300, 600, 900, 1200)])
        c = estimate(self.q(13, 1200), 'pool-a', {'pool-a': rows}, requests)
        self.assertEqual((c['localUsed'], c['otherUsed']), (4, 9)); self.closed(c)

    def test_unscoped_or_unresolved_requests_cannot_claim_pool_drop(self):
        for account in (None, 'pool-b'):
            requests = self.requests([(300, 100, account)])
            q = {**self.q(), 'quotaSource': 'opencodex live account quota'}
            c = estimate(q, 'pool-a', {'pool-a': [self.s()]}, requests)
            self.assertEqual(c['localUsed'], 0); self.closed(c)
        requests = self.requests([(300, 100, None)])
        requests['requests'][0]['accountHint'] = True
        c = estimate(self.q(), '__main__', {'__main__': [self.s(source='native-response')]}, requests)
        self.assertEqual(c['localUsed'], 0); self.closed(c)

    def test_prepare_recalculates_existing_pool_cycle_and_isolates_switch(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            config = {'activeCodexAccountId': 'pool-b', 'codexAccounts': [
                {'id': 'pool-a', 'isMain': False, 'logLabel': 'p123abc'},
                {'id': 'pool-b', 'isMain': False, 'logLabel': 'p456def'}]}
            cache = {'quotas': {}, 'history': {'accounts': {}}}
            for ident in ('pool-a', 'pool-b'):
                cache['quotas'][ident] = {'weeklyPercent': 10, 'weeklyResetAt': self.reset,
                                          'updatedAt': self.start + 600}
                cache['history']['accounts'][ident] = {'identity': ident, 'samples': [
                    {'observedAt': self.start, 'windows': [{'family': 'account', 'window': 'weekly',
                     'usedPercent': 0, 'resetAtMs': self.reset}]}]}
            (root / 'config.json').write_text(json.dumps(config))
            (root / 'codex-quota-cache.json').write_text(json.dumps(cache))
            log = [{'requestId': 'coverage', 'timestamp': self.start * 1000,
                    'provider': 'openai', 'usage': {'totalTokens': 0}},
                   {'requestId': 'pool-request', 'timestamp': (self.start + 300) * 1000,
                    'provider': 'openai-p123abc', 'accountLogLabel': 'p123abc',
                    'usage': {'totalTokens': 100}}]
            (root / 'usage.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in log))
            h = AccountQuotaHistory(root / 'quota-history.json')
            qa = {**self.q(), 'quotaAccount': 'secondary', 'quotaAccountKey': account_key('secondary', 'pool-a')}
            h.select(qa['quotaAccountKey'])
            old = estimate(qa, 'pool-a', {}, self.requests([]))
            h.observe({**qa, '_attribution': old})
            self.assertEqual(h.view()['otherUsed'], 10)
            with patch('quota_native_evidence.collect_native_samples', side_effect=AssertionError('unrelated native evidence')):
                corrected = prepare(qa, root, root)
                qb = {**qa, 'quotaAccountKey': account_key('secondary', 'pool-b')}
                other = prepare(qb, root, root)
                again = prepare(qa, root, root)
            self.assertEqual((corrected['localUsed'], corrected['otherUsed']), (10, 0))
            self.assertEqual((other['localUsed'], other['otherUsed']), (0, 10))
            self.assertEqual(corrected, again)
            h.observe({**qa, '_attribution': corrected})
            self.assertEqual(len(h._history.data['cycles']), 1)
            reloaded = AccountQuotaHistory(root / 'quota-history.json')
            reloaded.select(qa['quotaAccountKey'])
            self.assertEqual(reloaded.view()['localUsed'], 10)
            self.closed(corrected); self.closed(other)

    def test_native_balance_cannot_assign_unlabelled_requests_to_main(self):
        requests=self.requests([(300,100,None)])
        cases=[([],0),([self.s(20),self.s(21,600)],0),([self.s(20),self.s(20,600)],0)]
        for secondary,expected in cases:
            c=estimate(self.q(),'__main__',{'__main__':[self.s(source='native-response')],'secondary':secondary},requests)
            self.assertEqual(c['localUsed'],expected);self.closed(c)

    def test_unbound_request_without_native_account_evidence_is_not_confirmed_local(self):
        c=estimate(self.q(),'__main__',{'__main__':[self.s()]},self.requests([(300,100,None)]))
        self.assertEqual(c['localUsed'],0)

    def test_missing_log_coverage_cannot_calibrate_rate(self):
        c=estimate(self.q(),'main',{'main':[self.s()]},self.requests([(300,100,'main')],False))
        self.assertEqual(c['workloadRate'],0);self.assertFalse(c['requestLogCovered']);self.closed(c)

    def test_initial_gap_uses_measured_rate_and_real_request_day(self):
        # First real sample is 20 points used. One later 10-point drop per
        # 100 workload units supports 15 local points in the initial gap.
        q=self.q(30,90000)
        rows=[self.s(20,89400)]
        c=estimate(q,'main',{'main':rows},self.requests([(300,150,'main'),(89700,100,'main')]))
        self.assertEqual((c['localUsed'],c['otherUsed']),(25,5))
        self.assertEqual(c['localDays']['2026-11-01']['points'],15)
        self.assertEqual(c['localDays']['2026-11-02']['points'],10);self.closed(c)

    def test_idle_drop_stays_other_and_not_used_to_inflate_rate(self):
        c=estimate(self.q(30,1200),'main',{'main':[self.s(),self.s(10,600)]},self.requests([(300,100,'main')]))
        self.assertEqual((c['localUsed'],c['otherUsed']),(10,20));self.closed(c)

    def test_zero_change_workload_contributes_to_rate(self):
        c=estimate(self.q(10,1200),'main',{'main':[self.s(),self.s(0,600)]},self.requests([(300,100,'main'),(900,100,'main')]))
        self.assertEqual(c['workloadRate'],.05);self.assertEqual(c['localUsed'],10);self.closed(c)

    def test_delayed_drop_without_new_requests_uses_recent_pending_work(self):
        c=estimate(self.q(10,1200),'main',{'main':[self.s(),self.s(0,600)]},self.requests([(300,100,'main')]))
        self.assertEqual(c['workloadRate'],.1);self.assertEqual(c['localUsed'],10);self.closed(c)

    def test_delayed_drop_expires_by_request_time_not_poll_time(self):
        c=estimate(self.q(10,1200),'pool-a',{'pool-a':[self.s(),self.s(0,600)]},
                   self.requests([(1,100,'pool-a')]))
        self.assertEqual((c['localUsed'],c['calibrationIntervals']),(0,0));self.closed(c)

    def test_pending_work_cannot_cross_missing_coverage_or_refund(self):
        requests=self.requests([(300,100,'pool-a')],False)
        requests['coverageRanges']=[[self.start,self.start+600],[self.start+901,self.start+1200]]
        c=estimate(self.q(10,1200),'pool-a',{'pool-a':[self.s(),self.s(0,600)]},requests)
        self.assertEqual(c['localUsed'],0);self.closed(c)
        c=estimate(self.q(10,900),'pool-a',{'pool-a':[self.s(1),self.s(1,300),self.s(0,600)]},
                   self.requests([(200,100,'pool-a')]))
        self.assertEqual(c['localUsed'],0);self.closed(c)

    def test_delayed_work_is_consumed_once_and_pool_switch_cannot_borrow_it(self):
        requests=self.requests([(300,100,'pool-a'),(1100,500,'pool-b')])
        rows=[self.s(),self.s(0,600),self.s(10,1200)]
        c=estimate(self.q(20,1500),'pool-a',{'pool-a':rows,'pool-b':rows},requests)
        self.assertEqual((c['localUsed'],c['otherUsed']),(10,10));self.closed(c)

    def test_incomplete_history_cannot_self_calibrate_from_a_long_gap(self):
        c=estimate(self.q(80,3600),'pool-a',{'pool-a':[self.s()]},
                   self.requests([(3500,1,'pool-a')]))
        self.assertEqual((c['localUsed'],c['workloadRate']),(0,0));self.closed(c)

    def test_coverage_end_must_bracket_the_quota_drop(self):
        requests=self.requests([(300,100,'pool-a')]);requests['end']=self.start+400
        c=estimate(self.q(),'pool-a',{'pool-a':[self.s()]},requests)
        self.assertEqual(c['localUsed'],0);self.closed(c)

    def test_later_calibration_never_backfills_unlabelled_history(self):
        c=estimate(self.q(30,90000),'__main__',{'__main__':[self.s(20,89400,'native-response')]},
                   self.requests([(300,10000,None),(89700,100,'__main__')]))
        self.assertEqual((c['localUsed'],c['otherUsed']),(10,20));self.closed(c)

    def test_exact_bucket_events_do_not_invent_work_between_completions(self):
        requests=self.requests([])
        requests['requests']=[{'at':self.start+10,'start':self.start+10,'end':self.start+290,
                               'weight':101,'account':'pool-a',
                               'events':[(self.start+10,1),(self.start+290,100)]}]
        rows=[self.s(),self.s(0,50),self.s(0,950),self.s(5,1000)]
        c=estimate(self.q(5,1200),'pool-a',{'pool-a':rows},requests)
        self.assertEqual(c['localUsed'],5);self.assertEqual(c['calibrationIntervals'],1);self.closed(c)
        # No completion falls inside 150..200. The earlier completion predates
        # the first balance observation; the later one cannot fund this drop.
        c=estimate(self.q(5,300),'pool-a',{'pool-a':[self.s(0,150),self.s(5,200)]},requests)
        self.assertEqual(c['localUsed'],0);self.closed(c)

    def test_late_usage_report_rebuilds_the_same_cycle_from_real_evidence(self):
        from quota_evidence import collect_requests
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'usage.jsonl'
            rows=[{'requestId':'coverage','timestamp':self.start*1000,'provider':'openai',
                   'usage':{'totalTokens':0}},
                  {'requestId':'late','timestamp':(self.start+300)*1000,'provider':'openai',
                   'actualAccountId':'pool-a','status':200,'usage':None}]
            path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            def cycle(account):
                evidence=collect_requests(Path(d),self.start,self.start+600,{'pool-a','pool-b'})
                return estimate(self.q(),account,{account:[self.s()]},evidence)
            self.assertEqual(cycle('pool-a')['localUsed'],0)
            with path.open('a') as f:
                f.write(json.dumps({**rows[1],'usage':{'totalTokens':100}})+'\n')
            fixed=cycle('pool-a')
            self.assertEqual((fixed['localUsed'],fixed['otherUsed']),(10,0))
            self.assertEqual(cycle('pool-b')['localUsed'],0)
            self.assertEqual(cycle('pool-a'),fixed);self.closed(fixed)

    def test_recent_complete_coverage_calibrates_despite_missing_week_prefix(self):
        requests=self.requests([(300,100,'main')],False)
        requests['coverageComplete']=True
        c=estimate(self.q(),'main',{'main':[self.s()]},requests)
        self.assertEqual(c['localUsed'],10);self.assertFalse(c['requestLogCovered']);self.closed(c)

    def test_full_refund_cannot_restore_old_nonlocal_usage(self):
        q=self.q(10,90000)
        rows=[self.s(),self.s(20,300),self.s(0,600),self.s(0,89400)]
        c=estimate(q,'main',{'main':rows},self.requests([(89700,100,'main')]))
        self.assertEqual((c['localUsed'],c['otherUsed']),(10,0));self.closed(c)

    def test_rebound_nets_to_official_total(self):
        c=estimate(self.q(3,1200),'main',{'main':[self.s(),self.s(10,600)]},self.requests([(300,100,'main')]))
        self.assertEqual(c['corrections'],1);self.closed(c)

    def test_window_change_and_future_samples_ignored(self):
        old=sample(self.start-100,20,self.reset-86400,'cache')
        c=estimate(self.q(),'main',{'main':[old,self.s(0,1000)]},self.requests([(300,100,'main')]))
        self.assertEqual(c['calibrationIntervals'],0);self.closed(c)

    def test_reset_jitter_is_accepted_and_wrong_window_rejected(self):
        a=self.s();a['reset']+=1
        c=estimate(self.q(),'main',{'main':[a]},self.requests([(300,100,'main')]))
        self.assertEqual(c['localUsed'],10)
        a['reset']+=1000
        c=estimate(self.q(),'main',{'main':[a]},self.requests([(300,100,'main')]))
        self.assertEqual(c['localUsed'],0)

    def test_projection_is_pure_and_method_survives_reload(self):
        c=estimate(self.q(),'main',{'main':[self.s()]},self.requests([(300,100,'main')]))
        original=copy.deepcopy(c);result=reconcile_cycle(c)
        self.assertEqual(c,original);self.assertEqual(result['attributionMethod'],METHOD)
        self.assertEqual(result,reconcile_cycle(result))

    def test_old_equal_split_backed_up_once_and_heartbeat_does_not_change_new_result(self):
        with tempfile.TemporaryDirectory() as d:
            h=AccountQuotaHistory(Path(d)/'quota-history.json');h.select('main-key')
            h.observe(self.q(40));old=h._history.path.read_bytes()
            c=estimate(self.q(40),'main',{'main':[self.s()]},self.requests([(300,100,'main')]))
            h.observe({**self.q(40),'_attribution':c})
            self.assertEqual(h._history.path.with_suffix('.attribution-v1-backup.json').read_bytes(),old)
            with patch('sidebar_modules.atomic_json') as write:
                for _ in range(10):h.observe(self.q(40),{'totalTokens':999},True)
                h.observe({**self.q(40),'_attribution':c});write.assert_not_called()
            again=AccountQuotaHistory(Path(d)/'quota-history.json');again.select('main-key')
            self.assertEqual(again.view()['attributionMethod'],METHOD);self.assertEqual(again.view()['localUsed'],40)

    def test_prepare_never_bootstraps_unbound_or_rebuilt_ledger(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'config.json').write_text('{"codexAccounts":[]}')
            cache={'quotas':{'__main__':{'weeklyPercent':10,'weeklyResetAt':self.reset,'updatedAt':self.start+600}},
                   'mainPolicyQuota':{'identityKey':'b'*64}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            h=AccountQuotaHistory(root/'quota-history.json');key=account_key('main','__main__');h.select(key)
            h.observe({**self.q(0,0),'quotaAccountKey':key});h.observe({**self.q(),'quotaAccountKey':key})
            original=h._history.path.read_bytes()
            with patch('quota_evidence.collect_requests',return_value=self.requests([(300,100,'__main__')])),patch('quota_native_evidence.collect_native_samples',return_value=[]):
                result=prepare({**self.q(),'quotaAccountKey':key},root,root)
            self.assertEqual(result['calibrationIntervals'],0);self.assertEqual(result['localUsed'],0)
            self.assertEqual(h._history.path.read_bytes(),original)

    def test_prepare_persists_accepted_snapshot_when_cache_already_advanced(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'config.json').write_text('{"codexAccounts":[]}')
            cache={'quotas':{'__main__':{'weeklyPercent':10,'weeklyResetAt':self.reset,'updatedAt':self.start+600}},
                   'mainPolicyQuota':{'identityKey':'a'*64}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            key=account_key('main','__main__')
            with patch('quota_evidence.collect_requests',return_value=self.requests([(300,100,'__main__')])),patch('quota_native_evidence.collect_native_samples',return_value=[]):
                prepare({**self.q(0,0),'quotaAccountKey':key},root,root)
                state=json.loads((root/'quota-attribution-state.json').read_text())
                self.assertEqual(len(next(iter(state['accounts'].values()))['samples']),2)
                result=prepare({**self.q(),'quotaAccountKey':key},root,root)
            self.assertEqual(result['localUsed'],10)

    def test_prepare_rejects_identity_race_and_excludes_old_identity_samples(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'config.json').write_text('{"codexAccounts":[]}')
            cache={'quotas':{'__main__':{'weeklyPercent':10,'weeklyResetAt':self.reset,'updatedAt':self.start+600}},
                   'mainPolicyQuota':{'identityKey':'new'},
                   'history':{'accounts':{'__main__':{'identity':'old','samples':[
                       {'observedAt':self.start,'windows':[{'family':'account','window':'weekly','usedPercent':0,'resetAtMs':self.reset}]}]}}}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            identity_key=hashlib.sha256(b'__main__').hexdigest()
            state={'version':2,'accounts':{identity_key:{'identity':hashlib.sha256(b'old').hexdigest(),'samples':[self.s()]}}}
            (root/'quota-attribution-state.json').write_text(json.dumps(state))
            key=account_key('main','__main__')
            with patch('quota_evidence.collect_requests',return_value=self.requests([(300,100,'__main__')])),patch('quota_native_evidence.collect_native_samples',return_value=[]):
                with self.assertRaises(ValueError):prepare({**self.q(),'quotaAccountKey':key,'quotaIdentity':hashlib.sha256(b'old').hexdigest()},root,root)
                result=prepare({**self.q(),'quotaAccountKey':key,'quotaIdentity':hashlib.sha256(b'new').hexdigest()},root,root)
            self.assertEqual(result['calibrationIntervals'],0);self.assertEqual(result['localUsed'],0)

    def test_prepare_does_not_relabel_a_cache_from_another_reset(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            (root/'config.json').write_text('{"codexAccounts":[]}')
            cache={'quotas':{'__main__':{'weeklyPercent':0,'weeklyResetAt':self.reset-86400,
                                         'updatedAt':self.start}},'mainPolicyQuota':{}}
            path=root/'codex-quota-cache.json';path.write_text(json.dumps(cache));before=path.read_bytes()
            with patch('quota_evidence.collect_requests',return_value=self.requests([(300,100,'__main__')])):
                result=prepare({**self.q(),'quotaAccountKey':account_key('main','__main__')},root,root)
            self.assertEqual(result['localUsed'],0);self.assertEqual(result['calibrationIntervals'],0)
            self.assertEqual(path.read_bytes(),before);self.closed(result)

    def test_prepare_discards_saved_samples_from_old_credential_generation(self):
        import hashlib
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)
            config={'codexAccounts':[{'id':'pool-a','isMain':False,'planCredentialGeneration':2}]}
            (root/'config.json').write_text(json.dumps(config))
            cache={'history':{'accounts':{'pool-a':{'identity':'same','samples':[
                {'observedAt':self.start,'credentialGeneration':1,'windows':[
                    {'family':'account','window':'weekly','usedPercent':0,'resetAtMs':self.reset}]}]}}}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            state={'version':2,'accounts':{hashlib.sha256(b'pool-a').hexdigest():{
                'identity':hashlib.sha256(b'same').hexdigest(),'generation':1,'samples':[self.s()]}}}
            (root/'quota-attribution-state.json').write_text(json.dumps(state))
            q={**self.q(),'quotaAccount':'secondary','quotaAccountKey':account_key('secondary','pool-a')}
            with patch('quota_evidence.collect_requests',return_value=self.requests([(300,100,'pool-a')])):
                c=prepare(q,root,root)
            self.assertEqual(c['localUsed'],0);self.assertEqual(c['calibrationIntervals'],0);self.closed(c)


if __name__=='__main__':unittest.main()
