# T107 stage bytecode follow-up, 2026-11-29

Review found that Python's import of staged `backend_state.py` could create `__pycache__`, which the prior top-level file cleanup could not remove. Both privileged `prepare` and `finalize` calls now use `/usr/bin/python3 -I -B`, as does the independent `hold-bridge` process spawned by `system_install.py`. The existing narrowly validated cleanup remains unchanged and retains unknown recovery content.

Local verification only, with fail-closed fake sudo and no host privilege:

- `python3 -m unittest` on ten named targeted and adjacent installer/system-installer cases: **10 passed in 19.961s**. The new case executes the staged `system_install.py` through real isolated Python, verifies that it imports `backend_state.py` from that same stage, and proves the stage is removed after both a failed prepare and successful prepare/finalize. The bridge test verifies its spawned command includes `-B`.
- After strengthening the staged-import origin assertion, the real-import and bridge cases were rerun: **2 passed in 4.249s**. The first assertion used an unresolved `/var` path on macOS and failed because Python resolves it to `/private/var`; comparing resolved paths fixed the test fixture assertion.
- `bash -n linux/gnome-wayland/install.sh` and `git diff --check`: **passed**.

The installer harness uses `stdin=subprocess.DEVNULL`, an outer timeout of 90 seconds, and a 10-second timeout for each real staged import. No live sudo, systemctl, sleep, Kali connection, or deployment occurred.
