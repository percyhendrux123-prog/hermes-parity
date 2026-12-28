# Changelog

## 0.1.1

Fixed:

- `scripts/seed_real_tree.py` finds the file tools where Hermes 1.x keeps them.
- `--scratch` pointing at a folder that already had files in it no longer deletes that folder.
- A scenario name can no longer point outside the scratch folder.
- Per-run homes are removed after a timeout, a crash or Ctrl-C too.
- A run that compared nothing (no scenarios, an unknown mode, no model request, a silent recorder, a timeout) now fails and says so, instead of reading as "no differences".
- A half-finished run no longer leaves an earlier `run.json` to be reported.
- The driver stops when it cannot stub a tool handler, and refuses non-loopback `connect`, `sendto` and name lookups made through Python sockets, not only the two helper functions.
- The recorder no longer sends raw text through an `http_proxy`.
- `record install` refuses profiles, `HERMES_HOME` and other spellings of the live home.
- A baseline file written as a plain list loads.

Added: tests that recompute the published results from the committed evidence, CI, `SECURITY.md`.

## 0.1.0

- First version.
