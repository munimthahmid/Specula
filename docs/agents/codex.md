# Codex

Codex (`--agent=codex`) can also run models from other providers through Codex config profiles; see [Models and accounts](#models-and-accounts).

## Setup

Install the [Codex CLI](https://github.com/openai/codex) and log in with it. Specular uses the login and configuration in `CODEX_HOME` (`~/.codex` by default).

For Codex, `specular setup` offers two options:

- `y` installs skills in `~/.agents/skills` globally or `.agents/skills` in the [selected project](README.md). Both options register MCP servers with `codex mcp add`.
- `plugin` installs `specular-codex@specular` for the entire profile. Setup asks before it changes the profile. To update the plugin, run setup and select `plugin` again.

Specular checks the local Specular marketplace first. If the plugin is unavailable, Specular looks for the standalone skill.
If neither is available, Specular gives Codex the path to the bundled skill file.
This works for analysis after `specular setup --tools-only`. It does not change your profile or install MCP servers.
For the full integration, run `specular setup` and select one of the two options above.

An existing MCP server with the same name can override a plugin server.
If setup reports a conflict, inspect the named entry before you change it. Specular does not replace custom servers.

## Models and accounts

Specular's Codex adapter also reads `CODEX_MODEL` and `CODEX_EFFORT`. Without them, Codex uses the values in its `config.toml`.

An agent profile's `codex_profile` selects a Codex config profile, a file `$CODEX_HOME/NAME.config.toml` that Codex layers over `config.toml`. It is a settings layer, not an account, and is mainly used to run an agent profile on another provider's model, as described in [Use other model providers with Codex](../codex-model-providers.md). The file must exist; otherwise the launch stops instead of quietly falling back to the base configuration.

## Resource monitoring

When a turn completes, Specular adds up the requests that Codex saved in the thread's own session file under `CODEX_HOME`. This includes the requests that compact the context, which the total in the Codex JSON event stream leaves out. Specular uses that total when the session file does not cover it, for example with an older Codex version. Input includes cache reads and output includes reasoning. The total counts each token once. Resuming the same thread adds only the increase since its previous snapshot. Specular does not add child threads separately.

For an estimated OpenAI API cost, set `--model` or `CODEX_MODEL` to an exact model ID. Estimates use [Standard text rates](https://developers.openai.com/api/docs/pricing) for comparison, regardless of your subscription. The estimate excludes tools, speed surcharges and discounts. The usage JSON records the price table date and digest.

The summary shows `N/A` when tokens are known but the cost cannot be estimated. This includes implicit models, named Codex profiles, missing rates and cache writes with unknown retention. For models with context tiers, the threshold applies per request. A request above that threshold has no estimate. Without saved requests, a thread total above it cannot identify the individual rates. A change of price table during a resume also leaves the aggregate cost unavailable.

Specular cannot read the Codex quota, so it waits one hour after a rate limit.

### Pricing updates

Specular ships a price table. When estimating cost it checks for updates at most once per 24 hours, with no background process. The only request fetches a fixed [pricing.json](https://raw.githubusercontent.com/specular-org/Specular/codex-pricing/pricing.json) from GitHub. It sends no project, session or model data. The cache lives in `pricing/` in Specular's [data directory](../Usage.md#tool-and-data-directories): `~/.specular/pricing/` for the installed CLI, or `pricing/` in the checkout. If the download or validation fails, the last usable snapshot stays in effect.

Set `SPECULAR_PRICING_AUTO_UPDATE=off` to use only cached or bundled data. This setting does not affect provider access.
