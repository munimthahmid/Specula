# OpenCode

OpenCode (`--agent=opencode`) can run models from many providers. It does not run in Specular's sandbox, and `specular setup` does not register MCP servers for it.

## Setup

Install the CLI with `curl -fsSL https://opencode.ai/v2/install | bash` or `npm install -g @opencode/cli`; the [OpenCode documentation](https://opencode.ai/docs) lists other ways. Start `opencode` once and connect your model provider with its `/connect` command.

`specular setup` installs the skills into `~/.config/opencode/skills` (or `$XDG_CONFIG_HOME/opencode/skills`) but does not register Specular's MCP servers. If you want them when using OpenCode interactively, add them to OpenCode's configuration yourself.

## Models and accounts

Specular's OpenCode adapter also reads `OPENCODE_MODEL` and `OPENCODE_EFFORT`. Model names take OpenCode's `provider/model` form, for example `--model=PROVIDER/MODEL`. OpenCode calls the effort the model's variant, and which values exist depends on the model.

## Sandbox

OpenCode does not run in the sandbox. With `SPECULAR_SANDBOX=on`, Specular prints a warning and runs OpenCode without it.

## Resource monitoring

The quota depends on the provider OpenCode is configured with, so Specular cannot read it and waits one hour after a rate limit.
