# alt-agent

*English | [中文](README.zh-CN.md)*

Let an agent collaborate with other agents.

No new client, orchestration framework, or daemon required: ships as a self-contained skill and CLI that runs inside whichever agent you already use, calling any CLI as a peer agent.

- **Consult, review, and follow up** — `ask` questions or `review` files, plans, and code changes with optional `--context` files, and continue via `--resume` using the peer's native session.
- **Any CLI as a peer agent** — Codex, Claude Code, Antigravity CLI (`agy`), and pi are directly supported; any other local or remote CLI can be added via a custom command profile.
- **Permission per round** — read-only by default (`--mode plan`), or grant file edits and command execution per round (`edit`, `auto`, `danger`).
- **Asynchronous execution** — the peer runs in a detached background process with bounded waits (60 s by default), returning a task id if still running so the main agent can keep working and collect the reply later with `alt-agent wait <id>`.

## Requirements

- Python 3.11+
- Linux or macOS (on Windows, use WSL); `bash` for command profiles
- At least one peer agent CLI: Codex, Claude Code, Antigravity CLI (`agy`), or any other CLI set up as a command profile

## Quick start

1. Install the skill into your agent (Claude Code, Codex, or another skill-capable agent):

   Option 1: via `npx`

   ```sh
   npx skills add finleylabs/alt-agent
   ```

   Option 2: via `git clone`

   ```sh
   git clone https://github.com/finleylabs/alt-agent.git
   mkdir -p ~/.claude/skills && cp -r alt-agent/skills/alt-agent ~/.claude/skills/
   ```

   Option 3: via archive download

   ```sh
   curl -fsSL https://github.com/finleylabs/alt-agent/archive/refs/heads/main.tar.gz | tar -xz
   mkdir -p ~/.claude/skills && cp -r alt-agent-main/skills/alt-agent ~/.claude/skills/
   ```

   For options 2 and 3 with other agents, copy `skills/alt-agent` to the agent's skill directory.

2. Run `scripts/alt-agent config edit` from the installed skill directory, add at least one peer via `+ add profile`, enable it under `selectable`, and save. Optionally verify with `doctor --live`.
3. Ask your agent in conversation to consult or review with another model, or let it invoke `alt-agent` when needed.
4. The skill runs the peer agent in the background via `alt-agent` (in read-only `plan` mode unless the call grants higher permissions) and returns the reply verbatim to your session.

Example:

```text
> The cache test still fails on CI. I suspect the TZ handling in src/clock.py; please consult another model.

● Skill(alt-agent)
  ⎿ Loaded skills/alt-agent/SKILL.md

● Bash(alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug)
  ⎿ [20261201-ask-a1b2c3] done  48s  profile: astra  mode: plan  label: cache-bug
    <the peer's full reply>
    rounds: 1/5
```

## Usage

Below, `alt-agent` refers to the bundled `scripts/alt-agent` script, normally invoked by your agent; to run it directly, call that path or symlink it onto `PATH`:

```sh
mkdir -p ~/.local/bin && ln -sf ~/.claude/skills/alt-agent/scripts/alt-agent ~/.local/bin/alt-agent   # adjust the skill path to where it is installed
```

```sh
alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug
alt-agent ask --resume cache-bug "I tried that; the failure moved to test_expiry. Thoughts?"
alt-agent ask --profile sol --mode edit "Make tests/test_clock.py independent of the machine's time zone"   # may change files

alt-agent review --profile astra --goal "Check the migration plan for backward compatibility" plan.md --context requirements.md
alt-agent review --profile astra --goal "Find correctness bugs" --base main   # everything since the merge base with main
alt-agent review --profile astra --goal "Find correctness bugs"               # uncommitted changes (including untracked files)
alt-agent review --profile opus --goal "Find correctness bugs"   # another peer (alt-agent status lists them)

alt-agent wait <id>        # keep waiting (bounded; repeatable); while running, shows output file paths, sizes, and last-write times
alt-agent status           # recent tasks in your scope and available profiles
alt-agent status --all     # recent tasks across all scopes (--limit <n> for more, 0 for all)
alt-agent cancel <id>      # cancels the task and reports whether alt-agent had tried to launch the peer (it may have received the round)
alt-agent tasks           # read-only terminal task browser: conversations, replies, logs, and per-profile stats
alt-agent config           # prints the effective config (--default: built-in default)
alt-agent config edit      # interactive terminal config editor
alt-agent doctor           # checks config and executors; makes no model call
alt-agent doctor --live    # also runs a real call (and resume test when supported) for each profile in selectable
```

`ask`, `review`, and `wait` accept `--wait <seconds>`; `ask` and `review` accept `--mode plan|edit|auto|danger` (default `plan`, set per round) and `--context <file>` (repeatable). `ask -f q.md` reads the question from a file.

### Allowing file edits

`--mode edit` allows the peer agent to modify files in the working directory; `--mode auto` additionally allows it to run commands (such as tests), with higher-risk actions subject to automatic approval; `--mode danger` disables the sandbox and permission checks. The mode is set per round, so follow-ups that require write access must pass `--mode` again.

```sh
alt-agent ask --profile sol --mode auto --label tz-fix "Make tests/test_clock.py independent of the machine's time zone, and run the tests"
alt-agent wait tz-fix      # if ask exited 3 (still running): repeat while this exits 3; proceed once it exits 0
git diff                   # review the changes
alt-agent ask --resume tz-fix --mode auto "test_expiry still fails at UTC+14; fix that too"
```

- The peer edits your working tree directly rather than a copy: start from a clean tree or a commit, review the result with `git diff`, and discard unwanted changes.
- Do not run two write-enabled tasks in the same directory concurrently.
- Each executor enforces the mode through its own permission settings (a Claude peer loads your full Claude Code setup, including `CLAUDE.md`, skills, MCP, and hooks; an agy peer gets session-only agy settings, see below); a command profile enforces modes only to the extent its underlying command supports them (`alt-agent status` lists supported modes).

### Antigravity CLI (`agy`) peers

alt-agent sets every agy round's mode with session-only settings (`--settings`, never saved), laid over a `--settings` given in the profile's `args`; they replace your saved values of the same settings (such as `toolPermission` or a saved Agent Mode) for that round. agy has no tool of its own to list directories or search files, so what `plan` and `edit` can do depends on agy's terminal sandbox, which alt-agent checks when it submits each round:

| `--mode` | with agy's terminal sandbox | without it |
|---|---|---|
| `plan` | any command, run in the sandbox: no network, files read-only (except temporary directories); agy's file tools cannot write | no commands; reads files with agy's file tools only |
| `edit` | as `plan`, but the working directory is writable, for commands and file tools | no commands; reads files, and edits them in the working directory and temporary directories, with agy's file tools |
| `auto` | agy's Auto mode (edits in the workspace, commands in the sandbox, others reviewed by agy) | agy's default mode (alt-agent notes it on the round) |
| `danger` | `--dangerously-skip-permissions` | the same |

- A headless agy run cannot ask for approval: a tool call that would need one ends the round with an error, keeping any changes made before it. In `plan` and `edit` that is a request to run a command outside the sandbox, or a file edit outside the working directory and temporary directories; the prompt tells the helper so. A refused action (a write in `plan`, a command without the sandbox) only returns an error to the helper, which goes on.
- Like a Claude peer, an agy peer loads your own agy setup: saved settings and permission grants, MCP servers, and plugins. Grants there apply to its rounds too; for example, a command allow rule lets agy run that command outside the sandbox when the helper asks for it, so `plan` is not read-only for that command. Adjust your agy setup if that matters to you, or give the profile its own `--gemini_dir` (signed in once) to start from a clean one.
- The sandbox needs unprivileged user namespaces. Ubuntu 24.04 restricts them by default (an option since 23.10); rather than lifting the restriction for every program, grant them to agy with an AppArmor profile, for example `/etc/apparmor.d/agy`:

  ```
  abi <abi/4.0>,
  include <tunables/global>

  profile agy /home/<you>/.local/bin/agy flags=(unconfined) {
    userns,
  }
  ```

  then load it with `sudo apparmor_parser -r /etc/apparmor.d/agy`. `alt-agent doctor` reports whether the sandbox is available and whether agy is signed in.
- agy's model ids name their effort (`gemini-4-neon-high`), or take it from `--effort` with the base id (`model = "gemini-4-neon"`, `args = ["--effort", "high"]`), not both; `alt-agent config edit` lists the base models with their efforts.
- If agy is signed in under another home directory than the one alt-agent runs with, add `"--gemini_dir", "<that home>/.gemini"` to the profile's `args`. A `--settings` file in `args` must be given by absolute path. Arguments that set what alt-agent sets for each round, or widen the workspace (`--mode`, `--conversation`, `--add-dir`, `--project`, ...), are refused.

### Agents that sandbox shell commands

alt-agent stores task records and locks in `~/.alt-agent` (or `$ALT_AGENT_HOME`) and supervises its background process by inspecting processes. If your agent runs shell commands in a sandbox (such as Codex or Trae), both requirements must be met: write access to the data directory (or point `ALT_AGENT_HOME` to a writable directory and place `config.toml` there) and permission to inspect processes; if the sandbox blocks process inspection, approve alt-agent to run outside the sandbox, otherwise it refuses (exit 2) with an explanation. Child processes started by alt-agent typically inherit the sandbox, so the peer also needs network access for its model's API.

## Configuration

Configuration lives at `~/.alt-agent/config.toml` (or `$ALT_AGENT_HOME/config.toml` when `ALT_AGENT_HOME` is set). At least one profile must be enabled before use: configure interactively with `alt-agent config edit`, or generate the initial template and edit it manually (identical to [`config.example.toml`](skills/alt-agent/config.example.toml), which documents example profiles and settings):

```sh
mkdir -p ~/.alt-agent && alt-agent config --default > ~/.alt-agent/config.toml   # initial setup only (overwrites an existing file)
```

```toml
selectable = ["astra"]       # profiles the main agent may pick with --profile; every new conversation names one
wait       = "60s"           # longest single wait; keep it below the main agent's shell timeout
record     = "full"          # full | lean (lean drops the input, logs, and raw executor output of finished tasks)
retention  = { days = 30, log_max = "1MB" }
max_rounds = 5               # max rounds per conversation (first call + resumes)

[profiles.astra]             # the astra example, uncommented
executor = "codex"
model    = "gpt-6.2-astra"
args     = ["-c", "model_reasoning_effort=\"xhigh\""]   # extra native args
note     = "Hard analysis, rigorous review, feasibility of plans. E.g. finding subtle bugs in a patch, checking a technical argument, finding where a design could fail. Speed: slow. Capability: highest. Rule-following: high."
```

### `alt-agent config edit`

An inline terminal config editor rendered directly below your prompt for managing profiles, models, reasoning effort, `selectable`, and global settings. It previews highlighted changes and validates the config before saving, while preserving existing comments and formatting.

![alt-agent config edit](docs/config-edit.svg)

### `alt-agent tasks`

A read-only, full-screen task browser for the terminal (run it over SSH like any other command; no port is opened). It lists conversations across all scopes, with running and failed ones pinned to the top and a preview of the selected one; opening a conversation shows each round's reply, prompt, log, and details. Press `t` for per-profile statistics: rounds, outcomes, median and p90 duration, and token use with the share served from the prompt cache. Token use is recorded in each task's `meta.json` (so it survives `record = "lean"`) for Codex, Claude, and agy peers (for a Claude follow-up round, only the main agent loop: its subagents are not counted); command profiles report none. The browser only reads: a running task whose background process is gone, or a task whose processes have not been confirmed to exit, is listed under needs attention, and `alt-agent status <id>` or `alt-agent cancel <id>` settles it.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Tests run `tests/fake-executor` through a `command` profile (and `tests/fake-agy` through an agy profile) and never call a real model; guards `codex` and `agy` first on `PATH` fail any accidental real call.

## License

[MIT](LICENSE)
