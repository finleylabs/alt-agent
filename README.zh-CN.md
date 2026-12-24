# alt-agent

*[English](README.md) | 中文*

让 Agent 与其他 Agent 协同工作。

无需切换客户端、引入编排框架或常驻服务：以自包含的 skill 与 CLI 形式直接运行在你常用的任意 Agent 中，调用任意 CLI 作为协作 Agent。

- **咨询、评审与多轮追问** — 用 `ask` 提问、用 `review` 评审文件、方案或代码变更，按需用 `--context` 传入背景，并通过 `--resume` 复用原生会话延续对话。
- **任意 CLI 接入** — 直接支持 Codex、Claude Code、Antigravity CLI（`agy`）与 pi，也支持通过自定义命令（command profile）接入其他本地或远端 CLI（看不到本机文件的用 `files = "none"` 标明）。
- **按轮授予权限** — 默认只读（`--mode plan`），也可按轮授予修改文件或执行命令的权限（`edit`、`auto`、`danger`）。
- **后台异步执行** — 协作 Agent 在独立后台进程中运行，单次等待限时（默认 60 秒），未完成则返回任务 id；主 Agent 可继续工作，稍后用 `alt-agent wait <id>` 获取结果。加上 `--async` 则立即返回任务 id，在另一台机器上运行的任务不需要保持连接。

## 环境要求

- Python 3.11+
- Linux 或 macOS（Windows 请使用 WSL）；command profile 需要 `bash`
- 至少一个可作为协作 Agent 的 CLI：Codex、Claude Code、Antigravity CLI（`agy`），或以 command profile 接入的其他 CLI

## 快速开始

1. 将 skill 安装到你的 Agent（Claude Code、Codex 或其他支持 skill 的 Agent）：

   方式一：使用 `npx`

   ```sh
   npx skills add finleylabs/alt-agent
   ```

   方式二：使用 `git clone`

   ```sh
   git clone https://github.com/finleylabs/alt-agent.git
   mkdir -p ~/.claude/skills && cp -r alt-agent/skills/alt-agent ~/.claude/skills/
   ```

   方式三：下载压缩包

   ```sh
   curl -fsSL https://github.com/finleylabs/alt-agent/archive/refs/heads/main.tar.gz | tar -xz
   mkdir -p ~/.claude/skills && cp -r alt-agent-main/skills/alt-agent ~/.claude/skills/
   ```

   方式二、三用于其他 Agent 时，将 `skills/alt-agent` 复制到该 Agent 的 skill 目录。

2. 运行 skill 目录下的 `scripts/alt-agent config edit`，通过 `+ add profile` 添加至少一个协作 Agent 并在 `selectable` 中启用，保存后可用 `doctor --live` 验证。
3. 在对话中直接让主 Agent 向另一个模型咨询或评审，或由主 Agent 在需要时自行触发。
4. skill 通过 `alt-agent` 在后台调用协作 Agent（默认为只读的 `plan` 模式，除非本次调用授予更高权限），完成后将回复原样返回当前会话。

示例：

```text
> CI 上的缓存测试仍然失败，怀疑与 src/clock.py 的时区处理有关，请咨询另一个模型。

● Skill(alt-agent)
  ⎿ Loaded skills/alt-agent/SKILL.md

● Bash(alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug)
  ⎿ [20261201-ask-a1b2c3] done  48s  profile: astra  mode: plan  label: cache-bug
    <协作 Agent 的完整回复>
    tokens: gpt-6.3-astra · input 212k · output 2.1k · cached 166k (78.4%)
    rounds: 1/5
```

## 使用方式

以下 `alt-agent` 指 skill 自带的 `scripts/alt-agent`，通常由 Agent 自动调用；如需手动运行，可直接执行该脚本或将其软链到 `PATH`：

```sh
mkdir -p ~/.local/bin && ln -sf ~/.claude/skills/alt-agent/scripts/alt-agent ~/.local/bin/alt-agent   # skill 路径按实际安装位置调整
```

```sh
alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug
alt-agent ask --resume cache-bug "I tried that; the failure moved to test_expiry. Thoughts?"
alt-agent ask --profile sol --mode edit "Make tests/test_clock.py independent of the machine's time zone"   # 允许修改文件

alt-agent review --profile astra --goal "Check the migration plan for backward compatibility" plan.md --context requirements.md
alt-agent review --profile astra --goal "Find correctness bugs" --base main   # 自 main 合并基点以来的全部变更
alt-agent review --profile astra --goal "Find correctness bugs"               # 未提交变更（含未跟踪文件）
alt-agent review --profile opus --goal "Find correctness bugs"   # 切换其他协作 Agent（可选列表见 alt-agent status）

alt-agent wait <id>        # 继续等待（单次等待有时限，可重复）；运行中显示输出文件路径、大小与最近写入时间
alt-agent wait <id> <id>   # 同时等多个任务，完成一个输出一个
alt-agent status           # 当前范围内的近期任务与可用 profile
alt-agent status --all     # 所有范围的近期任务（--limit <n> 显示更多，0 为全部）
alt-agent cancel <id>      # 取消任务，并反馈是否已尝试启动协作 Agent（若已尝试，该轮请求可能已送达）
alt-agent stats            # 按 profile 和模型统计 token 用量（默认最近 30 天；--days <n>、--profile <profile>、--json）
alt-agent tasks           # 只读的终端任务浏览器：对话、回复、日志与按 profile 和模型的统计
alt-agent config           # 输出当前生效的配置（--default：内置默认配置）
alt-agent config edit      # 在终端中交互式编辑配置
alt-agent doctor           # 检查配置和执行器，不调用模型
alt-agent doctor --live    # 额外对 selectable 中的每个 profile 发起真实调用（支持时含恢复对话测试）
alt-agent doctor --live --profile astra   # 只检查该 profile（--profile 可重复，不带 --live 时同样适用）
alt-agent <command> --help                # 查看某个命令的选项
```

`ask`、`review`、`wait` 支持 `--wait <seconds>`；`ask`、`review` 支持 `--async`（立即返回任务 id，之后用 `wait` 取结果；协作 Agent 在另一台机器上时，[不需要保持连接](#在另一台机器上运行的协作-agenttransport)；两者可以同时使用，如 `--async --wait 300` 会先等最多 5 分钟，期间完成则直接返回结果，否则返回任务 id，任务继续运行）、 `--mode plan|edit|auto|danger`（默认 `plan`，按轮指定）与 `--context <file>`（可重复）；`ask -f q.md` 从文件读取问题。

### 修改工作区文件

`--mode edit` 允许协作 Agent 修改工作目录中的文件；`--mode auto` 进一步允许其执行命令（如运行测试），较高风险的操作交由自动审批；`--mode danger` 则取消沙箱与权限检查。权限模式按轮生效，恢复对话时如需继续写入，须重新指定 `--mode`。

```sh
alt-agent ask --profile sol --mode auto --label tz-fix "Make tests/test_clock.py independent of the machine's time zone, and run the tests"
alt-agent wait tz-fix      # 若 ask 返回退出码 3（运行中），此命令返回 3 时重复执行，返回 0 后再继续
git diff                   # 检查实际变更
alt-agent ask --resume tz-fix --mode auto "test_expiry still fails at UTC+14; fix that too"
```

- 协作 Agent 直接修改当前工作区而非副本：建议从干净的工作区或独立提交开始，用 `git diff` 审查变更，不需要的修改可通过 git 回退。
- 请勿在同一工作目录中并发执行多个写入任务。
- 各执行器通过自身权限设置实施对应模式（Claude 协作 Agent 会加载完整的 Claude Code 配置，包括 `CLAUDE.md`、skills、MCP 与 hooks；agy 协作 Agent 使用仅对本次会话生效的 agy 设置，见下文）；command profile 的权限控制取决于对应命令自身的能力，可能仅支持部分模式（详见 `alt-agent status`）。
- 如需限制主 Agent 可为某个 profile 选择的模式，列出允许的模式即可：codex、claude、agy profile 写 `modes = ["plan"]`（或 `["plan", "edit"]` 等）；command profile 在其 `modes` 表中列出。其他模式在每一轮（含恢复对话）都会被拒绝（退出码 2）。

### Antigravity CLI（`agy`）协作 Agent

- **开启终端沙箱**：`plan` 与 `edit` 下 agy 的命令在它的终端沙箱中运行（无网络，`plan` 只读，`edit` 仅工作目录可写）；沙箱不可用时这两种模式不能运行命令。沙箱依赖非特权 user namespace，Ubuntu 24.04 默认限制它，可用 AppArmor profile 只为 agy 放开，例如 `/etc/apparmor.d/agy`：

  ```
  abi <abi/4.0>,
  include <tunables/global>

  profile agy /home/<你>/.local/bin/agy flags=(unconfined) {
    userns,
  }
  ```

  再执行 `sudo apparmor_parser -r /etc/apparmor.d/agy`。`alt-agent doctor` 会报告沙箱是否可用。
- **沿用你的 agy 配置**：与 Claude 协作 Agent 一样，agy 会加载你保存的设置、权限授权、MCP 服务器和插件，其中的授权同样作用于每一轮（例如放行某条命令后，`plan` 下它可在沙箱外运行）。需要干净的配置时，为 profile 指定单独的 `--gemini_dir` 并单独登录一次。

### 在另一台机器上运行的协作 Agent（transport）

codex、claude 或 agy 协作 Agent 可以在另一台机器上处理那里的文件，例如能直接编译、跑测试的开发机。`[transports.<name>]` 说明如何连接（ssh），设置了 `transport = "<name>"` 的 profile 就在那台机器上运行（两者都可以在 `alt-agent config edit` 中设置）：

```toml
[transports.devbox]
type         = "ssh"
host         = "devbox"              # ssh config 中的 Host（或 user@host）；启用了 BatchMode，需配置好密钥
workdir_root = "/srv/code"           # 可选：--workdir 必须位于其下，相对路径以它为根
# time_limit = "8h"                  # 可选：--async 任务在那边最多运行多久（默认不限）

[profiles.sol-devbox]
executor  = "codex"
transport = "devbox"
command   = "~/.local/bin/codex"     # 那台机器上的执行器（非登录 shell 的 PATH 可能找不到它）
model     = "gpt-6.2-sol"
modes     = ["plan", "edit", "auto"]
```

```sh
alt-agent ask --profile sol-devbox --workdir my-service --mode auto "Fix the failing test in pkg/billing and run the tests"
alt-agent ask --resume last --mode auto "Also cover the retry path"   # 恢复对话沿用原来的机器和目录
alt-agent ask --resume last --mode auto --async "Now run the whole test suite and fix what fails"   # 在那边独立运行，用 wait 取结果
```

- 新对话用 `--workdir` 指定那台机器上的工作目录（绝对路径、`~` 下的路径，或相对 `workdir_root` 的路径）；恢复对话沿用原目录。仅支持 `ask`（那边的 Agent 可以自己跑 `git diff`），`review` 会被拒绝。
- agy 协作 Agent 在那边只支持 `plan`（只读，与本机相同）和 `danger`（全部放行，无人值守），`edit` 和 `auto` 会被拒绝。它的会话设置直接写在那边的 agy 命令行上，因此 `args` 中不能使用 `--settings`：自己的设置（例如代理）请放在那台主机的 agy 配置中。
- 每轮开始前，`alt-agent` 会通过 ssh 检查目录、执行器以及（设置了 `codex_profile` 时）配置档文件是否存在，不满足则拒绝；该轮的远端脚本在启动 codex 前还会再检查一次配置档文件。
- **停止可以确认。** 未加 `--async` 的任务依赖连接。prompt 通过 ssh 的 stdin 发送，之后每 15 秒发送一次心跳，该轮运行期间 stdin 一直保持打开。一旦关闭（取消，或本地进程被杀、崩溃），或连续 2 分钟没有心跳（例如本机休眠，或连接断开却未关闭），远端脚本会终止协作 Agent 在那台机器上的整个进程组（先 TERM 后 KILL）。随后 `alt-agent` 再通过 ssh 确认该进程组已经结束，且只会向能确认属于本轮的进程组发信号（组长进程的启动时间与记录一致，或在 Linux 上组内有进程带有本轮的任务 ID）。若无法确认（主机不可达，或那边的进程无法识别），该轮保持待回收状态：`cancel` 会说明原因，恢复对话会被拒绝，可再次执行 `alt-agent cancel <id>` 重试。
- **不需要保持连接的任务（`--async`）。** 加上 `--async` 后，`alt-agent` 在那边启动任务后就断开连接，输出写在那台主机上。此后本机不会自动连接：只有执行 `alt-agent wait <id>` 或 `alt-agent status <id>` 时才会连上去，取回上次之后的新内容，然后断开（`wait` 等待期间保持连接，断线会重连；`--wait 0` 只看一次）。查看一次通常几秒；主机很慢或连不上时，可能比 `--wait` 指定的时间多等最多约 30 秒。因此连接断开、切换网络、本机休眠或重启都不影响它。任务默认不限时，跑完为止，结果在那边保留 7 天。如果需要到点停止（从启动算起），可以用 `--time-limit <时长>`（如 `6h`，最短 `1m`）为单轮指定，或在 transport 中设置 `time_limit` 对所有这类任务生效（此时 `--time-limit 0` 可为单轮取消限制）。在 transport 中设置 `async = false` 则不允许在那里使用 `--async`。不带 id 的 `alt-agent status` 只列出任务，不会去连这些任务，显示的是上次查看时的状态。主机不可达期间，`cancel` 同样无法送达，协作 Agent 会继续运行，直到之后某次 `cancel` 或 `status` 连上主机。`--async`、`--time-limit` 与 `--mode` 一样按轮设置。
- 主机、ssh 命令及其参数属于对话的一部分：修改后，进行中的对话即告结束（仅重命名 transport 不受影响）。`alt-agent doctor` 会通过 ssh 检查该主机（执行器、参数、codex 配置档文件、进程组、下列工具，以及那边的进程能否在连接断开后继续运行，这是 `--async` 的前提）。
- 主机需要 POSIX 登录 shell（sh、bash、zsh、ksh），以及 `awk`、`cat`、`date`、`find`、`grep`、`head`（支持 `-c`）、`mkdir`、`mv`、`rm`、`tr`、`wc`（没有 `/proc` 的主机还需要 `ps`，使用 `--async` 还需要支持 `-c` 的 `tail`），并要求 ssh 服务端为命令新建会话（OpenSSH 即是如此）。ssh 以无终端方式运行（`-T`），`ssh_options` 不能请求终端。每轮的状态，以及 `--async` 任务尚未取回的输出，保存在主机的 `~/.alt-agent-remote` 中。
- 限制：远端用户看不到的进程（例如协作 Agent 通过 `sudo` 以其他用户身份启动的进程），以及脱离该轮进程组的进程，不在跟踪范围内；agy 的命令在各自的进程组中运行，agy 被终止时会自行结束它们。按环境变量识别本轮进程、识别主机重启，仅在 Linux 主机上可用；在其他系统上，若本轮脚本已不在而其进程仍在，会报告为无法确认，需要手动检查。

### 在沙箱中执行命令的主 Agent

alt-agent 将任务记录与锁文件存放在 `~/.alt-agent`（或 `$ALT_AGENT_HOME`），并通过检查进程状态监管后台进程。若主 Agent 在沙箱中执行 shell 命令（如 Codex、Trae），需同时满足两项条件：允许写入数据目录（或将 `ALT_AGENT_HOME` 指向可写目录，并将 `config.toml` 放在其中），以及允许查询进程；若沙箱禁止进程查询，则需批准 alt-agent 在沙箱外运行，否则将拒绝执行（退出码 2）并说明原因。alt-agent 启动的子进程通常会继承该沙箱，因此协作 Agent 仍需具备访问模型 API 所需的网络权限。

## 配置

配置文件位于 `~/.alt-agent/config.toml`（若设置了 `ALT_AGENT_HOME`，则为 `$ALT_AGENT_HOME/config.toml`）。首次使用前需至少启用一个 profile：可通过 `alt-agent config edit` 交互式配置，或首次初始化时生成模板文件后手动编辑（模板与 [`config.example.toml`](skills/alt-agent/config.example.toml) 一致，内含示例 profile 与配置说明）：

```sh
mkdir -p ~/.alt-agent && alt-agent config --default > ~/.alt-agent/config.toml   # 首次初始化（会覆盖已有文件）
```

```toml
selectable   = ["astra"]     # 主 Agent 可通过 --profile 选择的 profile；每个新对话均须指定一个
wait         = "60s"         # 单次最长等待；需低于主 Agent 的 shell 超时
record       = "full"        # full | lean（lean 删除已结束任务的输入、日志与执行器输出）
retention    = { days = 30, log_max = "1MB" }
max_rounds   = 5             # 每段对话最大轮次（首轮 + 追问）
context_warn = "100KB"       # 对 files = "none" 的 profile：单轮 --context 附件超过此大小时给出提示

[profiles.astra]             # 取消注释后的 astra 示例
executor = "codex"
model    = "gpt-6.2-astra"
args     = ["-c", "model_reasoning_effort=\"xhigh\""]   # 额外原生参数
# modes  = ["plan"]          # 可选：主 Agent 可选择的模式（默认四种全部允许）
note     = "Hard analysis, rigorous review, feasibility of plans. E.g. finding subtle bugs in a patch, checking a technical argument, finding where a design could fail. Speed: slow. Capability: highest. Rule-following: high."
```

修改 profile 的可执行文件或命令模板、模型、`codex_profile` 或 args（包括推理强度）后，它进行中的对话即告结束：`alt-agent` 会拒绝恢复这些对话，以免改动后的 profile（可能指向另一台机器、另一个账号或另一个 provider）收到它此前没有参与的对话内容。将 profile 移出 `selectable` 同样会结束其对话。`config edit` 在做出此类修改时会给出提示。

codex profile 可以让 codex 使用它自己的某个配置档（`$CODEX_HOME/<name>.config.toml`，叠加在 codex 基础配置之上，例如换用另一个 provider）：

```toml
[profiles.astra-alt]
executor      = "codex"
model         = "gpt-6.2-astra"
codex_profile = "<name>"     # codex --profile <name>
```

`alt-agent` 会把它放在 `exec` 之前（`codex exec resume` 只在这个位置接受它，因此 `args` 中不能写 `-p`/`--profile`）；该文件缺失或不可读时拒绝发起该轮（退出码 2），因为 codex 会静默改用基础配置（该轮启动协作 Agent 时会再次检查）。`alt-agent doctor` 会检查该文件。

### `alt-agent config edit`

内置终端配置编辑器，直接在提示符下方打开，可交互式管理 profile、模型与推理强度、transport（在哪台机器上运行）、`selectable` 以及全局参数；保存前会高亮预览变更并校验配置，同时保留原有注释与排版。

![alt-agent config edit](docs/config-edit.svg)

### `alt-agent stats`

按 profile 和模型统计 token 用量，包含所有范围的任务：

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

`cached` 是 `input` 中命中提示缓存的 token 数，`hit rate` 是命中率（`cached` 占 `input` 的比例）。`--days <n>` 设置时间范围（`0` 为全部记录），`--profile <profile>`（可重复）只看指定的 profile，`--json` 输出精确数字。每一轮的用量也会显示在 `ask`、`review`、`wait`、`status <id>` 的结果中（`tokens: ...`），以及 `alt-agent tasks` 里。

- 数字直接由任务记录（每轮的 `meta.json`，`record = "lean"` 下也会保留）计算得出，记录在发起任务的机器上，因此能查到多久以前取决于 `retention` 的保留时间（默认 30 天）。
- 统计的是实际运行的模型，而不是配置里的名字：Claude 会报告每个模型各自的用量（含子 Agent），agy 会报告所用模型；一轮用了两个模型时，两行各计一轮。Codex 不报告模型名，因此取 profile 的 `model`，未设置时取 Codex 在本机的会话记录。Codex 在另一台机器上运行且 profile 未设置 `model` 时，显示为 `(unknown)`；0.7.0 之前的轮次也是如此，除非是 profile 设置了 `model` 的 Codex 或 agy。
- 有些轮次没有 token 数：command profile 的任务，以及在协作 Agent 报告用量之前就被停止的任务。Claude 的续聊轮只有在上一轮正常结束、且记录里有可供比较的累计值时，才会计入子 Agent。

### `alt-agent tasks`

只读的全屏终端任务浏览器（和其他命令一样经 SSH 运行即可，不开放任何端口）。列出所有范围的对话，运行中与失败的置顶，下方预览选中的对话；打开对话可查看每一轮的回复、提示、日志与详细信息。按 `t` 查看统计：各 profile 的轮数、结果、耗时中位数与 p90、token 用量和缓存命中率，以及各模型的 token 用量（同 [`alt-agent stats`](#alt-agent-stats)）。浏览器只读：后台进程已不在的运行中任务、进程未确认退出的任务会列在 needs attention 中，由 `alt-agent status <id>` 或 `alt-agent cancel <id>` 处理。

## 开发与测试

```sh
python3 -m unittest discover -s tests -v
```

测试通过 `command` profile 运行 `tests/fake-executor`（并分别通过 agy、codex profile 运行 `tests/fake-agy`、`tests/fake-codex`，用 `tests/fake-ssh` 代替连接另一台机器的 ssh），不会调用真实模型；`PATH` 最前方的守卫 `codex` 与 `agy` 会拦截任何意外的真实调用。

## 许可证

[MIT](LICENSE)
