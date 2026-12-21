# Antigravity CLI

Antigravity CLI (`--agent=agy`) does not report cost.

## Setup

Install [Antigravity CLI](https://antigravity.google/docs/getting-started/) so that `agy` is on your `PATH`, then log in once in an interactive `agy` session.

Global setup uses `~/.gemini/config/skills`, which the Antigravity app also reads.
Local setup uses `.agents/skills` in the [selected project](README.md).
Both options use `agy mcp add` to register servers in `~/.gemini/config/mcp_config.json`.
Setup increases the tool timeout from 3 to 30 minutes.

## Models and accounts

Specular's Antigravity CLI adapter also reads `AGY_MODEL`, `AGY_EFFORT`, and `AGY_PROJECT`; `agy models` lists the model names.

Pass `--agy-project=PROJECT_NAME_OR_ID` or set `AGY_PROJECT=PROJECT_NAME_OR_ID` to create conversations in an existing Antigravity project instead of `default-cli-project`.

## Resource monitoring

Antigravity CLI reports no cost, so the summary leaves the cost of its work empty. Specular reads the quota with `agy -p /usage`, for the model the run uses.
