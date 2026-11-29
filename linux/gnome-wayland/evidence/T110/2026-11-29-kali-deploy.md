# T110.5 Kali deployment check (2026-11-29 23:58 NZDT)

- Kali at b7d172d. First `./install.sh --headless` was Ctrl-C'd during the silent 30 s stability window. The new backend had been healthy for 27 s. Rollback restored 217262b, which exit-1 looped, and the bridge was left active (fixed later in T111).
- Recovery: `sudo systemctl stop sleep-disabler-install-bridge && ./install.sh --headless`, under a user `systemd-inhibit` safety hold.
- Result:
  - The backend runs with digest 6a1f8b240967 (the c42609a code) and its unit has the ExecStopPost gap holder.
  - Active since 23:49:43 with NRestarts=0, still so at 23:58:44.
  - GetState reports ready=true, desired=true, lidMode=true, lidInhibitor=true and error="".
  - Sleep and handle-lid-switch blocks are held by the backend alone after the safety hold was released.
  - No suspends in that window.
