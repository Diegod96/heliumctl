"""Live restricted-frame trials. Run python3 frame_trials.py [--count N].

A click on a leased page loads a frame from a second synthetic extension while
another leased tab stays attached. Each round starts a new private browser and runs
one trial per profile. The first failure ends the run, and no action is retried.
"""

import argparse
import base64
import hashlib
import json
import os
import subprocess as sp
import time

import trials
from fixture import Handler, Site
from run import Environment, require
from stop_trials import blocked, click_events, eventually, lease, observed


class FrameHandler(Handler):
    """Make the fixture's "script" page load the frame and confirm that it ran."""

    def send(self, code, html="", location=None):
        if code == 200 and self.path.endswith("/script"):
            origin = self.server.site.frame_origin
            html = html.replace(
                "location.href='receipt'",
                "if(event.isTrusted)document.body.append(Object.assign("
                f"document.createElement('iframe'),{{src:'{origin}/frame.html'}}))",
            )
            html += f"""<script>addEventListener('message',e=>{{
                if(e.origin==='{origin}'&&e.data==='frame-ready'&&
                    e.source===document.querySelector('iframe')?.contentWindow)
                    fetch('effect-0')}})</script>"""
        super().send(code, html, location)


def add_frame(env):
    """Call after env.prepare and before launch."""
    require(hasattr(env, "frame_extension"), "driver cannot load a second extension")
    env.verify_root()
    private = sp.check_output(["openssl", "genpkey", "-algorithm", "ed25519"])
    pub = sp.check_output(
        ["openssl", "pkey", "-pubout", "-outform", "DER"], input=private
    )
    digest = hashlib.sha256(pub).hexdigest()[:32]
    folder = env.root / "framed"
    folder.mkdir()
    manifest = {
        "manifest_version": 3,
        "name": "heliumctl frame fixture",
        "version": "0.0.1",
        "key": base64.b64encode(pub).decode(),
        "incognito": "not_allowed",
        "web_accessible_resources": [
            {"resources": ["frame.html"], "matches": ["http://127.0.0.1/*"]}
        ],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest))
    (folder / "frame.html").write_text(
        '<!doctype html><title>Test frame</title><script src="frame.js"></script>'
    )
    (folder / "frame.js").write_text(
        f"parent.postMessage('frame-ready', '{env.site.origin}')"
    )
    env.site.frame_origin = "chrome-extension://" + "".join(
        chr(97 + int(i, 16)) for i in digest
    )
    for server in env.site.servers:
        server.RequestHandlerClass = FrameHandler
    env.frame_extension = folder


def detaches(client):
    return [e for e in client.events if e["event"] == "detach"]


def unchanged(client, earlier):
    late = client.events[len(earlier) :]
    require(not late, f"unexpected {client.alias} events: {json.dumps(late)}")


def frame_trial(env, client):
    """Run once per profile and browser. Return every event the profile sent."""
    counts = env.site.snapshot()
    others = [(c, list(c.events)) for c in env.clients.values() if c is not client]
    kept = lease(env, client, trials.request(env, client))
    framed = lease(env, client, trials.request(env, client), "script")
    proof, run, tab, ref = framed
    before = trials.baseline(env)
    require(
        {tab, kept[2]} <= {t["id"] for t in before[client.alias]["tabs"]},
        "missing leased tab",
    )
    # This reads through the debugger, so the second lease is attached right now.
    require(kept[1] in client.call("snapshot", kept[0])["text"], "wrong second page")

    def polled(check):
        client.call("status", proof)  # Its reply follows any earlier event.
        return check()

    reply = None
    try:
        reply = client.receive_reply(client.send("click", proof, ref=ref))
        stopped = detaches(client)
        eventually(
            lambda: polled(lambda: env.site.snapshot()[run, "effect-0"]),
            "restricted frame never ran",
        )
        eventually(
            lambda: polled(lambda: detaches(client)),
            "no detach, so no reason split was verified",
        )
        # Chromium can reject the pending command before it sends the detach event.
        require(
            reply.get("error") == "outcome_unknown"
            or (reply.get("result", {}).get("exit") == 0 and not stopped),
            "unexpected click outcome",
        )
        time.sleep(1)  # Catch a second, conflicting detach.
        for held in (framed, kept):
            state = client.call("status", held[0])["state"]
            require(state == "profile_stopped", f"detach left a session {state}")
            blocked(env, client, held[0], held[3], "profile_stopped")
        require(trials.baseline(env) == before, "unexpected tab or focus change")
    finally:
        # Record what the browser sent, including on failure and before any verdict.
        print(client.alias, "click", reply, "events", json.dumps(client.events))

    seen = observed(client)
    opened = [(e, t, None) for t in (kept[2], tab) for e in ("tab_created", "attach")]
    require(
        seen == opened + click_events(tab) + [("detach", tab, "target_closed")],
        f"ambiguous detach or wrong events: {seen}",
    )
    for other, earlier in others:
        unchanged(other, earlier)
    require(
        env.site.snapshot() - counts
        == {(kept[1], "start"): 1, (run, "script"): 1, (run, "effect-0"): 1},
        "wrong effects",
    )
    print(client.alias, "restricted frame trial passed: target_closed on a live tab")
    return list(client.events)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=10, help="trials per profile")
    count = parser.parse_args().count
    if count < 1:
        parser.error("--count must be at least 1")
    sp.run([trials.RUNNER, "check"], check=True)
    os.umask(0o077)
    for n in range(count):
        with Site() as site:
            env = Environment(site)
            seen = []
            try:
                env.prepare()
                add_frame(env)
                env.registration.write_text(json.dumps(env.manifest))
                env.launch()
                for client in env.clients.values():
                    seen.append((client, frame_trial(env, client)))
            finally:
                offsets = {c.alias: len(events) for c, events in seen}
                try:
                    env.cleanup()
                finally:
                    for client in env.clients.values():
                        if late := client.events[offsets.get(client.alias, 0):]:
                            print(client.alias, "unconfirmed events", json.dumps(late))
        # Cleanup's inventory check also reads any event that arrived late.
        for client, earlier in seen:
            unchanged(client, earlier)
        print(f"round {n + 1} of {count} passed in both profiles", flush=True)


if __name__ == "__main__":
    main()
