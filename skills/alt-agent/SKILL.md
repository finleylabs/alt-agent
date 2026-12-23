---
name: alt-agent
description: >-
  Consult, get an independent review from, or hand off work to a separately
  configured peer agent or model (e.g. Codex, Claude Code, Antigravity, pi, or a
  remote CLI) via alt-agent. Use when the user wants a second opinion, another
  model's view, a cross-check, or delegation—on questions, writing, research,
  analysis, plans, documents, decisions, or code (PRs/MRs, diffs)—or when an
  independent check is warranted for high-stakes or irreversible work,
  conflicting evidence, or issues resisting repeated attempts. Not for
  routine requests you can handle directly.
---

# alt-agent

`alt-agent` sends a question, task, or review request to a separately configured peer agent. It does not forward your conversation with the user: the peer receives only what is sent in each round and whatever it accesses through its own tools and environment. On success, stdout holds a header line (`[<task id>] done ...`), the peer's reply verbatim, optional `note:` line(s) (e.g. the size of `--context` attachments, warnings, or unconfirmed process exit), and `rounds: k/N`.

## Invocation and environment

- **Bundled executable:** `scripts/alt-agent` in the directory containing this `SKILL.md` (an `alt-agent` on `PATH` may be a different version). Commands below and hints printed by `alt-agent` write plain `alt-agent` as shorthand.
- **Working directory:** works in any directory (git is not required). A new conversation launches in the current directory, or the git repository root when inside one, or in `--workdir <dir>` when given (required for a peer on another machine, where it names a directory there). A resume keeps the conversation's original working directory. Relative file paths passed as CLI arguments resolve against the caller's current directory; prompt text itself is passed verbatim without path rewriting.
- **Configuration:** profiles are user-managed in `~/.alt-agent/config.toml` (or `$ALT_AGENT_HOME/config.toml`), which controls which peers, modes, and commands may run. Without a selectable profile, `ask`, `review`, `wait`, and `status` exit 2. `config edit` opens an interactive terminal editor and `tasks` an interactive read-only task browser (both require a TTY).
- **Sandbox and depth limits:** `alt-agent` writes task records and locks under `~/.alt-agent` (or `$ALT_AGENT_HOME`) and inspects processes to supervise, cancel, and recover background processes. If data-directory writes or preflight process inspection are blocked (e.g. by an outer sandbox), `ask` and `review` exit 2 (background worker or peer identity failures exit 1). Locally spawned child processes inherit the outer sandbox, including network restrictions, and run with `ALT_AGENT_DEPTH=1`; while `ALT_AGENT_DEPTH` is non-empty, every public `alt-agent` subcommand exits 2.

## Commands

```sh
alt-agent ask ["question or task"] (--profile <profile> [--workdir <dir>] | --resume <id|label|last>) [-f q.md] [--context <file>]... [--mode <mode>] [--label <name>] [--wait <sec>]
alt-agent review [--goal "goal and constraints"] [<path>...] (--profile <profile> [--workdir <dir>] | --resume <id|label|last>) [--base <ref>] [--context <file>]... [--mode <mode>] [--label <name>] [--wait <sec>]
alt-agent wait <id|label|last> [--wait <sec>]             # wait for a task's result (no new model call, no extra round)
alt-agent status [id|label|last] [--all] [--limit <n>]    # recent tasks (20 by default; --limit 0 for all), selectable profiles (in list mode), rounds used
alt-agent cancel <id|label|last>                          # stop a running task or retry reaping leftover processes
```

- **`ask`:** sends any question, writing/analysis prompt, or task to a peer. `-f q.md` reads prompt text from a file (inline text, if any, comes first, and may be omitted when `-f` is given).
- **`--profile`:** required for every new conversation (no default; omitting it exits 2). `alt-agent status` and that refusal list selectable profiles with their supported modes, resume support, whether they cannot see local files, and notes.
- **`--context <file>`** (repeatable, for `ask` and `review`): reads each file's UTF-8 text from the local filesystem and includes its path and content in that round's prompt (stored in task records under `record = "full"`). Earlier rounds' context remains in conversation history on resume. The output notes how many files were attached and their total size; for a profile that cannot see local files, it also notes when they exceed the configured threshold (`context_warn`, 100KB by default).
- **`--mode`:** sets permissions for that round only (a resume does not inherit the previous mode; modes unsupported by a profile exit 2):
  - `plan` (default): requests read-only access (Codex `read-only` sandbox; Claude `plan` permission mode; agy runs commands in its terminal sandbox with files read-only and no network, or, where that sandbox is unavailable, runs no commands and only reads files; `command` profiles depend on their template).
  - `edit`: allows modifying files in the conversation's working directory (Codex also allows sandbox-permitted commands; agy too when its sandbox is available).
  - `auto`: allows modifying files and running commands, with higher-risk actions subject to automatic approval.
  - `danger`: disables the peer executor's own protections (Codex bypasses its sandbox and approvals; Claude passes `bypassPermissions`; agy passes `--dangerously-skip-permissions`; `command` profiles depend on their template; any outer sandbox on locally spawned processes still applies).

  Each executor enforces modes via its own settings: a Claude peer loads the user's full Claude Code setup (`CLAUDE.md`, skills, MCP, hooks), an agy peer loads the user's own agy setup (saved permission grants, MCP servers, plugins) and cannot ask for approval, so a tool call that would need one (in `plan` and `edit`, running a command outside its sandbox or editing a file outside the working directory) ends its round with an error (rerun with a higher `--mode` if the task needs it), and a `command` profile enforces a mode only as far as its command does. `alt-agent` does not isolate or lock the working directory: write-enabled peers edit files in place (no copy; in git, no branch or worktree), nothing coordinates concurrent writes across peers or with the main agent, and the CLI output does not list modified files.
- **`review`** (`--goal` is required on a new conversation; optional on `--resume`):
  - **Content review (no git required):** passing one or more `<path>` arguments (without `--base`) sends the absolute paths and types (`file`/`directory`) of those files or directories (drafts, reports, notes, code, folders).
  - **Git change review (inside a git repository):**
    - without paths: uncommitted changes against `HEAD` (staged, unstaged, and untracked; or all files if no commits yet);
    - with `--base <ref>`: all changes since the merge base of `HEAD` and `<ref>`, including uncommitted and untracked files (paths given alongside `--base` must lie in the repository and limit the scope).

  Git reviews send the repository path, scope, and (with `--base`) merge-base commit without inlining diffs. In all `review` modes, the peer reads the live files on disk at execution time (no snapshot). External URLs (e.g. PRs/MRs) can be passed in text, subject to the peer's network access and credentials.
- **Peers on another machine** (listed as `runs on <host> (needs --workdir there…; ask only)`): such a peer works on that machine's files, not yours. Start each conversation with `--workdir <dir there>` (absolute, under `~`, or relative to the root the listing shows); a resume keeps it. Use `ask`, not `review`, and say there what to look at (e.g. "review the diff against origin/main in this repository"); the peer can build and run tests there as `--mode` allows (the listing shows its modes: an agy peer there takes only `plan` and `danger`). Paths you send must be paths on that machine, and local files reach it only through `--context` or the question. If this machine sleeps or the connection drops for about two minutes, the peer there is stopped, and the round fails. If `cancel` (or `status`) reports that stopping the peer there is not confirmed, the round stays pending and cannot be resumed: run `alt-agent cancel <id>` again later, and do not assume its edits stopped.
- **Peers without access to this filesystem** (e.g. a remote peer without a shared mount, or one without tools): a profile with `files = "none"` is listed as one that cannot see local files; `alt-agent` refuses `review` for it (exit 2), since `review` expects the peer to inspect local files, and tells its peer that it cannot open your files and should say what is missing. If such a peer's profile is not marked, check its note and tell the peer yourself that it cannot open local paths (attached files still show theirs). Review with these peers through `ask`:
  - send only what is needed (with `--context` or in the question; e.g. relevant sections, or a diff without lockfiles or generated files rather than whole trees), and split large reviews by coherent scope across conversations, since a peer without tools must work through each round's material in a single reply;
  - summarize the whole scope and what was left out (for code, e.g. `git diff --stat <base>`), so the peer knows what it has not seen and can ask for specifics in its reply;
  - tell it to review only the supplied material and to mark conclusions that depend on missing material as unverified and continue rather than stop to ask; do not suggest local paths, even conditionally.

## Execution, waiting, and exit codes

- **Timing and concurrency:** rounds can take several minutes. Without `--wait`, a call waits 60s (configurable) and exits **3** if still running while the background process continues. `--wait <sec>` overrides that duration for one call (`0` checks once without waiting, exiting **3** if still running or returning the final result if already done). Multiple tasks can run concurrently via separate `--wait 0` calls.
- **Exit codes:** `0` done (`status` also exits `0` for running tasks; `cancel` exits `0` once terminated or if already final with nothing to reap); `1` failed or cancelled (`wait` on a failed/cancelled task exits `1`; `cancel` exits `1` if processes remain alive); `2` refused (reason on stderr); `3` still running.
- **Progress while running:** `wait` (when still running) and `status <id>` print `output so far (<task directory>): ...` with the sizes and last-write times (or `empty`) of `stdout.txt` and `log.txt`. Codex and agy stream JSON-lines progress to `stdout.txt`; Claude Code writes `stdout.txt` on completion by default (unless configured for streaming); `command` profiles write stdout to `stdout.txt` and stderr to `log.txt`.
- **Mid-round isolation:** there is no channel to send additional input to an active round (the first-round prompt informs the peer of this). A failed or cancelled first round creates no resumable conversation.

## Follow-ups (`--resume`)

- **References and scopes:** task ids resolve across all scopes within the same data directory (printed on every result's first line and listed by `alt-agent status --all`). Labels and `last` resolve within the current scope: the host session id if exposed, otherwise the caller's git repository root or current directory.
- **Conversation rules:** `--resume` keeps the original subcommand (`ask` or `review`; CLI messages call it "tier") and profile (`--profile` is refused on resume). Omitting `--label` keeps the previous round's label. `--resume last` selects the scope's latest task of the same subcommand. `review --resume` without `--goal` sends a placeholder referring to the previous goal, and always recomputes the review target from the current round's arguments rather than carrying over prior paths or `--base`.
- **Rounds, validity, and history:** each conversation is capped at `max_rounds` (first call plus resumes; shown in `alt-agent status`). Resuming is refused while the previous round is running or has unreaped processes (`note:` in output; `cancel <id>` retries reaping even on a `done` task), or if the profile was removed or taken out of `selectable`, its executor, binary or command templates, model, codex profile, args, or transport host changed (for a command profile, also its `modes` table), the original working directory no longer exists, or the conversation record expired. Resuming uses the executor's native session and retains prior history, which can increase input-token usage.
- **Failed or cancelled rounds:** every reserved resume round counts toward `max_rounds`, even if it fails or is cancelled. Failed/cancelled rounds end with a note indicating whether `alt-agent` had tried to launch the peer (if so, the peer may have acted on part of the round, including editing files in write modes). Later resumes inform the peer which failed or cancelled rounds since its last successful reply still have records within retention and whether launch was attempted, without resending their content.
