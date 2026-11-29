# T105 local headless installer verification (2026-11-29)

Scope: local source and isolated fake-command/fake-bus tests only. No host sudo, Kali connection, live installation, user service start, suspend, lid, or Shell runtime test was performed. The installer suite runs with a fail-closed `sudo` stub, `stdin=DEVNULL`, and bounded subprocess timeouts.

Commands and results:

- `PYTHONPATH=.:tests python3 -m unittest tests.test_install` — 55 passed in 204.679 seconds.
- `PYTHONPATH=.:tests python3 -m unittest tests.test_core_install` — 87 run in 10.103 seconds; 86 passed, one existing systemd-verifier sandbox skip.
- `PYTHONPATH=.:tests python3 -m unittest tests.test_system_install tests.test_system_backend` — 17 passed in 0.121 seconds.
- Targeted reruns after the full shell suite: idle user bus, no session-state probe, custom XDG and unmanaged autostart rejection, exact runtime registration, and repeated offline rollback — passed.
- Final rollback checks: `PYTHONPATH=.:tests python3 -m unittest tests.test_install.InstallerTests.test_explicit_headless_stages_next_login_without_user_bus tests.test_install.InstallerTests.test_headless_allows_idle_ssh_bus_without_session_start tests.test_install.InstallerTests.test_headless_panel_switch_failure_restores_prior_user_files tests.test_install.InstallerTests.test_headless_sigterm_during_switch_restores_and_archives_verified_rollback tests.test_install.InstallerTests.test_headless_partial_rollback_retains_recovery_record` — 5 passed in 10.113 seconds; `tests.test_core_install` — 87 run in 10.039 seconds, one existing skip.
- `bash -n install.sh`, `python3 -m py_compile core_install.py panel_autostart.py system_install.py system_backend.py`, and `git diff --check` — passed.

Findings: an idle SSH user bus is allowed after read-only name-owner checks; active Shell or agent is rejected before sudo. Headless mode stages the user unit, offline enablement link, GNOME autostart helper, and extension without contacting an absent session bus. The next-login helper checks exact discovery path, enabled and active membership, and runtime registration when D-Bus is available. The backend compares the expected provisional settings with canonical in-memory state inside its serialized mutation method before finalizing migration; a racing setting change is retained. Injected panel switch failure and SIGTERM restored prior user files and archived the record after path identity verification; injected partial restoration retained the record and blocked retry.

Limits: next-login activation and actual Shell/runtime behavior require observation on a GNOME Wayland target. The headless exit code does not claim that runtime proof. Offline file switching remains a multi-rename transaction; crash recovery beyond existing record retention was not expanded. Existing live-session installs continue through the desktop preflight and transaction path.
