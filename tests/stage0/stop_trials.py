"""Live Stop trials. A missing or mislabeled Stop fails, and no action is retried.

The driver supplies two native UI operations on the selected profile:
- "native-stop" presses Stop on Helium's own debugger warning.
- "reload" gets the revoked tab's fixture run ID in place of an approval code. It
  navigates the tab titled "heliumctl <run>" once, waits for it to load, then
  selects the foreground marker tab again.
Either must exit nonzero if its control is missing or ambiguous.

The worker must report "attach" before each debugger.attach call. A lease requires
that event, and any later one fails the trial, even if the attach itself failed.

The fixture's "controls" page must request "effect-0" for each trusted click on its
first button, and "effect-N" for any other button.
"""

import secrets
import time

import trials
from trials import require

# Each click holds the queue for 500 ms, so the queue outlasts the 12 s UI timeout.
CLICKS = 30
DETACHED = "Detached while handling command."  # From Chromium, before any input.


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
    before = len(client.events)
    tab = client.call("open", proof, run=run, page=page)["tabId"]
    events = observed(client)[before:]
    require(
        events == [("tab_created", tab, None), ("attach", tab, None)],
        f"unconfirmed attach: {events}",
    )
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
        (e["event"], e["tabId"], e.get("type") or e.get("reason"))
        for e in client.events
    ]


def click_events(tab):
    return [("dispatch", tab, "mousePressed"), ("dispatch", tab, "mouseReleased")]


def outcome(client, ticket):
    """Return None only for a confirmed success, not for any reply without an error."""
    try:
        result = client.result(ticket)
    except RuntimeError as error:
        return str(error).partition("got ")[2]
    return None if result.get("exit") == 0 else str(result)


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
    error = outcome(client, clicks[0])
    require(error is None, f"expected None, got {error}")
    require(observed(client) == click_events(tab), "wrong events before Stop")
    eventually(
        lambda: env.site.snapshot()[run, "effect-0"] >= 1,
        "first click never reached the page",
    )
    trials.ui(env, client, "native-stop")

    # Responses and events share one ordered stream. On Stop, Chromium rejects a
    # pending command first and sends the detach event after it.
    stop = ("detach", tab, "canceled_by_user")
    done, sent = 1, None
    for click in clicks[1:]:
        error = outcome(client, click)
        seen = observed(client)
        stopped = stop in seen
        if error is None and sent is None and not stopped:
            done += 1
            continue
        if sent is not None:  # A lost acknowledgment invalidates the queue at once.
            expected = "profile_stopped" if stopped else "stale_ref"
        else:
            sent = len(seen) - stopped
            if sent > 2 * done:  # Its effect is uncertain, and it must say so.
                expected = "outcome_unknown"
            else:
                expected = "profile_stopped" if stopped else DETACHED
        require(error == expected, f"expected {expected}, got {error} after {seen[-1]}")
    state = client.call("status", active)["state"]
    seen = observed(client)
    require(
        state == "profile_stopped"
        and sent in range(2 * done, 2 * done + 3)
        and seen == (click_events(tab) * CLICKS)[:sent] + [stop],
        f"unconfirmed native Stop or wrong events: {state} {seen}",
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
    require(observed(client) == seen, "dispatch or attach after Stop")
    effects = env.site.snapshot() - counts
    delivered = effects[run, "effect-0"]
    # Only a click that sent its release without confirmation may add one.
    require(
        delivered == done or (sent == 2 * done + 2 and delivered == done + 1),
        f"page received {delivered} clicks, {done} confirmed",
    )
    require(
        effects
        == {
            (run, "controls"): 2,  # The second is the manual navigation.
            (run, "effect-0"): delivered,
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
