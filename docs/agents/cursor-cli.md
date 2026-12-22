# Cursor CLI

Cursor CLI (`--agent=cursor-cli`) has no separate reasoning-effort setting: you choose the effort as part of the model name. It applies the rules stored in your Cursor account to Specular's runs; see [Other notes](#other-notes).

## Setup

Install the CLI with `curl https://cursor.com/install -fsS | bash`, then log in once with `cursor-agent login`, or set `CURSOR_API_KEY`. Specular prints a warning when the CLI is older than the builds it has been used with; older builds still run.

The skills go to `~/.cursor/skills` and the MCP servers to `~/.cursor/mcp.json`, which the Cursor editor reads too. Cursor also loads skills from `~/.claude/skills`, `~/.codex/skills` and `~/.agents/skills`, but a skill in `~/.cursor/skills` wins over one with the same name.

## Models and accounts

Specular's Cursor CLI adapter also reads `CURSOR_MODEL`; `cursor-agent models` lists the names. The reasoning effort is part of the model name, for example `grok-4.7-low` or `grok-4.7-high`. The names follow no single pattern: some put the effort at the end, some in the middle (`claude-opus-5-thinking-high`), and some models have no effort levels. `--effort`, `CURSOR_EFFORT` and an agent profile's `effort` are not used; each launch prints a warning that names the model to choose instead. Avoid the `-fast` variants unless you want Cursor's faster, higher-priced models.

```json
"profiles": {
  "cursor": {"agent": "cursor-cli", "model": "grok-4.7-low"}
}
```

## Resource monitoring

Cursor reports no cost, so the summary leaves the cost of Cursor's work empty.

Specular checks your Cursor plan usage only when `SPECULAR_CURSOR_QUOTA=on` is set, because the check reads an endpoint Cursor does not document, with the login from `cursor-agent login`. With it set, Specular waits for the billing cycle to reset when the plan usage for the run's model is above the threshold. Without it, or when the usage cannot be read (for example with `CURSOR_API_KEY`), Specular waits one hour after a rate limit.

## Other notes

In single-session and incremental CI runs, Cursor can request bug confirmation. Specular does not offer `request_context_compaction` to Cursor because it cannot compact a Cursor chat on demand.

Cursor applies the User Rules of your Cursor account (Cursor Settings, Rules) and any Team Rules set by your team's administrators to every Specular run. They are stored with the account, so they apply on every machine where you are logged in, and Specular cannot turn them off. A rule meant for interactive use can change Specular's results; for example, a rule asking for replies in another language makes the agents write their confirmation reports in that language. Review these rules before a run.

Cursor keeps chats and other state under `~/.cursor` for every directory it runs in, including the temporary directories Specular uses for bug confirmation. Specular does not remove them, so you may want to clean `~/.cursor` from time to time.
