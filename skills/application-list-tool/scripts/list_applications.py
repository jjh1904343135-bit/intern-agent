from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tool_support import bootstrap_project_paths, emit, fail, ok, resolve_user_id, run_chat_runtime_tool

TOOL = "application-list-tool"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="List a user's manual application workflow records.")
    parser.add_argument("--user-id", help="User UUID.")
    parser.add_argument("--email", default="admin@example.com", help="User email used when --user-id is absent.")
    parser.add_argument("--limit", type=int, default=10, help="Maximum records to include.")
    parser.add_argument("--self-test", action="store_true", help="Emit deterministic sample JSON without database access.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.self_test:
        emit(ok(TOOL, {"total": 1, "statuses": {"saved": 1}, "mode": "self-test"}))
        return 0
    input_payload = {"user_id": args.user_id, "email": args.email, "limit": args.limit}
    try:
        bootstrap_project_paths()
        from app.core.database import session_local

        db = session_local()
        try:
            user_id = resolve_user_id(db, user_id=args.user_id, email=args.email)
            if not user_id:
                emit(ok(TOOL, {"total": 0, "statuses": {}, "reason": "user_not_found"}, input_payload=input_payload))
                return 0
            payload = run_chat_runtime_tool(
                db=db,
                tool_name="application_list",
                user_id=user_id,
                message="list applications",
                intent="application_tracking",
                tool_args={"application_list": {"limit": args.limit}},
            )
            payload = dict(payload)
            emit(ok(TOOL, payload, input_payload=input_payload))
            return 0
        finally:
            db.close()
    except Exception as exc:
        emit(fail(TOOL, exc, input_payload=input_payload))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
