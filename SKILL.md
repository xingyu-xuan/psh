# psh 使用指南（给 AI agent）

`psh` 是一个**保持状态的命令行会话**：起一次会话，之后每次调用都是独立进程，但 `cd`、环境变量、
`ssh` 登录、`source venv` 全都留在会话里。

给 agent 用它的理由很直接：普通工具每条命令一个新 shell，`cd` 完下一条就忘了；
`psh` 让"连续工作"变成可能，并且每次都能查到自己在哪、是谁。

---

## 三条硬规则

1. **一条命令一条命令地发。** 会话是单线程的：上一条没结束，下一条会被拒（`SessionBusy`）。
2. **交互式程序绝不能用 `run`。** `run` 会把结束标记预先排进 stdin，`mysql` / `vim` / 密码提示
   会把它当输入吃掉。用 `start` + `send`/`read`/`finish`。
3. **用完必须 `close`。** `--detach` 起的守护进程不会自己退出，SSH 后端还会在远端留一个 shell。

---

## 快速开始

```bash
cd <项目目录>            # 里面有 psh/ 包
python -m psh serve --backend local --detach    # 起会话，立刻返回
python -m psh doctor                            # 自检，三个检查点
python -m psh run "pwd"                         # 干活
python -m psh close                             # 收工
```

Windows 上 `python` 可能是应用商店的空壳，用 `py -m psh`。

**更短**：项目根目录有 `p.cmd` 和 `psh.remote.json`，可以直接用

```powershell
.\p                      # 起会话（没有参数时 = serve --detach，自动读 psh.remote.json）
.\p run "ls -la"         # 跑命令（端口从"最近一次启动"里取）
.\p status               # 看状态
.\p close
```

**端口**：`serve` 成功后会记住端口，客户端不带 `--port` 时自动用它（会打一行提示），所以
"起完就能直接用"。多会话并存时必须显式写 `--port N`。

三种后端：

| 后端 | 命令 | 说明 |
| --- | --- | --- |
| 本机 PowerShell | `serve --backend local` | Windows 默认 |
| 本机 cmd | `serve --backend local --shell cmd.exe` | cmd 方言，非 ASCII 输入有问题 |
| 远端 | `serve --backend ssh --ssh-host H --ssh-user U --ssh-key K` | paramiko 通道 |

---

## 命令怎么选

```
要执行一条命令？
├─ 它会自己结束（ls / apt / python x.py）  → run "..."  [--timeout N]
│   └─ 要跑几分钟（apt install / 下载）      → run "..." --timeout 0
├─ 它会等输入（mysql / vim / 密码 / REPL）  → start → send/read 若干轮 → finish
└─ 只是传文件                              → put / get
```

| 命令 | 用途 | 关键点 |
| --- | --- | --- |
| `run "cmd"` | 执行并等结束 | 默认 30 秒超时；超时不杀命令，会话变"忙" |
| `run -` | 命令从 stdin 读 | 绕开 shell 引号问题，**推荐**用于含引号/换行的命令 |
| `start "cmd"` | 只发命令，不发标记 | 交互式专用；之后会话处于"忙" |
| `send "文本"` | 往正在跑的程序 stdin 敲一行 | 不写参数 = 空行（回车） |
| `read [--wait N]` | 取走当前输出 | 会清空缓冲，但内容会并入最终记录 |
| `finish` | 补发结束标记、等结果 | 交互程序应已退出 |
| `put 本地 远端` | 上传（SFTP） | **身份是 SSH 登录用户**，不是 su 之后的用户 |
| `get 远端 本地` | 下载（SFTP） | 同上 |
| `status` | 会话状态 | 看 `state` / `alive` / `accepting` / `user` / `cwd` / `mode` |
| `history -k N` | 最近 N 条命令的输入输出 | 含退出码、user、cwd、耗时 |
| `history --since SEQ` | 增量拉取 | 适合轮询 |
| `interrupt` | 尽量中断正在跑的命令 | 能力取决于后端，可能返回 `interrupted=false` |
| `doctor` | 三段自检 | 排查"卡住"第一手段 |
| `close` | 关闭会话 | 守护进程随之退出 |

所有客户端命令都支持 `--json`（机器可读）和 `--port`。

---

## 返回值怎么读

`run` 返回一条记录：

```json
{
  "seq": 3,
  "command": "cd /var/log",
  "output": "",                 // stdout + stderr 合并，已剥 ANSI、已去 CR
  "exit_code": 0,               // 拿不到时为 null（超时/断线），绝不能当 0 用
  "status": "ok",               // ok / timeout / interrupted / dead
  "duration": 0.046,
  "truncated": false,           // 输出过长被截断
  "cwd": "/var/log",            // 命令执行完之后所在目录
  "user": "root"                // 命令执行完之后的有效用户
}
```

**`cwd` 和 `user` 是白送的资产，别浪费**：它们由结束标记带回，等于每条命令附送一次
`pwd` 和 `whoami`。判断提权成没成、判断自己在哪，看这两个字段就够了，不用额外跑命令。

`status` 的含义：

| status | 含义 | 会话还能用吗 |
| --- | --- | --- |
| `ok` | 正常结束 | 能 |
| `timeout` | 超过 `--timeout` 还在跑 | 能（但"忙"，等它结束） |
| `interrupted` | 被中断 | 能 |
| `dead` | 连接/进程没了 | 不能，重开 |

---

## 卡住了怎么办

按顺序做，不要瞎猜：

```bash
python -m psh doctor        # 1. 三段自检
python -m psh finish        # 2. 如果标记丢了，补发一次
python -m psh close         # 3. 还不行就重开
```

`doctor` 的第三段会真的跑一条 `echo`。**"输出回来了但标记没回来"** 是最难查的故障，
只有这一步能发现。

判断会话死没死，看 `status` 里的 `alive`；判断现在能不能发命令，看 `accepting`；
判断"现在人在哪个程序里"，看 `mode`（`shell` = 在命令行；`mysql` / `python3` / `node` = 已经进了那个交互式程序）。
`mode` 是从 `start` 的命令行推断的，能剥掉 `sudo`/`env`/`nice`/`timeout` 这些包装，
但 `sh -c` 包一层、别名、脚本里再 exec 的情况会猜成外层名字——拿不准就看 `mode_command` 原文。

---

## 典型工作流

### 一次远端的完整操作

```bash
python -m psh serve --backend ssh --ssh-host 1.2.3.4 --ssh-user ops --ssh-key ~/.ssh/id --detach

python -m psh run "cd /var/log"                  # 切目录
python -m psh run "ls -t | head -3"              # 目录还在（另一个进程）
python -m psh run "tail -5 syslog"               # 继续用同一个位置
python -m psh close
```

### 需要提权

```bash
python -m psh start "sudo -s"        # 进 root shell（不发标记）
python -m psh send "id -un"          # 确认
python -m psh read --wait 1
python -m psh send "apt-get install -y nginx"
python -m psh send "exit"
python -m psh finish --timeout 60    # 收尾，记录里 user 会是 root
```

### 要输入密码的程序

```bash
python -m psh start "su target"
python -m psh read --wait 1          # 看到 'Password: '
python -m psh send "the-password"
python -m psh read --wait 2          # 确认是新用户的提示符
python -m psh send "exit"
python -m psh finish --timeout 30
```

### 传文件（注意身份）

```bash
python -m psh put local.py /tmp/x.py              # 用 SSH 登录用户身份
python -m psh run "cp /tmp/x.py /home/other/x.py" # 目标用户自己搬
```

### 写多行脚本

```bash
python -m psh put script.py /tmp/s.py
python -m psh run "python3 /tmp/s.py"
```

不要试着把跨行的 `if (...) {` 直接丢给 `run`——PowerShell 会进入续行模式把标记吃掉。

---

## 长命令要看中间结果怎么办

两种方式，按"你愿不愿意管收尾"来选。

**方式一：`start` + 反复 `read`（推荐，能真正逐段看）**

```bash
python -m psh start "npm start"        # 只发命令，立刻返回
python -m psh read --wait 2            # 取走这 2 秒内到达的输出
python -m psh read --wait 2            # 再取一段（不重复）
python -m psh finish                   # 命令结束后收尾，记入历史
```

`read` 每次只返回**上次读完之后新到的**内容，所以可以边跑边看。
`read` 走掉的内容会攒在该命令的记录里，`finish` 之后 `history` 里是**完整**的一份。

**方式二：`run --timeout N`（省事，但语义是"超时"）**

```bash
python -m psh run "npm start" --timeout 3
# 3 秒后返回已收到的输出，status=timeout、exit_code=null
```

命令之后自己跑完时，记录会被自动改写成 `ok` + 完整输出 + 真实退出码（`status` 会把它收尾）。
适合"我只想瞄一眼开头"的场景；要精确控制节奏就用方式一。

判断还在不在跑：`status --json` 看 `accepting`（`false` = 还在忙）。

## 什么时候不该用它

- **一次性命令**：`subprocess` / `run` 一条就完事，不需要会话。
- **要并行**：会话是串行的。
- **改名换姓地跑 TUI**：`vim` 这类程序 agent 驱动代价太高，用 `sed -i` 或直接改文件。

---

## 退出码约定

| 情况 | CLI 退出码 |
| --- | --- |
| 命令正常结束 | 命令自己的退出码 |
| 命令超时 | `124`（同 coreutils `timeout`），会话仍是忙的 |
| 拿不到退出码（会话死了）/ 本地操作失败 | `1` —— `doctor` 不健康、`interrupt` 没生效、`serve` 端口被占 |
| 客户端 / 会话错误 | `2` —— 连不上、`SessionBusy`、`SessionDead`、参数错 |
| 客户端被 Ctrl-C | `130`（128 + SIGINT）；**远端命令不受影响，继续跑** |

命令自己返回 1/2/124 时会和上面撞车，要分清就看 `--json` 的 `status`：`ok` 是命令的码，
`timeout` / `dead` 才是 psh 的。

---

## 给脚本用的建议

1. 全部加 `--json`，按 `status` 字段分支，别解析人类可读输出。
2. `exit_code` 为 `null` 时**不要当作成功**。
3. 长任务用 `--timeout 0`，别让它半路超时变成"忙"。
4. 轮询用 `status --json` 看 `accepting`，不要盲目重试 `run`。
5. 收尾永远 `close`，用 `try/finally` 包住。
