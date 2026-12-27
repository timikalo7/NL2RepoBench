"""Translate a benchmark startPro entry into Claude Code launch settings."""

import os
import re
from urllib.parse import urlparse

from logging_config import get_logger
from runner import positive_int

logger = get_logger(__name__)

EFFORTS = {"low", "medium", "high", "xhigh", "max"}
AUTH_HEADERS = {"x-api-key": "ANTHROPIC_API_KEY", "bearer": "ANTHROPIC_AUTH_TOKEN"}
# Claude Code clamps CLAUDE_CODE_AUTO_COMPACT_WINDOW to 100,000-1,000,000 tokens.
MIN_COMPACT_WINDOW = 100_000


def _base_url(value) -> str:
    """Return the server root. Errors never quote the value: it may hold a password or key."""
    try:
        parsed = urlparse(value) if isinstance(value, str) else None
        valid = bool(parsed and parsed.scheme in {"http", "https"} and parsed.hostname) and parsed.port != 0
    except ValueError:  # urlparse can quote the user and password in its own message.
        valid = False
    if not valid or re.search(r"[\s\x00-\x1f\x7f\ud800-\udfff]", value):
        raise ValueError("baseUrl must be an http(s) URL with a host, for example https://api.anthropic.com")
    # "@", "%40" and ";" are refused in the path too: a password may contain "/".
    if re.search(r"[@?#;]|%40", value):
        raise ValueError("baseUrl must not hold credentials, a query or a fragment; name the key in apiKeyEnv")
    base_url = value.rstrip("/")
    # Claude Code appends /v1/messages itself. Look at the path only: a host may be called v1.
    return base_url[:-3] if parsed.path.rstrip("/").endswith("/v1") else base_url


def resolve_model(entry: dict) -> tuple:
    """Return public launch settings and a separate secret-bearing environment."""
    for field in ("sk", "reasoningEfforts", "compat"):
        if field in entry:
            raise ValueError(f"{field} is not accepted by the claude backend")
    if re.search(r"[\ud800-\udfff]", entry["moduleName"]):
        raise ValueError("moduleName must be valid Unicode text")
    protocol = entry.get("protocol", "anthropic-messages")
    if protocol != "anthropic-messages":
        raise ValueError("protocol must be anthropic-messages: Claude Code speaks only the Anthropic Messages format")
    # No fallback to NL2REPO_BASE_URL: it is exported for DeepSeek runs and would redirect a Claude run.
    base_url = _base_url(entry.get("baseUrl"))
    auth_header = entry.get("authHeader", "x-api-key")
    if not isinstance(auth_header, str) or auth_header not in AUTH_HEADERS:
        raise ValueError(f"authHeader must be one of {sorted(AUTH_HEADERS)}")
    key_env = entry.get("apiKeyEnv", "NL2REPO_API_KEY")
    if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
        raise ValueError("apiKeyEnv must name an environment variable")
    key = os.environ.get(key_env)
    if not isinstance(key, str) or not key.strip():
        # Never quote the name: it may be a key pasted here by mistake.
        raise ValueError("apiKeyEnv must name an environment variable that holds the key (default NL2REPO_API_KEY); "
                         "that variable is not set or is blank")
    public = {"model": entry["moduleName"], "base_url": base_url, "auth_header": auth_header, "api_key_env": key_env}
    if "maxTokens" in entry:
        public["max_tokens"] = positive_int(entry["maxTokens"], "maxTokens")
    if "contextWindow" in entry:
        window = positive_int(entry["contextWindow"], "contextWindow")
        public["context_window"] = window
        if window < MIN_COMPACT_WINDOW and public["model"].startswith("claude-"):
            logger.warning("contextWindow below %d has no effect on a recognised Claude model ID", MIN_COMPACT_WINDOW)
    if "reasoningEffort" in entry:
        effort = entry["reasoningEffort"]
        if not isinstance(effort, str) or effort not in EFFORTS:
            raise ValueError(f"reasoningEffort must be one of {sorted(EFFORTS)}")
        public["reasoning_effort"] = effort
    secret_env = {AUTH_HEADERS[auth_header]: key, "ANTHROPIC_BASE_URL": base_url}
    return public, secret_env


def model_environment(model: dict) -> list:
    """Non-secret --env NAME=VALUE pairs derived from the model settings."""
    pairs = [f"ANTHROPIC_DEFAULT_HAIKU_MODEL={model['model']}"]
    if "max_tokens" in model:
        pairs.append(f"CLAUDE_CODE_MAX_OUTPUT_TOKENS={model['max_tokens']}")
    if "context_window" in model:
        pairs.append(f"CLAUDE_CODE_MAX_CONTEXT_TOKENS={model['context_window']}")
        if model["context_window"] >= MIN_COMPACT_WINDOW:
            pairs.append(f"CLAUDE_CODE_AUTO_COMPACT_WINDOW={model['context_window']}")
    return pairs
