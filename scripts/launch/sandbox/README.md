# Specular v0 sandbox

A thin guardrail that wraps each agent run so a fully-automatic agent can work on
a user's own machine without damaging their environment. It is a **guardrail, not
a hard boundary**: it protects against mistakes and prompt injection, not a
deliberately adversarial model (that needs a VM).

Engine: [`@anthropic-ai/sandbox-runtime`](https://www.npmjs.com/package/@anthropic-ai/sandbox-runtime)
(srt) — Linux = bubblewrap, macOS = Seatbelt. We drive it through its **library
API** (`backend.mjs`), not the `srt` CLI, because the default "network fully open"
posture cannot be expressed in srt's settings-file schema.

## Files

- `backend.mjs` — the shim. Reads `sandbox.json`, translates it to an srt runtime
  config, runs the command inside the sandbox.
- `sandbox.default.json` — the default config, copied to `~/.specular/sandbox.json`
  on first run.

## Requirements

- Node ≥ 20, and `srt` installed: `npm i -g @anthropic-ai/sandbox-runtime`
- Linux also needs `bubblewrap`, `socat`, `ripgrep`, and an unprivileged user
  namespace (Ubuntu 24.04+: `kernel.apparmor_restrict_unprivileged_userns=0`).

## Usage

```bash
backend.mjs --workspace DIR [--config PATH] [--write PATH]... [--allow-pty] -- CMD [ARGS...]
```

`--workspace` is the writable run directory (`${WORKSPACE}` in the config).
`--write` adds a writable path for one run; an agent adapter uses it for the
agent's own state (Cursor CLI: this workspace's chats and project data;
Antigravity CLI: `~/.gemini/antigravity-cli`; GitHub Copilot CLI: the session it
runs and its session database; Codex: `sessions/`, `thread-writer-locks/` and
`installation_id` in `CODEX_HOME`, and its SQLite state, which the adapter keeps
in `CODEX_HOME/specular-sandbox-state` while sandboxed; OpenCode: its data, state
and cache directories). The adapter runs OpenCode 2 with `--standalone`, so a
running OpenCode background service cannot take the run outside the sandbox, and
stops before launch if `OPENCODE_DB` is outside the data directory. OpenCode's
configuration directories stay read-only, and OpenCode 1 exits if it cannot add a
`.gitignore` to one, so for it the adapter first writes that file where it is missing.
Pi: `<agent directory>-specular-sandbox-<hash>`, which the adapter gives Pi as its
agent directory, and `specular-sandbox/shared` in the user's agent directory
(`~/.pi/agent` or `PI_CODING_AGENT_DIR`). Pi locks its credentials before reading
them, so it cannot run with its own agent directory read-only. The adapter links the
configuration into the first, so Pi reads it but cannot change it, and hard-links
`auth.json`, `models-store.json` and `mcp-auth.json` in `shared`, so a login or token
refresh reaches the user's files and parallel sandboxed runs lock the same files.
`--allow-pty` lets one run open pseudo-terminals on macOS (srt's `allowPty`);
Antigravity CLI runs its shell commands in one. It also allows the other `/dev/ttys*` devices, so only an
adapter that needs it passes it.
Config is resolved in order: `--config PATH` → `<cwd>/.specular/sandbox.json` →
`~/.specular/sandbox.json` (written from the default on first run).

## Config (`sandbox.json`)

**Default posture: only writes are restricted; reads and network are fully open.**
Tighten by editing this one file — no code changes.

```jsonc
{
  "enabled": true,                 // false = run WITHOUT sandbox (legacy behaviour)
  "write": {                       // the ONLY dimension restricted by default
    "allow": ["${WORKSPACE}", "${TMPDIR}"],  // placeholders expanded by Specular
    "deny":  []                    // carve-outs inside allowed paths (deny wins)
  },
  "read": {                        // open by default
    "deny":  [],                   // to protect credentials: ["~/.ssh","~/.aws","~/.config/gcloud","~/.netrc"]
    "allow": []                    // re-allow inside a denied region (allow wins)
  },
  "network": {                     // open by default
    "mode":  "open",               // "open" = no proxy, fully open; "allowlist" = deny-by-default, only `allow`
    "allow": [],                   // allowlist mode: ["*.github.com","pypi.org","registry.npmjs.org", …]
    "deny":  []                    // allowlist mode only (see constraint below)
  }
}
```

### Constraints (don't get surprised)

- **`open` vs `allowlist` is either/or — there is no "open but block a few".** In
  `open` mode srt runs no proxy, so there is no interception point; `network.deny`
  only takes effect in `allowlist` mode.
- **macOS: `gh`, Antigravity CLI and GitHub Copilot CLI verify TLS through `trustd`.** In
  `open` mode the backend allows it (srt's `enableWeakerNetworkIsolation`; with an
  open network there is no isolation to weaken). In `allowlist` mode it stays
  blocked, because srt notes it can carry data out, so on macOS these programs
  fail with `OSStatus -26276` there.
- **Linux paths are literal — no globs.** Use directories (e.g. `~/.ssh`), not
  `~/.ssh/id_*`. `~` expands to the home directory.
- srt always blocks writes to a built-in set (`.bashrc`, `.gitconfig`,
  `.git/hooks/`, `.claude/commands/`, `.mcp.json`, …) — free defense, but it only
  guards **writes**, not credential **reads**; protect reads via `read.deny`.

### Consequence of the default

With reads and network open by default, the only default protection is on writes.
A prompt-injected agent could read credentials or exfiltrate over the open
network. To defend against that, set `read.deny` (credentials) and switch
`network.mode` to `allowlist`.

### Running the full pipeline (write paths)

The default write allow-list is the run workspace + `${TMPDIR}` + `/tmp`. That
covers **spec-only** phases (code analysis, spec generation, model checking over
the specs in the workspace). The **full pipeline** — harness generation and trace
validation — also writes *outside* the workspace: the artifact source tree it
instruments and patches, and per-language build caches (`target/`, `~/.cargo`,
`~/.cache`, …). Those are denied by default, so a full run in the default sandbox
will fail until you grant them.

Grant them without hand-editing the config by exporting
`SPECULAR_SANDBOX_EXTRA_WRITE` (a `:`-separated path list the launcher can set per
run):

```bash
export SPECULAR_SANDBOX_EXTRA_WRITE="/path/to/artifact:$HOME/.cargo:$HOME/.cache"
```

or add the same paths to `write.allow` in `sandbox.json`.

**Claude Code sessions:** under the sandbox, Claude Code keeps its sessions in
`$CLAUDE_CONFIG_DIR/projects/specular-sandbox-<target>-specular-output-<hash>`
(named with `CLAUDE_CODE_PROJECT_DIR_NAME`, one per work dir), the only part of
`~/.claude` it may write. Resumed turns and the turn counts in `.usage.json` use
it. Claude still reads the auto memory it uses without the sandbox; that memory
and the launch directory's own sessions stay read-only. This needs Claude Code
2.1.234 or later; with an older version the adapter warns that resumed turns
will fail.
