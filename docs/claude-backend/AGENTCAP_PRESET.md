# Claude Code settings for AgentCAP

`scripts/agentcap_claude.py` prints an AgentCAP command that runs Harbor's `claude-code` agent on NL2Repo with the same settings as this backend. It needs no change to AgentCAP or Harbor.

```
python3 scripts/agentcap_claude.py job --dataset datasets/nl2repo --model qwen3.5-397b-a17b-fp8 \
  --base-url http://172.17.0.1:4000 --api-key-name LITELLM_MASTER_KEY --context-window 262144 \
  --task-names jsonlines --out job.yaml
```

Run the printed command from an AgentCAP checkout. `job` only writes the job file, `run` calls the model. Unknown options go straight to AgentCAP. An OpenAI-format endpoint needs a gateway such as LiteLLM in front.

## What it sets

- **Context window:** Claude Code assumes 1M tokens for a model it doesn't recognise, so `--context-window` is required.
- **Tools:** subagents, skills, web tools and nested `claude` runs are off.
- **Version:** Claude Code is pinned to the backend's version.

## Still different from this backend

- The prompt is AgentCAP's own.
- The agent runs as root and can read the API key.

Both paths leave the network open while the agent works, so it could download the package it is meant to build.

Tested with AgentCAP `6d4d3b9` and Harbor 0.26.0.
