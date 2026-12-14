---
created: 2026-12-14
updated: 2026-12-14
type: 修改
---

# 0005 — 优雅重启：连接 drain、观察流短路与无截止时间的重启

## 动机

用户需求是「sag 服务在重启的时候使用 graceful shutdown，在连接正常结束再重启」。排查后确认关闭路径的两半各有缺陷，且互相掩盖：

1. **网关本身已经是无界 drain，但会被自己的观察流卡死。** `sag-gateway/src/main.rs` 早已 `axum::serve(...).with_graceful_shutdown(shutdown_signal())`：SIGINT / SIGTERM 后停止 accept，hyper 对每个连接 graceful shutdown，serve future 只在**每个连接 future 结束后**才 resolve（axum 0.8.9 `serve/mod.rs`：`break` 出 accept 循环 → `close_tx.closed().await`，无超时、不取消在写响应体）。但管理面板的 `GET /api/inflight` 是一条**无终止条件**的观察流，它唯一的终止条件是 in-flight 注册表的 `watch::Sender` 被 drop —— 那个 sender 属于 `AppState`、被 `axum::serve` 持有的 router 拥有。serve 等连接结束、连接等 registry 被 drop、registry 又被 serve 持有：**循环等待**。面板一开，SIGTERM 就再也退不出去（今天被 test-env 的 5s SIGKILL 掩盖）。
2. **`just test-env restart` 会在 5s 后 SIGKILL。** `restart` 直接复用 `cmd_stop`，`SIGTERM_GRACE_SECS = 5` 到点即 `SIGKILL`。一次正常的模型流（几十秒到几分钟）必然被截断：客户端看到连接中断，且没有 `[DONE]` / `message_stop` 这类终止符。"连接正常结束再重启"在仓库内唯一的重启入口上不成立。

## 需求变更

`architecture/requirements.md` 新增「优雅关闭与连接 drain」小节（`### 优雅关闭与连接 drain`，位于「预期行为」内、「请求生命周期」之前），并把「启动流程」第 10 步改为「停止 accept 新连接并等待已接受连接上的响应全部结束（drain）→ 关闭热重载 → …」。要点：

- 信号后立即停止 accept；已接受连接上的模型流与普通 HTTP 响应都跑到自然结束，进程随后才做后续收尾。
- 网关**没有** drain 截止时间、取消或中断策略；`SIGINT` / `SIGTERM` 行为相同（仅日志文案不同），第二次信号不会升级为强制退出。
- `GET /api/inflight` 是唯一在信号上主动结束的响应：正常 EOF（非错误帧），即使注册表存活；信号之后才第一次被轮询的订阅同样直接 EOF、不补发快照帧。快照帧、心跳、响应头在信号之前不变。
- drain 期间新连接不可用（不是零停机），也不新增 health / readiness / draining 端点，不在 drain 期间返回 503。
- 生产 supervisor 的强制终止必须晚于最长在途响应；仓库不提供生产 unit。`just test-env restart` 无 deadline、永不 SIGKILL；`just test-env stop` 保留 5s SIGTERM → SIGKILL 的应急语义。
- 启动器并发契约：状态迁移由 `.test-env/guard` 的短 `flock` 串行化（不跨 drain 等待，所以显式 `stop` 仍能对正在 drain 的 PID 发信号）；清理与发布按 launcher generation（`lock` 标记里的发布令牌）判定，等待与信号按 OS 进程身份判定。被并发操作取代的 `restart` 以失败退出且不动新实例；PID 被无关进程复用时视为旧进程已退出，不跟随、不再发信号，重启继续。
- 仍非零停机，也不是任意并发命令的原子事务：无 pidfd 时身份复核与 `kill` 是两次系统调用，`guard` 只约束协作的 launcher；遗留的裸 pid / 无令牌 `lock` 没有原始身份（已知限制）。
- 身份探针的语义是"三态"：匹配 / 确认已退出 / 未知。探针失败绝不当成退出，也绝不换源兜底；未知时 drain 等待重试，连续失败约 5s 后 `restart` 以错误退出并保留状态，`stop` 升级前复核失败保留进程与状态。
- 没有 `lock` 的遗留 PID-only 状态在 pid 指针仍指向被观察进程时照常被 `stop` 释放（不再留下 stale 规范指针）。

## 代码变更

| 文件 | 变更 |
|------|------|
| [`sag-gateway/src/main.rs`](../../../../sag-gateway/src/main.rs) | serve 与 drain 收敛成唯一接线点 `serve_with_graceful_shutdown(listener, app, signal)`：建每服务器 `tokio::sync::watch`（不进全局、不加 `AppState` 字段）→ 把接收端作为 `axum::Extension<InflightDrain>` 挂到 router → 在 `with_graceful_shutdown` 的信号 future 里 `await` 真信号后把 watch 翻成 `true`。无 timeout / 无 abort / 无新依赖；`shutdown_signal()`、analytics / watcher 收尾顺序与 `TcpListener::tap_io` 全部不变。drain 完成日志改为 `all connections drained, gateway shut down`（开始仍是 `received SIGTERM/SIGINT, shutting down`）。新增 bin 回归 `graceful_shutdown_ends_dashboard_stream_and_drains_started_response`（真实 localhost + 真实 admin router + gated 合成 SSE）。 |
| [`sag-admin/src/admin_inflight.rs`](../../../../sag-admin/src/admin_inflight.rs) | 新增 `InflightDrain`（包装 `watch::Receiver<bool>`，`draining()` / `wait()`，sender 被 drop 也视为 draining）。`stream_inflight` 增加 `Option<Extension<InflightDrain>>` 参数；流的 `Watching` 状态用 `tokio::select! { biased; _ = drain.wait() => None, step = next_watch_step(...) => step }` 把信号与「快照变化 / 心跳」并列，`Initial` 状态发第一帧前先查 `draining()`。`inflight_stream(rx)` 签名与「等 registry 被 drop」的历史行为保留。 |
| [`sag-router/src/lib.rs`](../../../../sag-router/src/lib.rs) | 重导出 `pub use sag_admin::admin_inflight::InflightDrain;`（网关据此构造 extension）。 |
| [`sag-gateway/Cargo.toml`](../../../../sag-gateway/Cargo.toml) | 仅测试用 dev-dependency：`sag-admin`（真实 admin router）与 `futures-util`（gated body 的 `stream::poll_fn`）。 |
| [`scripts/test-env.py`](../../../../scripts/test-env.py) | `stop` / `restart` 的生命周期重写：`_wait_for_exit(identity, deadline)` 是唯一等待（`deadline=None` 即无界）；`stop` 传 `monotonic() + SIGTERM_GRACE_SECS`，`restart` 传 `None` 且**永不 SIGKILL**，旧进程真正退出后才发布新实例。`stop` 的 5s 兜底、日志与 CLI 保留。两个独立作用域：`ProcessIdentity(pid, token)`（`/proc` start-time；无 procfs 用 `ps` 的 `lstart`；都无则 `kill(pid,0)` 存在性）管等待与信号，`ObservedInstance.generation`（`lock` 标记里的发布令牌，`_acquire_lock` 每次写入新 UUID）管清理与发布。`_ownership_guard()`（`.test-env/guard` 上的 `flock`，永不删除）只包住快照 / 信号发起 / 清理 / `start` 的占用与发布，**不跨 drain 等待**。`_start_locked` 在锁内把陈旧 / 僵尸 pid 与它的 lock、build-info 作为一组清掉再占位（`O_EXCL`）。`_observed_target` 统一收敛缺失 / 损坏 / 陈旧 pid、僵尸、SIGTERM 竞态与遗留（无令牌）状态。 |
| [`scripts/tests/test_test_env.py`](../../../../scripts/tests/test_test_env.py) | 新增 50 例（假时钟 + 假进程 + 伪 procfs + 显式令牌）：`restart` 超过 5s 仍只发 SIGTERM 且旧进程退出后才 start；`stop` 到点 SIGKILL / 及时退出不 SIGKILL；**两个并发 restart**、**restart + 显式 stop + 后续 start**；**PID 复用**（等待立即结束、不向复用者发信号、重启继续）与**复用不改变 generation**；**僵尸 + 既有 lock 的 start**（整组清理后换新令牌占位）；generation 取锁令牌而非 inode/mtime；遗留（无令牌）状态回退；`ps` 便携回退、探针三态与来源钉死、失败重试 / fail closed、PID-only 状态释放、`ps` 静默失败与 `kill(0)` 佐证缺席、`stop` 升级失败非零退出。 |
| [`docs/guide/deployment.md`](../../../guide/deployment.md) | 「优雅关闭」扩写为「优雅关闭与重启」：无自动截止时间、模型流与仪表盘观察流的区别、drain 期间新连接不可用、非终止请求可无限阻塞、supervisor 必须给足时间（仓库无生产 unit）、`restart` 与 `stop` 的语义对照表；测试环境命令注释同步。 |
| [`AGENTS.md`](../../../../AGENTS.md) | 启动顺序里 `restart` / `stop` 的注释改为真实语义；「Agent 工具接入要点」新增一条说明两者停止策略不同（`restart` 无 deadline、不 SIGKILL，需要强制切断用 `stop`）。 |
| [`requirements.md`](../requirements.md) / [`spec.md`](../spec.md) | 需求新增「优雅关闭与连接 drain」；规格新增「优雅关闭：无界 drain + 观察流短路」与「test-env：重启等待真实退出，停止保留兜底」两个决策、启动数据流图的 drain 步骤、不变式与测试策略。 |
| [`docs/spec/CHANGELOG.md`](../../CHANGELOG.md) | 顶部新增本条目。 |

## 行为变更（有意）

| 场景 | 变更前 | 变更后 |
|---|---|---|
| `GET /api/inflight` + 关闭信号 | 流不结束（等 registry 被 drop，而 registry 等 serve 结束），进程无法退出 | 流立即正常 EOF；进程可继续 drain 其余连接 |
| 信号之后才第一次被轮询的 `/api/inflight` 订阅 | 先发一帧连接时快照，再永久挂起 | 直接 EOF，不发帧 |
| 模型流 / 普通响应 + 关闭信号 | 跑到自然结束（不变） | 不变：仍跑到自然结束，无超时 |
| `just test-env restart`（在途模型流 > 5s） | 5s 后 SIGKILL，响应被截断 | 一直等到旧进程自行退出（无 deadline），随后才启动新实例 |
| `just test-env stop` | SIGTERM → 5s → SIGKILL | 不变（应急路径） |
| 僵尸旧进程（Linux 容器） | `kill(pid,0)` 成功 → `start` 报 already running / `stop` 等满 5s 再 SIGKILL、`restart` 永等 | 视为已退出：直接清状态并启动 / 不再等待 |

## 不变式

- 关闭路径只有一个接线点：`serve_with_graceful_shutdown`。`InflightDrain` 的 sender 只在那里被翻成 `true`。
- 网关不给 drain 设超时、不取消在途响应。唯一在信号上提前结束的响应是 `GET /api/inflight`，且以正常 EOF 结束（不合成错误帧、不发终止事件）。
- `InflightDrain` 是可选扩展：没有它时 `inflight_stream` 仅以 registry 被 drop 为终止条件（历史行为一字不变，`sag-router` 的其它消费者不受影响）。
- 快照帧编码、心跳周期、`Cache-Control` / `X-Accel-Buffering` 头在信号之前完全不变。
- `just test-env restart` 永不发 `SIGKILL` 且无 deadline；5s `SIGTERM` → `SIGKILL` 只属于显式 `stop`。
- 所有权判定（清理 / 发布）只用 `ObservedInstance.generation`（`lock` 标记里的发布令牌）；等待与信号只用 `ProcessIdentity`。两者互不替代。
- 身份探针在捕获时钉死来源（`proc` / `ps`），之后只用它；探针失败抛 `ProbeUnavailable`，绝不返回"已退出"、绝不切换来源、没有 `kill(pid, 0)` 存在性兜底（`kill(pid, 0)` 仅用于"`ps` 无行 + 状态 0/1"时的缺席佐证，且只有 `ESRCH` 算缺席）。
- 失败的应急 `stop`（SIGKILL 复核不可用）以 exit 1 退出并保留状态；只有真正完成 SIGKILL 并释放状态才返回 0。
- `.test-env/guard` 永不被清理（重建会换 inode，两个 launcher 可同时持锁）；`flock` 绝不跨 drain 等待，所以显式 `stop` 仍能对 `restart` 正在等的 PID 发信号。
- 进程存活判定统一走 `pid_running`（僵尸视为已退出）；`/proc` 不可读时回退 `pid_alive`。
- analytics 收尾顺序（rollup / rotation → event drain）未被触碰：drain 只延长「serve 返回」之前的等待。

## 测试

Rust：

- `cargo test -p sag-admin --lib admin_inflight` — 8 例。新增 4 例：`public_stream_inflight_keeps_its_one_argument_signature`（公开的一参数 handler 直接调用 + 首帧断言，源码兼容回归），以及`stream_ends_on_shutdown_signal_with_live_registry`（registry 存活时信号即 EOF，心跳周期 60s 远大于测试上界，只有信号能结束它）、`stream_first_polled_after_shutdown_ends_without_a_frame`（信号先于首轮搜索：直接 EOF，无帧）、`pending_snapshot_does_not_outrun_the_drain_signal`（快照与信号同时就绪时 `biased` 让信号赢）。4 个既有用例（帧编码 / 连接时快照 + 变化 / 心跳 / registry 被 drop）保留，只把内部 helper 名改成 `inflight_stream_with`。
- `cargo test -p sag-gateway --bin sag graceful_shutdown` — 1 例 `graceful_shutdown_ends_dashboard_stream_and_drains_started_response`：真实 `TcpListener` + 生产 `serve_with_graceful_shutdown` + 真实 `build_admin_routes`（`/api/inflight`）+ 合成了 `data: first` → 阻塞 → `data: last` 的 SSE handler（`oneshot` 放行，无 sleep 排序）。断言：信号后仪表盘连接 EOF；此时 server 未结束；放行后信号前开始的流仍收到 `data: last`；serve future 只在最后一个连接结束后 resolve。已验证非空转：去掉 extension 接线后该用例在 5s 读超时处失败。

Python：

- `python3 -m unittest discover -s scripts/tests -t scripts` — 135 tests（原 85 + 新增 50；`test_test_env.py` 自身 50 例）。
- `scripts/tests/test_test_env.py`（50 例）用假时钟 + 假进程 + 伪 procfs + 显式发布令牌（不启真进程、不发真信号）：`restart` 在模拟进程 12s 后才退出时仍只发一次 SIGTERM、绝无 SIGKILL、且新实例在退出之后才启动；`stop` 在进程不退时于 5s 边界 SIGKILL、及时退出时不 SIGKILL；**并发**：两个 restart（后到者在 generation 变化后 exit 1，不 spawn、不动新实例）、restart 等待中显式 stop（SIGKILL 切断后 restart 正常发布一个实例，后续 start 被拒绝）；**PID 复用**：等待立即因身份不匹配结束、`stop` 不向复用者发 SIGKILL、重启照常继续、且复用不影响 generation；**僵尸 + 既有 lock** 的 `start` 整组清理并换新令牌；generation 只由锁令牌决定（重写 pid 文件、删锁重建同令牌都不变）；遗留无令牌状态回退到 pid 指针；`ps` 回退；探针三态（瞬时失败重试、连续失败 fail closed、来源钉死）、PID-only 状态释放。四个负向对照已实测：把 generation 判定改成恒真、把身份复核删掉、把整组清理退化成只删 pid，分别让对应用例失败。

## 评审返工（Round 1）

第一轮独立评审提出 4 个 Major，全部属于同一未发布变更的收尾，并入本记录（不另开编号）。

### 1. `stream_inflight` 的公开签名被破坏

`stream_inflight(State<AppState>)` 是 `pub` API（`sag-admin` 是公开 crate）；上一版给它加了第二个参数，`Option<Extension<..>>` 只保证 HTTP 路由行为不变，直接调用 / 函数类型的下游会编译失败。修法：把一参数形式恢复为薄包装（`stream_inflight_response(state, None)`），新增 `pub(crate) stream_inflight_draining` 供 `admin.rs` 路由，二者共享响应构造。新增 `public_stream_inflight_keeps_its_one_argument_signature` 直接以单参数调用并断言首帧，作为源码兼容回归。

### 2. 并发生命周期操作会擦掉替换者的所有权

两个 `restart` 等同一个旧 PID：A 清理并发布新实例后，B 也会无条件删 A 的 pid/lock/build-info 再启动一个 —— 第一个新实例变成未跟踪进程。`restart` 期间执行显式 `stop` 也会造成同样交错。修法：`.test-env/guard`（稳定 inode、**永不删除**，与会被清理重建的 `lock` 区分）上的 `flock` 串行化状态迁移，只覆盖短临界区（快照 / 信号发起 / 清理 / `start` 的占用与发布），**不跨 drain 等待**（所以显式 `stop` 仍能对正在 drain 的 PID 发信号）。所有清理与发布都先比对 launcher generation：不是自己这一代就不删、不覆盖；被取代的 `restart` 以 exit 1 + 日志放弃，绝不 spawn 第二个实例。

### 3. 无界等待跟随可复用的 PID

原实现按"数字 pid 还活着"轮询：旧进程退出、PID 被无关进程复用后，`restart` 会无限等待一个陌生人，`stop` 的 SIGKILL 升级也可能打到它。修法：捕获 OS 级进程身份（`ProcessIdentity`）：Linux 用 `/proc/<pid>/stat` 的 start-time（state `Z` ⇒ 已退出），无 procfs 时用 `ps -o stat= -o lstart=`，两者都不可用时退化为 `kill(pid, 0)` 存在性；等待、SIGTERM、SIGKILL 升级前都做身份复核，身份变化即视为"我们的进程已退出"，绝不向复用者发信号。平台限制（无 pidfd ⇒ 复核与 `kill` 是两次系统调用；`ps` 只有秒级精度；遗留裸 pid 没有原始身份）写进 deployment 与 spec。

### 4. 僵尸感知的 `start` 只删 pid、留下 lock

`pid_running` 把 Linux 僵尸判为已退出后，`cmd_start` 只删 pid 文件，随后 `_acquire_lock` 因旧 lock 存在而失败，且唯一的规范指针已被删除。修法：`start` 的陈旧 / 僵尸判定与清理移入 `_start_locked`（持锁临界区内），把 pid + lock + build-info 作为**一组**清掉再 `O_EXCL` 占位；新增 `test_start_clears_zombie_group_with_existing_lock`（僵尸 + 既有 lock）覆盖。

### 后续修正（generation 的载体）

返工中间版本一度用 pid 文件的 `(st_ino, st_mtime_ns)` 当 generation，依赖"每次发布都有新 inode"——该前提不成立：`restart` / `stop` / `start` 都会先删旧 pid 再发布，inode 可能被回收，慢等待者手里的元组会与新一代撞上。改为**发布令牌**：`_acquire_lock` 在占位时把新 UUID 写进既有 `lock` 标记，`_state_generation()` 读该令牌；不新增状态文件、不依赖任何可回收元数据，测试用显式令牌，不依赖分配结果。遗留（无令牌）`lock` 回退到"无更新发布 + pid 指针一致"。同时把"PID 复用"的语义纠正为：复用只让 OS 身份不匹配（=我们的进程退出了），**不影响** generation，因此正常 `restart` 继续而不是放弃。

## 评审返工（Round 2）

第二轮独立评审提出 2 个 Major，同样并入本未发布变更。

### 1. 身份探针失败被当成"旧进程已退出"

原实现把任何 `ps` 非零/空输出都当作"进程不存在"，`subprocess` 执行失败时退化为 `existence:<pid>` 令牌，Linux 上 `/proc` 瞬时读失败还会**切换**到 `ps` 令牌 —— 而 `_wait_for_exit` 把"任何 token 不匹配"当作退出。后果：macOS 上模型流还在 drain 时一次瞬时 `ps` 失败，`restart` 立刻判定网关已退出、删状态并抢先启动替代实例；`start` 里的一次短探测失败也会误清活实例的所有权。

修法（三态 + 来源钉死 + fail closed）：

- `ProcessIdentity` 增加 `source`（`proc` / `ps`），在捕获时**钉死**：`_probe_identity` 只用该来源，绝不在失败时换源（换源会让 token 形状变化，读成假退出）；`kill(pid, 0)` 存在性兜底被删除（它无法区分复用，也正是被误用的那类"猜测"）。
- 新增 `ProbeUnavailable`：读 `/proc` 的非 ENOENT 错误、无法解析的 stat、`ps` 起不来（exec/OSError）、`ps` 带 stderr 的失败、无法解析的 `ps` 输出，全部抛它。确认退出的判据收窄为：stat ENOENT、僵尸 state `Z`、`ps` 无匹配（空 stdout 且 returncode 0，或空 stdout + 非零 + 空 stderr）。
- 等待：`_wait_for_exit` 把探针失败当"还没退出"重试；无界等待连续失败 `PROBE_ERROR_LIMIT`（25 ≈ 5s）后抛错，`cmd_restart` 捕获后以可操作错误退出并**保留状态、不发信号、不启动**；有界等待（`stop`）只受 deadline 约束，升级前复核失败（`_send_signal` 抛错）则保留进程与状态。
- 初始探测同样 fail closed：`_observed_target`（stop/restart 快照）失败即拒绝触碰状态；`_start_locked` 的存活判定失败即拒绝清理与启动；`cmd_status` 打印 `unknown (...)`。

### 2. PID-only（遗留）状态永远不会被 `stop` 释放

`_release_if_ours` 在 `_state_generation()` 为 `None` 时直接返回，而 `_observed_target` / `_state_is_ours` 明确支持"只有 pid 文件、没有 `lock`"的遗留状态：`stop` 成功终止网关后却留下 pid 指针（graceful、raced、SIGKILL 三条路径都是），之后 OS 复用该 pid 时还可能误伤无关进程。

修法：`_release_if_ours` 改为以 `_state_is_ours` 作为唯一所有权判定 —— 令牌一致、或遗留状态「尚无更新发布 + pid 指针仍指向被观察进程」均可释放；已被重新发布的状态依旧不动（诊断文案按 `current is None` 区分"已释放"与"新实例"）。

### 测试（Round 2）

`scripts/tests/test_test_env.py` 由 28 例增至 **42** 例，新增：探针三态与来源钉死（瞬时 `/proc` 失败不切源、`ps` exec 失败/带 stderr 失败为 unknown、截断 stat 为 unknown、两来源 token 不互换）、`_wait_for_exit` 的瞬时失败重试 / 上限放弃 / 有界等待不抛、命令级 fail closed（`restart` 信号前未知、drain 中持续未知、drain 中失败后恢复、`stop` 升级前未知、`start` 存活未知）、PID-only 状态的 graceful / forced 释放与并发替换保护。负向对照：把探针异常改回"当作退出"→ 6 个用例失败；把 `_release_if_ours` 改回"无锁即返回"→ 两个 PID-only 释放用例失败。

## 评审返工（Round 3）

第三轮（Oracle 裁决）只批准两处窄修正。

### 1. `ps` 静默失败仍被当成确认退出

`ps` 子进程被信号杀死时 Python 返回**负返回码**、stdout/stderr 皆空，旧代码把"空输出 + 空 stderr"直接判为进程不存在；空输出 + 状态 0 时连诊断行都不检查。于是 drain 中一次 `ps` 被杀（系统压力下很现实）就会结束等待、清状态并抢跑替代实例。

修法（`_token_from_ps`）：

- 负返回码（`ps` 被信号杀）⇒ `ProbeUnavailable`，先于任何空输出判断；
- 空输出：有诊断（stderr 非空）⇒ 未知；状态不在 {0, 1}（含意外正值）⇒ 未知；状态为 0/1 且无诊断 ⇒ 仅作**候选缺席**，再用 `kill(pid, 0)` 佐证 —— 只有 `ESRCH`（且 pid 为正）才确认缺席，`kill` 成功（进程仍在）或 `EPERM` 均为未知；`pid <= 0` 直接未知（`kill(0, 0)` 指向进程组，绝不用它探测）；
- 有效行 + 状态 0 ⇒ 照旧返回令牌（僵尸 state `Z` ⇒ 缺席）；有效行 + 其他状态 ⇒ 未知；
- `kill(pid, 0)` 只用于这一步佐证：**不产生身份令牌、不授权发信号**，来源钉死与"无存在性兜底"的核心语义不变（"没有 `kill(0)` 身份兜底"仍然成立，新增的只是缺席佐证）。

### 2. 失败的应急 `stop` 以 0 退出

SIGKILL 升级前身份复核不可用时只打 ERR 就返回，CLI 退出码仍是 0，自动化会把"没杀成"当成"已停止"。修法：该分支（以及此前的 SIGTERM 前复核分支）都以 **exit 1** 退出，状态与进程都保留。

### 测试（Round 3）

`scripts/tests/test_test_env.py` 42 → **50** 例：`_token_from_ps` 的直接状态矩阵（状态 0/1 + `ESRCH` 确认缺席、状态 0/1 但进程仍存在 / EPERM 为未知、静默 `-9` 为未知、意外状态 2/3/255 为未知、空输出 + 诊断未知、非正 pid 不触发 `kill(0, 0)`）、以及一条**真实 `ps` 结果序列贯穿 `restart`** 的回归（匹配行 → 匹配行 → 静默 `-9` → 匹配行 → 无行状态 1 + `ESRCH`）：在确认缺席之前断言 pid 与 generation 未变、无 spawn、无 `SIGKILL`，之后恰好一个替代实例；`stop` 升级复核不可用改为断言 exit 1 + 只发过 SIGTERM + 所有权不变。负向对照：把 `-9`/意外状态改回"缺席"、去掉 `kill(0)` 佐证 → 对应 9 个用例失败；把 `stop` 的 `sys.exit(1)` 改回 `return` → 对应用例失败。

## 已知边界 / 未做

- **不提供生产 unit**，也不假设 systemd / docker 的 stop 超时；文档明确说明强制终止早于最长响应即会截断。
- 未加 drain 超时、draining 状态端点、`503` 拒绝新请求、第二次信号强制退出、配置项或 `AppState` 字段：均为有意排除（需求只要求"连接正常结束再重启"）。
- `scripts/dev.py`（watchexec 的 5s `killpg(SIGKILL)`）与 OS supervisor 未改动：开发轨是"改代码即重建"，不属于本次重启语义。
- `restart` 仍不是零停机切换：旧进程退出前没有新实例，端口空窗期内请求会失败。
- 并发契约的边界：`flock` 只约束协作的 launcher（不约束外部 `kill`）；没有 pidfd 时身份复核与 `kill` 是两次系统调用（`guard` 把窗口压到临界区内但非原子）；`ps` 的 `lstart` 只有秒级精度；遗留的裸 pid / 无令牌 `lock` 没有原始身份，无法区分"旧进程退出"与"新 launcher 复用了同一 pid"。
- 探针不可用的代价：身份源持续不可读时，无界 drain 等待会在约 5s 后放弃（`restart` 以错误退出、保留状态），即"未知"优先于"完成重启"；这是 fail closed 的有意取舍，不是退化为猜测。`ps` 对超出 pid 范围的号会写 stderr 并退出非零，因此这类（只可能来自损坏状态）被判为 unknown 而非 gone。
- `kill(pid, 0)` 佐证会多一次系统调用（只在候选缺席时），并且可能让"PID 被复用但 `ps` 看不到"的场景推迟重启——这是有意的取舍：宁可晚重启，也不释放活实例的状态。
- 没有对"上游永不结束"的模型流做端到端验证（那正是"无限期等待"的有意行为）。
