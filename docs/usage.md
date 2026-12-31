# terok User Guide

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

Complete guide to installing, configuring, and using terok.

> [!WARNING]
> Terok is in **alpha** development phase. It is under active development and until version
> 1.0.0 is released, APIs, internals, and security boundaries may change
> without deprecation notice. Not recommended for production deployment.

## Table of Contents

- [Installation](#installation)
- [Runtime Locations](#runtime-locations)
- [Global Configuration](#global-configuration)
- [From Zero to First Run](#from-zero-to-first-run)
- [Authentication](#authentication)
- [Headless Agent Runs (Unattended)](#headless-agent-runs-unattended)
- [Task Lifecycle Hooks](#task-lifecycle-hooks)
- [Image Management](#image-management)
- [Project Management](#project-management)
- [GPU Passthrough](#gpu-passthrough)
- [Tips](#tips)
- [FAQ](#faq)

---

## Installation

### Recommended: pipx

```bash
pipx install terok
```

### Alternative: pip

```bash
pip install terok
```

After install, the `terok` command is on `$PATH`.  Run it with no arguments
on a TTY to launch the TUI; pass a subcommand to drive the CLI.

### Reapplying setup after a downgrade

Normal setup and the TUI refuse to replace setup recorded by a newer package.
This can also happen after squashing a development branch, which lowers its
Git-derived version. To deliberately reinstall host setup with the current code:

```bash
terok setup --allow-downgrade
```

The command warns about affected packages and reruns the normal installers.
It does not guarantee that older code can read newer application state. The
override applies only to this setup invocation; task startup and final setup
verification still require current, successful setup. No receipt deletion is
needed. The TUI does not offer this override.

Setup does not reinstall the firewall while it is opted out with
`shield.disable_firewall_no_protection`, so the override cannot replace a newer
firewall installation: setup still ends with a downgrade refusal. Remove the
opt-out for the override run, or upgrade back.

The flag also works with component installation, such as
`terok setup selinux --with-wayland --allow-downgrade`. That only installs the
requested policy; run full setup to refresh package receipts. `--show` remains
read-only, even when the override is supplied.

### Global Flags

| Flag | Description |
|------|-------------|
| `--no-emoji` | Replace emojis with text labels (e.g. `[gate]` instead of emoji) |
| `--experimental` | Enable experimental features (e.g. web tasks, krun runtime, Wayland desktop access) |

### Subsystem Surfaces

terok exposes two surfaces over the sibling subsystems (`terok-executor`, `terok-sandbox`):

| Surface | Identity | Config | When to use |
|---------|----------|--------|-------------|
| `terok <X>` (incl. `terok executor *`, `terok sandbox *`, `terok vault`, `terok ssh`, `terok gate`) | `(project, task)` for terok-native verbs; container id or `project/task` for forwarded per-container verbs | terok's resolved cfg | Anything tied to your terok install |
| Standalone `terok-executor` / `terok-sandbox` | container id | sibling defaults / `TEROK_CONFIG_FILE` override | Raw, no-terok-context operations (testing, scripting, custom orchestration) |

Every `terok <X>` invocation uses terok's configured state — same sandbox install, same vault, same auth, same image cache.  For raw operation, install the sibling separately:

```bash
pipx install terok-executor       # standalone executor
terok-executor show-config         # raw cfg (no terok context)
TEROK_CONFIG_FILE=/path/to/cfg.yml terok-executor run claude .  # explicit override
```

#### Identity forms on per-container verbs

`terok executor stop` (and future `exec` / `logs` / `state` / `login`) accept either form:

```bash
terok executor stop <container-id>        # raw form
terok executor stop <project>/<task>      # slash form — resolved via terok's task store
```

Same dual-form precedent as `git push origin master` vs `origin/master`.  `terok task <verb> p t` and `terok task <verb> p/t` are accepted interchangeably for the same reason.

#### Diffing the effective config

To verify that `terok executor *` operates on terok's configured state:

```bash
terok executor show-config              # cfg terok would pass down
terok-executor show-config              # cfg standalone executor would read
diff <(terok executor show-config) <(terok-executor show-config)
```

For fields with a representation in the shared `config.yml` schema that sandbox/executor own, the two outputs match.  Runtime-only ambient context (added by orchestrators) may differ.

### Shell Completion

Tab completion is powered by [argcomplete](https://github.com/kislyuk/argcomplete).

**Recommended: auto-install to your shell's completion directory**

```bash
# Auto-detect shell from $SHELL and install
terok completions install

# Or specify the shell explicitly
terok completions install --shell bash
```

Install locations (auto-loaded, no RC file edits needed):

| Shell | Path |
|-------|------|
| bash  | `~/.local/share/bash-completion/completions/terok` |
| zsh   | `~/.local/share/zsh/site-functions/_terok` |
| fish  | `~/.config/fish/completions/terok.fish` |

**Alternative: print raw completion script**

```bash
terok completions bash   # Print bash completion script to stdout
terok completions zsh    # Print zsh completion script to stdout
terok completions fish   # Print fish completion script to stdout
```

Run `terok config paths` to check whether completions are detected as installed.

---

## Runtime Locations

### Config/Projects

| Install Type | Path |
|--------------|------|
| Root | `/etc/terok/projects` |
| User | `~/.config/terok/projects` |
| Override | `TEROK_CONFIG_DIR=/path/to/config` |

When terok writes a config file (`config.yml`, `project.yml`, an
`instructions.md`, a Docker snippet), it changes an existing file in
place: a symlink stays a symlink, and the file keeps its mode and owner.
A file that terok creates gets mode `0600`, and a directory that terok
creates for it gets `0700`.

### State (writable: tasks, build, gate)

| Install Type | Path |
|--------------|------|
| Root | `/var/lib/terok` |
| User | `${XDG_DATA_HOME:-~/.local/share}/terok` |
| Override (whole tree) | `TEROK_ROOT=/path/to/root` or `paths.root` in config.yml |
| Override (terok core state only) | `TEROK_STATE_DIR=/path/to/state` |

### Build/run output logs

Image builds and task launches stream their output to your terminal *and*
persist it durably, so the diagnostic signal survives the terminal. The live
output is byte-for-byte unchanged (colours and progress bars intact — the
capture fronts the operation with a pseudo-terminal); the durable copy goes
to one of two backends, chosen automatically:

| Host | Backend | Retrieve | Retention |
|------|---------|----------|-----------|
| **systemd present** | journald | `journalctl -t terok TEROK_KIND=run` (add `TEROK_TASK=<id>` / `TEROK_PROJECT=<name>` to filter) | managed by journald |
| **no systemd** | timestamped files under `…/terok/core/projects/<project>/logs/` (`build-*.log`, `run-<task>-*.log`) | unlimited (never auto-pruned) |

Each operation prints a `↳ output …` pointer to stderr on completion so the
location is discoverable. The file backend is deliberately unbounded; to cap
growth on a non-systemd host, point logrotate at the glob — see
[`examples/logrotate/terok.conf`](https://github.com/terok-ai/terok/blob/master/examples/logrotate/terok.conf).
On systemd hosts nothing extra is needed — journald owns retention.

---

## Global Configuration

Global config is merged from up to three layers (later layers override
earlier ones, key by key):

1. `/etc/terok/config.yml` (system default)
2. `sys.prefix/etc/terok/config.yml` (pip/venv installs)
3. `${XDG_CONFIG_HOME:-~/.config}/terok/config.yml` (user override)

For root, `/etc/terok/config.yml` is the user file, and it stays the top
layer.

Setting `TEROK_CONFIG_FILE=/path/to/config.yml` disables layering and
uses only that file.  `terok config paths` prints the merge order.

In the TUI, the command palette entry **Edit global config** edits the
user file — see [Editing Configuration in the TUI](#editing-configuration-in-the-tui).

### Example Config

Copy from `examples/terok-config.yml`:
```bash
mkdir -p ~/.config/terok
cp examples/terok-config.yml ~/.config/terok/config.yml
```

### Minimum Settings

Every project needs these fields in its `project.yml`:

```yaml
project:
  name: myproj
  security_class: gatekeeping   # default — or "online" for direct push

image:
  base_image: docker.io/library/ubuntu:24.04

git:
  upstream_url: https://github.com/yourorg/yourrepo.git   # optional
```

`git.upstream_url` is optional.  A project without one keeps its history
on the local gate only, as long as the gate is enabled (the default) —
useful for local experiments.
See [Gate and upstream combinations](#gate-and-upstream-combinations).

### Nice-to-Have Settings

These can be set in `project.yml` (per-project) or `config.yml` (global default):

```yaml
git:
  human_name: "Your Name"
  human_email: "your@email.com"
  default_branch: main
  authorship: agent-human    # or: human-agent, human, agent
```

### Gate and upstream combinations

The host-side git gate (mirror) and the project's remote `upstream_url`
are independent knobs.  Four combinations:

| `gate.enabled` | `upstream_url` | Behaviour |
|---|---|---|
| `true` (default) | set | Host mirrors upstream; container clones from the mirror.  Default. |
| `true` | absent | Host initialises a remoteless bare gate; the container still gets a remote to push to.  Local-only scratch projects. |
| `false` | set | Host never touches the remote; the container fetches directly from upstream.  Useful when the host has no path to the remote (firewall, corporate proxy) but the container does. |
| `false` | absent | No git plumbing at all; container workspace starts empty. |

When `upstream_url` is absent there is nothing to push beyond the gate.
Both `security_class` values are accepted, but they differ: `gatekeeping`
clones the workspace from the gate, while `online` starts with an empty
workspace.  Use `gatekeeping` for a local-only project.  An upstream can
be added at any time; see
[Adding an upstream later](git-gate-and-security-modes.md#adding-an-upstream-later).

`gatekeeping + gate.enabled: false` is rejected at load time —
gatekeeping *is* the gate-enforced mode, so disabling the gate in that
mode is incoherent.

### Gate sync semantics

`terok project gate-sync <project>` (and the TUI's `g` action, and the
auto-sync poller) updates the gate from upstream, but only ever applies
*safe* branch changes on its own: creating branches that appeared
upstream and fast-forwarding existing ones.  Everything destructive — a
branch deleted upstream (the usual squash-merge cleanup), a force-pushed
upstream rewrite, or a branch on which the gate and upstream diverged —
is reported as a **pending change** and applied only after you confirm
it (interactive prompt in the CLI, modal in the TUI, `--destructive` for
scripts).  Agent branches that exist only on the gate are never proposed
for a change, and neither is a branch the gate holds ahead of upstream:
agent work you have not published yet proposes nothing as long as its
tip holds upstream's tip.  The one exception is the first sync of a gate
made before sync tracking existed: it cannot tell an agent branch from
one deleted upstream, so it proposes deleting each branch upstream lacks
(*not on upstream; pre-dates sync tracking*), once.  `--destructive`
would apply those deletions too, so run that sync interactively.

Each pending change is labelled honestly: *no gate-local commits* means
the gate copy is exactly what upstream last advertised (nothing can be
lost), while *would discard N gate-local commit(s)* means agent work
sits on that branch — confirm those only when you know the work is
merged or obsolete.  The reason says why the change is proposed:
*deleted upstream*, *upstream rewrote history* (upstream no longer holds
the tip the gate last synced), or *gate and upstream diverged* (the gate
tip no longer holds upstream's tip: both sides gained commits, or the
gate branch was force-pushed).  When both sides gained commits,
publishing the agent work upstream as a merge resolves it without a
confirmation: the next sync fast-forwards the branch.

Backups are saved from both sides of the gate: with every confirmed sync
change, in the same atomic step (a change whose backup fails is not
applied), and — via the gate's `post-receive` hook — whenever an agent
force-pushes or deletes a branch through the gate.  Either way the
old tip lands under `refs/terok/backup/<branch>/…`.  Two exceptions:
with `gate.backups.enabled: false`, confirmed sync changes take no
backup (the hook still backs up agent pushes); and the hook runs after
git accepted the push, so a backup it cannot write only warns, naming
the old tip.  The gate's reflog is the last resort in both cases, but
only for a branch that still exists: git deletes a branch's reflog
together with the branch, so the reflog cannot bring back a deleted
branch that has no backup.  Inspect and recover with:

```bash
terok project gate-backups myproj                 # list saved tips
terok project gate-backups myproj --restore <ref> # move a branch back to a backup
terok project gate-backups myproj --delete <ref>  # drop one backup early
terok project gate-backups myproj --prune         # expire old backups now
```

A `--restore` is itself reversible: the tip it replaces is backed up in
the same atomic step that moves the branch (a restore whose backup fails
does not happen), and the move is compare-and-swap guarded, so a restore
that races an agent push fails loudly instead of clobbering the newer
tip.  Syncs, confirmed changes, restores and backup clean-ups of one
gate run one at a time.  The same list/restore/delete actions are
available in the TUI from the project screen (`B`).

Backups expire automatically after 30 days (checked during sync), behind
which the gate's always-on reflog (`gc.reflogExpire`, 90 days) is the
unnamed last resort for the branches that still exist.  Configure per
project:

```yaml
gate:
  backups:
    enabled: true        # false: no backups for confirmed sync changes
    retention_days: 30   # 0: keep forever
```

A possible convention for teams that want one branch to always track
upstream: treat the project's default branch as upstream-owned — agents
branch off it but never commit to it directly, so its fast-forwards
always apply cleanly and it never goes pending.  terok does not enforce
this; it falls out of the safe-sync rules naturally.

```yaml
# Host blocks outbound SSH to github, but the container's network
# allowlist reaches github via its own rules.
project:
  name: cp2k
  security_class: online
git:
  upstream_url: git@github.com:user/cp2k.git
gate:
  enabled: false
```

<!-- markdownlint-disable MD046 -->
!!! info "Auto-deduction from host git config"

    If `human_name` and `human_email` are not set, terok deduces them from
    the host's `git config user.name` and `git config user.email`.
<!-- markdownlint-enable MD046 -->

---

## From Zero to First Run

The quickest way to manage projects is through the TUI — run `terok` after
install.  The steps below show the equivalent CLI workflow.

### Prerequisites

- Podman installed and working
- OpenSSH client tools (ssh, ssh-keygen) for private Git over SSH
- tmux (optional, for the TUI under tmux and persistent container sessions)

### Step 1: Create Project Directory

```bash
mkdir -p ~/.config/terok/projects/myproj
```

### Step 2: Create project.yml

```yaml
# ~/.config/terok/projects/myproj/project.yml
project:
  name: myproj
  security_class: gatekeeping   # default — or "online" for direct push

image:
  base_image: docker.io/library/ubuntu:24.04
  user_snippet_file: user.dockerinclude  # optional

git:
  upstream_url: git@github.com:yourorg/yourrepo.git  # optional; omit for local-only
  default_branch: main
  # authorship: human-agent  # optional: author = human, committer = agent
```

See [Gate and upstream combinations](#gate-and-upstream-combinations)
for the four cells of the (`gate.enabled`, `upstream_url`) matrix —
scratch projects, firewalled hosts, and the defaults for each.

### Step 3: (Optional) Image Snippet

Create `~/.config/terok/projects/myproj/user.dockerinclude`:
```dockerfile
RUN apt-get update && apt-get install -y ripgrep jq && rm -rf /var/lib/apt/lists/*
```

This text is pasted near the end of your project image (L2) Dockerfile.
A Docker snippet is set per project only: `config.yml` refuses
`image.user_snippet_file` and `image.user_snippet_inline`.
In the TUI, **Shift+S** on the project details screen edits the snippet —
see [Editing Configuration in the TUI](#editing-configuration-in-the-tui).

### Step 4: Generate Dockerfiles

```bash
terok project generate myproj
```

### Step 5: Build Images

```bash
# Build only L2 project images (fast, reuses existing L0/L1 layers)
terok project build myproj

# Refresh just the agent-install layers (cache bust from the AGENT_CACHE_BUST point)
terok project build myproj --refresh-agents

# Rebuild from L0 (no cache) (includes base image pull and system packages)
terok project build myproj --full-rebuild

# Pick which agents get baked into L1 for this build (one-shot override)
terok project build myproj --agents claude,codex
terok project build myproj --agents all

# Optional: build a dev image from L0 as well
terok project build myproj --dev
```

Build modes:
- **Default** (`build`): Only rebuilds L2 project images, reuses existing L0/L1. Use for project config changes.
- **`--refresh-agents`**: Rebuilds L1+L2 and cache-busts the per-agent install layers, leaving the system-package layer intact. Use when an agent CLI has a new release.
- **`--full-rebuild`**: Rebuilds L0+L1+L2 with `--no-cache --pull=always`. Use when the base image or system packages need updating.
- **`--agents <list>|all`**: One-shot override of the agent selection for this build. Does not modify `project.yml`.

### OpenCode 2 and versioned shared mounts

If you [select which agents to install](#choosing-which-agents-to-bake-in),
include `opencode` or a provider that pulls it in. Then run
`terok project build myproj --refresh-agents` to install OpenCode 2.
Blablador and other OpenCode providers switch with it. The build reports
which agents use [versioned shared mounts](shared-dirs.md#storage-generations)
without asking for confirmation.

New images use separate `.g1` directories for OpenCode settings, history and
state. This is a layout choice, not a change to the required config syntax.
To reuse your settings, [import your existing opencode.json](#opencode-config-import).
Terok does not move or copy old data. Vault credentials stay in place.

Running tasks and ordinary restarts of retained containers keep their mounts.
**Recreating** a task uses the project's current image and its mount layout.

Start OpenCode once before launching several clients against a completely
empty store. If two clients race to create the database, retry the failed
launch after the other client has started.

### Choosing which agents to bake in

The L1 (agent) image can be built with a subset of the roster instead of "everything". The selection flows from (narrowest wins):

1. **Per-build CLI override** — `terok project build --agents claude,codex` (above).
2. **Per-project default** — `project.yml`:
   ```yaml
   image:
     agents: "claude,codex,gh"   # or "all"
   ```
3. **Global default** — `~/.config/terok/config.yml`:
   ```yaml
   image:
     agents: "all"   # default for every project that doesn't set its own
   ```

Different selections produce different L1 image tags (`terok-l1-cli:<base>-claude-codex`, `...-gh-glab`, ...) so multiple selections can coexist in the local image store. The OCI label `ai.terok.agents` on each L1 image records the exact selection for introspection; inside the container the same list is in `/etc/terok/installed.env` and the `hilfe` banner filters its output to match.

Transitive dependencies are expanded automatically — picking `blablador` or `kisski` also pulls in `opencode`.

### Custom LLM endpoint providers

An LLM endpoint provider defines a runtime connection. An LLM endpoint provider
does not install an agent in the image. Store each provider file at
`~/.config/terok/providers/<name>.yaml`. If you set `$XDG_CONFIG_HOME`, Terok
uses `$XDG_CONFIG_HOME/terok/providers/<name>.yaml` instead. Terok uses `<name>`
as the provider name. Use only lowercase ASCII letters and digits for `<name>`.

The `example.yaml` file defines the `example` provider:

```yaml
label: Example AI
upstream: https://api.example.com

auth:
  api_key: {}

serves:
  openai-chat: /v1

default_model: example-chat
models:
  example-chat:
    name: Example Chat
    limit:
      context: 120000
```

The empty `api_key` mapping uses the `Authorization: Bearer <key>` format. Set
`header` and `prefix` when the provider requires a different format. If you set
`header` but omit `prefix`, Terok uses no prefix for compatibility with legacy
files.

Omit `models` to let OpenCode and Pi request `/models`. OpenCode and Pi use only
the entries in a nonempty `models` map. When `models` is nonempty, OpenCode and
Pi do not request `/models`. Use a nonempty `models` map when the provider does
not implement `/models`.

The `limit.context` and `limit.output` fields accept positive token counts. Pi
uses each specified limit. Pi applies a default value to each omitted limit.
OpenCode uses limits only when you specify both fields. The OpenCode schema
requires both fields.

Authenticate the provider on the host. Then start a new task. In the task,
select the provider with OpenCode or Pi:

```bash
terok auth example
terok task run myproj

# In the task container:
opencode --provider example
pi --provider example
```

After `terok auth` succeeds, Terok regenerates the vault routes. Terok also
checks the routes before each task launch. Do not run `terok vault routes`
manually.

Changes to a provider file without an `install` section do not require an image
rebuild. Install a compatible harness before you use the provider. The following
image configuration selects OpenCode and Pi:

```yaml
image:
  agents: "opencode,pi"
```

Do not add `example` to `image.agents`. Rebuild L1 only when you add a harness
to the image.

When Terok creates a task container, Terok also creates the credential handles.
A running task does not receive a provider that you authenticate later. Start a
new task after you authenticate a provider or change its file. You do not need
to restart the Terok TUI.

Terok also reads legacy files from `~/.config/terok/agent/providers/`. Terok
supports full `opencode:` blocks in legacy files. A file in
`~/.config/terok/providers/` overrides a legacy file with the same name. Run
`terok config paths` to show the primary user provider directory.

### Step 6: Initialize SSH (for private repos)

```bash
terok project ssh-init myproj
```

Mints an ed25519 keypair into the vault credential database (no on-disk
key files in the project directory).  The public key is printed on
success — register it as a deploy key on your Git host.

Repeating `ssh-init` reuses the scope's default key. To add another key, use
`terok ssh add myproj`; `-c NAME` (or `--comment NAME`) sets its comment.
Without a supplied comment, new keys use the next unused `myproj-N` name.
Interactive creation offers that name for editing before generating the key.

```bash
terok ssh list --scope myproj       # Inspect key IDs and the default marker
terok ssh pub myproj                # All assigned public keys, default first
terok ssh pub myproj --key-id 7     # One public key
terok ssh default myproj 7          # Offer this already-linked key first
```

The default belongs to the scope–key link: a shared key can be default in
several projects independently. The first assigned key becomes default;
adding or renaming keys does not change it. Removing the default promotes
the oldest remaining assignment. Comments never determine priority.

Host applications can share vault keys through editable foreign scopes such as
`@computeMCP` and `@computeMCP.freyja`, without creating fake projects:

```bash
terok ssh link '@computeMCP' --key-id 7
```

Foreign scopes with a key appear in the same SSH routing TUI. The `%` prefix
remains reserved for protected sandbox infrastructure. A host service can use
`terok ssh serve` to expose ordinary scoped SSH-agent sockets, with an explicit
fallback scope when the primary has no assignments; removing its last assignment
restores that fallback. Dotted names alone do not imply inheritance.

Before changing the vault passphrase, stop any host signer using that vault.
Terok reports it as a rekey blocker rather than killing a PID that systemd
could restart. Start the consuming service again after the passphrase change.

In the SSH routing TUI, press **p** to show the selected public key for
copying, **n** to mint with an editable name, and **f** to make a linked key
the selected scope's default. The default link is marked with `*`. Press **a**
to add a foreign scope: enter its name, then mint its first key or link a stored
one.

### Step 7: Create and Run a Task

Authenticate each provider the task will use *before* starting the task —
see [Authentication](#authentication) for commands and for why late auth
does not reach already-running containers.

```bash
# Create a new task and attach into its shell (default on a TTY).
# Equivalent to: task run + waiting for ready + terok login — one command.
terok task run myproj

# --no-attach keeps the old behaviour: start the container and print the
# `terok login` instructions instead of exec'ing into it.  Scripts piping
# terok's output get --no-attach automatically (non-TTY = non-interactive).
terok task run myproj --no-attach

# If the project's image hasn't been built yet, task run prompts on a TTY
# ("Build now? [Y/n]") and runs `project build` inline; scripts exit with
# a hint pointing at the command.

# List tasks
terok task list myproj
```

In the TUI, press **c** to start a CLI task. The task starts initializing
with a generated name as the launch dialog opens. The name field has initial
focus, with the live status and optional instructions below it. Press **Enter**
or **Tab** to move to the instructions. Leaving the name field saves the edited
name and shows a rename notification; an empty field restores the previous name.
**Dismiss** and **Login** also save the name and instructions. Dismiss leaves
the container starting in the background.

#### Additional Task Operations

```bash
# Rename a task
terok task rename myproj v9krt fix-auth-bug

# Follow up on a completed/failed headless task with a new prompt
terok task followup myproj v9krt -p "Now add tests for the fix"

# View formatted container logs
terok task logs myproj v9krt              # Latest logs
terok task logs myproj v9krt -f           # Follow live output
terok task logs myproj v9krt --tail 50    # Last 50 lines
terok task logs myproj v9krt --raw        # Raw podman output

# Stop or restart a task
terok task stop myproj v9krt
terok task restart myproj v9krt             # Resume as-is; warns if the image drifted
terok task restart myproj v9krt --recreate  # Recreate to pick up a rebuilt image
terok task restart myproj v9krt --recreate-if-needed  # Opt in to fallback if resume fails

# Stop (or resume) asking about a running task's refused connections —
# they stay refused and logged; the mute lasts until the task next starts
terok task mute myproj v9krt
terok task unmute myproj v9krt

# Delete a task
terok task delete myproj v9krt

# View archived (deleted) tasks and their logs
terok task archive list myproj
terok task archive logs myproj 20260305T143000Z
terok task archive logs myproj 20260305T143000Z --raw
```

Formatted and archived log views escape task-supplied terminal controls while
keeping line breaks and, on an interactive terminal, the agent's own colours
(dropped when the output is redirected). Use `--raw` only to replay the controls
verbatim; it also applies to persisted logs after the container has been removed.

### Step 8: Log into a Running Container

```bash
# Open a shell in a running task container (persistent tmux session)
terok login myproj v9krt

# Any unambiguous prefix works — terok resolves it against the live task list
terok login myproj v9k
terok login myproj v9
```

This opens a tmux session inside the container. The session persists across
disconnects — re-running `terok login` reattaches to the same session.
Interactive shells show `hilfe --kurz` on entry; run `hilfe` inside the
container for the fuller in-container help.

`login` and the other per-task verbs (`task stop`, `task restart`,
`task delete`, `task logs`, `task followup`, `task rename`) all accept an
unambiguous prefix in place of the full task ID.

#### From the TUI

Press `i` on any running task to open a login session. The TUI picks the best
method automatically:

| Environment | What happens |
|---|---|
| Inside tmux | Opens new tmux window (TUI stays visible) |
| Desktop (GNOME/KDE) | Opens new terminal window |
| Plain terminal | Suspends TUI, opens shell, resumes on exit |
| Web (`terok-web` / `textual serve`) | CLI login is disabled — there is no host terminal; an error notification points at toad mode. Run a task in **toad** mode for an in-browser session. |

#### Running the TUI under tmux (recommended)

```bash
terok tui --tmux    # or the shortcut: terok --tmux
```

This wraps the TUI in a managed tmux session with a blue status bar showing
keyboard shortcuts. Login sessions open as additional tmux windows — press
`^b n`/`^b p` to switch between TUI and container shells. Logging into a
container that already has a window open switches to that window instead of
opening a duplicate.

To launch the TUI in tmux by default without passing `--tmux` every time, set
it in your config:

```yaml
tui:
  default_tmux: true
```

`--no-tmux` overrides the config setting for a single launch.

When tmux mode is active, terok **attaches to the shared `terok` session** if
one is already running, so a second `terok tui --tmux` reconnects to your
existing TUI instead of failing on the duplicate session name. Resuming lands
you directly on the window running the TUI (even if you had killed and
relaunched it in a different window), and if none is running anymore — you quit
the TUI while task windows kept the session alive — it revives the TUI back in
its original spot as window 1. Pass `--new-session` to opt out and start a
separate, tmux-named session alongside it.

Inside a terok-managed tmux, a few extra conveniences apply:

- **Quitting the TUI** asks whether to return to your terminal (`q` again —
  the session and its tasks keep running in the background) or hop to the
  next tmux window (`n`). If the TUI window closes anyway, a brief status-bar
  hint in the window you land on explains how to get back.
- **Upgrades:** if a newer terok is installed on disk while the TUI is
  running (e.g. `pipx upgrade terok`), the TUI offers to restart itself in
  place to pick up the new version. The offer appears as soon as you come
  back to the TUI — re-attaching the session or switching back to its
  window — or within ten minutes if you stay put.

Renaming a task in the TUI also updates its already-open login window's
host tmux title, without switching windows or interrupting the task. This
also works in user-managed tmux sessions for login windows opened by terok.

#### tmux Quick Reference

| Context | Prefix | Status bar color | Common keys |
|---|---|---|---|
| Host tmux | `^b` | Blue | `^b n/p` switch windows, `^b d` detach |
| Container tmux | `^a` | Green | `^a n/p` switch windows, `^a c` new window |

The container's tmux prefix (`^a`) is different from the host's (`^b`) to avoid
conflicts. The container status bar shows `host: ^b` as a reminder.

---

## Authentication

Before running tasks, authenticate each provider you plan to use.
Credentials are stored host-wide in the vault and shared across every
project and task by default.

```bash
# Host-wide auth — one login per provider for projects that share it
terok auth claude
terok auth gh
terok auth codex

# Project-scoped. OAuth uses and validates the project's L2 image.
# API-key endpoint auth uses no container and needs no image.agents entry.
# With credentials.scope: shared (default) or shared-login, the token
# belongs to the host-wide bucket; credentials.scope: project stores it
# in the project's private vault bucket instead.
terok auth claude --project myproj
terok auth example --project myproj

# Interactive menu — pick one or more providers in sequence
terok auth
```

**Selecting a project does not necessarily mean a private login.** With
`--project`, Terok asks before a login can replace a host-wide credential.
The default answer is **No**. The launch flag `--yes` does not grant consent.
Exposed Claude and Codex OAuth logins follow the project's folders. A private
login needs no shared-write confirmation. API keys still use the configured
vault, even when OAuth exposure is enabled.

The interactive menu and TUI mark entries that have a stored credential
with `✓ authenticated`, checking the relevant vault or exposed file.  An
exposed file counts when a task finds a login in it: the mark and a launch
read the file the same way.
Re-authenticating a badged entry replaces the stored credential — the
single-provider form prints a heads-up first. When the vault can't be
read — not yet provisioned or currently sealed — both surfaces say so
instead of guessing.

Each provider offers the methods its vendor supports — the vendor login
(launches an auth container), its **device-code** variant (for vendors that
support it, e.g. Codex), and API key (paste, no container needed). When a
provider offers more than one, `terok auth` shows a chooser; the TUI's auth
flow presents the same choices.

A host-wide vendor login runs in an agent image that holds the provider: the
default image, the image of the configured agent selection (`image.agents`),
or an image with the provider alone.  When the host has none of them,
`terok auth` and the TUI offer to build one, either with every configured
agent or with the provider alone, and the login continues on it.

Vibe's vendor login is its browser sign-in, which issues a key tied to your
Vibe plan. It needs no browser in the container: in Vibe's setup, choose
**Launch browser**, then press `c` to show the sign-in URL and open it on
any machine.

On a headless host (no local browser), Codex's OAuth login can't open the
usual browser callback. The device-code flow runs the same login headlessly —
it shows a URL and a short code to enter on another device. Pick it from the
chooser, or skip straight to it with the flag:

```bash
terok auth codex --device-auth
```

### Container snapshot: auth must exist before `task run`

Agent env vars (and the phantom tokens that route each container's
requests through the vault) are **baked at container creation time**.
Two consequences follow from this:

- **Missing auth is permanent for that container.**  If you start a
  task without having authenticated provider X, the container has no
  env var for X — and it never will, even if you `terok auth X` later.
  The credential exists in the vault, but the running container has no
  phantom token pointing at it.  To pick up the new credential, start
  a fresh task; existing ones stay blind.
- **Refreshing an existing auth works transparently.**  If provider X
  *was* authenticated when the task started, replacing the credential
  (new OAuth token, rotated API key) needs no restart — the container's
  phantom token resolves through the vault to whatever the current
  credential is at request time.

Run `terok sickbay <project> <task>` to see a per-task auth report.
Missing phantom env vars show up as warnings ("not set") and flag exactly
which providers were unauthenticated when the container was created.

**In-container login is no fallback.**  The egress firewall keeps every
vault-relayed provider host (for Claude, `api.anthropic.com` and
`platform.claude.com`) for the vault, so an agent started without a stored
credential cannot log in from inside the task.  The agent's wrapper refuses
up front, naming the `terok auth` command; the launch prints the same
warning on the host when the project's default agent has no credential in
the task; and `terok sickbay` reports it as the *Agent credentials* row
before any task is started.  A Claude OAuth login stored while OAuth routing
was on (`experimental: true` plus `agent.claude.allow_oauth: true`) is not
used by `claude` once routing is off.  The launch says so on the host, and
a bare `claude` refuses up front with the same cause — the provider's vault
handle stays in place for the task's other agents, so the task carries a
claude-only signal for it.  `claude --provider anthropic` still reaches the
model through the vault.  Store an API key with `terok auth claude`, or turn
routing back on.

**An exposed login is the exception.**  It is a file in the agent's folders,
not a vault entry, and the firewall leaves the provider's hosts open to the
task (see
[agent directories](shared-dirs.md#shared-agent-configuration-directories)).
An agent on an exposed login starts in a task that found no login, and asks
for one itself.  Log in with `terok auth <name>`: the agent reads the login
at its next start, in every task that mounts those folders, and no such task
needs recreating.  A sealed task keeps the copy of the folders that it was
created with, so a login reaches the sealed tasks created after it.  A task
created by an earlier release keeps that release's check, which stops the
agent unless the task's launch read a login: recreate a CLI or Toad task once
(`terok task restart <project> <task> --recreate`), and start a new headless
one.  When a launch finds neither a login nor a vault credential for the
project's default agent, its warning names the folders and the command, and
`terok sickbay` reports that agent in the *Agent credentials* row.  A provider
selected with `--provider` or with `default_provider` still needs its own
credential in the task.

### Agent folders and logins

Open **Agent folders and logins** from **Auth** or the TUI command palette.
The first row is the host. Each project row shows the folders, vault and
provider logins its next task will use. A check mark means a login is present,
not that the vendor has verified it. A dash means missing; `?` means the
vault could not be read.

- Use the arrow keys to inspect a cell. The detail pane lists other projects
  using the same login. Press **Enter** on a provider to authenticate.
- Press **s** on a project to preview and confirm a
  [sharing policy](shared-dirs.md#shared-agent-configuration-directories).
  It applies to the whole project, not just the highlighted provider.
  Choose `project` for separate folders **and** logins, or `shared-login`
  for separate folders with shared vault logins. The default is `shared`.
- Press **i** to [import an OpenCode config](#opencode-config-import)
  for the selected row, **r** to refresh or **Esc** to return.

Changing the policy does not move or delete files or credentials. Recreate
existing containers to pick up new mounts and start new headless tasks.

### Vault passphrase backend

The credentials DB itself is SQLCipher-encrypted; the passphrase
travels through a five-tier resolver chain (systemd-creds → desktop
keyring → session cache → `credentials.passphrase_command` helper →
interactive prompt). **Desktop keyring** means persistent desktop-managed
storage, such as GNOME Keyring. **Kernel keyring** means Linux's in-memory
cache (the per-UID user keyring, `@u`), not the desktop keyring.
`terok vault unlock` fills the temporary session cache: the kernel
keyring, or a tmpfs session file when that backing is unavailable to the
supervisor. This cache never survives reboot and may disappear earlier;
logout alone does not guarantee clearing the kernel keyring. A working
desktop keyring supplies the passphrase directly, without a redundant
session-cache copy.

After upgrading from the old terminology, rename `credentials.use_keyring`
to `credentials.use_desktop_keyring`; use `desktop-keyring` / `session-cache`
as tier IDs and `vault passphrase to-desktop-keyring` for transfers. Old names
are rejected, not aliases. Existing passphrase entries keep their identity.
Recreate existing task containers to regenerate their stored configuration;
stopping and starting them preserves the old configuration.

`terok vault lock` **deletes saved passphrases**, not just the temporary
cache, and disconnects `passphrase_command` without deleting its external
secret. It does not close already-running services or revoke their access.
Keep a saved recovery passphrase before using it.

To **change the passphrase**, run `terok vault passphrase change`
(or the `[c]hange` action on the TUI's Vault screen): it re-encrypts
the DB under the new key and rewrites every tier that stored the old
one, then walks you through saving the new recovery key.  Re-encryption
needs the DB exclusively, and every running task's supervisor holds it
open — so with tasks running the flow offers to stop them, re-encrypt,
and restart them afterwards (their containers keep their state).  A
supervisor orphaned by an earlier stop that still pins the DB is
detected and offered for cleanup; a process outside terok holding it
is named and never touched.  To move the
*same* passphrase between backends, `terok vault passphrase
to-desktop-keyring` / `seal` are the first-class paths — see
[credentials-encryption](https://github.com/terok-ai/terok-sandbox/blob/master/docs/credentials-encryption.md)
in terok-sandbox for the full tier guide.

Pressing PANIC hard-locks the vault: it destroys **every** stored
passphrase tier (temporary cache *and* persistent tiers), so nothing can
auto-unlock the vault afterwards.  Recovery means re-supplying the
escrowed recovery passphrase.

PANIC also immediately kills every live managed container, without a second
confirmation, and independently attempts network quarantine and supervisor
termination. It does not parse task status files. A failed or hung step cannot
prevent the others; the report names failures and timeouts. Containers are not
removed. `terok panic --clear` clears only the panic marker — it does not
restore credentials or restart anything. The marker does not block task launches.
Save work before testing this button.

The deadline bounds how long PANIC waits, not how long a stuck operation can run.
In a long-lived TUI or API process, timed-out workers can still purge credentials,
stop supervisors or write the marker later. Clearing the marker does not wait for
or cancel those workers. Before restoring credentials or starting tasks, verify
that shutdown has finished; after a timeout, exit the old application and check
for remaining shutdown operations before recovery.

### Task inputs and writable state

Shared vendor agent directories remain supported. Terok's own instructions,
wrappers, initial prompt, current headless prompt, review status and Toad token
live in a separate `agent-inputs` directory, mounted read-only at
`/home/dev/.terok/input`. Per-task credential overlays are snapshotted there too:
their mount sources never point into task-writable vendor files. Initial prompts
are immutable. A separate empty
`/home/dev/.terok/events/initial-prompt.consumed` marker acknowledges consumption;
wrappers and the login banner check that marker rather than renaming the prompt.
The writable marker is delivery state, not proof an agent obeyed the instruction.

These two narrow input/acknowledgement channels stay live even in sealed mode.
Vendor configuration and sessions keep their existing sealed-copy isolation.
Headless prompt history stays on the host, outside every task mount. Prompts
are limited to 120 KiB of UTF-8 bytes so they fit the agent CLIs' argument transport;
archive the host history before it reaches 16 MiB. Work status
is bounded, untrusted display data; pending phase commands instead live in the
host-only `host-control` directory beside `agent-config`.

Host I/O refuses symlinks, hardlinks and special files in shared configuration
paths, including linked ancestor directories. Unsafe paths produce errors rather
than following links. Shared vendor configuration remains untrusted agent state;
sharing it is not a security boundary between tasks.

**Restart keeps the same container.** If the container is missing, incompatible
or fails to start, the CLI exits with a reason and a suggested remedy. In the
TUI, restart (`r`) shows the problem; press `Shift+R` (or **Recreate the
container**) to recreate or `Esc` to cancel. The offer stays with the action, so
a log reopened from **Console output** still makes it, until taken once. Taken,
it brings the task up without bouncing it: a task that recovered meanwhile is
left alone, and the container is replaced only if the problem still exists.
For unattended CLI/Toad runs, `--recreate-if-needed` explicitly allows that
fallback. `--yes` alone does not. Inspection errors never authorize removal.
If another process starts the container after a failed start, fallback refuses
to force-remove it.

After upgrading from images with the old input or workspace initialization
protocol, rebuild the agent and project images before replacing the container:

```bash
terok project build myproj --refresh-agents
terok task restart myproj v9krt --recreate
```

Recreation keeps host-backed workspaces and shared vendor state. **Sealed
workspaces live inside the container:** export your work before authorizing
replacement. Terok warns but does not export uncommitted changes for you.
Ordinary restart can resume a compatible sealed container without recreating
it. Old headless containers cannot safely replay a task-writable
prompt: create a new headless task with an explicit prompt instead. Legacy prompt
contents are not promoted into trusted host instructions.

An offline clone or fetch is a warning, not a reason to recreate. Startup stops
if Git cannot verify a managed remote's fetch and push destinations, or if
publishing the initial checkout was interrupted. In the latter case, inspect
the workspace and the original container's `~/.terok-clone-attempted/checkout`
**before replacing it**. Reconcile the files, then use `rmdir` on the empty
`.git/terok-checkout-incomplete` directory in the workspace. Restarting will not
repeat the clone.

The former workspace **view/copy diff** actions and headless diff statistics have
been removed. Review agent changes through the git gate; terok does not execute
git in the task workspace on the host or copy task-generated diffs to the clipboard.

---

## Headless Agent Runs (Unattended)

Run any supported agent headlessly in a container — no interactive session needed.
Useful for CI/CD pipelines, batch tasks, or scripted workflows.

Use `--agent` with `claude`, `codex`, `copilot`, `opencode`, `pi`, or `vibe`.
Use `--provider` to select an LLM endpoint provider such as `blablador`,
`kisski`, or `openrouter`. OpenCode and Pi support compatible LLM endpoint
providers.

### Basic Usage

```bash
# Run with a prompt (uses the default agent — claude unless configured otherwise)
terok task run myproj --mode headless --prompt "Fix the authentication bug in login.py"

# Override model and set a timeout
terok task run myproj --mode headless --prompt "Add unit tests for utils.py" --model opus --timeout 3600

# Detach immediately (don't stream output)
terok task run myproj --mode headless --prompt "Refactor the database layer" --no-follow
terok task run myproj --mode headless --prompt "Fix the auth bug" --yes   # answers launch questions, e.g. credential files readable by the task

# Use a specific agent
terok task run myproj --mode headless --prompt "Fix the auth bug" --agent codex
terok task run myproj --mode headless --prompt "Add tests" --agent copilot
```

Launch questions are asked on the terminal, or in the TUI for the actions it
runs in the background. With neither, the launch stops unless `--yes` answers
them.

The command creates a new task, starts a container, runs the agent with the given
prompt, and streams the output. When the agent finishes, the task is marked as
completed and a diff summary is printed.

### Default Agent

The agent is resolved in this order:
1. `--agent` flag (if given)
2. `default_agent` in project config (`project.yml`)
3. `default_agent` in global config (`config.yml`)
4. `claude` (ultimate fallback)

```yaml
# Set per-project default in project.yml (top-level key)
default_agent: codex

# Set global default in config.yml
default_agent: claude
```

### Agent Feature Matrix

| Feature | claude | codex | copilot | opencode | pi | vibe |
|---------|--------|-------|---------|----------|----|------|
| `--model` | Yes | Yes | Yes | Yes | Yes | Yes (maps to `--agent`) |
| Session resume | Yes | No | No | Yes | Yes | Yes |
| Structured log output | Yes | No | No | No | No | No |

The selected harness determines the available capabilities for an LLM endpoint
provider.

### Per-Provider Config Values

Config keys like `model` and `timeout` live in the `agent:` section of
`project.yml` or `config.yml` and can be set per-provider using a dict
syntax.  A flat value applies to all providers:

```yaml
agent:
  # Flat value — same for all providers
  model: sonnet
```

A dict maps each provider to its own value, with `_default` as fallback:

```yaml
agent:
  # Per-provider values
  model:
    claude: opus
    codex: codex-mini
    vibe: mistral-small
    _default: fast
  timeout: 1800  # flat values still work
```

Providers not listed in the dict (and without `_default`) use their own built-in
default.  CLI flags (`--model`, `--timeout`) always override config values.
Features a provider doesn't support produce a warning but don't block the run.

### Permission Mode (Unrestricted / Restricted)

By default, terok starts agents in **unrestricted** mode — all safety prompts
are auto-approved so the agent can work fully autonomously.  You can switch to
**restricted** mode, which launches the agent with its vendor-default permission
settings (the agent will ask for confirmation before dangerous operations like
file writes or shell commands).

#### CLI flags

```bash
# Run restricted (agent uses vendor defaults — asks before dangerous ops)
terok task run myproj "Fix the bug" --restricted

# Explicitly unrestricted (default behavior)
terok task run myproj "Fix the bug" --unrestricted
```

The flags are mutually exclusive.  When neither is given, the value comes from
config (see below), defaulting to unrestricted.

#### Config

Like other config keys, `unrestricted` lives inside the `agent:` section
and follows the resolution stack:
global config → project config → CLI flag.

```yaml
# In project.yml or global config
agent:
  # Flat value — same for all providers
  unrestricted: false  # all agents start restricted
```

Per-provider dict syntax is supported:

```yaml
agent:
  # Per-provider values
  unrestricted:
    claude: true
    codex: false
    _default: true
```

Providers not listed in the dict (and without `_default`) default to
unrestricted (`true`).

#### What each mode does per agent

| Provider | Unrestricted mechanism | Restricted (vendor default) |
|----------|-----------------------|---------------------------|
| claude | `/etc/claude-code/managed-settings.json` → `"defaultMode": "bypassPermissions"` and `"additionalDirectories": ["/"]` (the whole container, no trust prompt) | Normal interactive prompts; no directory beyond the workspace |
| codex | `--yolo` (injected by the shell wrapper) | Sandboxed with approval prompts |
| copilot | `COPILOT_ALLOW_ALL=true` | Tool confirmation prompts |
| vibe | `VIBE_BYPASS_TOOL_PERMISSIONS=true` | Approval prompts |
| opencode / blablador | `OPENCODE_CONFIG_CONTENT='{"permission":{"*":"allow"}}'` (also `OPENCODE_PERMISSION` for v1) | Default permission policy |

#### Checking the current mode

```bash
terok task status myproj v9krt
# Output includes: Permissions: unrestricted
```

The TUI task detail panel also shows the permission mode.

### Debug Mode

Each container's services (vault proxy, clearance hub, SSH signer, gate) run as
separate supervised child processes.  In production every child hardens itself —
it clears the dumpable flag (`PR_SET_DUMPABLE=0`, so no `ptrace`, no core dump),
zeroes `RLIMIT_CORE`, and `mlockall`s its memory.  That is exactly what you want
in normal operation, but it also makes the split's other payoff — a debuggable
per-service process you can attach to — unreachable.

`--debug` relaxes that floor for one task launch:

```bash
terok task run myproj --debug                       # cli mode
terok task run myproj --mode headless --prompt "…" --debug
```

Only the dumpable clear is skipped, so a debugger can attach
(`py-spy dump --pid <child>`, `gdb -p <child>`); the core-file limit and
`mlockall` still apply.  The choice is **fail-closed**: hardening is relaxed only
when this explicit flag is set — it is never inferred from `-O` / `__debug__`.

Debug mode is a **CLI-only** trigger — there is no TUI control to enable it
(asking for it presumes you'll attach a debugger, so the launch stays in the
terminal).  A debug-mode task is marked read-only in the TUI task list with a
🪳 badge, and the choice is remembered across `task restart`.

### Service Confinement

The same service processes confine themselves to the files that they need, with
Landlock (Linux 6.2 or later for the complete policy).  `terok sickbay` reports
in its *Service confinement* row whether this host's kernel does that.  Where it
does not, the services start anyway and say so in the supervisor log of the
container.  A [`--debug`](#debug-mode) launch leaves them unconfined in every
case.  To keep the services of other launches from starting unconfined, set this
in `config.yml`; it applies to containers created afterwards:

```yaml
services:
  require_confinement: true
```

### Native Claude Agents and MCPs

Sub-agents, skills, and MCP servers are managed natively by Claude — terok
does not own a sub-agent abstraction of its own and does not inject any
`--agents` flag. Drop your definitions into the Claude config mount of the
project (`terok agents dir claude --project <name>` prints its path) and Claude
discovers them on its own, exactly as it would outside a container:

| What | Where |
|------|-------|
| Global agents | `~/.claude/agents/` |
| Global MCPs | `~/.claude/settings.json` (`mcpServers` section) |
| Project agents | `<workspace>/.claude/agents/` |
| Project MCPs | `<workspace>/.claude/settings.json` |

Any extra flags you pass to the in-container `claude` command are forwarded
straight through, so per-invocation customization needs no terok support.

Run `terok config paths` to see the actual paths on your system.

---

## Agent Instructions

terok provides layered agent instructions that describe the container environment to AI agents. Instructions are delivered automatically — no setup required.

### How It Works

Every task container receives instructions explaining the workspace layout, available tools, sudo access, git workflow, and conventions. Instructions build up in layers: the bundled default, the global layer, then the project layer.

1. **YAML `instructions` key** — in the `agent:` section of `config.yml` and `project.yml`. It decides what a layer keeps of the layers below it. A list that holds `_inherit` keeps them at that position, and a list without it replaces them. No key at all keeps them.
2. **Global `instructions.md` file** — next to `config.yml`. It joins the global layer as its last entry, so a project that replaces the layers below it drops this file too. If empty or absent, nothing is added.
3. **Project `instructions.md` file** in the project root — always appended at the end of whatever the layers above resolved. Purely additive. If empty or absent, nothing is appended.

Without any settings, a task receives the bundled default, then the global file, then the project file.

- **Claude**: injected via `--append-system-prompt` (system-level context)
- **Codex**: loaded from `/home/dev/.terok/input/instructions.md` via `-c model_instructions_file=...`
  in the wrapper
- **Vibe**: the task's instructions file is mounted read-only at `~/.vibe/AGENTS.md`,
  which Vibe loads as system context in CLI, headless, and ACP sessions. Sealed
  tasks receive a private copy at the same path. Profiles
  and Vibe's `include_project_context` opt-out remain unchanged. Native user-level
  Vibe instructions at that path are masked, not merged; terok warns when they
  contain instructions. Use terok's global/project instruction configuration or
  the TUI Instructions screen instead. Repository `AGENTS.md` files are unaffected.
- **Other providers**: prepended to the task prompt (headless `terok task run`)

### Scenarios

| YAML `instructions` | File | Result |
|---|---|---|
| absent | absent | bundled default |
| absent | has content | bundled default + file |
| `["_inherit"]` | has content | bundled default + file (same, explicit) |
| `["_inherit", "extra"]` | has content | bundled default + extra + file |
| `["custom only"]` | absent | custom only (no default) |
| `["custom only"]` | has content | custom only + file |
| `[]` | has content | file only |
| `"flat string"` | has content | flat string + file |

### Customizing Instructions

#### Option 1: Standalone file (recommended for most users)

Create `instructions.md` in your project root with project-specific notes. These are appended to the bundled default automatically:

```markdown
# Project Notes
This project uses uv. Run `make check` before committing.
```

#### Option 2: YAML config

Set the `instructions` key in your project's `agent:` config:

```yaml
# project.yml — flat string (replaces default)
agent:
  instructions: |
    You are in a Podman container. This project uses uv.
    Run `make check` before committing.
```

Per-provider instructions:

```yaml
agent:
  instructions:
    claude: |
      Use Claude-specific conventions...
    codex: |
      Use Codex-specific conventions...
    _default: |
      Generic instructions for all providers.
```

Extend (rather than replace) parent instructions using `_inherit`:

```yaml
# Project config — appends to global/default instructions
agent:
  instructions:
    - _inherit
    - |
      ## Project-specific additions
      This project uses uv for dependency management.
      Run `make check` before committing.
```

To suppress defaults entirely, use an empty list:

```yaml
agent:
  instructions: []
```

### CLI Flag

Override all config-stack instructions with a file:

```bash
terok task run myproj "Fix the bug" --instructions path/to/instructions.md
```

The `agent:` section of `config.yml` takes the same key, and decides whether the global layer keeps the bundled default:

```yaml
# config.yml — replace the bundled default with the global instructions.md
agent:
  instructions: []
```

### TUI

The project details panel shows an **Instruct:** badge with three states:

- **default** (dim) — no custom instructions
- **custom + inherited** (green) — has custom content with defaults included
- **custom only** (cyan) — has custom content, defaults overridden

Available actions from the project details screen:

- **Shift+I** — edit project `instructions.md` (see
  [Editing Configuration in the TUI](#editing-configuration-in-the-tui))
- **t** — toggle instructions inheritance (include/exclude the global and bundled instructions)
- **v** — view fully resolved instructions as a task would receive them

The command palette (`Ctrl+P`) entry **Instructions** opens a screen for the instructions every project starts from. It shows how the layers combine, sets whether the global layer keeps the bundled default, edits the global `instructions.md` and shows the bundled default (read-only).

The integrated editor has the same setting as a checkbox next to the instructions text, saved with the text. `$EDITOR` has no such checkbox, so use **t** or the **Instructions** screen with it.

#### Theme

Pick a theme from the command palette (`Ctrl+P` → "Theme"); the choice
is saved to `tui.theme` in your global `config.yml` and applied on the next
launch. The built-in `ansi-dark` theme renders with your terminal's own
palette and default background — console output (image builds, gate syncs)
then looks exactly as it would running the command directly in your terminal.

### Debugging

Resolved instructions are always written to `<tasks_root>/<task_id>/agent-inputs/instructions.md` on the host for inspection.

---

## Task Lifecycle Hooks

Hooks run user-configured shell commands on the **host** at key points during
a task container's lifecycle.  They are useful for port forwarding, notifications,
logging, or custom setup/teardown.

### Hook points

| Hook | When | Use case |
|------|------|----------|
| `pre_start` | Before the container is created | Validate prerequisites, set up host resources |
| `post_start` | After the container is running | Start sidecars, register with service discovery |
| `post_ready` | After the application is ready (CLI ready marker / toad serving) | Port forwarding, open browser, notify |
| `post_stop` | After the container stops | Clean up port forwards, notify, archive logs |

### Configuration

Hooks can be set globally (all projects) or per-project:

```yaml
# ~/.config/terok/config.yml (global)
run:
  hooks:
    post_ready: ~/.config/terok/hooks/on-ready.sh
    post_stop: ~/.config/terok/hooks/on-stop.sh
```

```yaml
# project.yml (per-project, overrides global)
run:
  hooks:
    post_ready: ./hooks/on-ready.sh
```

### Environment variables

Hook commands receive task context via environment variables:

| Variable | Description | Example |
|----------|-------------|---------|
| `TEROK_HOOK` | Hook name | `post_ready` |
| `TEROK_PROJECT_NAME` | Project name | `myproject` |
| `TEROK_TASK_ID` | Task ID | `v9krt` |
| `TEROK_TASK_MODE` | Task mode | `cli`, `toad`, `run` |
| `TEROK_CONTAINER_NAME` | Podman container name | `myproject-toad-v9krt` |
| `TEROK_WEB_PORT` | Web port (toad only) | `18701` |
| `TEROK_TASK_DIR` | Host-side task directory | `/home/user/.local/share/terok/sandbox-live/tasks/myproject/v9krt` |

Hooks also inherit the launching process's environment, except how the launch
answers its questions (`--yes`, or the TUI's connection): a `terok` command run
from a hook asks its own.

### Hook tracking and sickbay

Hooks are tracked in task metadata (`hooks_fired` list).  If a task stops
without its `post_stop` hook running (e.g. after a crash or host reboot),
`terok sickbay` detects the inconsistency:

```bash
terok sickbay                    # check all projects
terok sickbay myproject          # check one project
terok sickbay myproject v9krt    # check one task
terok sickbay --fix              # auto-reconcile (run missed hooks)
terok sickbay --system           # host-wide checks only; skip the per-container walk (fast)
```

### Example: task lifecycle logging

See `examples/hooks/task-notify.sh` for a simple example that logs
lifecycle events with task context to stderr.

---

## Image Management

Manage terok container images (L0/L1/L2 layers) with the `image` subcommand.

```bash
# List all terok images with sizes
terok image list

# List images for a specific project
terok image list myproj

# Remove orphaned and dangling terok images
terok image cleanup

# Preview what would be removed without actually deleting
terok image cleanup --dry-run
```

---

## Project Management

### Background actions in the TUI

After the new-project wizard completes SSH-key setup (including registration
confirmation when needed), **Dismiss** leaves initialization running. Dockerfile
generation, image builds, and gate sync appear as one action with a combined log.
Dismissal does not cancel the workflow; a failed step stops subsequent steps.

The bottom-right **active** counter opens **Console output**, also available
through `Ctrl+P`. The counter accepts mouse clicks but is skipped by Tab.
It counts unfinished console actions, including actions waiting for input,
not periodic status-refresh workers. A spinner beside it turns while an action
works, and stops when every active action waits for your input. A failed action stays counted as **failed**
after its notification fades, until its log has been shown or its offer taken.
The list updates live and marks actions as running, needing input, done, or
failed. Logs remain available for the current TUI session; background execution
does not imply persistence across TUI restarts.

The new CLI task dialog follows its container start: its status line says when
the start waits for an answer (with **Answer prompt**) and when it failed, with
the exit code; **Show log** then turns red. A launch question, such as whether to
launch with credential files readable by the task, waits the same way in any
background action, such as a CLI or Toad start, a restart or **Recreate**:
**Answer prompt** opens it with **No** focused, and the launch goes on only after
**Yes**. Each action asks on its own private connection to the TUI, so only the
operator answers it. If the project's credential mount changes while the
question is open, **Recreate** stops before removing anything.

Personal SSH passphrase requests produce a notification and a persistent
**needs input** indicator without taking keyboard focus. Select the waiting
action to answer, or use **Answer prompt** in its open log or initialization
dialog. **Later** leaves the request pending; **Cancel** rejects it. If a desktop
askpass helper is configured, answer in its desktop dialog instead. Passphrases
are not written to console logs.

### Deleting a Project

Remove a project and all its associated data (tasks, containers, images):

```bash
# Delete with confirmation prompt
terok project delete myproj

# Skip confirmation
terok project delete myproj --force
```

### Deriving a Project

Create a new project from an existing one (shared infrastructure, fresh agent config):

```bash
terok project derive myproj myproj-v2
```

### OpenCode Config Import

Import into the current OpenCode 2 mount. Without `--project`, the target
is host-wide. With a project, `shared-login` and `project` use the project's
own folders; `shared` asks before replacing the host-wide file. Both commands
target the current layout. Rebuild older images to use the imported config.

```bash
terok config import-opencode /path/to/opencode.json
terok config import-opencode /path/to/opencode.json --project myproj
```

### Editing Configuration in the TUI

The TUI edits these files:

| File | Where in the TUI |
|---|---|
| `project.yml` | project details screen → **y** |
| the project's Docker snippet | project details screen → **Shift+S** |
| the project's `instructions.md` | project details screen → **Shift+I** |
| `config.yml`, the user config file | command palette (`Ctrl+P`) → **Edit global config** |
| the global `instructions.md` | command palette → **Instructions** |

A file opens in the integrated editor: **Ctrl+S** saves, **Esc** cancels.
When `$EDITOR` is set and the TUI runs in a local terminal, a button opens
the text in that editor and names it, for example **Edit in vim**.  The
text comes back to the integrated editor, and **Save** writes it.  Set
`tui.external_editor: true` to open every text straight in `$EDITOR`.  The
web TUI always uses the integrated editor and shows no such button,
because it has no terminal for `$EDITOR`.

`$EDITOR` edits a draft copy, not the file.  When the editor exits with
status 0, terok checks the draft, and the text only goes on if the check
passes.  An editor that exits with an error, such as vim's `:cq`, discards
the draft.  `$EDITOR` must wait until you close the file, as for
`git commit`: set a GUI editor to wait, for example `EDITOR="code --wait"`.

terok checks `project.yml` and `config.yml` before it writes them:

- `project.yml` gets the checks that loading the project runs.  terok
  refuses a save that would break the project.
- `config.yml` is merged with the lower config layers and validated as at
  startup.  terok refuses a save that would make it fall back to defaults.

The integrated editor lists every option of `project.yml` and `config.yml`
with its type, default and description: press **F1** or **Options**.  The
list is generated from the config schema, and **Esc** goes back to your
text.

A refused save keeps your text.  The integrated editor shows the reason
under the text.  With `$EDITOR`, a dialog shows the reason: **Cancel**
opens the draft in the editor again, **Discard** drops it.  A write that
fails, for example on a read-only file, keeps your text the same way.

The Docker snippet editor opens the snippet that `project.yml` names: the
`image.user_snippet_file` file, the inline `image.user_snippet_inline`
text, or a choice of the two when both are set.  A project without a
snippet starts an inline one.  Rebuild the project image to apply a
changed snippet.

Press **Enter** on a broken project (one whose `project.yml` does not
load; the project panel shows why) to open its `project.yml`.  The
integrated editor also shows the load error under the text.  After a
valid save, the project list shows the project as healthy again.

A project marked **blocked: global config** has a global configuration
error, not necessarily an invalid `project.yml`. The project panel shows
the full global configuration path; for merged validation errors, it lists
the loaded global configuration files. **Enter** reports that error without
opening `project.yml`. Repair the named global configuration instead.

When files open in `$EDITOR`, the new-project wizard shows an **Edit in
$EDITOR** button for its Docker snippet field and on its review step.

terok reads `config.yml` once, at start, so a saved `config.yml` offers a
restart of the TUI.  Press **r** to restart in place.  In the web TUI,
reload the page instead.

---

## Container Timezone

Task containers follow the host's timezone by default — no configuration
needed. Override per-project when you need a fixed zone (for example, to
pin CI to UTC regardless of where the runner lives):

```yaml
run:
  timezone: UTC            # or Europe/Prague, America/Los_Angeles, …
```

The value is any IANA zone name; it is resolved inside the container
against the image's `tzdata`. Omitting `run.timezone` (or setting it to
an empty value) falls back to host-follow — terok reads the host's
`$TZ`, then `/etc/timezone`, then the `/etc/localtime` symlink — and
leaves `TZ` unset if none of those resolve.

---

## GPU Passthrough

GPU passthrough is a per-project opt-in feature (disabled by default).
NVIDIA, AMD, and Intel GPUs are supported — individually or together.

### Enable in project.yml

```yaml
run:
  gpus: all   # or true — every vendor detected on the host
```

or select vendors — and single devices — explicitly:

```yaml
run:
  gpus: amd                # one vendor, all of its devices
  # gpus: "amd:1"          # one device (quote — the selector contains a colon)
  # gpus: "nvidia:0,nvidia:1"   # two devices, token repetition
  # gpus: [nvidia, amd, intel]  # YAML list — all three into one container
```

`all` passes through every vendor whose host support terok detects and
fails only when none is found; naming a vendor explicitly fails loudly
at launch when that vendor's prerequisites are missing.  A whole-vendor
token absorbs that vendor's indexed ones.

**Device index semantics.**  On CDI hosts the index is handed to the
vendor's spec (`--device amd.com/gpu=1`) and means whatever the vendor's
tooling says it means — authoritative and enforced.  Without CDI the
grant is *best effort*: terok orders a vendor's devices by PCI bus
address (stable across launches, and across reboots for unchanged
hardware, but not guaranteed to match `rocm-smi`/`nvidia-smi`
numbering), mounts only the selected device nodes, and prints a warning
recommending CDI.  Inside the container a selected card enumerates as
device 0.  Switching a host to CDI can renumber devices.

### Per-vendor requirements and flags

For each vendor terok prefers a [CDI](https://github.com/cncf-tags/container-device-interface)
spec when one is present on the host (`/etc/cdi`, `/var/run/cdi`, or
podman's configured `cdi_spec_dirs`) and otherwise falls back to the
vendor's documented raw-device recipe.  CDI needs podman ≥ 4.1; the raw
recipes also work on older podman releases.

**NVIDIA** — best served by the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html)
with a generated CDI spec (`nvidia-ctk cdi generate`).  Three tiers,
picked automatically:

1. CDI: `--device nvidia.com/gpu=all` (or one `=N` per selected device)
2. Pre-CDI toolkit installs (podman < 4.1): the toolkit's legacy OCI
   hook triggers on the env vars and injects devices and driver
   userland itself — terok emits only the env vars (device selection
   included, via `NVIDIA_VISIBLE_DEVICES`)
3. Driver without toolkit: the `/dev/nvidia*` device nodes are passed —
   all of them, or the shared nodes plus the selected GPUs' nodes
   (minors resolved from `/proc/driver/nvidia/gpus`); the image must
   then carry a driver userland (`libcuda`) matching the host kernel
   module

All tiers set `NVIDIA_VISIBLE_DEVICES` (`all` or the selected indices)
and `NVIDIA_DRIVER_CAPABILITIES=all`.

**AMD** — CDI via the [AMD Container Toolkit](https://instinct.docs.amd.com/projects/container-toolkit/en/latest/)
(`amd-ctk cdi generate`, kind `amd.com/gpu`) when present; otherwise the
[ROCm-documented](https://rocm.docs.amd.com/projects/install-on-linux/en/latest/how-to/docker.html)
device pair (requires the `amdgpu` kernel driver):

- `--device /dev/kfd` plus the AMD render nodes (or `--device
  amd.com/gpu=all` via CDI)
- `--group-add keep-groups`

**Intel** — CDI (kind `intel.com/gpu`) when present; otherwise the
Intel render nodes — the oneAPI / Level Zero / OpenCL stack needs
nothing else (requires the `i915`/`xe` kernel driver):

- the Intel `/dev/dri/renderD*` nodes (or `--device intel.com/gpu=all`
  via CDI)
- `--group-add keep-groups`

Raw DRM grants are **vendor-scoped**: only the granted vendor's render
nodes are mounted, never the whole `/dev/dri` — on a mixed host the
other vendors' GPUs (and non-GPU DRM devices such as BMC display
adapters) stay invisible to the container.  Each granted node's
`/dev/dri/by-path` symlink is bound read-only alongside it, keeping
Intel NEO's PCI-ordered enumeration path working and multi-GPU device
identity legible inside the container.

`--group-add keep-groups` keeps the invoking user's host groups (the
`render` group gating AMD/Intel nodes) inside the rootless container.
It is honoured by **crun only** — if your podman defaults to runc,
install crun and set `run.runtime: crun`.  The invoking user must be in
the host's `render` group.

### Base image

Pick a base image matching the vendor's userland in `project.yml`, e.g.:

```yaml
image:
  base_image: nvcr.io/nvidia/nvhpc:25.9-devel-cuda13.0-ubuntu24.04  # NVIDIA
  # base_image: rocm/dev-ubuntu-24.04:latest                        # AMD ROCm/HIP
  # base_image: intel/oneapi-basekit:latest                         # Intel oneAPI/SYCL
```

For raw-tier NVIDIA hosts (no toolkit, no CDI) the image must carry a
matching driver userland — a proven recipe lives in
[Custom Base Images](custom-images.md#baking-the-nvidia-userland-toolkit-less-hosts).

### Selecting GPUs inside the container

Prefer selecting at the terok level (`gpus: "amd:1"`) — the container
then never sees the other devices.  For finer runtime control inside a
container that was granted several devices, the vendors' own selectors
still work: `CUDA_VISIBLE_DEVICES` (NVIDIA), `ROCR_VISIBLE_DEVICES` /
`HIP_VISIBLE_DEVICES` (AMD), `ONEAPI_DEVICE_SELECTOR` /
`ZE_AFFINITY_MASK` (Intel) — indices are container-local.

---

## Wayland desktop access

Desktop access is **off by default**. Both `wl-mitm` and `wl-direct` are
**experimental** and require the existing global opt-in:

```yaml
# config.yml
experimental: true
```

Alternatively, pass the root CLI flag for each invocation, for example
`terok --experimental task run PROJECT`. Then choose the mode per project:

```yaml
# project.yml
run:
  wayland: wl-mitm  # none (default) | wl-mitm | wl-direct
  # gpus: all      # independent opt-in; existing GPU passthrough is unchanged
```

Without that opt-in, terok refuses container creation or recreation with either
enabled mode and plain restart of tasks whose saved mode enables Wayland. Turning off
experimental features does not revoke access from already-running containers.
The check belongs to terok's task commands: a lower-level start
(`terok executor start`, `podman start`) keeps whatever the container was created with.
Set `run.wayland: none` and recreate the task to remove access; the default
`none` mode does not require experimental features.

Use a local, rootless Podman container from a logged-in Wayland session.
Sealed isolation and krun do not support this desktop channel; a request in
either mode warns and leaves GUI access disabled.
For filtered mode, install [wl-mitm](https://github.com/PeterCxy/wl-mitm) on the host yourself;
terok discovers it on the invoking user's absolute `PATH` entries. It does
not install or download the binary. Install GUI programs and their libraries
in your image through a [user Dockerfile snippet](custom-images.md).
The program runs **inside the task container**; its windows appear on the
host desktop. There is no audio, X11, or automatic GPU grant.

### Filtered and direct modes

**Both enabled modes increase the host attack surface.** Filtering restricts
available protocols; it does not make the compositor or proxy a complete
isolation boundary. Terok prints this warning at each launch that wires
desktop access and repeats startup warnings after initialization, beside the
task's login instructions.

`wl-mitm` runs one supervised wl-mitm host proxy per task. The container receives
only that proxy's socket, not the real compositor socket or the host's
runtime directory. A host-controlled allowlist permits application windows,
focused input and rendering protocols, including pointer controls for games.
Clipboard/drag-and-drop, screen capture, synthetic input, desktop management
and unknown extensions are not granted. Applications requiring a denied or
unsupported protocol may not work. This is protocol filtering, not a promise
that the proxy or compositor is free of implementation bugs.
Normal application capabilities remain, including fullscreen windows, output
layout information and input while focused. Do not treat a container's window
as a trusted host prompt.

`wl-direct` mounts the selected compositor socket directly, **without terok protocol filtering**.
The client can use any protocol the compositor makes available to that
connection. That includes the clipboard and, depending on the compositor,
can include screen capture and synthetic input.
A read-only socket mount does not make the protocol read-only.
Use this only when you trust the task with that desktop access. Terok never
falls back to this mode automatically and never relabels the real compositor
socket.

Both modes leave GPU permissions independent. For a 3D application, select
the required GPU separately and install compatible graphics libraries in
the image. No application-specific integration or MCP server is added.

### Trying wl-mitm

Install a native host executable, not a Toolbox launcher. With a current
stable Rust/Cargo toolchain and a C linker available, follow the
[upstream build procedure](https://github.com/PeterCxy/wl-mitm#readme):

```bash
git clone https://github.com/PeterCxy/wl-mitm.git
cd wl-mitm
./generate.sh
cargo build --release --locked
install -Dm755 target/release/wl-mitm "$HOME/.local/bin/wl-mitm"
export PATH="$HOME/.local/bin:$PATH"
command -v wl-mitm
```

Run the generator before building; `cargo install --git` alone does not
generate the protocol sources. Terok supplies the configuration and manages
one proxy per task, so do not start a separate daemon. The upstream executable
treats its first argument as a configuration path, not a `--version` option.

On an enforcing SELinux host, install the independent proxy policy with
`terok setup selinux --with-wayland`; the direct-mode policy does not replace
it. Set `run.wayland: wl-mitm` in the project and start a **new task** from
the intended desktop session. Switching this mode
does not require an image rebuild. Plain restart preserves an existing
container's mode; changing it requires explicit recreation.
Packages and test files installed only inside the earlier task are not
inherited by a new one; include them in the image or repeat their setup.

Run the same GUI application inside the new task. If GUI access fails,
`terok task status myproj TASK_ID --verbose` reports the supervisor log path
and mounts. The source should be the task's private proxy directory, not the
compositor socket. Terok never retries with direct access when the proxy fails.

### Application runtime and libraries

When desktop wiring is prepared, terok sets `XDG_RUNTIME_DIR` to a private
in-container tmpfs owned by the container's initial user, with mode `0700`.
It is separate from the read-only Wayland endpoint and exposes no host runtime
directory. Its contents disappear when the container stops. Recreate older
containers to acquire this mount and environment; an image rebuild is not
needed for the runtime directory.

L0 also creates `/home/dev/.config` as a dev-owned directory before agent
configuration submounts are attached. To replace older images with a root-owned
parent, update terok and run `terok project build myproj --refresh-agents`, then
start a new task or explicitly recreate the existing container. This rebuilds
L0 with caching, followed by L1 and L2; a full no-cache rebuild is unnecessary.
A plain project build or container restart can retain the old filesystem.
Terok does not repair ownership recursively across mounted configuration.

GUI libraries, fonts and rendering drivers remain part of the application's
image setup. Some Fedora image-loader combinations fail inside nested
containers with a glycin/bubblewrap `devpts` permission error; see the
[Fedora report](https://bugzilla.redhat.com/show_bug.cgi?id=2412232).
For an application using libdecor, a narrow workaround is to set
`LIBDECOR_PLUGIN_DIR` for that application to a directory containing only its
installed `libdecor-cairo.so` plugin. This is an
[upstream-supported override](https://gitlab.freedesktop.org/libdecor/libdecor/-/blob/0.2.5/README.md).
It avoids libdecor's GTK decoration path, not all GTK image loading. Do not
disable image-loader sandboxing or container confinement globally to work
around this application-specific failure.

### Session changes and failures

Terok resolves `WAYLAND_DISPLAY` and `XDG_RUNTIME_DIR` from the invoking
session on each start, including plain restart after a host reboot. Run
terok from the intended desktop session rather than relying on a stale
service-manager environment.

An unavailable desktop, missing proxy, proxy failure or socket permission
denial produces a warning: **the task continues without working GUI access**.
Filtered mode never becomes direct mode. Supervisor logs and `terok sickbay`
help distinguish proxy failure from a socket inaccessible inside the container.

Plain restart retains the container's saved mode, even if `project.yml` has
changed. **Disabling or changing a granted mode requires container recreation.**
In direct mode,
Podman also cannot retarget a saved bind mount on plain restart. If the
original socket path is missing or the session resolves to another path,
terok reports **recreation required** instead of starting with the wrong
desktop connection. A new socket at the same path after reboot can be used.
A direct-mode task created while no desktop was reachable has no socket mount
at all: it keeps starting without GUI access until it is recreated from a
desktop session.

On an enforcing SELinux host, install the policy for the selected mode.
The [optional Wayland policies](selinux.md#optional-wayland-proxy-policy) have
independent opt-ins:

```bash
terok setup selinux --with-wayland --show
terok setup selinux --with-wayland
# For wl-direct instead:
terok setup selinux --with-wayland-direct --show
terok setup selinux --with-wayland-direct
```

Both flags are off by default and can be combined. Installing one does not
install the other. Compiling either policy has
[host build prerequisites, including Silverblue instructions](selinux.md#direct-desktop-access-is-a-separate-opt-in).
A newly created direct-mode task uses its dedicated
SELinux container domain only when that policy is installed. Existing tasks
must be recreated to change domains. Removing the policy of an existing
direct-domain container requires restoring it or recreating that container
before restart; terok never silently disables its SELinux label.

No policy installation or privilege escalation
occurs during task launch. Selecting `services.mode: tcp` for terok's other
services does not turn Wayland into TCP or grant desktop access.

---

## Running Containers Inside Your Container

Projects that run `podman` or `docker` inside their terok container (for example, projects developing container tooling, or those needing `fuse-overlayfs`) need the outer container launched with extra flags. Declare this once in `project.yml`:

```yaml
run:
  nested_containers: true
```

When set, terok appends to the outer `podman run`:

- `--device /dev/fuse` — required by rootless podman's `fuse-overlayfs` storage driver.
- On SELinux-enabled hosts only, `--security-opt label=nested` — the SELinux type that confines the outer container but permits nested container operations (devpts mount, rootless overlay setup). This is *not* `label=disable` — SELinux stays enforced. Hosts without SELinux omit the flag because podman rejects it there (`statfs /sys/fs/selinux: no such file or directory`).

Verify inside the container:

```console
$ podman run alpine echo hello
hello
```

### Requirements

- Podman ≥ v4.5.0 on the **host** on SELinux-enabled systems (introduced `label=nested`, April 2023 — every current distro ships 4.5+).
- A base image with podman preinstalled; the bundled `online-podman` / `gatekeeping-podman` presets point at `quay.io/podman/stable:latest` (Fedora-based, rootless-ready).
- On SELinux-enforcing hosts: `container-selinux` package (usually already installed on Fedora/RHEL).

If the image doesn't have podman preinstalled, `nested_containers: true` still sets the capabilities — your project's user snippet can install the runtime:

```yaml
image:
  base_image: fedora:44
  user_snippet_inline: RUN dnf install -y podman fuse-overlayfs
run:
  nested_containers: true
```

---

## Profiling Inside the Container (`perf`)

Sampling with `perf` needs the `perf_event_open` syscall, which the
default container seccomp profile denies unless the container holds the
`perfmon` capability.  Declare it once in `project.yml`:

```yaml
run:
  perf: true
```

terok grants `perfmon` through a typed, allowlisted channel (never a
freeform flag), which flips the seccomp rule to allow.  Install the
tool inside the task (`sudo dnf install perf`) or bake it into a
[custom image](custom-images.md).

**Host prerequisite.** Rootless containers can never hold `CAP_PERFMON`
in the *initial* user namespace, so the kernel's
`kernel.perf_event_paranoid` sysctl still applies — it is a host-global
switch no container flag can substitute for:

```bash
sudo sysctl kernel.perf_event_paranoid=2   # persist via /etc/sysctl.d/
```

`2` is the mainline kernel default; hardened kernels (Ubuntu) ship `4`,
which disables unprivileged perf entirely — task launch warns when it
detects that.  The resulting scope is sampling the task's **own**
processes, user-space call stacks only (`perf record ./bench`, flame
graphs via DWARF or frame pointers).  System-wide profiling (`perf -a`)
and kernel-side samples are structurally unavailable to rootless tasks.

---

## ThreadSanitizer and ASLR Control

LLVM ThreadSanitizer may need to disable address-space randomization (ASLR)
and re-execute to obtain a compatible shadow-memory layout. Enable the
narrow personality syscall grant in `project.yml`:

```yaml
run:
  aslr_control: true
```

The default is `false`. A global `config.yml` value applies unless the
project overrides it, including an explicit `false`. This grants permission
to disable ASLR; it does not disable ASLR automatically for every process.

`terok-sandbox` extends the host's configured Podman seccomp profile and
preserves its other rules. It refuses a missing/unreadable profile or a
conflicting explicit personality denial rather than removing confinement.
The option supports conventional containers, not `run.runtime: krun`.

**Security cost:** processes that disable ASLR lose an exploit mitigation.
Use this opt-in for sanitizer/debugging tasks, not service containers.
Recreate existing task containers to change their seccomp policy; a restart
alone does not apply the new setting. In a newly created task, check with
`setarch --addr-no-randomize true`, then run your TSan-instrumented tests.

---

## Host Names in Tasks (`run.hosts_file`)

Podman builds a container's `/etc/hosts` from a base file, and its default
base is the host's `/etc/hosts`. That copies your private host names into
the task. terok sets the base to `none`, so these names stay on the host.
Podman still adds `localhost`, the task's own name, and each `--add-host`
entry.

To give a task one private name, add it to `run.podman_args`:

```yaml
run:
  podman_args:
    - "--add-host"
    - "my.model.example:10.0.0.5"
```

To copy all the host's names into tasks again, set the base in `config.yml`
or `project.yml`:

```yaml
run:
  hosts_file: /etc/hosts
```

terok gives the value to `podman run --hosts-file` unchanged: `none`, `image`,
or an absolute host path. A project value overrides the `config.yml` value.
Recreate existing task containers to apply a change.

Podman older than 5.4 has no `--hosts-file` flag. On those releases terok
omits the flag, prints a notice, and the task copies the host's file.

---

## Shared Memory (`run.shm_size`)

Set the size of `/dev/shm` for each task container in `project.yml`:

```yaml
run:
  shm_size: 2g
```

Set the same key in `config.yml` to supply a default for all projects.
The project value takes precedence. If neither file sets a size, terok
omits `--shm-size` and Podman uses its own default.

Use a size such as `512m` or `2g`, a byte count, or `0` for no limit.
Recreate existing task containers to apply a change.

---

## Custom Podman Flags (`run.podman_args`)

An expert escape hatch for launch flags terok has no dedicated knob
for — extra env vars, `--add-host` entries, port publishing, ulimits:

```yaml
run:
  podman_args:
    - "-e"
    - "HTTPS_PROXY=http://host.containers.internal:8118"
    - "--add-host"
    - "my.model.example:10.0.0.5"
```

The list is appended verbatim to `podman run` — you own the pieces.
Two guard rails, enforced when `project.yml` is parsed *and* again at
launch:

- **Sandbox-managed flags are rejected** (`--network`, `--name`,
  `--cap-add`, `--userns`, `--annotation`, …, and volume mounts that
  would shadow terok's `/run/terok/` sockets) — they would silently
  fight the launch assembly terok performs.  Capability grants go
  through curated knobs like `run.perf` instead.
- **Isolation-weakening flags are rejected** (`--privileged`,
  `--security-opt`) — those invalidate the shield/supervisor
  assumptions and will only ever arrive as vetted, typed features.

---

## Tips

- **Show resolved paths:** `terok config paths`
- **Where credentials live:** `~/.local/share/terok/vault` (or `/var/lib/terok/vault` if root; override with `credentials.dir` in config.yml or `TEROK_VAULT_DIR`)
- **Shared directories:** See [shared-dirs.md](shared-dirs.md)
- **Security modes:** See [git-gate-and-security-modes.md](git-gate-and-security-modes.md)
- **A task cannot reach a host:** `terok shield promote <project> <task>`
  reviews what the egress firewall refused (or, under `shield down`, would
  have) and moves what the task needed into policy — see
  [Promoting What a Task Needed](shield-security.md#promoting-what-a-task-needed)
- **A task needs a host on your own network:** list it in the project's
  `shield.allow`, as `host` or `host:port` — see
  [Per-Project Allow and Break-Glass Override](shield-security.md#per-project-allow-and-break-glass-override)
- **A shield edit in `project.yml` should reach a running task:**
  `terok shield reload <project> <task>` applies it without a restart, and
  `terok shield rules <project> <task>` shows the ruleset in force — see
  [Reloading the Policy of a Running Task](shield-security.md#reloading-the-policy-of-a-running-task)
- **Too many Allow/Deny prompts:** `services.clearance: mute` (or `off`), per
  project or in `config.yml`, stops asking while the firewall keeps refusing
  — see [Muting the Prompts](shield-security.md#muting-the-prompts-not-the-shield)
- **Copying text from the terminal:** TUI and tmux can intercept mouse
  events, preventing normal text selection from reaching the clipboard.
  Hold **Shift** while selecting, then **Shift+Ctrl+C** to copy.

---

## FAQ

### Where are templates and scripts stored?

Loaded from Python package resources bundled with the wheel (under `terok/resources/`). The application never reads from `/usr/share`.
