"""Enable the staged extension after the user's next GNOME Wayland login."""

import os
import json
from pathlib import Path
import subprocess
import sys
import time


UUID = 'sleep-disabler@local'


def run(*arguments):
    try:
        return subprocess.run(['gnome-extensions', *arguments], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def runtime_registered(version):
    try:
        import dbus
    except ImportError:
        return None
    try:
        bus = dbus.SessionBus()
        app = dbus.Interface(bus.get_object('org.sleepdisabler.App', '/org/sleepdisabler/App',
                                            introspect=False), 'org.sleepdisabler.App1')
        state = app.GetState(timeout=3)
        return (bool(state.get('panelRuntimeRegistered')) and
                str(state.get('panelRuntimeVersion', '')) == str(version))
    except Exception:
        return False


def main():
    if len(sys.argv) != 2:
        return 1
    target = Path(sys.argv[1])
    if not target.is_absolute() or not target.is_dir() or target.is_symlink():
        return 1
    desktop = os.environ.get('XDG_CURRENT_DESKTOP', '').split(':')
    if 'GNOME' not in desktop or os.environ.get('XDG_SESSION_TYPE') != 'wayland':
        return 1
    home = os.environ.get('HOME', '')
    if not Path(home).is_absolute():
        return 1
    data = Path(os.environ.get('XDG_DATA_HOME') or Path(home) / '.local/share')
    if not data.is_absolute() or data / 'gnome-shell/extensions' / UUID != target:
        return 1
    try:
        with (target / 'metadata.json').open(encoding='utf-8') as stream:
            version = json.load(stream)['version']
        if type(version) is not int or version < 1:
            return 1
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    for attempt in range(12):
        info = run('info', UUID)
        if info and info.returncode == 0:
            paths = [line.partition(':')[2].strip() for line in info.stdout.splitlines()
                     if line.lstrip().startswith('Path:')]
            if len(paths) != 1 or Path(paths[0]) not in (target, target.resolve()):
                return 1
            enabled = run('list', '--enabled')
            if enabled and enabled.returncode == 0:
                if UUID not in enabled.stdout.splitlines():
                    run('enable', UUID)
                    enabled = run('list', '--enabled')
                if enabled and enabled.returncode == 0 and UUID in enabled.stdout.splitlines():
                    active = run('list', '--active')
                    if active and active.returncode == 0 and UUID in active.stdout.splitlines():
                        registered = runtime_registered(version)
                        if registered is not False:
                            return 0
        if attempt < 11:
            time.sleep(2)
    return 1


if __name__ == '__main__':
    sys.exit(main())
