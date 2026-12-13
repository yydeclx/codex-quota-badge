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

    def test_equal_97_point_totals_split_by_independent_work_not_a_fixed_share(self):
        # Four isolated one-point settlements calibrate each run. Another 31
        # charges are posted in two parts, with no new request in the second.
        for weight, expected in [(300, (97, 0)), (100, (35, 62))]:
            with self.subTest(weight=weight):
                rows = [self.s(i, 60*i) for i in range(5)]
                events = [(60*i-5, 100, '__main__') for i in range(1, 5)]
                for i in range(31):
                    at = 300+120*i
                    rows.extend([self.s(5+3*i, at), self.s(7+3*i, at+60)])
                    events.append((at-5, weight, '__main__'))
                c = estimate(self.q(97, at+60), '__main__', {'__main__':rows}, self.requests(events))
                self.assertEqual((c['localUsed'], c['otherUsed']), expected)
                self.closed(c)

    def test_split_debits_calibrate_prior_work_like_single_debits(self):
        for sparse in (False,True):
            for split in (False,True):
                with self.subTest(sparse=sparse,split=split):
                    rows = ([self.s()] if sparse else [])+[self.s(62,7200)]
                    events = [(i*100,100,'main') for i in range(1,63)]
                    used = 62
                    for i in range(15):
                        at = 7200+300*i
                        points = 1 if i < 5 else 3
                        events.append((at+45,points*100,'main'))
                        if points == 3 and split:
                            rows.append(self.s(used+1,at+60))
                        used += points
                        rows.append(self.s(used,at+120))
                    c = estimate(self.q(97,at+300),'main',{'main':rows},self.requests(events))
                    self.assertEqual((c['localUsed'],c['otherUsed'],c['workloadRate']),(97,0,.01))
                    self.closed(c)

    def test_missing_tokens_do_not_remove_independently_learned_limit(self):
        rows = [self.s(i,300*i) for i in range(5)]
        logs = self.requests([(300*i-60,100,'main') for i in range(1,6)],complete=False)
        logs.update(coverageRanges=[[self.start,self.start+1479],[self.start+1481,self.start+1500]],
                    requestCoverageRanges=[[self.start,self.start+1500]])
        c = estimate(self.q(66,1500),'main',{'main':rows},logs)
        self.assertEqual((c['localUsed'],c['otherUsed'],c['calibrationIntervals']), (5,61,4))
        self.closed(c)

    def test_sparse_25_point_drop_requires_matching_workload_and_account(self):
        rows = [self.s(i, 60*i) for i in range(4)]
        prior = [(60*i-5, 100, '__main__') for i in range(1, 4)]
        for count, account, expected in [(25,'__main__',28), (1,'__main__',4),
                                          (25,'pool',3), (0,None,3)]:
            with self.subTest(count=count, account=account):
                changes = prior+[(250+i*1000,100,account) for i in range(count)]
                c = estimate(self.q(28,25500), '__main__', {'__main__':rows}, self.requests(changes))
                self.assertEqual((c['localUsed'], c['otherUsed']), (expected,28-expected))
                self.assertEqual(c['calibrationIntervals'], 3)
                self.closed(c)

    def test_old_settled_work_cannot_pay_for_an_idle_drop_after_flat_poll(self):
        rows = [self.s(i, 60*i) for i in range(4)]+[self.s(3, 3500)]
        events = [(60*i-5, 100, 'main') for i in range(1, 4)]+[(200,100,'main'),(230,100,'main')]
        c = estimate(self.q(5,3600), 'main', {'main':rows}, self.requests(events))
        self.assertEqual((c['localUsed'], c['otherUsed']), (3,2))
        self.closed(c)

    def test_repeated_stale_native_readings_are_not_second_charge_or_real_credit(self):
        rows = [self.s(), self.s(50, 60), self.s(49, 67, 'native-response'),
                self.s(49, 69, 'native-response')]
        events = self.requests([(55,100,'main')])
        c = estimate(self.q(50, 85), 'main', {'main':rows}, events)
        self.assertEqual((c['localUsed'], c['otherUsed'], c['ignoredJitter'], c['corrections']), (50,0,2,0))
        for end, used in [(69,49), (600,50)]:
            c = estimate(self.q(used, end), 'main', {'main':rows}, events)
            self.assertEqual((c['ignoredJitter'], c['corrections']), (0,1))
            self.closed(c)

    def test_evidence_retention_survives_hundreds_of_jitter_readings(self):
        from quota_attribution import retain_samples
        rows = [self.s(i, i*60) for i in range(55)]
        rows += [self.s(53+i%2, 4000+i) for i in range(600)]
        saved = retain_samples(rows)
        self.assertLessEqual(len(saved), 256)
        self.assertTrue(all(self.s(i, i*60) in saved for i in range(55)))
        self.assertEqual(saved[-1], rows[-1])

    def test_accepted_work_is_scoped_and_cannot_reappear_on_a_new_identity(self):
        import hashlib
        import os
        import sqlite3
        import quota_evidence
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {'CODEX_HOME': d}):
            root = Path(d)
            identity = hashlib.sha256(b'opencodex-main-quota-v1\0owner').hexdigest()
            session = 'local-thread'
            digest = hashlib.sha256(session.encode()).hexdigest()[:32]
            path = root/'rollout.jsonl'
            metadata = {'type':'session_meta','payload':{'creator_account_id':'owner','id':session}}
            sample_row = {'type':'event_msg','timestamp':dt.datetime.fromtimestamp(
                self.start+300, dt.timezone.utc).isoformat(),'payload':{'type':'token_count',
                'info':{'last_token_usage':{'total_tokens':120}},
                'rate_limits':{'secondary':{'window_minutes':10080,'used_percent':1,'resets_at':self.reset}}}}
            path.write_text(json.dumps(metadata)+'\n'+json.dumps(sample_row)+'\n')
            db = sqlite3.connect(root/'state_5.sqlite')
            with db:
                db.execute('CREATE TABLE threads(id TEXT, creator_account_id TEXT, rollout_path TEXT, updated_at INTEGER)')
                db.execute('INSERT INTO threads VALUES (?, ?, ?, ?)',(session,'owner',str(path),self.start+300))
            db.close()
            config = {'codexAccounts':[{'id':'pool','isMain':False,'logLabel':'p123abc'}]}
            (root/'config.json').write_text(json.dumps(config))
            window = {'family':'account','window':'weekly','usedPercent':0,'resetAtMs':self.reset}
            owners = {k:{'identity':v,'samples':[{'observedAt':self.start,'windows':[window]}]}
                      for k,v in [('__main__',identity),('pool','pool-identity')]}
            cache = {'mainPolicyQuota':{'identityKey':identity},'history':{'accounts':owners}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            native = {'provider':'openai','admissionKind':'loopback','status':200,'usageStatus':'reported',
                      'inboundProtocol':'responses','protocolTrace':{'mode':'native'},
                      'routeDecision':{'routeKind':'native','selected':{'provider':'openai'}},
                      'conversationId':digest, 'usage':{'totalTokens':100}}
            log = root/'usage.jsonl'
            def add(at):
                with log.open('a') as stream:
                    stream.write(json.dumps({**native,'timestamp':(self.start+at)*1000,
                                             'requestId':'request-'+str(at)})+'\n')
            log.write_text(json.dumps({'requestId':'coverage','provider':'openai','usage':{'totalTokens':0},
                                       'timestamp':self.start*1000})+'\n')
            add(290)
            q = self.q(1, 300)
            first = prepare(q, root, root)
            self.assertEqual((first['localUsed'], first['nativeLinkedRequests']), (1,1))
            other = prepare({**q,'quotaAccount':'secondary','quotaAccountKey':account_key('secondary','pool')}, root, root)
            self.assertEqual((other['localUsed'], other['nativeLinkedRequests']), (0,0))
            state = (root/'quota-attribution-state.json').read_text()
            for marker in (session,digest,identity,'owner','request-290',str(root).replace('\\','\\\\')):
                self.assertNotIn(marker, state)
            # Session index unavailable after restart: proof stops at 290.
            (root/'state_5.sqlite').unlink()
            quota_evidence._CACHES.clear()
            add(490)
            second = prepare(self.q(2,600), root, root)
            self.assertEqual((second['localUsed'],second['otherUsed'],second['nativeLinkedRequests']), (1,1,1))
            cache['mainPolicyQuota']['identityKey'] = owners['__main__']['identity'] = 'e'*64
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            changed = prepare(self.q(2,600), root, root)
            self.assertEqual((changed['localUsed'],changed['nativeLinkedRequests']), (0,0))
            self.closed(changed)

    def test_bounded_tail_inside_archived_bin_keeps_the_prefix_unless_conflicting(self):
        from quota_attribution import _weekly_index
        for account, bounded, count in [('main',True,3),('main',False,2),('pool',True,1),(None,True,1)]:
            with self.subTest(account=account,bounded=bounded):
                end = self.start+120
                previous = {'until':end, 'bins':[[self.start+90,300,3,0]],
                            'coverageRanges':[[self.start,end]],'requestCoverageRanges':[[self.start,end]]}
                logs = self.requests([(60,100,account),(90,100,'main')],complete=False)
                first = self.start+60
                logs.update(logStart=first,scanComplete=True,boundedTail=bounded,
                            coverageRanges=[[first,end]],requestCoverageRanges=[[first,end]])
                saved = {'identity':'id'}
                index = _weekly_index(logs,'main',[self.s()],saved,self.reset,end,previous)
                self.assertEqual(index.count,count)
                self.assertEqual(index.work(self.start,end)[0],count*100)
                again = _weekly_index(logs,'main',[self.s()],saved,self.reset,end,saved['work'])
                self.assertEqual(again.count,count)

    def test_rotated_log_preserves_old_closed_intervals_once_without_interpolating(self):
        import quota_evidence
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root/'config.json').write_text(json.dumps({'codexAccounts':[{'id':'p','isMain':False}]}))
            rows = [{'observedAt':self.start+at,'windows':[
                {'family':'account','window':'weekly','usedPercent':used,'resetAtMs':self.reset}]}
                for at, used in [(0,0),(100,1),(160,2),(250,3)]]
            cache = {'history':{'accounts':{'p':{'identity':'pool-one','samples':rows}}}}
            (root/'codex-quota-cache.json').write_text(json.dumps(cache))
            q = {**self.q(4,600),'quotaAccount':'secondary','quotaAccountKey':account_key('secondary','p')}
            log = root/'usage.jsonl'
            def write(times):
                log.write_text(''.join(json.dumps({'requestId':str(at),'timestamp':(self.start+at)*1000,
                    'provider':'openai','actualAccountId':'p','usage':{'totalTokens':100 if at else 0}})
                    +'\n' for at in times))
                quota_evidence._CACHES.clear()
                return prepare(q, root, root)
            first = write([0,90,230,300,560])
            replay = write([230,300,560])
            log.unlink()
            missing = prepare(q, root, root)
            for c in (first,replay,missing):
                self.assertEqual((c['localUsed'],c['otherUsed'],c['requestEvidenceCount']), (3,1,4))
                self.closed(c)
            reset = {**q, 'resetsAt':self.reset+604800,'updatedAt':self.reset+600}
            self.assertEqual(prepare(reset,root,root)['requestEvidenceCount'],0)

    def test_transient_evidence_error_preserves_verified_account_only(self):
        with tempfile.TemporaryDirectory() as d:
            h = AccountQuotaHistory(Path(d)/'quota-history.json')
            h.select('main-key')
            q = {**self.q(2,600),'quotaIdentity':'a'*64}
            c = estimate(q, 'main', {'main':[self.s()]}, self.requests([(300,100,'main')]))
            c['evidenceIdentity'] = q['quotaIdentity']
            h.observe({**q, '_attribution':c})
            later = {**q, 'updatedAt':q['updatedAt']+60}
            error = estimate(later,'main',{},self.requests([],False))
            error['evidenceError'] = 'PermissionError'
            h.observe({**later, '_attribution':error})
            self.assertEqual(h.view(), c)
            h.observe({**later, 'quotaIdentity':'b'*64, '_attribution':error})
            self.assertEqual(h.view()['localUsed'], 0)

    def test_previous_estimator_ledger_survives_heartbeat_before_evidence_refresh(self):
        with tempfile.TemporaryDirectory() as d:
            h = AccountQuotaHistory(Path(d)/'quota-history.json')
            h.select('main-key')
            c = estimate(self.q(),'main',{'main':[self.s()]},self.requests([(300,100,'main')]))
            c['attributionMethod'] = 'account-request-calibration-v2'
            h._history.data['cycles'] = [c]
            before = copy.deepcopy(c)
            with patch('sidebar_modules.atomic_json') as write:
                h.observe(self.q(12,900), {'totalTokens':999},True,True)
                write.assert_not_called()
            self.assertEqual(h.view(), before)
            self.assertEqual(reconcile_cycle(before)['attributionMethod'], c['attributionMethod'])

    def test_flat_balance_expires_old_work_even_when_a_fresh_request_arrives(self):
        rows = [self.s(i,300*i) for i in range(5)]+[self.s(4,t) for t in (1500,3000,3600)]
        events = [(t,100,'__main__') for t in (240,540,840,1140,3650)]+[(1400,6000,'__main__')]
        c = estimate(self.q(66,3900), '__main__', {'__main__':rows}, self.requests(events))
        self.assertEqual((c['localUsed'],c['otherUsed']), (5,61))
        self.closed(c)

    def test_flat_balance_excludes_prior_days_and_missing_prefix_from_new_debit(self):
        rows = [self.s(),self.s(35,600),self.s(35,432000)]
        c = estimate(self.q(97,432060),'main',{'main':rows},self.requests([(500,3500,'main')]))
        self.assertEqual((c['localUsed'],c['otherUsed']), (35,62))
        self.assertEqual(set(c['otherDays']), {'2026-11-06'})
        self.assertEqual(set(c['localDays']), {'2026-11-01'})
        self.closed(c)
        logs = self.requests([(86415,6200,'main')],complete=False)
        lo, hi = self.start+86400, self.start+86460
        logs.update(start=lo,end=hi,coverageRanges=[[lo,hi]],requestCoverageRanges=[[lo,hi]])
        c = estimate(self.q(62,86460),'main',{'main':[self.s(),self.s(0,86400)]},logs)
        self.assertEqual((c['localUsed'],c['otherUsed']), (62,0))
        self.closed(c)

    def test_late_account_and_weekly_conflicts_override_the_first_archived_bucket(self):
        key = bytes.fromhex('b'*32)
        ident = 'a'*64
        config = {'codexAccounts':[{'id':'pool-b','isMain':False}]}
        window = {'family':'account','window':'weekly','usedPercent':0,'resetAtMs':self.reset}
        owners = {k:{'identity':v,'samples':[{'observedAt':self.start+86400,'windows':[window]}]}
                  for k,v in [('__main__',ident),('pool-b','pool-identity')]}
        cache = {'mainPolicyQuota':{'identityKey':ident},'history':{'accounts':owners}}
        coverage = {'requestId':'start','provider':'openai','usage':{'totalTokens':0},
                    'timestamp':(self.start+86400)*1000}
        row = {'provider':'openai','admissionKind':'loopback','status':200,'usageStatus':'reported',
               'inboundProtocol':'responses','protocolTrace':{'mode':'native'},
               'routeDecision':{'routeKind':'native','selected':{'provider':'openai'}},
               'conversationId':key.hex(),'usage':{'totalTokens':6200},
               'requestId':'same','timestamp':(self.start+86415)*1000}
        q = self.q(62,86460)
        def reject(*args, rejected):
            rejected.add(key)
            return {}
        for case in ('pool','rotated','rotated-warm','conflict','stale'):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as d, \
                    patch('quota_native_evidence.collect_native_samples',return_value=[]), \
                    patch('quota_native_evidence.collect_native_links') as links:
                root = Path(d)
                (root/'config.json').write_text(json.dumps(config))
                (root/'codex-quota-cache.json').write_text(json.dumps(cache))
                log = root/'usage.jsonl'
                log.write_text(json.dumps(coverage)+'\n'+json.dumps(row)+'\n')
                links.return_value = {key:[self.s(0,86410,'native-response')]}
                self.assertEqual(prepare(q,root,root)['localUsed'],62)
                pool = {**q,'quotaAccount':'secondary','quotaAccountKey':account_key('secondary','pool-b')}
                if case == 'rotated-warm':
                    self.assertEqual(prepare(pool,root,root)['localUsed'],0)
                if case in ('pool','rotated','rotated-warm'):
                    if case.startswith('rotated'):
                        log.rename(root/'old.jsonl')
                        log.write_text(json.dumps({**coverage,'timestamp':(self.start+86440)*1000})+'\n')
                    with log.open('a') as stream:
                        stream.write(json.dumps({**row,'actualAccountId':'pool-b'})+'\n')
                        stream.write(json.dumps({**row,'actualAccountId':'pool-b','requestId':'next',
                                                 'timestamp':(self.start+86500)*1000,'usage':{'totalTokens':100}})+'\n')
                elif case == 'conflict':
                    links.side_effect = reject
                else:
                    links.return_value = {key:[self.s(0,60,'native-response')]}
                c = prepare(q,root,root)
                self.assertEqual((c['localUsed'],c['otherUsed'],c['nativeLinkedRequests']), (0,62,0))
                self.closed(c)
                links.side_effect = None
                links.return_value = {}
                self.assertEqual(prepare(q,root,root)['localUsed'],0)
                if case in ('pool','rotated','rotated-warm'):
                    owners['pool-b']['samples'].append({'observedAt':self.start+86460,
                                                        'windows':[{**window,'usedPercent':62}]})
                    (root/'codex-quota-cache.json').write_text(json.dumps(cache))
                    pool.update(remaining=37,updatedAt=self.start+86520)
                    self.assertEqual(prepare(pool,root,root)['localUsed'],63)
                    self.assertEqual(prepare(pool,root,root)['localUsed'],63)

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

    def test_unreported_usage_does_not_erase_measured_pool_requests(self):
        from quota_evidence import collect_requests
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'usage.jsonl'
            rows=[{'requestId':'start','timestamp':self.start*1000,'provider':'openai',
                   'usage':{'totalTokens':0}},
                  {'requestId':'measured','timestamp':(self.start+240)*1000,
                   'provider':'openai-p123abc','usage':{'totalTokens':100}},
                  {'requestId':'unreported','timestamp':(self.start+290)*1000,
                   'provider':'openai-p123abc','status':200,'usageStatus':'unreported'}]
            path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
            evidence=collect_requests(Path(d),self.start,self.start+600,{'pool-a','pool-b'},
                                      account_labels={'p123abc':'pool-a'})
            # The quota settles after a flat observation. Known local work is
            # carried once, although missing tokens prevent rate calibration.
            cycle=estimate(self.q(2,600),'pool-a',{'pool-a':[self.s(),self.s(0,300)]},evidence)
            self.assertEqual((cycle['localUsed'],cycle['otherUsed']),(2,0))
            self.assertEqual(cycle['workloadRate'],0);self.assertEqual(cycle['calibrationIntervals'],0)
            self.assertFalse(cycle['requestLogCovered']);self.closed(cycle)
            other=estimate(self.q(2,600),'pool-b',{'pool-b':[self.s(),self.s(0,300)]},evidence)
            self.assertEqual(other['localUsed'],0);self.closed(other)
            again=estimate(self.q(3,600),'pool-a',{'pool-a':[self.s(),self.s(2,300)]},evidence)
            self.assertEqual((again['localUsed'],again['otherUsed']),(2,1));self.closed(again)

    def test_request_presence_cannot_bridge_corruption_or_long_gap(self):
        data=self.requests([(240,100,'pool-a')],False)
        data.update(coverageRanges=[],requestCoverageRanges=[[self.start,self.start+250],
                                                              [self.start+400,self.start+600]])
        cycle=estimate(self.q(2,600),'pool-a',{'pool-a':[self.s()]},data)
        self.assertEqual(cycle['localUsed'],0)
        data['requestCoverageRanges']=[[self.start,self.start+3600]]
        cycle=estimate(self.q(80,3600),'pool-a',{'pool-a':[self.s()]},data)
        self.assertEqual(cycle['localUsed'],0);self.assertEqual(cycle['workloadRate'],0)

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
