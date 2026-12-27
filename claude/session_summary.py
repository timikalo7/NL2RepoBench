"""Summarize a Claude Code stream-json run from stdout.jsonl."""

import json
import math
from pathlib import Path

DELEGATION_TOOLS = {"Agent", "Workflow", "Skill"}
# Real events nest about ten levels; far deeper ones would exhaust the stack when the result is saved.
MAX_DEPTH = 100


def _savable(value, depth: int = 0):
    """Copy a parsed JSON value so that write_json can store it: valid UTF-8, finite numbers, bounded depth."""
    if depth > MAX_DEPTH:
        raise ValueError(f"nested more than {MAX_DEPTH} levels")
    if isinstance(value, str):
        return value.encode("utf-8", errors="replace").decode("utf-8")  # JSON allows lone surrogates.
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, list):
        return [_savable(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {_savable(key): _savable(item, depth + 1) for key, item in value.items()}
    return value


def _list_field(event: dict, field: str, errors: list) -> list:
    value = event.get(field)
    if value is None or isinstance(value, list):
        return value or []
    errors.append(f"Malformed result event: {field} is not a list")
    return []


def summarize_run(stdout_path: Path) -> dict:
    """Find events by type and subtype; tolerate truncated or unparsable lines."""
    init, result, errors = None, None, []
    compactions = api_retries = delegations = tool_calls = failed_tool_calls = unparsable = 0
    try:
        # Split on "\n" only. splitlines() also splits on U+2028, U+2029 and U+0085, which JSON strings may contain,
        # and read_text() turns "\r", which JSON allows between tokens, into "\n".
        lines = Path(stdout_path).read_bytes().decode("utf-8", errors="replace").split("\n")
    except OSError as exc:
        lines = []
        unparsable = -1
        errors.append(f"Cannot read {stdout_path}: {type(exc).__name__}")
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            unparsable += 1  # A timeout can cut the last line short.
            continue
        except RecursionError:
            errors.append(f"Malformed event on line {number}: nested too deeply to parse")
            continue
        try:
            event = _savable(event)
        except ValueError as exc:
            errors.append(f"Malformed event on line {number}: {exc}")
            continue
        if not isinstance(event, dict):
            continue
        kind, subtype = event.get("type"), event.get("subtype")
        if kind is not None and not isinstance(kind, str):
            errors.append(f"Malformed event on line {number}: type is not a string")
            continue
        if kind == "system" and subtype == "init" and init is None:
            init = event
        elif kind == "system" and subtype == "compact_boundary":
            compactions += 1
        elif kind == "system" and subtype == "api_retry":
            api_retries += 1
        elif kind == "result":
            result = event  # Keep the last one.
        if kind in {"assistant", "user"}:
            if event.get("parent_tool_use_id") is not None:
                delegations += 1
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            content = message.get("content")
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result" and block.get("is_error") is True:
                    failed_tool_calls += 1
                if block.get("type") != "tool_use":
                    continue
                tool_calls += 1
                if not isinstance(block.get("name"), str):
                    errors.append(f"Malformed event on line {number}: tool_use name is not a string")
                elif block["name"] in DELEGATION_TOOLS:
                    delegations += 1

    summary = {"compactions": compactions, "api_retries": api_retries, "delegations": delegations,
               "tool_calls": tool_calls, "failed_tool_calls": failed_tool_calls, "unparsable_lines": unparsable}
    if init:
        summary.update(claude_code_version=init.get("claude_code_version"), model=init.get("model"),
                       tools=init.get("tools"))
    else:
        errors.append("No system/init event in stdout.jsonl")
    if result:
        denials = _list_field(result, "permission_denials", errors)
        summary.update(
            result_subtype=result.get("subtype"), is_error=result.get("is_error"),
            stop_reason=result.get("stop_reason"), num_turns=result.get("num_turns"),
            session_id=result.get("session_id"), total_cost_usd=result.get("total_cost_usd"),
            usage=result.get("usage"), model_usage=result.get("modelUsage"),
            permission_denials=len(denials),
            denied_tool_calls=[{"tool_name": d.get("tool_name"), "tool_input": d.get("tool_input")}
                               for d in denials if isinstance(d, dict)],
        )
        reported = _list_field(result, "errors", errors)
        if result.get("subtype") != "success" or result.get("is_error") is not False:
            errors.append(f"Final result is {result.get('subtype')!r} with is_error={result.get('is_error')!r}")
            for item in reported:
                errors.append(str(item)[:500])
    else:
        errors.append("No result event in stdout.jsonl")
    summary["status"] = "completed" if not errors else "incomplete"
    summary["errors"] = errors
    return summary
