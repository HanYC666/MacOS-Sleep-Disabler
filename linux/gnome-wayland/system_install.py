#!/usr/bin/python3
"""Privileged, transactional system backend installer. Never performs a sleep test."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import signal
import socket
import stat
import subprocess
import sys
import time
import uuid

SOURCE = Path(__file__).resolve().parent
if __name__ == '__main__':
    if os.geteuid() != 0:
        raise SystemExit('administrator authentication required')
    for _staged in (SOURCE, SOURCE / 'system_install.py', SOURCE / 'backend_state.py',
                    SOURCE / 'system_backend.py', SOURCE / 'sleep_guard.py',
                    SOURCE / 'sleep-disabler-system.service'):
        for _part in reversed((_staged, *_staged.parents)):
            _info = _part.lstat()
            if (stat.S_ISLNK(_info.st_mode) or _info.st_uid != 0 or
                    _info.st_mode & 0o022 or
                    (_part != _staged and not stat.S_ISDIR(_info.st_mode)) or
                    (_part == _staged and _part != SOURCE and not stat.S_ISREG(_info.st_mode))):
                raise SystemExit('unsafe root-owned installer stage: ' + str(_part))
sys.path.insert(0, str(SOURCE))
from backend_state import Store, validate

UNIT = 'sleep-disabler-system.service'
BRIDGE_UNIT = 'sleep-disabler-install-bridge.service'
ROOT_PROGRAM = Path('/usr/local/libexec/sleep-disabler')
ROOT_UNIT = Path('/etc/systemd/system') / UNIT
POLICY = Path('/etc/dbus-1/system.d/org.sleepdisabler.System.conf')
MIGRATION = Path('/var/lib/sleep-disabler/migration.json')
LOCK = Path('/var/lib/sleep-disabler/install.lock')
STABLE_SECONDS = 30
STABLE_INTERVAL = 2
BACKEND_VERSION = 2
SYSTEMCTL_TIMEOUT = 60
MARKER = '# Managed by Sleep Disabler system backend v1\n'
POLICY_BYTES = b'''<!-- Managed by Sleep Disabler system backend v1 -->
<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-BUS Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <policy user="root"><allow own="org.sleepdisabler.System"/></policy>
  <policy context="default"><allow send_destination="org.sleepdisabler.System"/></policy>
</busconfig>
'''
GUARD_MARKER = '# Managed by Sleep Disabler system guard v1\n'
GUARD_UNITS = tuple('systemd-' + name + '.service' for name in
                    ('suspend', 'hibernate', 'hybrid-sleep', 'suspend-then-hibernate'))
GUARD_DROPIN_NAME = '90-sleep-disabler-guard.conf'
GUARD_DROPIN = (GUARD_MARKER + '[Service]\nExecCondition=/usr/bin/python3 -I '
                '/usr/local/libexec/sleep-disabler/sleep_guard.py\n').encode()


def build_digest(source=SOURCE):
    digest = hashlib.sha256()
    for name in ('backend_state.py', 'system_backend.py'):
        data = (source / name).read_bytes()
        digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
    return digest.hexdigest()


def protected(path):
    for item in reversed((path, *path.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('unsafe privileged path: ' + str(item))
        if item != path and not stat.S_ISDIR(info.st_mode):
            raise ValueError('non-directory privileged ancestor: ' + str(item))


def run(*args, timeout=30):
    subprocess.run(args, check=True, timeout=timeout)


def systemctl(*args):
    run('/usr/bin/systemctl', *args, timeout=SYSTEMCTL_TIMEOUT)


def service_snapshot():
    result = subprocess.run(('/usr/bin/systemctl', 'show', UNIT, '--property=ActiveState',
        '--property=UnitFileState', '--property=MainPID', '--property=NeedDaemonReload', '--property=NRestarts'),
        check=True, capture_output=True, text=True, timeout=10)
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    return {'active': values.get('ActiveState') == 'active',
            'enabled': values.get('UnitFileState') == 'enabled',
            'pid': int(values.get('MainPID', '0')),
            'reload': values.get('NeedDaemonReload') == 'yes',
            'restarts': int(values.get('NRestarts', '0') or 0)}


class Bridge:
    """A transient root service retains protection if this installer exits."""
    def __enter__(self):
        active = subprocess.run(('/usr/bin/systemctl', 'is-active', '--quiet', BRIDGE_UNIT),
                                timeout=5).returncode == 0
        if active:
            # A bridge left by an interrupted run still holds the blocks; adopt it only
            # when its inhibitors are proven, otherwise refuse.
            if not bridge_ready():
                raise RuntimeError('prior installer bridge remains active; recover it first')
            return self
        run('/usr/bin/systemd-run', '--unit=' + BRIDGE_UNIT, '--collect',
            '--property=Type=notify', '--property=NotifyAccess=main',
            '--property=TimeoutStartSec=15', '--property=Restart=no',
            '--property=NoNewPrivileges=yes', '--property=ProtectHome=yes',
            '/usr/bin/python3', '-I', '-B', str(SOURCE / 'system_install.py'), 'hold-bridge')
        deadline = time.monotonic() + 15
        while not bridge_ready():
            if time.monotonic() >= deadline:
                raise RuntimeError('independent installer bridge readiness was not proven')
            time.sleep(0.2)
        return self

    def __exit__(self, _type, _value, _traceback):
        systemctl('stop', BRIDGE_UNIT)


def bridge_ready():
    import dbus
    result = subprocess.run(('/usr/bin/systemctl', 'show', BRIDGE_UNIT,
        '--property=ActiveState', '--property=MainPID'), check=True,
        capture_output=True, text=True, timeout=5)
    values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
    pid = int(values.get('MainPID', '0'))
    if values.get('ActiveState') != 'active' or pid <= 0:
        return False
    bus = dbus.SystemBus(private=True)
    try:
        login = dbus.Interface(bus.get_object('org.freedesktop.login1',
            '/org/freedesktop/login1'), 'org.freedesktop.login1.Manager')
        records = login.ListInhibitors(timeout=3)
        return all(any(len(row) == 6 and what in str(row[0]).split(':') and
                       str(row[1]) == 'Sleep Disabler installer' and
                       str(row[2]) == 'Backend upgrade bridge' and
                       str(row[3]) == 'block' and int(row[4]) == 0 and
                       int(row[5]) == pid for row in records)
                   for what in ('sleep', 'handle-lid-switch'))
    finally:
        bus.close()


def hold_bridge():
    import dbus
    bus = dbus.SystemBus(private=True)
    login = dbus.Interface(bus.get_object('org.freedesktop.login1',
        '/org/freedesktop/login1'), 'org.freedesktop.login1.Manager')
    fds = [login.Inhibit(what, 'Sleep Disabler installer', 'Backend upgrade bridge',
            'block', timeout=3).take() for what in ('sleep', 'handle-lid-switch')]
    address = os.environ['NOTIFY_SOCKET']
    if address.startswith('@'):
        address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(address)
        sock.sendall(b'READY=1')
    while True:
        signal.pause()


def reload_bus():
    import dbus
    bus = dbus.SystemBus(private=True)
    try:
        dbus.Interface(bus.get_object('org.freedesktop.DBus', '/org/freedesktop/DBus'),
                       'org.freedesktop.DBus').ReloadConfig(timeout=5)
    finally:
        bus.close()


def backend_ready(expected_uid, digest, previous_pid=0):
    import dbus
    bus = dbus.SystemBus(private=True)
    try:
        names = dbus.Interface(bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        owner = str(names.GetNameOwner('org.sleepdisabler.System', timeout=2))
        if int(names.GetConnectionUnixUser(owner, timeout=2)) != 0:
            return False
        pid = int(names.GetConnectionUnixProcessID(owner, timeout=2))
        service = service_snapshot()
        if (pid <= 0 or pid == previous_pid or not service['active'] or
                service['pid'] != pid or service['reload']):
            return False
        state = dbus.Interface(bus.get_object(owner, '/org/sleepdisabler/System',
            introspect=False), 'org.sleepdisabler.System1').GetState(timeout=2)
        # Only the new code must report the new version; a rollback proves the old digest.
        wanted = BACKEND_VERSION if digest == build_digest() else None
        if not ((wanted is None or int(state['backendVersion']) == wanted) and int(state['ownerUID']) == expected_uid and
                str(state['buildDigest']) == digest and bool(state['ready']) and
                (not bool(state['desired']) or bool(state['enabled'])) and
                (not bool(state['desired']) or not bool(state['lidMode']) or
                 bool(state['lidInhibitor']))):
            return False
        if bool(state['desired']):
            login = dbus.Interface(bus.get_object('org.freedesktop.login1',
                '/org/freedesktop/login1'), 'org.freedesktop.login1.Manager')
            records = login.ListInhibitors(timeout=3)
            for what, reason in (('sleep', 'Persistent sleep prevention'),
                                 ('handle-lid-switch', 'Persistent lid prevention')):
                if what != 'sleep' and not bool(state['lidMode']):
                    continue
                if not any(len(row) == 6 and what in str(row[0]).split(':') and
                           str(row[1]) == 'Sleep Disabler system' and
                           str(row[2]) == reason and str(row[3]) == 'block' and
                           int(row[4]) == 0 and int(row[5]) == pid for row in records):
                    return False
        return True
    finally:
        bus.close()


def _tolerant(ready, *args):
    # A hung or restarting backend answers NoReply/timeouts; that means not ready yet.
    try:
        return ready(*args)
    except (OSError, subprocess.SubprocessError):
        return False
    except Exception as exc:
        if type(exc).__name__ == 'DBusException':
            return False
        raise


def destinations(source=SOURCE, root=Path('/')):
    result = {
        root / ROOT_PROGRAM.relative_to('/') / 'backend_state.py':
            (source / 'backend_state.py').read_bytes(),
        root / ROOT_PROGRAM.relative_to('/') / 'system_backend.py':
            (source / 'system_backend.py').read_bytes(),
        root / ROOT_PROGRAM.relative_to('/') / 'sleep_guard.py':
            GUARD_MARKER.encode() + (source / 'sleep_guard.py').read_bytes(),
        root / ROOT_UNIT.relative_to('/'): MARKER.encode() + (source / UNIT).read_bytes(),
        root / POLICY.relative_to('/'): POLICY_BYTES,
    }
    result.update({root / 'etc/systemd/system' / (unit + '.d') / GUARD_DROPIN_NAME: GUARD_DROPIN
                   for unit in GUARD_UNITS})
    return result


def install(uid, settings, *, source=SOURCE, root=Path('/'), execute=systemctl,
            bus_reload=reload_bus, ready=backend_ready, snapshot=service_snapshot,
            bridge_factory=Bridge, stable_seconds=STABLE_SECONDS, stable_interval=STABLE_INTERVAL,
            sleeper=time.sleep, clock=time.monotonic, progress=None):
    """Fake root/commands may be injected by isolated tests only."""
    settings = validate(settings)
    targets = destinations(source, root)
    for target, data in targets.items():
        protected(target) if root == Path('/') else None
        if target.exists():
            old = target.read_bytes()
            if target.name == 'sleep_guard.py':
                if not old.startswith(b'# Managed by Sleep Disabler system guard v1\n'):
                    raise ValueError('unmanaged sleep guard conflict')
            elif target.name.endswith('.conf') and target.name == '90-sleep-disabler-guard.conf':
                if not old.startswith(b'# Managed by Sleep Disabler system guard v1\n'):
                    raise ValueError('unmanaged guard drop-in conflict')
            elif target.name == UNIT and not old.startswith(MARKER.encode()):
                raise ValueError('unmanaged system unit conflict')
            elif target.name == POLICY.name and not old.startswith(b'<!-- Managed by Sleep Disabler'):
                raise ValueError('unmanaged bus policy conflict')
            elif target.name in ('backend_state.py', 'system_backend.py') and not old.startswith(
                    (b'"""', b'#!/usr/bin/python3')):
                raise ValueError('unmanaged backend module conflict')
        if target.suffix == '.py':
            compile(data.split(b'\n', 1)[1] if target.name == 'sleep_guard.py' else data,
                    str(target), 'exec')
    state_path = root / 'var/lib/sleep-disabler/state.json'
    marker_path = root / MIGRATION.relative_to('/')
    if root == Path('/'):
        for managed in (state_path, marker_path, root / 'var/lib/sleep-disabler/install-history'):
            protected(managed)
    old_state = state_path.read_bytes() if state_path.exists() else None
    old_marker = marker_path.read_bytes() if marker_path.exists() else None
    backups = {target: target.read_bytes() if target.exists() else None for target in targets}
    old_service = snapshot()
    new_digest = build_digest(source)
    old_digest = None
    old_program = root / ROOT_PROGRAM.relative_to('/')
    if old_service['active']:
        if (backups.get(old_program / 'backend_state.py') is None or
                backups.get(old_program / 'system_backend.py') is None):
            raise RuntimeError('active backend has no managed code to restore')
        digest = hashlib.sha256()
        for name in ('backend_state.py', 'system_backend.py'):
            data = backups[old_program / name]
            digest.update(name.encode() + b'\0' + len(data).to_bytes(8, 'big') + data)
        old_digest = digest.hexdigest()
    history = root / 'var/lib/sleep-disabler/install-history' / uuid.uuid4().hex
    history.mkdir(mode=0o700, parents=True, exist_ok=False)
    receipt = history / 'transaction.json'
    def record(status):
        receipt.write_text(json.dumps({'status': status, 'targets': [str(p) for p in targets]}))
        receipt.chmod(0o600)
    record('deploying')
    if progress is None:
        def progress(message):
            print(message, file=sys.stderr, flush=True)
    bridge = bridge_factory()
    bridge.__enter__()
    release_bridge = False
    # Once the bridge holds the blocks, an interrupt must not abort the replacement or
    # start a rollback half-way: defer it until the transaction is settled.
    deferred = []
    saved_handlers = {}
    def defer(signum, _frame):
        deferred.append(signum)
        progress('Interrupt deferred: backend replacement is in progress and must finish '
                 'verification; the sleep and lid blocks stay held.')
    try:
        for name in ('SIGINT', 'SIGTERM', 'SIGHUP'):
            number = getattr(signal, name)
            saved_handlers[number] = signal.signal(number, defer)
    except ValueError:
        saved_handlers = {}
    try:
        store = Store(state_path)
        if old_state is None:
            provisional = dict(settings, prevention_enabled=True)
            if root == Path('/'):
                store.save(uid, provisional)
            else:
                # The test root is deliberately not root-owned.
                state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                state_path.write_text(json.dumps({'schema': 1, 'owner_uid': uid,
                                                  'settings': provisional}))
            marker_path.write_text(json.dumps({'owner_uid': uid, 'settings': settings}))
            marker_path.chmod(0o600)
        else:
            if root == Path('/'):
                installed_uid, _ = store.load()
            else:
                installed_uid = json.loads(old_state)['owner_uid']
            if installed_uid != uid:
                raise ValueError('installation UID differs from existing backend')
        for target, data in targets.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name('.' + target.name + '.' + uuid.uuid4().hex)
            with temporary.open('xb') as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o644)
            os.replace(temporary, target)
        execute('daemon-reload')
        bus_reload()
        execute('enable', UNIT)
        execute('restart', UNIT)
        deadline = time.monotonic() + 25
        while not _tolerant(ready, uid, new_digest, old_service['pid']):
            if time.monotonic() >= deadline:
                raise RuntimeError('system backend readiness was not proven')
            time.sleep(0.25)
        # READY alone is not proof: a backend that crashes shortly afterwards would leave
        # no inhibitor once the bridge and old agent are gone. Require continuous health
        # (same PID, no restarts, inhibitors held) before the bridge is released.
        first = snapshot()
        window_start = clock()
        stable_until = window_start + stable_seconds
        reported = -1
        progress('Backend started; verifying stability for %ds. Do not interrupt.' %
                 stable_seconds)
        while True:
            try:
                healthy = ready(uid, new_digest, old_service['pid'])
            except Exception as exc:
                raise RuntimeError('system backend failed its stability window: ' + str(exc))
            current = snapshot()
            if (not healthy or not current['active'] or current['pid'] != first['pid'] or
                    current.get('restarts', 0) != first.get('restarts', 0)):
                raise RuntimeError('system backend was not stable after readiness')
            elapsed = int(clock() - window_start)
            if elapsed // 5 != reported:
                reported = elapsed // 5
                progress('Verifying backend stability (%ds/%ds)...' %
                         (min(elapsed, stable_seconds), stable_seconds))
            if clock() >= stable_until:
                break
            sleeper(stable_interval)
        record('committed')
        release_bridge = True
    except BaseException:
        new_service = snapshot()
        execute('stop', UNIT)
        for target, data in backups.items():
            if data is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(data)
        for path, data in ((state_path, old_state), (marker_path, old_marker)):
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
                path.chmod(0o600)
        execute('daemon-reload')
        bus_reload()
        if old_service['enabled']:
            execute('enable', UNIT)
        else:
            execute('disable', UNIT)
        if old_service['active']:
            execute('restart', UNIT)
            deadline = time.monotonic() + 25
            while not _tolerant(ready, uid, old_digest, new_service['pid']):
                if time.monotonic() >= deadline:
                    raise RuntimeError('rollback could not prove prior backend active under bridge')
                time.sleep(0.25)
        else:
            execute('stop', UNIT)
            restored = snapshot()
            if restored['active'] or restored['enabled'] != old_service['enabled']:
                raise RuntimeError('rollback could not prove prior service state under bridge')
        record('rolled-back')
        release_bridge = True
        raise
    finally:
        for number, handler in saved_handlers.items():
            signal.signal(number, handler)
        if release_bridge:
            try:
                bridge.__exit__(None, None, None)
            except BaseException:
                record('recovery-required')
                raise
        else:
            record('recovery-required')
    return history


def finalize(uid, settings):
    settings = validate(settings)
    protected(MIGRATION)
    marker = json.loads(MIGRATION.read_text()) if MIGRATION.exists() else None
    if marker is None:
        return
    if marker.get('owner_uid') != uid:
        raise ValueError('migration belongs to a different UID')
    desired = validate(marker.get('settings'))
    installed_uid, current = Store().load()
    if installed_uid != uid:
        raise ValueError('migration state belongs to a different UID')
    # A retry must never replay an old user preference over settings changed
    # through the canonical backend since the initial prepare.
    if current != dict(desired, prevention_enabled=True):
        MIGRATION.unlink()
        return
    import dbus
    bus = dbus.SystemBus(private=True)
    try:
        names = dbus.Interface(bus.get_object('org.freedesktop.DBus',
                               '/org/freedesktop/DBus'), 'org.freedesktop.DBus')
        owner = str(names.GetNameOwner('org.sleepdisabler.System', timeout=2))
        dbus.Interface(bus.get_object(owner, '/org/sleepdisabler/System', introspect=False),
                       'org.sleepdisabler.System1').FinalizeMigration(
                           json.dumps(dict(desired, prevention_enabled=True)),
                           json.dumps(desired), timeout=5)
    finally:
        bus.close()
    MIGRATION.unlink()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'finalize', 'hold-bridge'))
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error('sudo administrator authentication is required')
    if args.action == 'hold-bridge':
        hold_bridge()
        return
    uid = int(os.environ.get('SUDO_UID', '-1'))
    if uid <= 0 or pwd.getpwuid(uid).pw_uid != uid:
        parser.error('SUDO_UID must identify the installing user')
    settings = validate(json.load(sys.stdin))
    protected(LOCK)
    LOCK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with LOCK.open('a') as stream:
        os.fchmod(stream.fileno(), 0o600)
        fcntl.flock(stream, fcntl.LOCK_EX)
        if args.action == 'prepare':
            install(uid, settings)
        else:
            finalize(uid, settings)


if __name__ == '__main__':
    main()
