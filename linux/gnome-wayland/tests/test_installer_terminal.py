"""Real POSIX controlling-terminal regression with a fail-closed sudo stub."""

import fcntl
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


SOURCE = Path(__file__).parents[1]
DRIVER = r'''
import fcntl, importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('core', os.environ['CORE_SOURCE'])
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)
if os.environ.get('BASELINE_SESSION') == '1':
    original = core.subprocess.Popen
    def detached(*args, **kwargs):
        kwargs['start_new_session'] = True
        return original(*args, **kwargs)
    core.subprocess.Popen = detached
lock = os.open(os.environ['LOCK_PATH'], os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(lock, fcntl.LOCK_EX)
sys.exit(core.run_installer(Path(os.environ['FAKE_SOURCE']), sys.executable, lock))
'''


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / 'source'
        self.bin = self.root / 'bin'
        self.source.mkdir()
        self.bin.mkdir()
        self.lock = self.root / 'installer.lock'
        sudo = self.bin / 'sudo'
        sudo.write_text(f'''#!{sys.executable}
import os, sys
args = sys.argv[1:]
if args not in (['-v'], ['prepare'], ['finalize'], ['cleanup']):
    print('fake sudo rejected command', file=sys.stderr)
    sys.exit(77)
try:
    tty = os.open('/dev/tty', os.O_RDWR)
except OSError:
    print('NO_TTY', file=sys.stderr)
    sys.exit(1)
try:
    if args in (['-v'], ['finalize']):
        os.write(tty, b'TOKEN?')
        answer = bytearray()
        while not answer.endswith(b'\\n') and len(answer) < 32:
            answer.extend(os.read(tty, 1))
        if answer.strip() != b'dummy':
            sys.exit(2)
    if args in (['prepare'], ['finalize']) and sys.stdin.read().strip() != 'settings':
        sys.exit(3)
    if args == ['cleanup']:
        open(os.environ['CLEANUP_MARKER'], 'w').write('done')
finally:
    os.close(tty)
''')
        sudo.chmod(0o755)
        (self.source / 'install.sh').write_text('''#!/bin/sh
set -eu
trap 'sudo cleanup; exit 2' TERM INT
"$PYTHON" -c 'import os; os.fstat(int(os.environ["SLEEP_DISABLER_INSTALL_LOCK_FD"]))'
sudo -v || exit 1
printf settings | sudo prepare || exit 1
printf 'PREPARED\\n'
if [ "${INTERRUPT_TEST:-0}" = 1 ]; then
    printf 'INTERRUPT_READY\\n'
    sleep 0.5
fi
printf settings | sudo finalize || exit 1
printf 'FINISHED\\n'
''')
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + '/bin:/usr/bin',
                        CORE_SOURCE=str(SOURCE / 'core_install.py'), FAKE_SOURCE=str(self.source),
                        LOCK_PATH=str(self.lock), CLEANUP_MARKER=str(self.root / 'cleanup'),
                        PYTHON=sys.executable)
        self.assertEqual(shutil.which('sudo', path=self.env['PATH']), str(sudo))

    def run_pty(self, *, baseline=False, interrupt=False):
        env = dict(self.env, BASELINE_SESSION='1' if baseline else '0',
                   INTERRUPT_TEST='1' if interrupt else '0')
        pid, master = pty.fork()
        if pid == 0:
            os.execve(sys.executable, [sys.executable, '-c', DRIVER], env)
        output = bytearray()
        prompts = 0
        sent_signal = False
        status = None
        deadline = time.monotonic() + 8
        try:
            while time.monotonic() < deadline:
                readable, _, _ = select.select([master], [], [], 0.05)
                if readable:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b''
                    if chunk:
                        output.extend(chunk)
                        while output.count(b'TOKEN?') > prompts:
                            prompts += 1
                            os.write(master, b'dummy\n')
                if interrupt and not sent_signal and b'INTERRUPT_READY' in output:
                    os.kill(pid, signal.SIGTERM)
                    sent_signal = True
                done, child_status = os.waitpid(pid, os.WNOHANG)
                if done:
                    status = child_status
                    break
            else:
                self.fail('PTY installer exceeded 8-second bound: ' + repr(bytes(output)))
        finally:
            os.close(master)
            if status is None:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status), bytes(output), prompts

    def assert_lock_released(self):
        with self.lock.open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_detached_baseline_fails_and_same_session_prompts_twice(self):
        code, output, prompts = self.run_pty(baseline=True)
        self.assertEqual(code, 1, output)
        self.assertIn(b'NO_TTY', output)
        self.assertEqual(prompts, 0)
        self.assert_lock_released()
        code, output, prompts = self.run_pty()
        self.assertEqual(code, 0, output)
        self.assertEqual(prompts, 2, output)
        self.assertIn(b'FINISHED', output)
        self.assert_lock_released()

    def test_interruption_forwards_to_shell_and_releases_lock(self):
        code, output, prompts = self.run_pty(interrupt=True)
        self.assertEqual(code, 2, output)
        self.assertEqual(prompts, 1, output)
        self.assertEqual((self.root / 'cleanup').read_text(), 'done')
        self.assertNotIn(b'FINISHED', output)
        self.assert_lock_released()

    def test_no_controlling_terminal_fails_closed(self):
        result = subprocess.run([sys.executable, '-c', DRIVER], env=self.env,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                start_new_session=True, timeout=8)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn('NO_TTY', result.stderr)
        self.assert_lock_released()


if __name__ == '__main__':
    unittest.main()
