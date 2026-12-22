# Agents

Specular uses a coding agent to do the work of each phase. Select it with `--agent`, or choose agents per phase with an agent profile in a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration). Specular starts the agent's installed CLI and uses its existing login, so install the CLI and log in before a run. We actively test Claude Code and Codex, and have also tested Cursor CLI and GitHub Copilot CLI. Other agents may work, but we do not test them regularly.

Yes means Specular supports the feature for that agent, No means it does not, and Opt-in means it is off until you turn it on. A linked cell has something you should know first; follow the link.

- Model and effort: you can choose the model and the reasoning effort.
- Sandbox: the agent runs in the agent sandbox when you set `SPECULAR_SANDBOX=on`.
- Cost: the run summary shows what the agent's work cost.
- Quota check: Specular reads the account's remaining quota before each phase and waits for it to reset when it is nearly used up, instead of running into the limit.

| Agent | `--agent` | Model and effort | Sandbox | Cost | Quota check |
|---|---|---|---|---|---|
| [Claude Code](claude-code.md) | `claude-code` | Yes | [Yes](claude-code.md#sandbox) | Yes | [Yes](claude-code.md#resource-monitoring) |
| [Codex](codex.md) | `codex` | Yes | Yes | Yes | [No](codex.md#resource-monitoring) |
| [GitHub Copilot CLI](copilot-cli.md) | `copilot-cli` | Yes | [Yes](copilot-cli.md#sandbox) | Yes | [Opt-in](copilot-cli.md#resource-monitoring) |
| [Cursor CLI](cursor-cli.md) | `cursor-cli` | [Yes](cursor-cli.md#models-and-accounts) | Yes | [No](cursor-cli.md#resource-monitoring) | [Opt-in](cursor-cli.md#resource-monitoring) |
| [Kiro CLI](kiro-cli.md) | `kiro-cli` | Yes | [No](kiro-cli.md#sandbox) | [No](kiro-cli.md#resource-monitoring) | [No](kiro-cli.md#resource-monitoring) |
| [OpenCode](opencode.md) | `opencode` | Yes | [Yes](opencode.md#sandbox) | Yes | [No](opencode.md#resource-monitoring) |
| [Pi](pi.md) | `pi` | Yes | [Yes](pi.md#sandbox) | Yes | [No](pi.md#resource-monitoring) |
| [Antigravity CLI](agy.md) | `agy` | Yes | Yes | [No](agy.md#resource-monitoring) | Yes |

The sections below describe what is the same for every agent. Each agent's page adds only what is specific to it.

## Setup

`specular setup` detects agent CLIs on your `PATH` and asks which ones to configure.
For local skills, the project is the directory where you start setup. An editable install uses the Specular checkout instead.
Setup registers three MCP servers for each selected agent except OpenCode and Pi.
Setup reuses matching server entries. If it recognizes an old tool path for this installation, it asks before updating the entry.
If a different server uses the same name, setup leaves it in place and reports the conflict.
After an upgrade, run `specular setup --check` from the project directory. Use `specular setup` to repair agent settings.
For the Codex plugin, select `plugin` again to refresh the bundled skills.

## Models and accounts

Choose the model with `--model`, `SPECULAR_MODEL`, or an agent profile's `model`, and the reasoning effort with `--effort`, `SPECULAR_EFFORT`, or an agent profile's `effort`. Specular's agent adapters also read per-agent environment variables, such as `CODEX_MODEL` and `CODEX_EFFORT`; each agent's page lists them. When several are set, `--model` or the profile's `model` wins, then `SPECULAR_MODEL`, then the adapter's variable; the same order holds for the effort. The names and values are those the agent itself accepts. Without a model or effort, the agent uses its own default.

```bash
specular run mysys --agent=codex --model=gpt-6.1-sol --effort=high --artifact=/path/to/repo
```

Each agent runs under the account its CLI is logged into. Only Claude Code can switch between several accounts, with `--claude-alias`; the other agents ignore that option.

## Sandbox

With `SPECULAR_SANDBOX=on`, the agent and every process it starts run in Specular's agent sandbox, which allows writes only to the workspace and to the paths you add. Agents that have to record their own sessions to run are also allowed to write those records, and nothing else in their configuration, except that [Pi](pi.md#sandbox) can also write its credentials; the [sandbox guide](../../scripts/launch/sandbox/README.md) lists them for each agent. [Optional sandbox dependencies](../Usage.md#optional-sandbox-dependencies) explains how to install and configure the sandbox.

## Resource monitoring

Each launch's log and token usage are kept next to the phase's output, and the run summary adds up the tokens and the cost of every phase. When Specular cannot count a launch completely, for example a retried turn whose earlier attempts it cannot add up, the summary marks that usage as incomplete rather than showing a lower number.

When an agent hits a rate limit, Specular waits and then continues the same session. For agents whose quota Specular can read, it also checks the quota before each phase and `specular batch` task and waits for the reset when the quota is nearly used up, at most `QUOTA_MAX_WAITS` times (6 by default); a reset more than seven days away stops the run. For the other agents, it waits one hour after a rate limit.

Specular waits when a quota window of up to a day, such as Claude Code's five-hour window, is above `QUOTA_SHORT` (85% by default), or a longer window, such as a weekly or monthly quota, is above `QUOTA_LONG` (95% by default). `specular batch` takes these thresholds as `--threshold` (80% by default) and `--threshold-7day` (95% by default).
