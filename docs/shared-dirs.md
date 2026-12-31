# Shared Directories

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

## Overview

Tasks can mount host directories for the workspace, project files, and shared agent configuration.

## Per-Task Workspace

- Host path: `<sandbox_live_dir>/tasks/<project_name>/<task_id>/workspace-dangerous` (default `~/.local/share/terok/sandbox-live/tasks/...`)
- Mounted as: `<host_dir>:/workspace:Z`
- Created automatically when the task runs (permissions `700`).
- The project repository is cloned or synced here by `init-ssh-and-repo.sh`.

> **Security warning:** The container has full write access to this directory and
> could have rewritten git hooks, checked in malicious scripts, or otherwise
> poisoned the repository. **Do not execute code or run `git` commands in this
> directory from the host.** The safer way to interact with agent work is through
> the **git gate** — a host-controlled bare repo where agents push their
> changes for human review before promotion to upstream.

## Project share

The CLI and TUI new-project wizards enable **Share a writable folder across
this project's tasks** by default. Accepting writes `shared_dir: true` at
the top level of `project.yml`. Declining leaves it out. Existing projects
are unchanged: an absent key or `false` disables the share.

With `true`, the share is `_shared/` under the project's tasks root.
You can also set `shared_dir` to an absolute host directory. Project
initialization creates the directory if needed, so you can put files
there before starting the first task. Run `terok project list` to see the
host path as `shared=…`. If you skip initialization, task launch still
creates a missing directory. Sealed projects neither create nor mount the share.

When mounted, the share is available as `$TEROK_SHARED_DIR` (`/shared`).
The bundled instructions ask agents to save standalone deliverables under
`$TEROK_SHARED_DIR/$TASK_ID/` and report verified paths. For example,
`/shared/v9krt/report.pdf` is available on the host as
`<tasks_root>/_shared/v9krt/report.pdf` with the wizard default.

**Task subdirectories keep files organized, not private.** Other tasks
in the project can read, change, or delete them. Keep secrets out of the
share and treat files there as untrusted.

## Shared Agent Configuration Directories

These directories are bind-mounted into every task container so that agents and
tools find their config on startup.  They are created automatically
on first task launch.  `credentials.scope` in `project.yml` selects which
directories the project's tasks mount and which logins they use:

| `credentials.scope` | Agent directories | Vault logins | Exposed OAuth logins |
|---|---|---|---|
| `shared` (default) | host-wide, `<sandbox_live_dir>/mounts` (override via `TEROK_SANDBOX_LIVE_DIR`) | host-wide | host-wide |
| `project` | private, `<project dir>/mounts` | private | private |
| `shared-login` | private, `<project dir>/mounts` | host-wide | private |

A task can write to these directories, and the agents of later tasks read
settings, skills and history from them.  With directories of its own, a project
keeps that among its own tasks.  With `shared`, it reaches the agents of every
other `shared` project.  A sealed task gets a copy of the directories, so what
it writes reaches no other task.

To separate folders without changing vault logins, switch from `shared` to
`shared-login` in the [login matrix](usage.md#agent-folders-and-logins)
or in `project.yml`. A container keeps the
directories that it was created with: recreate the CLI and Toad tasks
(`terok task restart <project> <task> --recreate`), and start new headless ones.
The new directories start without the history, settings and skills of the
host-wide ones.  Copy what the project needs: `terok agents dir claude --project
<name>` prints where it goes, `terok agents dir claude` where the host-wide one
is. Vault logins still work. For a separate vault login too, choose `project`
and authenticate with `terok auth <provider> --project <name>`.

An exposed login (`agent.<name>.expose_oauth_token`, for Claude and Codex) is a
file in the agent directories, not in the vault.  The agent reads and renews it
there, and the firewall allows the provider's hosts for it.  The agent starts
in a task whose directories hold no login yet, and asks for one itself.

- With `shared`, all tasks use the one host-wide directory and the one login in it.
- A project with its own directories needs its own exposed OAuth login:
  `terok auth <name> --project <project>`. It can still use a vaulted API key
  instead. With `project`, a launch stops if there are no logins at all.

`terok vault clean` leaves intentionally exposed logins in place. To clean
accidental leaks in private folders, use
`terok vault clean --mounts "$(terok agents dir --project myproj)"`.

> **Trust boundary:** Mount directories are intentionally separated from the
> vault credential store (`~/.local/share/terok/vault/`) since containers have
> read-write access to mounts and could potentially poison them.

| Host Dir | Container Mount | Purpose |
|----------|----------------|---------|
| `_codex-config` | `/home/dev/.codex` | Codex credentials |
| `_claude-config` | `/home/dev/.claude` | Claude Code credentials (`CLAUDE_CONFIG_DIR` is set) |
| `_vibe-config` | `/home/dev/.vibe` | Mistral Vibe credentials |
| `_blablador-config` | `/home/dev/.blablador` | Blablador credentials (OpenCode 2 provider config is task-local) |
| `_opencode-config.g1` | `/home/dev/.config/opencode` | OpenCode 2 config (use `terok config import-opencode`) |
| `_opencode-data.g1` | `/home/dev/.local/share/opencode` | OpenCode 2 data, including history (shared by Blablador and plain OpenCode) |
| `_opencode-state.g1` | `/home/dev/.local/state` | OpenCode 2 state (shared by both) |
| `_gh-config` | `/home/dev/.config/gh` | GitHub CLI config |
| `_glab-config` | `/home/dev/.config/glab-cli` | GitLab CLI config |
| `_pi-config` | `/home/dev/.pi` | Pi credentials |
| `_toad-config` | `/home/dev/.config/toad` | Toad config |
| `_coderabbit-config` | `/home/dev/.coderabbit` | CodeRabbit credentials |
| `_sonar-config` | `/home/dev/.sonar` | Sonar credentials |
| `_kisski-config` | `/home/dev/.kisski` | KISSKI (OpenCode provider) config |
| `_openrouter-config` | `/home/dev/.openrouter` | OpenRouter (OpenCode provider) config |

The table follows terok-executor's agent roster — new roster entries get a
`_<name>-config` mount automatically.  All shared dirs use `:z` (shared
SELinux label); the workspace uses `:Z` (private label).

> **Note:** SSH keys are **not** mounted into containers.  The vault's
> SSH signer answers signing requests over the per-container socket (TCP
> in `services.mode: tcp`) — private keys never enter the container.
> See `terok project ssh-init` for key generation.

### Storage generations

An image records the shared mount layout for each installed agent. The
generation identifies a set of directories, not an agent version. Generation
zero uses the original host names, including for images without a storage
label. Later generations append `.gN` under the global or project-private
mounts directory. Paths inside the container stay the same.

OpenCode is the first agent to use this layout. A refreshed image uses the
`.g1` directories above. Older images still use `_opencode-config`,
`_opencode-data` and `_opencode-state`. Terok does not copy or delete files
between generations. Keep older directories until no task or image needs
them and you have backed up any data you want to retain.

## SSH Key Management

SSH keys are generated and stored on the **host only** — they are served to
containers via the vault's SSH signer (Unix socket or TCP per
`services.mode`, phantom-token authenticated).  Public HTTPS repos don't
need SSH setup at all.

### Setup

```bash
terok project ssh-init <project_name> [--key-type ed25519|rsa] [--comment STRING] [--force]
```

Mints a keypair directly into the vault credential database; no on-disk
key files are created.  The public key is printed for registration as a
deploy key on the Git host.

## Vault

The vault holds real API keys and OAuth tokens on the host
and injects **phantom tokens** into containers.  When a container makes
an API call, the proxy intercepts the phantom token and swaps it for the
real credential — the actual secret never enters any container.

### Per-task tokens

| Auth method | Token scope | Notes |
|-------------|------------|-------|
| API key (all providers) | Per-task | Each task gets a unique phantom token.  Tokens are not auto-revoked at task end — use `terok task revoke-credentials`. |
| OAuth (Claude, Codex, etc.) | Per-task | Same per-task lifecycle as API keys.  Claude and Codex read the token from their login file: each task mounts its own read-only copy. |
| Exposed OAuth (Claude, Codex) | None | The task holds the real login; the vault takes no part.  See [above](#shared-agent-configuration-directories). |

Claude Code determines the subscription plan display ("Claude Max",
"Claude Pro", etc.) by reading `~/.claude/.credentials.json`.  If the token
comes from the `CLAUDE_CODE_OAUTH_TOKEN` environment variable instead, it always
shows "Claude API" regardless of subscription metadata.  So the phantom token
goes into the file.

The file in the agent directory itself holds a fixed marker in place of the
token.  A task created by an earlier release mounts a copy with this marker.  The
vault takes it on a Unix socket (`services.mode: socket`, the default), not over
TCP: recreate such a task there.

## Git Identity

terok configures git author/committer identities to distinguish AI-generated commits. The mapping is controlled by `git.authorship` in `project.yml` or global `config.yml`:

| Mode | Author | Committer |
|------|--------|-----------|
| `agent-human` (default) | AI agent | Human |
| `human-agent` | Human | AI agent |
| `human` | Human | Human |
| `agent` | AI agent | AI agent |

Each agent wrapper supplies its own AI identity (e.g. `Claude <noreply@anthropic.com>`, `Codex <noreply@openai.com>`, `Mistral Vibe <vibe@mistral.ai>`), allowing multiple agents to coexist in the same container.

Human credentials are resolved in order:
1. Per-project `git.human_name` / `git.human_email` in `project.yml`
2. Global `git.human_name` / `git.human_email` in `config.yml`
3. `git config --global user.name` / `user.email`
4. `Nobody <nobody@localhost>`

Agent email addresses are GitHub-recognized and display with avatars in commit history.

## Quick Reference

```text
/workspace                    ← <sandbox_live_dir>/tasks/<project>/<task>/workspace-dangerous:Z
/home/dev/.codex              ← <mounts_dir>/_codex-config:z
/home/dev/.claude             ← <mounts_dir>/_claude-config:z
/home/dev/.vibe               ← <mounts_dir>/_vibe-config:z
/home/dev/.blablador          ← <mounts_dir>/_blablador-config:z
/home/dev/.config/opencode    ← <mounts_dir>/_opencode-config.g1:z
/home/dev/.local/share/opencode ← <mounts_dir>/_opencode-data.g1:z
/home/dev/.local/state        ← <mounts_dir>/_opencode-state.g1:z
(… one <mounts_dir>/_<name>-config mount per further roster entry)
```

Run `terok config paths` to see resolved paths on your system.
