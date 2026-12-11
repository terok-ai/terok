# Git Gate and Security Modes

> [!WARNING]
> This documentation was written by an AI agent and might be inaccurate.

The **git gate** is a host-side bare git repository managed by
[terok-sandbox](https://github.com/terok-ai/terok-sandbox).  When a
project has an upstream configured, the gate mirrors it; without one,
it initialises as a remoteless bare repo the container can still push
to.  The gate serves two purposes depending on the project's security
mode:

- **Online mode** — a local `gate` remote for checkpoint branches and a faster clone source; `origin` remains upstream
- **Gatekeeping mode** — the default git origin for containers, directing agent pushes to the gate instead of upstream

Both modes can be paired with the `gate.enabled` knob; see
[Disabling the gate](#disabling-the-gate-gateenabled) below.

## Three Layers: Upstream → Gate → Tasks

```text
Upstream (GitHub, GitLab, etc.)
       │
       ▼
Local gate (host-side bare mirror; `terok project gate-path <project>` prints it)
       │
       ▼
Task working copy (/workspace inside container)
```

Containers reach the gate as `http://localhost:9418/<project>.git`: a
per-container gate server runs inside the host-side supervisor, validates
the per-task `TEROK_GATE_TOKEN`, and an in-container `socat` bridge
forwards `localhost:9418` to it.  Host tools skip the HTTP gate entirely
and read the mirror clone directly from the printed path.

Each new task gets one attempt to populate an empty workspace, from a
prepared clone cache or by cloning. If Git cannot reach the source, the
task can still start. Clone manually inside the task when connectivity
returns, or create a new task for a fresh checkout.

Restart and recreation never reset, clean or re-clone a task workspace.
Startup can update configured remote URLs and fetch remote-tracking refs.
Switching security modes or rotating a gate token changes routing, not the
checked-out branch, local commits or files. Reconcile divergent branches
inside the task.

---

## Online Mode

The agent behaves like a normal developer:

- `CODE_REPO` points to the **upstream URL**
- Container can push branches directly to upstream
- With a local gate, push work in progress to a separate branch with
  `git push gate HEAD:refs/heads/wip/my-change` without publishing it upstream.
  The gate can also seed the initial clone.
- Security relies on normal upstream auth (deploy key permissions, branch protections), not the gate

## Gatekeeping Mode

Agent pushes are **directed to the gate** rather than upstream:

- `CODE_REPO` = the gate's in-container endpoint (`http://localhost:9418/<project>.git`, token-authenticated)
- The container's default `origin` points to the gate, not upstream
- Humans review and promote changes from the gate to upstream

!!! warning "What the gate does and does not guarantee"

    The gate controls which remote is configured as `origin`. It does
    **not** keep the agent from the upstream:

    - **The network reaches the upstream.**  The upstream host is on
      every project's shield allowlist, in gatekeeping mode too, and a
      new task's shield starts down unless `shield.down_on_task_run` is
      `false`.
    - **Every SSH key of the project's vault scope is served to its
      tasks** — the key the gate syncs with included.  A signature
      names neither the host nor the repository, so the vault cannot
      limit a key to some repositories: whatever the key opens, the
      task opens, the real upstream included.
    - **Forge logins reach the forge API.**  A `gh` or `glab` login
      stored in the vault is brokered to the project's tasks, in
      gatekeeping mode too.  With write scope, the API writes commits
      and branches without git.

    The gate stops a change to the upstream only when the task holds no
    credential with write access to it: no SSH key that may push, and
    no brokered forge token with write scope.  To keep the gate's own
    key out of the tasks, let the gate sync with your SSH agent
    (`ssh.use_personal: true`) and keep keys that reach the upstream
    out of the project's vault scope.

### Options

**SSH agent access** (when an SSH key is registered via `terok project ssh-init`):
The vault's SSH signer serves the project's keys to its tasks in gatekeeping mode too — the same keys the gate syncs with. Useful for repos with private submodules. Ensure no served key has write access to upstream — otherwise the agent can push to upstream past the gate.

**External remote** (`gatekeeping.expose_external_remote: true`):
Add the upstream URL as a remote named `external` in the container's git config. This is "relaxed gatekeeping" — the agent can see and interact with upstream, but `origin` still points to the gate. The remote is the project's `upstream_url` as written: credentials embedded in that URL reach the task with it. Use this when the agent needs to pull from upstream but you still want pushes to go through human review via the gate.

**Upstream polling** (`gatekeeping.upstream_polling`):
TUI periodically checks if upstream has new commits using `git ls-remote` (cheap, refs only). Shows a notification when the gate is behind.

```yaml
gatekeeping:
  upstream_polling:
    enabled: true           # default: true
    interval_minutes: 5     # default: 5
```

**Review-lag warning** (`gatekeeping.review_lag`):
Warns when a gate branch is *ahead of an open MR/PR* on the forge — the "forgot to push the gate after CodeRabbit started reviewing" failure. An open MR whose source branch matches a gate branch is the "external review started" signal; before the MR exists, gate-ahead is the normal local-review state and stays silent. Runs on the upstream-polling cadence through the operator's own `gh`/`glab` login (read-only; the check runs on the host), and re-checks immediately when an agent pushes — the gate's `post-receive` hook writes a marker the TUI watches, so a push made while an MR is open surfaces the warning within seconds rather than at the next poll tick.

Warnings surface in the TUI project panel and — with `surface_in_tasks` — in each task's `~/.terok/review-status` file, which the container tmux status line displays (level-triggered: the mark stays until the gate is pushed) and the agent itself can read.

```yaml
gatekeeping:
  review_lag:
    enabled: true           # default: true
    surface_in_tasks: true  # default: true
```

Behind the warning sits the gate's recovery layer: every destructive agent update (force-push, delete) leaves a named backup under `refs/terok/backup/<branch>/…` (a backup the push hook cannot write only warns), expired after the gate's `backup_retention_days` (default 30), with the always-on reflog (`gc.reflogExpire`, 90 days) as the unnamed last resort for the branches that still exist: git deletes a branch's reflog together with the branch.

**Auto-sync** (`gatekeeping.auto_sync`):
Automatically sync gate branches when upstream changes are detected. Opt-in (default: disabled).

```yaml
gatekeeping:
  auto_sync:
    enabled: false
    branches:
      - main
      - dev
```

---

## Gate Lifecycle

1. `terok project ssh-init <project>` — generate a per-project SSH key (optional for public HTTPS repos). The key is only useful if the user registers it as a deploy key on the upstream remote.
2. `terok project gate-sync <project>` — initialize or update the gate mirror (`--force-reinit` to recreate)
3. Run tasks — online containers clone from gate then talk to upstream; gatekeeping containers use the gate as their default origin

---

## Configuration Example

```yaml
project:
  name: "myproject"
  security_class: "gatekeeping"

git:
  upstream_url: "git@github.com:org/repo.git"
  default_branch: "main"

gatekeeping:
  expose_external_remote: true

  upstream_polling:
    enabled: true
    interval_minutes: 5

  auto_sync:
    enabled: false
    branches:
      - main
```

---

## Mental Model

| Mode | Container's default origin | Gate role |
|------|---------------------------|-----------|
| **Online** | Upstream directly | Optional checkpoint remote and clone source |
| **Gatekeeping** | Gate | Review checkpoint — agent pushes to gate, humans promote to upstream |
| **Relaxed gatekeeping** | Gate (+ upstream as `external` remote) | Review checkpoint with upstream visibility |

!!! tip "Defence in depth"

    The gate works best as one layer in a defence-in-depth strategy:
    gate (push destination control) + shield (egress firewall).
    No single layer is sufficient on its own.

---

## Disabling the gate (`gate.enabled`)

The gate is an independent knob from `security_class`.  Set
`gate.enabled: false` in project.yml to stop terok from running a
host-side mirror at all — the container then fetches directly from
upstream via its own network path.  Useful when the host has no path
to the remote (firewall blocking SSH, corporate proxy) but the
container does, or when you simply don't want the host keeping a
local mirror.

```yaml
project:
  name: cp2k
  security_class: online
git:
  upstream_url: git@github.com:user/cp2k.git
gate:
  enabled: false        # host never touches the remote
```

### Four combinations

`gate.enabled` and `upstream_url` are orthogonal:

| `gate.enabled` | `upstream_url` | Behaviour |
|---|---|---|
| `true` (default) | set | Host mirrors upstream; container clones from the mirror.  Default, matches the table above. |
| `true` | absent | Host initialises a remoteless bare gate; the container still gets a remote to push to.  Local-only scratch projects. |
| `false` | set | Host never touches the remote; the container fetches directly from upstream.  Escape hatch for host-side network restrictions. |
| `false` | absent | No git plumbing at all; container workspace starts empty. |

### Collapse when upstream is absent

When `upstream_url` is absent there is nothing to promote beyond the
gate, and both `security_class` values are accepted.  They are not quite
identical in practice, though: `gatekeeping` sets `CODE_REPO` to the gate
so the container clones from it, while `online` leaves `CODE_REPO` unset
and the workspace starts empty.  Use `gatekeeping` for local-only scratch
projects that should push to the gate.

### Adding an upstream later

A project with the gate enabled (the default) can start without an
upstream and get one later.  Until then its history lives on the gate.

1. Create the repository on the forge.  Keep it empty: a first commit
   made there (a README, a licence) shares no history with the
   branches on the gate.
2. Set `git.upstream_url` in `project.yml`.  For an SSH URL, run
   `terok project ssh-init <project>` and register the key on the forge.
   An online project needs write access for this key, because its
   tasks push with it.  Keep the key read-only for a gatekeeping
   project: with write access, a task could push past the gate.
3. Run `terok project gate-sync <project>`.  The gate adopts the
   upstream.  It reports the branches that the upstream lacks as
   *gate-only* and changes none of them.  A branch that the upstream
   also has follows the usual sync rules: a fast-forward is applied,
   and any other difference becomes a pending change.  If the sync
   reports a dangling gate HEAD, set `git.default_branch` to a branch
   that the gate has and sync again.
4. Publish the branches.  In gatekeeping mode, push them to the upstream
   from the host with your own credentials, for example from a clone of
   the gate (`terok project gate-path <project>` prints its URL).  In
   online mode, a task can push them: its `origin` is the upstream.  A
   new task holds only the branch it starts on; `git fetch gate` brings
   the other gate-only branches from its `gate` remote.

A branch follows the upstream from the first sync after the upstream
has it.  Until then the gate keeps the branch and never proposes it for
deletion.

The same step applies when the upstream moves.  Change
`git.upstream_url` and sync: the gate then fetches from the new URL.  A
branch that came from the old upstream and that the new one lacks
becomes a pending change, which needs your confirmation like any other.
A gate-only branch stays gate-only.

A project with `gate.enabled: false` has no gate to adopt.  Set
`git.upstream_url`, and its new tasks clone from the upstream directly.

### Incoherent combination (rejected)

`security_class: gatekeeping` with `gate.enabled: false` is rejected
at project-load time.  Gatekeeping *is* the gate-enforced mode — so
disabling the gate in that mode is self-contradictory.  Either set
`security_class: online` to drop the gate, or keep `gate.enabled: true`.
