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
    """Two proofs in one profile, sharing its native host and displayed alias."""
    with tempfile.TemporaryDirectory(dir=env.root) as folder:
        files = [Path(folder, name) for name in ("first", "second")]
        for file in files:
            file.touch(0o600)
            file.write_text(request(env, client))

        def send(n, op, **args):
            return client.send(op, files[n].read_text(), **args)

        def refused(ticket, error):
            reply = client.result(ticket, error)
            require(
                set(reply) == {"request", "error", "delay", "at", "until"}
                and reply["delay"] == max(0, math.ceil(reply["until"] - reply["at"])),
                "refusal carried data",
            )

        def both_refused(op, args, error):
            # Send both before reading either reply.
            for ticket in [send(n, op, **args[n]) for n in (0, 1)]:
                refused(ticket, error)

        def read(ticket, n, page):
            shown = client.result(ticket)
            text = shown["text"]
            require(
                f"{runs[n]} {env.site.runs[runs[n]]}" in text
                and runs[1 - n] not in text
                and env.site.runs[runs[1 - n]] not in text
                and ("Receipt" in text) == (page == "receipt"),
                "cross-read",
            )
            return shown

        def read_both(page):
            sent = [send(n, "snapshot") for n in (0, 1)]
            return [read(ticket, n, page) for n, ticket in enumerate(sent)]

        def undisturbed(owned):
            now = baseline(env)
            seen, known = now[client.alias]["tabs"], before[client.alias]["tabs"]
            added = {t["id"]: t["active"] for t in seen if t not in known}
            now[client.alias]["tabs"] = [t for t in seen if t in known]
            require(
                added == dict.fromkeys(owned, False)
                and now == before
                and ui(env, client, "focus") == focus,
                "bystander changed",
            )

        runs = [env.site.new(client.alias) for _ in files]
        before, counts = baseline(env), env.site.snapshot()
        focus = ui(env, client, "focus")
        client.events.clear()

        tab = client.result(send(0, "open", run=runs[0], page="start"))["tabId"]
        # The second session has no tab yet and tries to claim the first one's.
        refused(send(1, "open", tab=tab, run=runs[0], page="start"), "unowned")
        opened = send(1, "open", run=runs[1], page="start")
        read(send(0, "snapshot"), 0, "start")
        tabs = [tab, client.result(opened)["tabId"]]

        refs = [s["ref"] for s in read_both("start")]
        require(
            all(refs) and refs[0] != refs[1] and tabs[0] != tabs[1],
            "shared tab or reference",
        )
        for op in ("snapshot", "capture", "close"):
            both_refused(op, [{"tab": tabs[n]} for n in (1, 0)], "unowned")
        for held in (refs, refs[::-1]):
            args = [{"tab": tabs[1 - n], "ref": held[n]} for n in (0, 1)]
            both_refused("click", args, "unowned")
        args = [{"tab": tabs[n], "ref": refs[1 - n]} for n in (0, 1)]
        both_refused("click", args, "stale_ref")
        both_refused("click", [{"ref": refs[n]} for n in (1, 0)], "stale_ref")

        # Identical links would hide swapped input if both were pressed at once.
        # Start the second click once the first one's effect is known.
        clicks = [send(0, "click", ref=refs[0])]
        for _ in range(500):
            hits = env.site.snapshot() - counts
            if any(hits[run, "receipt"] for run in runs):
                break
            time.sleep(0.01)
        require([hits[run, "receipt"] for run in runs] == [1, 0], "wrong click target")
        clicks.append(send(1, "click", ref=refs[1]))
        for ticket in clicks:
            clicked = client.result(ticket)
            require(
                any(
                    e["event"] == "dispatch" and e["tabId"] == tabs[1]
                    for e in client.events
                ),
                "clicks did not overlap",
            )
            require(clicked["exit"] == 0 and clicked["navigated"], "missing navigation")
        read_both("receipt")
        undisturbed(tabs)

        closing, peer = send(0, "close"), send(1, "snapshot")
        require(client.result(closing)["closed"] == tabs[0], "wrong close")
        read(peer, 1, "receipt")
        undisturbed(tabs[1:])
        refused(send(0, "close", tab=tabs[1]), "tab_closed")
        require(client.result(send(1, "close"))["closed"] == tabs[1], "wrong close")
        both_refused("snapshot", ({}, {}), "tab_closed")

        undisturbed([])
        require(
            env.site.snapshot() - counts
            == {(run, page): 1 for run in runs for page in ("start", "receipt")},
            "wrong effects",
        )
        require(
            [(e["type"], e["tabId"]) for e in client.events if e["event"] == "dispatch"]
            == [(t, tab) for tab in tabs for t in ("mousePressed", "mouseReleased")],
            "wrong dispatch count or target",
        )
    print(client.alias, "concurrent ownership trial passed")


def last_detach(env, client, stop_at=None, *, late_allow=False):
    a, b = request(env, client), request(env, client)
    client.events.clear()
    tab = client.call("open", a, run=env.site.new(client.alias), page="start")["tabId"]
    pending = secrets.token_hex(32)
    grant = client.call("start", pending)
    if late_allow:
        ui(env, client, "stage-allow", grant["code"])
    waiting = client.send("wait", pending, requestId=grant["id"])
    require(
        client.call("status", pending)["state"] == "pending"
        and waiting not in client.responses,
        "wait did not remain pending",
    )
    client.call("close", a)
    if late_allow:
        ui(env, client, "late-allow", grant["code"])
        client.call("open", pending, error="profile_reset")
    client.result(waiting, error="profile_reset")
    client.call("open", b, error="profile_reset")
    detached = [e for e in client.events if e["event"] == "detach"]
    require(
        [(e["tabId"], e["reason"]) for e in detached] == [(tab, "target_closed")],
        "unconfirmed final detach",
    )
    if stop_at is not None:
        require(stop_at in (1, 4), "unexpected Stop timing")

    def refusal(limit):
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
        return refused

    # Probe at once, after Stop and within 250 ms of the worker deadline.
    for limit in (6000, 250):
        refused = refusal(limit)
        if limit == 6000 and stop_at is not None:
            # Allow for opening the native menu, then measure completion on
            # the same worker clock as the final detach.
            time.sleep(
                max(0, stop_at - (refused["at"] - detached[0]["at"]) / 1000 - 0.5)
            )
            ui(env, client, "native-stop")
            refused = refusal(limit)
            elapsed = (refused["at"] - detached[0]["at"]) / 1000
            require(abs(elapsed - stop_at) < 0.4, "native Stop outside target interval")
            print(client.alias, "lingering Stop upper bound", round(elapsed, 3), "s")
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


UNEXPECTED = ("blank", "popup", "alert", "confirm", "prompt", "beforeunload")


def check_child_focus(page, child, before, during, final):
    """Only a new child may take focus, then return it to the guard."""
    (parent,) = before["windows"]
    (guard,) = (t for t in before["tabs"] if t["active"])
    (opened,) = (t for t in during["tabs"] if t["id"] == child)
    require(parent["focused"] and opened["active"], "unexpected child focus")
    remaining = [t for t in during["tabs"] if t["id"] != child]
    if page == "blank":
        start = [f"tab:{child}"]
        end = [f"tab:{guard['id']}"]
        require(
            opened["windowId"] == parent["id"]
            and during["windows"] == before["windows"]
            and remaining == [dict(t, active=False) for t in before["tabs"]],
            "unexpected tab placement",
        )
    else:
        window = opened["windowId"]
        start = [f"tab:{child}", f"window:{window}"]
        end = [f"window:{parent['id']}"]
        require(
            window != parent["id"]
            and remaining == before["tabs"]
            and len(during["windows"]) == 2
            and dict(parent, focused=False) in during["windows"]
            and {"id": window, "state": "normal", "focused": True} in during["windows"],
            "unexpected popup placement",
        )
    trace = before["focusTrace"]
    require(
        during["focusChanges"] == len(trace) + len(start)
        and during["focusTrace"][: len(trace)] == trace
        and sorted(during["focusTrace"][len(trace) :]) == sorted(start)
        and final
        == dict(
            before,
            focusChanges=len(trace) + len(start) + len(end),
            focusTrace=during["focusTrace"] + end,
        ),
        "unexplained focus or tab change",
    )
    print("page-requested focus and return", final["focusTrace"][len(trace) :])


def unexpected(env, client, page):
    require(page in UNEXPECTED, "unknown test page")
    others = [(c, list(c.events)) for c in env.clients.values() if c is not client]
    proof = request(env, client)
    run = env.site.new(client.alias)
    counts = env.site.snapshot()
    tab = client.call("open", proof, run=run, page=page)["tabId"]
    snap = client.call("snapshot", proof)
    require(run in snap["text"] and snap.get("ref"), "unexpected target")
    before = baseline(env)
    client.events.clear()
    response = client.receive_reply(client.send("click", proof, ref=snap["ref"]))
    if page == "beforeunload":
        require(
            response.get("result", {}).get("exit") == 0, "failed to arm beforeunload"
        )
        response = client.receive_reply(client.send("close", proof))
    after = baseline(env)
    if page in ("blank", "popup"):
        # A proof for the opener cannot be used to borrow or read the child.
        created = [e["tabId"] for e in client.events if e["event"] == "tab_created"]
        if len(created) == 1:
            client.call("snapshot", proof, tab=created[0], error="unowned")
        # Wait for the temporary fixture to finish itself. Do not operate on the child.
        for _ in range(80):
            if client.call("inventory")["safe"]:
                break
            time.sleep(0.1)
        require(client.call("inventory")["safe"], "child did not finish")
    else:
        client.call("snapshot", proof, error="dialog_open")
    final = baseline(env)
    events = list(client.events)
    names = [e["event"] for e in events]
    print(client.alias, page, names, response.get("error", "acknowledged"))
    print(
        "focus trace",
        final[client.alias]["focusTrace"][before[client.alias]["focusChanges"] :],
    )
    require(
        all(
            before[k] == state[k]
            for k in before
            if k != client.alias
            for state in (after, final)
        ),
        "other profile changed",
    )
    require(
        [(e["tabId"], e["type"]) for e in events if e["event"] == "dispatch"]
        == [(tab, "mousePressed"), (tab, "mouseReleased")],
        "wrong input sequence",
    )
    require(
        not any(e["event"] == "attach" for e in client.events), "unexpected attachment"
    )
    child = None
    effects = {(run, page): 1}
    expected = (
        {"dispatch", "tab_created", "new_tab_opened", "window_open_requested"}
        if page in ("blank", "popup")
        else {"dispatch", "dialog_open"}
    )
    require("dialog_closed" not in names, "dialog resolved before observation")
    require(set(names) <= expected, "unexpected UI event")
    result = response.get("result", {})
    if page in ("blank", "popup"):
        effects[run, "child"] = 1
        require(
            names.count("tab_created")
            == names.count("new_tab_opened")
            == names.count("window_open_requested")
            == 1
            and "new_tab_opened" in result.get("events", [])
            and result.get("exit") == 0,
            "missing new tab evidence",
        )
        child = next(e["tabId"] for e in events if e["event"] == "tab_created")
        reported = next(e for e in events if e["event"] == "new_tab_opened")
        require(
            reported["tabId"] == tab
            and reported["newTabId"] == child
            and reported["requestedAt"]
            == next(e["at"] for e in events if e["event"] == "window_open_requested"),
            "misattributed popup",
        )
        require(
            child != tab and any(t["id"] == child for t in after[client.alias]["tabs"]),
            "missing child",
        )
    else:
        require(
            [(e["type"], e["tabId"]) for e in events if e["event"] == "dialog_open"]
            == [(page, tab)],
            "unexpected dialog",
        )
        if page == "beforeunload":
            require(response.get("error") == "dialog_open", "close was not held")
        else:
            require(
                (
                    response.get("error") == "outcome_unknown"
                    and "dialog_open" in response.get("events", [])
                )
                or (
                    result.get("event") == "dialog_open"
                    and result.get("effect") == "confirmed"
                ),
                "missing dialog context",
            )
    target = before[client.alias]
    observed = after[client.alias]
    if child is not None:
        check_child_focus(page, child, target, observed, final[client.alias])
    elif page == "beforeunload":
        # Helium selects the tab presenting its modal confirmation.
        (window,) = target["windows"]
        expected_state = dict(
            target,
            tabs=[dict(t, active=t["id"] == tab) for t in target["tabs"]],
            windows=[dict(window, focused=False)],
            focusChanges=target["focusChanges"] + 1,
            focusTrace=target["focusTrace"] + [f"tab:{tab}"],
        )
        require(
            observed == expected_state == final[client.alias],
            "unexpected beforeunload focus",
        )
    else:
        require(
            observed == target == final[client.alias], "unexplained focus or tab change"
        )
    require(env.site.snapshot() - counts == effects, "wrong fixture effects")
    check_observers(others)
    return [*others, (client, events)]


def check_observers(observers):
    for client, earlier in observers:
        require(client.events == earlier, f"unexpected events in profile {client.alias}")
