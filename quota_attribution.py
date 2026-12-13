"""Account-scoped local work, settlement and two-source weekly estimates.

Only quota samples are authoritative. Workload calibration and historical
extrapolation remain estimates: neither a local request nor a matching reset
proves that other devices were idle. The unclaimed remainder stays in the
other-device estimate, never in a third displayed category.
"""
import bisect
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import median
import threading

from quota_accounting import (ACCOUNT_METHOD, number, date_at, _allocate, _units,
                              _date_weights, add_points, apply_credit)

METHOD = ACCOUNT_METHOD
SETTLEMENT = 900
_LOCK = threading.Lock()


def stamp(value):
    value = number(value, None)
    return value / 1000 if value is not None and value > 10**12 else value


def read_json(path, limit=2*1024*1024):
    try:
        with Path(path).open('rb') as f: raw = f.read(limit+1)
        return json.loads(raw) if len(raw) <= limit else {}
    except (OSError, ValueError, RecursionError): return {}


def account_key(role, ident):
    identity = 'role-only' if role == 'main' else ident
    return hashlib.sha256(('quota-account-v1\0'+role+'\0'+identity).encode()).hexdigest()


def sample(at, remaining, reset, source):
    at, reset = stamp(at), stamp(reset)
    remaining = number(remaining, None)
    if at is None or reset is None or remaining is None or remaining > 100: return None
    if not reset-604800-120 <= at < reset: return None
    return {'at':at, 'remaining':remaining, 'reset':reset, 'source':source}


def normalized(rows, reset, end):
    by_time = {}
    for row in rows:
        if not isinstance(row, dict): continue
        r = sample(row.get('at'),row.get('remaining'),row.get('reset'),row.get('source','cache'))
        if r and abs(r['reset']-reset)<=120 and reset-604800<=r['at']<=end:
            # Later sources (current quota cache) take precedence at equal times.
            by_time[r['at']] = r
    return sorted(by_time.values(),key=lambda r:r['at'])


class RequestIndex:
    """Selected-account completions only. Never interpolate between events."""
    def __init__(self, rows, selected, start=0, end=math.inf):
        self.rows = []
        for row in rows:
            if not isinstance(row, dict) or row.get('account') != selected or row.get('accountHint'):
                continue
            events = row.get('events') or [(row.get('at'), row.get('weight'))]
            for t, w in events:
                if number(t, None) is not None and start <= t <= end and number(w):
                    self.rows.append((t, w, 1, int(bool(row.get('nativeBound')))))
        self.index()

    def index(self):
        self.rows.sort()
        self.times = [r[0] for r in self.rows]
        self.count = sum(r[2] for r in self.rows)
        self.linked = sum(r[3] for r in self.rows)

    def work(self, start, end):
        """Half-open (start, end]. An event can pay for only one change."""
        days = {}
        latest = None
        count = 0
        left = bisect.bisect_right(self.times, start)
        right = bisect.bisect_right(self.times, end)
        for at, weight, size, _ in self.rows[left:right]:
            day = date_at(at)
            if day:
                days[day] = days.get(day, 0) + weight
                latest = at
                count += size
        return sum(days.values()), days, latest, count

    def compact(self, samples):
        # Archive anonymous work only. Split even a single five-minute bucket
        # at every balance observation so a restart cannot bridge an idle drop.
        boundaries = [sample['at'] for sample in samples]
        bins = {}
        for at, weight, count, linked in self.rows:
            key = (int(at // 300), bisect.bisect_left(boundaries, at))
            _, w, n, l = bins.get(key, (0, 0, 0, 0))
            bins[key] = [at, w+weight, n+count, l+linked]
        return list(bins.values())


def _ranges(items, begin, end):
    """Join adjacent known coverage only, preserving holes in the log."""
    result = []
    for lo, hi in sorted(items):
        lo, hi = max(begin, lo), min(end, hi)
        if lo > hi:
            continue
        if result and lo <= math.nextafter(result[-1][1], math.inf):
            result[-1][1] = max(result[-1][1], hi)
        else:
            result.append([lo, hi])
    return result


def _saved_work(saved, reset, end):
    work = saved.get('work')
    if (not saved.get('identity') or not isinstance(work, dict)
            or abs(number(work.get('reset'))-reset) > 120
            or not reset-604800 <= number(work.get('until')) <= end):
        return {}
    # A malformed local cache must never invent a request or coverage.
    for key, width, limit in (('bins', 4, 2400), ('coverageRanges', 2, 512),
                              ('requestCoverageRanges', 2, 512)):
        values = work.get(key)
        if not isinstance(values, list) or len(values) > limit:
            return {}
        for row in values:
            if (not isinstance(row, list) or len(row) != width
                    or any(number(x, None) is None for x in row)
                    or not work['reset']-604800 <= row[0] <= work['until']):
                return {}
            if width == 2 and not row[0] <= row[1] <= work['until']:
                return {}
            if width == 4 and (not 0 < row[1] <= 1e30 or type(row[2]) is not int
                               or type(row[3]) is not int or not 0 <= row[3] <= row[2]
                               or not 0 < row[2] <= 1000000):
                return {}
    return work


def _overlap_cut(data, selected, index, previous, begin, first):
    """Preserve only a partially read, consistent first aggregate on restart."""
    cut = max(begin, math.nextafter(first, -math.inf))
    if not data.get('boundedTail') or first <= begin or not index.rows:
        return cut
    # A byte-limited tail can start mid-bin. Dropping the whole old bin on
    # every restart loses its unscanned prefix. A rotated file or a correction
    # (different account, revoked session link, missing usage) takes priority.
    old = next((r for r in previous['bins'] if r[0] >= first), None)
    if not old or old[0]//300 != first//300:
        return cut
    stop, weight, count, linked = old
    if (not _coverage(previous, cut, stop) or not _coverage(data, first, stop)
            or any(r['account'] != selected for r in data['requests'] if first <= r['at'] <= stop)):
        return cut
    overlap = index.rows[bisect.bisect_left(index.times, first):bisect.bisect_right(index.times, stop)]
    if (overlap and overlap[-1][0] == stop and len(overlap) < count
            and sum(r[1] for r in overlap) < weight
            and 0 <= linked-sum(r[3] for r in overlap) <= count-len(overlap)):
        return stop
    return cut


def _weekly_index(data, selected, samples, saved, reset, end, previous):
    """Replace overlapping raw history, keep the already verified older prefix."""
    begin = reset-604800
    first = number(data.get('logStart'), None)
    complete = data.get('scanComplete') is True and first is not None and first <= end
    index = RequestIndex(data['requests'], selected, begin, end)
    cut = begin
    if previous:
        cut = previous['until']
        if complete and first <= cut:
            cut = _overlap_cut(data, selected, index, previous, begin, first)
    keys = ('coverageRanges', 'requestCoverageRanges')
    if previous and (cut > begin or not complete):
        # If the log is temporarily unreadable, use only prior evidence up to
        # its actual endpoint. An unfinished scan must not clear the archive.
        # A rotated log can begin with a newer entry followed by a late
        # correction. Its timestamp cannot prove continuous coverage, but
        # an explicit account does supersede a claim at that completion.
        corrected = set()
        if data.get('scanComplete') and first is not None:
            # If the receiving account has already been viewed, its archive
            # can also predate the correction. Add newly identified work to
            # an empty bin, without replaying a previously compressed group.
            occupied = {r[0]//300 for r in previous['bins'] if r[0] <= cut}
            for row in data['requests']:
                if (row['at'] < first and (row.get('account') or row.get('accountHint'))
                        and (row.get('account') != selected or row['at']//300 not in occupied)):
                    events = row.get('events') or [(row['at'], row['weight'])]
                    corrected.update(t for t, _ in events if t < first)
        index.rows = [r for r in index.rows if r[0] > cut or r[0] in corrected]
        index.rows.extend(tuple(r) for r in previous['bins']
                          if begin <= r[0] <= cut and r[0] not in corrected)
        index.index()
        for key in keys:
            prefix = _ranges(previous[key], begin, cut)
            suffix = _ranges(data.get(key, []), cut, end)
            data[key] = _ranges(prefix+suffix, begin, end)
        data['complete'] = _coverage(data, begin, end)
    old = saved.get('work')
    if (saved.get('identity') and complete and (not isinstance(old, dict)
            or number(old.get('until')) <= end or number(old.get('reset')) < reset-120)):
        saved['work'] = {'reset':reset, 'until':end, 'bins':index.compact(samples),
                         **{k:data[k][-512:] for k in keys}}
    return index


def _native_cutoffs(candidates, verified, proofs, identity, rejected):
    """A transient session/index miss cannot erase previously verified work.

    A proof is scoped by identity, credential generation and week. Only a new
    successful match can advance its cutoff to new gateway completions.
    Explicit billing hints are never candidates, even for a known session.
    """
    cutoffs = {}
    for key, last in candidates.items():
        digest = hashlib.sha256(identity.encode()+key).hexdigest()[:32]
        if key in rejected:
            proofs.pop(digest, None)
            continue
        if verified.get(key):
            # Allow completion/recording skew, not an entire day of later
            # unlabelled work based on a single stale session observation.
            latest = max(row['at'] for row in verified[key])
            proofs[digest] = min(last, latest+SETTLEMENT)
        if digest in proofs:
            cutoffs[key] = proofs[digest]
    return cutoffs


def observation_source(quota):
    return {'native identity-matched quota response':'native-response',
            'opencodex live account quota':'live-account'}.get(quota.get('quotaSource'),'cache')


def retain_samples(rows, limit=256):
    """Keep the entire weekly descent even if recent polls bounce repeatedly."""
    if len(rows) <= limit:
        return rows
    keep = {0, len(rows) - 1}
    low = rows[0]['remaining']
    drops = []
    for i, row in enumerate(rows[1:], 1):
        if row['remaining'] < low:
            drops.append(i)
            low = row['remaining']
    for i in drops + list(range(len(rows)-1, 0, -1)):
        if rows[i]['remaining'] != rows[i - 1]['remaining']:
            pair = {i, i - 1}
            if len(keep | pair) <= limit:
                keep.update(pair)
    for i in range(len(rows) - 2, 0, -1):
        if len(keep) >= limit:
            break
        keep.add(i)
    return [rows[i] for i in sorted(keep)]


def stable_observations(rows):
    """Ignore a burst of stale one-point readings only after reconfirmation."""
    result = []
    i = 0
    while i < len(rows):
        row = rows[i]
        j = i+1
        if (result and row['remaining'] < 100
                and row['remaining']-result[-1]['remaining'] == 1):
            while j < len(rows) and rows[j]['remaining'] == row['remaining']:
                j += 1
            if (j < len(rows) and rows[j]['remaining'] == result[-1]['remaining']
                    and rows[j]['at']-row['at'] <= 180):
                i = j
                continue
        result.extend(rows[i:j])
        i = j
    return result


def _coverage(data, start, end, activity=False):
    key = 'requestCoverageRanges' if activity and 'requestCoverageRanges' in data else 'coverageRanges'
    if key in data:
        return any(lo <= start and end <= hi for lo, hi in data[key])
    return (data.get('coverageComplete', data.get('complete')) is True
            and number(data.get('start'), end) <= start <= end <= number(data.get('end'), end))


def _settlements(rows, begin, requests, data):
    """Partition work once, at actual changes of balance, not on every poll."""
    first = rows[0]
    work, days, _, _ = requests.work(math.nextafter(begin, -math.inf), first['at'])
    intervals = [dict(start=begin, end=first['at'], delta=100-first['remaining'],
                      work=work, days=days, initial=True)]
    anchor = first['at']
    for a, b in zip(rows, rows[1:]):
        delta = a['remaining']-b['remaining']
        if not delta:
            # Expire pending work on each confirmed flat observation. A new
            # small request must not resurrect older, already expired work.
            anchor = max(anchor, math.nextafter(b['at']-SETTLEMENT, -math.inf))
            continue
        stop = b['at']
        # The last unchanged observation bounds the debit. Keep earlier work
        # only if the intervening log is continuous. Never spread the residual
        # over earlier days known to have had no debit.
        if anchor < a['at'] and not _coverage(data, anchor, stop, activity=True):
            anchor = a['at']
        work, days, last, count = requests.work(anchor, stop)
        if last is None or bisect.bisect_right(requests.times, anchor) == bisect.bisect_right(requests.times, a['at']):
            anchor = a['at']
        # Flat polls can precede delayed billing. Require a continuous recent
        # trail for direct matching; a distant isolated request is insufficient.
        covered = _coverage(data, anchor, stop, activity=True)
        recent = (last is not None and stop-last <= SETTLEMENT
                  and stop-a['at'] <= SETTLEMENT)
        direct = (delta > 0 and recent and covered
                  and 'legacy-window' not in (a['source'], b['source']))
        intervals.append(dict(start=a['at'], end=stop, delta=delta, work=work, days=days,
                              direct=direct, covered=covered, last=last, count=count,
                              calibrate=direct and _coverage(data, anchor, stop)))
        anchor = stop
    return intervals


def _reference(rates):
    """Independent work-to-point rates, with a robust upper bound for outliers."""
    typical = median(rates)
    spread = median(abs(rate-typical) for rate in rates)
    if spread <= typical/2:
        return typical, typical+3*spread
    return None


def _calibrate(intervals):
    matches = [i for i in intervals if i.get('calibrate')]
    # A missing usage report can prevent training. It must not exempt the
    # measured work in that interval from limits learned elsewhere.
    if len(matches) >= 3:
        for item in intervals:
            if not item.get('direct') or item['delta'] <= 1:
                continue
            others = [i['delta']/i['work'] for i in matches if i is not item]
            ref = _reference(others) if len(others) >= 3 else None
            if ref and item['delta'] > item['work']*ref[1]+1:
                item['limit'] = item['work']*ref[1]
    _settle_splits(intervals)
    # The rate must include all supported parts of a single charge. Otherwise
    # the sampling frequency changes the estimate for the earlier week.
    work = sum(i['work'] for i in matches)
    rate = sum(i['settled'] for i in matches)/work if work else 0
    reference = _reference([i['settled']/i['work'] for i in matches]) if len(matches) >= 3 else None
    return rate, reference, len(matches)


def _settle_splits(intervals):
    """Attribute delayed debits once, before learning the combined rate."""
    # When a response is charged in parts, use isolated settlements as controls.
    # Do not learn a second charge from the very interval we want to explain.
    controls = []
    for item, following in zip(intervals, intervals[1:]+[None]):
        if not item.get('calibrate'):
            continue
        if (following and following['delta'] > 0 and not following['work']
                and following['end']-item['last'] <= SETTLEMENT):
            continue
        controls.append(item.get('limit', item['delta'])/item['work'])
    split = _reference(controls) if len(controls) >= 3 else None
    carry = 0
    for item in intervals:
        if item.get('calibrate'):
            item['settled'] = item.get('limit', item['delta'])
            source = item
            carry = max(0, item['work']*split[0]-item['settled']) if split else 0
        elif (carry and item['delta'] > 0 and not item['work'] and item.get('covered')
              and item['end']-source['last'] <= SETTLEMENT):
            item['delayed'] = min(item['delta'], carry)
            item['days'] = source['days']
            source['settled'] += item['delayed']
            carry -= item['delayed']
        else:
            carry = 0


def _allocate_work(intervals, rate, reference):
    """Calibrate gaps separately from real idle periods and split billing."""
    for item in intervals:
        drop, work = item['delta'], item['work']
        if drop <= 0:
            continue
        local = item.get('delayed', min(drop, work*rate))
        if item.get('direct'):
            local = item.get('limit', drop)
        elif work and not item.get('initial') and reference:
            # A gap in polling says nothing about other devices. A sustained
            # workload can explain a sparse observation up to the measured
            # envelope. Tiny requests cannot claim a large shared drop.
            expected = work*reference[0]
            if item.get('covered') and item['count'] >= 2 and work*reference[1]+1 >= drop:
                local = drop
            else:
                local = min(drop, expected)
        item['local'] = local


def estimate(quota, selected, accounts, request_data, *, requests=None):
    """Rebuild from observations and account-scoped work, never prior splits."""
    reset, end = quota['resetsAt'], quota['updatedAt']
    begin = reset-604800
    current = sample(end, quota['remaining'], reset, observation_source(quota))
    raw = normalized(accounts.get(selected, [])+([current] if current else []), reset, end)
    if not raw:
        raise ValueError('No account observation')
    rows = stable_observations(raw)
    if requests is None:
        requests = RequestIndex(request_data.get('requests', []), selected, begin, end)
    intervals = _settlements(rows, begin, requests, request_data)
    rate, reference, matched_intervals = _calibrate(intervals)
    _allocate_work(intervals, rate, reference)
    first = rows[0]
    initial = intervals[0]['delta']
    local_days={};other_days={};local_total=other_total=0
    for interval in intervals:
        if interval['delta']<0:
            credit={'localDays':local_days,'otherDays':other_days,
                    'localUsed':local_total/10000,'otherUsed':other_total/10000}
            apply_credit(credit,-interval['delta'])
            local_total=_units(credit['localUsed']);other_total=_units(credit['otherUsed'])
            continue
        if interval['delta']==0:
            continue
        days=interval['days']
        budget=_units(interval['delta'])
        local=min(budget,_units(interval['local']))
        other=budget-local
        if local and days:
            for day,units in zip(days,_allocate(local,list(days.values()))):
                if units:add_points(local_days,day,units/10000)
        weights=_date_weights({'reset':reset,'lastAt':end},interval['start'],interval['end'])
        for day,units in zip(weights,_allocate(other,list(weights.values()))):
            if units:add_points(other_days,day,units/10000)
        local_total+=local;other_total+=other
    # Quota rebounds are credits, not new usage. Net to the official total.
    target=_units(100-quota['remaining']);gross=local_total+other_total
    if gross!=target:
        local_target,other_target=_allocate(target,[local_total,other_total]) if gross else [0,target]
        for rows_out,units in ((local_days,local_target),(other_days,other_target)):
            if rows_out:
                for row,part in zip(rows_out.values(),_allocate(units,[x['points'] for x in rows_out.values()])):row['points']=part/10000
            elif units:add_points(rows_out,date_at(end),units/10000)
        local_total,other_total=local_target,other_target
    dates=sorted(set(local_days)|set(other_days))
    # Missing token details on unrelated calls do not invalidate independently
    # matched local activity. Session matches still remain estimates.
    covered = _coverage(request_data, begin, end, activity=True)
    confidence = '中' if covered and not initial and reference and matched_intervals >= 3 else '低'
    return {'reset':reset,'firstAt':first['at'],'firstRemaining':first['remaining'],
            'lastAt':end,'lastRemaining':quota['remaining'],'localUsed':local_total/10000,'otherUsed':other_total/10000,
            'localDays':local_days,'otherDays':other_days,
            'days':{day:{'points':round(local_days.get(day,{}).get('points',0)+other_days.get(day,{}).get('points',0),4),'samples':0} for day in dates},
            'attributionMethod':METHOD,'initialDateEstimated':True,'corrections':sum(b['remaining']>a['remaining'] for a,b in zip(rows,rows[1:])),
            'ignoredJitter':len(raw)-len(rows),'completeSamples':len(raw),'lastBoundaryAt':end,'pendingLocalAt':None,
            'attributionConfidence':confidence,'calibrationIntervals':matched_intervals,
            'requestLogCovered':request_data.get('complete') is True,'requestEvidenceCount':requests.count,
            'nativeLinkedRequests':requests.linked,'activityCovered':covered,
            'estimatedInitialPoints':initial,'workloadRate':rate,
            'attributionNote':('按账号请求、本机会话和周额度变化估算，未能归入本机的部分计入非本机。'
                               if rate or local_total else '本机证据不足，未识别的消耗暂估为非本机。')}


def prepare(quota, home, storage):
    """Run on the existing quota worker. No network, polling thread or timer."""
    from quota_evidence import collect_requests, account_label_map
    from quota_native_evidence import collect_native_samples, collect_native_links
    home,storage=Path(home),Path(storage)
    codex_home=Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    with _LOCK:
        cache=read_json(home/'codex-quota-cache.json');config=read_json(home/'config.json')
        if not isinstance(cache,dict) or not isinstance(config,dict) or not isinstance(config.get('codexAccounts'),list):
            raise ValueError('Invalid evidence source')
        ids=['__main__']+[r['id'] for r in config.get('codexAccounts',[]) if isinstance(r,dict) and r.get('isMain') is False and isinstance(r.get('id'),str)]
        ids=list(dict.fromkeys(ids))
        if len(ids)>16:raise ValueError('Too many account sources')
        selected='__main__' if quota['quotaAccount']=='main' else next((i for i in ids if account_key('secondary',i)==quota['quotaAccountKey']),None)
        if selected is None:raise ValueError('Account evidence mismatch')
        path=storage/'quota-attribution-state.json'
        original=read_json(path, limit=8*1024*1024)
        old=(original.get('accounts') if isinstance(original,dict) and original.get('version')==2 else {})
        if not isinstance(old,dict):old={}
        state={'version':2,'accounts':{}}
        accounts={};end=quota['updatedAt'];reset=quota['resetsAt'];identity=(cache.get('mainPolicyQuota') or {}).get('identityKey')
        for ident in ids:
            key=hashlib.sha256(ident.encode()).hexdigest();saved=old.get(key,{})
            if not isinstance(saved,dict):saved={}
            current=(cache.get('quotas') or {}).get(ident,{})
            history=((cache.get('history') or {}).get('accounts') or {}).get(ident,{})
            if not isinstance(current,dict):current={}
            if not isinstance(history,dict):history={}
            account_identity=identity if ident=='__main__' else history.get('identity')
            account_identity=(hashlib.sha256(account_identity.encode()).hexdigest()
                              if isinstance(account_identity,str) and 0<len(account_identity)<=1024 else None)
            if ident==selected and quota.get('quotaIdentity') is not None and quota['quotaIdentity']!=account_identity:
                raise ValueError('Account identity changed during observation')
            config_row=next((r for r in config['codexAccounts'] if isinstance(r,dict) and r.get('id')==ident),{})
            generation=config_row.get('planCredentialGeneration')
            if type(generation) is not int:generation=None
            identity_changed=bool(saved and (saved.get('identity')!=account_identity
                                           or saved.get('generation')!=generation))
            if identity_changed:saved={}
            if ident!=selected and not account_identity and not current:
                # An unrelated account can be temporarily missing from cache.
                # Let its own next observation validate the saved identity.
                state['accounts'][key]=old.get(key,{})
                continue
            records=[r for r in (saved.get('samples') or []) if isinstance(r,dict) and r.get('source') in ('cache','account-cache','native-response','live-account')]
            current_reset=reset if ident==selected else stamp(current.get('weeklyResetAt'))
            if current_reset is None:
                state['accounts'][key]=saved
                continue
            history_matches=(ident!='__main__' or isinstance(identity,str) and history.get('identity')==identity)
            for raw in (history.get('samples') or []) if history_matches else ():
                if not isinstance(raw,dict):continue
                if isinstance(generation,int) and not isinstance(generation,bool) and raw.get('credentialGeneration')!=generation:continue
                for window in (raw.get('windows') or []):
                    if not isinstance(window,dict):continue
                    used=number(window.get('usedPercent'),None)
                    if window.get('family')=='account' and window.get('window')=='weekly' and used is not None:
                        value=sample(raw.get('observedAt'),100-used,window.get('resetAtMs'),'account-cache')
                        if value:records.append(value)
            used=number(current.get('weeklyPercent'),None)
            value=sample(current.get('updatedAt'),100-used if used is not None else None,current.get('weeklyResetAt'),'cache')
            if value:records.append(value)
            # Never seed from a rendered ledger (even matching reset/role). It
            # has neither an independently verified identity nor raw provenance.
            if ident==selected:
                value=sample(end,quota['remaining'],reset,observation_source(quota))
                if value:records.append(value)
            if ident==selected=='__main__' and isinstance(identity,str):
                records.extend(collect_native_samples(codex_home,identity,current_reset,current_reset-604800,end))
            # Preserve genuine observation source when endpoints coincide.
            priority={'legacy-window':0,'native-response':1,'account-cache':2,'cache':3,'live-account':4}
            records.sort(key=lambda r:priority.get(r.get('source'),0))
            records=normalized(records,current_reset,max(end,stamp(current.get('updatedAt')) or end))
            records = retain_samples(records)
            accounts[ident]=records
            entry={'identity':account_identity,'generation':generation,'samples':records,'bootstrapped':True}
            if account_identity and isinstance(saved.get('work'),dict):
                entry['work']=saved['work']
            state['accounts'][key]=entry
        active=state['accounts'][hashlib.sha256(selected.encode()).hexdigest()]
        previous=_saved_work(active,reset,end)
        prior=previous.get('links')
        proofs={}
        if isinstance(prior,dict):
            proofs={k:v for k,v in prior.items()
                    if len(k)==32 and reset-604800<=number(v)<=previous['until']}
        def native_lookup(candidates):
            rejected=set()
            verified=collect_native_links(codex_home,identity,reset,reset-604800,end,candidates,
                                          rejected=rejected)
            return _native_cutoffs(candidates,verified,proofs,identity,rejected)
        data=collect_requests(home,reset-604800,end,ids,
                              account_labels=account_label_map(config['codexAccounts']),
                              native_lookup=native_lookup if selected=='__main__' and identity else None,
                              history_since=max(reset-604800,previous.get('until',0)-SETTLEMENT))
        index=_weekly_index(data,selected,accounts[selected],active,reset,end,previous)
        if proofs and active.get('work',{}).get('until')==end and active['work'] is not previous:
            active['work']['links']=dict(sorted(proofs.items(),key=lambda p:p[1])[-512:])
        cycle=estimate(quota,selected,accounts,data,requests=index)
        cycle['evidenceIdentity']=active['identity']
        if state!=original:
            from sidebar_modules import atomic_json
            atomic_json(path,state)
        return cycle
