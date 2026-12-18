A small SCIM 2.0 server (`jellyfin_scim.py`, Python standard library only) that Pocket ID uses to provision Jellyfin users. Pocket ID syncs hourly and after every change, so requests must stay idempotent and must never delete or disable users by mistake.

- Tests: `python3 -m unittest discover -s tests -v`. They must pass. CI runs them on Python 3.13.
- Do not add third-party dependencies. Keep it stdlib-only, because the Docker image relies on that.
- When you change request or response handling, add or extend a test in `tests/test_bridge.py`.
- The merge gate is this repo's GitHub CI check `test` on the pushed head.
