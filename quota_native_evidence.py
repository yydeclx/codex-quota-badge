"""Bounded, read-only native quota observations; never collect prompts or tokens.

Creator identity plus a matching quota window is supporting evidence, not a
per-request billing assertion. Results are intentionally incomplete when bounded.
"""
from collections import OrderedDict
from contextlib import closing
import datetime as dt
import hashlib
from itertools import islice
import json
import math
from pathlib import Path
import sqlite3
import time


MAX_FILES = 16
HEAD_BYTES = 64 * 1024
TAIL_BYTES = 512 * 1024
TOTAL_BYTES = 4 * 1024 * 1024
TIME_BUDGET = .5
WEEK_SECONDS = 10080 * 60
RESET_JITTER = 120
_FILE_CACHE = OrderedDict()
_PATH_CACHE = OrderedDict()

LINK_ROWS = 512
LINK_FILES = 48
LINK_TAIL_BYTES = 160 * 1024
LINK_BUFFER_BYTES = 4096
# Reserve one buffer per header for read-ahead discarded by the tail seek.
LINK_TOTAL_BYTES = 6 * 1024 * 1024 - LINK_FILES * LINK_BUFFER_BYTES
LINK_SAMPLES = 6
_LINK_CACHE = OrderedDict()


def _finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def _signature(path):
    try:
        stat = path.stat()
        return (stat.st_dev, stat.st_ino, stat.st_size,
                stat.st_mtime_ns, stat.st_ctime_ns)
    except OSError:
        return None


def _remember(cache, key, value, limit=32):
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > limit:
        cache.popitem(last=False)


def _candidate_paths(home, deadline):
    """Use the existing native index, including its WAL; never create/rebuild it."""
    database = home / 'state_5.sqlite'
    signature = (_signature(database), _signature(home / 'state_5.sqlite-wal'))
    if signature[0] is None:
        return ()
    key = str(database)
    cached = _PATH_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[1]
    if time.monotonic() >= deadline:
        return ()
    connection = None
    try:
        connection = sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                     timeout=min(.01, max(0, deadline-time.monotonic())))
        connection.execute('PRAGMA query_only=ON')
        connection.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        columns = {row[1] for row in connection.execute('PRAGMA table_info(threads)')}
        if not {'rollout_path', 'updated_at'} <= columns:
            return ()
        rows = connection.execute(
            'SELECT rollout_path FROM threads ORDER BY updated_at DESC LIMIT 16').fetchall()
        paths = tuple(row[0] for row in rows if isinstance(row[0], str) and row[0])
        if time.monotonic() < deadline and signature == (
                _signature(database), _signature(home / 'state_5.sqlite-wal')):
            _remember(_PATH_CACHE, key, (signature, paths))
        return paths
    except (OSError, sqlite3.Error, ValueError):
        return ()
    finally:
        if connection is not None:
            connection.close()


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None
        stamp = parsed.timestamp()
        return stamp if _finite(stamp) and stamp > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _sample(line, *, with_usage=False):
    try:
        row = json.loads(line)
        if not isinstance(row, dict) or row.get('type') != 'event_msg':
            return None
        payload = row.get('payload')
        if not isinstance(payload, dict) or payload.get('type') != 'token_count':
            return None
        limits = payload.get('rate_limits')
        if not isinstance(limits, dict):
            return None
        # Missing IDs are allowed for older native records. Known IDs must be codex.
        for key in ('limit_id', 'limitId'):
            if limits.get(key) is not None and limits[key] != 'codex':
                return None
        # Native accounts with only a weekly limit expose it as primary. Slot
        # names describe priority, not duration; never infer weekly from a slot.
        windows = [window for name in ('primary', 'secondary')
                   if isinstance((window := limits.get(name)), dict)
                   and _finite(window.get('window_minutes'))
                   and window['window_minutes'] == 10080]
        if not windows:
            return None
        at = _timestamp(row.get('timestamp'))
        samples = set()
        for window in windows:
            used, reset = window.get('used_percent'), window.get('resets_at')
            if (at is None or not _finite(used) or not 0 <= used <= 100
                    or not _finite(reset) or reset <= 0
                    or not reset-WEEK_SECONDS <= at < reset):
                return None
            samples.add((at, 100-used, reset))
        # Duplicate identical windows yield one observation; conflicting weekly
        # windows are ambiguous and must not choose an account/window by priority.
        if len(samples) != 1:
            return None
        sample = next(iter(samples))
        if not with_usage:
            return sample
        info = payload.get('info')
        usage = info.get('last_token_usage') if isinstance(info, dict) else None
        tokens = usage.get('total_tokens') if isinstance(usage, dict) else None
        return (*sample, _finite(tokens) and tokens > 0)
    except (ValueError, TypeError, RecursionError):
        return None


def _creator_key(creator):
    if isinstance(creator, str) and creator:
        return hashlib.sha256(('opencodex-main-quota-v1\0' + creator).encode()).hexdigest()


def _read_file(path, signature, identity_key, budget, deadline):
    """Cache only a digest and anonymous numeric observations, never raw JSON."""
    key = str(path)
    cached = _FILE_CACHE.get(key)
    if cached and cached[0] == signature:
        return cached[2] if cached[1] == identity_key else ()
    samples = []
    try:
        with path.open('rb') as stream:
            limit = min(HEAD_BYTES, budget[0])
            if limit <= 0:
                return ()
            first = stream.readline(limit)
            budget[0] -= len(first)
            if not first.endswith(b'\n') or time.monotonic() >= deadline:
                return ()
            meta = json.loads(first)
            payload = meta.get('payload') if isinstance(meta, dict) else None
            if meta.get('type') != 'session_meta' or not isinstance(payload, dict):
                return ()
            digest = _creator_key(payload.get('creator_account_id'))
            del meta, payload, first
            if digest != identity_key:
                return ()
            size = signature[2]
            # Retain the early endpoints as well as the tail. A long rollout's
            # tail alone often starts after the useful calibration interval.
            head_start = stream.tell()
            head_count = min(max(0, HEAD_BYTES-head_start), budget[0], max(0, size-head_start))
            head = stream.read(head_count)
            budget[0] -= len(head)
            head_end = head_start + len(head)
            tail_count = min(TAIL_BYTES, max(0, size-head_end))
            count = min(budget[0], tail_count)
            start = size-count  # A shortened read must still retain the newest tail.
            if time.monotonic() >= deadline:
                return ()
            stream.seek(start)
            raw = stream.read(count)
            budget[0] -= len(raw)
        # Join adjacent regions so a line spanning their boundary stays intact.
        # Disjoint tails may start mid-line; only complete JSON records count.
        if start == head_end:
            chunks = (head + raw,)
        else:
            boundary = raw.find(b'\n')
            raw = raw[boundary+1:] if boundary >= 0 else b''
            chunks = (head, raw)
        complete = True
        for chunk in chunks:
            for line in chunk.splitlines(keepends=True):
                if time.monotonic() >= deadline:
                    complete = False
                    break
                if not line.endswith(b'\n'):
                    continue
                sample = _sample(line)
                if sample is not None:
                    samples.append(sample)
            if not complete:break
        # A total-budget-shortened tail is not a reusable complete per-file cache.
        if (complete and head_end == min(HEAD_BYTES, size) and count == tail_count
                and _signature(path) == signature):
            _remember(_FILE_CACHE, key, (signature, digest, tuple(samples)))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        pass
    return samples


def _valid_query(identity_key, reset, since, until, now):
    return (isinstance(identity_key, str) and len(identity_key) == 64
            and all(char in '0123456789abcdef' for char in identity_key)
            and all(_finite(value) for value in (reset, since, until))
            and reset > 0 and 0 <= since <= until and since <= now)


def _observations(samples):
    return [{'at': at, 'remaining': remaining, 'reset': observed_reset,
             'source': 'native-response'} for at, remaining, observed_reset in samples]


def collect_native_samples(codex_home, identity_key, reset, since, until, *, paths=None):
    """Return anonymous weekly endpoints, sorted and deduplicated.

    All public times are epoch seconds; bounds are inclusive, reset jitter <=120s.
    Samples must lie inside their own weekly window and not in the future.
    Historical windows are allowed within [since, until]. Weekly is identified
    by duration in either primary or secondary. `paths` may be an iterable
    or a callable accepting codex_home (Path), for fixtures/injected discovery.
    Time checks are cooperative: an individual OS read cannot be preempted.
    """
    started = time.monotonic()
    deadline = started + TIME_BUDGET
    now = time.time()
    if not _valid_query(identity_key, reset, since, until, now):
        return []
    found = set()
    budget = [TOTAL_BYTES]
    try:
        home = Path(codex_home).absolute()
        candidates = (_candidate_paths(home, deadline) if paths is None else
                      paths(home) if callable(paths) else paths)
        seen = set()
        for index, candidate in enumerate(candidates):
            if index >= MAX_FILES or budget[0] <= 0 or time.monotonic() >= deadline:
                break
            if not isinstance(candidate, (str, Path)):
                continue
            path = Path(candidate)
            if not path.is_absolute():
                path = home / path
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            signature = _signature(path)
            if signature is None:
                continue
            for at, remaining, observed_reset in _read_file(
                    path, signature, identity_key, budget, deadline):
                if since <= at <= min(until, now) and abs(observed_reset-reset) <= RESET_JITTER:
                    found.add((at, remaining, observed_reset))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        pass
    return _observations(sorted(found))


def _session_digest(session):
    if isinstance(session, str) and session.strip():
        return hashlib.sha256(session.encode()).digest()[:16]


def _link_paths(home, identity_key, candidates, deadline, rejected):
    """Recheck index ownership on every call. Never cache IDs or rollout paths."""
    database = home / 'state_5.sqlite'
    if _signature(database) is None or time.monotonic() >= deadline:
        return {}
    paths = {}
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True,
                                 timeout=min(.01, max(0, deadline-time.monotonic())))) as db:
        db.execute('PRAGMA query_only=ON')
        if hasattr(db, 'setlimit'):
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8192)
        # Bound work even if the index on updated_at is missing.
        steps = iter(range(300))
        db.set_progress_handler(lambda: int(next(steps, None) is None or
                                            time.monotonic() >= deadline), 1000)
        rows = db.execute('SELECT id, rollout_path, creator_account_id, updated_at '
                          'FROM threads ORDER BY updated_at DESC LIMIT ?', (LINK_ROWS,))
        for session, raw_path, creator, _ in rows:
            if time.monotonic() >= deadline:
                break
            key = _session_digest(session)
            if key is None or key not in candidates or key in rejected:
                continue
            # Check ownership even for duplicate rows or unavailable paths.
            if creator not in (None, ''):
                if not isinstance(creator, str) or not creator.strip():
                    continue
                if _creator_key(creator) != identity_key:
                    rejected.add(key)
                    continue
            if isinstance(raw_path, str) and raw_path:
                path = home / raw_path
                if len(paths) < LINK_FILES or path in paths:
                    paths.setdefault(path, set()).add(key)
    return paths


def _link_tail(path, keys, identity_key, budget, deadline):
    """Return (matched digest, header conflicts, samples) or () if unavailable."""
    signature = _signature(path)
    if signature is None or time.monotonic() >= deadline:
        return ()
    cache_key = (hashlib.sha256(bytes(path)).digest(), keys, identity_key)
    cached = _LINK_CACHE.get(cache_key)
    if cached and cached[0] == signature:
        return cached[1]
    with path.open('rb', buffering=LINK_BUFFER_BYTES) as stream:
        first = stream.readline(min(HEAD_BYTES, budget[0]))
        budget[0] -= len(first)
        if not first.endswith(b'\n') or time.monotonic() >= deadline:
            return ()
        meta = json.loads(first)
        payload = meta.get('payload') if isinstance(meta, dict) else None
        if not isinstance(payload, dict) or meta.get('type') != 'session_meta':
            return ()
        session = _session_digest(payload.get('id'))
        creator = payload.get('creator_account_id')
        owner = _creator_key(creator) if isinstance(creator, str) and creator.strip() else None
        # One path can be indexed under multiple IDs. Verify all of them with
        # the same header read, including on cache hits.
        conflicts = keys - {session} if session is not None else frozenset()
        if owner not in (None, identity_key):
            conflicts = keys
        if session not in keys or owner != identity_key or len(first) == signature[2]:
            if _signature(path) != signature or time.monotonic() >= deadline:
                return ()
            outcome = (None, conflicts, ())
            _remember(_LINK_CACHE, cache_key, (signature, outcome), LINK_FILES)
            return outcome
        head_end = len(first)
        del first, meta, payload, creator
        # One preceding byte distinguishes a line boundary from a JSON suffix.
        size = signature[2]
        start = max(head_end, size - LINK_TAIL_BYTES - 1)
        count = size - start
        if count <= 0 or count > budget[0] or time.monotonic() >= deadline:
            return ()
        stream.seek(start)
        budget[0] -= count
        raw = stream.read(count)
        if len(raw) != count:
            return ()
    samples = []
    # Drop the disjoint prefix and any unterminated final record. Avoid decoding
    # ordinary conversation rows, including quoted examples of quota events.
    skip = 1 if start > head_end else 0
    for line in raw.split(b'\n')[skip:-1]:
        if time.monotonic() >= deadline:
            return ()
        if b'"token_count"' in line and b'"event_msg"' in line:
            sample = _sample(line, with_usage=True)
            if sample is not None:
                samples.append(sample)
    if _signature(path) != signature or time.monotonic() >= deadline:
        return ()
    outcome = (session, conflicts, tuple(samples))
    if len(samples) <= 128:
        _remember(_LINK_CACHE, cache_key, (signature, outcome), LINK_FILES)
    return outcome


def collect_native_links(codex_home, identity_key, reset, since, until,
                         candidates, *, rejected=None) -> dict[bytes, list[dict]]:
    """Link 16-byte session digests to recent weekly observations as supporting evidence.

    As for collect_native_samples, bounds are inclusive epoch seconds. Inspect
    the entire bounded tail for conflicts before retaining the newest samples.
    Only explicit identity or weekly conflicts add digests to rejected.
    Digests already in that set are excluded from the result.
    """
    deadline = time.monotonic() + TIME_BUDGET
    now = time.time()
    if not _valid_query(identity_key, reset, since, until, now):
        return {}
    if rejected is None:
        rejected = set()
    try:
        # Large sets already support bounded lookups for each index row.
        wanted = candidates if isinstance(candidates, (set, frozenset, dict)) else {
            key for key in islice(candidates, 8192) if isinstance(key, bytes) and len(key) == 16}
        if not wanted or time.monotonic() >= deadline:
            return {}
        paths = _link_paths(Path(codex_home).absolute(), identity_key, wanted, deadline, rejected)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        return {}
    budget = [LINK_TOTAL_BYTES]
    end = min(until, now)
    found = {}
    for path, keys in paths.items():
        if budget[0] <= 0 or time.monotonic() >= deadline:
            break
        pending = frozenset(keys - rejected)
        if not pending:
            continue
        try:
            outcome = _link_tail(path, pending, identity_key, budget, deadline)
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        if not outcome:
            continue
        key, conflicts, samples = outcome
        rejected.update(conflicts)
        for at, remaining, observed_reset, has_usage in samples:
            if not since <= at <= end:
                continue
            # A different valid week can veto a link even without usage.
            # Only positive last-turn usage can establish one.
            if abs(observed_reset-reset) > RESET_JITTER:
                rejected.add(key)
                break
            if has_usage:
                found.setdefault(key, set()).add((at, remaining, observed_reset))
    return {key: _observations(sorted(rows)[-LINK_SAMPLES:])
            for key, rows in found.items() if key not in rejected}
