"""Live Stop trials. A missing or mislabeled Stop fails, and no action is retried.

The driver supplies two native UI operations on the selected profile:
- "native-stop" presses Stop on Helium's own debugger warning.
- "reload" navigates the revoked tab titled "heliumctl <code>", then selects the
  foreground marker tab again. Its request must reach the fixture.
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


def dispatches(events):
    return [(e["type"], e["tabId"]) for e in events if e["event"] == "dispatch"]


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
    require(
        dispatches(client.events) == [("mousePressed", tab), ("mouseReleased", tab)],
        "wrong dispatch count or target",
    )
    client.call("close", proof)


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
    client.result(clicks[0])  # Input works before Stop.
    trials.ui(env, client, "native-stop")
    client.result(clicks[-1], error="profile_stopped")
    # The queue is ordered, so every earlier response has arrived.
    errors = [client.responses.pop(c).get("error") for c in clicks[1:-1]]
    done = next((n for n, error in enumerate(errors) if error), len(errors))
    require(
        all(error == "profile_stopped" for error in errors[done + 1 :]),
        "queued input survived Stop",
    )
    # Only the click in progress may have an uncertain effect, and it must say so.
    partial = len(dispatches(client.events)) - 2 * (done + 1)
    require(
        partial == 0
        or (partial in (1, 2) and errors[done : done + 1] == ["outcome_unknown"]),
        "misreported input at Stop",
    )

    trials.ui(env, client, "reload", run)
    for _ in range(50):
        if env.site.snapshot()[run, "controls"] == 2:
            break
        time.sleep(0.1)
    for proof in (active, idle):
        blocked(env, client, proof, ref, "profile_stopped")
    require(client.call("baseline")["tabs"] == tabs, "unexpected tab change")

    stops = [n for n, e in enumerate(client.events) if e["event"] == "detach"]
    require(
        [(client.events[n]["tabId"], client.events[n]["reason"]) for n in stops]
        == [(tab, "canceled_by_user")],
        "unconfirmed native Stop",
    )
    require(not dispatches(client.events[stops[0] :]), "dispatch after Stop")
    survives(other, *control)
    require(
        env.site.snapshot() - counts
        == {
            (run, "controls"): 2,  # The second is the manual navigation.
            (control[1], "start"): 1,
            (control[1], "receipt"): 1,
        },
        "wrong effects or unconfirmed manual navigation",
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
        blocked(env, client, proof, ref, "session_stopped")
    require(client.call("baseline")["tabs"] == tabs, "unexpected tab change")
    survives(client, *kept)
    survives(other, *control)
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
