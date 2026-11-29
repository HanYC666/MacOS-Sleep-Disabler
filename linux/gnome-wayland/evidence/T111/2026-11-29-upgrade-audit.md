# T111 upgrade-path audit (kali 76b6212 hung/crash-looping 0.8.0 -> 0.8.1)

Tests: full gnome-wayland suite passes (test_install 64, test_agent 234, test_system_install 22, others OK; realbus skipped). Logs: 2026-11-29-test-run.log.gz.

## Installer steps and what holds the sleep + handle-lid-switch blocks
1. install.sh preflight/stage copy, offline checks: old backend (even hung; inhibitors held by its PID).
2. prepare: Bridge enter (systemd-run Type=notify holder; adopts an already-active bridge if its inhibitors are proven, else refuses): old backend + bridge.
3. Payload files replaced, daemon-reload, bus reload, enable: old backend + bridge.
4. `systemctl restart` (timeout now 60 s, was 30 s; hung old backend cannot cause TimeoutExpired): old backend stops (SERVICE_RESULT=success, gap holder does not run): bridge only. New backend then takes its own blocks: new + bridge.
5. Readiness loop (25 s): D-Bus errors/NoReply/NameHasNoOwner are "not ready", not fatal. Requires new buildDigest and backendVersion 2.
6. 30 s stability window with progress output; SIGINT/SIGTERM/SIGHUP deferred: new + bridge.
7. Bridge released: new backend only; ExecStopPost gap holder covers abnormal exits.
8. finalize (marker applied only if state unchanged), agent restart, panel switch: new backend only.
Rollback (failure): bridge held through stop/restore/readiness; if the old backend cannot start or answer, the bridge stays held and the receipt is recovery-required.

## Defects fixed
- service_snapshot never requested NRestarts (restarts always 0): crash loops invisible to stability check.
- First readiness loop/rollback loop aborted on any D-Bus error (hung backend NoReply).
- systemctl timeout 30 s too short for a hung backend stop.
- Active leftover bridge caused "recover it first" with no recovery path: now adopted when proven.
- Stability window silent (user Ctrl-C): progress lines added; interrupts deferred.
- install.sh: is-active status 4 treated as unverifiable; stale .stage.* dirs now pruned (payload files + rmdir only) when no bridge is active.
- Same-version ambiguity: backend VERSION 1->2 (readiness requires it for new code only; rollback proves old digest), agent runtime 0.8.0->0.8.1.

## Not changed
- TimeoutStopSec in the unit (left to decision; 60 s systemctl timeout covers default 90 s stop only partially).
Remote checks on kali were not run by this agent.
