import unittest
import json
import os
import subprocess
import sys
import tempfile
from unittest.mock import Mock, patch
import version
from sidebar_details import Details, diagnostic
from pathlib import Path
from runtime_health import (MAX_STATE_BYTES, StateFile, gateway_health, inline_health,
                            process_alive, read_runtime_health, read_state)


class DiagnosticTests(unittest.TestCase):
    def test_copy_schema_excludes_sensitive_fields(self):
        snapshot={'updatedAt':1,'chains':{'openai':{
            'state':'idle','health':[None,None],
            'latest':{'status':200,'servedModel':'gpt-test','prompt':'secret','token':'secret'},
            'requestBody':'secret'}}}
        result=diagnostic(snapshot,'openai')
        self.assertIn('gpt-test',result)
        self.assertNotIn('secret',result)
    def test_status_center_exposes_version_badge_states(self):
        text=Path('sidebar_details.py').read_text(encoding='utf-8')
        for label in ('最新','待更新','未检查','检查异常'):self.assertIn(label,text)
        self.assertIn('version_badge',text)


class RuntimeHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.inline = self.root / 'inline'
        self.inline.mkdir()
        self.now = 1000
        self.alive = Mock(return_value=True)

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding='utf-8')

    def read(self):
        return read_runtime_health(self.root, self.inline, now=self.now, alive=self.alive)

    def active(self, **changes):
        return StateFile({'state':'active', 'pid':11, 'launcherPid':22,
                          'updatedAt':self.now, **changes})

    def lease(self, **changes):
        return StateFile({'pid':11, 'expires':self.now + 6, **changes})

    def test_inline_active_requires_heartbeat_lease_and_process(self):
        self.assertEqual(inline_health(self.active(), self.lease(), self.now, self.alive)['state'], 'connected')
        self.assertEqual(self.alive.call_args_list[0].args, (22,))
        self.assertEqual(self.alive.call_args_list[1].args, (11,))
        for lease in (StateFile({}, error='missing'), self.lease(expires=self.now),
                      self.lease(expires=self.now + 999), self.lease(pid=12),
                      self.lease(pid=True), self.lease(expires='tomorrow')):
            with self.subTest(lease=lease):
                self.assertEqual(inline_health(self.active(), lease, self.now, self.alive)['state'], 'disconnected')
        for stamp in (self.now - 11, self.now + 6, None, True, float('nan'), float('inf'), 10**400):
            with self.subTest(stamp=stamp):
                self.assertEqual(inline_health(self.active(updatedAt=stamp), self.lease(), self.now, self.alive)['state'], 'disconnected')
        for dead in (11,22):
            result = inline_health(self.active(), self.lease(), self.now, lambda pid: pid != dead)
            self.assertEqual(result['state'], 'disconnected')
        self.assertEqual(inline_health(self.active(), self.lease(), self.now, lambda pid: None)['state'], 'unknown')

    def test_inline_legacy_static_status_uses_live_lease(self):
        old = StateFile({'state':'active', 'pid':11}, mtime=1)
        result = inline_health(old, self.lease(), self.now, self.alive)
        self.assertEqual(result['state'], 'connected')
        self.assertIn('旧版', result['detail'])
        self.assertEqual(inline_health(old, self.lease(expires=999), self.now, self.alive)['state'], 'disconnected')
        waiting = inline_health(StateFile({'state':'waiting-for-normal-exit'}), StateFile({}), self.now)
        self.assertEqual(waiting['label'], '等待正常退出')
        self.assertIn('当前未确认', waiting['detail'])

    def test_inline_reasons_and_progress_are_visible_without_raw_text(self):
        for state, label in (('connecting','连接中'), ('waiting-for-composer','等待输入区'),
                             ('waiting-for-normal-exit','等待正常退出'), ('disabled','已禁用'),
                             ('disconnected','失联'), ('closed','客户端已退出'), ('error','运行异常')):
            with self.subTest(state=state):
                record = self.active(state=state, error='SECRET token', asset='C:/private/SECRET.js')
                result = inline_health(record, self.lease(), self.now, self.alive)
                self.assertEqual(result['label'], label)
                self.assertNotIn('SECRET', json.dumps(result))
        blocked = inline_health(self.active(state='blocked', reason='protected-file-header',
                                           asset='SECRET', frames=['SECRET']), self.lease(), self.now, self.alive)
        self.assertEqual(blocked['label'], '被保护文件阻断')
        self.assertNotIn('SECRET', json.dumps(blocked))
        stale = inline_health(self.active(state='waiting-for-normal-exit', updatedAt=1),
                              self.lease(), self.now, self.alive)
        self.assertEqual(stale['state'], 'disconnected')

    def test_gateway_active_expires_and_requires_existing_process(self):
        record = StateFile({'state':'active', 'checkedAt':self.now, 'pid':11, 'target':'SECRET'})
        self.assertEqual(gateway_health(record, self.now, self.alive)['state'], 'active')
        self.assertEqual(gateway_health(record, self.now + 121, self.alive)['state'], 'stale')
        self.assertEqual(gateway_health(record, self.now, lambda pid: False)['state'], 'disconnected')
        self.assertEqual(gateway_health(record, self.now, lambda pid: None)['state'], 'unknown')
        for bad in (None, True, [], float('inf'), self.now+6):
            result = gateway_health(StateFile({**record.data, 'checkedAt':bad}, self.now), self.now, self.alive)
            self.assertEqual(result['state'], 'stale')
        old = StateFile({'state':'active', 'pid':11}, self.now)
        self.assertEqual(gateway_health(old, self.now, self.alive)['state'], 'active')
        self.assertEqual(gateway_health(old, self.now+121, self.alive)['state'], 'stale')
        self.assertEqual(gateway_health(StateFile({'state':'active','checkedAt':self.now}), self.now, self.alive)['state'], 'unknown')

    def test_gateway_pending_and_incompatible_have_actionable_safe_labels(self):
        for state, label in (('awaiting-compatible-patch','不兼容'),
                             ('awaiting-normal-restart','待正常重启'),
                             ('permission-required','权限受阻'), ('deferred-active-requests','等待空闲'),
                             ('deferred-runtime-changed','等待重新检查'), ('prepared','安装待确认'),
                             ('recovered-original','已恢复原版'), ('error','维护异常')):
            with self.subTest(state=state):
                result = gateway_health(StateFile({'state':state, 'error':'SECRET',
                                                  'target':'SECRET','backup':'SECRET', 'token':'SECRET'}), self.now)
                self.assertEqual(result['label'], label)
                self.assertNotIn('SECRET', json.dumps(result))

    def test_reader_bounds_bytes_and_tolerates_invalid_files(self):
        path = self.root/'state.json'
        self.assertEqual(read_state(path).error, 'missing')
        for raw in (b'{', b'[]', b'null', b'\xff', b'{"x":'+b'['*1500+b'0'+b']'*1500+b'}'):
            with self.subTest(raw=raw[:20]):
                path.write_bytes(raw)
                self.assertEqual(read_state(path).error, 'invalid')
        path.write_bytes(b'{"state":"active"}' + b' '*MAX_STATE_BYTES)
        self.assertEqual(read_state(path).error, 'oversized')
        with patch.object(Path, 'open', side_effect=PermissionError('SECRET')):
            self.assertEqual(read_state(path).error, 'unreadable')
        path.write_bytes(b'\xef\xbb\xbf{"state":"active"}')
        self.assertEqual(read_state(path).data['state'], 'active')
        # Verify read(size), not just the post-read length check.
        with patch.object(Path, 'open') as opened, patch('runtime_health.os.fstat'):
            stream = opened.return_value.__enter__.return_value
            stream.read.return_value = b'{}'
            self.assertEqual(read_state(path).data, {})
            stream.read.assert_called_once_with(MAX_STATE_BYTES+1)

    def test_unknown_state_shapes_are_tolerated_and_not_echoed(self):
        for value in ([], {}, None, 1, 'SECRET-unrecognized-state'):
            row = StateFile({'state':value, 'reason':'SECRET', 'frames':['SECRET']})
            for result in (inline_health(row, self.lease(), self.now), gateway_health(row, self.now)):
                self.assertEqual(result['state'], 'unknown')
                self.assertNotIn('SECRET', json.dumps(result))

    def test_real_files_refresh_disabled_and_corrupt_recovery(self):
        self.write(self.inline/'status.json', self.active().data)
        self.write(self.inline/'lease.json', self.lease().data)
        self.write(self.root/'gateway-patch-status.json', {'state':'active','checkedAt':self.now,'pid':33})
        self.assertEqual(self.read()['inline']['state'], 'connected')
        self.assertEqual(self.read()['gateway']['state'], 'active')
        self.now += 121
        self.assertEqual(self.read()['inline']['state'], 'disconnected')
        self.assertEqual(self.read()['gateway']['state'], 'stale')
        self.write(self.root/'sidebar-config.json', {'composerDisplayEnabled':False})
        self.write(self.root/'gateway-patch-config.json', {'enabled':False})
        self.assertEqual(self.read()['inline']['state'], 'disabled')
        self.assertEqual(self.read()['gateway']['state'], 'disabled')
        self.write(self.root/'sidebar-config.json', {'items':[{'type':'session_usage','enabled':False}]})
        self.assertEqual(self.read()['inline']['state'], 'disabled')
        self.write(self.root/'sidebar-config.json', {'composerDisplayEnabled':True,'items':[]})
        self.assertEqual(self.read()['inline']['state'], 'disconnected')
        (self.inline/'status.json').write_bytes(b'{')
        self.assertEqual(self.read()['inline']['state'], 'unknown')
        self.write(self.inline/'status.json', {'state':'blocked','reason':'protected-file-header'})
        self.assertEqual(self.read()['inline']['state'], 'blocked')

    def test_missing_localappdata_does_not_read_relative_status(self):
        with patch.dict(os.environ, {}, clear=True):
            result = read_runtime_health(self.root, now=self.now)
        self.assertEqual(result['inline']['state'], 'unknown')

    def test_process_probe_is_read_only_and_detects_natural_exit(self):
        self.assertIs(process_alive(os.getpid()), True)
        for pid in (None, True, 0, -1, 2**40, '123'):
            self.assertIsNone(process_alive(pid))
        child = subprocess.Popen([sys.executable, '-c', 'pass'], creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        child.wait(timeout=10)
        self.assertIs(process_alive(child.pid), False)


class DiagnosticsIntegrationTests(unittest.TestCase):
    def make_panel(self):
        panel = Details.__new__(Details)
        panel.snapshot = {}; panel.runtime_status = {}; panel.sidebar_status = {}; panel.update_status = {}
        panel.runtime_health = {}; panel.section = 'diagnostics'; panel.provider = 'openai'
        panel.closed = False; panel.rendering = False; panel.key = None; panel.request_stamp = 0
        panel.root = Mock(); panel.subtitle = Mock(); panel.canvas = Mock()
        panel.canvas.yview.return_value = (0,1); panel.canvas.winfo_width.return_value = 400
        panel.body = Mock(); panel.BG = '#fff'; panel.slot = 1; panel.view_identity = None; panel.nav = []
        panel.update_version_badge = Mock(); panel.sync_scrollregion = Mock(); panel.card = Mock(); panel.note = Mock()
        return panel

    def test_old_snapshot_never_controls_title_version_or_update_comparison(self):
        panel = self.make_panel(); panel.version_badge = Mock()
        for old_version in ('1.4.1', '1.4.2', None):
            with self.subTest(old_version=old_version):
                panel.snapshot = {'diagnostics':{'pluginVersion':old_version}}
                panel.sidebar_status = {'pluginVersion':'1.4.1'}
                panel.update_status = {'state':'update_available','version':version.PLUGIN_VERSION}
                Details.update_version_badge(panel)
                panel.version_badge.set.assert_called_with('V'+version.PLUGIN_VERSION, fg='#287a4b', bg='#e8f6ed')
        panel.snapshot = {'diagnostics':{'pluginVersion':'1.4.1'}}
        panel.diagnostics_page()
        info = next(call.args[1] for call in panel.card.call_args_list if call.args[0]=='插件运行信息')
        self.assertIn('程序版本：'+version.PLUGIN_VERSION, info)
        self.assertIn('进程上报版本：1.4.1', info)

    def test_existing_five_second_refresh_reads_actual_health_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); inline = root/'CodexComposerInline'; inline.mkdir()
            status = inline/'status.json'
            status.write_text('{"state":"blocked","reason":"protected-file-header"}', encoding='utf-8')
            panel = self.make_panel(); panel.render = Mock()
            with patch('sidebar_details.ROOT', root), patch.dict(os.environ, {'LOCALAPPDATA':directory}):
                panel._refresh()
                self.assertEqual(panel.runtime_health['inline']['state'], 'blocked')
                panel.root.after.assert_called_once_with(5000, panel.refresh)
                status.write_text('{"state":"disconnected"}', encoding='utf-8')
                panel.root.after.reset_mock(); panel._refresh()
                self.assertEqual(panel.runtime_health['inline']['state'], 'disconnected')
                panel.root.after.assert_called_once_with(5000, panel.refresh)

    def test_diagnostics_render_without_snapshot_and_health_changes_invalidate_page(self):
        panel = self.make_panel()
        panel.runtime_health = {'inline':{'state':'blocked','label':'被保护文件阻断','detail':'资源读取受阻'},
                                'gateway':{'state':'awaiting-normal-restart','label':'待正常重启','detail':'等待正常重启'}}
        with patch('sidebar_details.tk.Frame'), patch('sidebar_details.matching_widgets', return_value=None):
            panel.render_page()
            panel.card.assert_any_call('内嵌底栏 · 被保护文件阻断','资源读取受阻')
            panel.card.assert_any_call('网关实时补丁 · 待正常重启','等待正常重启')
            panel.card.reset_mock(); panel.render_page(); panel.card.assert_not_called()
            panel.runtime_health['inline'] = {'state':'disconnected','label':'失联','detail':'租约过期'}
            panel.render_page()
            panel.card.assert_any_call('内嵌底栏 · 失联','租约过期')

    def test_other_pages_skip_health_reads_on_refresh_and_selection(self):
        with tempfile.TemporaryDirectory() as directory, patch('sidebar_details.ROOT', Path(directory)), \
                patch('sidebar_details.read_runtime_health') as read_health:
            panel = self.make_panel(); panel.render = Mock()
            for section in ('tasks_running','tasks_pending','tasks_done','chain','weekly_quota','services','shortcuts'):
                with self.subTest(section=section):
                    panel.select(section)
                    panel._refresh()
                    read_health.assert_not_called()

    def test_selecting_diagnostics_immediately_reads_new_state_each_time(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); inline = root/'CodexComposerInline'; inline.mkdir()
            status = inline/'status.json'
            panel = self.make_panel(); panel.section = 'chain'
            rendered = []
            panel.render = lambda: rendered.append(panel.runtime_health.get('inline',{}).get('state'))
            with patch('sidebar_details.ROOT', root), patch.dict(os.environ, {'LOCALAPPDATA':directory}):
                status.write_text('{"state":"blocked","reason":"protected-file-header"}', encoding='utf-8')
                panel.select('diagnostics')
                self.assertEqual(rendered[-1], 'blocked')
                panel.select('chain')
                status.write_text('{"state":"disconnected"}', encoding='utf-8')
                panel.select('diagnostics')
                self.assertEqual(rendered[-1], 'disconnected')
                panel.root.after.assert_not_called()

    def test_external_page_request_is_resolved_before_health_read(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); request = root/'details-request.json'
            panel = self.make_panel(); panel.section = 'chain'; panel.render = Mock()
            with patch('sidebar_details.ROOT', root), patch('sidebar_details.read_runtime_health', return_value={'new':True}) as read_health:
                request.write_text('{"at":1,"section":"diagnostics"}', encoding='utf-8')
                panel._refresh()
                read_health.assert_called_once_with(root)
                self.assertEqual(panel.runtime_health, {'new':True})
                self.assertEqual(panel.section, 'diagnostics')
                read_health.reset_mock()
                request.write_text('{"at":2,"section":"chain"}', encoding='utf-8')
                panel._refresh()
                self.assertEqual(panel.section, 'chain')
                read_health.assert_not_called()


if __name__=='__main__':unittest.main()
