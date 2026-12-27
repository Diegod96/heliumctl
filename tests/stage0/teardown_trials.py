"""Live restart and intentional detach trials, once each per profile.

Call run(env) on a freshly launched instance. The restart trials go first, because
the detach trials leave an orphan tab and a restarted worker refuses to start with one.

A reloaded extension becomes a normal unpacked one, which Chromium keeps disabled
unless developer mode is on in that profile. The trial only reads that setting, and
stops before the reload if it is off.
"""

import json
import math
import secrets
import select
import time

import stop_trials
import trials
from run import PROFILES, Client
from trials import require


def developer_mode(env, alias):
    for name in ("Secure Preferences", "Preferences"):
        file = env.data / PROFILES[alias] / name
        if file.exists():
            extensions = json.loads(file.read_text()).get("extensions", {})
            if extensions.get("ui", {}).get("developer_mode") is True:
                return True
    return False


def grants(env, client):
    """A leased tab, an approved idle session and a request nobody answered."""
    active, idle = trials.request(env, client), trials.request(env, client)
    _, run_id, tab, _ = stop_trials.lease(env, client, active)
    pending = secrets.token_hex(32)
    grant = client.call("start", pending)
    require(
        grant["exit"] == 3
        and grant["dispatched"] is False
        and client.call("status", pending)["state"] == "pending",
        "approval required",
    )
    return active, idle, pending, run_id, tab


def no_connection(env):
    """A host that connected at any time since the last accept is still waiting."""
    waiting, _, _ = select.select([env.listener], [], [], 0)
    require(not waiting, "unexpected connection")


def refused(env, client, old):
    for proof, reason in old.items():
        # A valid target, so only the revoked proof can be the cause.
        target = {"run": env.site.new(client.alias), "page": "start"}
        reply = client.call("open", proof, error=reason, **target)
    return reply


def finish_hold(env, client, old, floor, stopped=None):
    """Require refusals until the hold ends, then a fresh approval in the toolbar."""

    def cooling(final=False):
        refused(env, client, old)
        reply = client.call(
            "start", secrets.token_hex(32), error="profile_cooling_down"
        )
        require(
            reply["until"] >= floor
            and 0 < reply["delay"] == math.ceil(reply["until"] - reply["at"]),
            f"invalid cooldown: {reply}",
        )
        if final and stopped is not None:
            confirmed = client.call("status", stopped).get("detachedAt")
            require(
                confirmed is not None
                and floor - 6000 <= confirmed
                and reply["until"] >= confirmed + 6000,
                "no full hold after confirmed detach",
            )
        return reply["delay"] / 1000

    delay = cooling()
    time.sleep(max(0, delay - 0.25))
    if stopped is not None:
        # An in-flight detach still blocks grants. Its confirmation starts a new hold.
        stop_trials.eventually(
            lambda: client.call("status", stopped).get("detachedAt") is not None,
            "no full hold after confirmed detach",
        )
    delay = cooling(final=True)
    if delay > 0.5:
        time.sleep(delay - 0.25)
        delay = cooling(final=True)
    last = time.monotonic()
    require(delay <= 0.5, "hold still far from its end")
    time.sleep(delay + 0.1)
    require(refused(env, client, old)["delay"] == 0, "hold still active")
    require(trials.ui(env, client, "warning") == "0", "debugger warning still present")
    fresh = trials.request(env, client)
    no_connection(env)
    return fresh, last


def replace(env, client):
    """Restart the worker and accept only the same installation on a new connection."""
    env.verify()
    require(developer_mode(env, client.alias), "reload needs developer mode")
    no_connection(env)
    # Even a timeout may leave the old port responsive. Exclude it from the
    # inventory quorum until a replacement has been independently verified.
    del env.clients[client.alias]
    try:
        reply = client.receive_reply(client.send("restart"))
    except EOFError:
        pass
    else:
        raise RuntimeError(f"restart refused: {reply}")
    finally:
        client.sock.close()
    sock, _ = env.listener.accept()
    try:
        env.verify()
        new = Client(sock, env.pid, env.eid, env.site.origin)
        require(
            (new.alias, new.install) == (client.alias, client.install),
            "wrong replacement",
        )
        no_connection(env)
    except Exception:
        sock.close()
        raise
    env.clients[client.alias] = new
    return new


def restart(env, client):
    counts = env.site.snapshot()
    active, idle, pending, run_id, tab = grants(env, client)
    client.events.clear()
    client.call("close", active)
    refused(env, client, {idle: "profile_reset", pending: "profile_reset"})
    time.sleep(1)  # Set the old deadline apart from the replacement's.
    cooling = client.call("start", secrets.token_hex(32), error="profile_cooling_down")
    old_deadline = time.monotonic() + cooling["delay"] / 1000

    new = replace(env, client)
    require(
        stop_trials.observed(client) == [("detach", tab, "target_closed")],
        "unconfirmed final detach",
    )
    # The probe keeps sessions in memory, so a new worker knows none of them.
    old = dict.fromkeys((active, idle, pending), "unknown_session")
    # The replacement's clock starts with it, so a full hold cannot end before 6000.
    fresh, last = finish_hold(env, new, old, 6000)
    require(last > old_deadline, "the old hold was resumed")
    new.call("stop", fresh)
    require(new.call("inventory")["safe"] is True, "unexpected tab after restart")
    require(new.events == [], f"unexpected activity: {new.events}")
    require(env.site.snapshot() - counts == {(run_id, "start"): 1}, "wrong effects")
    print(new.alias, "worker restart trial passed")


def detach(env, client):
    counts = env.site.snapshot()
    active, idle, pending, run_id, tab = grants(env, client)
    tabs = client.call("baseline")["tabs"]
    client.events.clear()
    # This refusal shows the idle session is live and reads the worker clock. The
    # final check also requires a full hold from the worker's confirmation.
    before = client.call("snapshot", idle, error="unowned")["at"]
    client.call("stop", active)
    old = {
        active: "session_stopped",
        idle: "profile_reset",
        pending: "profile_reset",
    }
    fresh, _ = finish_hold(env, client, old, before + 6000, stopped=active)
    client.call("snapshot", fresh, error="unowned", tab=tab)
    client.call("stop", fresh)
    require(client.call("baseline")["tabs"] == tabs, "unexpected tab change")
    # Chromium sends no detach event for an extension's own detach. The worker starts
    # no session until its detach is confirmed, so the fresh approval stands for it.
    require(client.events == [], f"unexpected activity: {client.events}")
    require(env.site.snapshot() - counts == {(run_id, "start"): 1}, "wrong effects")
    print(client.alias, "intentional detach trial passed")


def run(env):
    for trial in (restart, detach):
        for alias in PROFILES:
            trial(env, env.clients[alias])
