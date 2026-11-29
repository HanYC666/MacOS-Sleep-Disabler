# T107 local verification, 2026-11-29

The installer now rejects effective root or nested-sudo (`SUDO_UID=0`) entry before its path checks, lock, dependency probe, or preflight can mutate state. The diagnostic gives the unprivileged `./install.sh --headless` command and explains that the installer prompts for administrator access. Root stage paths are validated before copying; cleanup deletes only the five fixed regular payload names, then removes the empty stage. A live installer bridge or unknown stage content retains the stage for recovery.

Commands, run locally in `linux/gnome-wayland` with fake sudo and fake buses only:

- `python3 -m unittest` with the eight named `InstallerTests` for nested sudo, stage cleanup, unknown content, invalid path, normal headless, sudo/prepare failure, active Shell rejection, and idle SSH bus: **8 passed in 9.278s**. The harness uses `stdin=subprocess.DEVNULL`, `timeout=90`, and a fail-closed sudo stub. No live sudo, host systemctl, Kali, or deployment was used.
- `bash -n linux/gnome-wayland/install.sh` and `git diff --check` from repository root: **passed**.

An initial run failed because the local `mktemp` emitted an underscore in its eight-character stage suffix. The validator was adjusted to accept letters, digits, underscore, and hyphen; the final eight-case run passed. Live privileged behavior remains untested by instruction.
