# alt-agent

*English | [中文](README.zh-CN.md)*

Let an agent collaborate with other agents.

No new client, orchestration framework, or daemon required: ships as a self-contained skill and CLI that runs inside whichever agent you already use, calling any CLI as a peer agent.

- **Consult, review, and follow up** — `ask` questions or `review` files, plans, and code changes with optional `--context` files, and continue via `--resume` using the peer's native session.
- **Any CLI as a peer agent** — Codex, Claude Code, Antigravity CLI (`agy`), and pi are directly supported; any other local or remote CLI can be added via a custom command profile (mark one that cannot see local files with `files = "none"`).
- **Permission per round** — read-only by default (`--mode plan`), or grant file edits and command execution per round (`edit`, `auto`, `danger`).
- **Asynchronous execution** — the peer runs in a detached background process with bounded waits (60 s by default), returning a task id if still running so the main agent can keep working and collect the reply later with `alt-agent wait <id>`. With `--async`, a call returns the task id at once, and a round on another machine runs there without a connection.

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
    tokens: gpt-6.3-astra · input 212k · output 2.1k · cached 166k (78.4%)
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
alt-agent wait <id> <id>   # several tasks: each result is printed once it is there
alt-agent status           # recent tasks in your scope and available profiles
alt-agent status --all     # recent tasks across all scopes (--limit <n> for more, 0 for all)
alt-agent cancel <id>      # cancels the task and reports whether alt-agent had tried to launch the peer (it may have received the round)
alt-agent stats            # token use per profile and model (last 30 days; --days <n>, --profile <profile>, --json)
alt-agent tasks           # read-only terminal task browser: conversations, replies, logs, and stats per profile and model
alt-agent config           # prints the effective config (--default: built-in default)
alt-agent config edit      # interactive terminal config editor
alt-agent doctor           # checks config and executors; makes no model call
alt-agent doctor --live    # also runs a real call (and resume test when supported) for each profile in selectable
alt-agent doctor --live --profile astra   # only that profile (--profile is repeatable, also without --live)
alt-agent <command> --help                # a command's options
```

`ask`, `review`, and `wait` accept `--wait <seconds>`; `ask` and `review` accept `--async` (return the task id at once and collect the result with `wait`; for a peer on another machine, also [run without a connection](#peers-on-another-machine-transports); with `--async --wait 300`, the call first waits up to 5 minutes for the result, and the round goes on if it takes longer), `--mode plan|edit|auto|danger` (default `plan`, set per round) and `--context <file>` (repeatable). `ask -f q.md` reads the question from a file.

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
- To cap what the main agent may choose for a profile, list the allowed modes: `modes = ["plan"]` (or `["plan", "edit"]`, ...) on a codex, claude, or agy profile; a command profile lists its modes in its `modes` table. Other modes are refused (exit 2) on every round, resumes included.

### Antigravity CLI (`agy`) peers

- **Enable the terminal sandbox**: in `plan` and `edit`, agy's commands run in its terminal sandbox (no network; read-only in `plan`, only the working directory writable in `edit`); without the sandbox these modes run no commands. The sandbox needs unprivileged user namespaces, which Ubuntu 24.04 restricts by default; grant them to agy alone with an AppArmor profile, for example `/etc/apparmor.d/agy`:

  ```
  abi <abi/4.0>,
  include <tunables/global>

  profile agy /home/<you>/.local/bin/agy flags=(unconfined) {
    userns,
  }
  ```

  then run `sudo apparmor_parser -r /etc/apparmor.d/agy`. `alt-agent doctor` reports whether the sandbox is available.
- **Your agy setup applies**: like a Claude peer, agy loads your saved settings, permission grants, MCP servers, and plugins, and its grants apply to every round (for example, a command you allowed can run outside the sandbox in `plan`). For a clean setup, give the profile its own `--gemini_dir` and sign in there once.

### Peers on another machine (transports)

A codex, claude or agy peer can work on another machine, on the files there: for example a development server where the code builds and its tests run. A `[transports.<name>]` table says how to reach it (ssh), and a profile with `transport = "<name>"` runs there (set both by hand or in `alt-agent config edit`):

```toml
[transports.devbox]
type         = "ssh"
host         = "devbox"              # a Host from your ssh config (or user@host); BatchMode is on, so set up keys
workdir_root = "/srv/code"           # optional: --workdir must lie under it, and a relative one is resolved against it
# time_limit = "8h"                  # optional: stop an --async round there after so long (none by default)

[profiles.sol-devbox]
executor  = "codex"
transport = "devbox"
command   = "~/.local/bin/codex"     # the executor on that host (a non-login shell may not have it on PATH)
model     = "gpt-6.2-sol"
modes     = ["plan", "edit", "auto"]
```

```sh
alt-agent ask --profile sol-devbox --workdir my-service --mode auto "Fix the failing test in pkg/billing and run the tests"
alt-agent ask --resume last --mode auto "Also cover the retry path"   # a resume keeps the host and directory
alt-agent ask --resume last --mode auto --async "Now run the whole test suite and fix what fails"   # runs there by itself; wait fetches the result
```

- A new conversation names its working directory there with `--workdir` (an absolute path, one under `~`, or one relative to `workdir_root`); a resume keeps it. Only `ask` (a peer there can run `git diff` itself); `review` is refused.
- An agy peer there takes `plan` (read-only, as on this machine) and `danger` (everything, unattended) only; `edit` and `auto` are refused. Its session settings go on agy's command line there, so `--settings` in `args` is refused: put your own (e.g. a proxy) in agy's settings on that host.
- Before a round, `alt-agent` checks over ssh that the directory, the executor and (with `codex_profile`) its file exist there, and refuses the round otherwise; the round script checks the profile file again just before it starts codex.
- **Stopping is confirmed.** Unless it was submitted with `--async`, a round depends on the connection. The prompt goes over ssh's stdin, followed by a heartbeat every 15 seconds, and stdin stays open while the round runs. When it closes (a cancel, or this side killed or crashed) or goes silent for 2 minutes (e.g. this machine sleeps, or the connection drops without closing), the round script stops the peer's whole process group there (TERM, then KILL). `alt-agent` then confirms over ssh that the group is gone, signalling only a group it can identify as the round's (its leader with the start time recorded, or on Linux a member carrying the round's id). If it cannot confirm (the host is unreachable, or processes there cannot be identified), the round stays pending: `cancel` reports why, a resume is refused, and `alt-agent cancel <id>` retries.
- **Rounds that run without a connection (`--async`).** With `--async`, `alt-agent` starts the round there and lets go of the connection; the output is written on that host. Nothing on this machine connects by itself after that: `alt-agent wait <id>` and `alt-agent status <id>` connect, fetch what is new since the last time, and let go again (`wait` stays connected while it waits, and reconnects if the connection drops; `--wait 0` looks once). A look takes a few seconds; if the host is slow or cannot be reached, a call may take up to about 30 seconds more than its `--wait`. So the round does not notice a dropped connection, a change of network, or this machine sleeping or restarting. It runs for as long as it needs, and a finished result is kept there for 7 days. To have it stopped after a time (counted from its start), give the round `--time-limit <time>` (e.g. `6h`; at least `1m`), or set `time_limit` in the transport for all of them (`--time-limit 0` then lifts it for one round). `async = false` in the transport allows no `--async` rounds there. Plain `alt-agent status` does not connect to them: its list shows such rounds as of the last look. While the host cannot be reached, `cancel` cannot reach the peer either: it goes on until a later `cancel` or `status` gets through. `--async` and `--time-limit` are set per round, like `--mode`.
- The host, its ssh command and options are part of the conversation: changing them ends its open conversations (renaming the transport does not). `alt-agent doctor` checks the host over ssh (the executor, its options, the codex profile file, process groups, the tools below, and whether processes there outlive the connection, as `--async` needs).
- The host needs a POSIX login shell (sh, bash, zsh, ksh), the tools `awk`, `cat`, `date`, `find`, `grep`, `head` (with `-c`), `mkdir`, `mv`, `rm`, `tr` and `wc` (`ps` too on hosts without `/proc`, and `tail` with `-c` for `--async`), and an ssh server that starts commands in a session of their own (OpenSSH does). ssh runs without a terminal (`-T`); `ssh_options` may not ask for one. Round state, and the output of `--async` rounds until it is fetched, lives in `~/.alt-agent-remote` on the host.
- Limits: processes the remote user cannot see (e.g. ones a helper started as another user through `sudo`), or that left the round's process group, are not tracked; agy runs its commands in groups of their own and ends them itself when it is stopped. Identifying a round's processes by their environment, and recognising a reboot, work on Linux hosts; elsewhere a round whose script is gone but whose processes remain is reported as not confirmed, to check by hand.

### Agents that sandbox shell commands

alt-agent stores task records and locks in `~/.alt-agent` (or `$ALT_AGENT_HOME`) and supervises its background process by inspecting processes. If your agent runs shell commands in a sandbox (such as Codex or Trae), both requirements must be met: write access to the data directory (or point `ALT_AGENT_HOME` to a writable directory and place `config.toml` there) and permission to inspect processes; if the sandbox blocks process inspection, approve alt-agent to run outside the sandbox, otherwise it refuses (exit 2) with an explanation. Child processes started by alt-agent typically inherit the sandbox, so the peer also needs network access for its model's API.

## Configuration

Configuration lives at `~/.alt-agent/config.toml` (or `$ALT_AGENT_HOME/config.toml` when `ALT_AGENT_HOME` is set). At least one profile must be enabled before use: configure interactively with `alt-agent config edit`, or generate the initial template and edit it manually (identical to [`config.example.toml`](skills/alt-agent/config.example.toml), which documents example profiles and settings):

```sh
mkdir -p ~/.alt-agent && alt-agent config --default > ~/.alt-agent/config.toml   # initial setup only (overwrites an existing file)
```

```toml
selectable   = ["astra"]     # profiles the main agent may pick with --profile; every new conversation names one
wait         = "60s"         # longest single wait; keep it below the main agent's shell timeout
record       = "full"        # full | lean (lean drops the input, logs, and raw executor output of finished tasks)
retention    = { days = 30, log_max = "1MB" }
max_rounds   = 5             # max rounds per conversation (first call + resumes)
context_warn = "100KB"       # for profiles with files = "none": a note when one round's --context attachments exceed this

[profiles.astra]             # the astra example, uncommented
executor = "codex"
model    = "gpt-6.2-astra"
args     = ["-c", "model_reasoning_effort=\"xhigh\""]   # extra native args
# modes  = ["plan"]          # optional: the modes the main agent may choose (default: all four)
note     = "Hard analysis, rigorous review, feasibility of plans. E.g. finding subtle bugs in a patch, checking a technical argument, finding where a design could fail. Speed: slow. Capability: highest. Rule-following: high."
```

Changing a profile's binary or command templates, model, `codex_profile`, or args (reasoning effort included) ends its open conversations: `alt-agent` refuses to resume them, so a changed profile, which could reach another machine, account, or provider, never receives a conversation it did not have. Taking a profile out of `selectable` ends its conversations too. `config edit` notes this when you make such a change.

A codex profile can run codex with one of codex's own config profiles (`$CODEX_HOME/<name>.config.toml`, layered over codex's base config, e.g. for another provider):

```toml
[profiles.astra-alt]
executor      = "codex"
model         = "gpt-6.2-astra"
codex_profile = "<name>"     # codex --profile <name>
```

`alt-agent` passes it before `exec`, the only place `codex exec resume` accepts it (so `args` may not set `-p`/`--profile`), and refuses a round (exit 2) while that file is missing or unreadable, since codex would silently run with its base config instead (checked again when the round starts the helper). `alt-agent doctor` checks the file.

### `alt-agent config edit`

An inline terminal config editor rendered directly below your prompt for managing profiles, models, reasoning effort, transports (other machines to run on), `selectable`, and global settings. It previews highlighted changes and validates the config before saving, while preserving existing comments and formatting.

![alt-agent config edit](docs/config-edit.svg)

### `alt-agent stats`

Token use per profile and model, across all scopes:

```text
$ alt-agent stats
last 30 days: 33 rounds in 19 conversations
profile  model              rounds  input  output  cached  hit rate
astra    gpt-6.3-astra          18  12.4M    140k   11.4M     91.8%
neon     gemini-4-neon           9   6.9M     95k    6.2M     90.1%
opus     claude-opus-5-6         6   4.2M     61k    3.7M     88.5%
         claude-haiku-5-5        2   310k    8.4k    223k     72.0%
total                           33  23.8M    304k   21.5M     90.5%
```

`cached` is the part of `input` that was served from the prompt cache, and `hit rate` its share. `--days <n>` sets the range (`0`: all records), `--profile <profile>` (repeatable) limits it to some profiles, and `--json` prints exact numbers. The same use is shown for each round in the results of `ask`, `review`, `wait`, and `status <id>` (`tokens: ...`), and in `alt-agent tasks`.

- The numbers are computed from the task records (each round's `meta.json`, also with `record = "lean"`) on the machine that submitted the rounds, so they go back as far as `retention` keeps those (30 days by default).
- The model is the one that ran, not the configured name: Claude reports the use of each model, subagents included, and agy its model; a round that used two models counts in both rows. Codex does not report it, so it is the profile's `model`, or else what Codex recorded for the session on this machine. For a Codex peer on another machine without `model` in its profile, it is shown as `(unknown)`; so are rounds from before 0.7.0, unless they ran Codex or agy with a `model` in the profile.
- Some rounds have no token count: those of command profiles, and those that were stopped before the peer reported one. On a Claude follow-up round, subagents are only counted if the round before it ended normally and its record has the totals to compare with.

### `alt-agent tasks`

A read-only, full-screen task browser for the terminal (run it over SSH like any other command; no port is opened). It lists conversations across all scopes, with running and failed ones pinned to the top and a preview of the selected one; opening a conversation shows each round's reply, prompt, log, and details. Press `t` for statistics: per profile, rounds, outcomes, median and p90 duration, and token use with the cache hit rate; and token use per model, as in [`alt-agent stats`](#alt-agent-stats). The browser only reads: a running task whose background process is gone, or a task whose processes have not been confirmed to exit, is listed under needs attention, and `alt-agent status <id>` or `alt-agent cancel <id>` settles it.

## Development

```sh
python3 -m unittest discover -s tests -v
```

Tests run `tests/fake-executor` through a `command` profile (and `tests/fake-agy` and `tests/fake-codex` through agy and codex profiles, with `tests/fake-ssh` standing in for ssh to another machine) and never call a real model; guards `codex` and `agy` first on `PATH` fail any accidental real call.

## License

[MIT](LICENSE)
