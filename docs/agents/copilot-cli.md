# GitHub Copilot CLI

GitHub Copilot CLI (`--agent=copilot-cli`) needs Copilot CLI 1.0.51 or newer. Specular can pass it prompts only up to a size limit, so debate prompts need another agent; see [Other notes](#other-notes).

## Setup

Install the CLI with `npm install -g @github/copilot` (Node.js 22 or newer), or on macOS and Linux with `curl -fsSL https://gh.io/copilot-install | bash`; GitHub's [installation guide](https://docs.github.com/en/copilot/how-tos/set-up/install-copilot-cli) lists other ways. Run `copilot` once and log in with its `/login` command. On machines without an interactive login, set `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` to a fine-grained personal access token with the "Copilot Requests" permission. `COPILOT_HOME` selects Copilot's configuration directory as usual (`~/.copilot` by default).

Global setup uses `~/.agents/skills`. Local setup uses `.github/skills` in the [selected project](README.md).
Both options register the MCP servers for your user in `COPILOT_HOME`.

## Models and accounts

Specular's Copilot CLI adapter also reads `COPILOT_MODEL`. Without a model or effort, Copilot uses the defaults in its own settings.

## Sandbox

On Linux, Copilot cannot create its session database, `session-store.db`, inside the sandbox, so sandboxed runs record no token usage until Copilot has run once outside the sandbox.

## Resource monitoring

The cost is converted from the AI Credits Copilot records, at $0.01 per credit. It is the value of the usage: your bill may be lower when included or pooled credits cover it.

Specular checks the Copilot quota only when `SPECULAR_COPILOT_QUOTA=on` is set, because the check talks to Copilot through an interface GitHub may still change. With it set, Specular reads the account's limited quotas, such as monthly premium requests; quotas that allow paid overage are not checked. Without it, or when the quota cannot be read, Specular waits one hour after a rate limit.

## Other notes

Specular passes the prompt to Copilot CLI as a command-line argument, which Linux limits to 128 KiB, so it stops a prompt over about 124,000 bytes before launching and says so in the phase log. Ordinary phase prompts fit; debate prompts with `--confirm-debate`, which include an earlier transcript, often do not. If you use debate, run the `confirm` phase with Claude Code or Codex through a [hybrid agent configuration](../Usage.md#hybrid-agent-configuration).
