#!/usr/bin/python3
"""Boot-time authority for sleep prevention, lid handling and automatic sleep."""
import logging
import hashlib
import json
import math
import os
import socket
import sys
import signal
import subprocess
import time

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from backend_state import DEFAULTS, MAX_SECONDS, Store, validate

NAME = 'org.sleepdisabler.System'
PATH = '/org/sleepdisabler/System'
IFACE = 'org.sleepdisabler.System1'
LOGIN = 'org.freedesktop.login1'
LOGIN_PATH = '/org/freedesktop/login1'
UPOWER = 'org.freedesktop.UPower'
UPOWER_PATH = '/org/freedesktop/UPower'
VERSION = 1
POLL_SECONDS = 10
GAP_UNIT = 'sleep-disabler-gap.service'
LOG = logging.getLogger('sleep-disabler-system')


def build_digest():
    digest = hashlib.sha256()
    source = os.path.dirname(os.path.realpath(__file__))
    for name in ('backend_state.py', 'system_backend.py'):
        with open(os.path.join(source, name), 'rb') as stream:
            data = stream.read()
        digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    return digest.hexdigest()


def boottime():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def notify_ready():
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        sock.sendall(b'READY=1')


def read_power(bus, done):
    """Read one complete UPower snapshot with async calls on the main-loop bus.

    done(result, failure) is called exactly once from the GLib main loop. No thread or
    extra connection is used; unknown data never authorizes sleep.
    """
    state = {'finished': False, 'timer': 0}

    def finish(result=None, failure=None):
        if state['finished']:
            return
        state['finished'] = True
        if state['timer']:
            GLib.source_remove(state['timer'])
        done(result, failure)

    def fail(exc):
        finish(failure=str(exc) or exc.__class__.__name__)

    def safe(handler):
        def wrapped(*args):
            if state['finished']:
                return
            try:
                handler(*args)
            except Exception as exc:
                fail(exc)
        return wrapped

    def timed_out():
        state['timer'] = 0
        fail('UPower snapshot timed out')
        return False

    state['timer'] = GLib.timeout_add_seconds(8, timed_out)
    names = dbus.Interface(bus.get_object('org.freedesktop.DBus', '/org/freedesktop/DBus'),
                           'org.freedesktop.DBus')

    def props(owner, path):
        return dbus.Interface(bus.get_object(owner, path, introspect=False),
                              'org.freedesktop.DBus.Properties')

    def got_owner(owner):
        owner = str(owner)
        props(owner, UPOWER_PATH).GetAll(UPOWER, timeout=2,
            reply_handler=safe(lambda values: got_root(owner, values)), error_handler=fail)

    def got_root(owner, values):
        on_battery = values['OnBattery']
        lid_present = values['LidIsPresent']
        if type(on_battery) not in (bool, dbus.Boolean) or type(lid_present) not in (bool, dbus.Boolean):
            raise ValueError('malformed UPower flags')
        lid = values['LidIsClosed'] if lid_present else None
        if lid is not None and type(lid) not in (bool, dbus.Boolean):
            raise ValueError('malformed UPower lid state')
        dbus.Interface(bus.get_object(owner, UPOWER_PATH, introspect=False), UPOWER).EnumerateDevices(
            timeout=2, reply_handler=safe(lambda paths: got_paths(owner, bool(on_battery), lid, list(paths))),
            error_handler=fail)

    def got_paths(owner, on_battery, lid, paths):
        batteries = []
        remaining = [len(paths)]

        def got_device(values):
            if int(values['Type']) == 2 and bool(values['PowerSupply']) and bool(values['IsPresent']):
                percent = float(values['Percentage'])
                if not math.isfinite(percent) or not 0 <= percent <= 100:
                    raise ValueError('malformed battery percentage')
                batteries.append((percent, int(values['State'])))
            remaining[0] -= 1
            if remaining[0] == 0:
                verify()

        def verify():
            names.GetNameOwner(UPOWER, timeout=2, error_handler=fail,
                reply_handler=safe(lambda again: complete(owner, again)))

        def complete(owner, again):
            if str(again) != owner:
                raise ValueError('UPower owner changed during snapshot')
            states = [item for _, item in batteries]
            discharge = ('discharging' if 2 in states else
                         'not-discharging' if states and all(item in (1, 4, 5) for item in states)
                         else 'unknown')
            finish({'on_battery': on_battery, 'lid_closed': None if lid is None else bool(lid),
                    'percent': min((value for value, _ in batteries), default=None),
                    'discharge': discharge, 'at': time.monotonic()})

        if not paths:
            verify()
        for path in paths:
            props(owner, path).GetAll('org.freedesktop.UPower.Device', timeout=2,
                reply_handler=safe(got_device), error_handler=fail)

    try:
        names.GetNameOwner(UPOWER, timeout=2, reply_handler=safe(got_owner), error_handler=fail)
    except Exception as exc:
        fail(exc)


def stop_gap():
    """Best effort: release the crash-gap holder once this backend holds its own inhibitors."""
    try:
        subprocess.run(('/usr/bin/systemctl', 'stop', '--no-block', GAP_UNIT),
                       check=False, timeout=5, capture_output=True)
    except Exception as exc:
        LOG.warning('could not stop gap holder: %s', exc)


def start_gap():
    """ExecStopPost: after an abnormal exit, hold inhibitors across the restart delay."""
    if os.environ.get('SERVICE_RESULT', 'success') == 'success':
        return
    subprocess.run(('/usr/bin/systemd-run', '--no-block', '--collect', '--unit=' + GAP_UNIT,
        '--property=Type=notify', '--property=NotifyAccess=main', '--property=TimeoutStartSec=10',
        '--property=Restart=no', '--property=NoNewPrivileges=yes', '--property=ProtectHome=yes',
        '/usr/bin/python3', '-I', '-B', os.path.realpath(__file__), '--hold-gap'),
        check=False, timeout=10)


def hold_gap():
    """Run as a separate transient root unit; blocks sleep/lid only while prevention is desired."""
    _uid, settings = Store().load()
    if not settings['prevention_enabled']:
        return
    bus = dbus.SystemBus(private=True)
    login = dbus.Interface(bus.get_object(LOGIN, LOGIN_PATH, introspect=False), LOGIN + '.Manager')
    wanted = ['sleep'] + (['handle-lid-switch'] if settings['lid_mode'] else [])
    fds = [login.Inhibit(what, 'Sleep Disabler system gap', 'Backend restart gap', 'block',
                         timeout=3).take() for what in wanted]
    notify_ready()
    while fds:
        signal.pause()


class Backend(dbus.service.Object):
    def __init__(self, bus=None, store=None, read_power_fn=read_power, ready_fn=notify_ready,
                 gap_fn=stop_gap):
        dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
        self.bus = bus or dbus.SystemBus()
        self.bus.set_exit_on_disconnect(False)
        self.store = store or Store()
        self.build_digest = build_digest()
        self.owner_uid, self.settings = self.store.load()
        self.read_power_fn = read_power_fn
        self.ready_fn = ready_fn
        self.gap_fn = gap_fn
        self.name = dbus.service.BusName(NAME, self.bus, do_not_queue=True)
        super().__init__(self.name, PATH)
        self.sleep_fd = None
        self.lid_fd = None
        self.login_owner = ''
        self.ready = False
        self.power = None
        self.power_pending = False
        self.deadline = None
        self.timer_require_lid = False
        self.timer_require_prevention = False
        self.timer_outcome = ''
        self.failsafe_triggered = False
        self.failsafe_retry_at = 0
        self.failsafe_failures = 0
        self.sleep_attempt = 0
        self.sleep_origin = ''
        self.sleep_pending = False
        self.sleep_pending_since = 0
        self.error = ''
        self.generation = 0
        self.session_sender = ''
        self.session_pid = 0
        self.session_prepare = None
        self.prepare_serial = 0
        self.bus.add_signal_receiver(self._owner_changed, signal_name='NameOwnerChanged',
                                     dbus_interface='org.freedesktop.DBus', arg0=LOGIN)
        self.bus.add_signal_receiver(self._session_owner_changed, signal_name='NameOwnerChanged',
                                     dbus_interface='org.freedesktop.DBus')
        self.bus.add_signal_receiver(self._power_changed, signal_name='PropertiesChanged',
                                     dbus_interface='org.freedesktop.DBus.Properties',
                                     bus_name=UPOWER)
        self.bus.add_signal_receiver(self._prepare_sleep, signal_name='PrepareForSleep',
                                     dbus_interface=LOGIN + '.Manager', bus_name=LOGIN)
        GLib.timeout_add_seconds(2, self._tick)
        GLib.timeout_add_seconds(POLL_SECONDS, self._poll_power)
        self._restore()

    def _login(self):
        names = dbus.Interface(self.bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        owner = str(names.GetNameOwner(LOGIN, timeout=2))
        return owner, dbus.Interface(self.bus.get_object(owner, LOGIN_PATH,
                                         introspect=False), LOGIN + '.Manager')

    def _acquire(self):
        if not self.settings['prevention_enabled']:
            self._release()
            return True
        owner, login = self._login()
        if owner != self.login_owner:
            self._release()
            self.login_owner = owner
        if self.sleep_fd is None:
            self.sleep_fd = login.Inhibit('sleep', 'Sleep Disabler system',
                'Persistent sleep prevention', 'block', timeout=3).take()
        if self.settings['lid_mode'] and self.lid_fd is None:
            self.lid_fd = login.Inhibit('handle-lid-switch', 'Sleep Disabler system',
                'Persistent lid prevention', 'block', timeout=3).take()
        if not self.settings['lid_mode'] and self.lid_fd is not None:
            os.close(self.lid_fd)
            self.lid_fd = None
        return True

    def _release(self):
        for key in ('lid_fd', 'sleep_fd'):
            fd = getattr(self, key)
            if fd is not None:
                os.close(fd)
                setattr(self, key, None)

    def _restore(self):
        try:
            self._acquire()
            self.error = ''
            if not self.ready:
                self.ready_fn()
                self.ready = True
                self.gap_fn()
        except Exception as exc:
            self.error = 'logind inhibitor restoration failed: ' + str(exc)
            LOG.warning('%s', self.error)
        self._refresh_power()
        self.StateChanged(self.GetState())

    def _authorize(self, sender):
        if not isinstance(sender, str) or not sender.startswith(':'):
            raise dbus.DBusException('missing unique sender', name=IFACE + '.AccessDenied')
        names = dbus.Interface(self.bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        uid = int(names.GetConnectionUnixUser(sender, timeout=2))
        if uid != self.owner_uid:
            raise dbus.DBusException('caller UID is not installation owner',
                                     name=IFACE + '.AccessDenied')
        # Resolve the PID as well, so stale/disconnected senders cannot be used.
        pid = int(names.GetConnectionUnixProcessID(sender, timeout=2))
        if pid <= 0:
            raise dbus.DBusException('caller PID is unavailable', name=IFACE + '.AccessDenied')

    def _save(self, changes):
        values = validate(dict(self.settings, **changes))
        self.store.save(self.owner_uid, values)
        self.settings = values
        self.generation += 1
        self.StateChanged(self.GetState())

    def _owner_changed(self, _name, old, new):
        if old != new:
            self.login_owner = ''
            self._release()
            self.ready = False
            GLib.idle_add(self._restore_once)

    def _session_owner_changed(self, name, _old, new):
        if name == self.session_sender and not new:
            self.session_sender = ''
            self.session_pid = 0
            if self.session_prepare is not None:
                self._finish_session_prepare(False)

    def _finish_session_prepare(self, accepted):
        operation = self.session_prepare
        if operation is None:
            return
        self.session_prepare = None
        GLib.source_remove(operation['source'])
        operation['callback'](accepted)

    def _prepare_session(self, callback):
        if not self.session_sender:
            callback(True)
            return
        self.prepare_serial += 1
        serial = self.prepare_serial
        source = GLib.timeout_add_seconds(20,
            lambda: (self._finish_session_prepare(False), False)[1])
        if not source:
            callback(False)
            return
        self.session_prepare = {'serial': serial, 'sender': self.session_sender,
                                'source': source, 'callback': callback}
        self.PrepareSuspend(dbus.UInt64(serial))

    def _restore_once(self):
        self._restore()
        return False

    def _power_changed(self, *_args):
        self._refresh_power()

    def _prepare_sleep(self, entering):
        if entering:
            self.sleep_pending = True
            self.sleep_pending_since = time.monotonic()
        else:
            self.sleep_pending = False
            self._refresh_power()

    def _poll_power(self):
        self._refresh_power()
        return True

    def _refresh_power(self, continuation=None):
        if self.power_pending:
            if continuation:
                # A final preflight must get a newer snapshot, never this in-flight one.
                GLib.timeout_add(200, lambda: (self._refresh_power(continuation), False)[1])
            return
        self.power_pending = True
        generation = self.generation
        def deliver(result, failure):
            if not self.power_pending:
                return False
            self.power_pending = False
            self.power = result
            if failure:
                self.error = 'UPower unavailable: ' + failure
            if result and generation == self.generation:
                self._evaluate_failsafe()
            if continuation:
                continuation(result if generation == self.generation else None)
            self.StateChanged(self.GetState())
            return False
        try:
            self.read_power_fn(self.bus, deliver)
        except Exception as exc:
            GLib.idle_add(deliver, None, str(exc))

    def _failsafe_met(self, power):
        return bool(power and self.settings['prevention_enabled'] and self.settings['failsafe'] and
                    power['on_battery'] is True and power['discharge'] == 'discharging' and
                    power['percent'] is not None and power['percent'] <= self.settings['threshold'])

    def _evaluate_failsafe(self):
        power = self.power
        if power and (not self.settings['failsafe'] or power['on_battery'] is False or
                      power['discharge'] == 'not-discharging' or
                      power['percent'] is not None and
                      power['percent'] > self.settings['threshold'] + 1):
            self.failsafe_triggered = False
            self.failsafe_failures = 0
            self.failsafe_retry_at = 0
        if (self._failsafe_met(power) and not self.failsafe_triggered and
                not self.sleep_pending and time.monotonic() >= self.failsafe_retry_at):
            self._start_sleep('failsafe')

    def _pre_dispatch_abort(self, origin, reason):
        self.sleep_attempt += 1
        self.sleep_pending = False
        self.sleep_origin = ''
        if self.session_prepare is not None:
            operation = self.session_prepare
            self.session_prepare = None
            GLib.source_remove(operation['source'])
        self.SuspendPreparationDone(dbus.Boolean(False))
        self.error = 'Automatic suspend preflight failed: ' + str(reason)
        if origin == 'failsafe':
            self.failsafe_failures = min(self.failsafe_failures + 1, 5)
            self.failsafe_retry_at = time.monotonic() + min(30, 2 ** self.failsafe_failures)
        self.StateChanged(self.GetState())

    def _start_sleep(self, origin):
        if self.sleep_pending:
            return
        self.sleep_attempt += 1
        attempt = self.sleep_attempt
        self.sleep_origin = origin
        self.sleep_pending = True
        self.sleep_pending_since = time.monotonic()
        generation = self.generation
        def checked(power):
            if attempt != self.sleep_attempt:
                return
            if generation != self.generation or power is None:
                self._pre_dispatch_abort(origin, 'fresh power unavailable or settings changed')
                return
            if origin == 'failsafe' and not self._failsafe_met(power):
                self._pre_dispatch_abort(origin, 'failsafe condition changed')
                return
            if origin == 'timer' and self.timer_require_lid and power['lid_closed'] is not True:
                self.timer_outcome = 'Timer canceled because lid state changed'
                self._pre_dispatch_abort(origin, 'lid state changed')
                return
            try:
                _owner, login = self._login()
                if str(login.CanSuspend(timeout=2)) != 'yes':
                    raise ValueError('logind cannot suspend non-interactively')
            except Exception as exc:
                self._pre_dispatch_abort(origin, exc)
                return
            self._prepare_session(after_session)

        def after_session(prepared):
            if attempt != self.sleep_attempt:
                return
            if not prepared:
                self._pre_dispatch_abort(origin, 'session inhibitor cleanup was not acknowledged')
                return
            # Session cleanup can take seconds. Require fresh power after ACK.
            self._refresh_power(final_check)

        def final_check(power):
            if attempt != self.sleep_attempt:
                return
            if generation != self.generation or power is None:
                self._pre_dispatch_abort(origin, 'final power unavailable or settings changed')
                return
            if origin == 'failsafe' and not self._failsafe_met(power):
                self._pre_dispatch_abort(origin, 'final failsafe condition changed')
                return
            if origin == 'timer' and self.timer_require_lid and power['lid_closed'] is not True:
                self._pre_dispatch_abort(origin, 'final lid state changed')
                return
            if origin == 'timer' and self.timer_require_prevention and self.sleep_fd is None:
                self._pre_dispatch_abort(origin, 'prevention changed before timer suspend')
                return
            try:
                _owner, login = self._login()
                if str(login.CanSuspend(timeout=2)) != 'yes':
                    raise ValueError('logind cannot suspend non-interactively')
            except Exception as exc:
                self._pre_dispatch_abort(origin, exc)
                return
            try:
                if self.settings['prevention_enabled']:
                    self._save({'prevention_enabled': False})
            except Exception as exc:
                self._pre_dispatch_abort(origin, exc)
                return
            # A committed off state can already be observed by the guard.
            # From here a late failure or reply cannot safely authorize retry.
            if origin == 'failsafe':
                self.failsafe_triggered = True
            try:
                self._release()
                # The guard now sees a committed trusted off state. Any late
                # failure leaves the switch off and is reported to the user.
                self.SuspendPreparationDone(dbus.Boolean(True))
                login.Suspend(False, timeout=3, reply_handler=lambda: None,
                              error_handler=self._suspend_failed)
            except Exception as exc:
                self._suspend_failed(exc)
        self._refresh_power(checked)

    def _suspend_failed(self, failure):
        self.error = 'Automatic suspend failed: ' + str(failure)
        self.sleep_pending = False
        self.StateChanged(self.GetState())

    def _tick(self):
        if self.settings['prevention_enabled'] and (self.sleep_fd is None or
                self.settings['lid_mode'] and self.lid_fd is None):
            self._restore()
        if self.sleep_pending and time.monotonic() - self.sleep_pending_since > 30:
            self.sleep_pending = False
        if self.deadline is not None:
            if self.timer_require_prevention and not self.settings['prevention_enabled']:
                self.deadline = None
                self.timer_outcome = 'Timer canceled because prevention is off'
            elif self.timer_require_lid and self.power and self.power['lid_closed'] is not True:
                self.deadline = None
                self.timer_outcome = 'Timer canceled because lid opened or became unknown'
            elif boottime() >= self.deadline and not self.sleep_pending:
                self.deadline = None
                self.timer_outcome = 'Countdown elapsed while awake; evaluating suspend'
                self._start_sleep('timer')
            self.StateChanged(self.GetState())
        return True

    @dbus.service.method(IFACE, in_signature='', out_signature='a{sv}')
    def GetState(self):
        power = self.power or {}
        remaining = max(0, math.ceil(self.deadline - boottime())) if self.deadline else 0
        return dbus.Dictionary({
            'backendVersion': dbus.UInt32(VERSION), 'buildDigest': dbus.String(self.build_digest),
            'ownerUID': dbus.UInt32(self.owner_uid),
            'generation': dbus.UInt64(self.generation),
            'desired': dbus.Boolean(self.settings['prevention_enabled']),
            'enabled': dbus.Boolean(self.sleep_fd is not None),
            'lidMode': dbus.Boolean(self.settings['lid_mode']),
            'lidInhibitor': dbus.Boolean(self.lid_fd is not None),
            'failsafe': dbus.Boolean(self.settings['failsafe']),
            'threshold': dbus.UInt32(self.settings['threshold']),
            'lidDimming': dbus.Boolean(self.settings['lid_dimming']),
            'lockOnLidClose': dbus.Boolean(self.settings['lock_on_lid_close']),
            'timerDefaultMinutes': dbus.UInt32(self.settings['timer_minutes']),
            'timerDefaultRequireLid': dbus.Boolean(self.settings['timer_require_lid']),
            'timerDefaultRequirePrevention': dbus.Boolean(self.settings['timer_require_prevention']),
            'timerRemaining': dbus.UInt64(remaining), 'timerPhase': dbus.String('running' if remaining else 'idle'),
            'timerOutcome': dbus.String(self.timer_outcome),
            'onBattery': dbus.String('unknown' if 'on_battery' not in power else
                                     'yes' if power['on_battery'] else 'no'),
            'lidClosed': dbus.String('unknown' if power.get('lid_closed') is None else
                                     'yes' if power['lid_closed'] else 'no'),
            'batteryPercent': dbus.Double(power['percent'] if power.get('percent') is not None else -1),
            'batteryDischargeState': dbus.String(power.get('discharge', 'unknown')),
            'ready': dbus.Boolean(self.ready), 'error': dbus.String(self.error),
        }, signature='sv')

    @dbus.service.method(IFACE, in_signature='b', out_signature='', sender_keyword='sender')
    def SetPrevention(self, enabled, sender=None):
        self._authorize(sender)
        self._save({'prevention_enabled': bool(enabled)})
        if enabled:
            self._acquire()
            if self.sleep_fd is None:
                raise dbus.DBusException('sleep inhibitor not acquired', name=IFACE + '.Unavailable')
        else:
            self._release()
            if self.deadline and self.timer_require_prevention:
                self.deadline = None
        self.StateChanged(self.GetState())

    @dbus.service.method(IFACE, in_signature='b', out_signature='', sender_keyword='sender')
    def SetLidMode(self, enabled, sender=None):
        self._authorize(sender)
        self._save({'lid_mode': bool(enabled)})
        self._acquire()
        self.StateChanged(self.GetState())

    @dbus.service.method(IFACE, in_signature='bu', out_signature='', sender_keyword='sender')
    def SetFailsafe(self, enabled, threshold, sender=None):
        self._authorize(sender)
        self._save({'failsafe': bool(enabled), 'threshold': int(threshold)})
        self.failsafe_triggered = False
        self.failsafe_failures = 0
        self.failsafe_retry_at = 0
        self._refresh_power()

    @dbus.service.method(IFACE, in_signature='sv', out_signature='', sender_keyword='sender')
    def SetPreference(self, key, value, sender=None):
        self._authorize(sender)
        key = str(key)
        if key not in ('lid_dimming', 'lock_on_lid_close', 'timer_minutes',
                       'timer_require_lid', 'timer_require_prevention'):
            raise dbus.DBusException('invalid preference key', name=IFACE + '.InvalidArgument')
        expected = DEFAULTS[key]
        if type(expected) is bool:
            if type(value) not in (bool, dbus.Boolean):
                raise dbus.DBusException('invalid preference type', name=IFACE + '.InvalidArgument')
            value = bool(value)
        else:
            if type(value) not in (int, dbus.UInt32) or type(value) is bool:
                raise dbus.DBusException('invalid preference type', name=IFACE + '.InvalidArgument')
            value = int(value)
        self._save({key: value})

    @dbus.service.method(IFACE, in_signature='tbb', out_signature='', sender_keyword='sender')
    def StartTimer(self, seconds, require_lid, require_prevention, sender=None):
        self._authorize(sender)
        if self.sleep_pending:
            raise dbus.DBusException('suspend attempt is in progress', name=IFACE + '.InvalidState')
        seconds = int(seconds)
        if not 60 <= seconds <= MAX_SECONDS or seconds % 60:
            raise dbus.DBusException('invalid timer duration', name=IFACE + '.InvalidArgument')
        if require_lid and (not self.power or self.power['lid_closed'] is not True or
                            time.monotonic() - self.power['at'] > 15):
            raise dbus.DBusException('fresh closed lid state unavailable', name=IFACE + '.InvalidState')
        if require_prevention and self.sleep_fd is None:
            raise dbus.DBusException('prevention is unavailable', name=IFACE + '.InvalidState')
        self._save({'timer_minutes': seconds // 60, 'timer_require_lid': bool(require_lid),
                    'timer_require_prevention': bool(require_prevention)})
        self.deadline = boottime() + seconds
        self.timer_require_lid = bool(require_lid)
        self.timer_require_prevention = bool(require_prevention)
        self.timer_outcome = ''
        self.StateChanged(self.GetState())

    @dbus.service.method(IFACE, in_signature='', out_signature='', sender_keyword='sender')
    def CancelTimer(self, sender=None):
        self._authorize(sender)
        self.deadline = None
        self.timer_outcome = 'Timer canceled'
        if self.sleep_pending and self.sleep_origin == 'timer':
            self._pre_dispatch_abort('timer', 'timer canceled before suspend dispatch')
        self.StateChanged(self.GetState())

    @dbus.service.method(IFACE, in_signature='', out_signature='', sender_keyword='sender')
    def RegisterSession(self, sender=None):
        self._authorize(sender)
        names = dbus.Interface(self.bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        self.session_sender = sender
        self.session_pid = int(names.GetConnectionUnixProcessID(sender, timeout=2))

    @dbus.service.method(IFACE, in_signature='tb', out_signature='', sender_keyword='sender')
    def AcknowledgeSuspend(self, serial, released, sender=None):
        self._authorize(sender)
        operation = self.session_prepare
        if (operation is None or operation['sender'] != sender or
                operation['serial'] != int(serial)):
            raise dbus.DBusException('stale suspend acknowledgement', name=IFACE + '.InvalidState')
        self._finish_session_prepare(bool(released))

    @dbus.service.signal(IFACE, signature='t')
    def PrepareSuspend(self, serial):
        pass

    @dbus.service.signal(IFACE, signature='b')
    def SuspendPreparationDone(self, dispatched):
        pass

    @dbus.service.method(IFACE, in_signature='ss', out_signature='b', sender_keyword='sender')
    def FinalizeMigration(self, expected_serialized, desired_serialized, sender=None):
        names = dbus.Interface(self.bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        if int(names.GetConnectionUnixUser(sender, timeout=2)) != 0:
            raise dbus.DBusException('administrator required', name=IFACE + '.AccessDenied')
        expected = validate(json.loads(str(expected_serialized)))
        values = validate(json.loads(str(desired_serialized)))
        # All mutations run on this backend's serialized main loop. Compare
        # immediately before saving so a concurrent user change wins.
        if self.settings != expected:
            return False
        self._save(values)
        self._acquire()
        self.StateChanged(self.GetState())
        return True

    @dbus.service.signal(IFACE, signature='a{sv}')
    def StateChanged(self, state):
        pass


def main():
    logging.basicConfig(level=logging.INFO)
    if '--hold-gap' in sys.argv[1:]:
        hold_gap()
        return
    if '--start-gap' in sys.argv[1:]:
        start_gap()
        return
    backend = Backend()
    GLib.MainLoop().run()
    backend._release()


if __name__ == '__main__':
    main()
