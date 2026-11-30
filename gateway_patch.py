"""Offline exact-build maintenance; never fetch, compile, launch or restart a host.

Maintenance for a NEW build is deliberately a reviewed code change:
1. Obtain the exact upstream build/source through a separately verified source.
2. Audit/port the reported-only source patch, test upstream usage and missing
   usage fallback in an isolated development environment (not this worker).
3. Build a delta with gateway_delta.build_patch; use verify_patch/CLI verify to
   check reconstruction. Neither operation certifies source or token semantics.
4. Review/add its package digest and exact build pair to TRUSTED_PATCHES, then
   deliver code and package through the existing trusted release process.
Dropping a file or receipt into gateway-patches never grants it execution trust.
--check is offline/read-only and does not certify the currently running process.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re
import secrets
import threading
import time
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parent
TARGET = Path('C:/Program Files/OpenCodex/ocx.exe')
CONTRACT = 'reported-only-v1'
# Repository-bundled local candidate, NOT an upstream signature. This pins the
# existing artifact; trust in this module/release distribution remains required.
# Never populate this table from a downloaded manifest or an on-disk receipt.
TRUSTED_PATCHES = {
    '2414730e1aa40333a5233c99d5aea42a85e7e48ee54e64c021c9be99fd298fe9': {
        'version': '2.100.10',
        'baseSHA256': 'b888b657cbdccd7425f88dfcd7f86d27a0f241ed2a2b4cd394b597a27a38ad6c',
        'targetSHA256': 'bb2aa2801052865afa33d0f0c034830b51936a72f5ad8d90ee19c5c35ebd0392',
        'telemetryContract': CONTRACT,
    },
}
_LOCK = threading.Lock()


@contextmanager
def process_lock(target):
    """Serialize CLI and heartbeat workers without leaving stale lock files."""
    import ctypes
    from ctypes import wintypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = [wintypes.HANDLE]
    api.CloseHandle.argtypes = [wintypes.HANDLE]
    name = hashlib.sha256(str(Path(target).resolve()).casefold().encode()).hexdigest()
    handle = api.CreateMutexW(None, False, 'Local\\CodexGatewayPatch-' + name)
    if not handle:
        raise OSError('patch-mutex-unavailable')
    acquired = False
    try:
        result = api.WaitForSingleObject(handle, 0)
        if result == 0xFFFFFFFF:
            raise OSError('patch-mutex-wait-failed')
        acquired = result in (0, 0x80)
        yield acquired
    finally:
        if acquired: api.ReleaseMutex(handle)
        api.CloseHandle(handle)


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_json(path):
    with Path(path).open('rb') as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError('oversized-state')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('invalid-state')
    return value


def save(path, value):
    from sidebar_modules import atomic_json
    atomic_json(Path(path), value)


def trusted_package(manifest):
    """Return the independently pinned container hash; never trust self claims."""
    matches = [sha for sha, entry in TRUSTED_PATCHES.items()
               if all(manifest.get(k) == v for k, v in entry.items())]
    if len(matches) != 1:
        raise ValueError('unapproved-or-ambiguous-patch')
    return matches[0]


def patch_catalog(folder):
    from gateway_delta import inspect_patch, package_digest
    accepted, rejected = [], []
    files = sorted(Path(folder).glob('*.ocxpatch'))
    if len(files) > 32:
        raise ValueError('too-many-patches')
    for path in files:
        try:
            if path.is_symlink() or not path.is_file():
                raise ValueError('patch-is-not-regular-file')
            sha = package_digest(path)
            if sha not in TRUSTED_PATCHES:
                raise ValueError('unapproved-package-sha256')
            manifest = inspect_patch(path, expected_package_sha256=sha)
            if trusted_package(manifest) != sha:
                raise ValueError('approved-manifest-mismatch')
            accepted.append((path, manifest))
        except (OSError, ValueError) as exc:
            # One stray/untrusted file must not hide a valid compatible package.
            rejected.append({'file': path.name, 'reason': str(exc) if isinstance(exc, ValueError)
                             else type(exc).__name__})
    return accepted, rejected


def select_patch(entries, installed):
    matches = [(path, manifest, installed == manifest['targetSHA256'])
               for path, manifest in entries
               if installed in (manifest['baseSHA256'], manifest['targetSHA256'])]
    # Identical duplicates are harmless; different matching build pairs are not.
    matches = list({trusted_package(m): (p, m, done) for p, m, done in matches}.values())
    if len(matches) > 1:
        raise ValueError('ambiguous-base-build')
    return matches[0] if matches else None


def choose_patch(folder, installed):
    return select_patch(patch_catalog(folder)[0], installed)


def check_compatibility(root=ROOT, target=TARGET):
    """Offline status with a full reconstruction check, no writes or execution.

    patch-ready means bytes are compatible, not idle/permission/runtime ready.
    A matching on-disk executable is not proof of the running process or of
    upstream in-flight token availability. Keep those uncertainties explicit.
    """
    from gateway_delta import verify_patch
    root, target = Path(root), Path(target)
    result = {'state': 'target-missing', 'checkedAt': time.time(),
              'telemetryContract': CONTRACT, 'runtime': 'not-checked',
              'liveTokens': 'not-verified', 'missingUsagePolicy': 'previous-completed',
              'estimationAllowed': False}
    if target.is_symlink():
        raise ValueError('target-is-symlink')
    if not target.exists():
        return result
    installed = digest(target)
    entries, rejected = patch_catalog(root/'gateway-patches')
    result.update(installedSHA256=installed, rejectedPatches=rejected,
                  supportedBuilds=[{**entry, 'packageSHA256': sha}
                                   for sha, entry in TRUSTED_PATCHES.items()])
    match = select_patch(entries, installed)
    if match is None:
        result.update(state='awaiting-compatible-patch', nextAction='review-new-exact-build')
    else:
        path, manifest, already = match
        sha = trusted_package(manifest)
        if not already:
            verified = verify_patch(target, path, expected_package_sha256=sha)
            if verified != manifest:
                raise ValueError('patch-changed-during-check')
        result.update(state='patched-on-disk' if already else 'patch-ready',
                      version=manifest['version'], packageSHA256=sha,
                      baseSHA256=manifest['baseSHA256'], targetSHA256=manifest['targetSHA256'],
                      nextAction='verify-after-normal-start' if already else 'opt-in-idle-install')
    if digest(target) != installed:
        raise ValueError('target-changed-during-check')
    return result


def quiet(state):
    return type(state.get('activeTurnCount')) is int and state['activeTurnCount'] == 0 and state.get('isDraining') is False


def memory():
    from sidebar_activity import read_local
    return read_local('/api/system/memory')


def activity():
    from sidebar_activity import read_local
    return read_local('/api/system/provider-activity')


def verified_running(record):
    """GET-only confirmation of a normal restart; absence is never a rollback signal."""
    old_pid = record.get('oldPid')
    if type(old_pid) is not int or old_pid <= 0:
        return None
    try:
        live = activity()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return None
    if (isinstance(live, dict) and type(live.get('pid')) is int and live['pid'] > 0
            and live['pid'] != old_pid and live.get('source') == 'provider-activity'
            and live.get('telemetryContract') == CONTRACT and live.get('supportsLive') is True):
        return live['pid']
    return None


def observed_record(record):
    record = dict(record)
    # Legacy journals omitted the contract; the exact approved build pair still
    # has to exist in this release. A journal cannot grant support to a new build.
    trusted_package({**record, 'telemetryContract':record.get('telemetryContract', CONTRACT)})
    pid = verified_running(record)
    record.update(state='active' if pid is not None else 'awaiting-normal-restart', checkedAt=time.time(),
                  telemetryContract=CONTRACT,
                  runtime='contract-observed' if pid is not None else 'not-confirmed',
                  liveTokens='not-verified', missingUsagePolicy='previous-completed', estimationAllowed=False)
    record.pop('error', None)
    if pid is not None:
        record['pid'] = pid
    else:
        record.pop('pid', None)
    return record


def validate_candidate(path, manifest):
    """Validate an approved exact build without executing even --version.

    Environment-variable filtering is not a sandbox. Version and behavioral
    checks belong to isolated maintainer validation, not runtime maintenance.
    """
    trusted_package(manifest)
    if digest(path) != manifest['targetSHA256']:
        raise ValueError('candidate-hash-mismatch')


def previous_record(journal):
    try:
        return read_json(journal)
    except FileNotFoundError:
        return {}


def transaction_paths(record, target):
    """Never recover through an arbitrary path copied into the journal."""
    if record.get('target') != str(target.resolve()):
        raise ValueError('transaction-target-mismatch')
    for field in ('baseSHA256', 'targetSHA256'):
        if not re.fullmatch(r'[0-9a-f]{64}', record.get(field, '')):
            raise ValueError('invalid-transaction-hash')
    paths = []
    for field, prefix in (('backup', 'ocx.before-telemetry-'), ('stage', 'ocx.telemetry-stage-')):
        path = Path(record[field])
        if (path.parent.resolve() != target.parent.resolve() or path.is_symlink()
                or not re.fullmatch(re.escape(prefix) + r'[0-9a-f]{12}\.exe', path.name)
                or (path.exists() and not path.is_file())):
            raise ValueError('invalid-transaction-path')
        paths.append(path)
    return paths


def recover_transaction(journal, target, record):
    """Restore only a missing launch path; never roll back an existing executable."""
    if not record.get('stage'):
        return None
    backup, stage = transaction_paths(record, target)
    if not target.exists():
        if record.get('state') != 'prepared':
            raise RuntimeError('recovery-needs-confirmed-transaction')
        trusted_package({**record, 'telemetryContract': record.get('telemetryContract', CONTRACT)})
        if not backup.exists() or digest(backup) != record['baseSHA256']:
            raise RuntimeError('recovery-needs-exact-backup')
        backup.rename(target)
        record.update(state='recovered-original', checkedAt=time.time())
        save(journal, record)
        # Retain the verified stage too; recovery never discards its last material.
        return record
    installed = digest(target)
    if installed == record['targetSHA256']:
        record = observed_record(record)
        save(journal, record)
        return record
    if installed == record['baseSHA256'] and record.get('state') == 'prepared':
        record.update(state='recovered-original', checkedAt=time.time())
        save(journal, record)
        return record
    # An official update is authoritative. Keep old rollback files, then match it anew.
    return None


def install_once(root=ROOT, target=TARGET):
    with process_lock(target) as acquired:
        if not acquired:
            return {'state':'busy'}
        return _install_locked(root, target)


def _install_locked(root=ROOT, target=TARGET):
    """A missing compatible delta is a normal state, not a reason to downgrade."""
    from gateway_delta import apply_patch
    root, target = Path(root), Path(target)
    journal = root/'gateway-patch-status.json'
    if not _LOCK.acquire(blocking=False):
        return {'state':'busy'}
    try:
        if target.is_symlink():
            raise ValueError('target-is-symlink')
        previous = previous_record(journal)
        if previous.get('state') == 'permission-required':
            # Preserve a prepared rename transaction across permission backoff.
            previous['state'] = previous.pop('permissionPreviousState', 'error')
        recovered = recover_transaction(journal, target, previous)
        if recovered is not None:
            return recovered
        installed = digest(target)
        match = choose_patch(root/'gateway-patches', installed)
        if not match:
            result = {**previous, 'state':'awaiting-compatible-patch', 'installedSHA256':installed,
                      'checkedAt':time.time(), 'runtime':'not-checked',
                      'missingUsagePolicy':'previous-completed', 'estimationAllowed':False}
            result.pop('pid', None)
            save(journal, result)
            return result
        patch, manifest, already = match
        package_sha = trusted_package(manifest)
        record = {'version':manifest['version'], 'baseSHA256':manifest['baseSHA256'],
                  'targetSHA256':manifest['targetSHA256'], 'checkedAt':time.time(),
                  'telemetryContract':CONTRACT, 'packageSHA256':package_sha}
        if already:
            if previous.get('targetSHA256') == manifest['targetSHA256']:
                record = {**previous, **record}
            record = observed_record(record)
            save(journal, record)
            return record
        # Reconstruct only after three idle readings from the same process.
        state = memory()
        old_pid = state['pid']
        if type(old_pid) is not int or old_pid <= 0:
            raise ValueError('invalid-runtime-pid')
        for attempt in range(3):
            if state.get('pid') != old_pid or not quiet(state):
                record['state'] = 'deferred-active-requests'
                save(journal, record)
                return record
            if attempt < 2:
                time.sleep(1)
                state = memory()
        stage = target.with_name('ocx.telemetry-stage-' + secrets.token_hex(6) + '.exe')
        backup = target.with_name('ocx.before-telemetry-' + secrets.token_hex(6) + '.exe')
        prepared = False
        try:
            actual = apply_patch(target, patch, stage, expected_package_sha256=package_sha)
            if any(actual.get(k) != manifest[k] for k in ('version', 'baseSHA256', 'targetSHA256', 'telemetryContract')):
                raise ValueError('patch-changed-during-install')
            validate_candidate(stage, manifest)
            state = memory()
            if state.get('pid') != old_pid or not quiet(state) or digest(target) != installed:
                record['state'] = 'deferred-runtime-changed'
                save(journal, record)
                return record
            if digest(stage) != manifest['targetSHA256']:
                raise ValueError('candidate-changed-before-replacement')
            record.update(state='prepared', oldPid=old_pid, target=str(target.resolve()),
                          backup=str(backup.resolve()), stage=str(stage.resolve()))
            save(journal, record)
            prepared = True
            target.rename(backup)
            try:
                # An official updater may have raced the preceding read.
                if digest(backup) != installed:
                    raise RuntimeError('base-changed-during-replacement')
                stage.rename(target)
                if digest(target) != manifest['targetSHA256']:
                    raise RuntimeError('installed-candidate-changed')
            except Exception:
                if not target.exists():
                    backup.rename(target)
                raise
            record['state'] = 'awaiting-normal-restart'
            save(journal, record)
            return record
        finally:
            # Once journaled, keep every rollback material even if a rename/save fails.
            if not prepared and stage.exists():
                stage.unlink()
    finally:
        _LOCK.release()


class PatchMaintenance:
    """Reuse heartbeat: cheap stats plus one read-only GET/minute while observed.

    pending_hash remains set for BOTH awaiting-normal-restart and active, so
    checkedAt is a current capability observation, not a six-hour install check.
    A changed disk signature must revalidate exact bytes before observing again.
    """
    def __init__(self, root=ROOT, target=TARGET):
        self.root, self.target = Path(root), Path(target)
        self.next_check = 0
        self.busy = False
        self.signature = None
        self.retry_at = 0
        self.pending_hash = None
        self.permission_required = False

    def disk_signature(self):
        try:
            executable = self.target.stat()
            identity = (executable.st_mtime_ns, executable.st_size,
                        executable.st_ctime_ns, executable.st_dev, executable.st_ino)
        except FileNotFoundError:
            # A crash between renames needs the worker even without ocx.exe.
            identity = None
        files = sorted((self.root/'gateway-patches').glob('*.ocxpatch'))
        if len(files) > 32:
            raise ValueError('too-many-patches')
        return identity, tuple((p.name,p.stat().st_mtime_ns,p.stat().st_size) for p in files)

    def tick(self, enabled):
        now = time.monotonic()
        if (not enabled or self.busy or now < self.next_check
                or (self.permission_required and now < self.retry_at)):
            return
        self.next_check = now + 60
        try:
            config = read_json(self.root/'gateway-patch-config.json')
            if config.get('enabled') is not True:
                return
            signature = self.disk_signature()
        except (OSError, ValueError):
            return
        observe_only = signature == self.signature and self.pending_hash is not None
        if signature == self.signature and now < self.retry_at and not observe_only:
            return
        self.signature, self.busy = signature, True
        def work():
            delay = 600
            try:
                result = None
                if observe_only:
                    # Same disk/artifacts: one GET per heartbeat minute, no rehash/rebuild.
                    with process_lock(self.target) as acquired:
                        if not acquired:
                            result = {'state':'busy'}
                        else:
                            path = self.root/'gateway-patch-status.json'
                            record = previous_record(path)
                            if (record.get('targetSHA256') == self.pending_hash
                                    and record.get('state') in ('awaiting-normal-restart', 'active')):
                                result = observed_record(record)
                                if self.disk_signature() == signature:
                                    save(path, result)
                                else:
                                    # Official updater changed disk during GET;
                                    # do not publish the old build as active.
                                    result = None
                if result is None:
                    result = install_once(self.root, self.target)
                self.permission_required = False
                if result['state'] != 'busy':
                    self.pending_hash = (result.get('targetSHA256') if result['state'] in
                                         ('awaiting-normal-restart', 'active') else None)
                delay = 60 if result['state'].startswith('deferred-') or result['state'] in ('busy', 'recovered-original') else 21600
            except Exception as exc:
                permission_error = isinstance(exc, PermissionError)
                delay = 21600 if permission_error else 600
                self.permission_required = permission_error
                self.pending_hash = None
                # Another CLI may have taken over after install_once released its mutex.
                try:
                    with process_lock(self.target) as acquired:
                        if acquired:
                            path = self.root/'gateway-patch-status.json'
                            record = previous_record(path) or {'state':'error'}
                            if permission_error:
                                if record.get('state') != 'permission-required':
                                    record['permissionPreviousState'] = record.get('state', 'error')
                                record['state'] = 'permission-required'
                            elif record.get('state') == 'active':
                                # A failed maintenance check is not a fresh active
                                # observation, even if an earlier journal said so.
                                record['state'] = 'error'
                                record.pop('pid', None)
                            record['runtime'] = 'not-confirmed'
                            record.update(error=type(exc).__name__, checkedAt=time.time())
                            save(path, record)
                except (OSError, ValueError): pass
            finally:
                self.retry_at = time.monotonic() + delay
                self.busy = False
        try:
            threading.Thread(target=work, name='gateway-patch', daemon=True).start()
        except RuntimeError:
            self.busy = False


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--install', action='store_true', help='install approved exact delta; never restart')
    mode.add_argument('--check', action='store_true', help='offline read-only compatibility check')
    parser.add_argument('--root', type=Path, default=ROOT, help='trusted companion release directory')
    parser.add_argument('--target', type=Path, default=TARGET, help='gateway executable to inspect/install')
    args = parser.parse_args(argv)
    try:
        result = (install_once if args.install else check_compatibility)(args.root, args.target)
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({'state': 'check-failed' if args.check else 'install-failed',
                          'error': type(exc).__name__, 'reason': str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
