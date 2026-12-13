"""Native quota fixtures only; never open the user's Codex database."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import quota_native_evidence as evidence


class NativeEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.now = 1793589000
        self.reset = self.now + 86400
        self.at = self.now - 60
        self.identity = hashlib.sha256(b'opencodex-main-quota-v1\0fixture-account').hexdigest()
        evidence._FILE_CACHE.clear()
        evidence._PATH_CACHE.clear()
        evidence._LINK_CACHE.clear()
        clock = patch.object(evidence.time, 'time', return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def event(self, at=None, used=40, reset=None, minutes=10080, limit_id='codex'):
        stamp = self.at if at is None else at
        return {'timestamp': dt.datetime.fromtimestamp(stamp, dt.timezone.utc).isoformat(),
                'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {
                    'limit_id': limit_id, 'secondary': {'window_minutes': minutes,
                    'used_percent': used, 'resets_at': self.reset if reset is None else reset}}}}

    def write(self, rows=None, creator='fixture-account', name='rollout.jsonl', session=None):
        path = self.home/name
        meta = {'type': 'session_meta', 'payload': {'creator_account_id': creator}}
        if session is not None:
            meta['payload']['id'] = session
        path.write_bytes(b''.join(json.dumps(row).encode()+b'\n'
                                 for row in [meta, *(rows if rows is not None else [self.event()])]))
        return path

    def collect(self, paths, **overrides):
        args = dict(identity_key=self.identity, reset=self.reset,
                    since=self.now-3600, until=self.now)
        args.update(overrides)
        return evidence.collect_native_samples(self.home, paths=paths, **args)

    def local_event(self, tokens=23, **kwargs):
        row = self.event(**kwargs)
        row['payload']['info'] = {'last_token_usage': {'total_tokens': tokens}}
        return row

    @staticmethod
    def digest(session):
        return hashlib.sha256(session.encode()).digest()[:16]

    def index(self, rows):
        with sqlite3.connect(self.home/'state_5.sqlite') as db:
            db.execute('CREATE TABLE IF NOT EXISTS threads (id TEXT, rollout_path TEXT, '
                       'creator_account_id TEXT, updated_at INTEGER)')
            db.execute('DELETE FROM threads')
            db.executemany('INSERT INTO threads VALUES (?, ?, ?, ?)', rows)
        db.close()

    def links(self, *sessions, **overrides):
        args = dict(identity_key=self.identity, reset=self.reset, since=self.now-3600,
                    until=self.now, candidates={self.digest(s) for s in sessions})
        args.update(overrides)
        return evidence.collect_native_links(self.home, **args)

    def test_identity_and_anonymous_output(self):
        path = self.write()
        result = self.collect(lambda home: [home/path.name])
        self.assertEqual(result, [{'at': self.at, 'remaining': 60, 'reset': self.reset,
                                   'source': 'native-response'}])
        self.assertNotIn('fixture-account', repr(evidence._FILE_CACHE))
        self.assertNotIn('fixture-account', repr(result))

    def test_identity_mismatch_missing_and_invalid_header(self):
        for creator in ('other-account', '', None, 42):
            with self.subTest(creator=creator):
                self.assertEqual(self.collect([self.write(creator=creator)]), [])
        for raw in (b'[]\n', b'invalid\n', b'{"type":"event_msg"}\n', b'{}'):
            path = self.home/'bad.jsonl'
            path.write_bytes(raw)
            self.assertEqual(self.collect([path]), [])

    def test_reset_jitter_keeps_raw_reset_and_rejects_mismatch(self):
        rows = [self.event(reset=self.reset+offset) for offset in (-121, -120, 0, 120, 121)]
        result = self.collect([self.write(rows)])
        self.assertEqual([r['reset'] for r in result], [self.reset-120, self.reset, self.reset+120])

    def test_week_duration_and_known_limit_ids(self):
        for minutes in (300, 10079, None, True, '10080'):
            self.assertEqual(self.collect([self.write([self.event(minutes=minutes)])]), [])
        for limit_id in ('spark', 'other', '', 123):
            self.assertEqual(self.collect([self.write([self.event(limit_id=limit_id)])]), [])
        row = self.event()
        limits = row['payload']['rate_limits']
        limits['primary'] = limits.pop('secondary')
        self.assertEqual(len(self.collect([self.write([row])])), 1)
        for limit_id in (None, 'codex'):
            self.assertEqual(len(self.collect([self.write([self.event(limit_id=limit_id)])])), 1)
        row = self.event()
        del row['payload']['rate_limits']['limit_id']
        self.assertEqual(len(self.collect([self.write([row])])), 1)

    def test_real_primary_weekly_shape_preserves_all_guards(self):
        def primary(**kwargs):
            row = self.event(**kwargs)
            limits = row['payload']['rate_limits']
            limits['primary'] = limits['secondary']
            limits['secondary'] = None
            return row
        rows = [primary(at=self.at+i, used=used, reset=self.reset+(i % 2))
                for i, used in enumerate((38, 39, 40))]
        result = self.collect([self.write(rows)])
        self.assertEqual([r['remaining'] for r in result], [62, 61, 60])
        self.assertEqual(self.collect([self.write(rows, creator='other-account')]), [])
        for kwargs in ({'reset': self.reset+121}, {'minutes': 300},
                       {'limit_id': 'spark'}, {'used': float('nan')},
                       {'at': self.now+1}, {'at': self.now-3601}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.collect([self.write([primary(**kwargs)])]), [])

    def test_weekly_slot_swap_duplicate_and_conflicting_windows(self):
        row = self.event()
        limits = row['payload']['rate_limits']
        limits['primary'] = {'window_minutes': 300, 'used_percent': 99,
                             'resets_at': self.now+300}
        self.assertEqual(self.collect([self.write([row])])[0]['remaining'], 60)
        limits['primary'], limits['secondary'] = limits['secondary'], limits['primary']
        self.assertEqual(self.collect([self.write([row])])[0]['remaining'], 60)
        limits['secondary'] = dict(limits['primary'])
        self.assertEqual(len(self.collect([self.write([row])])), 1)
        limits['secondary']['used_percent'] = 41
        self.assertEqual(self.collect([self.write([row])]), [])

    def test_range_future_expired_and_timestamp(self):
        rows = [self.event(at=at) for at in (self.now-3601, self.now-3600, self.now, self.now+1)]
        result = self.collect([self.write(rows)], until=self.now+100)
        self.assertEqual([r['at'] for r in result], [self.now-3600, self.now])
        self.assertEqual(self.collect([self.write([self.event(reset=self.at)])], reset=self.at), [])
        old = self.reset-evidence.WEEK_SECONDS-1
        self.assertEqual(self.collect([self.write([self.event(at=old)])], since=old-1), [])
        for stamp in ('invalid', '2026-11-02T01:00:00', None, self.at):
            row = self.event()
            row['timestamp'] = stamp
            self.assertEqual(self.collect([self.write([row])]), [])

    def test_finite_values_invalid_json_and_partial_line(self):
        for used in (-1, 101, float('nan'), float('inf'), True, None, '40'):
            self.assertEqual(self.collect([self.write([self.event(used=used)])]), [])
        for reset in (float('nan'), float('inf'), True, '123'):
            self.assertEqual(self.collect([self.write([self.event(reset=reset)])]), [])
        path = self.write([self.event(used=0), self.event(used=100)])
        with path.open('ab') as stream:
            stream.write(b'invalid\n'+json.dumps(self.event(used=20)).encode())
        self.assertEqual(sorted(r['remaining'] for r in self.collect([path])), [0, 100])
        for kwargs in ({'reset': float('nan')}, {'since': float('inf')},
                       {'until': False}, {'identity_key': 'invalid'}, {'since': self.now+1}):
            self.assertEqual(self.collect([path], **kwargs), [])

    def test_fastpath_refilters_and_returns_independent_results(self):
        path = self.write()
        first = self.collect([path])
        first[0]['remaining'] = 999
        with patch.object(Path, 'open', side_effect=AssertionError('cache should not read')):
            self.assertEqual(self.collect([path])[0]['remaining'], 60)
            self.assertEqual(self.collect([path], since=self.now), [])
            self.assertEqual(self.collect([path], reset=self.reset+121), [])
            self.assertEqual(self.collect([path], identity_key='a'*64), [])

    def test_bounded_head_recovers_missing_calibration_endpoint(self):
        from quota_attribution import estimate
        path=self.write([self.event(at=self.now-600,used=20)])
        with path.open('ab') as stream:
            stream.write(b'{"type":"padding"}\n'*40000)
            stream.write(json.dumps(self.event(at=self.now,used=30)).encode()+b'\n')
        before=path.read_bytes()
        samples=self.collect([path])
        self.assertEqual([r['remaining'] for r in samples],[80,70])
        q={'updatedAt':self.now,'resetsAt':self.reset,'remaining':70}
        requests={'complete':True,'start':self.reset-evidence.WEEK_SECONDS,'end':self.now,
                  'requests':[{'at':self.now-300,'weight':100,'account':'__main__'},
                              {'at':self.now-1000,'weight':150,'account':'__main__'}]}
        c=estimate(q,'__main__',{'__main__':samples},requests)
        self.assertEqual((c['localUsed'],c['otherUsed']),(25,5))
        self.assertEqual(c['calibrationIntervals'],1)
        self.assertEqual(path.read_bytes(),before)

    def test_head_tail_join_and_total_budget_do_not_duplicate_or_cache_partial_reads(self):
        path=self.write([self.event(at=self.at+i,used=i) for i in range(20)])
        with patch.object(evidence,'HEAD_BYTES',333),patch.object(evidence,'TAIL_BYTES',10000):
            self.assertEqual(len(self.collect([path])),20)
        evidence._FILE_CACHE.clear()
        reads=[]
        with patch.object(evidence,'TOTAL_BYTES',600),self.track_reads(reads):
            partial=self.collect([path])
        self.assertLessEqual(sum(reads),600)
        self.assertLess(len(partial),20)
        self.assertNotIn(str(path),evidence._FILE_CACHE)
        self.assertEqual(len(self.collect([path])),20)
        evidence._FILE_CACHE.clear()
        with patch.object(evidence,'HEAD_BYTES',333),patch.object(evidence,'TOTAL_BYTES',1000):
            partial=self.collect([path])
        self.assertEqual(partial[-1]['at'],self.at+19)
        self.assertNotIn(str(path),evidence._FILE_CACHE)
        self.assertEqual(len(self.collect([path])),20)

    @staticmethod
    def track_reads(reads):
        real_open = Path.open
        class Reader:
            def __init__(self, stream):
                self.stream = stream
            def __enter__(self):
                return self
            def __exit__(self, *args):
                self.stream.close()
            def __getattr__(self, name):
                return getattr(self.stream, name)
            def read(self, n):
                raw = self.stream.read(n)
                reads.append(len(raw))
                return raw
            def readline(self, n):
                raw = self.stream.readline(n)
                reads.append(len(raw))
                return raw
        def opened(path, *args, **kwargs):
            return Reader(real_open(path, *args, **kwargs))
        return patch.object(Path, 'open', opened)

    def test_rotation_append_and_identity_cache(self):
        path = self.write()
        self.collect([path])
        with path.open('ab') as stream:
            stream.write(json.dumps(self.event(at=self.at+1, used=41)).encode()+b'\n')
        self.assertEqual(len(self.collect([path])), 2)
        replacement = self.write([self.event(used=42)], name='replacement.jsonl')
        replacement.replace(path)
        self.assertEqual(self.collect([path])[0]['remaining'], 58)
        other = self.write(creator='other-account', name='other.jsonl')
        self.assertEqual(self.collect([other]), [])
        other_key = hashlib.sha256(b'opencodex-main-quota-v1\0other-account').hexdigest()
        self.assertEqual(len(self.collect([other], identity_key=other_key)), 1)

    def test_budget_files_deadline_and_large_head(self):
        paths = [self.write([self.event(at=self.at+i)], name=f'{i}.jsonl') for i in range(17)]
        self.assertEqual(len(self.collect(paths)), 16)
        evidence._FILE_CACHE.clear()
        with patch.object(evidence, 'TOTAL_BYTES', 1):
            self.assertEqual(self.collect(paths), [])
        with patch.object(evidence, 'TIME_BUDGET', 0):
            self.assertEqual(self.collect(paths), [])
        huge = self.home/'huge.jsonl'
        huge.write_bytes(b' ' * evidence.HEAD_BYTES + b'\n' + json.dumps(self.event()).encode()+b'\n')
        self.assertEqual(self.collect([huge]), [])

    def test_sqlite_schema_readonly_order_limit_and_fastpath(self):
        paths = [self.write([self.event(at=self.at+i)], name=f'{i}.jsonl') for i in range(17)]
        database = self.home/'state_5.sqlite'
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE threads (rollout_path TEXT, updated_at INTEGER)')
            db.executemany('INSERT INTO threads VALUES (?, ?)', [(str(p), i) for i, p in enumerate(paths)])
        db.close()
        before = database.read_bytes()
        real_connect = sqlite3.connect
        calls = []
        def connect(database_uri, **kwargs):
            calls.append(database_uri)
            return real_connect(database_uri, **kwargs)
        with patch.object(evidence.sqlite3, 'connect', side_effect=connect):
            result = self.collect(None)
        self.assertEqual(len(result), 16)
        self.assertEqual(result[0]['at'], self.at+1)
        self.assertTrue(all('?mode=ro' in call for call in calls))
        self.assertEqual(before, database.read_bytes())
        with patch.object(evidence.sqlite3, 'connect', side_effect=AssertionError('index cache')):
            self.assertEqual(self.collect(None), result)

    def test_missing_database_schema_and_duplicate_paths(self):
        self.assertEqual(self.collect(None), [])
        self.assertFalse((self.home/'state_5.sqlite').exists())
        with sqlite3.connect(self.home/'state_5.sqlite') as db:
            db.execute('CREATE TABLE threads (rollout_path TEXT)')
        db.close()
        self.assertEqual(self.collect(None), [])
        path = self.write([self.event(), self.event()])
        self.assertEqual(len(self.collect([path, path])), 1)

    def test_links_match_anonymous_weekly_observations_and_refilter_cache(self):
        session = 'fixture-session-private'
        first = self.local_event(at=self.now-3600, reset=self.reset-120)
        limits = first['payload']['rate_limits']
        limits['primary'] = limits.pop('secondary')
        last = self.local_event(at=self.now, reset=self.reset+120, used=42)
        rows = [last, first, last, self.local_event(at=self.now+1, reset=self.reset+500),
                self.local_event(at=self.now-3601, reset=self.reset-500),
                {'type': 'response_item', 'payload': 'private-message-text'}]
        path = self.write(rows, session=session, name=session+'.jsonl')
        self.index([(session, path.name, 'fixture-account', self.now)])
        expected = [{'at': self.now-3600, 'remaining': 60, 'reset': self.reset-120,
                     'source': 'native-response'},
                    {'at': self.now, 'remaining': 58, 'reset': self.reset+120,
                     'source': 'native-response'}]
        key = self.digest(session)
        result = self.links(session, until=self.now+100)
        self.assertEqual(result, {key: expected})
        for secret in (session, 'fixture-account', 'private-message-text', str(self.home)):
            self.assertNotIn(secret, repr((result, evidence._LINK_CACHE)))
        self.assertFalse(evidence._FILE_CACHE or evidence._PATH_CACHE)
        result[key][0]['remaining'] = -1
        with patch.object(Path, 'open', side_effect=AssertionError('unchanged file')):
            self.assertEqual(self.links(session), {key: expected})
            self.assertEqual(self.links(session, until=self.at), {key: expected[:1]})
            self.assertEqual(self.links(session, since=self.at), {key: expected[1:]})
            self.assertEqual(self.links(session, reset=self.reset+1), {})
        self.index([(session, path.name, 'other-account', self.now)])
        self.assertEqual(self.links(session), {})

    def test_links_require_candidate_and_both_identities_before_tail(self):
        entries = []
        for session, meta_id, creator, db_creator in (
                ('wrong-db', 'wrong-db', 'fixture-account', 'other-account'),
                ('not-requested', 'not-requested', 'fixture-account', None),
                ('wrong-id', 'different-session', 'fixture-account', 'fixture-account'),
                ('no-id', None, 'fixture-account', ''),
                ('wrong-creator', 'wrong-creator', 'other-account', 'fixture-account'),
                ('no-creator', 'no-creator', None, None),
                ('other', 'other', 'other-account', None)):
            path = self.write([self.local_event()], creator, session+'.jsonl', meta_id)
            entries.append((session, str(path), db_creator, self.now))
        self.index(entries)
        reads = []
        sessions = [s for s, *_ in entries if s != 'not-requested']
        with self.track_reads(reads):
            self.assertEqual(self.links(*sessions), {})
        self.assertEqual(len(reads), 5)  # DB mismatch and noncandidate never opened.
        rejected = set()
        with patch.object(Path, 'open', side_effect=AssertionError('cached headers')):
            self.assertEqual(self.links(*sessions, rejected=rejected), {})
        self.assertEqual(rejected, {self.digest(s) for s in
                                    ('wrong-db', 'wrong-id', 'wrong-creator', 'other')})
        other = hashlib.sha256(b'opencodex-main-quota-v1\0other-account').hexdigest()
        self.assertIn(self.digest('other'), self.links('other', identity_key=other))
        self.assertEqual(self.links('other'), {})

    def test_links_require_positive_last_usage_and_valid_native_week(self):
        rows = [self.event(), self.local_event(minutes=300), self.local_event(limit_id='spark'),
                self.local_event(used=101), self.local_event(reset=self.at)]
        rows += [self.local_event(tokens=n) for n in
                 (0, -1, None, True, '1', float('nan'), float('inf'))]
        for info in (None, [], {'total_token_usage': {'total_tokens': 5}},
                     {'last_token_usage': 5}, {'last_token_usage': {}}):
            row = self.local_event()
            row['payload']['info'] = info
            rows.append(row)
        ambiguous = self.local_event()
        limits = ambiguous['payload']['rate_limits']
        limits['primary'] = dict(limits['secondary'], resets_at=self.reset+1)
        rows.extend([ambiguous, dict(self.local_event(), type='response_item'),
                     {'type': 'event_msg', 'payload': {'type': 'user_message',
                      'message': json.dumps(self.local_event())}}])
        path = self.write(rows, session='missing')
        self.index([('missing', str(path), '', self.now)])
        rejected = set()
        self.assertEqual(self.links('missing', rejected=rejected), {})
        self.assertFalse(rejected)
        self.assertTrue(self.collect([path]))  # Global observations still allow missing usage.

    def test_links_recent_limit_never_hides_conflicting_week_or_append(self):
        rows = [self.local_event(at=self.at+i) for i in reversed(range(12))]
        conflict = self.local_event(at=self.at-1, reset=self.reset+121)
        path = self.write([conflict, *rows, *rows], session='mixed')
        self.index([('mixed', str(path), None, self.now)])
        key = self.digest('mixed')
        kept = self.links('mixed', since=self.at)
        self.assertEqual([r['at'] for r in kept[key]], list(range(self.at+6, self.at+12)))
        rejected = set()
        with patch.object(Path, 'open', side_effect=AssertionError('cached tail')):
            self.assertEqual(self.links('mixed', rejected=rejected), {})
            self.assertEqual(rejected, {key})
            self.assertEqual(self.links('mixed', since=self.at, rejected=rejected), {})
            self.assertEqual(self.links('mixed', since=self.at, rejected=set()), kept)
        with path.open('ab') as stream:
            stream.write(json.dumps(self.local_event(at=self.now, reset=self.reset-121)).encode()+b'\n')
        self.assertEqual(self.links('mixed', since=self.at), {})
        self.assertEqual(self.links('mixed', since=self.at, until=self.now-1), kept)

    def test_links_rejection_overrides_positive_rows_in_either_order(self):
        entries = []
        for session in ('ok', 'db', 'meta', 'week'):
            path = self.write([self.local_event()], session=session, name=session+'.jsonl')
            entries.append((session, str(path), None, self.now))
        wrong = self.write([], session='different', name='different.jsonl')
        week = self.write([self.event(reset=self.reset+121)], session='week', name='extra.jsonl')
        for offset in (-1, 1):
            with self.subTest(offset=offset):
                self.index(entries + [('db', None, 'other-account', self.now+offset),
                                      ('meta', str(wrong), None, self.now+offset),
                                      ('week', str(week), None, self.now+offset),
                                      ('unrequested', None, 'other-account', self.now)])
                rejected = {self.digest('previous')}
                result = self.links('ok', 'db', 'meta', 'week', rejected=rejected)
                self.assertEqual(set(result), {self.digest('ok')})
                self.assertEqual(rejected, {self.digest(s) for s in ('previous', 'db', 'meta', 'week')})
                self.assertEqual(self.links('ok', 'db', 'meta', 'week'), result)

    def test_links_no_rejection_for_unavailable_or_incomplete_evidence(self):
        rejected = set()
        def unknown():
            self.assertEqual(self.links('pending', rejected=rejected), {})
            self.assertFalse(rejected)
        unknown()  # Missing index.
        self.index([('pending', 'rollout.jsonl', None, self.now)])
        unknown()  # Missing file.
        path = self.write([], session='pending')
        unknown()
        with path.open('ab') as stream:
            stream.write(json.dumps(self.local_event(reset=self.reset+121)).encode())
        unknown()  # Incomplete conflicting event.
        for raw in (b'{"type":"session_meta","payload":{"id":"other"}}',
                    b'{"type":"event_msg","payload":{"id":"other"}}\n',
                    b'{"type":"session_meta","payload":{"id":42,"creator_account_id":" "}}\n'):
            path.write_bytes(raw)
            unknown()
        self.write([self.local_event(reset=self.reset+121)], session='pending')
        with patch.object(evidence, 'LINK_TOTAL_BYTES', path.stat().st_size-1):
            unknown()
        with patch.object(Path, 'open', side_effect=PermissionError):
            unknown()
        with patch.object(sqlite3, 'connect', side_effect=sqlite3.OperationalError):
            unknown()
        self.assertEqual(self.links('pending', rejected=rejected), {})
        self.assertEqual(rejected, {self.digest('pending')})

    def test_links_shared_path_checks_every_digest_with_one_read(self):
        path = self.write([self.local_event()], session='real')
        self.index([('alias', str(path), None, self.now), ('real', str(path), None, self.at)])
        reads = []
        with self.track_reads(reads):
            for _ in range(2):
                rejected = set()
                result = self.links('alias', 'real', rejected=rejected)
                self.assertEqual(set(result), {self.digest('real')})
                self.assertEqual(rejected, {self.digest('alias')})
        self.assertEqual(len(reads), 2)  # One header and one tail, then a cache hit.

    def test_links_large_files_keep_sparse_tail_within_byte_budget(self):
        entries = []
        for i in range(40):
            session = f'large-{i}'
            path = self.write([self.local_event(reset=self.reset+500)],
                              session=session, name=session+'.jsonl')
            with path.open('ab') as stream:
                stream.write(b'x' * (200 * 1024) + b'\n')
                stream.write(json.dumps(self.local_event(at=self.at-1)).encode()+b'\n')
                stream.write(b'{"type":"response_item","text":"' + b'x'*(155*1024) + b'"}\n')
                stream.write(json.dumps(self.local_event()).encode()+b'\n')
            entries.append((session, str(path), None, self.now-i))
        self.index(entries)
        sessions = [s for s, *_ in entries]
        reads = []
        with self.track_reads(reads):
            result = self.links(*sessions[:19])
        self.assertEqual(set(result), {self.digest(s) for s in sessions[:19]})
        self.assertTrue(all(len(rows) == 2 for rows in result.values()))
        self.assertLessEqual(max(reads), 192*1024)
        self.assertLessEqual(sum(reads), 6*1024*1024)
        evidence._LINK_CACHE.clear()
        reads.clear()
        with self.track_reads(reads):
            result = self.links(*sessions)
        self.assertTrue(19 <= len(result) < len(entries))
        self.assertLessEqual(sum(reads), 6*1024*1024)
        self.assertEqual(len(evidence._LINK_CACHE), len(result))

    def test_links_complete_lines_only_and_no_partial_budget_cache(self):
        path = self.write([], session='partial')
        self.index([('partial', str(path), None, self.now)])
        line = json.dumps(self.local_event()).encode()
        with path.open('ab') as stream:
            stream.write(b'not-json:' + line + b'\n' + line)
        with patch.object(evidence, 'LINK_TAIL_BYTES', 2*len(line)+1):
            self.assertEqual(self.links('partial'), {})
        with path.open('ab') as stream:
            stream.write(b'\n')
        with patch.object(evidence, 'LINK_TOTAL_BYTES', path.stat().st_size-1):
            self.assertEqual(self.links('partial'), {})
        self.assertEqual(len(self.links('partial')[self.digest('partial')]), 1)

    def test_links_discard_interrupted_or_changed_tail_before_caching(self):
        path = self.write([self.local_event(), self.local_event(at=self.now)], session='busy')
        self.index([('busy', str(path), '', self.now)])
        original = evidence._sample
        rejected = set()
        def expire(line, **kwargs):
            clock.return_value = evidence.TIME_BUDGET
            return original(line, **kwargs)
        with patch.object(evidence.time, 'monotonic', return_value=0) as clock, \
                patch.object(evidence, '_sample', side_effect=expire):
            self.assertEqual(self.links('busy', rejected=rejected), {})
        self.assertFalse(rejected)
        self.assertFalse(evidence._LINK_CACHE)

        def change(line, **kwargs):
            with path.open('ab') as stream:
                stream.write(json.dumps(self.event(reset=self.reset+300)).encode()+b'\n')
            return original(line, **kwargs)
        with patch.object(evidence, '_sample', side_effect=change):
            self.assertEqual(self.links('busy', rejected=rejected), {})
        self.assertFalse(rejected)
        self.assertFalse(evidence._LINK_CACHE)
        self.assertEqual(self.links('busy'), {})  # A weekly conflict can veto without usage.
        self.assertEqual(len(self.links('busy', since=self.now)[self.digest('busy')]), 1)

    def test_links_read_current_wal_owner_without_changing_index(self):
        path = self.write([self.local_event()], session='active')
        db = sqlite3.connect(self.home/'state_5.sqlite')
        self.addCleanup(db.close)
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, creator_account_id TEXT, '
                   'updated_at INTEGER, unrelated TEXT)')
        db.execute('INSERT INTO threads VALUES (?, ?, ?, ?, ?)',
                   ('active', str(path), None, self.now, 'x'*65536))
        db.commit()
        self.assertIn(self.digest('active'), self.links('active'))
        db.execute("UPDATE threads SET creator_account_id='other-account'")
        db.commit()
        self.assertEqual(self.links('active'), {})

    def test_links_index_limit_order_file_cap_readonly_and_cache_bound(self):
        entries = []
        for i in range(50):
            session = f'session-{i}'
            path = self.write([self.local_event()], name=session+'.jsonl', session=session)
            entries.append((session, str(path), 'fixture-account', self.now-100+i))
        self.index(entries + [(f'unrelated-{i}', 'unused.jsonl', None, self.now)
                              for i in range(512)])
        sessions = [s for s, *_ in entries]
        with patch.object(Path, 'open', side_effect=AssertionError('outside latest 512')):
            self.assertEqual(self.links(*sessions), {})
        self.index(entries + [entries[-1]])
        database = self.home/'state_5.sqlite'
        before = database.read_bytes()
        reads = []
        with self.track_reads(reads), patch.object(sqlite3, 'connect', wraps=sqlite3.connect) as connect:
            result = self.links(*sessions)
        self.assertIn('?mode=ro', connect.call_args.args[0])
        self.assertEqual(database.read_bytes(), before)
        self.assertEqual(set(result), {self.digest(s) for s in sessions[-48:]})
        self.assertEqual(len(reads), 2*48)
        self.assertEqual(len(self.links(*sessions[:2])), 2)
        self.assertLessEqual(len(evidence._LINK_CACHE), 48)

    def test_links_fail_closed_on_invalid_queries_index_and_files(self):
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('invalid query')):
            for args in ({'identity_key': 'z'*64}, {'reset': float('inf')}, {'since': self.now+1},
                         {'until': False}, {'candidates': []}, {'candidates': None},
                         {'candidates': [b'short', 'x'*16, b'x'*32]}):
                self.assertEqual(self.links('s', **args), {})
            with patch.object(evidence, 'TIME_BUDGET', 0):
                self.assertEqual(self.links('s'), {})
        database = self.home/'state_5.sqlite'
        self.assertEqual(self.links('s'), {})
        self.assertFalse(database.exists())
        with sqlite3.connect(database) as db:
            db.execute('CREATE TABLE threads (id TEXT, rollout_path TEXT, updated_at INTEGER)')
        db.close()
        self.assertEqual(self.links('s'), {})
        database.unlink()
        path = self.home/'s.jsonl'
        self.index([('s', path.name, None, self.now)])
        self.assertEqual(self.links('s'), {})
        for raw in (b'[]\n', b'bad\n', b'{}', b' ' * evidence.HEAD_BYTES + b'\n'):
            path.write_bytes(raw)
            self.assertEqual(self.links('s'), {})
        with patch.object(Path, 'open', side_effect=PermissionError):
            self.assertEqual(self.links('s'), {})


if __name__ == '__main__':
    unittest.main()
