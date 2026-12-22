# Pi

Pi (`--agent=pi`) can run models from many providers. `specular setup` does not register MCP servers for it.

## Setup

Install the [Pi CLI](https://github.com/earendil-works/pi/tree/main/packages/coding-agent) so that `pi` is on your `PATH`, and configure your model provider's login in Pi itself.

`specular setup` installs the skills into the `skills` directory of Pi's agent directory (`~/.pi/agent`, or `$PI_CODING_AGENT_DIR`) but does not register Specular's MCP servers. Pipeline runs do not need them: Specular gives Pi the tools a run needs on its own.

## Models and accounts

Specular's Pi adapter also reads `PI_MODEL` and `PI_EFFORT`. Model names take Pi's `provider/model` form, for example `--model=PROVIDER/MODEL`. Pi calls the effort the thinking level.

## Sandbox

In the sandbox, Pi uses its own agent directory for each directory it runs in: `~/.pi/agent-specular-sandbox-<hash>`, beside your agent directory. Your settings, models, extensions and skills are linked into it, so Pi reads them but cannot change them. Sessions stay in its `sessions` directory. Specular ignores `PI_CODING_AGENT_SESSION_DIR` and the `sessionDir` setting there, so `pi --resume` outside the sandbox does not list these sessions, and a run cannot be resumed after you turn the sandbox on or off. If Specular cannot create this directory, it stops before starting Pi.

`auth.json`, `models-store.json` and `mcp-auth.json` are shared by all sandboxed runs through hard links in `~/.pi/agent/specular-sandbox/shared`, so a login or token refresh reaches your files. If one of them is on another file system than the agent directory, Specular stops before starting Pi.

- **Credentials:** a sandboxed agent can change these three files. Pi runs an API key in `auth.json` that starts with `!` as a command, also outside the sandbox.
- **Parallel runs:** with a subscription login, use Pi 1.5.1 or later, which prevents sandboxed runs from refreshing the same token at once. This does not cover Pi running outside the sandbox at the same time, or logins to MCP servers; if two runs refresh such a token at once, one can fail.

## Resource monitoring

Pi has no way to report the remaining quota, so Specular waits one hour after a rate limit.

## Other notes

Specular gives each Pi launch its own temporary directory as `TMPDIR` and deletes it when the launch ends. Files that Pi or the commands it runs write to `TMPDIR` do not outlive the launch.
