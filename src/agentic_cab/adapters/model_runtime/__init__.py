"""`ModelRuntime` adapters: the model "brain" the agent drives through the port.

- `anthropic_api.AnthropicApiRuntime`: the Anthropic Messages API tool-use loop
  on `AsyncAnthropic` (needs `ANTHROPIC_API_KEY`).
- `claude_agent_sdk.ClaudeAgentSdkRuntime`: the user's own Claude Code login,
  driven through the Claude Agent SDK.
- `replay.ReplayRuntime`: plays a scenario's recorded turns from
  `fixtures/model/<scenario>/` (no model, key or quota); fails loudly on drift.
- `recording.RecordingRuntime`: wraps another runtime and records its turns
  for replay (`make record`). Format: `replay_format.py`.

All are built only in `agentic_cab.composition`. They import nothing from
`agent/`, `tools/` or the shell; the system prompt and model id are passed in.
"""
