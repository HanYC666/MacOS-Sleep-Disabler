"""Isolated root installer transaction checks; no systemctl or system bus."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import sys
import types

import system_install as installer


class FakeService:
    def __init__(self):
        self.active = False
        self.enabled = False
        self.pid = 0
        self.next_pid = 100
        self.bridge = False
        self.calls = []

    def snapshot(self):
        return {'active': self.active, 'enabled': self.enabled,
                'pid': self.pid, 'reload': False}

    def execute(self, *args):
        self.calls.append(args)
        if args[0] in ('restart', 'start', 'stop'):
            assert self.bridge, 'service transition lost installer bridge'
        if args[0] == 'enable':
            self.enabled = True
        elif args[0] == 'disable':
            self.enabled = False
        elif args[0] in ('restart', 'start'):
            self.active = True
            self.next_pid += 1
            self.pid = self.next_pid
        elif args[0] == 'stop':
            self.active = False
            self.pid = 0

    def bridge_factory(self):
        service = self
        class Context:
            def __enter__(self):
                service.bridge = True
            def __exit__(self, *_args):
                service.bridge = False
        return Context()


class SystemInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.service = FakeService()
        self.uid = 1001
        self.settings = dict(installer.validate({}), prevention_enabled=True)
        self.digests = []
        self.now = 0.0
        self.sleeps = []
        self.during_window = None

    def sleeper(self, seconds):
        self.sleeps.append(self.now)
        self.now += seconds
        if self.during_window:
            self.during_window(len(self.sleeps))

    def ready(self, uid, digest, previous_pid):
        self.assertTrue(self.service.bridge)
        self.assertEqual(uid, self.uid)
        self.assertNotEqual(previous_pid, self.service.pid)
        self.assertTrue(self.service.active)
        self.digests.append(digest)
        program = self.root / 'usr/local/libexec/sleep-disabler'
        self.assertEqual(digest, installer.build_digest(program))
        return True

    def install(self, source=installer.SOURCE, ready=None):
        return installer.install(self.uid, self.settings, source=source, root=self.root,
            execute=self.service.execute, bus_reload=lambda: None,
            ready=ready or self.ready, snapshot=self.service.snapshot,
            bridge_factory=self.service.bridge_factory, stable_seconds=30, stable_interval=2,
            sleeper=self.sleeper, clock=lambda: self.now)

    def test_success_requires_full_stable_window_before_bridge_release(self):
        bridges = []
        self.during_window = lambda _n: bridges.append(self.service.bridge)
        self.install()
        self.assertGreaterEqual(len(self.sleeps), 15)
        self.assertTrue(all(bridges))
        self.assertFalse(self.service.bridge)

    def test_crash_after_ready_rolls_back_and_keeps_bridge_during_window(self):
        self.install()
        original = (self.root / 'usr/local/libexec/sleep-disabler/system_backend.py').read_bytes()
        source = self.root / 'next'
        source.mkdir()
        for name in ('backend_state.py', 'system_backend.py', 'sleep_guard.py',
                     'sleep-disabler-system.service'):
            (source / name).write_bytes((installer.SOURCE / name).read_bytes())
        (source / 'system_backend.py').write_bytes(original + b'\n# next\n')
        seen = []
        start = len(self.sleeps)
        def crash(n):
            seen.append(self.service.bridge)
            if n == start + 3:
                self.service.execute('restart', installer.UNIT) if False else None
                self.service.active = False
        self.during_window = crash
        with self.assertRaisesRegex(RuntimeError, 'stability window|not stable'):
            self.install(source)
        self.assertTrue(all(seen))
        self.assertEqual((self.root / 'usr/local/libexec/sleep-disabler/system_backend.py')
                         .read_bytes(), original)
        self.assertTrue(self.service.active)
        self.assertFalse(self.service.bridge)

    def test_crash_loop_pid_change_fails_even_if_each_instance_is_ready(self):
        self.install()
        def respawn(n):
            self.service.next_pid += 1
            self.service.pid = self.service.next_pid
        self.during_window = respawn
        with self.assertRaisesRegex(RuntimeError, 'stability window|not stable'):
            self.install()
        self.assertFalse(self.service.bridge)

    def test_kali_state_hung_old_backend_upgrade_keeps_bridge_and_tolerates_noreply(self):
        """Hung 0.8.0 backend (active, NoReply), stale stage, state and marker present."""
        self.install()
        var = self.root / 'var/lib/sleep-disabler'
        (var / '.stage.5366Ze7o').mkdir()
        (var / 'migration.json').write_text(json.dumps(
            {'owner_uid': self.uid, 'settings': self.settings}))
        source = self.root / 'next'
        source.mkdir()
        for name in ('backend_state.py', 'system_backend.py', 'sleep_guard.py',
                     'sleep-disabler-system.service'):
            (source / name).write_bytes((installer.SOURCE / name).read_bytes())
        (source / 'system_backend.py').write_bytes(
            (source / 'system_backend.py').read_bytes() + b'\n# 0.8.1\n')
        calls = []
        def hung_then_ready(uid, digest, previous):
            calls.append(1)
            if len(calls) <= 3:
                raise type('DBusException', (Exception,), {})('NoReply')
            return self.ready(uid, digest, previous)
        transitions = []
        original = self.service.execute
        def watch(*args):
            if args[0] in ('restart', 'stop', 'start'):
                transitions.append(self.service.bridge)
            return original(*args)
        self.service.execute = watch
        self.install(source, ready=hung_then_ready)
        self.assertGreater(len(calls), 3)
        self.assertTrue(transitions and all(transitions))
        self.assertFalse(self.service.bridge)
        self.assertTrue(self.service.active)

    def test_hung_backend_never_ready_rolls_back_under_bridge(self):
        self.install()
        def hung(*_a):
            raise type('DBusException', (Exception,), {})('NoReply')
        with mock.patch.object(installer.time, 'sleep', lambda _s: None), \
                mock.patch.object(installer.time, 'monotonic', side_effect=iter(
                    [0, 0, 100, 100, 200, 200, 300, 300, 400, 400, 500, 500])):
            with self.assertRaises(RuntimeError):
                self.install(ready=hung)
        # Neither the new nor the restored backend answers: the bridge must stay held.
        self.assertTrue(self.service.bridge)
        receipts = list((self.root / 'var/lib/sleep-disabler/install-history').glob(
            '*/transaction.json'))
        self.assertIn('recovery-required',
                      [json.loads(r.read_text())['status'] for r in receipts])

    def test_service_snapshot_requests_nrestarts(self):
        out = types.SimpleNamespace(stdout='ActiveState=active\nMainPID=7\nNRestarts=179\n')
        with mock.patch.object(installer.subprocess, 'run', return_value=out) as run:
            snap = installer.service_snapshot()
        self.assertIn('--property=NRestarts', run.call_args[0][0])
        self.assertEqual(snap['restarts'], 179)

    def test_backend_version_bumped_and_new_code_must_report_it(self):
        import re
        text = (installer.SOURCE / 'system_backend.py').read_text()
        self.assertEqual(int(re.search(r'^VERSION = (\d+)$', text, re.M).group(1)),
                         installer.BACKEND_VERSION)
        self.assertGreater(installer.BACKEND_VERSION, 1)

    def test_systemctl_transitions_allow_slow_stop_of_hung_backend(self):
        with mock.patch.object(installer, 'run') as run:
            installer.systemctl('restart', installer.UNIT)
        self.assertGreaterEqual(run.call_args.kwargs['timeout'], 60)

    def test_proven_prior_bridge_is_adopted_not_refused(self):
        calls = []
        def fake_run(args, **_kw):
            calls.append(args)
            return types.SimpleNamespace(returncode=0)
        with mock.patch.object(installer.subprocess, 'run', fake_run), \
                mock.patch.object(installer, 'bridge_ready', return_value=True):
            installer.Bridge().__enter__()
        self.assertFalse(any('systemd-run' in str(c) for c in calls))
        with mock.patch.object(installer.subprocess, 'run', fake_run), \
                mock.patch.object(installer, 'bridge_ready', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'prior installer bridge'):
                installer.Bridge().__enter__()

    def test_stability_window_reports_progress(self):
        messages = []
        installer.install(self.uid, self.settings, root=self.root,
            execute=self.service.execute, bus_reload=lambda: None, ready=self.ready,
            snapshot=self.service.snapshot, bridge_factory=self.service.bridge_factory,
            stable_seconds=30, stable_interval=2, sleeper=self.sleeper,
            clock=lambda: self.now, progress=messages.append)
        text = '\n'.join(messages)
        self.assertIn('Verifying backend stability (0s/30s)', text)
        self.assertIn('(30s/30s)', text)

    def test_interrupt_during_window_is_deferred_not_rolled_back(self):
        import os
        import signal
        sent = []
        def interrupt(n):
            if n == 3:
                sent.append(1)
                os.kill(os.getpid(), signal.SIGINT)
        self.during_window = interrupt
        before = signal.getsignal(signal.SIGINT)
        self.install()
        self.assertTrue(sent)
        self.assertEqual(signal.getsignal(signal.SIGINT), before)
        self.assertTrue(self.service.active)
        self.assertNotIn(('stop', installer.UNIT), self.service.calls)
        self.assertFalse(self.service.bridge)

    def test_old_backend_that_cannot_restart_keeps_bridge_after_rollback_failure(self):
        self.install()
        gate = {'fail': False}
        def ready(uid, digest, previous):
            if gate['fail']:
                raise type('DBusException', (Exception,), {})('NameHasNoOwner')
            return self.ready(uid, digest, previous)
        def stable_fail(n):
            gate['fail'] = True
            self.service.active = False
        self.during_window = stable_fail
        with mock.patch.object(installer.time, 'sleep', lambda _s: None), \
                mock.patch.object(installer.time, 'monotonic', side_effect=iter(
                    [0, 0, 100, 100, 200, 200, 300, 300])):
            with self.assertRaises(RuntimeError):
                self.install(ready=ready)
        self.assertTrue(self.service.bridge)

    def test_ready_error_during_window_is_rolled_back(self):
        count = []
        def flaky(uid, digest, previous):
            count.append(1)
            if len(count) > 3:
                raise RuntimeError('NameHasNoOwner')
            return self.ready(uid, digest, previous)
        with self.assertRaisesRegex(RuntimeError, 'stability window'):
            self.install(ready=flaky)
        self.assertFalse(self.service.active or self.service.bridge)

    def test_first_install_restarts_under_bridge_and_commits_safe_state(self):
        self.install()
        self.assertFalse(self.service.bridge)
        self.assertTrue(self.service.active and self.service.enabled)
        self.assertIn(('restart', installer.UNIT), self.service.calls)
        state = json.loads((self.root / 'var/lib/sleep-disabler/state.json').read_text())
        self.assertEqual(state['owner_uid'], self.uid)
        self.assertTrue(state['settings']['prevention_enabled'])
        self.assertEqual(len(set(self.digests)), 1)

    def test_retry_finalization_preserves_canonical_settings_over_stale_preferences(self):
        marker = self.root / 'migration.json'
        desired = installer.validate({'prevention_enabled': False, 'threshold': 20})
        marker.write_text(json.dumps({'owner_uid': self.uid, 'settings': desired}))
        canonical = dict(desired, threshold=35, prevention_enabled=True)
        with mock.patch.object(installer, 'MIGRATION', marker), \
                mock.patch.object(installer, 'protected'), \
                mock.patch.object(installer, 'Store') as store:
            store.return_value.load.return_value = (self.uid, canonical)
            installer.finalize(self.uid, desired)
        self.assertFalse(marker.exists())

    def test_pending_initial_migration_uses_recorded_desired_not_new_legacy_snapshot(self):
        marker = self.root / 'migration.json'
        desired = installer.validate({'prevention_enabled': False, 'threshold': 20})
        marker.write_text(json.dumps({'owner_uid': self.uid, 'settings': desired}))
        calls = []
        bus = types.SimpleNamespace(get_object=lambda *_args, **_kwargs: object(),
                                    close=lambda: None)
        names = types.SimpleNamespace(GetNameOwner=lambda *_args, **_kwargs: ':1.backend')
        api = types.SimpleNamespace(FinalizeMigration=lambda expected, value, **_kwargs:
                                    calls.append((json.loads(expected), json.loads(value))))
        fake_dbus = types.SimpleNamespace(SystemBus=lambda **_kwargs: bus,
                                          Interface=lambda _obj, name: names if name == 'org.freedesktop.DBus' else api)
        with mock.patch.object(installer, 'MIGRATION', marker), \
                mock.patch.object(installer, 'protected'), \
                mock.patch.object(installer, 'Store') as store, \
                mock.patch.dict(sys.modules, {'dbus': fake_dbus}):
            store.return_value.load.return_value = (self.uid, dict(desired, prevention_enabled=True))
            installer.finalize(self.uid, dict(desired, threshold=42))
        self.assertEqual(calls, [(dict(desired, prevention_enabled=True), desired)])
        self.assertFalse(marker.exists())

    def test_upgrade_failure_restores_active_enabled_backend_under_bridge(self):
        self.install()
        program = self.root / 'usr/local/libexec/sleep-disabler/system_backend.py'
        original = program.read_bytes()
        first_pid = self.service.pid
        source = self.root / 'new-source'
        source.mkdir()
        for name in ('backend_state.py', 'system_backend.py', 'sleep_guard.py',
                     'sleep-disabler-system.service'):
            (source / name).write_bytes((installer.SOURCE / name).read_bytes())
        (source / 'system_backend.py').write_bytes(original + b'\n# next build\n')
        calls = []
        def fail_new(uid, digest, previous_pid):
            calls.append((digest, previous_pid, self.service.pid))
            if len(calls) == 1:
                raise RuntimeError('new backend readiness failed')
            return self.ready(uid, digest, previous_pid)
        with self.assertRaisesRegex(RuntimeError, 'new backend readiness failed'):
            self.install(source, fail_new)
        self.assertTrue(self.service.active and self.service.enabled)
        self.assertNotEqual(self.service.pid, first_pid)
        self.assertEqual(program.read_bytes(), original)
        self.assertEqual(calls[0][1], first_pid)
        self.assertEqual(calls[1][1], calls[0][2])
        self.assertEqual(self.digests[-1], installer.build_digest(program.parent))
        self.assertFalse(self.service.bridge)

    def test_first_install_failure_restores_inactive_disabled_service(self):
        with self.assertRaisesRegex(RuntimeError, 'readiness failed'):
            self.install(ready=lambda *_args: (_ for _ in ()).throw(
                RuntimeError('readiness failed')))
        self.assertFalse(self.service.active or self.service.enabled or self.service.bridge)
        self.assertFalse((self.root / 'var/lib/sleep-disabler/state.json').exists())
        self.assertIn(('stop', installer.UNIT), self.service.calls)

    def test_failed_rollback_keeps_independent_bridge_and_recovery_receipt(self):
        self.install()
        original_execute = self.service.execute
        restart_count = 0
        def execute(*args):
            nonlocal restart_count
            if args[0] == 'restart':
                restart_count += 1
                if restart_count == 2:
                    raise RuntimeError('prior backend cannot restart')
            original_execute(*args)
        with self.assertRaisesRegex(RuntimeError, 'prior backend cannot restart'):
            installer.install(self.uid, self.settings, root=self.root, execute=execute,
                bus_reload=lambda: None, ready=lambda *_args: (_ for _ in ()).throw(
                    RuntimeError('new backend failed')), snapshot=self.service.snapshot,
                bridge_factory=self.service.bridge_factory)
        self.assertTrue(self.service.bridge)
        receipts = list((self.root / 'var/lib/sleep-disabler/install-history').glob(
            '*/transaction.json'))
        self.assertIn('recovery-required',
            [json.loads(receipt.read_text())['status'] for receipt in receipts])

    def test_bridge_launches_separate_notify_service_before_replacement(self):
        with mock.patch.object(installer.subprocess, 'run') as process, \
                mock.patch.object(installer, 'run') as launch, \
                mock.patch.object(installer, 'bridge_ready', return_value=True), \
                mock.patch.object(installer, 'systemctl') as control:
            process.return_value.returncode = 3
            bridge = installer.Bridge().__enter__()
            launch.assert_called_once()
            self.assertIn('--property=Type=notify', launch.call_args.args)
            self.assertIn('-B', launch.call_args.args)
            self.assertEqual(launch.call_args.args[-1], 'hold-bridge')
            bridge.__exit__(None, None, None)
            control.assert_called_once_with('stop', installer.BRIDGE_UNIT)

    def test_backend_readiness_requires_exact_root_inhibitor_identity(self):
        pid = 321
        rows = []
        names = types.SimpleNamespace(GetNameOwner=lambda *_a, **_k: ':1.4',
            GetConnectionUnixUser=lambda *_a, **_k: 0,
            GetConnectionUnixProcessID=lambda *_a, **_k: pid)
        state = {'backendVersion': 1, 'ownerUID': self.uid, 'buildDigest': 'a' * 64,
                 'ready': True, 'desired': True, 'enabled': True,
                 'lidMode': True, 'lidInhibitor': True}
        backend = types.SimpleNamespace(GetState=lambda **_kw: state)
        login = types.SimpleNamespace(ListInhibitors=lambda **_kw: rows)
        bus = types.SimpleNamespace(get_object=lambda *_a, **_k: object(), close=lambda: None)
        fake = types.ModuleType('dbus')
        fake.SystemBus = lambda **_kw: bus
        fake.Interface = lambda _obj, interface: {
            'org.freedesktop.DBus': names, 'org.sleepdisabler.System1': backend,
            'org.freedesktop.login1.Manager': login}[interface]
        service = {'active': True, 'enabled': True, 'pid': pid, 'reload': False}
        with mock.patch.dict(sys.modules, {'dbus': fake}), \
                mock.patch.object(installer, 'service_snapshot', return_value=service):
            self.assertFalse(installer.backend_ready(self.uid, 'a' * 64))
            rows.extend([('sleep', 'Sleep Disabler system', 'Persistent sleep prevention',
                          'block', 0, pid),
                         ('handle-lid-switch', 'Sleep Disabler system',
                          'Persistent lid prevention', 'block', 0, pid)])
            self.assertTrue(installer.backend_ready(self.uid, 'a' * 64))
            rows[0] = ('sleep', 'Sleep Disabler system', 'Persistent sleep prevention',
                       'block', 0, pid + 1)
            self.assertFalse(installer.backend_ready(self.uid, 'a' * 64))

    def test_root_entry_does_not_import_checkout_helper(self):
        source = (installer.SOURCE / 'system_install.py').read_text()
        self.assertNotIn('from system_guard_install import', source)
        self.assertIn('unsafe root-owned installer stage', source)


if __name__ == '__main__':
    unittest.main()
