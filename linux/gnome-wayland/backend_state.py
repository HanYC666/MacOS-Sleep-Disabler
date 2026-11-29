"""Small, root-owned settings contract shared by the backend and installer."""
import json
import os
from pathlib import Path
import stat
import uuid

STATE_DIR = Path('/var/lib/sleep-disabler')
STATE_FILE = STATE_DIR / 'state.json'
SCHEMA = 1
MAX_SECONDS = 365 * 86400 + 23 * 3600 + 59 * 60
DEFAULTS = {
    'prevention_enabled': False, 'lid_mode': False, 'failsafe': False,
    'threshold': 20, 'timer_minutes': 30, 'timer_require_lid': False,
    'timer_require_prevention': False, 'lid_dimming': False,
    'lock_on_lid_close': True,
}


def validate(values):
    if type(values) is not dict or set(values) - set(DEFAULTS):
        raise ValueError('unknown or malformed setting')
    result = dict(DEFAULTS)
    result.update(values)
    for key in DEFAULTS:
        value = result[key]
        if key == 'threshold':
            if type(value) is not int or not 1 <= value <= 99:
                raise ValueError('invalid threshold')
        elif key == 'timer_minutes':
            if type(value) is not int or not 1 <= value <= MAX_SECONDS // 60:
                raise ValueError('invalid timer duration')
        elif type(value) is not bool:
            raise ValueError('invalid ' + key)
    return result


def _secure_dir(path):
    # Every component of the privileged path must be administrator-controlled.
    for item in reversed((path, *path.parents)):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError('unsafe root state directory: ' + str(item))


class Store:
    def __init__(self, path=STATE_FILE):
        self.path = Path(path)

    def load(self):
        _secure_dir(self.path.parent)
        fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                    info.st_mode & 0o077 or info.st_size > 8192):
                raise ValueError('unsafe root state file')
            with os.fdopen(fd, 'r', encoding='utf-8', closefd=False) as stream:
                data = json.load(stream)
        finally:
            os.close(fd)
        if (type(data) is not dict or data.get('schema') != SCHEMA or
                type(data.get('owner_uid')) is not int or data['owner_uid'] <= 0 or
                type(data.get('settings')) is not dict):
            raise ValueError('invalid root state envelope')
        return data['owner_uid'], validate(data['settings'])

    def save(self, uid, settings):
        if os.geteuid() != 0:
            raise PermissionError('root-owned state requires administrator access')
        if type(uid) is not int or uid <= 0:
            raise ValueError('invalid installation UID')
        settings = validate(settings)
        _secure_dir(self.path.parent)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _secure_dir(self.path.parent)
        if self.path.exists() or self.path.is_symlink():
            existing_uid, _ = self.load()
            if uid != existing_uid:
                raise ValueError('installation UID cannot change')
        temporary = self.path.parent / ('.state-' + uuid.uuid4().hex)
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', closefd=False) as stream:
                json.dump({'schema': SCHEMA, 'owner_uid': uid, 'settings': settings}, stream,
                          sort_keys=True)
                stream.flush()
                os.fsync(fd)
            os.replace(temporary, self.path)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            os.close(fd)
            if temporary.exists():
                temporary.unlink()
