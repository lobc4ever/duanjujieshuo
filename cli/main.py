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
    with http.open(req, timeout=60) as response:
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
    for name in ("draft", "status", "open", "edit", "export", "select", "retry", "analyze", "evidence", "writing", "compose", "voice", "diagnostics", "serve", "stop"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--json", action="store_true", help="compact UTF-8 JSON")
        if name in {"status", "open", "edit", "export", "select", "analyze", "evidence", "writing", "compose", "voice", "diagnostics"}:
            cmd.add_argument("project_id")
        if name in {"draft", "select"}:
            cmd.add_argument("--input", required=True)
        if name == "draft":
            cmd.add_argument("--auto", action="store_true", help="analyze, wait for caller vision, then compose and synthesize")
        if name == "compose":
            cmd.add_argument("--base-rev", type=int, required=True)
            cmd.add_argument("--input", help="schema-validated caller writing plan JSON")
            cmd.add_argument("--style", help="preset, or style declared in the caller plan")
        if name in {"compose", "voice"}:
            cmd.add_argument("--tts", help="JSON with Windows voice name and rate (-5..5)")
        if name in {"voice", "diagnostics"}:
            cmd.add_argument("--rev", type=int, required=True)
        if name == "edit":
            cmd.add_argument("--base-rev", type=int, required=True)
            cmd.add_argument("--patch", required=True)
        if name == "export":
            cmd.add_argument("--rev", type=int, required=True)
            cmd.add_argument("--options", help="JSON with render_params and optional music_revision")
        if name == "analyze":
            cmd.add_argument("--options", help="JSON with analysis options")
            cmd.add_argument("--force", action="store_true", help="force a new analysis version and input_hash")
        if name in {"export", "draft", "select", "retry", "analyze", "edit", "compose", "voice"}:
            cmd.add_argument("--wait", action="store_true")
        if name == "retry":
            cmd.add_argument("job_id")

    vis = sub.add_parser("vision")
    vsub = vis.add_subparsers(dest="vision_command", required=True)

    v_next = vsub.add_parser("next")
    v_next.add_argument("project_id")
    v_next.add_argument("--wait", action="store_true", help="poll while pending until ready or complete")
    v_next.add_argument("--json", action="store_true", help="compact UTF-8 JSON")

    v_frames = vsub.add_parser("frames")
    v_frames.add_argument("project_id")
    v_frames.add_argument("--shot", required=True, dest="shot_id")
    v_frames.add_argument("--start-ms", type=int, default=None)
    v_frames.add_argument("--end-ms", type=int, default=None)
    v_frames.add_argument("--count", type=int, default=4)
    v_frames.add_argument("--interval-ms", type=int, default=None)
    v_frames.add_argument("--json", action="store_true", help="compact UTF-8 JSON")

    v_submit = vsub.add_parser("submit")
    v_submit.add_argument("project_id")
    v_submit.add_argument("--input", required=True)
    v_submit.add_argument("--json", action="store_true", help="compact UTF-8 JSON")

    v_report = vsub.add_parser("report")
    v_report.add_argument("project_id")
    v_report.add_argument("--batch", required=True, dest="batch_id")
    v_report.add_argument("--code", required=True)
    v_report.add_argument("--message", default="")
    v_report.add_argument("--input-hash", default=None)
    v_report.add_argument("--json", action="store_true", help="compact UTF-8 JSON")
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
        body = load_json(args.input)
        if args.auto:
            body["auto_draft"] = True
        result = api("POST", "/projects", body)
    elif args.command == "retry":
        result = api("POST", f"/jobs/{args.job_id}/retry")
    elif args.command == "vision":
        route = f"/projects/{args.project_id}/vision"
        if args.vision_command == "next":
            while True:
                res = api("POST", route + "/next", {})
                if not args.wait or res.get("state") != "pending":
                    return res, 0
                time.sleep(max(0.2, int(res.get("retry_after_ms", 1000)) / 1000.0))
        if args.vision_command == "frames":
            body = {"shot_id": args.shot_id, "count": args.count}
            if args.start_ms is not None:
                body["start_ms"] = args.start_ms
            if args.end_ms is not None:
                body["end_ms"] = args.end_ms
            if args.interval_ms is not None:
                body["interval_ms"] = args.interval_ms
            return api("POST", route + "/frames", body), 0
        if args.vision_command == "submit":
            return api("POST", route + "/submit", load_json(args.input)), 0
        body = {"batch_id": args.batch_id, "code": args.code, "message": args.message}
        if args.input_hash is not None:
            body["input_hash"] = args.input_hash
        return api("POST", route + "/report", body), 0
    else:
        route = f"/projects/{args.project_id}"
        if args.command == "status":
            return api("GET", route), 0
        if args.command == "open":
            return api("POST", route + "/workbench"), 0
        if args.command == "evidence":
            return api("GET", route + "/analysis/evidence"), 0
        if args.command == "writing":
            return api("GET", route + "/writing"), 0
        if args.command == "diagnostics":
            result = api("GET", route + f"/revisions/{args.rev}/diagnostics")
            return result, 0 if result["exportable"] else 3
        if args.command in {"compose", "voice"}:
            body = {"base_rev": args.base_rev} if args.command == "compose" else {"revision": args.rev}
            if args.tts:
                body["tts"] = load_json(args.tts)
            if args.command == "compose":
                if args.input:
                    body["plan"] = load_json(args.input)
                if args.style:
                    body["style"] = args.style
            result = api("POST", route + "/" + args.command, body)
        elif args.command == "analyze":
            opts = load_json(args.options) if args.options else {}
            result = api("POST", route + "/analyze", {"options": opts, "force": args.force})
        elif args.command == "edit":
            body = load_json(args.patch)
            body["base_rev"] = args.base_rev
            result = api("PATCH", route + "/draft", body)
            if not args.wait or not result.get("job_id"):
                return result, 0
        elif args.command == "select":
            result = api("POST", route + "/selection", load_json(args.input))
        else:
            options = load_json(args.options) if args.options else {}
            result = api("POST", route + "/exports", {**options, "revision": args.rev})
    if getattr(args, "wait", False):
        while True:
            job = api("GET", "/jobs/" + result["job_id"])
            if job["state"] in {"succeeded", "needs_input", "failed"}:
                result["job"] = job
                if job["state"] == "succeeded" and args.command in {"export", "analyze", "compose", "voice", "edit"}:
                    result.update(job["result"])
                    if job["result"].get("diagnostics", {}).get("exportable") is False:
                        return result, 3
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
