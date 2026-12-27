"""Print the AgentCAP command that runs Claude Code on NL2Repo with this backend's settings.

The tool lists, version and context variables come from claude/, so the two paths cannot drift apart.
This only prints the command: it starts nothing. See docs/claude-backend/AGENTCAP_PRESET.md.
"""

import argparse
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from claude.config import EFFORTS, model_environment  # noqa: E402
from claude.runner import ALLOWED_TOOLS, CLAUDE_CODE_VERSION, DISALLOWED_TOOLS  # noqa: E402
from runner import positive_int  # noqa: E402


def preset_flags(model: str, context_window: int, max_tokens=None, max_turns=None) -> list:
    """AgentCAP --ak (agent option) and --ae (agent environment) flags."""
    settings = {"model": model, "context_window": positive_int(context_window, "context window")}
    if max_tokens is not None:
        settings["max_tokens"] = positive_int(max_tokens, "max tokens")
    options = [f"version={CLAUDE_CODE_VERSION}", f"allowed_tools={','.join(ALLOWED_TOOLS)}",
               f"disallowed_tools={','.join(DISALLOWED_TOOLS)}"]
    if max_turns is not None:
        options.append(f"max_turns={positive_int(max_turns, 'max turns')}")
    # Harbor points every model alias at the main model itself.
    variables = [pair for pair in model_environment(settings) if not pair.startswith("ANTHROPIC_DEFAULT_")]
    variables.append("DISABLE_AUTOUPDATER=1")
    return [part for option in options for part in ("--ak", option)] + \
           [part for pair in variables for part in ("--ae", pair)]


def command(args: argparse.Namespace, extra: list) -> list:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.api_key_name):
        raise ValueError("--api-key-name must name the environment variable that holds the key, not the key")
    result = ["python", "-m", "agent_cap.harbor", args.action, "--harness", "claude-code", "--benchmark", "nl2repo",
              "--dataset", args.dataset, "--model", args.model, "--base-url", args.base_url,
              "--api-key-name", args.api_key_name]
    if args.effort:
        result += ["--effort", args.effort]
    return result + preset_flags(args.model, args.context_window, args.max_tokens, args.max_turns) + extra


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     epilog="Unknown options are passed on to AgentCAP, e.g. --task-names or --job-name.",
                                     allow_abbrev=False)
    parser.add_argument("action", choices=["job", "run"], help="job writes the job file only; run calls the model")
    parser.add_argument("--dataset", default="datasets/nl2repo")
    parser.add_argument("--model", required=True)
    parser.add_argument("--base-url", required=True, help="Anthropic Messages endpoint, reachable from the container")
    parser.add_argument("--api-key-name", required=True, help="name of the variable that holds the key")
    parser.add_argument("--context-window", type=int, required=True, help="the model's real window, e.g. 262144")
    parser.add_argument("--max-tokens", type=int)
    parser.add_argument("--max-turns", type=int)
    parser.add_argument("--effort", choices=sorted(EFFORTS))
    args, extra = parser.parse_known_args(argv)
    try:
        print(shlex.join(command(args, extra)))
    except ValueError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
