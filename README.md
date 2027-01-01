# alt-agent

*English | [中文](README.zh-CN.md)*

Let the agent you already use ask another one: for an answer, a review, or to take over a task, on this machine or on another.

For example, tell Claude Code on your laptop to give a task to Codex on your dev machine. Close the laptop, and get the result when you are back:

![Give a task to Codex on another machine, close the laptop, get the result later](docs/demo.svg)

It is a skill with a small CLI, in plain Python: no service to run, and no other app to switch to.

- **Any peer** — Codex, Claude Code, Antigravity CLI (`agy`), pi, or any other command.
- **On another machine** — over ssh; only the peer's own CLI has to be installed there.
- **In the background** — long tasks keep running; collect the reply later.
- **Follow-ups** — `--resume` continues a conversation with the same peer.
- **Read-only by default** — allow file edits or commands per round with `--mode`, and set the limit for each peer with `modes`.

## Requirements

- Python 3.11+ on Linux or macOS (on Windows, use WSL); `bash` for command profiles
- At least one peer agent CLI, installed and signed in

## Quick start

1. Install the skill:

   ```sh
   npx skills add finleylabs/alt-agent
   ```

   Or copy it into your agent's skill directory, e.g. for Claude Code:

   ```sh
   git clone https://github.com/finleylabs/alt-agent.git
   mkdir -p ~/.claude/skills && cp -r alt-agent/skills/alt-agent ~/.claude/skills/
   ```

2. Put the command on your `PATH` (adjust the path to where the skill is installed):

   ```sh
   mkdir -p ~/.local/bin && ln -sf ~/.claude/skills/alt-agent/scripts/alt-agent ~/.local/bin/alt-agent
   ```

3. Run `alt-agent config edit`, add a peer with `+ add profile`, and enable it under `selectable`. `alt-agent doctor --live` checks that it works.

4. Ask your agent to consult another model:

   ```text
   > The cache test still fails on CI. I suspect the TZ handling in src/clock.py; please consult another model.

   ● Bash(alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug)
     ⎿ [20261201-ask-a1b2c3] done  48s  profile: astra  mode: plan  label: cache-bug
       <the peer's full reply>
       tokens: gpt-6.3-astra · input 212k · output 2.1k · cached 166k (78.4%)
       rounds: 1/5
   ```

## Usage

Your agent normally runs these commands; you can run them too.

```sh
# ask, and follow up
alt-agent ask "Why does the cache test fail only on CI?" --profile astra --label cache-bug
alt-agent ask --resume cache-bug "I tried that; the failure moved to test_expiry. Thoughts?"

# review files, uncommitted changes, or a branch
alt-agent review --profile astra --goal "Check backward compatibility" plan.md --context requirements.md
alt-agent review --profile astra --goal "Find correctness bugs"
alt-agent review --profile astra --goal "Find correctness bugs" --base main

# tasks
alt-agent wait <id>        # get the result; takes several ids
alt-agent status           # recent tasks and available profiles (--all: of every session and directory)
alt-agent cancel <id>      # stop a task
alt-agent tasks            # browse tasks in the terminal
alt-agent stats            # token use

# setup
alt-agent config edit      # edit the configuration
alt-agent doctor           # check it (--live: with a real call to each profile)
```

Common options of `ask` and `review`:

| Option | |
|---|---|
| `--mode <mode>` | what the peer may do, see [below](#allowing-changes) |
| `--context <file>` | attach a file (repeatable) |
| `--wait <sec>` | how long to wait for the reply (default: 60); the task goes on after that |
| `--async` | do not wait for the reply; get it with `alt-agent wait <id>` |

`alt-agent <command> --help` lists all of them.

### Allowing changes

| `--mode` | The peer may |
|---|---|
| `plan` (default) | only read |
| `edit` | change files in the working directory |
| `auto` | change files and run commands, such as tests |
| `danger` | do anything, without a sandbox or permission checks |

```sh
alt-agent ask --profile sol --mode auto --label tz-fix "Make tests/test_clock.py independent of the time zone, and run the tests"
git diff                   # check the changes
alt-agent ask --resume tz-fix --mode auto "test_expiry still fails at UTC+14; fix that too"
```

- The mode applies to one round: pass it again with `--resume`.
- The peer edits your working tree directly. Commit your work first, and do not run two such tasks in the same directory at once.
- To limit a profile, set `modes` in it: `modes = ["plan", "edit", "auto"]` rules out `danger`.
- Claude and agy peers use your own settings, including MCP servers and the permissions you have saved.

### Peers on another machine

A codex, claude or agy peer can work on another machine over ssh, on the files there. Add the machine and a profile that uses it, by hand or in `alt-agent config edit`:

```toml
[transports.devbox]
type         = "ssh"
host         = "devbox"              # from your ssh config, or user@host; needs login by key
workdir_root = "/srv/code"           # optional: --workdir must be under it, and may be relative to it
# time_limit = "8h"                  # optional: stop --async rounds after this time
# async      = false                 # optional: no --async rounds there

[profiles.sol-devbox]
executor  = "codex"
transport = "devbox"
command   = "~/.local/bin/codex"     # path of the executor on that machine
model     = "gpt-6.2-sol"
```

```sh
alt-agent ask --profile sol-devbox --workdir my-service --mode auto "Fix the failing test in pkg/billing"
alt-agent ask --resume last --mode auto --async "Now run the whole test suite and fix what fails"
```

- `--workdir` is the directory on that machine. A new conversation needs it; `--resume` keeps it.
- Without `--async`, the round stops if the connection is lost. With it, the command returns once the round has started there, and you can disconnect (unless a `note:` says that it may not have started yet). `alt-agent wait <id>` fetches the result, which is kept there for 7 days.
- `--async` rounds have no time limit unless you set one: `--time-limit 6h`, or `time_limit` as above.
- If the machine cannot be reached, `cancel` cannot stop the peer: run it again later.
- `review` does not work there: use `ask`, and tell the peer what to review. An agy peer there supports only `plan` and `danger`.
- The machine needs sh, bash, zsh or ksh as the login shell. `alt-agent doctor` checks the rest.

### agy on Ubuntu 24.04

In `plan` and `edit`, agy runs commands only if its terminal sandbox is available, which `alt-agent doctor` tells you. Ubuntu 24.04 blocks the sandbox by default. To allow it for agy, create `/etc/apparmor.d/agy`:

```
abi <abi/4.0>,
include <tunables/global>

profile agy /home/<you>/.local/bin/agy flags=(unconfined) {
  userns,
}
```

Then run `sudo apparmor_parser -r /etc/apparmor.d/agy`.

### Agents that sandbox shell commands

If your agent runs commands in a sandbox (such as Codex or Trae), let `alt-agent` run outside it. Inside, it needs write access to `~/.alt-agent`, permission to inspect processes, and network access for the peer.

## Configuration

`alt-agent config edit` edits `~/.alt-agent/config.toml` in the terminal:

![alt-agent config edit](docs/config-edit.svg)

To edit it by hand, start from the template, [`config.example.toml`](skills/alt-agent/config.example.toml), which has examples for each kind of peer:

```sh
mkdir -p ~/.alt-agent && alt-agent config --default > ~/.alt-agent/config.toml   # overwrites an existing file
```

```toml
selectable   = ["astra"]     # profiles your agent may use
wait         = "60s"         # how long a call waits; keep it below your agent's shell timeout
record       = "full"        # lean: keep only the replies of finished tasks
retention    = { days = 30, log_max = "1MB" }   # how long task records are kept
max_rounds   = 5             # rounds per conversation
context_warn = "100KB"       # warn about larger attachments, for peers that cannot see your files

[profiles.astra]
executor = "codex"           # codex | claude | agy | command
model    = "gpt-6.2-astra"
args     = ["-c", "model_reasoning_effort=\"xhigh\""]   # extra arguments for the CLI
# modes  = ["plan"]          # optional: the modes your agent may choose
note     = "Hard analysis, rigorous review, feasibility of plans."   # tells your agent when to use this peer
```

- Changing a profile's command, model or args ends its open conversations: start a new one.
- `codex_profile = "<name>"` runs codex with its own config profile, `$CODEX_HOME/<name>.config.toml`, e.g. for another provider.
- `files = "none"` marks a peer that cannot see your files; send it what it needs with `--context`.
- Set `ALT_AGENT_HOME` to use another directory than `~/.alt-agent`.

## Token use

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

`cached` is the part of `input` read from the prompt cache, and `hit rate` its share. `--days <n>` sets the range (`0`: all records), `--profile <profile>` picks a profile, and `--json` prints exact numbers.

- `(no token count)`: use was unavailable or could not be determined reliably (e.g. a command profile, a stopped task, or ambiguous Codex usage).
- `(unknown)`: the model is not known. For Codex on another machine, set `model` in the profile.

Codex CLI 0.178.0 changed multi-turn JSON usage from cumulative snapshots to increments. Alt-agent probes the version on the execution host, including SSH, and handles both formats. If the version or a resumed session's baseline is ambiguous, token use may be omitted rather than guessed; existing records are not recalculated.

`alt-agent tasks` shows the same when you press `t`.

## Development

```sh
python3 -m unittest discover -s tests -v   # never calls a real model
```

## License

[MIT](LICENSE)
