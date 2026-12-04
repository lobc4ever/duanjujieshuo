"""Independent JSON validation entry point; does not own the main duanju CLI."""
from __future__ import annotations

import argparse
import getpass
import json
from pathlib import Path
import sys
import time

from .credentials import WindowsCredentialStore
from .download import FFprobe, atomic_json, read_json
from .models import ProviderError, order_episodes, parse_shares
from .provider import BaiduProvider, attach_local_files, check_project


def emit(value, stream=None):
    print(json.dumps(value, ensure_ascii=False), file=stream or sys.stdout, flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="百度来源独立验证入口，标准输出为 JSON。")
    parser.add_argument("command", choices=["auth", "logout", "parse", "resolve", "list", "fetch", "list-drive", "fetch-drive", "local"])
    parser.add_argument("--input", type=Path, help="UTF-8 请求 JSON；不得包含 token 或 Cookie")
    parser.add_argument("--account", default="default")
    parser.add_argument("--app-id", default="")
    parser.add_argument("--project-dir", type=Path)
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args(argv)
    request = {}
    try:
        if args.command == "auth":
            # Input never appears in shell history, arguments, JSON snapshots or stdout.
            if not sys.stdin.isatty() or not sys.stderr.isatty():
                raise ProviderError("AUTH_INTERACTIVE_REQUIRED", "请在本机交互终端运行 auth，避免凭据回显。")
            token = getpass.getpass("Access token (hidden): ")
            hours = float(input("Valid for how many hours (0 = unknown): "))
            if not token or hours < 0:
                raise ProviderError("INVALID_INPUT", "请输入授权令牌和非负有效小时数。")
            WindowsCredentialStore().put(args.account, {"access_token": token,
                "expires_at": time.time() + hours * 3600 if hours else 0})
            emit({"state": "authorized", "account": args.account})
            return 0
        if args.command == "logout":
            WindowsCredentialStore().delete(args.account)
            emit({"state": "credentials_removed"})
            return 0
        if args.input is None:
            raise ProviderError("INVALID_INPUT", "请通过 --input 指定 UTF-8 请求文件。")
        request = json.loads(args.input.read_text(encoding="utf-8-sig"))
        if not isinstance(request, dict) or any(k in request for k in ("access_token", "cookie", "refresh_token")):
            raise ProviderError("INVALID_INPUT", "请求必须为 JSON 对象，授权仅从本机凭据库读取。")
        project_id = request.get("project_id", "")
        if not isinstance(project_id, str) or not project_id:
            raise ProviderError("INVALID_INPUT", "必须提供现有项目的 project_id。")
        if args.project_dir and args.project_dir.is_dir():
            check_project(args.project_dir, project_id)
        if args.command == "parse":
            emit({"project_id": project_id, "shares": [x.public() for x in parse_shares(request["text"], request.get("extraction_code"))]})
            return 0
        if args.command in ("fetch", "fetch-drive", "local") and args.project_dir is None:
            raise ProviderError("INVALID_INPUT", "接入素材必须指定现有项目的 --project-dir。")
        probe = FFprobe(args.ffprobe)
        if args.command == "local":
            result = attach_local_files(project_id, args.project_dir, request["files"], probe=probe)
        else:
            provider = BaiduProvider(WindowsCredentialStore(), args.account, app_id=args.app_id,
                                     source_kind=request.get("source_kind", "ordinary_share"), probe=probe)
            if args.command.endswith("-drive"):
                candidates = provider.list_drive(request["directory"])
                ref = None
            else:
                ref = provider.resolve(request["text"], request.get("extraction_code"))
                if args.command == "resolve":
                    emit({"schema_version": 1, "project_id": project_id, "state": "resolved", "share": ref.public()})
                    return 0
                candidates = provider.list(ref)
            selected = order_episodes(candidates, request.get("ordered_ids"))
            if args.command in ("list", "list-drive"):
                result = {"schema_version": 1, "project_id": project_id, "state": "selection_ready",
                          "candidates": [x.public() for x in candidates], "ordered_ids": [x.file_id for x in selected]}
            else:
                def progress(event):
                    emit(event, sys.stderr)
                if ref:
                    result = provider.fetch(ref, candidates, project_id, args.project_dir, request.get("ordered_ids"), progress)
                else:
                    result = provider.fetch_drive(candidates, project_id, args.project_dir, request.get("ordered_ids"), progress)
        if args.project_dir:
            atomic_json(args.project_dir / "source-status.json", {"schema_version": 1, "project_id": project_id, "state": result["state"]})
        emit(result)
        return 0
    except (ProviderError, KeyError, TypeError, ValueError, OSError) as error:
        if not isinstance(error, ProviderError):
            error = ProviderError("INVALID_INPUT", "请求或本地文件无法读取，请检查 JSON 字段、路径和访问权限。")
        result = error.public(request.get("project_id", "") if isinstance(request, dict) else "")
        if args.project_dir and args.project_dir.is_dir() and error.code != "PROJECT_MISMATCH":
            manifest = read_json(args.project_dir / "source-manifest.json")
            result["completed_assets"] = manifest.get("files", [])
            try:
                atomic_json(args.project_dir / "source-status.json", result)
            except OSError:
                # A full/read-only disk must not suppress the actionable JSON result.
                result["status_persisted"] = False
        emit(result)
        return 2 if not error.retryable else 3


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    raise SystemExit(main())
