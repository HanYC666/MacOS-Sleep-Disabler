"""Run the real Backend poll loop under a throwaway private dbus-daemon (T110.4).

Skipped when dbus-python, PyGObject or dbus-daemon are missing. Uses fake login1/UPower
services on the private bus only; no real system bus, service, or sleep is touched.
Set SD_BACKEND_DIR to run against another checkout of the backend (pre-fix check).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
HELPERS = os.path.join(HERE, 'realbus_helpers.py')
SOURCE = os.environ.get('SD_BACKEND_DIR', os.path.dirname(HERE))
RUN_SECONDS = os.environ.get('SD_RUN_SECONDS', '6')
DAEMON = shutil.which('dbus-daemon')


def have_modules():
    probe = subprocess.run((sys.executable, '-I', '-c', 'import dbus, dbus.mainloop.glib; from gi.repository import GLib'),
                           capture_output=True)
    return probe.returncode == 0


@unittest.skipUnless(DAEMON and have_modules(), 'needs dbus-daemon, dbus-python and PyGObject')
class RealBusTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='sd-realbus-', dir='/tmp')
        self.addCleanup(shutil.rmtree, self.dir, True)
        sock = os.path.join(self.dir, 'bus')
        self.daemon = subprocess.Popen((DAEMON, '--session', '--nofork', '--address=unix:path=' + sock),
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.daemon.wait)
        self.addCleanup(self.daemon.terminate)
        deadline = time.monotonic() + 5
        while not os.path.exists(sock) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.env = {'PATH': os.environ.get('PATH', ''), 'DBUS_SYSTEM_BUS_ADDRESS': 'unix:path=' + sock,
                    'HOME': self.dir}
        self.fakes = subprocess.Popen((sys.executable, '-I', HELPERS, 'fakes'), env=self.env,
                                      stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.fakes.wait)
        self.addCleanup(self.fakes.terminate)
        self.assertIn('FAKES READY', self.fakes.stdout.readline())

    def test_poll_loop_survives_many_cycles_without_thread_or_private_connections(self):
        run = subprocess.run((sys.executable, '-I', HELPERS, 'backend', SOURCE, RUN_SECONDS), env=self.env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr[-2000:])
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual([c for c in result['created'] if c['private'] or c['thread'] != 'MainThread'], [])
        # 0.5 s polls for 6 s: well over three cycles, plus the startup refresh.
        self.assertGreaterEqual(result['polls'], 8)
        self.assertEqual(result['threads'], 1)
        self.assertEqual(result['failures'], [])
        self.assertGreaterEqual(result['state_replies'], 10)
        self.assertLess(result['max_latency'], 1.0)
        self.assertEqual(result['power']['percent'], 80.0)
        self.assertEqual(result['power']['discharge'], 'not-discharging')
        self.assertTrue(result['last_state']['ready'] and result['last_state']['enabled'] and
                        result['last_state']['lidInhibitor'])
        self.assertNotIn('UPower unavailable', result['last_state']['error'])


if __name__ == '__main__':
    unittest.main()
