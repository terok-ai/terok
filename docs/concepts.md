# Concepts

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

This page explains the core ideas behind terok — why containerized agents
exist, what problems they solve, and how terok's architecture maps to
real-world workflows.

---

## The Problem: Agents Need Access, Access Creates Risk

AI coding agents need to read code, run tools, install packages, and push
commits. Giving an agent direct access to your machine is the fastest way
to get work done — but it is also the fastest way to lose control:

- The agent can read and exfiltrate secrets (SSH keys, API tokens, cloud
  credentials) from the host filesystem.
- A prompt-injection attack can turn the agent into an attacker with full
  access to your network.
- A misunderstood instruction can delete files, force-push branches, or
  modify system configuration.
- Multiple agents working in parallel can step on each other's changes.

The alternative — copy-pasting code back and forth in a chat window — is
safe but painfully slow, and the agent cannot run tests, lint, or interact
with the real development environment.

terok exists in the space between these two extremes.

---

## The Spectrum of Agent Autonomy

There is no single "right" level of agent access. The appropriate level
depends on how much you trust the agent, the sensitivity of the codebase,
and how much friction you are willing to tolerate.

```mermaid
graph LR
    A["<b>Chat Window</b><br/>Copy-paste snippets<br/>Agent sees nothing"] --- B["<b>Restricted Agent</b><br/>Read-only access<br/>No network, no push"] --- C["<b>Gatekeeping mode</b><br/>Full workspace<br/>Pushes to gate only"] --- D["<b>Online mode</b><br/>Full workspace<br/>Pushes to upstream"] --- E["<b>Unrestricted Local</b><br/>Full machine access<br/>Your SSH keys"]

```

| Level | Agent can | Agent cannot | Use case |
|-------|-----------|-------------|----------|
| **Chat window** | Read pasted snippets | See files, run tools, push code | Quick questions, small edits |
| **Restricted** | Read code, run tests | Write to git, access network | Code review, analysis |
| **Gatekeeping** (terok default) | Edit code, push to gate | Push to upstream, access arbitrary hosts | Autonomous development with human review |
| **Online** | Edit code, push to upstream | Escape the container | Trusted agents, CI-like workflows |
| **Unrestricted local** | Everything on the machine | Nothing is off-limits | Dangerous — no isolation at all |

terok provides the **gatekeeping** and **online** modes, with configurable
options to tune the exact trade-off within each.

---

## Architecture Overview

terok sits on top of a stack of sibling packages:

- **terok** — orchestration and instrumentation: project/task lifecycle,
  agent configuration, instructions, CLI and TUI.
- **[terok-executor](https://github.com/terok-ai/terok-executor)** —
  per-task agent runner, image factory, auth flows.
- **[terok-sandbox](https://github.com/terok-ai/terok-sandbox)** — hardened
  container runtime: Podman lifecycle, egress firewall (via
  [terok-shield](https://github.com/terok-ai/terok-shield)), gated git
  access, credential vault and SSH key provisioning; live allow/deny
  prompts come from
  [terok-clearance](https://github.com/terok-ai/terok-clearance).

The arrows show how code flows between components:

```mermaid
graph TD
    UPSTREAM["Upstream (GitHub / GitLab)"]

    UPSTREAM -- "sync (SSH)" --> GATE
    GATE -- "promote (human)" --> UPSTREAM

    subgraph HOST [Host Machine]
        TEROK["terok — CLI + TUI<br/><i>orchestration &amp; instrumentation</i>"]

        subgraph SANDBOX ["terok-sandbox (hardened runtime)"]
            GATE["Git Gate (bare mirror)"]
            SHIELD["Shield (egress firewall)"]
            SSH["SSH key provisioning"]
        end

        SHARED["Shared Dirs (credentials)"]
        TEROK --> SANDBOX
    end

    GATE -- "clone (HTTP)" --> TASK_A
    GATE -- "clone (HTTP)" --> TASK_B
    TASK_A -- "push" --> GATE
    TASK_B -- "push" --> GATE
    SHIELD -. "nftables" .-> TASK_A
    SHIELD -. "nftables" .-> TASK_B
    SHARED -. "mount" .-> TASK_A
    SHARED -. "mount" .-> TASK_B

    TASK_A["Task Container A<br/><i>Agent + /workspace</i>"]
    TASK_B["Task Container B<br/><i>Agent + /workspace</i>"]
```

---

## Core Concepts

### Projects

A **project** is a configuration that optionally maps to an upstream
git repository. It defines:

- The upstream URL and default branch (both optional — a project
  without an upstream is a valid, local-only workspace)
- The security mode (online or gatekeeping)
- Whether the host-side git gate runs (`gate.enabled`, default `true`)
- SSH key configuration
- Agent settings (provider, model, instructions)
- Shield allowlists

Projects are stored as YAML files under
`~/.config/terok/projects/<id>/project.yml`. A project can have many tasks
running simultaneously, all against the same upstream repo (or the same
local-only gate when no upstream is configured).

### Tasks

A **task** is a single unit of work inside a project. Each task gets:

- Its own **Podman container** — fully isolated from other tasks
- Its own **workspace directory** — a fresh clone of the repo,
  checked out at the project's configured branch

The starting branch is configured per project (not per task). All tasks
in a project begin at the same branch — agents typically create their
own feature branches from there, but this is a convention, not an
enforcement.
See [#295](https://github.com/terok-ai/terok/issues/295) for planned
per-task branch selection.

Tasks are the primary unit of lifecycle management: you create, start,
stop, follow up on, and archive tasks.

### Task Workspace

The workspace is the task's private copy of the codebase, mounted at
`/workspace` inside the container. On the host it lives at:

```text
~/.local/share/terok/sandbox-live/tasks/<project>/<task_id>/workspace-dangerous/
```

The `-dangerous` suffix is a deliberate reminder: this directory contains
whatever the agent produces, which may include malicious content. The
container has full read-write access to its own workspace, but cannot see
other tasks' workspaces.

---

## The Git Gate

The **git gate** is a host-side bare git repository managed by terok.
When a project has an upstream configured, the gate mirrors it and
sits between the containers and the real remote — acting as either a
performance accelerator (online mode) or a security checkpoint
(gatekeeping mode).  Without an upstream, the gate is a remoteless
local repo the container can still push to.  The gate can also be
turned off entirely via `gate.enabled: false` in project.yml; see
[Git Gate and Security Modes](git-gate-and-security-modes.md#disabling-the-gate-gateenabled).

### How code flows through the gate

```mermaid
sequenceDiagram
    participant U as Upstream<br/>(GitHub)
    participant G as Git Gate<br/>(host mirror)
    participant T as Task Container<br/>(/workspace)
    participant H as Human<br/>(reviewer)

    Note over U,G: Initial sync (terok project gate-sync)
    U->>G: git clone --mirror (SSH)

    Note over G,T: Task creation
    G->>T: git clone (HTTP, fast local)

    Note over T: Agent works...
    T->>T: edit, commit, test

    Note over T,G: Agent pushes (gatekeeping)
    T->>G: git push origin feature-branch

    Note over G,H: Human review
    H->>G: inspect changes (git log, diff)
    H->>U: git push upstream feature-branch
```

### Gate in online mode

In online mode, the gate is optional. When present, it speeds up the
initial clone (local HTTP is faster than fetching from GitHub), but the
container's `origin` remote is repointed to upstream after cloning. The
agent pushes directly to GitHub.

### Gate in gatekeeping mode

In gatekeeping mode, the gate is the **only** remote the container can
push to. The container's `origin` points to the gate server's HTTP
endpoint. All changes must pass through human review before reaching
upstream.

!!! tip "The gate is not a hard barrier"
    The gate controls which remote is configured as `origin`. It does not
    physically prevent the agent from adding other remotes. To enforce
    the boundary, combine the gate with the **shield** (egress firewall)
    to block outbound network access.

---

## Security Modes

### Online mode

```mermaid
graph LR
    T["Task Container"] -- "push (SSH)" --> U["Upstream<br/>GitHub"]
    G["Git Gate"] -. "clone seed<br/>(optional)" .-> T
    U -- "sync" --> G

```

- Container has SSH access via the vault's SSH signer
- Agent can push branches directly to upstream
- Gate is a performance optimisation only
- Security relies on upstream branch protections and deploy-key scoping
- No human review checkpoint

**Use when:** you trust the agent, the deploy key has limited permissions,
and upstream has branch protection rules.

### Gatekeeping mode

```mermaid
graph LR
    T["Task Container"] -- "push (HTTP)" --> G["Git Gate"]
    G -. "promote<br/>(human)" .-> U["Upstream<br/>GitHub"]
    U -- "sync (SSH)" --> G

```

- `origin` points to the gate, so the agent's pushes land there
- Human reviews changes before promoting to upstream
- The container is served the SSH keys of the project's vault scope —
  the keys the gate syncs with — and can use them on the upstream too
- Forge logins stored in the vault (`gh`, `glab`) are brokered to the
  container as well, and the forge API can write commits and branches
  without git
- The shield does not keep the agent from the upstream: the upstream
  host is on every project's allowlist, and a new task's shield starts
  down unless `shield.down_on_task_run` is `false`

**Use when:** you want the agents' work staged on the gate for review
before you publish it.

!!! warning "A gatekeeping task can still reach the upstream"

    A task that holds a credential with write access to the upstream
    can change it past the gate: an SSH key that may push, or a forge
    token the vault brokers (a `gh` or `glab` login with write scope).
    Only a project whose tasks hold no such credential keeps them from
    changing the upstream — see
    [SSH Keys and Who Knows What](#ssh-keys-and-who-knows-what).

### Gatekeeping options

| Option | Effect |
|--------|--------|
| SSH key registered via `ssh-init` | The gate syncs with the key, and the vault signer serves it to every task of the project — private submodules need that. **Risk:** the task can use the key on the upstream too; with write access, the agent can push past the gate. |
| `gatekeeping.expose_external_remote: true` | Add the upstream as an `external` remote; `origin` still points to the gate. The remote is the project's `upstream_url` as written, so credentials embedded in that URL reach the task with it. Otherwise the remote grants no access of its own: the task fetches from it, or pushes to it, with whatever credentials it holds. |
| `gatekeeping.auto_sync` | Automatically update the gate when upstream changes are detected. |

### Mode combinations at a glance

=== "Online"

    | Configuration | Pathway | Notes |
    |:---|:---|:---|
    | **default** | `Upstream ←SSH→ Gate →HTTP→ Task →SSH→ Upstream` | Gate seeds clone, then task talks to upstream directly |
    | **no gate** | `Upstream ←SSH→ Task` | Task clones and pushes to upstream directly |

=== "Gatekeeping"

    | Configuration | Pathway | Notes |
    |:---|:---|:---|
    | **no key in the vault** (the gate syncs over HTTPS, or with your own agent via `ssh.use_personal`, and the project's vault scope holds no SSH key) | `Upstream ←SSH→ Gate ←HTTP→ Task` | Task gets no SSH key; a brokered `gh` or `glab` login still reaches the forge API, and the network reaches upstream |
    | | `Gate —human→ Upstream` | Promotion is manual |
    | **+ external remote** | `Upstream ←SSH→ Gate ←HTTP→ Task` | `origin` still points to gate |
    | | `Task —fetch→ Upstream` | The remote grants no access of its own, unless `upstream_url` embeds credentials |
    | **+ SSH key** (the gate syncs with it) | `Upstream ←SSH→ Gate ←HTTP→ Task` | `origin` still points to gate |
    | | `Task —SSH signer→ Upstream` | **Risk:** if key has push access, agent can bypass gate |

---

## SSH Keys and Who Knows What

SSH keys control access to private git repositories. terok mints a
separate key per project (`terok project ssh-init`) into the vault
credential database — there are no on-disk key files.  Keys remain on
the host and are served to containers via the vault's SSH signer.

```mermaid
graph TB
    subgraph HOST ["Host"]
        SSH["Per-project SSH key<br/><i>vault credential DB (host-only)</i>"]
        PROXY["Vault SSH Signer"]
        GATE["Git Gate"]
    end

    UPSTREAM["Upstream<br/>(GitHub)"]

    subgraph ONLINE ["Online Task"]
        AGENT_ON["Agent"]
    end

    subgraph GATEKEPT ["Gatekept Task"]
        AGENT_GK["Agent"]
    end

    SSH -- "reads key" --> PROXY
    SSH -- "used by gate sync" --> GATE
    GATE -- "SSH" --> UPSTREAM
    PROXY -. "signs via TCP" .-> AGENT_ON
    PROXY -. "signs via TCP" .-> AGENT_GK
    AGENT_ON -- "push via SSH" --> UPSTREAM
    AGENT_GK -- "push via HTTP" --> GATE

```

| Mode | Container has SSH access? | Agent can reach upstream? |
|------|----------------------|--------------------------|
| **Online** | Yes — via vault SSH signer | Yes — push via SSH |
| **Gatekeeping, no key in the vault** | No | Over the network, yes — over git it reads a public upstream at most, unless an exposed `external` remote carries credentials embedded in `upstream_url`; a brokered `gh` or `glab` login with write scope still changes the upstream through the forge API |
| **Gatekeeping + SSH key** | Yes — via vault SSH signer | Yes — wherever the key reaches, push included if the key may push |

The gate needs a key to sync with an SSH upstream. The key question is
whether the **container** also has SSH signer access — and it does whenever
the project's vault scope holds a key: the gate and the tasks share the
scope, so the key the gate syncs with is served to every task, in either
mode. To keep that key out of the tasks, let the gate sync with your own
SSH agent (`ssh.use_personal: true`) and keep keys that reach the upstream
out of the project's vault scope.

Private keys never enter the container — the vault signs on behalf of the
container, for any server the container reaches. A signature names neither
the host nor the repository, so the vault cannot restrict a key to some
repositories: whatever the key opens, the task opens.

---

## The Shield (Egress Firewall)

The **shield** is an nftables-based egress firewall provided by
[terok-shield](https://github.com/terok-ai/terok-shield) and integrated
through terok-sandbox. It restricts outbound network connections from
containers via Podman OCI hooks — rules are applied automatically when
containers start.

```mermaid
graph LR
    subgraph CONTAINER ["Task Container"]
        AGENT["Agent"]
    end

    subgraph ALLOWED ["Allowed"]
        GATE_PORT["Gate Server<br/><i>HTTP, localhost:9418</i>"]
        ALLOW["Allowlisted hosts<br/><i>github.com, pypi.org, etc.</i>"]
    end

    subgraph BLOCKED ["Blocked"]
        RANDOM["Random hosts<br/><i>evil.example.com</i>"]
        INTERNAL["Internal network<br/><i>10.0.0.0/8</i>"]
    end

    AGENT -- "✓" --> GATE_PORT
    AGENT -- "✓" --> ALLOW
    AGENT -- "✗" --> RANDOM
    AGENT -- "✗" --> INTERNAL

```

| Shield state | Outbound traffic | Audit logging | Risk |
|-------------|------------------|---------------|------|
| **Up** (deny-all) | Allowlisted only | Yes | Low |
| **Down** | Egress allowed except private ranges (`--disengage` lifts even that and the deny sets) | Yes | High |
| **Disabled** | All allowed | No | Highest |

The shield reduces exposure to:

- **Secrets exfiltration** — a compromised agent cannot send your API keys
  to an external server
- **Prompt injection surface** — the agent cannot fetch content from
  arbitrary URLs, reducing (but not eliminating) the risk of injection
  via attacker-controlled web content. This is a best-effort indirect
  measure — prompt injection can occur even via legitimate allowlisted
  sites, and reliable mitigation ultimately depends on the LLM itself
- **Internal network scanning** — RFC 1918 (IPv4) and RFC 4193 (IPv6)
  private ranges are blocked by default
- **Uncontrolled package downloads** — the agent cannot freely install
  from arbitrary registries, though this is an egress restriction, not
  a full supply-chain security solution

See the [Shield Security](shield-security.md) page for a complete
threat model.

---

## Defence in Depth

No single security layer is sufficient. terok and terok-sandbox combine
multiple independent layers, each covering different attack vectors:

```mermaid
graph TB
    subgraph L1 ["Layer 1: Container Isolation"]
        ISO["Podman rootless<br/>no-new-privileges<br/>SELinux labels<br/>User namespace mapping"]
    end

    subgraph L2 ["Layer 2: Git Gate"]
        GATE2["origin points to the gate<br/>Human review checkpoint<br/>Per-task auth tokens"]
    end

    subgraph L3 ["Layer 3: Shield"]
        SHIELD2["Egress firewall (nftables)<br/>Deny-all default<br/>Domain allowlisting<br/>Audit logging"]
    end

    subgraph L4 ["Layer 4: Credential Scoping"]
        CRED["Per-project SSH keys<br/>Keys stay on the host<br/>Deploy key permissions"]
    end

    subgraph L5 ["Layer 5: Human Review"]
        HUMAN["Gate promotion<br/>Branch protections<br/>PR review"]
    end

    L1 --> L2 --> L3 --> L4 --> L5

```

| Attack vector | Gate | Shield | Container isolation | Credential scoping |
|---------------|------|--------|--------------------|--------------------|
| Push malicious code to upstream | Only when the task holds no credential that may write | — | — | Deploy key perms |
| Exfiltrate secrets over network | — | Blocks (when up) | — | No keys mounted |
| Escape to host filesystem | — | — | Blocks (rootless, namespaces) | — |
| Scan internal network | — | Blocks (RFC 1918/4193) | — | — |
| Tamper with other tasks | — | — | Blocks (separate containers) | — |
| Prompt injection via internet | — | Reduces surface (allowlist) | — | — |

---

## Shared Directories

Some configuration needs to be shared across tasks, and the tasks of one
project may share a working directory.  terok mounts these into
containers:

### Global shared directories

These are shared by **all tasks across all projects** and contain
agent settings, memories, and *phantom* credential markers:

```text
~/.local/share/terok/sandbox-live/mounts/
├── _claude-config/    → /home/dev/.claude      (Claude Code)
├── _codex-config/     → /home/dev/.codex       (Codex)
├── _vibe-config/      → /home/dev/.vibe        (Mistral Vibe)
├── _gh-config/        → /home/dev/.config/gh   (GitHub CLI)
└── ...
```

These directories persist across container restarts and task
recreation. After `terok auth <provider>`, future tasks have brokered
authenticated access via the vault — the real credentials live in the
vault DB on the host, never in these mounts. The credential file
inside each shared dir holds only a phantom marker; the token broker
swaps it for the real value at request time. The credential file is
mounted read-only into task containers so an in-container login flow
cannot replace the phantom with a real token (see issue #873).

### Per-project SSH keys

SSH keys are scoped per project and live in the vault credential
database on the host — no on-disk key files.  Each project's key is
minted by `terok project ssh-init`; private keys never leave the host,
and containers get signatures through the vault SSH signer.

### Project shared directory (`shared_dir`)

The tasks of one project can share a directory — a place where agents
working in parallel hand each other notes, plans or results:

```yaml
shared_dir: true                    # <tasks root>/_shared
# shared_dir: ~/work/myproj-shared  # or a directory of your choice
```

`true` creates `_shared` under the project's tasks root (`tasks.root`,
by default `~/.local/share/terok/sandbox-live/tasks/<project>/`).  A
string names the directory itself: `~` expands, and the path must be
absolute.  Every task of the project mounts it read-write at `/shared`,
and `TEROK_SHARED_DIR` holds that path inside the container.  Sealed
tasks do not get it.

### Task-private directories

The workspace itself is private to each task:

```text
~/.local/share/terok/sandbox-live/tasks/<project>/<task_id>/
├── workspace-dangerous/  → /workspace          (repo clone)
├── agent-config/                                (agent state)
└── shield/                                      (firewall audit logs)
```

No other task can see or modify another task's workspace.

---

## Multi-Task Parallel Work

One of terok's core use cases is running multiple agents in parallel
against the same repository. Each task starts from the same project
branch, but agents typically create their own feature branches:

```mermaid
graph TB
    GATE["Git Gate<br/><i>bare mirror of upstream</i>"]

    subgraph T1 ["Task 1: Fix auth bug"]
        A1["Claude"]
        B1["branch: fix/auth-bug"]
    end

    subgraph T2 ["Task 2: Add pagination"]
        A2["Codex"]
        B2["branch: feat/pagination"]
    end

    subgraph T3 ["Task 3: Update docs"]
        A3["Vibe"]
        B3["branch: docs/api-reference"]
    end

    GATE --> T1
    GATE --> T2
    GATE --> T3
    T1 -- "push" --> GATE
    T2 -- "push" --> GATE
    T3 -- "push" --> GATE
```

Each task:

- Runs in its own container — agents cannot interfere with each other
- Gets its own workspace — a separate clone of the same repo
- Has its own shield rules — network restrictions are per-container
- Can use a different agent provider — mix Claude, Codex, and Vibe in
  the same project

Branching is not enforced by terok — it is up to the agent to create a
feature branch. Most agents do this by convention when given a task
description.

---

## IDE and Local Development Integration

terok containers are not opaque boxes. You can interact with task
workspaces from your local IDE or terminal through the git gate:

```mermaid
sequenceDiagram
    participant IDE as Local IDE
    participant G as Git Gate<br/>(host)
    participant T as Task Container

    Note over IDE,T: You want to see what the agent did
    IDE->>G: git fetch (local, fast)
    IDE->>IDE: Review agent's branch

    Note over IDE,T: You want to collaborate
    IDE->>G: git push (your changes)
    T->>G: git pull (picks up your changes)

    Note over IDE,T: Agent is done
    T->>G: git push (final result)
    IDE->>G: git fetch
    IDE->>IDE: Review, then promote to upstream
```

The gate is a standard git repository. Any git client — your IDE,
`git` CLI, or a GUI tool — can interact with it using normal git
operations.

---

## Next Steps

- [Getting Started](usage.md) — set up your first project and run a task
- [Security Modes](git-gate-and-security-modes.md) — detailed
  online vs. gatekeeping configuration
- [Shield Security](shield-security.md) — egress firewall threat model
- [Container Layers](container-layers.md) — how container images are built
- [Shared Directories](shared-dirs.md) — volume mounts reference
