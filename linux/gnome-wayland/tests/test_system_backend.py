"""Isolated boot authority and intentional sleep checks; no real buses or sleep."""
import types
import json
import unittest
from unittest import mock

from test_agent import dbus, fake_glib  # installs fake dbus and GLib modules
import system_backend as module


class BackendTests(unittest.TestCase):
    def setUp(self):
        fake_glib.sources.clear()
        self.backend = object.__new__(module.Backend)
        b = self.backend
        b.owner_uid = 1001
        b.settings = {'prevention_enabled': True, 'failsafe': True, 'threshold': 20,
                      'lid_mode': True}
        b.generation = 0
        b.sleep_pending = False
        b.sleep_attempt = 0
        b.sleep_origin = ''
        b.failsafe_triggered = False
        b.failsafe_retry_at = 0
        b.failsafe_failures = 0
        b.timer_require_lid = False
        b.timer_require_prevention = False
        b.session_sender = ''
        b.session_prepare = None
        b.prepare_serial = 0
        b.sleep_fd = 10
        b.lid_fd = 11
        b.error = ''
        b.deadline = None
        b.power = {'on_battery': True, 'discharge': 'discharging',
                   'percent': 10, 'lid_closed': True}
        b._refresh_power = lambda callback=None: callback(b.power) if callback else None
        b.GetState = lambda: {}
        b.gap_fn = mock.Mock()
        b.StateChanged = mock.Mock()
        b.SuspendPreparationDone = mock.Mock()
        b.PrepareSuspend = mock.Mock()

    def test_migration_compare_and_save_rejects_racing_canonical_change(self):
        b = self.backend
        expected = module.validate({'prevention_enabled': True, 'threshold': 20})
        desired = dict(expected, prevention_enabled=False)
        b.settings = dict(expected, threshold=35)
        b.store = types.SimpleNamespace(save=mock.Mock())
        b._acquire = mock.Mock()
        b.bus = types.SimpleNamespace(get_object=lambda *_args, **_kwargs: object())
        names = types.SimpleNamespace(GetConnectionUnixUser=lambda *_args, **_kwargs: 0)
        with mock.patch.object(module.dbus, 'Interface', return_value=names, create=True):
            applied = b.FinalizeMigration(json.dumps(expected), json.dumps(desired), sender=':1.root')
        self.assertFalse(applied)
        self.assertEqual(b.settings['threshold'], 35)
        b.store.save.assert_not_called()
        b._acquire.assert_not_called()
        b.settings = expected
        with mock.patch.object(module.dbus, 'Interface', return_value=names, create=True):
            applied = b.FinalizeMigration(json.dumps(expected), json.dumps(desired), sender=':1.root')
        self.assertTrue(applied)
        b.store.save.assert_called_once_with(b.owner_uid, desired)
        b._acquire.assert_called_once()

    def test_failsafe_pre_dispatch_failure_retries_with_bounded_backoff(self):
        b = self.backend
        b._login = mock.Mock(side_effect=RuntimeError('logind unavailable'))
        for attempt in range(1, 7):
            b._start_sleep('failsafe')
            self.assertFalse(b.failsafe_triggered)
            self.assertTrue(b.settings['prevention_enabled'])
            self.assertFalse(b.sleep_pending)
            self.assertEqual(b.failsafe_failures, min(attempt, 5))
            self.assertGreaterEqual(b.failsafe_retry_at, 0)
        self.assertIn('logind unavailable', b.error)

    def test_registered_session_must_ack_before_release_and_dispatch(self):
        b = self.backend
        dispatched = []
        login = types.SimpleNamespace(CanSuspend=lambda **_kwargs: 'yes',
            Suspend=lambda *args, **kwargs: dispatched.append((args, kwargs)))
        b._login = lambda: (':1.20', login)
        b.session_sender = ':1.7'
        b._authorize = lambda _sender: None
        b._save = lambda values: b.settings.update(values)
        b._release = lambda: setattr(b, 'sleep_fd', None)
        b._start_sleep('failsafe')
        self.assertEqual(b.PrepareSuspend.call_count, 1)
        self.assertEqual(dispatched, [])
        self.assertEqual(b.sleep_fd, 10)
        with self.assertRaisesRegex(Exception, 'stale suspend acknowledgement'):
            b.AcknowledgeSuspend(1, True, sender=':1.8')
        b.AcknowledgeSuspend(1, True, sender=':1.7')
        self.assertEqual(len(dispatched), 1)
        self.assertIsNone(b.sleep_fd)
        self.assertFalse(b.settings['prevention_enabled'])
        b.SuspendPreparationDone.assert_called_with(True)

    def test_failed_session_ack_retains_protection_and_retries_failsafe(self):
        b = self.backend
        login = types.SimpleNamespace(CanSuspend=lambda **_kwargs: 'yes')
        b._login = lambda: (':1.20', login)
        b.session_sender = ':1.7'
        b._authorize = lambda _sender: None
        b._start_sleep('failsafe')
        b.AcknowledgeSuspend(1, False, sender=':1.7')
        self.assertEqual(b.sleep_fd, 10)
        self.assertTrue(b.settings['prevention_enabled'])
        self.assertFalse(b.failsafe_triggered)
        self.assertGreater(b.failsafe_retry_at, 0)
        b.SuspendPreparationDone.assert_called_with(False)

    def test_cancel_expired_timer_during_session_ack_keeps_protection(self):
        b = self.backend
        b._authorize = lambda _sender: None
        b._login = lambda: (':1.20', types.SimpleNamespace(CanSuspend=lambda **_kw: 'yes',
            Suspend=mock.Mock()))
        b.session_sender = ':1.7'
        b._start_sleep('timer')
        self.assertIsNotNone(b.session_prepare)
        b.CancelTimer(sender=':1.7')
        self.assertIsNone(b.session_prepare)
        self.assertFalse(b.sleep_pending)
        self.assertEqual(b.sleep_fd, 10)
        b.SuspendPreparationDone.assert_called_with(False)
        with self.assertRaisesRegex(Exception, 'stale suspend acknowledgement'):
            b.AcknowledgeSuspend(1, True, sender=':1.7')

    def test_cancel_expired_timer_during_final_power_read_invalidates_callback(self):
        b = self.backend
        b._authorize = lambda _sender: None
        login = types.SimpleNamespace(CanSuspend=lambda **_kw: 'yes', Suspend=mock.Mock())
        b._login = lambda: (':1.20', login)
        b.session_sender = ':1.7'
        callbacks = []
        b._refresh_power = lambda callback=None: callbacks.append(callback)
        b._start_sleep('timer')
        callbacks.pop(0)(b.power)
        b.AcknowledgeSuspend(1, True, sender=':1.7')
        self.assertEqual(len(callbacks), 1)
        b.CancelTimer(sender=':1.7')
        callbacks.pop(0)(b.power)
        login.Suspend.assert_not_called()
        self.assertTrue(b.settings['prevention_enabled'])
        self.assertEqual(b.sleep_fd, 10)

    def test_boot_ready_only_after_inhibitors_restore(self):
        b = self.backend
        b.ready = False
        b.ready_fn = mock.Mock()
        b._acquire = mock.Mock(side_effect=[RuntimeError('logind down'), True])
        b._refresh_power = mock.Mock()
        b._restore()
        b.ready_fn.assert_not_called()
        b._restore()
        b.ready_fn.assert_called_once()
        self.assertTrue(b.ready)

    def test_mutation_requires_exact_uid_and_live_pid(self):
        b = self.backend
        b.bus = types.SimpleNamespace(get_object=lambda *_args: object())
        names = types.SimpleNamespace(GetConnectionUnixUser=lambda *_args, **_kw: 1002,
            GetConnectionUnixProcessID=lambda *_args, **_kw: 42)
        with mock.patch.object(dbus, 'Interface', return_value=names, create=True):
            with self.assertRaisesRegex(Exception, 'caller UID'):
                b._authorize(':1.8')
            names.GetConnectionUnixUser = lambda *_args, **_kw: 1001
            names.GetConnectionUnixProcessID = lambda *_args, **_kw: 0
            with self.assertRaisesRegex(Exception, 'caller PID'):
                b._authorize(':1.8')
            names.GetConnectionUnixProcessID = lambda *_args, **_kw: 42
            b._authorize(':1.8')


    def test_gap_holder_starts_only_after_abnormal_exit(self):
        with mock.patch.object(module.subprocess, 'run') as run:
            with mock.patch.dict(module.os.environ, {'SERVICE_RESULT': 'success'}):
                module.start_gap()
            run.assert_not_called()
            with mock.patch.dict(module.os.environ, {'SERVICE_RESULT': 'signal'}):
                module.start_gap()
            command = run.call_args[0][0]
            self.assertIn('--unit=' + module.GAP_UNIT, command)
            self.assertEqual(command[-1], '--hold-gap')

    def test_stop_gap_is_non_blocking(self):
        with mock.patch.object(module.subprocess, 'run') as run:
            module.stop_gap()
        command = run.call_args[0][0]
        self.assertIn('--no-block', command)
        self.assertIn(module.GAP_UNIT, command)

    def test_hold_gap_exits_when_prevention_is_off(self):
        store = mock.Mock()
        store.load.return_value = (1001, {'prevention_enabled': False, 'lid_mode': True})
        with mock.patch.object(module, 'Store', return_value=store):
            with mock.patch.object(dbus, 'SystemBus', create=True) as bus:
                module.hold_gap()
        bus.assert_not_called()


if __name__ == '__main__':
    unittest.main()
