"""Live trials only. Never synthesize a consent response."""

import base64
import math
import secrets
import subprocess as sp
import time
from pathlib import Path

RUNNER = Path(__file__).resolve().parent / "dist" / "consent"


def require(condition, reason):
    if not condition:
        raise RuntimeError(reason)


def ui_args(env, client, action, code="-"):
    env.verify()
    alias = client.alias
    guard = env.guards[alias].split("/")[-2]
    return [
        RUNNER,
        action,
        str(env.pid),
        str(env.root),
        env.eid,
        guard,
        alias,
        env.site.origin,
        code,
    ]


def ui(env, client, action, code="-"):
    return sp.check_output(
        ui_args(env, client, action, code), text=True, timeout=12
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


def background(env, client, state="visible"):
    proof = request(env, client)
    cover = None
    try:
        if state == "covered":
            cover = sp.Popen(ui_args(env, client, "cover"), stdin=sp.PIPE)
        elif state == "minimized":
            ui(env, client, "minimize")
        time.sleep(0.6)
        background_trial(env, client, proof, state, str(cover.pid) if cover else "-")
    finally:
        if cover:
            cover.stdin.close()
            cover.wait(timeout=5)
        if state == "minimized":
            ui(env, client, "restore")
            time.sleep(0.6)


def background_trial(env, client, proof, state, cover):
    run = env.site.new(client.alias)
    before = baseline(env)
    counts = env.site.snapshot()
    focus = ui(env, client, "focus", cover)
    (window,) = before[client.alias]["windows"]
    if state == "minimized":
        require(window["state"] == state and focus.endswith(" true"), "not minimized")
    else:
        require(window["state"] == "normal" and focus.endswith(" false"), "not normal")
        if state == "visible":
            require(
                window["focused"] and focus == f"{env.pid} true false", "not visible"
            )
    client.events.clear()
    attached = client.call("open", proof, run=run, page="start")["tabId"]

    def check():
        now = baseline(env)
        tabs = now[client.alias]["tabs"]
        owned = [t for t in tabs if t["id"] == attached]
        require(len(owned) == 1 and not owned[0]["active"], "wrong target")
        tabs.remove(owned[0])
        require(
            now == before and ui(env, client, "focus", cover) == focus,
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
    sp.run([RUNNER, "receipt", image, env.site.runs[run]], check=True, timeout=5)
    check()
    require(client.call("close", proof)["closed"] == attached, "wrong close")
    require(
        baseline(env) == before and focus == ui(env, client, "focus", cover),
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
    print(client.alias, state, "background trial passed", round(clicked["ms"], 2), "ms")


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


def last_detach(env, client, stop_at=None):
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
    if stop_at is not None:
        require(stop_at in (1, 4), "unexpected Stop timing")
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
        if limit == 6000 and stop_at is not None:
            # Allow for opening the native menu, then measure completion on
            # the same worker clock as the final detach.
            time.sleep(
                max(0, stop_at - (refused["at"] - detached[0]["at"]) / 1000 - 0.5)
            )
            ui(env, client, "native-stop")
            refused = client.call(
                "start", secrets.token_hex(32), error="profile_cooling_down"
            )
            elapsed = (refused["at"] - detached[0]["at"]) / 1000
            require(abs(elapsed - stop_at) < 0.4, "native Stop outside target interval")
            print(client.alias, "lingering Stop completed at", round(elapsed, 3), "s")
        time.sleep(max(0, refused["delay"] / 1000 - 0.25))
    time.sleep(0.35)
    for proof in [b, pending]:
        expired = client.call("open", proof, error="profile_reset")
        require(expired["delay"] == 0, "hold still active")
    if stop_at is not None:
        require(ui(env, client, "warning") == "0", "debugger warning still present")
    fresh = request(env, client)
    client.call("stop", fresh)
    print(client.alias, "pending wait reset and fresh approval")
