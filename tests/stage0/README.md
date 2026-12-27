# Helium feasibility probe

This test harness runs in a new Helium data directory on macOS. It is an experiment for two synthetic profiles and a loopback server. It has no production installer or general-purpose browser command interface.

From this directory, run `./verify.sh` for a deterministic build and offline checks. It requires Node and npm, Rust with Clippy and rustfmt, Python 3.9+ and the macOS Swift toolchain. The policy tests use a fake browser API. The other tests exercise the Rust relay and HTTP fixture.

## Local browser checks

Run only on a Mac with stock Helium in /Applications. The driver starts its own windows and may interrupt foreground work during setup. It creates a private directory, a disposable extension ID and host registration, two profiles and two loopback origins. It checks the browser process, extension ID, profile marker, host parent PID and independent installation IDs before testing. The browser and test directory are removed on normal exit. The harness does not grant OS permissions.

- `python3 run.py preflight` checks discovery, refuses commands from unapproved clients and verifies unchanged tab lists and fixture counters. It never grants access.
- `python3 run.py inspect` lists the test windows’ native button labels on an unlocked desktop.
- `python3 run.py smoke` exercises denial and approval through the toolbar, opens a background page, checks a navigating click and stale reference, validates the receipt screenshot, and closes the test tab.
- `python3 run.py matrix` alternates profiles for eight visible, eight covered and four minimized trials. A separate process covers the test window during covered trials. The driver checks its position and stacking order, then removes the cover. A window moved to the Stage Manager strip may still report normal. The driver stops if it cannot confirm minimization.
- `python3 run.py minimized` runs only the four minimized trials. The driver never changes Stage Manager settings.
- `python3 run.py concurrent` runs five trials per profile. Two clients with separate proof files attempt cross-session operations, then exercise their own tabs with overlapping clicks.
- `python3 run.py stop` checks session-only Stop in each profile, then runs ten native Stop trials per profile. It checks the dispatch and attachment events after revocation and reloads the revoked test tab through Helium's toolbar. Test tabs left unowned after Stop remain in the private browser until the driver verifies its inventory and shuts it down.
- `python3 run.py reset` holds an approval popup open across the last detach, then presses the stale Allow button. It checks that the waiting and idle proofs remain revoked, ten times per profile.
- `python3 run.py lingering` repeats that check ten times per profile. It presses the lingering native Stop control around one and four seconds after the last detach and verifies the warning disappears before a fresh approval.
- `python3 run.py unexpected --profile A --case popup` runs a single isolated UI trial. Repeat with each profile and each case (`blank`, `popup`, `alert`, `confirm`, `prompt`, `beforeunload`). The temporary child page closes itself after five seconds. The worker never operates on that page or answers a dialog. Each case ends with the usual verified teardown of the disposable instance.

The interactive checks require an unlocked desktop with Accessibility available to the Swift runner. The runner only presses controls after matching the isolated process, foreground marker and expected approval details. No grant is sent through the native host.

Helium can acknowledge mouse events without delivering them to a newly opened inactive tab. Before measuring the target the probe requests a one-pixel screenshot of that tab to force a frame. The receipt page encodes its 48-bit marker in a black and white strip. The driver checks it against the server value in both the accessibility snapshot and the captured image.

Record real browser results separately from offline tests. The background trials alone do not establish native Stop or disruption guarantees. A private data directory isolates browser state but does not protect against other processes running as the same macOS user.
