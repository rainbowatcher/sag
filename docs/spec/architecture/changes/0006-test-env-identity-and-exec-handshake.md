---
created: 2026-12-14
updated: 2026-12-14
type: 修改
---

# 0006 — test-env 启动器：发布期持久化身份、exec 握手与失败保态

## 动机

`scripts/test-env.py` 原来只发布一个裸 pid，进程身份是在**每次操作开始时**临时捕获的。于是「新格式状态已发布、但在第一个 `stop` / `restart` 之前 pid 被内核复用」这一场景必然把陌生进程当成网关：`stop` 会对它 `SIGTERM` 甚至 `SIGKILL`。同时还有四处可恢复性缺陷：

1. **发布不是原子的**：先 spawn 再写 pid，launcher 在中间死掉会留下"没有状态的网关"或"没有网关的状态"；发布失败时只删文件，既不终止也不等待子进程。
2. **`/proc/<pid>/stat` 的 ENOENT 被直接当成"已退出"**：procfs 被卸载 / 覆盖后所有 pid 都读成退出，`restart` 会在 drain 中误判并启动替代实例。
3. **`stop` 的 SIGKILL 之后固定 `sleep(0.5)` 就宣布成功**：没有退出确认，自动化可能读到"已停止"而进程还在。
4. 上一轮修复把身份写进 pid 文件的两行附加格式，破坏了「pid 文件是一行裸数字」这一对外契约（旧脚本、`kill $(cat .test-env/pid)`、人工排查都依赖它）。

## 需求变更

- `docs/spec/architecture/requirements.md` 的「启动器的并发契约」条目：generation 的载体由"`lock` 标记里的令牌"改为"`lock` 记录里的 generation 字段"。
- 新增「启动器的身份契约」：pid 文件永远是一行裸数字；身份随发布持久化在 `lock` 记录（generation + pid + source + token 同一次原子替换）；四个子命令动作前先分类，只有"完整记录 + 指针一致 + token 匹配"才允许发信号；只有数字、没有身份记录的遗留状态在进程存活时一律拒绝（不采纳、不发信号、不清理，exit 1 提示人工核实），确认退出 / 僵尸才释放；`/proc/<pid>/stat` 的 ENOENT 需 procfs 仍可信且 `kill(pid, 0)` 返回 `ESRCH` 才确认缺席；SIGKILL 之后必须有界确认（2s）才释放状态。
- 新增「启动器的发布契约」：`start` 先 spawn 只等待 pipe 字节的 exec shim，身份在 shim 尚未 exec 时捕获并连同裸数字指针一起发布，最后才发 ready 字节让 shim 在同 pid 上 exec 网关；发布成功前绝不执行、launcher 死亡时 shim 读到 EOF 即退出、发布异常必须先确认回收 shim。
- 「重启不是零停机」条目补充：本次之前的裸 pid 状态不会被自动采纳，需要人工核实并自行停止。
- 删除的旧描述（保留在此处）：遗留 PID-only 状态在 pid 指针仍指向被观察进程时照常被 `stop` 释放；身份可写进 pid 文件的多行格式。

## 代码变更

| 文件 | 变更 |
|---|---|
| [`scripts/test-env.py`](../../../../scripts/test-env.py) | pid 文件恢复一行裸数字；身份记录放进 `lock`（claim → 完整记录，`_atomic_write` 原子替换，严格解析 + `pid`/`token` 绑定校验）；`_classify_state` 八态（absent / ours / gone / legacy / unpublished / dangling / unknown / invalid）与 `_fail_closed`；`_start_locked` 改 publish-then-release（spawn exec shim → 捕获身份 → 发布 → ready 字节），失败走 `_abort_spawn` 确认回收；`_confirm_exit` 取代 SIGKILL 后的固定 sleep；`_token_from_stat` 的 ENOENT 改由 `_confirm_absence_from_stat`（procfs 可信 + `kill(pid, 0)` 佐证）判定 |
| [`scripts/test_env_exec.py`](../../../../scripts/test_env_exec.py) | 新增 exec shim：用 `pass_fds` 继承 pipe 读端并阻塞读取，收到字节后在同 pid `execv` 二进制，读到 EOF（launcher 死亡或主动放弃）则以 `EXIT_NO_LAUNCHER` 退出、永不启动；不使用 `preexec_fn` |
| [`scripts/tests/test_test_env.py`](../../../../scripts/tests/test_test_env.py) | 103 例（原 50 例）：记录格式 / 严格解析 / 原子替换 / claim、分类矩阵、发布期探针重试与失败回收（含"确认不到回收即保态"与跨命令 fail closed）、未完成 / 未确认 claim、dangling / invalid / unconfirmed、legacy 拒绝、跨 boot 与旧 token、SIGKILL 有界确认、procfs ENOENT 三态，以及 4 例**真实隔离进程**回归（握手 / ready 后 stdout 关闭 / EOF / 回收） |

## 评审返工（第 1 轮）

1. **跨启动周期的身份**：`proc` token 原来只有"自本次启动起的 start-time tick"，`.test-env/lock` 却跨重启持久存在 —— 重启后同 pid 且同 tick 的无关进程会被判成 `ours` 并收到 `SIGTERM` / `SIGKILL`。现在 token 形如 `proc-starttime:boot:<boot_id>:<ticks>`，唯一来源 `/proc/sys/kernel/random/boot_id`；跨 boot 必然 token 不匹配 ⇒ `gone`（只释放死 claim，绝不发信号）。读不到 boot_id ⇒ 探针 `unknown`（不产生 token）；两段式 `proc-starttime:<ticks>` 与 `btime:` 方案都无法验证 ⇒ 按 `invalid` 拒绝（fail closed）。
2. **ready 字节是不可逆提交点**：原来 `close()` 与 `OK` 日志仍留在发布失败的同一 `try` 里，stdout 已关闭时 `log(..., flush=True)` 抛 `BrokenPipeError` 会进入"未发布"回收路径，把**已 exec 的网关** SIGTERM 并删掉完整状态。现在 ready 字节是 `try` 的最后一条语句，之后的收尾（关闭 stderr、日志）整体 best-effort（`suppress(OSError)`），不再进入回收 / 清理；成功 `stop` / `restart` 的结果行改走 `log_quiet`，stdout 坏掉不改退出码。
3. **未确认回收的 claim 跨命令 fail closed**：原来"捕获身份失败且 shim 未被 `wait` 确认"保留的是**无 pid** 的 claim，下一次操作视为可清的 `unpublished`。现在数字 pid 指针在捕获身份**之前**就写入，未确认回收留下的是 `claim + 指针`（状态 `unconfirmed`）：后续 `start` / `stop` / `restart` 只验证该 pid 的缺席（`pid_running`），存活或探针未知一律 exit 1 保态，**绝不凭裸 pid 发信号**、绝不 spawn；确认缺席（僵尸 / 不存在）后才按 `gone` 释放。

## 评审返工（第 2 轮）

1. **boot 身份来源钉死**：去掉 `btime` 回退 —— 换回退等于换身份方案，`boot_id` 暂时不可读时 token 由 `boot:…` 变成 `btime:…`，不匹配会被读成"网关已退出"并释放活实例状态。现在只读 `/proc/sys/kernel/random/boot_id`，读不到即 `unknown`（不产生 token）；`btime:` token 与两段式 token 一样按 `invalid` 拒绝。
2. **无指针的同代号 claim 不得被假定为"没 spawn"**：指针写入可能失败（ENOSPC）、launcher 也可能在写指针前退出，所以 `claim`（无指针）不再可清 —— `unpublished` 进入 `UNVERIFIABLE`，`start` / `stop` / `restart` / `status` 一律 exit 1 保态，并给出人工核实与手工清理步骤（`ps -ef | grep test_env_exec` 后删 `.test-env/{lock,pid,build-info.json}`）；只有**本次失败已确认回收**时才就地清理。
3. **真实断管的退出码**：`log_quiet` 先重新 `flush` 确认 stdout 真的坏了（避免把测试里伪造的 `BrokenPipeError` 当成真实断管），再把 stdout `dup2` 到 `/dev/null`，于是解释器退出时的再次 flush 不再返回 **120**；`_start_locked` 提交点之后的收尾、失败路径的提示、`_fail_closed` 与成功的 `stop` / `restart` 结果行统一走它。

## 测试

- 单元（假时钟 / 假进程 / 伪 procfs）：`python3 scripts/tests/test_test_env.py -v` → 108 例通过（跨 boot 同 pid 同 tick ⇒ `gone` 且不发信号、无 `btime` 回退、`boot_id` 暂时不可读 ⇒ `unknown` 保态且恢复后可继续（双方向）、旧两段式 / `btime` token 拒绝、`claim + 指针` 与 `claim` 无指针都跨 `start` / `stop` / `restart` / `status` fail closed、指针写失败（ENOSPC）+ 回收未确认的窗口、确认回收后本次失败可清理）。
- 真实进程（隔离临时状态目录 + 伪 `sag`）：ready 字节前不 exec；字节后 exec 且 **pid 与 `ps` 身份不变**；写端关闭（launcher 死亡）时 shim 以 `EXIT_NO_LAUNCHER` 退出、marker 不出现；发布异常时真实 shim 被回收、claim 被清；ready 之后 stdout 关闭（mock）时网关仍在跑、记录仍完整、`stop` 照常工作；**真实关闭 stdout 读端**（子进程 + 真实 pipe，`Popen(stdout=PIPE)` 后 `p.stdout.close()`）时启动退出码为 **0**、stderr 无 `Exception ignored`（去掉重定向即复现 120）。
- 端到端烟测（真实 `ps` 源、真实信号）：`start` → `pid` 为裸数字、`lock` 为单行 JSON → exec 后身份仍匹配 → `status` 打印 `Identity:` → `stop` 优雅释放；把裸数字指针指向存活进程时 `stop` exit 1 且保态。
- 全轨：`just test-scripts` → 181 例通过。
- 文档：`pnpm -C docs run build` 通过。
