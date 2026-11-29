# T103 local verification, 2026-11-29

Branch: `main--T103-early-system-backend`. All checks ran locally with fake D-Bus, service, and installer commands. No Kali access, deployment, live suspend, reboot, or host service operation was performed.

## Results

| Command | Result |
| --- | --- |
| `python3 -m unittest discover -s tests -p 'test_*.py' -q` | 422 tests in 179.551 s; OK, 1 existing skip. Raw output: `2026-11-29-final-suite.log.gz`. |
| `python3 -m unittest discover -s tests -p 'test_system_*.py' -q` | 23 tests in 0.099 s; OK. |
| `node tests/test_extension.mjs` | Panel connection-state harness passed. |
| `python3 -m py_compile agent.py backend_state.py core_install.py sleep_guard.py system_backend.py system_install.py` | Passed. |
| `sh -n install.sh` and `git diff --check` | Passed. |

The first post-isolation full suite ran 422 tests in 180.478 s and failed three existing core installer assertions because macOS canonicalizes `/var` to `/private/var`. Those fixture comparisons were corrected to use canonical paths; the final suite passed. First-run output is `2026-11-29-first-suite.log.gz`.

## Sudo test incident and containment

An earlier installer test run invoked the host `sudo -v` before the fixture supplied a `sudo` command. It prompted for the Mac password repeatedly. The test and `sudo` child were terminated. This was the credential-check command only; the isolated test did not reach root staging or service installation. The installer test now puts a fail-closed fake `sudo` first on `PATH`, asserts that resolution before each subprocess, accepts only specific simulated installer commands, supplies `stdin=DEVNULL`, and has a 90-second subprocess timeout. The successful full run used this fixture. No actual sudo invocation was observed during the successful final run.

## Scope and limitations

Tests cover root state validation, exact installing-UID authorization, pre-login inhibitor readiness, optional UPower retry, failsafe pre-dispatch backoff, session prepare/ACK, canceling an already expired timer while ACK or final power read is pending, installer restart/rollback with independent bridge retention, and panel compatibility. The GJS runtime and a real systemd/logind/GNOME boot are unavailable locally, so live service ordering, hardware sleep, and Shell behavior still require attended target verification before deployment.
