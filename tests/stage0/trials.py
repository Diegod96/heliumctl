"""Live trials only. Never synthesize a consent response."""

import base64
import secrets
import subprocess as sp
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
    a, b = request(env, client), request(env, client)
    runs = [env.site.new(client.alias) for _ in range(2)]
    tabs = [
        client.call("open", p, run=r, page="start")["tabId"]
        for p, r in zip([a, b], runs)
    ]
    for n, proof in enumerate([a, b]):
        ref = client.call("snapshot", proof)["ref"]
        other = [b, a][n]
        for op in ("snapshot", "capture", "close", "click"):
            client.call(op, other, tab=tabs[n], ref=ref, error="unowned")
        client.call("click", other, ref=ref, error="stale_ref")
    for n, proof in enumerate([a, b]):
        require(runs[n] in client.call("snapshot", proof)["text"], "cross-read")
        client.call("close", proof)
    print(client.alias, "concurrent ownership trial passed")


def last_detach(env, client):
    a, b = request(env, client), request(env, client)
    client.call("open", a, run=env.site.new(client.alias), page="start")
    pending = secrets.token_hex(32)
    grant = client.call("start", pending)
    waiting = client.send("wait", pending, requestId=grant["id"])
    require(
        client.call("status", pending)["state"] == "pending"
        and waiting not in client.responses,
        "wait did not remain pending",
    )
    started = time.monotonic()
    client.call("close", a)
    client.result(waiting, error="profile_reset")
    client.call("open", b, error="profile_reset")
    delay = client.call("start", secrets.token_hex(32), error="profile_cooling_down")[
        "delay"
    ]
    elapsed = time.monotonic() - started
    require(6000 - elapsed * 1000 <= delay <= 6000, "invalid cooldown")
    time.sleep(max(0, 5.75 - elapsed))
    client.call("start", secrets.token_hex(32), error="profile_cooling_down")
    time.sleep(0.35)
    for proof in [b, pending]:
        client.call("open", proof, error="profile_reset")
    fresh = request(env, client)
    client.call("stop", fresh)
    print(client.alias, "pending wait reset and fresh approval")
