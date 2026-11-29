# T106 local verification

`--headless` now reads one same-user `gnome-shell` process from `/proc`, checks its stable start time and GNOME Wayland environment, verifies the Shell PID and UID against the owner of its actual user-bus socket, and supplies that session's XDG paths and bus to the existing live installer. Ambiguous or unverified Shell sessions fail before sudo. With no Shell, the existing offline preflight and staging path remains in use. The live route clears any inherited offline marker.

Commands, run locally with fake bus/service/sudo fixtures and no live install:

- `python3 -m unittest tests.test_core_install` — 90 tests passed, one existing systemd-verifier skip.
- `python3 -m unittest` with five named installer cases for offline staging, active-Shell rejection without a verified bus, idle SSH bus, live panel rollback, and retained prior panel — five passed.
- Four named T106 discovery/routing/marker tests — four passed.
- Four named prevention-readiness, active-owner recheck, offline-agent rejection, and live panel rollback tests — four passed.
- `python3 -m py_compile core_install.py tests/test_core_install.py`, `sh -n install.sh`, and `git diff --check` — passed.

Review pass 1: traced `--headless` entry through session discovery, child environment, shell under-lock selection, preflight, live core/panel transaction, and the separate offline path. Review pass 2: inspected the final diff for path ownership, Shell/bus PID stability, custom XDG propagation, inherited marker removal, and the existing bridge/readiness/rollback guards. No Kali connection, real sudo, live bus, sleep, or hardware operation occurred. Actual GNOME deployment remains unverified.
