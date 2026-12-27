"""Live Stop trials. A missing or mislabeled Stop fails, and no action is retried.

The driver supplies two native UI operations on the selected profile:
- "native-stop" presses Stop on Helium's own debugger warning.
- "reload" gets the revoked tab's fixture run ID in place of an approval code. It
  navigates the tab titled "heliumctl <run>" once, waits for it to load, then
  selects the foreground marker tab again.
Either must exit nonzero if its control is missing or ambiguous.

The worker does not report attachments. After Stop these trials show refused
commands and no dispatch, but cannot rule out a silent debugger reattachment.
"""

import secrets
import time

import trials
from trials import require

# Each click holds the queue for 500 ms, so the queue outlasts the 12 s UI timeout.
CLICKS = 30


def approve(env, client):
    """Like trials.request, but keep the code that identifies the popup's Stop."""
    proof = secrets.token_hex(32)
    grant = client.call("start", proof)
    require(
        grant["exit"] == 3
        and not grant["dispatched"]
        and grant["alias"] == client.alias
        and grant["origin"] == env.site.origin,
        "scope mismatch",
    )
    trials.ui(env, client, "Allow", grant["code"])
    require(
        client.call("wait", proof, requestId=grant["id"])["exit"] == 0,
        "missing consent",
    )
    return proof, grant["code"]


def lease(env, client, proof, page="start"):
    run = env.site.new(client.alias)
    tab = client.call("open", proof, run=run, page=page)["tabId"]
    seen = client.call("snapshot", proof)
    require(run in seen["text"], "wrong page")
    return proof, run, tab, seen["ref"]


def eventually(check, reason):
    for _ in range(50):
        if check():
            return
        time.sleep(0.1)
    raise RuntimeError(reason)


def observed(client):
    return [
        (e["event"], e["tabId"], e.get("type") or e["reason"]) for e in client.events
    ]


def click_events(tab):
    return [("dispatch", tab, "mousePressed"), ("dispatch", tab, "mouseReleased")]


def blocked(env, client, proof, ref, reason):
    client.call("click", proof, ref=ref, error=reason)
    run = env.site.new(client.alias)
    client.call("open", proof, run=run, page="start", error=reason)


def survives(client, proof, run, tab, ref):
    """Use the reference from before Stop, so a reset or new lease cannot pass."""
    clicked = client.call("click", proof, ref=ref)
    require(clicked["exit"] == 0 and clicked["navigated"], "missing navigation")
    text = client.call("snapshot", proof)["text"]
    require(run in text and "Receipt" in text, "wrong receipt")
    client.call("close", proof)
    require(
        observed(client) == click_events(tab) + [("detach", tab, "target_closed")],
        f"wrong events: {observed(client)}",
    )


def other_profile(env, client):
    return next(c for c in env.clients.values() if c is not client)


def active_stop(env, client):
    other = other_profile(env, client)
    counts = env.site.snapshot()
    control = lease(env, other, trials.request(env, other))
    active, idle = trials.request(env, client), trials.request(env, client)
    _, run, tab, ref = lease(env, client, active, "controls")
    tabs = client.call("baseline")["tabs"]
    client.events.clear()
    other.events.clear()

    clicks = [client.send("click", active, ref=ref) for _ in range(CLICKS)]
    # The worker answers in order, so this also confirms that every click is queued.
    require(client.call("status", idle)["state"] == "active", "idle session ended")
    client.result(clicks[0])
    require(observed(client) == click_events(tab), "wrong events before Stop")
    trials.ui(env, client, "native-stop")

    # Responses and events share one ordered stream.
    stop = ("detach", tab, "canceled_by_user")
    done, interrupted, rest = 1, None, iter(clicks[1:])
    for click in rest:
        try:
            client.result(click)
        except RuntimeError as error:
            interrupted = str(error)
            break
        require(stop not in observed(client), "click succeeded after Stop")
        done += 1
    for click in rest:
        client.result(click, error="profile_stopped")
    seen = observed(client)
    sent = len(seen) - 1
    require(
        seen == (click_events(tab) * CLICKS)[:sent] + [stop],
        f"unconfirmed native Stop or wrong dispatch: {seen}",
    )
    # A click already sent has an uncertain effect, and it must say so.
    partial = sent - 2 * done
    expected = "outcome_unknown" if partial else "profile_stopped"
    require(
        0 <= partial <= 2 and interrupted == f"expected None, got {expected}",
        f"wrong result for the interrupted click: {interrupted}",
    )

    require(env.site.snapshot()[run, "controls"] == 1, "unexpected navigation")
    trials.ui(env, client, "reload", run)
    eventually(
        lambda: env.site.snapshot()[run, "controls"] == 2,
        "unconfirmed manual navigation",
    )
    for proof in (active, idle):
        blocked(env, client, proof, ref, "profile_stopped")
    survives(other, *control)

    # This reply ends the observation window, so check the target's events after it.
    require(client.call("baseline")["tabs"] == tabs, "unexpected tab change")
    require(observed(client) == seen, "dispatch after Stop")
    require(
        env.site.snapshot() - counts
        == {
            (run, "controls"): 2,  # The second is the manual navigation.
            (control[1], "start"): 1,
            (control[1], "receipt"): 1,
        },
        "wrong effects",
    )
    print(client.alias, "native Stop trial passed")


def session_stop(env, client):
    other = other_profile(env, client)
    counts = env.site.snapshot()
    control = lease(env, other, trials.request(env, other))
    kept = lease(env, client, trials.request(env, client))
    leased, leased_code = approve(env, client)
    idle, idle_code = approve(env, client)
    _, run, _, ref = lease(env, client, leased)
    tabs = client.call("baseline")["tabs"]
    client.events.clear()
    other.events.clear()

    for proof, code in ((idle, idle_code), (leased, leased_code)):
        trials.ui(env, client, "Stop", code)
        # The popup tells the worker after the press returns.
        eventually(
            lambda: client.call("status", proof)["state"] == "session_stopped",
            "unconfirmed session Stop",
        )
        blocked(env, client, proof, ref, "session_stopped")
    require(client.call("baseline")["tabs"] == tabs, "unexpected tab change")
    survives(other, *control)
    survives(client, *kept)
    require(
        env.site.snapshot() - counts
        == {
            (run, "start"): 1,
            (kept[1], "start"): 1,
            (kept[1], "receipt"): 1,
            (control[1], "start"): 1,
            (control[1], "receipt"): 1,
        },
        "wrong effects",
    )
    print(client.alias, "session Stop trial passed")
