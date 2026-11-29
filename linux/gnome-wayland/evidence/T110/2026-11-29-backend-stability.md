# T110.1-T110.5 backend stability fix

## Cause (T110.1, T110.5)
`read_power()` opened `dbus.SystemBus(private=True)` in a new thread every 10 s. Reproduced on kali under a private dbus-daemon in a temp dir (real system bus untouched):
- pre-fix: rc=1 at ~0.4 s (libdbus exit-on-disconnect)
- pre-fix + `set_exit_on_disconnect(False)`: SEGV rc=139 (dbus.UInt32 SystemError in GetState)
- pre-fix + that + `threads_init()`: abort rc=134 (tcache unaligned chunk)
- fixed: rc=0, 6.4 s, GetState replies prompt (max latency < 1 s)

T110.5: NoReply from GetState while inhibitors were held is consistent with the same defect (cross-thread dbus-python use leaves the main loop stalled or corrupted). Not proven for the exact 23:00 stable-running state; the deployment is unverified. No separate defect found in ctl/agent (agent GetState timeout 3 s, reports ready only if backend state is ready).

## Changes
- system_backend.py: async read_power on main-loop bus (8 s timeout, one callback); gap holder (`--hold-gap`, `--start-gap`).
- system_install.py: 30 s stability window (same PID and NRestarts, healthy, ready) before bridge/old agent release; otherwise rollback.
- sleep-disabler-system.service: Restart=always, RestartSec=0.5, StartLimitIntervalSec=0, ExecStopPost gap holder.

## T110.3 design
logind inhibitors belong to the creating PID, so fd-store handover was rejected. On abnormal exit, ExecStopPost starts transient sleep-disabler-gap.service holding sleep (+lid) inhibitors if prevention is enabled; the new backend stops it after its own first ready. Not testable without real systemd; covered by fake tests only (start_gap/stop_gap/hold_gap). Needs attended verification (kill -9 the backend, check systemd-inhibit --list).

## Tests (local, `PYTHONPATH=.:tests python3 -m unittest <module>`)
All gnome-wayland test modules pass: test_agent 234, test_install 64 (307 s, pre-existing), test_system_install 13, test_system_backend 11, others OK. test_system_backend_realbus skips locally (no dbus/gi); it ran on kali: passes with fix, fails pre-fix (rc=1).
