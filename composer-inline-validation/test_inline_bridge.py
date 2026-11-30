"""Exercise the bridge and ownership handshake without opening Codex."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import launch
from usage_bridge import UsageBridge


class InlineBridgeTest(unittest.TestCase):
    def test_lost_renderer_session_is_reattached(self):
        with TemporaryDirectory() as tmp:
            attachments = []
            def call(method, params):
                if method == 'Target.getTargets':
                    return {'targetInfos': [{'type': 'page', 'url': 'app://-/index.html', 'targetId': 'target'}]}
                if method == 'Target.attachToTarget':
                    attachments.append(len(attachments) + 1)
                    return {'sessionId': str(attachments[-1])}
                return {}
            def evaluate(sid, expression):
                if sid == '1': raise RuntimeError('detached session')
                return {'mounted': True, 'id': None, 'card': None, 'generation': 1, 'draft': True}
            renderer = Mock(call=Mock(side_effect=call), evaluate=Mock(side_effect=evaluate))
            proc = Mock(pid=123, poll=Mock(side_effect=[None, None, 0, 0]))
            bridge = Mock()
            bridge.appearance.return_value = {}
            bridge.enabled.return_value = True
            bridge.summary.return_value = None
            reports = []
            with patch.object(launch, 'sleep'):
                self.assertEqual(launch.attach(proc, renderer, '', Path(tmp), bridge, Mock(), reports.append,
                                               managed=True), 'closed')
            self.assertEqual(attachments, [1, 2])
            self.assertEqual(reports[-1]['state'], 'active')
            renderer.call.assert_any_call('Target.detachFromTarget', {'sessionId': '1'})

    def test_transient_timeouts_keep_connection_until_renderer_recovers(self):
        from queue import Empty
        with TemporaryDirectory() as tmp:
            targets = {'targetInfos': [{'type': 'page', 'url': 'app://-/index.html', 'targetId': 'target'}]}
            target_calls = iter([Empty(), targets, targets])
            ready = {'mounted': True, 'id': None, 'card': None, 'generation': 1, 'draft': True}
            status_calls = iter([Empty(), ready.copy(), ready.copy()])
            def call(method, params):
                result = next(target_calls) if method == 'Target.getTargets' else {'sessionId': 'renderer'}
                if isinstance(result, Exception): raise result
                return result
            def evaluate(sid, expression):
                if 'status()' in expression:
                    result = next(status_calls)
                    if isinstance(result, Exception): raise result
                    return result
            renderer = Mock(call=Mock(side_effect=call), evaluate=Mock(side_effect=evaluate))
            proc = Mock(pid=123, poll=Mock(side_effect=[None, None, None, 0, 0]))
            bridge = Mock()
            bridge.appearance.return_value = {}
            bridge.enabled.return_value = True
            bridge.summary.return_value = None
            reports = []
            with patch.object(launch, 'sleep') as pause:
                result = launch.attach(proc, renderer, '', Path(tmp), bridge, Mock(), reports.append, managed=True)
            self.assertEqual(result, 'closed')
            self.assertEqual(reports[-1]['state'], 'active')
            self.assertIn(unittest.mock.call(1), pause.call_args_list)
            self.assertFalse(any('dispose' in c.args[1] for c in renderer.evaluate.call_args_list))

    def test_asset_block_after_normal_exit_remains_retryable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root / 'ChatGPT.exe'
            exe.touch()
            argv = ['launch.py', '--managed', '--wait-pid', '123', '--exe', str(exe),
                    '--runtime', str(root), '--legacy-config', str(root / 'config.json')]
            error = launch.RendererAssetUnavailable('legacy-widget.mjs', 'protected-file-header')
            with patch('sys.argv', argv), patch.object(launch, 'source', side_effect=['readable', error]), \
                    patch.object(launch, 'wait_for_exit', return_value=True), patch.object(launch, 'UsageBridge'), \
                    self.assertRaises(SystemExit) as stopped:
                launch.main()
            self.assertEqual(stopped.exception.code, 2)
            status = json.loads((root / 'status.json').read_text(encoding='utf-8'))
            self.assertEqual((status['state'], status['stage'], status['asset'], status['launcherPid']),
                             ('blocked', 'checking-assets', error.asset, launch.os.getpid()))

    def test_cold_rollout_continues_until_ready_without_summary_cache_delay(self):
        with TemporaryDirectory() as tmp:
            bridge = UsageBridge(Path(tmp), live=False)
            identity = '11111111-2222-3333-4444-555555555555'
            loading = {'session': {'id': identity}, 'status': 'loading'}
            ready = {'session': {'id': identity}, 'status': 'ready'}
            with patch.object(bridge.reader, 'load_session', side_effect=[loading, ready]) as read:
                first = bridge.summary(bridge.view(identity))
                second = bridge.summary(bridge.view(identity))
                self.assertTrue(first['usage_loading'])
                self.assertFalse(second['usage_loading'])
                self.assertEqual(bridge.summary(bridge.view(identity)), second)
                self.assertEqual(read.call_count, 2)
            with patch.object(bridge.reader, 'list_recent_sessions', return_value=[{'id': identity}]), patch.object(
                    bridge.reader, 'load_session', side_effect=[loading, loading, ready]) as read:
                bridge.prime_recent(budget=1)
                self.assertEqual(read.call_count, 3)
                self.assertTrue(all(call.args == (identity,) for call in read.call_args_list))

    def test_settings_reload_and_independent_switches(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / 'sidebar-config.json'
            bridge = UsageBridge(root, config, live=False)
            bridge.activity = Mock()
            identity = '11111111-2222-3333-4444-555555555555'
            for enabled, activity, live in ((True, True, True), (False, False, True),
                                            (True, True, False), (True, False, False)):
                with self.subTest(enabled=enabled, activity=activity, live=live):
                    config.write_text(json.dumps(dict(composerStyle='english', composerWeight='bold',
                        activityEnabled=activity, realtimeMetricsEnabled=live,
                        items=[dict(type='session_usage', enabled=enabled)])), encoding='utf-8')
                    bridge.next_config = 0
                    self.assertEqual(bridge.appearance(), dict(composerStyle='english', composerWeight='bold',
                                                               activityEnabled=activity))
                    self.assertEqual(bridge.enabled(), enabled)
                    bridge.tick()
                    bridge.activity.set_enabled.assert_called_with(live)
                    bridge.cached.clear()
                    with patch.object(bridge.reader, 'load_session', return_value=None), patch(
                            'usage_bridge.format_view', return_value={'turn_state': 'completed'}) as format_view:
                        self.assertEqual(bridge.view(identity)['dot_state'], 'completed' if activity else None)
                        self.assertIs(format_view.call_args.args[-1], bridge.activity if live else None)

    def test_managed_lease_follows_mount_and_switch(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            states = iter((True, False, False, True, True))
            controls = iter((True, True, False, True, True))
            status = {}
            reports, leases, switch_events = [], [], []

            class Renderer:
                def call(self, method, params):
                    if method == 'Target.getTargets':
                        status['mounted'] = next(states)
                        return {'targetInfos': [{'type': 'page', 'url': 'app://-/index.html', 'targetId': 'target'}]}
                    return {'sessionId': 'renderer'}

                def evaluate(self, sid, expression):
                    return {**status, 'generation': 1}

            bridge = Mock()
            bridge.appearance.return_value = {}
            bridge.enabled.side_effect = lambda: next(controls)
            bridge.summary.return_value = None
            proc = SimpleNamespace(pid=42, poll=Mock(side_effect=[None] * 5 + [0, 0]))

            def sent(dev, sid, method, value):
                if method == 'setEnabled':
                    switch_events.append(value)
                    if not value:
                        status['mounted'] = False

            with patch.object(launch, 'send', side_effect=sent), patch.object(launch, 'sleep'), patch.object(
                    launch, 'atomic_json', side_effect=lambda path, value: leases.append(len(reports))):
                self.assertEqual(launch.attach(proc, Renderer(), '', root, bridge, Mock(), reports.append,
                                               managed=True), 'closed')
            self.assertEqual(switch_events, [True, False, True])
            self.assertEqual(leases, [0, 3])
            self.assertEqual([row['enabled'] for row in reports], [True, True, False, True, True])

    def test_managed_bridge_waits_for_late_composer(self):
        bridge = Mock()
        bridge.enabled.return_value = True
        proc = SimpleNamespace(pid=42, poll=Mock(side_effect=[None, None, 0, 0]))
        renderer = Mock()
        renderer.call.side_effect = [{'targetInfos': []}, {'targetInfos': []}]
        with TemporaryDirectory() as tmp, patch.object(launch, 'sleep') as sleeper, patch.object(
                launch, 'monotonic', side_effect=[0, 100, 200]):
            reports = []
            result = launch.attach(proc, renderer, '', Path(tmp), bridge, Mock(), reports.append, managed=True)
            self.assertEqual(result, 'client-exited-before-mount')
            self.assertEqual(len(reports), 2)
            self.assertEqual(sleeper.call_count, 2)

    def test_bridge_exits_while_client_keeps_read_pipe_open(self):
        import subprocess
        import sys
        # Exercise real anonymous pipes and process shutdown in an isolated
        # helper. The fake client holds its output open after attach returns.
        script = """import os, time, _winapi
from pathlib import Path
from unittest.mock import Mock, patch
import launch
held = []
def child(args, **kwargs):
    for handle in kwargs['startupinfo'].lpAttributeList['handle_list']:
        held.append(_winapi.DuplicateHandle(-1,handle,-1,0,False,2))
    return Mock()
def done(proc, dev, *args, **kwargs):
    time.sleep(.1)
    return 'done'
with patch.object(launch.subprocess,'Popen',side_effect=child), patch.object(launch,'attach',side_effect=done):
    assert launch.connect(Path('fixture.exe'),Path('.'),Mock(),Mock(),Mock(),managed=True)=='done'
"""
        subprocess.run([sys.executable, '-c', script], cwd=Path(launch.__file__).parent,
                       check=True, timeout=5)

    def test_packaged_switch_without_legacy_module(self):
        with TemporaryDirectory() as tmp:
            home=Path(tmp)
            config=home/'sidebar-config.json'
            bridge=UsageBridge(home,config,live=False)
            for explicit, legacy, expected in ((True, None, True), (False, True, False),
                                                (None, False, False), (None, True, True)):
                state={'items': [] if legacy is None else [{'type':'session_usage','enabled':legacy}]}
                if explicit is not None: state['composerDisplayEnabled']=explicit
                config.write_text(json.dumps(state),encoding='utf-8')
                bridge.next_config=0
                bridge.appearance()
                self.assertIs(bridge.enabled(),expected)


if __name__ == '__main__':
    unittest.main()
