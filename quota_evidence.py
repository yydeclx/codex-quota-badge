"""Bounded, read-only OpenCodex request evidence; no quota attribution policy.

``collect_requests(Path('.../.opencodex'), since, until, account_ids)`` uses
epoch seconds and an inclusive [since, until] window. Output rows are grouped
by UTC five-minute bucket and validated account, with ``at`` equal to the
first consumption completion time and ``start``/``end`` the completion extrema.
Multi-time buckets include anonymous ``events`` (completion time, weight) pairs
so consumers need not interpolate work across idle time or quota boundaries.
Consumption time is timestamp + durationMs/1000 (timestamp when absent).
Unknown accounts remain None. Consumers MUST check ``complete``: an empty
partial result is not evidence of zero local usage.

Only usage.jsonl is opened here. Cache state is process-local (two homes),
independent of the requested window/account whitelist. No credentials, bodies
or raw IDs are retained. A restart performs a bounded scan, never a full replay.
Call from the existing polling context; this module starts no background work.
"""

from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import time


_TAIL_BYTES = 16 * 1024 * 1024
_LINE_BYTES = 256 * 1024
_MAX_LINES = 15000
_SECONDS = 0.9
_MAX_AGE = 8 * 86400
_MAX_BUCKETS = 5000
_MAX_RECORDS = 30000  # Additional bound on per-request dedup/window metadata.
_BUCKET = 300
_ACCOUNT_FIELDS = ('actualAccountId', 'codexAccountId', 'billingAccountId')
_BASE_PROVIDERS = frozenset(('openai', 'chatgpt', 'openai-multi'))
# OpenCodex 2.71 src/providers/label.ts explicitly documents these three as
# MAIN_CODEX_ACCOUNT_ID; src/codex/account-id.ts defines that ID as '__main__'.
# Do not generalize this to arbitrary providers ending in '-main'.
_MAIN_PROVIDERS = frozenset(p + '-main' for p in _BASE_PROVIDERS)
_POOL_PROVIDER = re.compile(r'^(?:openai|chatgpt|openai-multi)-p[0-9a-f]{6}$')
_POOL_LABEL = re.compile(r'^p[0-9a-f]{6}$')
_THIRD_PARTY = re.compile(r'^(?:skg|ocx|combo)(?:[0-9]|[/_:\-]|$)', re.I)
_CACHES = OrderedDict()


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) and result >= 0 else None


def _timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
            value = parsed.replace(tzinfo=timezone.utc).timestamp() if parsed.tzinfo is None else parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    result = _number(value)
    if result is not None and result >= 100_000_000_000:
        result /= 1000  # PersistedUsageEntry.timestamp is Date.now() (milliseconds).
    return result if result is not None and result <= 253402300799 else None


def _weight(row):
    usage = row.get('usage')
    if usage is None:
        usage = {}
    if not isinstance(usage, dict):
        raise ValueError
    # Invalid supplied details must not silently turn into a valid total.
    for name in ('inputTokens', 'outputTokens', 'cachedInputTokens', 'cacheReadInputTokens', 'totalTokens'):
        if usage.get(name) is not None and _number(usage[name]) is None:
            raise ValueError
    if row.get('totalTokens') is not None and _number(row['totalTokens']) is None:
        raise ValueError
    incoming, outgoing = (_number(usage.get(k)) for k in ('inputTokens', 'outputTokens'))
    cached = _number(usage.get('cachedInputTokens', usage.get('cacheReadInputTokens')))
    if incoming is not None and outgoing is not None and cached is not None:
        if cached > incoming:
            raise ValueError
        weight = incoming - cached + cached * 0.1 + outgoing
    else:
        total = usage.get('totalTokens')
        weight = _number(row.get('totalTokens') if total is None else total)
    if weight is None:
        status = _number(row.get('status'))
        # Null means absent telemetry, not malformed telemetry. A known failed
        # request with no positive work is unbilled; successful missing usage is
        # a localized coverage gap. Attempts/spend never manufacture token work.
        details = [n for n in (incoming, outgoing, cached) if n is not None]
        if status is not None and (status >= 400 or status == 0) and not any(details):
            return 0
        return None
    if not math.isfinite(weight):
        raise ValueError
    return weight


def _official(row):
    provider = row.get('provider')
    if not isinstance(provider, str):
        return False
    if provider not in _BASE_PROVIDERS and provider not in _MAIN_PROVIDERS and not _POOL_PROVIDER.fullmatch(provider):
        return False
    # Combo children may carry an official final provider. Explicit third-party
    # model/route markers still disqualify them; selected/currentAccount are unused.
    for name in ('model', 'requestedModel', 'resolvedModel', 'servedModel'):
        value = row.get(name)
        if isinstance(value, str) and _THIRD_PARTY.match(value):
            return False
    route = row.get('routeDecision')
    kind = route.get('routeKind') if isinstance(route, dict) else None
    return not (isinstance(kind, str) and 'combo' in kind.lower())


@dataclass(frozen=True)
class _Request:
    at: float
    weight: float
    accounts: tuple
    main: bool
    logical: bytes | None = None
    labels: tuple = ()
    conversation: bytes | None = None


@dataclass
class _Cache:
    signature: tuple = ()
    offset: int = 0
    skipping: bool = False
    pending: bool = True
    eof: bool = False
    first: float | None = None
    latest: float | None = None
    floor: float = 0
    gaps: dict = field(default_factory=dict)
    missing: dict = field(default_factory=dict)
    unlocated: tuple | None = None
    last_at: float | None = None
    points: set = field(default_factory=set)
    transient: str | None = None
    anchors: tuple = ()
    anchor_start: int = 0
    backfilled_since: float | None = None
    records: dict = field(default_factory=dict)


def _signature(stat):
    # Windows Python 3.12 path.stat()/fstat() can disagree on ctime after
    # append (creation vs change time). Identity/size/mtime are consistent.
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _digest(data):
    return hashlib.sha256(data).digest()


def _anchors(stream, size, start):
    result = []
    for offset, length in ((start, min(size - start, 128)),
                           (max(start, size - 128), min(size - start, 128))):
        stream.seek(offset)
        result.append((offset, length, _digest(stream.read(length))))
    return tuple(result)


def _same_prefix(stream, anchors):
    for offset, length, digest in anchors:
        stream.seek(offset)
        if _digest(stream.read(length)) != digest:
            return False
    return True


def _merge(previous, request):
    return _Request(max(request.at, previous.at), max(request.weight, previous.weight),
                    tuple(sorted(set(request.accounts) | set(previous.accounts))),
                    request.main or previous.main, previous.logical or request.logical,
                    tuple(sorted(set(request.labels) | set(previous.labels))),
                    request.conversation if previous.conversation == request.conversation else None)


def _native_conversation(row):
    """Only a completed local native turn can be cross-checked with Codex."""
    route = row.get('routeDecision')
    trace = row.get('protocolTrace')
    if (row.get('admissionKind') != 'loopback' or row.get('status') != 200
            or any(row.get(k) is not None for k in _ACCOUNT_FIELDS)
            or row.get('usageStatus') != 'reported' or row.get('inboundProtocol') != 'responses'
            or not isinstance(route, dict) or route.get('routeKind') != 'native'
            or not isinstance(trace, dict) or trace.get('mode') != 'native'):
        return None
    selected = route.get('selected')
    attempts = row.get('attempts', [])
    if not isinstance(attempts, list):
        return None
    for part in (selected, *attempts):
        if (not isinstance(part, dict) or not isinstance(part.get('provider'), str)
                or part['provider'] not in _BASE_PROVIDERS
                or any(part.get(k) is not None for k in (*_ACCOUNT_FIELDS, 'accountLogLabel'))):
            return None
    # OpenCodex logs the first 128 bits of SHA-256(thread ID).
    value = row.get('conversationId')
    if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{32}', value):
        return bytes.fromhex(value)
    return None


def _gap(cache, lower, upper, category):
    bucket = int(upper // _BUCKET)
    previous = cache.gaps.get(bucket)
    if previous is not None:
        lower, upper = min(lower, previous[0]), max(upper, previous[1])
    cache.gaps[bucket] = (lower, upper, category)


def _unlocated_gap(cache, category):
    if cache.unlocated is None:
        cache.unlocated = (cache.last_at if cache.last_at is not None else 0, category)


def _ingest(cache, raw):
    at = None
    try:
        row = json.loads(raw)
        if not isinstance(row, dict):
            raise ValueError
        at = _timestamp(row.get('timestamp'))
        if at is None:
            raise ValueError
        duration = row.get('durationMs', 0)
        duration = 0 if duration is None else _number(duration)
        if duration is None or not math.isfinite(at + duration / 1000):
            raise ValueError
        at += duration / 1000
        if at > 253402300799:
            raise ValueError
        # A late, out-of-order row cannot prove that the omitted prefix of a
        # tail scan covered its earlier timestamp.
        if cache.first is None:
            cache.first = at
        cache.latest = at if cache.latest is None else max(cache.latest, at)
        cache.points.add(at)
        if cache.unlocated is not None:
            lower, category = cache.unlocated
            _gap(cache, min(lower, at), max(lower, at), category)
            cache.unlocated = None
        cache.last_at = at
        if not _official(row):
            return
        identity = row.get('requestId')
        key = (_digest(b'request\0' + identity.encode('utf-8'))
               if isinstance(identity, str) and identity else None)
        weight = _weight(row)
        if weight is None:
            if key is None:
                _gap(cache, at, at, 'missing-usage')
            elif key not in cache.records:
                previous = cache.missing.get(key, (at, at, 'missing-usage'))
                cache.missing[key] = (min(previous[0], at), max(previous[1], at), 'missing-usage')
            return
        if weight <= 0:
            usage = row.get('usage') or {}
            measured = (_number(usage.get('totalTokens')) is not None
                        or _number(row.get('totalTokens')) is not None
                        or all(_number(usage.get(name)) is not None
                               for name in ('inputTokens','outputTokens','cachedInputTokens')))
            if not measured or key is None:
                return  # A failed status alone cannot repair earlier missing usage.
        if key is not None:
            cache.missing.pop(key, None)
        if key is None:
            raise ValueError  # Without a stable ID we cannot safely deduplicate.
        accounts = tuple(sorted({row[k] for k in _ACCOUNT_FIELDS
                                 if isinstance(row.get(k), str) and 0 < len(row[k]) <= 512}))
        logical = row.get('logicalRequestId')
        logical = _digest(b'logical\0' + logical.encode('utf-8')) if isinstance(logical, str) and logical else None
        labels = set()
        if _POOL_PROVIDER.fullmatch(row['provider']):
            labels.add(row['provider'].rsplit('-', 1)[-1])
        label = row.get('accountLogLabel')
        if label is not None:
            # Retain only the documented anonymous label, never arbitrary text.
            labels.add(label if isinstance(label, str) and
                       (label == 'main' or _POOL_LABEL.fullmatch(label)) else '?')
        conversation = (_native_conversation(row) if not accounts and not labels
                        and row['provider'] in _BASE_PROVIDERS else None)
        request = _Request(at, weight, accounts, row.get('provider') in _MAIN_PROVIDERS,
                           logical, tuple(sorted(labels)), conversation)
        previous = cache.records.get(key)
        if previous is not None:
            # Repeated snapshots/attempt rows describe ONE request, not new spend.
            # Retain the strongest observed work measurement, never sum attempts.
            request = _merge(previous, request)
        if request.at >= cache.floor:
            cache.records[key] = request
    except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
        if at is not None and math.isfinite(at) and 0 <= at <= 253402300799:
            cache.latest = at if cache.latest is None else max(cache.latest, at)
            _gap(cache, at, at, 'invalid-record')
        else:
            _unlocated_gap(cache, 'invalid-record')


def _prune(cache):
    if cache.latest is None:
        return
    cache.floor = max(cache.floor, cache.latest - _MAX_AGE)
    points = sorted(at for at in cache.points if at >= cache.floor)
    if len(points) > _MAX_RECORDS:
        cache.floor = max(cache.floor, points[-_MAX_RECORDS])
    records = sorted(((k, r) for k, r in cache.records.items() if r.at >= cache.floor),
                     key=lambda pair: pair[1].at)
    if len(records) > _MAX_RECORDS:
        cache.floor = max(cache.floor, math.nextafter(records[-_MAX_RECORDS - 1][1].at, math.inf))
        records = [(k, r) for k, r in records if r.at >= cache.floor]
    buckets = sorted({(int(r.at // _BUCKET), r.accounts, r.main, r.labels) for _, r in records})
    if len(buckets) > _MAX_BUCKETS:
        # Drop entire boundary time buckets, including ties across accounts, so
        # the coverage start never claims a partially retained bucket is complete.
        cache.floor = max(cache.floor, (buckets[-_MAX_BUCKETS - 1][0] + 1) * _BUCKET)
        records = [(k, r) for k, r in records if r.at >= cache.floor]
    cache.records = dict(records)
    missing = sorted(((key, gap) for key, gap in cache.missing.items()
                      if gap[1] >= cache.floor), key=lambda item: item[1][1])
    if len(missing) > _MAX_RECORDS:
        cache.floor = max(cache.floor, math.nextafter(missing[-_MAX_RECORDS-1][1][1], math.inf))
    cache.missing = {key: gap for key, gap in missing if gap[1] >= cache.floor}
    gaps = sorted((gap for gap in cache.gaps.values() if gap[1] >= cache.floor), key=lambda gap: gap[1])
    if len(gaps) > _MAX_BUCKETS:
        cache.floor = max(cache.floor, math.nextafter(gaps[-_MAX_BUCKETS - 1][1], math.inf))
    cache.gaps = {int(gap[1] // _BUCKET): gap for gap in gaps if gap[1] >= cache.floor}
    cache.points = {at for at in points if at >= cache.floor}
    cache.records = {k: r for k, r in cache.records.items() if r.at >= cache.floor}


def _cold_start(stream, size, since, block):
    """Probe a few boundaries when a weekly ledger needs older evidence.

    Ordinary and warm scans use the original tail. Only a cold weekly backfill
    may cover up to three blocks, still under the same worker time budget.
    """
    start = max(0, size-block)
    if since is None:
        return start
    def before(offset):
        stream.seek(offset)
        stream.readline(_LINE_BYTES)
        try:
            stamp = _timestamp(json.loads(stream.readline(_LINE_BYTES)).get('timestamp'))
        except (ValueError, AttributeError, RecursionError, TypeError):
            stamp = None
        return stamp is not None and stamp <= since
    if not start or before(start):
        return start
    lo, hi = max(0, size-3*block), start
    for _ in range(5):
        mid = (lo+hi)//2
        if before(mid):
            lo = mid
        else:
            hi = mid
    return lo


def _scan(path, cache, signature, deadline, history_since=None):
    with path.open('rb') as stream:
        actual = _signature(os.fstat(stream.fileno()))
        if actual != signature:
            signature = actual
        size = signature[2]
        reset = (not cache.signature or signature[:2] != cache.signature[:2]
                 or size < cache.signature[2]
                 or (size == cache.signature[2] and signature != cache.signature))
        if not reset and signature != cache.signature:
            reset = not _same_prefix(stream, cache.anchors)
        # Reserve the small anchor reads within the byte budget. Initial anchors
        # are inside the retained tail, never a separate read of an old prefix.
        byte_budget = max(1, _TAIL_BYTES - 512)
        if reset:
            cache = _Cache(offset=_cold_start(stream, size, history_since, byte_budget),
                           backfilled_since=history_since)
            byte_budget = max(byte_budget, size-cache.offset)
            cache.anchor_start = cache.offset
            if cache.offset > 0:
                stream.seek(cache.offset - 1)
                cache.skipping = stream.read(1) != b'\n'
        cache.signature = signature
        cache.transient = None
        cache.eof = False
        cache.pending = False
        stream.seek(cache.offset)
        read_bytes = 0
        lines = 0
        line_limit = _MAX_LINES * (3 if history_since is not None and byte_budget > _TAIL_BYTES else 1)
        while cache.offset < size:
            if time.monotonic() >= deadline or lines >= line_limit or read_bytes >= byte_budget:
                cache.pending = True
                cache.transient = 'resource-limit'
                break
            before = stream.tell()
            limit = min(_LINE_BYTES, size - before, byte_budget - read_bytes)
            raw = stream.readline(limit)
            read_bytes += len(raw)
            lines += 1
            if not raw:
                cache.transient = 'file-changed'
                break
            after = stream.tell()
            newline = raw.endswith(b'\n')
            if cache.skipping:
                cache.offset = after
                if newline:
                    cache.skipping = False
                continue
            if not newline:
                if len(raw) >= _LINE_BYTES:
                    _unlocated_gap(cache, 'line-too-large')
                    cache.skipping = True
                    cache.offset = after
                    continue
                # Keep the start of a partial line for a later append. No prefix
                # JSON is parsed, and an unchanged signature never rereads it.
                cache.offset = before
                cache.transient = 'partial-line' if after == size else 'resource-limit'
                cache.pending = after != size
                break
            cache.offset = after
            if len(raw) > _LINE_BYTES:
                _unlocated_gap(cache, 'line-too-large')
            elif raw.strip():
                _ingest(cache, raw)
        else:
            cache.eof = not cache.skipping
            if cache.skipping:
                cache.transient = 'partial-line'
        cache.anchors = _anchors(stream, size, cache.anchor_start)
        if _signature(os.fstat(stream.fileno())) != signature:
            cache.eof = False
            cache.transient = 'file-changed'
        _prune(cache)
        return cache


def account_label_map(accounts):
    """Mirror OpenCodex's durable logLabel (or documented ID-hash fallback).

    Build from all configured members, never the current UI selection. Label
    collisions stay unresolved even if a query only allows one of the members.
    """
    candidates = {'main': {'__main__'}}
    for row in accounts:
        if not isinstance(row, dict) or row.get('isMain') is not False:
            continue
        ident = row.get('id')
        if not isinstance(ident, str) or not 0 < len(ident) <= 512:
            continue
        label = row.get('logLabel')
        if not isinstance(label, str) or not _POOL_LABEL.fullmatch(label):
            label = 'p' + hashlib.sha256(ident.encode()).hexdigest()[:6]
        candidates.setdefault(label, set()).add(ident)
    return {label: next(iter(ids)) if len(ids) == 1 else None
            for label, ids in candidates.items()}


def _account(request, allowed, labels):
    # Evidence conflicts are unresolved even if only one candidate is currently
    # in the whitelist. A changing UI selection cannot disambiguate billing.
    candidates = set(request.accounts)
    if request.main:
        candidates.add('__main__')
    for label in request.labels:
        value = '__main__' if label == 'main' else labels.get(label)
        if not isinstance(value, str) or not value:
            return None
        candidates.add(value)
    if len(candidates) == 1:
        value = next(iter(candidates))
        if value in allowed:
            return value
    return None


def collect_requests(home, since, until, account_ids, *, account_labels=None,
                     native_lookup=None, history_since=None):
    """Return safe usage metadata; ``home`` is the .opencodex directory itself.

    ``start`` is the earliest retained continuous coverage timestamp, advanced
    to a real log timestamp after damage when a usable suffix exists.
    ``coverageComplete`` covers start..until; ``complete`` covers since..until.
    ``end`` echoes until (seconds). ``error`` is a
    fixed safe category, never an exception, filename, request ID or log text.
    Bare official provider names and unmapped pool labels have account=None.
    Unresolved account hints are marked so they cannot become unscoped native
    evidence. Optional account_labels comes from account_label_map(config rows).
    A native_lookup callback receives candidate digest -> last completion and
    returns verified digest -> inclusive cutoff, never a blanket account flag.
    Partial reads can resume on subsequent calls; window/whitelist changes use
    the retained data without destructive filtering. No fixed percentage is used.
    """
    deadline = time.monotonic() + _SECONDS
    start, end = _number(since), _number(until)
    result = {'requests': [], 'complete': False, 'coverageComplete': False,
              'start': None, 'end': end, 'method': 'usage-log'}
    if start is None or end is None or start > end:
        result['error'] = 'invalid-window'
        return result
    if not isinstance(account_ids, (list, tuple, set, frozenset, dict)) or len(account_ids) > _MAX_BUCKETS:
        result['error'] = 'invalid-accounts'
        return result
    allowed = {item for item in account_ids if isinstance(item, str) and 0 < len(item) <= 512}
    labels = account_labels if isinstance(account_labels, dict) else {}
    try:
        path = Path(home) / 'usage.jsonl'
        key = os.path.normcase(os.path.abspath(path.parent))
        signature = _signature(path.stat())
        cache = _CACHES.get(key, _Cache())
        # A pool member may have a different weekly boundary, or no archive
        # yet. A preceding warm read for another account must not hide its
        # older work. Try only once per earlier boundary, never on every poll.
        if (history_since is not None and cache.eof and cache.anchor_start
                and cache.first is not None and cache.floor < history_since < cache.first
                and (cache.backfilled_since is None or history_since < cache.backfilled_since)):
            cache = _Cache()
        if signature != cache.signature or cache.pending:
            cold = not cache.signature and history_since is not None
            cache = _scan(path, cache, signature, deadline, history_since)
            # A cold weekly backfill can have more than one normal tail to
            # parse. Resume at most once, from the saved offset, never re-read
            # a rotated file or spin on a partial last line.
            if (cold and cache.offset > cache.anchor_start
                    and cache.transient in ('resource-limit', 'file-changed')):
                latest = _signature(path.stat())
                if latest[:2] == cache.signature[:2] and latest[2] >= cache.signature[2]:
                    cache = _scan(path, cache, latest, time.monotonic()+_SECONDS, history_since)
        _CACHES[key] = cache
        _CACHES.move_to_end(key)
        while len(_CACHES) > 2:
            _CACHES.popitem(last=False)
    except (OSError, ValueError, TypeError):
        result['error'] = 'unavailable'
        return result
    coverage = max(cache.first, cache.floor) if cache.first is not None else None
    # Unlike 'start', this boundary is not shifted by missing token reports.
    result['logStart'] = coverage
    result['boundedTail'] = cache.anchor_start > 0
    result['scanComplete'] = cache.eof
    gaps = [*cache.gaps.values(), *cache.missing.values()]
    damage = None
    if coverage is not None:
        relevant = [gap for gap in gaps if gap[0] <= end and gap[1] >= coverage]
        if relevant:
            last_gap = max(relevant, key=lambda gap: gap[1])
            points = sorted(cache.points)
            recovery = bisect_right(points, last_gap[1])
            if recovery < len(points) and points[recovery] <= end:
                coverage = max(coverage, points[recovery])
            else:
                damage = last_gap[2]
    if cache.unlocated is not None and cache.unlocated[0] <= end:
        damage = cache.unlocated[1]
    if coverage is None and gaps:
        damage = gaps[0][2]
    # Keep historical complete spans, not only the suffix after the last gap.
    # A later missing-usage row must not erase earlier calibration evidence.
    def covered_ranges(excluded):
        ranges=[]
        if cache.eof and cache.first is not None:
            cursor=max(cache.first,cache.floor,start)
            safe_end=min(end,math.nextafter(cache.unlocated[0],-math.inf)) if cache.unlocated else end
            for lower,upper,_ in sorted(excluded):
                if upper<cursor or lower>safe_end:continue
                if lower>cursor:ranges.append([cursor,math.nextafter(lower,-math.inf)])
                cursor=max(cursor,math.nextafter(upper,math.inf))
            if cursor<=safe_end:ranges.append([cursor,safe_end])
        return ranges
    result['coverageRanges']=covered_ranges(gaps)
    # A parsed request with unreported tokens prevents token-rate calibration,
    # but does not erase neighbouring measured, account-bound requests. Keep
    # malformed records, truncated reads and unknown time gaps excluded here.
    result['requestCoverageRanges']=covered_ranges(cache.gaps.values())
    result['start'] = coverage
    result['coverageComplete'] = bool(cache.eof and not damage and coverage is not None and coverage <= end)
    result['complete'] = bool(result['coverageComplete'] and coverage <= start)
    error = damage or cache.transient
    if error is None and not result['complete']:
        error = 'coverage-gap'
    # Physical request IDs always deduplicate, including a later snapshot that
    # first adds logicalRequestId. Distinct attempt rows with a shared logical ID
    # then collapse once, before time filtering, without an unbounded alias map.
    logical_requests = {}
    for key, request in cache.records.items():
        identity = request.logical or key
        previous = logical_requests.get(identity)
        logical_requests[identity] = _merge(previous, request) if previous is not None else request
    links = {}
    if native_lookup is not None and '__main__' in allowed:
        candidates = {}
        for r in logical_requests.values():
            if (r.conversation and start <= r.at <= end and r.weight > 0
                    and not (r.accounts or r.main or r.labels)):
                candidates[r.conversation] = max(r.at, candidates.get(r.conversation, 0))
        if candidates:
            links = native_lookup(candidates)
    grouped = {}
    for request in logical_requests.values():
        if not start <= request.at <= end or request.weight <= 0:
            continue
        account = _account(request, allowed, labels)
        hinted = bool(account is None and (request.accounts or request.main or request.labels))
        linked = (not account and not hinted and request.conversation is not None
                  and request.at <= links.get(request.conversation, -1))
        if linked:
            account = '__main__'
        key = (int(request.at // _BUCKET), account, hinted, linked)
        row = grouped.get(key)
        if row is None:
            grouped[key] = {'at': request.at, 'weight': request.weight, 'account': account,
                            'start': request.at, 'end': request.at,
                            '_events': {request.at: request.weight}}
            if hinted:
                grouped[key]['accountHint'] = True
            if linked:
                grouped[key]['nativeBound'] = True
        else:
            weight = row['weight'] + request.weight
            if not math.isfinite(weight):
                result['complete'] = False
                result['coverageComplete'] = False
                result['coverageRanges'] = []
                result['requestCoverageRanges'] = []
                error = 'invalid-record'
                continue
            row.update(at=min(row['at'], request.at), start=min(row['start'], request.at),
                       end=max(row['end'], request.at), weight=weight)
            row['_events'][request.at] = row['_events'].get(request.at, 0) + request.weight
    for row in grouped.values():
        events = row.pop('_events')
        # Preserve exact completion times inside a bucket. Linear interpolation
        # otherwise invents work in idle intervals and moves usage across drops.
        if len(events) > 1:
            row['events'] = sorted(events.items())
    result['requests'] = sorted(grouped.values(), key=lambda row: (row['at'], row['account'] or ''))
    if error:
        result['error'] = error
    return result
