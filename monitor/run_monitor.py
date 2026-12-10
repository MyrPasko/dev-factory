#!/usr/bin/env python3
"""Serve a single Dev Factory run in a local browser."""

import argparse
import json
import secrets
import sqlite3
import subprocess
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from observe import IDENTIFIER, ROOT, Observation


FILES = {
    "": ("index.html", "text/html; charset=utf-8"),
    "monitor.css": ("monitor.css", "text/css; charset=utf-8"),
    "monitor.js": ("monitor.js", "text/javascript; charset=utf-8"),
    "layout.js": ("layout.js", "text/javascript; charset=utf-8"),
    "topology.json": ("topology.json", "application/json"),
}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(4)
        super().setup()

    def log_message(self, *_):
        pass

    def reply(self, status, content=b"", content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        if content:
            try:
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_GET(self):
        parsed = urlsplit(self.path)
        if self.headers.get("Host") != self.server.authority or not parsed.path.startswith(self.server.prefix):
            return self.reply(404)
        name = parsed.path.removeprefix(self.server.prefix)
        if name in self.server.assets:
            content, content_type = self.server.assets[name]
            return self.reply(200, content, content_type)
        if name != "state":
            return self.reply(404)
        try:
            since = int(parse_qs(parsed.query).get("since", ["-1"])[0])
            with self.server.lock:
                payload = self.server.observation.payload(since)
        except ValueError:
            return self.reply(400)
        except (sqlite3.Error, OSError):
            return self.reply(503)
        if payload is None:
            return self.reply(204)
        return self.reply(200, json.dumps(payload, separators=(",", ":")).encode())


class Viewer(ThreadingHTTPServer):
    def __init__(self, observation):
        super().__init__(("127.0.0.1", 0), Handler)
        self.observation = observation
        self.lock = threading.Lock()
        self.authority = f"127.0.0.1:{self.server_port}"
        self.prefix = "/" + secrets.token_urlsafe(24) + "/"
        self.url = "http://" + self.authority + self.prefix
        self.assets = {route: ((ROOT / name).read_bytes(), kind) for route, (name, kind) in FILES.items()}


def identifier(value):
    if not IDENTIFIER.fullmatch(value):
        raise argparse.ArgumentTypeError("expected an issue, run or operation identifier")
    return value


def run_id(value):
    identifier(value.removesuffix("~product"))
    return value


def launch(viewer, arguments):
    try:
        with subprocess.Popen(arguments, stdin=subprocess.DEVNULL, start_new_session=True) as process:
            code = process.wait()
    except OSError:
        code = 1
        print("Dev Factory driver could not start.", flush=True)
    with viewer.lock:
        viewer.observation.launch_exit = code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    watch = commands.add_parser("watch", help="observe an existing profile and run")
    watch.add_argument("profile", type=Path)
    watch.add_argument("run", type=run_id)
    start = commands.add_parser("start", help="open the monitor and invoke an installed Local Dev driver")
    start.add_argument("--driver", type=Path, required=True)
    start.add_argument("issue", type=identifier)
    start.add_argument("run", type=identifier)
    start.add_argument("--operation", type=identifier)
    for subcommand in (watch, start):
        subcommand.add_argument("--no-browser", action="store_true", help="print the private URL without opening it")
    args = parser.parse_args()
    arguments = []
    if args.command == "start":
        driver = args.driver.resolve()
        if not driver.is_file():
            parser.error("installed driver file is missing")
        profile = driver.parent / "attempts" / args.issue / args.run
        arguments = [str(driver), "start", args.issue, args.run]
        if args.operation:
            arguments += ["--operation", args.operation]
    else:
        profile = args.profile.resolve()
        if not profile.is_dir():
            parser.error("profile directory is missing")

    try:
        with Viewer(Observation(profile, args.run)) as viewer:
            print(f"Dev Factory monitor · {viewer.url}", flush=True)
            if arguments:
                threading.Thread(target=launch, args=(viewer, arguments), daemon=True).start()
            if not args.no_browser:
                try:
                    webbrowser.open(viewer.url)
                except webbrowser.Error:
                    pass
            viewer.serve_forever()
    except KeyboardInterrupt:
        return 0
    except OSError as exc:
        parser.exit(1, f"Dev Factory monitor: {exc.strerror or type(exc).__name__}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
