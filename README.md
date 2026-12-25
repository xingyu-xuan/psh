# psh —— 保持终端状态的命令行会话

一个常驻的命令行会话：会话一旦起来，`cd`、环境变量、`ssh` 登录状态都留在里面，
之后可以从任何进程发命令进去、查它最近跑过什么、问它现在还能不能用。

之所以要做这个：现在给 AI 用的命令行工具，基本是**每条命令起一个新进程**。
于是 `cd /tmp` 下一条命令就忘了，`export PATH=...` 也留不住，要操作远端更麻烦 ——
每次都得重新 `ssh` 登录。这个项目把"一个活着的 shell"做成了一个可以远程调用的对象。

## 1. 环境要求

| 项目 | 要求 |
| --- | --- |
| Python | 3.9 及以上，开发和测试用的是 **3.14.7** |
| 操作系统 | Windows 用 PowerShell 5.1 及以上，或 cmd.exe；Linux/macOS 用 bash |
| 第三方库 | 只用 `local` 后端时**不需要任何第三方库**；用 `ssh` 后端需要 `paramiko` |
| 网络 | `local` 后端不需要网络；`ssh` 后端需要能连到目标主机 |

> **Windows 上注意 `python` 可能不可用。** 如果 `python --version` 报
> `Python was not found; run without arguments to install from the Microsoft Store`，
> 说明 `python` 只是应用商店的占位符（本机就是这种情况，退出码 9009）。
> 这时把本文所有 `python` 换成 **`py`** 即可（Windows 自带 Python Launcher）；
> `p.cmd` 已经做了这个兜底，会优先用 `py`。

## 2. 安装

```bash
# local 后端：不用装任何东西，确保 python -m psh 能跑就行
cd <解压后的目录>          # 这一层里应该有 psh/ 这个包和本文件
python -m psh --help

# ssh 后端：多装一个 paramiko
pip install -r requirements.txt      # 只装 paramiko
```

## 3. 快速开始

```bash
# 1) 起守护进程。加 --detach 让它自己退到后台，这个窗口立刻能继续用
python -m psh serve --backend local --detach

# 2) 发命令（同一个窗口就够）
python -m psh run "cd C:\Windows"
python -m psh run "Get-Location"

# 3) 看状态和历史
python -m psh status
python -m psh history -k 5

# 4) 用完关掉
python -m psh close
```

第二步的 `cd` 和第三步的 `Get-Location` 是两个**独立的 python 进程**，
但 `Get-Location` 会返回 `C:\Windows` —— 这就是状态被保住了。

`--detach` 是可选的。不加它就是前台进程：那个窗口会被一直占着（关掉窗口或按 `Ctrl-C`
会话就没了），调试的时候这样反而直观。加了 `--detach` 才会真的脱离终端，代价是多一个日志文件：

```bash
python -m psh serve --backend local --detach
# [psh] 已在后台启动  pid=18136  端口=8765
# [psh] 日志：C:\Users\me\AppData\Local\Temp\psh\serve-8765.log
```

它启动完会**先确认自己能应答端口**再返回，不会出现"说启动了结果连不上"。

Linux 上把命令换成 `cd /tmp` 和 `pwd` 即可。

命令里带双引号时，用 `-` 从标准输入传更稳：

```bash
echo '$env:DEMO="kept ok"' | python -m psh run -
python -m psh run 'Write-Output $env:DEMO'    # 输出 kept ok
```

### 懒得敲长命令：`p.cmd`

项目根目录有个 `p.cmd`，它就是把 `py -m psh` 缩短一下：

```powershell
.\p                      # 起会话（后台运行；有 psh.remote.json 就按它连远端，没有就是本机）
.\p run "ls -la"         # 跑命令
.\p status               # 看状态
.\p close                # 关掉
```

不带参数时它执行 `serve --detach`，其余参数原样转发。

### 连远端：写进 `psh.remote.json`

包里**没有** `psh.remote.json`（里面是本机地址和密钥路径，不适合分发），只有一个模板
`psh.remote.example.json`。复制一份改名，填自己的：

```powershell
Copy-Item psh.remote.example.json psh.remote.json
```

```json
{
  "backend": "ssh",
  "host": "192.0.2.10",
  "user": "ubuntu",
  "key": "C:\\Users\\me\\vm_key.pem",
  "port": 9060
}
```

`serve` 会读当前目录的 `psh.remote.json`，命令行上给了的值优先。有了它，连远端就只剩：

```powershell
.\p                      # 等价于 py -m psh serve --backend ssh --ssh-host ... --detach
```

想用别的配置文件：`python -m psh serve --config D:\other.json`。


## 4. 命令一览

| 命令 | 作用 |
| --- | --- |
| `serve` | 起守护进程并保持一个会话（加 `--detach` 退到后台） |
| `run "命令"` | 在会话里执行，打印输出；退出码就是命令的退出码（超时返回 124，`--timeout 0` 表示不限时） |
| `doctor` | 自检：连通性 + 会话状态 + 标记往返，诊断“卡住”用 |
| `run -` | 命令从标准输入读，绕开各种 shell 的引号问题（Windows 上尤其需要） |
| `status` | 会话是否可用：`alive` 是连接/进程还在，`accepting` 是现在能不能接新命令，`mode` 是当前在哪个程序里（`shell` / `mysql` / `python3`…） |
| `history -k N` | 最近 N 条命令的输入和输出，含退出码、用户、目录、耗时 |
| `history --since SEQ` | 只要序号大于 SEQ 的记录，适合程序增量拉取 |
| `put` / `get` | 传文件，不经过 shell（远端编辑文件的主力），见下 |
| `start` / `send` / `read` / `finish` | 驱动交互式程序（mysql、vim、密码提示），见下 |
| `interrupt` | 试图中断正在跑的命令 |
| `close` | 关闭会话，守护进程随之退出 |
| `repl` | 连上会话直接敲命令，像普通终端 |

客户端命令都支持 `--json`，输出机器可读的 JSON；都支持 `--port` 指定端口。
`serve` 成功后会记住端口，之后不带 `--port` 会自动用它（多会话并存时要显式写）。

**遇到说不清的问题，先跑 `python -m psh doctor`；按症状查的话看 [常见问题.md](常见问题.md)。**

### CLI 退出码

| 退出码 | 什么时候 | 说明 |
| --- | --- | --- |
| `0` | 成功 | `status=ok` |
| 命令自己的退出码 | `run` 正常拿到时 | 直接透传（`cmd /c exit 3` → 3） |
| `1` | 拿不到退出码，或本地操作失败 | 会话死了（`status=dead`、`exit_code=null`）；`doctor` 不健康；`interrupt` 没能打断；`serve` 端口已被占用或启动失败 |
| `2` | 客户端 / 会话错误 | 连不上守护进程、`SessionBusy`、`SessionDead`、参数错误 |
| `124` | 超时 | 和 coreutils 的 `timeout` 约定一致；此时会话仍然是"忙"的 |
| `130` | 客户端被 Ctrl-C 打断 | 128 + SIGINT。**这只停客户端，远端命令继续跑**——命令属于守护进程 |

**有个歧义要留意**：命令自己也可能返回 1 / 2 / 124，和 psh 自己的码撞车。
要分清就看 `--json` 里的 `status`：`ok` 表示这个码是命令的，`timeout` / `dead` 才是 psh 给的。

### 超时怎么设

`run` 默认 30 秒超时，超过就返回 `status="timeout"`、会话保持"忙"。**`apt` 装包、`docker build`、大文件下载这类会跑几分钟的命令，用 `--timeout 0` 不限时**：

```bash
python -m psh run "sudo apt-get install -y nginx" --timeout 0
```

（实测：`sleep 35` 用 `--timeout 0` 正常跑完返回 `ok`，耗时 35.05 秒；用默认 30 秒则在 30.009 秒被切断。）

### 卡住了先用 doctor

最坑的一种故障是"命令输出回来了，但结束标记没回来"，会话一直忙。`status` 看不出来，得真的跑一条命令才知道：

```bash
python -m psh doctor
```

```
[1/3] 守护进程      OK  后端=ssh  18ms
[2/3] 会话状态      state=idle  alive=True  accepting=True
                   user=ubuntu  cwd=/home/ubuntu  uptime=24.4s
[3/3] 标记往返      OK  109ms  exit=0
结论：健康
```

第三段失败（超时或输出不对）就是上面那种故障，可以用 `finish` 补发标记收尾，或者 `close` 重开。

### 在远端编辑文件

按"要干什么"选路子，别进编辑器：

| 想做的事 | 怎么写 |
| --- | --- |
| 看内容 | `run "cat /etc/hosts"` |
| 改一行 | `run "sed -i 's/old/new/' /etc/hosts"` |
| 整文件替换 | `put 本地.md /etc/hosts` |
| 追加内容 | `run "echo 'x' >> /tmp/f"` |
| 取回来看 | `get /tmp/f 本地.md` |

`put` / `get` 走 SFTP（本机后端就是直接复制文件），**完全不经过 shell**：中文、单引号、`$`、二进制都原样过去。实测把带中文和 `$dollar` 的文件传上去再取回来，一个字节没变。

多行命令也能整块发，因为 bash 会一直读到 `EOF` 才执行下一行，我们的结束标记正好排在它后面：

```powershell
@'
cat > /tmp/note.txt << 'EOF'
line one
line two
EOF
'@ | python -m psh run -
```

这条实测可用。注意 **cmd 没有 heredoc**，Windows 上整文件写请用 `put`，别拿 `echo` 拼。

Windows 上用 `put` 传 `.ps1` 再执行，会撞上两个系统层面的坑（都不是 psh 的）：

1. 默认执行策略是 Restricted，`& script.ps1` 会被拒。先跑 `run "Set-ExecutionPolicy -Scope Process Bypass -Force"`。
2. **PS 5.1 读没有 BOM 的 UTF-8 `.ps1` 会按 ANSI 解码**，中文会把语法直接搞崩（报 `表达式或语句中包含意外的标记"}"`）。实测同一份脚本：无 BOM 解析失败，加上 `EF BB BF` 立刻跑通。

所以 Windows 上写代码，**优先 `.py` 而不是 `.ps1`**——Python 源码默认就是 UTF-8，不挑 BOM。

**跨行的 `if (...) {` 块不要丢给 `run`。** PowerShell 会进入续行模式，把我们那行结束标记当成续行内容吃掉，会话就挂在"忙"上（实测：超时后 `status` 一直 `busy`，只能 `interrupt` 或 `close`）。多行内容请走 `put`。

### 交互式程序（mysql / vim / 等输入的命令）

`run` 的前提是"命令会结束"：它把命令和结束标记一起发下去，等标记回来。**交互式程序不结束**，
于是它会接管 stdin，把我们排在后面的那行结束标记**当成自己的输入吃掉**：

| 场景 | 那行标记被当成 |
| --- | --- |
| `mysql` | 一条 SQL，报语法错 |
| `vim` | 一串按键操作，可能真的改到文件 |
| `Read-Host` / `input()` / 密码提示 | 用户输入 |

所以这类命令要换一套：**分开发命令和发标记**。

```bash
python -m psh start "vim /tmp/note.txt"   # 只发命令，不发标记
python -m psh read --wait 1               # 把当前输出读走（不等命令结束）
python -m psh send ":wq"                  # 往它的 stdin 敲一行
python -m psh finish                      # 补发结束标记并等结果
```

`start` 之后状态是"忙"，`send` / `read` 可以来回多次，`finish` 收尾时才等到那条记录。
注意 **`finish` 之前要确保交互程序已经退出**（vim 里 `:q!`、mysql 里 `exit`），
否则标记还是会被它吞掉，只能等到超时。

大多数情况其实有更好的写法，不必进交互程序：

```bash
mysql -e "SELECT 1"            # 而不是进 mysql 再敲
vim -c "%s/a/b/g" -c "wq" f    # 而不是进 vim
ssh host "df -h"               # 而不是登进去再敲
```

## 5. 一个完整示例

```
$ python -m psh serve --backend local
[psh] local 会话已就绪，监听 127.0.0.1:8765

$ python -m psh run "Set-Location $env:TEMP"
[psh] ok exit=0 0.036s

$ python -m psh run "(Get-Location).Path"
C:\Users\me\AppData\Local\Temp
[psh] ok exit=0 0.013s

$ python -m psh status
会话   local  ...powershell.exe  pid=17784  pty=False  encoding=cp936
状态   idle（空闲，可以接新命令）
可用   alive=True  accepting=True
统计   已执行 3 条，历史保留 3 条，运行 1.5s

$ python -m psh history -k 2
[2] (ok, exit=0, 0.036s) Set-Location $env:TEMP

[3] (ok, exit=0, 0.013s) (Get-Location).Path
    C:\Users\me\AppData\Local\Temp
```

### 连远端

```bash
# 用密钥登录
python -m psh serve --backend ssh --ssh-host 1.2.3.4 --ssh-user root --ssh-key ~/.ssh/id_rsa

# 用密码登录（密码放环境变量，别写在命令行里）
export PSH_SSH_PASS=...
python -m psh serve --backend ssh --ssh-host 1.2.3.4 --ssh-user root --ssh-password-env PSH_SSH_PASS

# 之后同样用 run / status / history，状态留在远端那个 shell 里
python -m psh run "cd /var/log"
python -m psh run "pwd"
```

## 6. 协议

守护进程只监听本机 `127.0.0.1`，一行 JSON 请求、一行 JSON 响应：

```
-> {"op": "run", "command": "cd /tmp", "timeout": 30}
<- {"ok": true, "id": null, "result": {"seq": 1, "output": "", "exit_code": 0, "status": "ok", ...}}

-> {"op": "status"}
<- {"ok": true, "id": null, "result": {"state": "idle", "alive": true, "accepting": true, ...}}
```

出错时 `ok` 为 `false`，`error` 里带异常类型和信息：

```
<- {"ok": false, "id": null, "error": {"type": "SessionBusy", "message": "上一条命令还没结束：'sleep 9'"}}
```

需要口令时给 `serve --token XXX`，客户端每次请求带同样的 `token`。

## 7. 后端与方言

"后端"说的是进程怎么驱动，"方言"说的是这个 shell 怎么说话。两者是分开的：
`--shell` 给什么可执行文件，就按它的名字认方言（`cmd.exe` → cmd，`powershell`/`pwsh`
→ PowerShell，`bash`/`sh`/`zsh` → POSIX）。

| 后端 | 怎么维持状态 | 说明 |
| --- | --- | --- |
| `local` | 一个常驻的 bash / PowerShell / cmd 进程，所有命令写进它的 stdin | Windows 用管道，Linux 优先用伪终端（pty） |
| `ssh` | paramiko 的 `invoke_shell()` 交互式通道 | 不能用 `exec_command`：它每条命令都是新 shell，状态留不下来 |

三种方言的差别都在细节上：

| 方言 | 启动参数 | 结束标记 | 退出码来源 |
| --- | --- | --- | --- |
| PowerShell | `-NoLogo -NoProfile -Command -` | `__PSHEND_tok_<码>_$env:USERNAME@<目录>__END__` | `$?` + `$LASTEXITCODE`（后者会留旧值） |
| cmd | `/Q /D` | `__PSHEND_tok_%ERRORLEVEL%_%USERNAME%@%CD%__END__` | `%ERRORLEVEL%` |
| bash | `--noprofile --norc -s` | `printf '__PSHEND_%s_%d_%s@%s__END__' tok $? "$(id -un)" "$PWD"` | `$?` |

结束标记里除了退出码，还带着**命令执行完之后所在的用户和目录**。这么做是为了不额外跑 `whoami` / `pwd`：
为了输出干净，启动时把提示符清空了（`PS1=` / `stty -echo`），否则每行命令后面都会粘一段
`user@host:/path$` 进输出。提示符没了，「我是谁、我在哪」就靠这两个字段带回来。

```bash
python -m psh status
# 用户   root
# 目录   /home

python -m psh run "cd /var/log"
# [psh] ok exit=0 0.046s  user=root  cwd=/var/log
```

用户字段是判断提权有没有成功的手段：`sudo -s` 之后，下一条命令的 `user` 会变成 `root`，
因为那时候打标记的已经是 root shell 了。bash 用的是 `id -un` 而不是 `$USER`——
`$USER` 在 `sudo -s` 之后可能还是登录时的旧值，`id -un` 读的是真实 euid。

用 cmd：

```bash
python -m psh serve --backend local --shell cmd.exe
python -m psh run "ipconfig /all"
```

## 8. 生命周期：用完要关掉

守护进程**不会自己退出**。它是个常驻进程，SSH 后端还额外占着一条到远端的连接和一个远端 shell。

两种起法，各有各的代价：

| 起法 | 谁占着终端 | 什么时候用 |
| --- | --- | --- |
| `serve`（前台） | 会一直占着一个窗口 | 调试、想看着日志 |
| `serve --detach`（后台） | 立刻返回，窗口空出来 | 日常用、脚本里用 |

```bash
python -m psh serve --backend local --detach   # 后台，返回 pid 和日志路径
python -m psh close                            # 停掉（前台的那种也可以这样停）
```

`--detach` 起的是**真正脱离终端**的进程：父进程退出、窗口关掉、`Ctrl-C`，都不影响它。
所以它是不会自己走的 —— 用完必须 `close`。

不关的后果很实际：本地多一个 python 进程和一个 shell 子进程；SSH 后端还会在远端留一个 shell，云端按小时计费的话它一直在算钱。日志也一直在长（`%TEMP%\psh\serve-<端口>.log`）。

前台那种更简单：`Ctrl-C` 或者关窗口，会话跟着结束，不会留东西。

关掉之后状态是 `dead`，再发命令会直接报错，不会出现"对着一个不存在的会话发命令"这种糊里糊涂的情况。

## 9. 断网、休眠、注销时会怎样

结论先说：**不会返回一个假的成功。**

| 情况 | `run()` 返回 | `status()` |
| --- | --- | --- |
| 命令跑到一半连接断了 | `status="dead"`，`exit_code=null`，输出是断线前收到的部分 | `alive=false`，`state=dead`，`reason` 写原因 |
| 断线之后又发命令 | 抛 `SessionDead`，不会去用一个死会话 | — |
| 客户端连不上守护进程 | 退出码 2，提示"先运行 psh serve" | — |
| 命令超时（连接正常） | `status="timeout"`，`exit_code=null`，会话保持"忙" | `alive=true`，`accepting=false` |

**关键在 `exit_code` 是 `null` 而不是 `0`。** 断线的时候根本拿不到退出码，就如实给空——编一个 0 出来会让调用方以为命令成功了。

为了防"假活"，做了两件事：

- SSH 连接开了 **keepalive（30 秒）**。休眠、注销、拔网线之后 TCP 可能处于"半开"状态：本地看着还连着，其实早就不通了。keepalive 定期探活，探不通就关掉连接，`alive` 才会变成 false。
- `status()` 里加了检查：有命令在跑、但底层进程或连接已经没了，立刻判死，不让它一直报"还在忙"。

注意超时和断线是两回事：**超时**是会话还活着，命令可能还在跑，之后自己跑完会把那条记录补成真实结果；**断线**是会话不可恢复，只能重开。

## 10. 已知限制

- **一条命令一条命令地跑**：同一时刻只能有一条命令在跑，忙的时候新的会被拒绝（`SessionBusy`），不会插队。
- **超时不杀命令**：超时只是把当时拿到的输出返回、状态保持"正忙"；命令之后自己跑完，记录会被改写成真实结果。这样做是为了不因为一次超时就毁掉整个会话。
- **中断靠的是结束子进程**：有伪终端时（POSIX pty、ssh）往终端写 `\x03`，由终端驱动转成 SIGINT；Windows 的管道没有终端驱动，`\x03` 只会变成普通数据（实测会被拼进下一条命令，报 `'\x03echo' is not recognized`），而 `GenerateConsoleCtrlEvent` 虽然返回成功，实际打不断命令。所以 Windows 上改成找到 shell 正在跑的子进程、用 `TerminateProcess` 结束它。副作用：PowerShell 的 cmdlet（如 `Start-Sleep`）是进程内执行的、没有子进程，这种中断不了，`interrupt` 会如实返回 `interrupted=False`。
- **多行命令有歧义**：命令按行发给 shell，每条语句各自完整就没问题（`a; b`、逐行语句、POSIX 的 heredoc 都行）。但跨行的块（`if (...) {` 拆成多行）会出事：PowerShell 进入续行模式，把结束标记当成续行内容吃掉，会话挂在"忙"上，只能 `interrupt` 或 `close`。实测确认。多行内容优先用 `put` 写文件，再执行文件。
- **交互式程序必须走 start/send/read/finish**：`run` 会一直阻塞到命令结束，而 `mysql` / `vim` / 密码提示这类程序不会自己结束，所以用 `run` 只会等到超时。另外在 Windows 上，标记是单独一行、排在命令后面，这类程序会把它当成输入吃掉（实测 `Read-Host` 收到的答案就是整行标记）；POSIX 上标记和命令在同一行、已被 shell 解析进内存，吃不到，但同样要等程序退出。所以交互式一律用 `start` + `send`/`read` + `finish`，详见第 4 节。
- **sudo / su 会吃结束标记**：这两个程序启动时会清空终端输入队列（防止密码被 type-ahead 泄漏），提前排进去的标记会被冲掉，表现为"命令输出正常、但记录一直 timeout"。POSIX 后端已改成「写临时脚本 + 点源执行」，让标记和命令在同一行被 shell 解析，从根上避开 `tcflush`；但**一旦真的发生，这个会话就坏了**——之后每条命令都超时，只能 `close` 重开。所以遇到莫名变慢/卡住，先 `doctor`，再 `close`。
- **会话被卡坏后不会自己恢复**：超时后标记迟到还能靠 `_settle_pending` 补上，但如果标记彻底丢了，`finish` 也救不回来，只能重开。`doctor` 的第三段就是用来发现这种状态的。
- **进入子 shell 的命令会被误判为"已完成"**：`sudo -s`、`su`、`bash`、`ssh 另一台机` 这类命令会把后续 stdin 交给一个新 shell，我们排在后面的结束标记就被**新 shell** 读走执行了。于是 `run()` 立刻返回 `status=ok`，退出码是新 shell 的 `$?`（通常是 0），而不是那条命令的真实结果。实际效果是"会话的解释器换成了新 shell"——之后的命令都在新 shell 里执行（提权之后就是 root），但这一条记录是失真的。好在 `user` 字段是准的：`sudo -s` 那一条的 `user` 已经是 `root`，因为打标记的就是新 shell，可以据此判断到底切没切过去。
- **静默成功的命令返回空输出**：为了让输出干净，启动时执行了 `export PS1=`、`stty -echo`，所以提示符和输入回显都不会出现在输出里。代价是像 `sudo -s` 这种"成功时不打印任何东西"的命令，`output` 是空字符串——不是丢了输出，是真的没有输出。好在记录里的 `user` / `cwd` 仍然会更新，可以拿它们当"命令确实执行了"的旁证。
- **SSH 后端不做主机校验**：`ssh.py` 用的是 `AutoAddPolicy`，第一次连接就无条件接受对方的 host key，挡不住中间人。作业阶段够用，真要用应该改成读 `known_hosts` 校验。
- **平台测试范围**：Windows（PowerShell 5.1 + cmd）**32 项全过**（`selftest.py` 可复跑）；Ubuntu 22.04 + bash + pty **23 项主用例全过**（2026-12-06 在远端实机跑的，用例表见项目报告）。macOS 没有实机验证，按 POSIX 同一条路径实现。
- **SSH 后端也在 Linux 上验过**：在 Ubuntu 上装 paramiko，用它连本机（`--ssh-host 127.0.0.1`）跑通了 sudo、多行/嵌套 heredoc、交互式（`start`/`send`/`finish`）、SFTP `put`/`get`、终端状态还原。所以"Linux 上跑 psh 再去连远端"这条路是通的。
- **cmd 的非 ASCII 输入有问题**：实测 cmd 从管道读 stdin 时会把每个非 ASCII 字节换成一个 U+FFFD，中文命令传不进去（发 cp936 和发 UTF-8 都被吃掉，见报告里的记录）。ASCII 命令、输出里的中文都正常。所以在 cmd 方言下别发含中文的命令，需要中文就用 PowerShell 方言。
- **cmd 的提示符会被改写**：为了把提示符从输出里切掉，启动时执行了 `prompt __PSH__$G`。命令里如果自己改 `prompt`，输出可能带杂物。
- **Windows 下的引号**：PowerShell 5.1 把参数传给原生程序时，会把参数里成对的双引号删掉（所以 `run '$env:A="x"'` 到程序里已经变成 `$env:A=x`）。这属于 PowerShell 自身的行为，用 `run -` 从标准输入传命令可以完全避开。
- **重定向输出跟随系统编码**：输出被重定向时，`psh` 用 Python 的默认编码（Windows 上是 cp936），这样 PowerShell 的 `| Select-String`、`ConvertFrom-Json` 能直接读；要 UTF-8 就设 `$env:PYTHONIOENCODING='utf-8'`。另外 PowerShell 自己的 `>` 写 UTF-16，要干净字节用 `cmd /c "... > out.txt"`。
- **管道里别送中文**：PowerShell 5.1 的 `$OutputEncoding` 默认 ASCII，管道里的中文到程序已经是 `??` 了。中文用 `run "echo 中文"`（argv 走 UTF-16）或者 `put` 脚本文件。

## 11. 文件结构

```
├─ psh/                    源码：会话状态机、三种后端、守护进程、客户端
├─ README.md               本文件：安装、命令、限制
├─ SKILL.md                给 AI agent 的决策手册（什么时候用哪个命令）
├─ 常见问题.md              按症状查的踩坑记录
├─ 项目报告.md              设计、实现说明、测试记录、AI 使用记录
├─ selftest.py             自测脚本，可复跑
├─ p.cmd                   短启动器（.\p 起会话）
├─ psh.remote.example.json 远端连接配置模板
└─ requirements.txt        依赖（paramiko，只用 SSH 后端时才需要）
```

## 12. 自测

```bash
python selftest.py                     # 跑全部 32 项，打印结果表格
python selftest.py --out 结果.md        # 同时写成 Markdown
python selftest.py --only 超时          # 只跑名字含"超时"的用例
python selftest.py --no-cmd            # 跳过 cmd 方言那一组
```

主用例 23 项（本机默认 shell）+ cmd 方言 9 项。全部通过时退出码为 0，有失败项时为 1。
