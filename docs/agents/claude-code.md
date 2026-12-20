# Claude Code

Claude Code (`--agent=claude-code`) is the default agent, and the only one that can switch between several accounts.

## Setup

Install [Claude Code](https://code.claude.com/docs/en/setup) and run `claude` to log in.
Global setup uses `~/.claude/skills` and registers MCP servers for your user.
Local setup uses `.claude/skills` in the [selected project](README.md) and registers servers for that project.

## Models and accounts

Specular's Claude Code adapter also reads `CLAUDE_MODEL`. The effort is one of `low`, `medium`, `high`, `xhigh` or `max`. Pipeline runs use `max` when you give no effort; `--effort=default` leaves the choice to Claude Code.

To use another Claude account, log in to it once with its own configuration directory, install Specular's skills and MCP servers there, and select it by name with `--claude-alias=NAME` or `CLAUDE_ALIAS=NAME`:

```bash
CLAUDE_CONFIG_DIR=~/.work claude      # log in to the second account once
CLAUDE_ALIAS=work specular setup      # install skills and MCP servers for it
specular run mysys --claude-alias=work --artifact=/path/to/repo
```

The alias `NAME` selects the account in `~/.NAME`; the default, `claude`, selects `~/.claude`. The quota check uses the same account. A run remembers its account, so continuing it with `--run-id` under another alias is refused unless you add `--fresh-context`.

## Sandbox

Resuming a session in the sandbox needs Claude Code 2.1.234 or newer. With an older version, Specular prints a warning, and a retried or resumed turn fails.

## Resource monitoring

Specular reads the account's subscription usage with `curl`; without `curl` it prints a warning and runs without the check. Claude Code's five-hour window uses the `QUOTA_SHORT` threshold and its seven-day window the `QUOTA_LONG` threshold; see [Agents](README.md#resource-monitoring).

## Claude Code-compatible CLIs

To use your own CLI that works like Claude Code, set `SPECULAR_CLAUDE_COMMAND` to its command name or path, both for `specular setup` and for runs. `--agent=claude-code` then starts that CLI instead of `claude`. Specular has no quota check for it and waits one hour after a rate limit.

The CLI needs to support:

- `--print` with the prompt on standard input, `--dangerously-skip-permissions`, `--output-format json` and `--output-format stream-json --verbose`, `--resume ID`, `--model`, `--effort`, `--max-budget-usd`, `--mcp-config FILE`, `--append-system-prompt-file FILE` and `--settings` (a file or JSON);
- a `session_id` field on its JSON events, and a final `result` record with `is_error`, `subtype`, `result`, `usage` and `total_cost_usd`, as Claude Code writes them;
- `CLAUDE_CONFIG_DIR` for its configuration, skills and sessions, with each session saved as `projects/<dir>/<session ID>.jsonl`;
- `Stop` hooks from `--settings`, which the stop gate uses;
- `/compact` on a resumed session;
- `mcp add`, which `specular setup` uses to register the MCP servers;
- in the sandbox, `CLAUDE_CODE_PROJECT_DIR_NAME` to name the session's `projects/` entry.

If your CLI differs in a few flags, point `SPECULAR_CLAUDE_COMMAND` at a small wrapper script that translates them.
