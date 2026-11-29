#!/usr/bin/python3
"""Read-only ExecCondition for systemd sleep services.

No suspend, settings, or inhibitor mutations are performed here. Exit 0 allows
the service to continue, 1 skips it because this app holds a sleep block, and
255 fails the service when inhibitor state cannot be established.
"""

import json
import os
import stat
import sys


def root_prevention_state():
    directory = '/var/lib/sleep-disabler'
    path = directory + '/state.json'
    try:
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('unsafe backend state directory')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & 0o077 or info.st_size > 8192):
            raise ValueError('unsafe backend state file')
        data = json.loads(os.read(fd, 8193))
    finally:
        os.close(fd)
    if (type(data) is not dict or data.get('schema') != 1 or
            type(data.get('owner_uid')) is not int or data['owner_uid'] <= 0 or
            type(data.get('settings')) is not dict or
            type(data['settings'].get('prevention_enabled')) is not bool):
        raise ValueError('invalid backend state')
    return data['settings']['prevention_enabled']


def prevention_held(inhibitors):
    for inhibitor in inhibitors:
        if len(inhibitor) != 6:
            raise ValueError('Malformed login1 inhibitor record')
        what, who, why, mode, uid, pid = inhibitor
        if (not all(isinstance(item, str) for item in (what, who, why, mode)) or
                not isinstance(uid, int) or isinstance(uid, bool) or uid < 0 or
                not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0):
            raise ValueError('Malformed login1 inhibitor fields')
        if ('sleep' in what.split(':') and mode == 'block' and
                who == 'Sleep Disabler' and why == 'Keep this session awake'):
            return True
    return False


def read_inhibitors():
    import dbus

    bus = dbus.SystemBus(private=True)
    try:
        manager = dbus.Interface(bus.get_object('org.freedesktop.login1',
                                '/org/freedesktop/login1', introspect=False),
                                 'org.freedesktop.login1.Manager')
        return manager.ListInhibitors(timeout=2)
    finally:
        bus.close()


def main():
    try:
        enabled = root_prevention_state()
        if enabled is not None:
            if not enabled:
                return 0
            import dbus
            bus = dbus.SystemBus(private=True)
            try:
                names = dbus.Interface(bus.get_object('org.freedesktop.DBus',
                    '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
                owner = str(names.GetNameOwner('org.sleepdisabler.System', timeout=2))
                pid = int(names.GetConnectionUnixProcessID(owner, timeout=2))
                uid = int(names.GetConnectionUnixUser(owner, timeout=2))
                backend = dbus.Interface(bus.get_object(owner, '/org/sleepdisabler/System',
                    introspect=False), 'org.sleepdisabler.System1')
                state = backend.GetState(timeout=2)
                if (uid != 0 or pid <= 0 or not bool(state['ready']) or
                        not bool(state['desired']) or not bool(state['enabled'])):
                    raise ValueError('trusted backend is not ready and enabled')
                records = dbus.Interface(bus.get_object('org.freedesktop.login1',
                    '/org/freedesktop/login1', introspect=False),
                    'org.freedesktop.login1.Manager').ListInhibitors(timeout=2)
                if not any(len(row) == 6 and 'sleep' in str(row[0]).split(':') and
                           str(row[1]) == 'Sleep Disabler system' and
                           str(row[2]) == 'Persistent sleep prevention' and
                           str(row[3]) == 'block' and int(row[4]) == 0 and
                           int(row[5]) == pid for row in records):
                    raise ValueError('trusted backend inhibitor is missing')
            finally:
                bus.close()
            print('Sleep Disabler: trusted system prevention is on; sleep service skipped',
                  file=sys.stderr)
            return 1
        if prevention_held(read_inhibitors()):
            print('Sleep Disabler: sleep prevention is on; sleep service skipped', file=sys.stderr)
            return 1
        return 0
    except Exception as error:
        print(f'Sleep Disabler: inhibitor state unavailable; sleep service blocked: {error}',
              file=sys.stderr)
        return 255


if __name__ == '__main__':
    sys.exit(main())
