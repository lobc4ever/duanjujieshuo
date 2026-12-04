import argparse
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from api.store import encode, home, initialize, origin, token, uid


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


http = build_opener(ProxyHandler({}), NoRedirect())


def call(method, route, body=None, secret=None):
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = "Bearer " + secret
    req = Request(origin() + route, data=None if body is None else encode(body).encode(),
                  method=method, headers=headers)
    with http.open(req, timeout=15) as response:
        return json.load(response)


def connect_service(start=True):
    initialize()
    secret = token()
    challenge = uid()
    expected = hmac.new(secret.encode(), ("health:" + challenge).encode(), hashlib.sha256).hexdigest()
    def ready():
        try:
            proof = call("GET", "/health?challenge=" + challenge)["proof"]
        except URLError as exc:
            if isinstance(exc, HTTPError):
                raise RuntimeError("Port occupied by another service") from exc
            return False
        if not hmac.compare_digest(proof, expected):
            raise RuntimeError("Port belongs to a different project store")
        return True
    if not ready():
        if not start:
            raise RuntimeError("Service is not running")
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        log = home() / "service.log"
        with log.open("ab") as output:
            subprocess.Popen([sys.executable, "-m", "api.service"], stdin=subprocess.DEVNULL,
                             stdout=output, stderr=output, **options)
        for _ in range(100):
            time.sleep(.1)
            if ready():
                break
        else:
            raise RuntimeError(f"Service startup timed out. See {log}")
    return secret


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def parser():
    p = argparse.ArgumentParser(prog="duanju")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("draft", "status", "edit", "export", "select", "retry", "serve", "stop"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--json", action="store_true", help="compact UTF-8 JSON")
        if name in {"status", "edit", "export", "select"}:
            cmd.add_argument("project_id")
        if name in {"draft", "select"}:
            cmd.add_argument("--input", required=True)
        if name == "edit":
            cmd.add_argument("--base-rev", type=int, required=True)
            cmd.add_argument("--patch", required=True)
        if name == "export":
            cmd.add_argument("--rev", type=int, required=True)
            cmd.add_argument("--options", help="JSON with render_params and optional music_revision")
        if name in {"export", "draft", "select", "retry"}:
            cmd.add_argument("--wait", action="store_true")
        if name == "retry":
            cmd.add_argument("job_id")
    return p


def execute(args):
    if args.command == "serve":
        from api.service import main as serve
        serve()
        return None, 0
    secret = connect_service(start=args.command != "stop")
    def api(method, route, data=None):
        return call(method, route, data, secret)
    if args.command == "stop":
        return api("POST", "/stop"), 0
    if args.command == "draft":
        result = api("POST", "/projects", load_json(args.input))
    elif args.command == "retry":
        result = api("POST", f"/jobs/{args.job_id}/retry")
    else:
        route = f"/projects/{args.project_id}"
        if args.command == "status":
            return api("GET", route), 0
        if args.command == "edit":
            body = load_json(args.patch)
            body["base_rev"] = args.base_rev
            return api("PATCH", route + "/draft", body), 0
        if args.command == "select":
            result = api("POST", route + "/selection", load_json(args.input))
        else:
            options = load_json(args.options) if args.options else {}
            result = api("POST", route + "/exports", {**options, "revision": args.rev})
    if args.wait:
        while True:
            job = api("GET", "/jobs/" + result["job_id"])
            if job["state"] in {"succeeded", "needs_input", "failed"}:
                result["job"] = job
                if job["state"] == "succeeded" and args.command == "export":
                    result.update(job["result"])
                return result, {"succeeded": 0, "needs_input": 3, "failed": 1}[job["state"]]
            time.sleep(.25)
    return result, 0


def main():
    args = parser().parse_args()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    try:
        result, code = execute(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        print(encode({"status": exc.code, "response": detail}), file=sys.stderr)
        code = 4 if exc.code == 409 else 1
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        print(encode({"error": str(exc)}), file=sys.stderr)
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
