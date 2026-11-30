import os
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import gateway_patch as gateway
import gateway_delta as delta


class GatewayPatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.target = self.root/'ocx.exe'
        self.target.write_bytes(b'original')
        self.original = gateway.digest(self.target)
        self.nextfile = self.root/'candidate.exe'
        self.nextfile.write_bytes(b'patched')
        self.patched = gateway.digest(self.nextfile)
        self.manifest = {'version':'2.100.10', 'baseSHA256':self.original,
                         'targetSHA256':self.patched, 'telemetryContract':gateway.CONTRACT}
        self.delta = self.root/'candidate.ocxpatch'
        self.delta.write_bytes(b'fixture')
        self.package_sha = gateway.digest(self.delta)
        self.enterContext(patch.dict(gateway.TRUSTED_PATCHES,
                                    {self.package_sha: self.manifest}, clear=True))
        self.journal = self.root/'gateway-patch-status.json'
        self.http = self.enterContext(patch('http.client.HTTPConnection', side_effect=AssertionError('no HTTP')))
        self.activity = self.enterContext(patch.object(gateway, 'activity', side_effect=RuntimeError('HTTP_404')))
        self.check_version = self.enterContext(patch.object(gateway, 'validate_candidate'))
        self.enterContext(patch.object(gateway.time, 'sleep'))

    @staticmethod
    def idle(pid=11):
        return {'pid':pid,'activeTurnCount':0,'isDraining':False}

    def reconstruct(self, base, delta, output, *, expected_package_sha256):
        self.assertEqual(expected_package_sha256, self.package_sha)
        self.assertEqual(Path(base).read_bytes(), b'original')
        Path(output).write_bytes(b'patched')
        return dict(self.manifest)

    def install(self, states=None, *, matched=True, already=False):
        with patch.object(gateway, 'choose_patch', return_value=(self.delta,self.manifest,already) if matched else None), \
             patch('gateway_delta.apply_patch', side_effect=self.reconstruct) as build, \
             patch.object(gateway, 'memory', side_effect=states if states is not None else [self.idle()]*4):
            result = gateway.install_once(self.root,self.target)
        return result, build

    def prepared(self, *, remove_target=False):
        backup = self.target.with_name('ocx.before-telemetry-123456abcdef.exe')
        stage = self.target.with_name('ocx.telemetry-stage-123456abcdef.exe')
        backup.write_bytes(b'original');stage.write_bytes(b'patched')
        record = {**self.manifest, 'state':'prepared', 'oldPid':11,
                  'target':str(self.target.resolve()), 'backup':str(backup), 'stage':str(stage)}
        gateway.save(self.journal,record)
        if remove_target:self.target.unlink()
        return record,backup,stage

    def test_busy_never_reconstructs_or_launches_candidate(self):
        result,build=self.install([{'pid':11,'activeTurnCount':1,'isDraining':False}])
        self.assertEqual(result['state'],'deferred-active-requests')
        build.assert_not_called();self.check_version.assert_not_called()
        self.assertEqual(self.target.read_bytes(),b'original')

    def test_unknown_official_upgrade_is_not_downgraded(self):
        result,build=self.install([],matched=False)
        self.assertEqual(result['state'],'awaiting-compatible-patch')
        build.assert_not_called();self.check_version.assert_not_called()

    def test_success_waits_for_normal_start_and_preserves_backup(self):
        result,_=self.install()
        self.assertEqual(result['state'],'awaiting-normal-restart')
        self.assertEqual(self.target.read_bytes(),b'patched')
        self.assertEqual(Path(result['backup']).read_bytes(),b'original')
        self.check_version.assert_called_once();self.http.assert_not_called()
        self.assertFalse(hasattr(gateway,'restart'));self.activity.assert_not_called()
        self.assertFalse(list(self.root.glob('ocx.telemetry-stage-*')))

    def test_real_delta_build_and_apply_install_contract(self):
        import gateway_delta
        folder=self.root/'gateway-patches';folder.mkdir()
        manifest=gateway_delta.build_patch(self.target,self.nextfile,folder/'fixture.ocxpatch','2.100.10')
        with patch.dict(gateway.TRUSTED_PATCHES,
                        {gateway.digest(folder/'fixture.ocxpatch'): self.manifest}, clear=True), \
             patch.object(gateway,'memory',side_effect=[self.idle()]*4):
            result=gateway.install_once(self.root,self.target)
        self.assertEqual(gateway.digest(self.target),manifest['targetSHA256'])
        self.assertEqual(result['state'],'awaiting-normal-restart')
        self.assertEqual(gateway.digest(Path(result['backup'])),manifest['baseSHA256'])

    def test_candidate_rejected_before_any_rename(self):
        self.check_version.side_effect=RuntimeError('candidate-version-check-failed')
        with self.assertRaises(RuntimeError):self.install()
        self.assertEqual(self.target.read_bytes(),b'original')
        self.assertFalse(list(self.root.glob('ocx.before-telemetry-*')))
        self.assertFalse(list(self.root.glob('ocx.telemetry-stage-*')))

    def test_delta_manifest_changed_after_selection_is_rejected(self):
        reconstruct=self.reconstruct
        self.reconstruct=lambda *a,**kw:{**reconstruct(*a,**kw),'version':'different'}
        with self.assertRaisesRegex(ValueError,'patch-changed'):self.install()
        self.assertEqual(self.target.read_bytes(),b'original');self.check_version.assert_not_called()

    def test_request_arrives_before_replace_defers(self):
        result,_=self.install([self.idle()]*3+[{'pid':11,'activeTurnCount':1,'isDraining':False}])
        self.assertEqual(result['state'],'deferred-runtime-changed')
        self.assertEqual(self.target.read_bytes(),b'original')

    def test_runtime_change_during_idle_defers(self):
        result,build=self.install([self.idle(),self.idle(12)])
        self.assertEqual(result['state'],'deferred-active-requests');build.assert_not_called()

    def test_already_patched_unknown_runtime_keeps_waiting_without_rollback(self):
        result,_=self.install()
        with patch.object(gateway,'memory',side_effect=AssertionError('no probe')):
            again=gateway.install_once(self.root,self.target)
        self.assertEqual(again['state'],'awaiting-normal-restart')
        self.assertEqual(again['backup'],result['backup']);self.assertEqual(self.target.read_bytes(),b'patched')

    def test_normal_new_pid_with_contract_marks_active_and_preserves_metadata(self):
        original,_=self.install()
        self.activity.side_effect=None
        self.activity.return_value={'pid':22,'source':'provider-activity',
                                    'telemetryContract':gateway.CONTRACT,'supportsLive':True}
        result=gateway.install_once(self.root,self.target)
        self.assertEqual(result['state'],'active');self.assertEqual(result['pid'],22)
        for key in ('backup','stage','target','oldPid','baseSHA256','targetSHA256'):
            self.assertEqual(result[key],original[key])
        self.http.assert_not_called()

    def test_same_pid_invalid_pid_wrong_source_contract_or_missing_old_pid_stays_waiting(self):
        valid={'pid':22,'source':'provider-activity','telemetryContract':gateway.CONTRACT,'supportsLive':True}
        variants=[{**valid,'pid':value} for value in (11,0,-1,True,'22',None)]
        variants += [{**valid,'source':'api/logs'},{**valid,'telemetryContract':'estimated'},
                     {**valid,'supportsLive':False},None]
        self.activity.side_effect=None
        for live in variants:
            with self.subTest(live=live):
                self.activity.return_value=live
                self.assertIsNone(gateway.verified_running({'oldPid':11}))
        self.activity.return_value=valid
        self.assertIsNone(gateway.verified_running({}))

    def test_already_branch_get_confirms_new_process_and_keeps_legacy_backup(self):
        self.target.write_bytes(b'patched')
        gateway.save(self.journal,{**self.manifest,'oldPid':11,'backup':'retained-backup'})
        self.activity.side_effect=None
        self.activity.return_value={'pid':22,'source':'provider-activity',
                                    'telemetryContract':gateway.CONTRACT,'supportsLive':True}
        result,_=self.install([],already=True)
        self.assertEqual(result['state'],'active');self.assertEqual(result['backup'],'retained-backup')

    def test_missing_target_recovers_exact_backup_before_delta_lookup(self):
        _,backup,stage=self.prepared(remove_target=True)
        with patch.object(gateway,'choose_patch',side_effect=AssertionError('no delta lookup')):
            result=gateway.install_once(self.root,self.target)
        self.assertEqual(result['state'],'recovered-original')
        self.assertEqual(self.target.read_bytes(),b'original');self.assertTrue(stage.exists())
        self.assertFalse(backup.exists())

    def test_prepared_before_first_rename_recovers_without_installing(self):
        _,backup,stage=self.prepared()
        result=gateway.install_once(self.root,self.target)
        self.assertEqual(result['state'],'recovered-original')
        self.assertEqual(self.target.read_bytes(),b'original')
        self.assertTrue(backup.exists());self.assertTrue(stage.exists())

    def test_missing_target_wrong_backup_is_never_restored(self):
        _,backup,stage=self.prepared(remove_target=True);backup.write_bytes(b'unknown')
        with self.assertRaisesRegex(RuntimeError,'exact-backup'):gateway.install_once(self.root,self.target)
        self.assertFalse(self.target.exists());self.assertTrue(stage.exists())
        self.assertEqual(backup.read_bytes(),b'unknown')

    def test_missing_file_after_completed_install_is_not_assumed_failed_transaction(self):
        record,backup,stage=self.prepared(remove_target=True)
        record['state']='awaiting-normal-restart';gateway.save(self.journal,record)
        with self.assertRaisesRegex(RuntimeError,'confirmed-transaction'):
            gateway.install_once(self.root,self.target)
        self.assertFalse(self.target.exists());self.assertTrue(backup.exists());self.assertTrue(stage.exists())

    def test_recovery_rejects_out_of_directory_backup(self):
        record,backup,stage=self.prepared(remove_target=True)
        record['backup']=str(self.root.parent/backup.name);gateway.save(self.journal,record)
        with self.assertRaisesRegex(ValueError,'transaction-path'):gateway.install_once(self.root,self.target)
        self.assertTrue(backup.exists());self.assertTrue(stage.exists())

    def test_failed_install_and_restore_keep_material_then_recover(self):
        original_rename=Path.rename
        def fail_moves(path,destination):
            if path.name.startswith(('ocx.telemetry-stage-','ocx.before-telemetry-')):raise PermissionError('injected')
            return original_rename(path,destination)
        with patch.object(Path,'rename',fail_moves),self.assertRaises(PermissionError):self.install()
        record=gateway.read_json(self.journal)
        self.assertFalse(self.target.exists())
        self.assertEqual(Path(record['backup']).read_bytes(),b'original')
        self.assertEqual(Path(record['stage']).read_bytes(),b'patched')
        self.assertEqual(gateway.install_once(self.root,self.target)['state'],'recovered-original')

    def test_install_rename_failure_restores_original_and_keeps_stage(self):
        original_rename=Path.rename
        def fail_stage(path,destination):
            if path.name.startswith('ocx.telemetry-stage-'):raise PermissionError('injected')
            return original_rename(path,destination)
        with patch.object(Path,'rename',fail_stage),self.assertRaises(PermissionError):self.install()
        record=gateway.read_json(self.journal)
        self.assertEqual(self.target.read_bytes(),b'original');self.assertTrue(Path(record['stage']).exists())

    def test_failed_final_journal_write_recovers_without_rollback(self):
        real_save=gateway.save
        def fail_final(path,record):
            if record['state']=='awaiting-normal-restart':raise OSError('injected')
            real_save(path,record)
        with patch.object(gateway,'save',side_effect=fail_final),self.assertRaises(OSError):self.install()
        self.assertEqual(gateway.read_json(self.journal)['state'],'prepared')
        self.assertEqual(self.target.read_bytes(),b'patched')
        result=gateway.install_once(self.root,self.target)
        self.assertEqual(result['state'],'awaiting-normal-restart');self.assertTrue(Path(result['backup']).exists())

    def test_new_official_file_is_not_rolled_back_by_old_journal(self):
        _,backup,stage=self.prepared();self.target.write_bytes(b'new-official')
        result,_=self.install([],matched=False)
        self.assertEqual(result['state'],'awaiting-compatible-patch')
        self.assertEqual(self.target.read_bytes(),b'new-official')
        self.assertTrue(backup.exists());self.assertTrue(stage.exists())

    def run_tick_inline(self,manager):
        with patch.object(gateway.threading,'Thread',side_effect=lambda **kw:Mock(start=kw['target'])):
            manager.tick(True)

    def test_worker_error_preserves_transaction_and_backup(self):
        record,backup,stage=self.prepared()
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',side_effect=OSError('injected')), \
             patch.object(gateway.time,'monotonic',return_value=100):self.run_tick_inline(manager)
        saved=gateway.read_json(self.journal)
        self.assertEqual(saved['backup'],record['backup']);self.assertEqual(saved['stage'],record['stage'])
        self.assertEqual(saved['state'],'prepared');self.assertEqual(saved['error'],'OSError')
        self.assertTrue(backup.exists());self.assertTrue(stage.exists());self.assertFalse(manager.busy)
        self.assertEqual(manager.retry_at,700);self.assertFalse(manager.permission_required)

    def test_worker_permission_error_preserves_metadata_and_backs_off_six_hours(self):
        record,backup,stage=self.prepared()
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        manager.pending_hash=record['targetSHA256']
        with patch.object(gateway,'install_once',side_effect=PermissionError('denied')), \
             patch.object(gateway.time,'monotonic',return_value=100):self.run_tick_inline(manager)
        saved=gateway.read_json(self.journal)
        self.assertEqual(saved['state'],'permission-required')
        self.assertEqual(saved['permissionPreviousState'],'prepared')
        self.assertEqual(saved['error'],'PermissionError')
        for key in ('backup','stage','target','baseSHA256','targetSHA256','oldPid'):
            self.assertEqual(saved[key],record[key])
        self.assertTrue(backup.exists());self.assertTrue(stage.exists())
        self.assertEqual(manager.retry_at,21700);self.assertFalse(manager.busy)
        self.assertIsNone(manager.pending_hash)
        # Neither an enabled toggle nor changed executable metadata bypasses the delay.
        self.target.write_bytes(b'changed-stat')
        for now in (161,1000,21699):
            with patch.object(gateway.time,'monotonic',return_value=now), \
                 patch.object(gateway.threading,'Thread') as thread:
                manager.tick(True);thread.assert_not_called()
        with patch.object(gateway.time,'monotonic',return_value=21700), \
             patch.object(gateway,'install_once',return_value={'state':'awaiting-compatible-patch'}) as install:
            self.run_tick_inline(manager)
        install.assert_called_once();self.assertFalse(manager.permission_required)

    def test_permission_status_retains_prepared_transaction_for_later_recovery(self):
        record,backup,stage=self.prepared(remove_target=True)
        record.update(state='permission-required',permissionPreviousState='prepared',error='PermissionError')
        gateway.save(self.journal,record)
        result=gateway.install_once(self.root,self.target)
        self.assertEqual(result['state'],'recovered-original')
        self.assertEqual(result['backup'],str(backup));self.assertEqual(result['stage'],str(stage))
        self.assertEqual(self.target.read_bytes(),b'original');self.assertTrue(stage.exists())

    def test_heartbeat_recovers_when_executable_missing(self):
        self.prepared(remove_target=True);gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        self.run_tick_inline(gateway.PatchMaintenance(self.root,self.target))
        self.assertEqual(self.target.read_bytes(),b'original')
        self.assertEqual(gateway.read_json(self.journal)['state'],'recovered-original')

    def test_pending_heartbeat_confirms_with_get_without_rehash_or_reinstall(self):
        record,_,_=self.prepared()
        self.target.write_bytes(b'patched');record['state']='awaiting-normal-restart'
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',return_value=record):self.run_tick_inline(manager)
        manager.next_check=0
        self.activity.side_effect=None
        self.activity.return_value={'pid':22,'source':'provider-activity',
                                    'telemetryContract':gateway.CONTRACT,'supportsLive':True}
        with patch.object(gateway,'digest',side_effect=AssertionError('no hash')), \
             patch.object(gateway,'install_once',side_effect=AssertionError('no reinstall')):
            self.run_tick_inline(manager)
        result=gateway.read_json(self.journal)
        self.assertEqual(result['state'],'active');self.assertEqual(result['backup'],record['backup'])
        self.assertEqual(manager.pending_hash,record['targetSHA256'])

    def test_active_heartbeat_refreshes_checked_at_each_minute_without_hash_or_apply(self):
        from runtime_health import StateFile, gateway_health
        record,_,_=self.prepared()
        self.target.write_bytes(b'patched')
        record.update(state='active',pid=22,checkedAt=1000)
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway.time,'monotonic',return_value=100), \
             patch.object(gateway,'install_once',return_value=record):self.run_tick_inline(manager)
        self.activity.side_effect=None
        self.activity.return_value={'pid':22,'source':'provider-activity',
                                    'telemetryContract':gateway.CONTRACT,'supportsLive':True}
        with patch.object(gateway,'digest',side_effect=AssertionError('no hash')), \
             patch.object(gateway,'install_once',side_effect=AssertionError('no reinstall')), \
             patch.object(delta,'apply_patch',side_effect=AssertionError('no apply')):
            for now in (160,220,280):
                with patch.object(gateway.time,'monotonic',return_value=now), \
                     patch.object(gateway.time,'time',return_value=now+1000):
                    self.run_tick_inline(manager)
                    self.run_tick_inline(manager)  # Same minute must not probe again.
                result=gateway.read_json(self.journal)
                self.assertEqual(result['checkedAt'],now+1000)
                self.assertEqual(result['state'],'active')
                self.assertEqual(result['runtime'],'contract-observed')
                self.assertEqual(gateway_health(StateFile(result),now+1059,alive=lambda _:True)['state'],'active')
        self.assertEqual(self.activity.call_count,3)
        self.assertEqual(manager.pending_hash,record['targetSHA256'])

    def test_active_heartbeat_missing_or_incompatible_endpoint_drops_active_then_recovers(self):
        record,_,_=self.prepared()
        self.target.write_bytes(b'patched');record.update(state='active',pid=22,checkedAt=1)
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',return_value=record):self.run_tick_inline(manager)
        valid={'pid':22,'source':'provider-activity','telemetryContract':gateway.CONTRACT,'supportsLive':True}
        self.activity.side_effect=[RuntimeError('HTTP_404'),{**valid,'telemetryContract':'unknown'},
                                   {**valid,'supportsLive':False},valid]
        with patch.object(gateway,'digest',side_effect=AssertionError('no hash')), \
             patch.object(gateway,'install_once',side_effect=AssertionError('no reinstall')):
            for expected in ('awaiting-normal-restart',)*3+('active',):
                manager.next_check=0
                self.run_tick_inline(manager)
                result=gateway.read_json(self.journal)
                self.assertEqual(result['state'],expected)
                self.assertEqual('pid' in result,expected=='active')

    def test_unknown_disk_upgrade_invalidates_active_observation(self):
        record,_,_=self.prepared()
        self.target.write_bytes(b'patched');record.update(state='active',pid=22)
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',return_value=record):self.run_tick_inline(manager)
        self.target.write_bytes(b'unknown-new-official-build')
        manager.next_check=0
        with patch.object(gateway,'memory',side_effect=AssertionError('no install')):
            self.run_tick_inline(manager)
        result=gateway.read_json(self.journal)
        self.assertEqual(result['state'],'awaiting-compatible-patch')
        self.assertNotIn('pid',result)
        self.assertIsNone(manager.pending_hash)
        self.activity.assert_not_called()

    def test_failed_revalidation_cannot_refresh_old_active_status_as_success(self):
        record,_,_=self.prepared()
        record.update(state='active',pid=22,checkedAt=1)
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',side_effect=ValueError('untrusted')):
            self.run_tick_inline(manager)
        result=gateway.read_json(self.journal)
        self.assertEqual(result['state'],'error')
        self.assertNotIn('pid',result)
        self.assertIsNone(manager.pending_hash)

    def test_official_update_during_active_get_is_revalidated_before_publishing(self):
        record,_,_=self.prepared()
        self.target.write_bytes(b'patched');record.update(state='active',pid=22,checkedAt=1)
        gateway.save(self.journal,record)
        gateway.save(self.root/'gateway-patch-config.json',{'enabled':True})
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once',return_value=record):self.run_tick_inline(manager)
        def old_runtime():
            self.target.write_bytes(b'unknown update during GET')
            return {'pid':22,'source':'provider-activity','telemetryContract':gateway.CONTRACT,'supportsLive':True}
        self.activity.side_effect=old_runtime
        manager.next_check=0
        self.run_tick_inline(manager)
        result=gateway.read_json(self.journal)
        self.assertEqual(result['state'],'awaiting-compatible-patch')
        self.assertNotIn('pid',result)
        self.assertIsNone(manager.pending_hash)

    def test_unapproved_journal_cannot_claim_active_even_with_matching_endpoint(self):
        record,_,_=self.prepared()
        self.activity.side_effect=None
        self.activity.return_value={'pid':22,'source':'provider-activity',
                                    'telemetryContract':gateway.CONTRACT,'supportsLive':True}
        with patch.dict(gateway.TRUSTED_PATCHES,{},clear=True), \
             self.assertRaisesRegex(ValueError,'unapproved'):
            gateway.observed_record(record)
        self.activity.assert_not_called()

    @unittest.skipUnless(os.name=='nt','Windows named mutex')
    def test_process_lock_excludes_another_process_and_releases(self):
        code=('import sys; from pathlib import Path; import gateway_patch as g; '
              'lock=g.process_lock(Path(sys.argv[1])); held=lock.__enter__(); '
              'print(held); lock.__exit__(None,None,None)')
        def child():
            return subprocess.run([sys.executable,'-B','-c',code,str(self.target)],
                                  cwd=Path(gateway.__file__).parent,capture_output=True,text=True,
                                  timeout=10,creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()
        with gateway.process_lock(self.target) as held:
            self.assertTrue(held);self.assertEqual(child(),'False')
        self.assertEqual(child(),'True')

    def test_toggle_off_does_not_touch_gateway(self):
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway,'install_once') as install:
            manager.tick(False);self.assertEqual(manager.next_check,0);install.assert_not_called()

    def test_no_opt_in_does_not_start_worker(self):
        manager=gateway.PatchMaintenance(self.root,self.target)
        with patch.object(gateway.threading,'Thread') as thread:manager.tick(True);thread.assert_not_called()


class CandidateValidationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'candidate.exe'
        self.path.write_bytes(b'candidate')
        self.manifest = {'version':'next-fixture', 'baseSHA256':'a'*64,
                         'targetSHA256':gateway.digest(self.path), 'telemetryContract':gateway.CONTRACT}
        self.enterContext(patch.dict(gateway.TRUSTED_PATCHES, {'b'*64:self.manifest}, clear=True))
        self.process = self.enterContext(patch('subprocess.run', side_effect=AssertionError('no execution')))

    def test_approved_exact_candidate_is_checked_without_launch(self):
        gateway.validate_candidate(self.path, self.manifest)
        self.process.assert_not_called()

    def test_wrong_bytes_rejected_without_launch(self):
        self.path.write_bytes(b'wrong')
        with self.assertRaisesRegex(ValueError, 'candidate-hash'):
            gateway.validate_candidate(self.path, self.manifest)

    def test_self_reported_hash_and_contract_cannot_approve_unknown_candidate(self):
        self.path.write_bytes(b'foreign')
        manifest = {**self.manifest, 'targetSHA256':gateway.digest(self.path)}
        with self.assertRaisesRegex(ValueError, 'unapproved'):
            gateway.validate_candidate(self.path, manifest)


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root/'gateway-patches'
        self.folder.mkdir()
        self.base, self.candidate = self.root/'base.exe', self.root/'candidate.exe'
        self.base.write_bytes(b'original fixture')
        self.candidate.write_bytes(b'candidate fixture')
        self.package = self.folder/'fixture.ocxpatch'
        self.manifest = delta.build_patch(self.base, self.candidate, self.package, 'next-fixture')
        self.sha = delta.package_digest(self.package)
        self.entry = {k:self.manifest[k] for k in ('version','baseSHA256','targetSHA256','telemetryContract')}
        self.enterContext(patch.dict(gateway.TRUSTED_PATCHES, {self.sha:self.entry}, clear=True))
        self.enterContext(patch('http.client.HTTPConnection', side_effect=AssertionError('no network')))

    def files(self):
        return {str(p.relative_to(self.root)):p.read_bytes() for p in self.root.rglob('*') if p.is_file()}

    def test_check_verifies_full_reconstruction_without_writes_execution_or_runtime(self):
        before = self.files()
        with patch('subprocess.run', side_effect=AssertionError('no process')), \
             patch.object(gateway, 'memory', side_effect=AssertionError('no runtime')), \
             patch.object(delta, 'verify_patch', wraps=delta.verify_patch) as verify:
            result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'patch-ready')
        self.assertEqual(result['packageSHA256'], self.sha)
        self.assertEqual(result['runtime'], 'not-checked')
        self.assertEqual(result['liveTokens'], 'not-verified')
        self.assertFalse(result['estimationAllowed'])
        verify.assert_called_once_with(self.base, self.package, expected_package_sha256=self.sha)
        self.assertEqual(before, self.files())

    def test_patched_on_disk_does_not_claim_running_or_live_tokens(self):
        result = gateway.check_compatibility(self.root, self.candidate)
        self.assertEqual(result['state'], 'patched-on-disk')
        self.assertEqual(result['runtime'], 'not-checked')
        self.assertEqual(result['liveTokens'], 'not-verified')

    def test_same_version_unknown_bytes_and_missing_file_are_safe(self):
        self.base.write_bytes(b'different build of same version')
        before = self.files()
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')
        self.assertEqual(result['missingUsagePolicy'], 'previous-completed')
        self.assertEqual(before, self.files())
        self.assertEqual(gateway.check_compatibility(self.root, self.root/'missing.exe')['state'], 'target-missing')

    def test_unapproved_package_cannot_self_authorize(self):
        with patch.dict(gateway.TRUSTED_PATCHES, {}, clear=True), \
             patch.object(delta, '_inflate', side_effect=AssertionError('must not decode untrusted package')):
            result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')
        self.assertEqual(result['rejectedPatches'][0]['reason'], 'unapproved-package-sha256')

    def test_malformed_untrusted_package_does_not_block_approved_package(self):
        (self.folder/'aaa.ocxpatch').write_bytes(b'broken')
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'patch-ready')
        self.assertEqual(len(result['rejectedPatches']), 1)

    def test_tampered_package_not_selected(self):
        self.package.write_bytes(self.package.read_bytes()+b'tampered')
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')

    def test_package_swap_between_fingerprint_and_decode_fails_closed(self):
        real_digest = delta.package_digest
        def swap(path):
            sha = real_digest(path)
            path.write_bytes(path.read_bytes()+b'changed')
            return sha
        with patch.object(delta, 'package_digest', side_effect=swap):
            result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')
        self.assertTrue(result['rejectedPatches'])

    def test_wrong_registered_pair_is_not_silently_accepted(self):
        gateway.TRUSTED_PATCHES[self.sha] = {**self.entry, 'targetSHA256':'0'*64}
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')
        self.assertTrue(result['rejectedPatches'])

    def test_known_build_without_local_package_is_not_installable(self):
        self.package.unlink()
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-compatible-patch')
        self.assertEqual(result['supportedBuilds'][0]['packageSHA256'], self.sha)

    def test_new_reviewed_build_pair_can_be_added_without_version_specific_logic(self):
        self.base.write_bytes(b'new official fixture')
        self.candidate.write_bytes(b'new reported-only fixture')
        other = self.folder/'future-fixture.ocxpatch'
        manifest = delta.build_patch(self.base, self.candidate, other, 'future-fixture')
        sha = delta.package_digest(other)
        self.assertEqual(gateway.check_compatibility(self.root, self.base)['state'], 'awaiting-compatible-patch')
        gateway.TRUSTED_PATCHES[sha] = {k:manifest[k] for k in self.entry}
        result = gateway.check_compatibility(self.root, self.base)
        self.assertEqual(result['state'], 'patch-ready')
        self.assertEqual(result['version'], 'future-fixture')
        self.assertEqual(result['packageSHA256'], sha)

    def test_conflicting_approved_targets_are_ambiguous_and_identical_copies_are_not(self):
        (self.folder/'copy.ocxpatch').write_bytes(self.package.read_bytes())
        self.assertEqual(gateway.check_compatibility(self.root, self.base)['state'], 'patch-ready')
        self.candidate.write_bytes(b'another approved target')
        other = self.folder/'conflict.ocxpatch'
        manifest = delta.build_patch(self.base, self.candidate, other, 'another-fixture')
        gateway.TRUSTED_PATCHES[delta.package_digest(other)] = {k:manifest[k] for k in self.entry}
        with self.assertRaisesRegex(ValueError, 'ambiguous-base'):
            gateway.check_compatibility(self.root, self.base)

    def test_changed_target_during_check_never_reports_ready(self):
        verify = delta.verify_patch
        def change(*args, **kwargs):
            result = verify(*args, **kwargs)
            self.base.write_bytes(b'new official release')
            return result
        with patch.object(delta, 'verify_patch', side_effect=change), \
             self.assertRaisesRegex(ValueError, 'target-changed'):
            gateway.check_compatibility(self.root, self.base)

    def test_real_approved_install_never_executes_candidate_and_keeps_original(self):
        original = self.base.read_bytes()
        with patch.object(gateway, 'memory', return_value=GatewayPatchTests.idle()), \
             patch.object(gateway.time, 'sleep'), \
             patch('subprocess.run', side_effect=AssertionError('no candidate execution')):
            result = gateway.install_once(self.root, self.base)
        self.assertEqual(result['state'], 'awaiting-normal-restart')
        self.assertEqual(result['packageSHA256'], self.sha)
        self.assertEqual(self.base.read_bytes(), self.candidate.read_bytes())
        self.assertEqual(Path(result['backup']).read_bytes(), original)

    def test_package_replaced_after_selection_cannot_reach_install(self):
        original = self.base.read_bytes()
        def idle_and_swap():
            self.package.write_bytes(b'foreign package')
            return GatewayPatchTests.idle()
        with patch.object(gateway, 'memory', side_effect=idle_and_swap), \
             patch.object(gateway.time, 'sleep'), \
             self.assertRaises(delta.PatchError):
            gateway.install_once(self.root, self.base)
        self.assertEqual(self.base.read_bytes(), original)
        self.assertFalse(list(self.root.glob('ocx.before-telemetry-*')))
        self.assertFalse(list(self.root.glob('ocx.telemetry-stage-*')))

    def test_heartbeat_handles_reviewed_upgrade_and_preserves_unknown_next_release(self):
        # Both approved builds are delivered before maintenance starts. No
        # downloaded file or mutable receipt can approve a new version at runtime.
        next_base = self.root/'next-base.exe'
        next_base.write_bytes(b'next official build fixture')
        self.candidate.write_bytes(b'next reported-only candidate fixture')
        other = self.folder/'next.ocxpatch'
        manifest = delta.build_patch(next_base, self.candidate, other, 'next-reviewed-fixture')
        gateway.TRUSTED_PATCHES[delta.package_digest(other)] = {k:manifest[k] for k in self.entry}
        gateway.save(self.root/'gateway-patch-config.json', {'enabled': True})
        manager = gateway.PatchMaintenance(self.root, self.base)
        with patch.object(gateway.threading, 'Thread', side_effect=lambda **kw:Mock(start=kw['target'])), \
             patch.object(gateway, 'memory', return_value=GatewayPatchTests.idle()), \
             patch.object(gateway.time, 'sleep'), \
             patch('subprocess.run', side_effect=AssertionError('no execution')):
            manager.tick(True)
            first = gateway.read_json(self.root/'gateway-patch-status.json')
            self.assertEqual(first['version'], 'next-fixture')
            self.base.write_bytes(next_base.read_bytes())  # Simulated official update.
            manager.next_check = 0
            manager.tick(True)
            second = gateway.read_json(self.root/'gateway-patch-status.json')
            self.assertEqual(second['version'], 'next-reviewed-fixture')
            self.assertEqual(second['state'], 'awaiting-normal-restart')
            self.assertEqual(self.base.read_bytes(), self.candidate.read_bytes())
            self.assertEqual(Path(second['backup']).read_bytes(), next_base.read_bytes())
            self.base.write_bytes(b'unreviewed later official release')
            manager.next_check = 0
            manager.tick(True)
            unsupported = gateway.read_json(self.root/'gateway-patch-status.json')
        self.assertEqual(unsupported['state'], 'awaiting-compatible-patch')
        self.assertEqual(self.base.read_bytes(), b'unreviewed later official release')
        self.assertTrue(Path(first['backup']).exists())
        self.assertTrue(Path(second['backup']).exists())

    def test_read_only_cli_ignores_enabled_config_and_pending_transaction(self):
        (self.root/'gateway-patch-config.json').write_text('{"enabled":true}')
        (self.root/'gateway-patch-status.json').write_text('{"state":"prepared"}')
        before = self.files()
        output = io.StringIO()
        with patch('sys.stdout', output), patch.object(gateway, 'install_once', side_effect=AssertionError('no install')):
            code = gateway.main(['--check','--root',str(self.root),'--target',str(self.base)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())['state'], 'patch-ready')
        self.assertEqual(before, self.files())

    def test_bundled_package_is_pinned_independently(self):
        # The live registry is patched for fixtures; read the original via a clean
        # import in a subprocess, with only offline check and no gateway access.
        result = subprocess.run([sys.executable, '-B', '-c',
            "import gateway_patch as g; entries,rejected=g.patch_catalog(g.ROOT/'gateway-patches'); "
            "assert len(entries)==1 and not rejected; print(entries[0][1]['version'])"],
            cwd=Path(gateway.__file__).parent, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '2.100.10')


if __name__=='__main__':unittest.main()
