# T100 settings persistence, 2026-11-29

## Changes and conclusion

The agent now saves the top prevention switch as `prevention_enabled` alongside existing preferences. Missing fields migrate to off. Startup reloads saved intent and uses asynchronous prevention acquisition after signal handlers and probes are installed. Explicit switch actions and automatic sleep release save intent before changing inhibitor state. Shutdown and bus-loss cleanup change runtime state without rewriting saved intent. Only the switch is cleared by the battery failsafe; the existing lid, lock, dimming, failsafe, threshold, and timer preferences remain saved. No active timer, inhibitor FD, or D-Bus cookie enters the preferences file. Installer readiness checks version, API, service owner, state home, and unit, with no prevention-off predicate; its success message now reflects restored intent.

## Commands and results

- `python3 -m unittest discover -s linux/gnome-wayland/tests -p test_agent.py -q` — 234 passed in 0.292s; isolated fake-bus coverage includes restart, clean stop, legacy migration, failsafe release, write failures, and preference retention. Raw output: `2026-11-29-agent-tests.log.gz`.
- `TMPDIR=/private/tmp python3 -m unittest discover -s linux/gnome-wayland/tests -p 'test_*.py' -q` — 407 passed, 1 skipped in 161.754s. Raw output: `2026-11-29-full-canonical-temp.log.gz`.
- `TMPDIR=/private/tmp PYTHONPATH=linux/gnome-wayland/tests python3 -m unittest test_core_install.CoreTests.test_readiness_accepts_restored_prevention_on -q` — 1 passed in 0.004s; verifies installer readiness with saved-on runtime state.
- `git diff --check` — passed.

The initial full-suite run using the default macOS temp directory finished 405 tests with 2 failures and 1 error in unchanged core-install tests: `/var/folders/...` and `/private/var/folders/...` resolved to the same directory but compared as different paths. The canonical-temp rerun passed. Raw output: `2026-11-29-full-default-temp.log.gz`.

No real sleep, reboot, lid, or deployment test was run, per the Environment rule. Live hardware behavior remains unverified.
