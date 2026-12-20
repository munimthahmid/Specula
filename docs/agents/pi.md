# Pi

Pi (`--agent=pi`) can run models from many providers. It does not run in Specular's sandbox, and `specular setup` does not register MCP servers for it.

## Setup

Install the [Pi CLI](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) so that `pi` is on your `PATH`, and configure your model provider's login in Pi itself.

`specular setup` installs the skills into the `skills` directory of Pi's agent directory (`~/.pi/agent`, or `$PI_CODING_AGENT_DIR`) but does not register Specular's MCP servers. Pipeline runs do not need them: Specular gives Pi the tools a run needs on its own.

## Models and accounts

Specular's Pi adapter also reads `PI_MODEL` and `PI_EFFORT`. Model names take Pi's `provider/model` form, for example `--model=PROVIDER/MODEL`. Pi calls the effort the thinking level.

## Sandbox

Pi does not run in the sandbox. With `SPECULAR_SANDBOX=on`, Specular prints a warning and runs Pi without it.

## Resource monitoring

Pi has no way to report the remaining quota, so Specular waits one hour after a rate limit.

## Other notes

Specular gives each Pi launch its own temporary directory as `TMPDIR` and deletes it when the launch ends. Files that Pi or the commands it runs write to `TMPDIR` do not outlive the launch.
