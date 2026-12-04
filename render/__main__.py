import argparse
import json
import sys
from pathlib import Path

from . import RenderError, render_snapshot
from .timeline import Timeline


def main():
    parser = argparse.ArgumentParser(description="Compile or inspect an immutable storyboard revision")
    parser.add_argument("action", choices=("export", "preview", "inspect"))
    parser.add_argument("draft", type=Path)
    parser.add_argument("--revision", type=int, required=True)
    parser.add_argument("--project-root", type=Path, help="root of relative asset paths (default: draft directory)")
    parser.add_argument("--output-root", type=Path, help="default: PROJECT/exports")
    args = parser.parse_args()
    try:
        raw = json.loads(args.draft.read_text(encoding="utf-8-sig"))
        root = args.project_root or args.draft.parent
        if args.action == "inspect":
            plan = Timeline(raw, root, args.revision)
            result = dict(revision=plan.rev, segments=[c.id for c in plan.cuts], body_ms=plan.body,
                          outro_ms=plan.joined-plan.body, expected_duration_ms=round(plan.joined*10/11))
        else:
            result = render_snapshot(raw, project_root=root, output_root=args.output_root or root/"exports",
                                     revision=args.revision, preview=args.action == "preview")
        print(json.dumps(result, ensure_ascii=True))
    except (RenderError, OSError, ValueError, TypeError, KeyError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=True), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
