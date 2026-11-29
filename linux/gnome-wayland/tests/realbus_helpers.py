"""Helpers for test_system_backend_realbus.py. Only ever talks to the private bus
named by DBUS_SYSTEM_BUS_ADDRESS (a throwaway dbus-daemon); never the real system bus.

  python3 -I realbus_helpers.py fakes            fake login1 + UPower
  python3 -I realbus_helpers.py backend DIR SEC  real Backend from DIR, polling every 0.5 s
"""
import json
import os
import sys
import threading
import time

ADDRESS = os.environ.get('DBUS_SYSTEM_BUS_ADDRESS', '')
if not ADDRESS.startswith('unix:path=/tmp/') and not ADDRESS.startswith('unix:path=/var/folders/'):
    raise SystemExit('refusing to run without a private test bus address')

import dbus
import dbus.mainloop.glib
import dbus.service
from gi.repository import GLib


def fakes():
    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bus = dbus.SystemBus()
    keep = []

    class Login(dbus.service.Object):
        @dbus.service.method('org.freedesktop.login1.Manager', in_signature='ssss', out_signature='h')
        def Inhibit(self, what, who, why, mode):
            read, write = os.pipe()
            keep.append(write)
            return dbus.types.UnixFd(read)

        @dbus.service.method('org.freedesktop.login1.Manager', in_signature='', out_signature='s')
        def CanSuspend(self):
            return 'yes'

    class Props(dbus.service.Object):
        def __init__(self, path, values):
            super().__init__(bus, path)
            self.values = values

        @dbus.service.method('org.freedesktop.DBus.Properties', in_signature='s', out_signature='a{sv}')
        def GetAll(self, _iface):
            return dbus.Dictionary(self.values, signature='sv')

    class UPower(Props):
        @dbus.service.method('org.freedesktop.UPower', in_signature='', out_signature='ao')
        def EnumerateDevices(self):
            return [dbus.ObjectPath('/org/freedesktop/UPower/devices/battery_BAT0')]

    name1 = dbus.service.BusName('org.freedesktop.login1', bus)
    Login(name1, '/org/freedesktop/login1')
    name2 = dbus.service.BusName('org.freedesktop.UPower', bus)
    UPower('/org/freedesktop/UPower', {'OnBattery': dbus.Boolean(False), 'LidIsPresent': dbus.Boolean(True),
                                       'LidIsClosed': dbus.Boolean(True)})
    Props('/org/freedesktop/UPower/devices/battery_BAT0', {
        'Type': dbus.UInt32(2), 'PowerSupply': dbus.Boolean(True), 'IsPresent': dbus.Boolean(True),
        'Percentage': dbus.Double(80.0), 'State': dbus.UInt32(1)})
    print('FAKES READY', flush=True)
    GLib.MainLoop().run()


def backend(source, seconds):
    sys.path.insert(0, source)
    created = []
    original = dbus.SystemBus

    def recording(*args, **kwargs):
        created.append({'private': bool(kwargs.get('private', False)),
                        'thread': threading.current_thread().name})
        return original(*args, **kwargs)
    dbus.SystemBus = recording
    import system_backend as module
    module.POLL_SECONDS = 0.5
    # GLib.timeout_add_seconds cannot do sub-second polling; use millisecond timers in tests.
    real_add = GLib.timeout_add_seconds
    GLib.timeout_add_seconds = lambda interval, fn, *a: (
        GLib.timeout_add(int(interval * 1000), fn, *a) if interval < 1 else real_add(interval, fn, *a))
    polls = []
    real_refresh = module.Backend._refresh_power

    def counting(self, continuation=None):
        polls.append(time.monotonic())
        return real_refresh(self, continuation)
    module.Backend._refresh_power = counting

    class FakeStore:
        def load(self):
            return 4242, module.validate({'prevention_enabled': True, 'lid_mode': True})

    try:
        backend_obj = module.Backend(store=FakeStore(), ready_fn=lambda: None, gap_fn=lambda: None)
    except TypeError:  # pre-fix code has no gap_fn
        backend_obj = module.Backend(store=FakeStore(), ready_fn=lambda: None)
    probe = dbus.bus.BusConnection(ADDRESS)
    latencies, failures, states = [], [], []

    def ask():
        started = time.monotonic()

        def ok(state):
            latencies.append(time.monotonic() - started)
            states.append({'ready': bool(state['ready']), 'enabled': bool(state['enabled']),
                           'lidInhibitor': bool(state['lidInhibitor']),
                           'percent': float(state['batteryPercent']), 'error': str(state['error'])})
        probe.call_async('org.sleepdisabler.System', '/org/sleepdisabler/System',
                         'org.sleepdisabler.System1', 'GetState', '', (), ok,
                         lambda err: failures.append(str(err)), timeout=2)
        return True
    GLib.timeout_add(300, ask)
    loop = GLib.MainLoop()
    GLib.timeout_add(int(float(seconds) * 1000), loop.quit)
    loop.run()
    print(json.dumps({'polls': len(polls), 'created': created, 'threads': threading.active_count(),
                      'state_replies': len(latencies), 'max_latency': max(latencies, default=None),
                      'failures': failures, 'last_state': states[-1] if states else None,
                      'power': {k: v for k, v in (backend_obj.power or {}).items() if k != 'at'}}),
          flush=True)


if __name__ == '__main__':
    if sys.argv[1] == 'fakes':
        fakes()
    else:
        backend(sys.argv[2], sys.argv[3])
