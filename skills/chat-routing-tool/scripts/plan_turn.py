from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tool_support import bootstrap_project_paths, emit, fail, ok

TOOL = "chat-routing-tool"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Inspect deterministic chat intent and visible-tool routing.")
    parser.add_argument("--message", help="User message to route.")
    parser.add_argument("--history-json", default="[]", help="JSON list of recent chat messages.")
    parser.add_argument("--tool-context-json", default="{}", help="JSON object with existing tool context.")
    parser.add_argument("--self-test", action="store_true", help="Emit deterministic sample JSON without app imports.")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.self_test:
        emit(
            ok(
                TOOL,
                {
                    "intent": "job_search",
                    "tools": ["resume_profile", "job_search"],
                    "policy": "ChatRoutePolicy",
                    "mode": "self-test",
                },
            )
        )
        return 0
    input_payload = {"message": args.message, "has_history": bool(args.history_json), "has_tool_context": bool(args.tool_context_json)}
    try:
        if not args.message:
            raise ValueError("--message is required")
        bootstrap_project_paths()
        from app.features.chat.routing import ChatRoutePolicy

        turn = ChatRoutePolicy().route(args.message)
        emit(
            ok(
                TOOL,
                {
                    "intent": turn.intent,
                    "tools": list(turn.visible_tools),
                    "response_contract": turn.response_contract,
                    "policy": "ChatRoutePolicy",
                },
                input_payload=input_payload,
            )
        )
        return 0
    except Exception as exc:
        emit(fail(TOOL, exc, input_payload=input_payload))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
