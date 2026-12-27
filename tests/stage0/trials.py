"""Live trials only. Never synthesize a consent response."""

import base64
import math
import secrets
import subprocess as sp
import tempfile
import time
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "dist" / "consent"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def ui(env, client, action, code="-"):
    env.verify()
    alias = client.alias
    guard = env.guards[alias].split("/")[-2]
    return sp.check_output(
        [
            RUNNER,
            action,
            str(env.pid),
            str(env.root),
            env.eid,
            guard,
            alias,
            env.site.origin,
            code,
        ],
        text=True,
        timeout=12,
    ).strip()


def request(env, client, decision="Allow"):
    delay = client.call("baseline")["delay"]
    if delay:
        time.sleep(delay / 1000 + 0.1)
    proof = secrets.token_hex(32)
    grant = client.call("start", proof)
    require(
        grant["exit"] == 3
        and not grant["dispatched"]
        and grant["alias"] == client.alias
        and grant["origin"] == env.site.origin,
        "scope mismatch",
    )
    ui(env, client, decision, grant["code"])
    if decision == "Deny":
        client.call("open", proof, error="denied")
    else:
        result = client.call("wait", proof, requestId=grant["id"])
        require(result["exit"] == 0, "missing consent")
    return proof


def baseline(env):
    result = {}
    for alias, c in env.clients.items():
        current = c.call("baseline")
        del current["delay"]
        result[alias] = current
    return result


def background(env, client):
    proof = request(env, client)
    run = env.site.new(client.alias)
    before = baseline(env)
    counts = env.site.snapshot()
    focus = ui(env, client, "focus")
    client.events.clear()
    attached = client.call("open", proof, run=run, page="start")["tabId"]

    def check():
        now = baseline(env)
        tabs = now[client.alias]["tabs"]
        owned = [t for t in tabs if t["id"] == attached]
        require(len(owned) == 1 and not owned[0]["active"], "wrong target")
        tabs.remove(owned[0])
        require(
            now == before and ui(env, client, "focus") == focus,
            "unexpected window or focus change",
        )

    check()
    control = client.call("snapshot", proof)
    require(
        control["name"] == "Continue" and run in control["text"], "wrong initial page"
    )
    check()
    clicked = client.call("click", proof, ref=control["ref"])
    require(clicked["exit"] == 0 and clicked["navigated"], "missing navigation")
    check()
    client.call("click", proof, ref=control["ref"], error="stale_ref")
    receipt = client.call("snapshot", proof)["text"]
    require(
        run in receipt and env.site.runs[run] in receipt and "Receipt" in receipt,
        "wrong receipt",
    )
    check()
    capture = client.call("capture", proof)
    image = env.root / (run + ".png")
    with image.open("xb") as out:
        out.write(base64.b64decode(capture["data"], validate=True))
    sp.run([RUNNER, "ocr", image, env.site.runs[run]], check=True)
    check()
    require(client.call("close", proof)["closed"] == attached, "wrong close")
    require(
        baseline(env) == before and focus == ui(env, client, "focus"),
        "bystander changed",
    )
    require(
        env.site.snapshot() - counts == {(run, "start"): 1, (run, "receipt"): 1},
        "wrong effects",
    )
    dispatches = [
        (e["type"], e["tabId"]) for e in client.events if e["event"] == "dispatch"
    ]
    require(
        dispatches == [("mousePressed", attached), ("mouseReleased", attached)],
        "wrong dispatch count or target",
    )
    print(client.alias, "single background trial", clicked["ms"], "ms")


def concurrent(env, client):
    """Two proofs in one profile, sharing its native host and displayed alias."""
    with tempfile.TemporaryDirectory(dir=env.root) as folder:
        files = [Path(folder, name) for name in ("first", "second")]
        for file in files:
            file.touch(0o600)
            file.write_text(request(env, client))

        def send(n, op, **args):
            return client.send(op, files[n].read_text(), **args)

        def both(op, args=({}, {}), error=None):
            # Send both before reading either reply.
            sent = [send(n, op, **args[n]) for n in (0, 1)]
            return [client.result(ticket, error) for ticket in sent]

        def read(page):
            shown = both("snapshot")
            for n, text in enumerate(s["text"] for s in shown):
                require(
                    f"{runs[n]} {env.site.runs[runs[n]]}" in text
                    and runs[1 - n] not in text
                    and ("Receipt" in text) == (page == "receipt"),
                    "cross-read",
                )
            return shown

        runs = [env.site.new(client.alias) for _ in files]
        before, counts = baseline(env), env.site.snapshot()
        focus = ui(env, client, "focus")
        client.events.clear()

        tab = client.result(send(0, "open", run=runs[0], page="start"))["tabId"]
        # The second session has no tab yet and tries to claim the first one's.
        claim = send(1, "open", tab=tab, run=runs[1], page="start")
        client.result(claim, "unowned")
        opened = send(1, "open", run=runs[1], page="start")
        client.result(send(0, "snapshot"))
        tabs = [tab, client.result(opened)["tabId"]]

        refs = [s["ref"] for s in read("start")]
        require(
            all(refs) and refs[0] != refs[1] and tabs[0] != tabs[1],
            "shared tab or reference",
        )
        foreign = [{"tab": tabs[n], "ref": refs[n]} for n in (1, 0)]
        for op in ("snapshot", "capture", "close", "click"):
            both(op, foreign, "unowned")
        both("click", [{"ref": refs[n]} for n in (1, 0)], "stale_ref")

        clicked = both("click", [{"ref": ref} for ref in refs])
        require(
            all(c["exit"] == 0 and c["navigated"] for c in clicked),
            "missing navigation",
        )
        read("receipt")
        now = baseline(env)
        own = [t for t in now[client.alias]["tabs"] if t["id"] in tabs]
        for t in own:
            now[client.alias]["tabs"].remove(t)
        require(
            len(own) == 2 and not any(t["active"] for t in own) and now == before,
            "bystander changed",
        )

        closing, peer = send(0, "close"), send(1, "snapshot")
        require(client.result(closing)["closed"] == tabs[0], "wrong close")
        require(runs[1] in client.result(peer)["text"], "cross-read")
        client.result(send(0, "close", tab=tabs[1]), "tab_closed")
        require(client.result(send(1, "close"))["closed"] == tabs[1], "wrong close")
        both("snapshot", error="tab_closed")

        require(
            baseline(env) == before and ui(env, client, "focus") == focus,
            "bystander changed",
        )
        require(
            env.site.snapshot() - counts
            == {(run, page): 1 for run in runs for page in ("start", "receipt")},
            "wrong effects",
        )
        # Clicks on different tabs may interleave. Each tab keeps its own order.
        dispatches = [e for e in client.events if e["event"] == "dispatch"]
        require(
            len(dispatches) == 4
            and all(
                [e["type"] for e in dispatches if e["tabId"] == tab]
                == ["mousePressed", "mouseReleased"]
                for tab in tabs
            ),
            "wrong dispatch count or target",
        )
    print(client.alias, "concurrent ownership trial passed")


def last_detach(env, client):
    a, b = request(env, client), request(env, client)
    client.events.clear()
    tab = client.call("open", a, run=env.site.new(client.alias), page="start")["tabId"]
    pending = secrets.token_hex(32)
    grant = client.call("start", pending)
    waiting = client.send("wait", pending, requestId=grant["id"])
    require(
        client.call("status", pending)["state"] == "pending"
        and waiting not in client.responses,
        "wait did not remain pending",
    )
    client.call("close", a)
    client.result(waiting, error="profile_reset")
    client.call("open", b, error="profile_reset")
    detached = [e for e in client.events if e["event"] == "detach"]
    require(
        [(e["tabId"], e["reason"]) for e in detached] == [(tab, "target_closed")],
        "unconfirmed final detach",
    )
    # Probe at once, then within 250 ms of the deadline, all on the worker's clock.
    for limit in (6000, 250):
        refused = client.call(
            "start", secrets.token_hex(32), error="profile_cooling_down"
        )
        # The displayed retry delay rounds up. Check the actual deadline separately.
        require(
            0 < refused["delay"] <= limit
            and refused["until"] >= detached[0]["at"] + 6000
            and math.ceil(refused["until"] - refused["at"]) == refused["delay"],
            "invalid cooldown",
        )
        time.sleep(max(0, refused["delay"] / 1000 - 0.25))
    time.sleep(0.35)
    for proof in [b, pending]:
        expired = client.call("open", proof, error="profile_reset")
        require(expired["delay"] == 0, "hold still active")
    fresh = request(env, client)
    client.call("stop", fresh)
    print(client.alias, "pending wait reset and fresh approval")
