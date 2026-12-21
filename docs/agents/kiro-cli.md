# Kiro CLI

Kiro CLI (`--agent=kiro-cli`) loads the hooks and MCP servers that the analyzed repository ships, without asking; see [Other notes](#other-notes). It reports the credits it uses rather than a cost.

## Setup

Install the CLI from [kiro.dev/cli](https://kiro.dev/cli), then log in once with `kiro-cli login`, or set `KIRO_API_KEY`. A stored login takes precedence over `KIRO_API_KEY`; run `kiro-cli logout` to use the key. Specular prints a warning when the CLI is older than the builds it has been used with; older builds still run, but Specular needs Kiro CLI 3.5.0 or newer to tell rate limits and temporary failures from other errors.

The skills go to `~/.kiro/skills`, and the MCP servers are registered for your user with `kiro-cli mcp add --scope global`.

## Models and accounts

Specular's Kiro CLI adapter also reads `KIRO_MODEL` and `KIRO_EFFORT`; `kiro-cli chat --list-models` lists the model IDs, for example `claude-sonnet-5.5`. The effort levels a model accepts depend on the model. Without a model or effort, Kiro uses its own defaults: the `chat.defaultModel` setting, or the model of the selected Kiro agent.

## Sandbox

Kiro CLI does not run in the sandbox. With `SPECULAR_SANDBOX=on`, Specular prints a warning and runs Kiro without it. Kiro has a sandbox of its own, which you configure in its `sandbox.json` settings.

## Resource monitoring

Kiro reports the credits each turn used, not tokens or a cost. Specular records them as `credits` in the launch's `.usage.json` and leaves the token counts out, so the summary shows Kiro's tokens as `-` and marks the usage of Kiro's work as incomplete.

Specular cannot read the Kiro account's usage, so it waits one hour after a rate limit.

## Other notes

A Kiro run loads the hooks, agents and MCP servers of the directory it runs in, including a `.kiro` directory that the analyzed repository ships, without asking. Run Specular only on repositories whose code you are willing to run, as with any agent. Your own steering files and global settings in `~/.kiro` also apply to every run.

Specular's TLC task tools and context tools exist only for one run, and Kiro cannot add an MCP server for a single launch without writing a configuration file into the working directory or into your Kiro settings, so Specular does not give these tools to Kiro. Kiro runs TLC tasks with the equivalent shell scripts. In `--orchestration=single-session` and `--incremental` runs, Kiro therefore requests bug confirmation through a shell script, and Specular cannot compact its conversation; these runs have not been tested with Kiro CLI.
