"""Run the Stage 0 probe in a new private Helium data root on macOS."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import shutil
import signal
import socket
import struct
import subprocess as sp
import tempfile
import time
from pathlib import Path

import trials
from fixture import Site

HERE = Path(__file__).resolve().parent
APP = Path("/Applications/Helium.app")
EXE = APP / "Contents/MacOS/Helium"
PROFILES = {"A": "Default", "B": "Profile 1"}


def require(check, reason):
    if not check:
        raise RuntimeError(reason)


def exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError("native host disconnected")
        data.extend(chunk)
    return bytes(data)


def receive(sock):
    (size,) = struct.unpack("=I", exact(sock, 4))
    require(0 < size <= 16 * 1024 * 1024, "bad frame length")
    return json.loads(exact(sock, size))


class Client:
    def __init__(self, sock, pid, extension, origin):
        sock.settimeout(20)
        self.sock = sock
        self.events = []
        self.responses = {}
        require(struct.unpack("=i", exact(sock, 4))[0] == pid, "wrong browser PID")
        hello = receive(sock)
        require(
            hello["extension"] == extension and hello["origin"] == origin,
            "wrong test scope",
        )
        self.alias = hello["alias"]
        self.install = hello["install"]

    def send(self, op, proof="", **args):
        request = secrets.token_hex(8)
        payload = json.dumps(dict(args, op=op, proof=proof, id=request)).encode()
        self.sock.sendall(struct.pack("=I", len(payload)) + payload)
        return request

    def receive_reply(self, request):
        while request not in self.responses:
            msg = receive(self.sock)
            if "event" in msg:
                self.events.append(msg)
                continue
            require(msg["request"] not in self.responses, "duplicate response")
            self.responses[msg["request"]] = msg
        return self.responses.pop(request)

    def result(self, request, error=None):
        msg = self.receive_reply(request)
        require(msg.get("error") == error, f"expected {error}, got {msg.get('error')}")
        return msg if error else msg["result"]

    def call(self, op, proof="", error=None, **args):
        return self.result(self.send(op, proof, **args), error)


class Environment:
    def __init__(self, site):
        self.site = site
        self.root = Path(tempfile.mkdtemp(prefix="hctl-", dir="/private/tmp"))
        self.original = self.root.lstat()
        self.launch_attempted = False
        self.data = self.root / "User Data"
        self.ext = self.root / "extension"
        self.frame_extension = None
        self.lock = self.data / "SingletonLock"
        self.pid = None
        self.clients = {}
        self.listener = socket.socket(socket.AF_UNIX)
        self.guards = {a: f"{site.origin}/{site.new(a)}/guard" for a in PROFILES}

    def verify_root(self):
        current = self.root.lstat()
        require(
            self.root.parent == Path("/private/tmp")
            and self.root.name.startswith("hctl-")
            and os.path.samestat(current, self.original)
            and current.st_uid == os.getuid()
            and current.st_mode & 0o777 == 0o700
            and not self.root.is_symlink(),
            "unexpected test root",
        )

    def prepare(self):
        self.verify_root()
        self.listener.bind(str(self.root / "driver.sock"))
        self.listener.listen(2)
        self.listener.settimeout(18)
        self.data.mkdir()
        shutil.copytree(
            HERE / "dist", self.ext, ignore=shutil.ignore_patterns("consent")
        )
        host = self.root / "probe"
        shutil.copyfile(HERE / "host/target/debug/heliumctl-probe", host)
        host.chmod(0o700)
        private = sp.check_output(["openssl", "genpkey", "-algorithm", "ed25519"])
        pub = sp.check_output(
            ["openssl", "pkey", "-pubout", "-outform", "DER"], input=private
        )
        self.eid = "".join(
            chr(97 + int(i, 16)) for i in hashlib.sha256(pub).hexdigest()[:32]
        )
        origin = f"chrome-extension://{self.eid}/"
        (self.root / "origin").write_text(origin)
        name = "dev.heliumctl.test_" + secrets.token_hex(8)
        config = {"origin": self.site.origin, "guards": self.guards, "host": name}
        (self.ext / "config.js").write_text("const config = " + json.dumps(config))
        manifest = {
            "manifest_version": 3,
            "name": "heliumctl test",
            "version": "0.0.1",
            "key": base64.b64encode(pub).decode(),
            "incognito": "not_allowed",
            "permissions": ["nativeMessaging", "storage", "debugger", "tabs"],
            "background": {"service_worker": "worker.js"},
            "action": {
                "default_title": "heliumctl test",
                "default_popup": "popup.html",
            },
        }
        (self.ext / "manifest.json").write_text(json.dumps(manifest))
        folder = self.data / "NativeMessagingHosts"
        folder.mkdir()
        self.registration = folder / (name + ".json")
        self.manifest = {
            "name": name,
            "path": str(host),
            "type": "stdio",
            "description": "heliumctl probe",
            "allowed_origins": [origin],
        }
        for alias, directory in PROFILES.items():
            profile = self.data / directory
            profile.mkdir()
            downloads = self.root / ("downloads-" + alias)
            downloads.mkdir()
            (profile / "Preferences").write_text(
                json.dumps(
                    {
                        "download": {
                            "default_directory": str(downloads),
                            "prompt_for_download": True,
                        },
                        "profile": {"name": "heliumctl test " + alias},
                    }
                )
            )

    def extension_flag(self):
        flag = f"--load-extension={self.ext}"
        if self.frame_extension is not None:
            frame = self.root / "framed"
            require(
                self.frame_extension == frame
                and not frame.is_symlink()
                and frame.is_dir(),
                "unexpected frame extension",
            )
            flag += f",{frame}"
        return flag

    def verify(self):
        self.verify_root()
        require(
            self.pid
            and self.pid > 1
            and os.readlink(self.lock).endswith(f"-{self.pid}"),
            "wrong data root",
        )
        cmd = sp.check_output(["ps", "-p", str(self.pid), "-o", "command="], text=True)
        require(
            cmd.startswith(f"{EXE} --user-data-dir={self.data} --no-first-run ")
            and self.extension_flag() + " " in cmd,
            "unverified Helium instance",
        )

    def launch(self):
        for alias, profile in PROFILES.items():
            self.verify_root()
            self.launch_attempted = True
            sp.run(
                [
                    "/usr/bin/open",
                    "-na",
                    str(APP),
                    "--args",
                    f"--user-data-dir={self.data}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    self.extension_flag(),
                    f"--profile-directory={profile}",
                    "--window-size=1100,740",
                    self.guards[alias],
                ],
                check=True,
            )
            if not self.pid:
                for _ in range(100):
                    time.sleep(0.1)
                    if self.lock.is_symlink():
                        self.pid = int(os.readlink(self.lock).rsplit("-", 1)[1])
                        break
            self.verify()
            local = self.data / profile / "Local Extension Settings" / self.eid
            for _ in range(120):
                if local.is_dir():
                    break
                time.sleep(0.1)
            require(local.is_dir(), f"missing extension in {profile}")
            sock, _ = self.listener.accept()
            try:
                client = Client(sock, self.pid, self.eid, self.site.origin)
                require(client.alias == alias, "unexpected alias")
                require(
                    all(c.install != client.install for c in self.clients.values()),
                    "duplicate ID",
                )
                self.clients[alias] = client
            except Exception:
                sock.close()
                raise
            require(
                self.site.snapshot()[self.guards[alias].split("/")[-2], "guard"] == 1,
                "wrong foreground marker",
            )
            print(
                f"{alias}: verified test PID, profile, extension, native host and fixture"
            )

    def cleanup(self):
        require(
            self.pid or not self.launch_attempted,
            f"unconfirmed launch, preserving {self.root}",
        )
        if self.pid:
            self.verify()
            # Query both profiles together and keep their hosts connected through shutdown.
            checks = [(c, c.send("inventory")) for c in self.clients.values()]
            require(
                set(self.clients) == set(PROFILES)
                and all(c.result(ticket)["safe"] is True for c, ticket in checks),
                f"unknown test inventory, preserving instance and {self.root}",
            )
            self.verify()
            os.kill(self.pid, signal.SIGTERM)
            for _ in range(100):
                try:
                    os.kill(self.pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("test browser still running, preserving test root")
        for c in self.clients.values():
            c.sock.close()
        self.listener.close()
        require(
            not self.lock.is_symlink()
            or (self.pid and os.readlink(self.lock).endswith(f"-{self.pid}")),
            "unknown owner, preserving test root",
        )
        self.verify_root()
        shutil.rmtree(self.root)
        print("Removed private test root")


def preflight(env):
    for c in env.clients.values():
        baseline = c.call("baseline")
        require(
            len(baseline["windows"]) == 1 and len(baseline["tabs"]) == 1,
            "unexpected tabs",
        )
        time.sleep(baseline["delay"] / 1000 + 0.05)
        proof = secrets.token_hex(32)
        grant = c.call("start", proof)
        require(
            grant["exit"] == 3 and grant["dispatched"] is False, "approval required"
        )
        c.call("open", proof, error="pending", run=env.site.new(c.alias), page="start")
        c.call("open", secrets.token_hex(32), error="unknown_session")
        require(
            c.call("baseline")["tabs"] == baseline["tabs"],
            "tab changed without consent",
        )
        print(c.alias, "blocked pending and unknown sessions")
    require(sum(env.site.snapshot().values()) == 2, "unexpected fixture request")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "suite",
        choices=[
            "preflight",
            "inspect",
            "smoke",
            "matrix",
            "minimized",
            "concurrent",
            "reset",
            "lingering",
            "teardown",
            "unexpected",
            "stop",
        ],
    )
    parser.add_argument("--case", choices=trials.UNEXPECTED)
    parser.add_argument("--profile", choices=PROFILES)
    args = parser.parse_args()
    suite = args.suite
    if suite == "unexpected" and not (args.case and args.profile):
        parser.error("unexpected requires --case and --profile")
    if suite != "unexpected" and (args.case or args.profile):
        parser.error("--case and --profile are for unexpected only")
    if suite != "preflight":
        sp.run([trials.RUNNER, "check"], check=True)
    os.umask(0o077)
    with Site() as site:
        env = Environment(site)
        try:
            env.prepare()
            env.registration.write_text(json.dumps(env.manifest))
            env.launch()
            if suite == "preflight":
                preflight(env)
            elif suite == "unexpected":
                seen = trials.unexpected(env, env.clients[args.profile], args.case)
            elif suite == "teardown":
                from teardown_trials import run

                run(env)
            elif suite == "stop":
                import stop_trials

                for client in env.clients.values():
                    stop_trials.session_stop(env, client)
                for _ in range(10):
                    for client in env.clients.values():
                        stop_trials.active_stop(env, client)
            elif suite == "reset":
                for _ in range(10):
                    for client in env.clients.values():
                        trials.last_detach(env, client, late_allow=True)
            elif suite == "lingering":
                for stop_at in [1, 4] * 5:
                    for client in env.clients.values():
                        trials.last_detach(env, client, stop_at)
            elif suite in ("matrix", "minimized"):
                states = ["minimized"] * 2
                if suite == "matrix":
                    states = ["visible"] * 4 + ["covered"] * 4 + states
                for state in states:
                    for client in env.clients.values():
                        trials.background(env, client, state)
            else:
                for client in env.clients.values():
                    if suite == "inspect":
                        print(trials.ui(env, client, "inspect"))
                    elif suite == "smoke":
                        trials.request(env, client, "Deny")
                        trials.background(env, client)
                    elif suite == "concurrent":
                        for _ in range(5):
                            trials.concurrent(env, client)
        finally:
            env.cleanup()
        if suite == "unexpected":
            trials.check_observers(seen)
            print(args.profile, args.case, "unexpected UI trial passed")


if __name__ == "__main__":
    main()
