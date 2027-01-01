# alt-agent

*[English](README.md) | 中文*

让你正在用的 Agent 去找另一个 Agent：提问、评审，或者把任务交给它做，在本机或另一台机器上都可以。

比如，让笔记本上的 Claude Code 把任务交给开发机上的 Codex，然后合上电脑，回来再取结果：

![把任务交给另一台机器上的 Codex，合上电脑，之后再取结果](docs/demo.svg)

它是一个自带小型 CLI 的 skill，用纯 Python 写成：不用部署服务，也不用换一个应用。

- **支持任意 Agent** — Codex、Claude Code、Antigravity CLI（`agy`）、pi，或其他任何命令。
- **可以在另一台机器上运行** — 通过 ssh，那边只需要装好对应 Agent 的 CLI。
- **后台运行** — 耗时长的任务继续跑，稍后再取结果。
- **可以追问** — 用 `--resume` 和同一个 Agent 继续对话。
- **默认只读** — 需要改文件或执行命令时，用 `--mode` 按轮放开；每个 Agent 最多能做什么，用 `modes` 限定。

## 环境要求

- Python 3.11+，Linux 或 macOS（Windows 请使用 WSL）；command profile 需要 `bash`
- 至少一个已安装并登录的协作 Agent CLI

## 快速开始

1. 安装 skill：

   ```sh
   npx skills add finleylabs/alt-agent
   ```

   或者复制到 Agent 的 skill 目录，以 Claude Code 为例：

   ```sh
   git clone https://github.com/finleylabs/alt-agent.git
   mkdir -p ~/.claude/skills && cp -r alt-agent/skills/alt-agent ~/.claude/skills/
   ```

2. 把命令放到 `PATH` 中（路径按 skill 的实际安装位置调整）：

   ```sh
   mkdir -p ~/.local/bin && ln -sf ~/.claude/skills/alt-agent/scripts/alt-agent ~/.local/bin/alt-agent
   ```

3. 运行 `alt-agent config edit`，用 `+ add profile` 添加一个协作 Agent，并在 `selectable` 中启用。可以用 `alt-agent doctor --live` 检查是否可用。

4. 让你的 Agent 咨询另一个模型：

   ```text
   > CI 上的缓存测试仍然失败，怀疑与 src/clock.py 的时区处理有关，请咨询另一个模型。

   ● Bash(alt-agent ask "Why does the cache test fail only on CI? I suspect the TZ handling in src/clock.py." --profile astra --label cache-bug)
     ⎿ [20261201-ask-a1b2c3] done  48s  profile: astra  mode: plan  label: cache-bug
       <协作 Agent 的完整回复>
       tokens: gpt-6.3-astra · input 212k · output 2.1k · cached 166k (78.4%)
       rounds: 1/5
   ```

## 使用方式

这些命令一般由你的 Agent 执行，你也可以自己运行。

```sh
# 提问和追问
alt-agent ask "Why does the cache test fail only on CI?" --profile astra --label cache-bug
alt-agent ask --resume cache-bug "I tried that; the failure moved to test_expiry. Thoughts?"

# 评审文件、未提交的变更或整个分支
alt-agent review --profile astra --goal "Check backward compatibility" plan.md --context requirements.md
alt-agent review --profile astra --goal "Find correctness bugs"
alt-agent review --profile astra --goal "Find correctness bugs" --base main

# 任务
alt-agent wait <id>        # 取结果，可以写多个 id
alt-agent status           # 近期任务和可用的 profile（--all：所有会话和目录的任务）
alt-agent cancel <id>      # 停止任务
alt-agent tasks            # 在终端中浏览任务
alt-agent stats            # token 用量

# 配置
alt-agent config edit      # 编辑配置
alt-agent doctor           # 检查配置（--live：真实调用每个 profile）
```

`ask` 和 `review` 的常用选项：

| 选项 | 说明 |
|---|---|
| `--mode <mode>` | 协作 Agent 可以做什么，见[下文](#允许修改) |
| `--context <file>` | 附上一个文件（可重复） |
| `--wait <sec>` | 等待回复的秒数（默认 60），超过后任务继续在后台运行 |
| `--async` | 不等回复就返回，之后用 `alt-agent wait <id>` 取结果 |

全部选项见 `alt-agent <command> --help`。

### 允许修改

| `--mode` | 协作 Agent 可以 |
|---|---|
| `plan`（默认） | 只读 |
| `edit` | 修改工作目录中的文件 |
| `auto` | 修改文件并执行命令，例如跑测试 |
| `danger` | 做任何事，没有沙箱和权限检查 |

```sh
alt-agent ask --profile sol --mode auto --label tz-fix "Make tests/test_clock.py independent of the time zone, and run the tests"
git diff                   # 检查改动
alt-agent ask --resume tz-fix --mode auto "test_expiry still fails at UTC+14; fix that too"
```

- 模式只对一轮有效，`--resume` 时需要重新指定。
- 协作 Agent 直接修改你的工作区。请先提交自己的改动，也不要在同一目录同时运行两个这样的任务。
- 要限制某个 profile，在其中设置 `modes`：`modes = ["plan", "edit", "auto"]` 表示不允许 `danger`。
- Claude 和 agy 协作 Agent 使用你自己的设置，包括 MCP 服务器和已保存的授权。

### 在另一台机器上运行

codex、claude、agy 协作 Agent 可以通过 ssh 在另一台机器上运行，处理那里的文件。手动或在 `alt-agent config edit` 中添加这台机器，以及使用它的 profile：

```toml
[transports.devbox]
type         = "ssh"
host         = "devbox"              # ssh config 中的 Host，或 user@host；需要能用密钥登录
workdir_root = "/srv/code"           # 可选：--workdir 必须在它下面，可以写相对路径
# time_limit = "8h"                  # 可选：--async 任务运行多久后停止
# async      = false                 # 可选：不允许在那里使用 --async

[profiles.sol-devbox]
executor  = "codex"
transport = "devbox"
command   = "~/.local/bin/codex"     # 执行器在那台机器上的路径
model     = "gpt-6.2-sol"
```

```sh
alt-agent ask --profile sol-devbox --workdir my-service --mode auto "Fix the failing test in pkg/billing"
alt-agent ask --resume last --mode auto --async "Now run the whole test suite and fix what fails"
```

- `--workdir` 是那台机器上的目录。新对话必须指定，`--resume` 沿用原来的。
- 不加 `--async` 时，连接断开任务就会停止。加上后，命令会等任务在那边启动再返回，这时就可以断开了（除非 `note:` 提示可能还没启动）。之后用 `alt-agent wait <id>` 取结果，结果在那边保留 7 天。
- `--async` 任务默认不限时。需要限时可以用 `--time-limit 6h`，或像上面那样设置 `time_limit`。
- 机器连不上时，`cancel` 无法停止协作 Agent，请稍后再执行一次。
- 不支持 `review`：请用 `ask`，并说明要评审什么。agy 在那里只支持 `plan` 和 `danger`。
- 那台机器的登录 shell 需要是 sh、bash、zsh 或 ksh，其他条件由 `alt-agent doctor` 检查。

### 在 Ubuntu 24.04 上使用 agy

在 `plan` 和 `edit` 模式下，agy 只有在终端沙箱可用时才能执行命令，是否可用见 `alt-agent doctor`。Ubuntu 24.04 默认禁止这个沙箱。要为 agy 放开，创建 `/etc/apparmor.d/agy`：

```
abi <abi/4.0>,
include <tunables/global>

profile agy /home/<你>/.local/bin/agy flags=(unconfined) {
  userns,
}
```

然后执行 `sudo apparmor_parser -r /etc/apparmor.d/agy`。

### 主 Agent 在沙箱中执行命令时

如果你的 Agent 在沙箱中执行命令（如 Codex、Trae），请允许 `alt-agent` 在沙箱外运行。留在沙箱内则需要：能写入 `~/.alt-agent`、能查询进程、协作 Agent 能访问网络。

## 配置

`alt-agent config edit` 在终端中编辑 `~/.alt-agent/config.toml`：

![alt-agent config edit](docs/config-edit.svg)

手动编辑可以从模板开始，模板 [`config.example.toml`](skills/alt-agent/config.example.toml) 中有各类协作 Agent 的示例：

```sh
mkdir -p ~/.alt-agent && alt-agent config --default > ~/.alt-agent/config.toml   # 会覆盖已有文件
```

```toml
selectable   = ["astra"]     # 你的 Agent 可以使用的 profile
wait         = "60s"         # 每次调用等待多久，需小于 Agent 的 shell 超时
record       = "full"        # lean：已结束的任务只保留回复
retention    = { days = 30, log_max = "1MB" }   # 任务记录保留多久
max_rounds   = 5             # 每段对话最多几轮
context_warn = "100KB"       # 附件超过此大小时提醒，用于看不到你文件的协作 Agent

[profiles.astra]
executor = "codex"           # codex | claude | agy | command
model    = "gpt-6.2-astra"
args     = ["-c", "model_reasoning_effort=\"xhigh\""]   # 传给 CLI 的额外参数
# modes  = ["plan"]          # 可选：你的 Agent 可以选择的模式
note     = "Hard analysis, rigorous review, feasibility of plans."   # 告诉你的 Agent 什么时候用它
```

- 修改 profile 的命令、模型或 args 后，它原有的对话不能再继续，需要新开对话。
- `codex_profile = "<name>"` 让 codex 使用它自己的配置档 `$CODEX_HOME/<name>.config.toml`，例如换用另一个 provider。
- `files = "none"` 表示这个协作 Agent 看不到你的文件，需要的内容用 `--context` 发给它。
- 设置 `ALT_AGENT_HOME` 可以换用 `~/.alt-agent` 以外的目录。

## Token 用量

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

`cached` 是 `input` 中命中提示缓存的部分，`hit rate` 是命中率。`--days <n>` 设置时间范围（`0` 为全部记录），`--profile <profile>` 只看某个 profile，`--json` 输出精确数字。

- `(no token count)`：无法取得或可靠确定用量，例如 command profile、被停止的任务，或无法确定的 Codex 用量。
- `(unknown)`：不知道是哪个模型。在另一台机器上运行的 Codex，需要在 profile 中设置 `model`。

Codex CLI 0.178.0 将多轮 JSON 用量从累计值改为增量。Alt-agent 在实际执行的机器上（包括 SSH）检测版本，兼容两种格式。如果版本或续聊的历史累计值不明确，则不猜测用量；已有记录不会重新计算。

在 `alt-agent tasks` 中按 `t` 也能看到。

## 开发

```sh
python3 -m unittest discover -s tests -v   # 不会调用真实模型
```

## 许可证

[MIT](LICENSE)
