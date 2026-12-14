---
created: 2026-06-03
updated: 2026-12-14
---

# 架构 — 规格

## 关键文件

- [Cargo.toml](../../../Cargo.toml) — workspace 定义
- [sag-gateway/src/main.rs](../../../sag-gateway/src/main.rs) — 启动编排
- [sag-gateway/src/tracing_init.rs](../../../sag-gateway/src/tracing_init.rs) — tracing 初始化
- [sag-core/src/lib.rs](../../../sag-core/src/lib.rs) — 共享类型导出
- [sag-router/src/lib.rs](../../../sag-router/src/lib.rs) — 路由器构建
- [sag-router/src/routes.rs](../../../sag-router/src/routes.rs) — 中间件链与响应压缩层
- [sag-gateway/src/ui_routes/mod.rs](../../../sag-gateway/src/ui_routes/mod.rs) — 内嵌 UI serve（SPA fallback）
- [sag-admin/src/admin_inflight.rs](../../../sag-admin/src/admin_inflight.rs) — `/api/inflight` SSE 与关闭信号短路
- [scripts/test-env.py](../../../scripts/test-env.py) — test-env launcher（`stop` / `restart` 的进程生命周期策略）
- [sag-ui/scripts/postbuild-compress.mjs](../../../sag-ui/scripts/postbuild-compress.mjs) — UI 构建期预压缩
- [sag-ui/vite.config.ts](../../../sag-ui/vite.config.ts) — Vite 构建配置（`vendor-chart` 分包）

## 核心设计

### 启动数据流

```mermaid
flowchart TD
    A[resolve_config_path] --> B[peek_logging_config]
    B --> C[tracing_init]
    C --> D[cleanup_old_logs]
    D --> E[load_config]
    E --> F[spawn_hot_reload]
    F --> G[init analytics collector]
    G --> H[build provider registry]
    H --> I[build axum router]
    I --> J[serve_with_graceful_shutdown: bind + serve]
    J --> K[shutdown_signal: SIGINT / SIGTERM]
    K --> L[翻 drain watch + stop accept + 等待已有连接全部结束]
    L --> M[hot_reload shutdown]
    M --> N[WorkerGuard drop → flush logs]
```

## 关键决策

### 优雅关闭：无界 drain + 观察流短路

关闭路径只有一个接线点：`sag-gateway/src/main.rs` 的 `serve_with_graceful_shutdown`。它做三件事，顺序即语义：

1. 建一个**每服务器**的 `tokio::sync::watch` 通道（不进全局状态，也不加 `AppState` 字段）；
2. 把接收端作为 `axum::Extension<InflightDrain>` 挂到 router 上 —— 注意这层是 `Router::layer`，所以只覆盖 `build_router` 返回时已注册的路由；
3. 在 `axum::serve(...).with_graceful_shutdown(...)` 的信号 future 里，先 `await` 真正的 `shutdown_signal()`，再把 watch 翻成 `true`。

`axum::serve`（axum 0.8.9，hyper 1.x）在信号后的行为是本决策的前提：stop accept、对每个连接调 `conn.graceful_shutdown()`，然后等 `close_tx.closed()` —— 即**等每个连接 future 自己结束**，没有超时，也不会中途取消在写的响应体。因此网关不加 timeout 就等于「让在途响应自然结束」；加了 timeout 就变成「到点截断」，与本需求相反。

**唯一需要主动短路的是 `GET /api/inflight`**。它的终止条件原本只有「in-flight 注册表的 `watch::Sender` 被 drop」，而那个 sender 属于 `AppState`、被 `axum::serve` 持有的 router 拥有 —— serve 等连接结束、连接等 registry 被 drop、registry 又被 serve 持有，形成循环等待。修法是给这条**无界观察流**一个独立的终止信号：`InflightDrain` 实现 `draining()`（读 `*rx.borrow()`）与 `wait()`（`if draining { return }` + `rx.changed()`；sender 被 drop 也视作 draining），流在 `Watching` 状态用 `tokio::select! { biased; _ = drain.wait() => None, step = next_watch_step(...) => step }` 把它与「快照变化 / 心跳超时」并列；`biased` 保证信号与快照同时就绪时信号赢，不会多吐一帧。`Initial` 状态在发第一帧前先查 `draining()`，所以**信号之后才第一次被轮询的订阅直接 EOF**。

扩展是可选的（`Option<Extension<InflightDrain>>`）：没有它时 `inflight_stream` 保持历史行为（等 registry 被 drop），`sag-router` 的其它消费者不受影响。模型流完全不接这个信号 —— 它们靠 body 自然结束，这正是"模型流跑完、仪表盘立即关"的差别。

**Trade-off**：不设超时意味着"重启可能无限期等待"，但这正是需求的语义；把截止时间交给 supervisor 与显式 `stop`，网关不替用户决定截断点。否决的方案：给 serve 套 `tokio::time::timeout` 后强制结束（会截断正在写的响应，且让"连接正常结束再重启"不成立）；把 draining 状态放进 `AppState`（把关闭信号耦进 `sag-state`，且 `AppState` 会被 router 持有，仍然是同一个循环）。

### test-env：发布期持久化身份 + exec 握手 + 三态分类

`scripts/test-env.py` 的 `stop` / `restart` / `start` / `status` 都在**动作之前**先对 `.test-env` 做一次分类（`_classify_state`），因为 pid 数字本身不可信：网关退出后内核会把同一个号发给无关进程。

**产物分工**：

| 产物 | 内容 | 作用 |
|---|---|---|
| `.test-env/pid` | 一行裸数字 | canonical pointer；刻意**不含身份** —— `kill $(cat .test-env/pid)`、旧脚本与人工排查都依赖它，而"只有数字"的状态永不被采纳 |
| `.test-env/lock` | 单行 JSON：`{"v":2,"generation":"<uuid>","pid":<int>\|null,"source":"proc"\|"ps","token":"<token>"}` | claim（`pid:null`，spawn 前）→ 完整记录（捕获身份后原子替换）；generation 仍是所有权判定 |
| `.test-env/guard` | 空文件（稳定 inode） | 短 `flock` |

身份记录放在 `lock`（而不是 pid 文件的多行格式，也不是第三份文件）的理由：多行 pid 文件会破坏"pid 文件是裸数字"的对外契约；独立身份文件会引入"指针已写、身份未写"的半状态。放进 `lock` 则与既有 claim / generation 同源 —— **一个产物、一次原子替换，把 generation + pid + incarnation 绑在一起**。

**发布顺序（publish-then-release）**：`start` 不直接 spawn 网关，而 spawn `scripts/test_env_exec.py`（exec shim）。shim 用 `pass_fds` 继承 pipe 读端并阻塞读取（无 `preexec_fn`）；launcher 在它仍是 shim 时**先写裸数字指针**、捕获身份后原子写完整记录与 build-info，**最后**写一个 ready 字节，shim 收到后 `execv` 真正的二进制且 **pid 不变**（exec 不改变 start-time / `lstart`，所以发布时记下的身份对网关同样有效）。

四条不变式：

- 发布成功前绝不执行；launcher 死亡（写端关闭）时 shim 读到 EOF 就以 `EXIT_NO_LAUNCHER` 退出、永不 exec。
- **ready 字节是不可逆提交点**：此后（包括 `close()`、`log()` 的 `flush()` 撞上已关闭的 stdout）任何异常都**不得**进入回收 / 清理路径 —— 网关已在跑且状态已发布，回收它会截断在途请求并丢掉活实例状态。提交点之后的收尾只做 best-effort（`suppress(OSError)`），成功的 `stop` / `restart` 的结果行同理（`log_quiet`）。
- 提交点之后 stdout 真正断管（读端关闭）：`log_quiet` 检测到**真实** `flush` 失败后把 stdout `dup2` 到 `/dev/null`，避免解释器退出时的再次 flush 把成功的启动变成 **exit 120**（仅真实断管时重定向，绝不动别人的 stdout）。
- 提交点之前失败必须**确认回收**（关写端 → EOF → 有界 `wait` → 必要时 SIGTERM），确认到 ⇒ 清 claim（此时即便指针写失败也可清）；确认不到 ⇒ 保留状态 + exit 1，不谎报已清理。
- 保留的"未确认回收"状态分两种、都 fail closed：**claim + 裸数字指针**（指针尽早写，便于后续核实）⇒ 后续命令只能验证该 pid 的缺席（`pid_running`），存活 / 探针未知一律 `unconfirmed`；**claim 无指针**（指针写入失败或 launcher 在写指针前退出）⇒ `unpublished`，因为无法证明"没 spawn 过"。两者都**绝不凭裸 pid 发信号**、绝不清理、绝不 spawn，只提示人工核实与手工清理；确认缺席（僵尸 / 不存在）后才按 `gone` 释放。

**分类矩阵**（`_classify_state` 只读、不需要 guard；改状态者在 guard 内调用）：

| 观测 | 判定 | 动作 |
|---|---|---|
| 无指针且无记录（或仅遗留裸令牌） | `absent` | 无可停；`start` 整组清掉遗留 lock/build-info 后占位 |
| 完整记录 + 指针一致 + token 匹配 | `ours` | `stop` / `restart` 可发信号 |
| 完整记录 + token 不匹配（已退出 / 僵尸 / 号被复用） | `gone` | 释放死 claim，不发信号 |
| 探针抛 `ProbeUnavailable` | `unknown` | 不发信号、不清理、exit 1 |
| 只有裸数字 / 无身份记录且进程存活 | `legacy` | 绝不采纳、绝不发信号、绝不清理，exit 1 提示人工核实 |
| claim 记录（`pid:null`）+ 无指针 | `unpublished` | 无法证明"没 spawn 过"（指针写入本身可能失败，如 ENOSPC）：fail closed 保态，提示人工核实后可手工删除 |
| claim 记录（`pid:null`）+ 有指针 | `unconfirmed` | 指针可能是未回收的 exec shim：**绝不凭 pid 发信号**，也不清理；只有 `pid_running` 确认缺席才转为 `gone` |
| 完整记录但无指针 / 指针与记录不一致 / 记录不可解析 | `dangling` / `invalid` | exit 1，什么都不动 |

**探针三态与来源钉死**（沿用 0005，本次扩两处）：

- `/proc/<pid>/stat` 的 ENOENT **不再直接等于"已退出"**：先确认 procfs 仍可信（`PROC_ROOT` 是目录且 `self/stat` 可读），再用 `kill(pid, 0)` 佐证 —— 只有 `ESRCH` 才算确认退出；成功 / EPERM / procfs 不可信一律 `unknown`。这堵住了"procfs 被卸载/覆盖后所有 pid 都读成退出"。
- proc token **带 boot 标签，且来源钉死**：`proc-starttime:boot:<boot_id>:<ticks>` —— 唯一来源是 `/proc/sys/kernel/random/boot_id`。start-time 只是"自本次启动以来的 tick"，重启后不同进程可能复用同 pid **且** 同 tick；带上 boot 后，跨重启的记录必然 token 不匹配 ⇒ 分类为 `gone`（释放死 claim，绝不发信号）。**不设 `btime` 之类回退**：换来源等于换身份方案，`boot_id` 暂时读不到时若回退，token 由 `boot:…` 变成 `btime:…`，不匹配会被读成"网关已退出"并释放活实例状态 —— 因此读不到 `boot_id` 一律 `unknown`（不产生 token）。同理，`proc-starttime:<ticks>`（发布前）与 `proc-starttime:btime:<epoch>:<ticks>`（不同方案）都无法验证，按 `invalid` 拒绝（fail closed，不比较、不发送）。
- `stop` 的 SIGKILL 之后不再 `sleep(0.5)` 就宣布成功：改为 `SIGKILL_CONFIRM_SECS`（2s）有界确认（`_confirm_exit`），确认退出才释放 claim；超时仍存活 ⇒ exit 1 保态；确认期探针未知 ⇒ exit 1 保态（"未知"既不是"已退出"也不是"还活着"）。
- `ps` 路径的三态保持 0005 的语义（无行 + 正常状态 0/1 + `ESRCH` 才算缺席）；`kill(pid, 0)` 只作缺席佐证，永不产生身份令牌、永不授权发信号。

- **为什么把 generation 与身份分开**：只用 OS 身份判所有权，会把"旧进程退出 + pid 被复用（状态没人改）"误判成"新实例接管"；只用 generation 判存活，则 pid 复用时会把陌生进程当成自己的实例继续等待/发信号。两者混用正是要避免的。
- **遗留回退**：早期 `lock` 没有令牌（空文件），或状态里根本没有 `lock`（PID-only）。此时没有 generation 可比，`_state_is_ours` 退化为「尚无更新发布 + pid 指针一致」；该回退只在遗留状态上生效，且**遗留状态在进程存活时一律 `legacy` → fail closed**（见矩阵），因此回退只出现在"已确认退出 / 僵尸"的清理路径。
- `_ownership_guard()` 是 `.test-env/guard`（稳定 inode、永不删除）上的 `flock(LOCK_EX)`，只覆盖短临界区：快照 / 信号发起（含身份复核）/ 清理 / `start` 的占用与发布。**drain 等待期间不持锁**，所以显式 `stop` 仍能对 `restart` 正在等的 PID 发信号。`O_EXCL` 创建的 `lock` 仍是"实例已占用"的标记，`_start_locked` 在锁内把陈旧/僵尸/未完成 claim 与它的 lock/build-info 作为**一组**清掉再占位。
- `restart`：`SIGTERM` → 无界等待（identity）→ 持锁判定 generation：仍是自己 ⇒ 清理并发布；已被重新发布 ⇒ 放弃（exit 1，不动新手实例）；已被释放 ⇒ 直接发布新实例。没有 deadline，也不发 `SIGKILL`。
- 平台限制：Python 未暴露 `pidfd_send_signal`，身份复核与 `kill` 是两次系统调用（`guard` 把 TOCTOU 压到临界区内，但仍不是原子）；`ps` 的 `lstart` 只有秒级精度；`guard` 只约束协作的 launcher，不约束外部 `kill`；**本次之前发布的裸 pid 状态没有原始身份**，升级后旧实例仍在运行时 `stop` / `restart` / `start` 一律 exit 1 提示人工核实并自行停进程，状态只在一个**确认退出**之后被释放 —— 刻意的运维代价，换取"绝不把复用 pid 的陌生进程当网关"。
- 探针不可用时的语义：drain 等待把失败当"还没退出"重试（不重置换源、不当作退出）；`restart` 的无界等待在连续 `PROBE_ERROR_LIMIT` 次失败（约 5s）后抛 `ProbeUnavailable` 并以可操作性错误退出（状态与进程都保留）；`stop` 的有界等待只受 deadline 约束，升级前复核失败或 SIGKILL 确认失败/未知则 **exit 1** 并保留进程与状态；`start` 的存活判定未知时拒绝清理与启动；`status` 打印 `unknown (...)`。
### 响应压缩：三层各管一段

| 层 | 覆盖对象 | 时机 | 代价 |
|------|------|------|------|
| SSE 防护头 | 所有 `text/event-stream` 响应 | 运行期（仅设头） | 零 |
| UI 预压缩 | `sag-ui/dist/` 下的文本产物 | 构建期（brotli q11 / gzip 9） | 嵌入体积 ≈ 715 KiB（当前 55 个 `.br` + 53 个 `.gz` 实测 732,111 B） |
| 动态压缩层 | ≥ 1 KiB（含 1024 字节整）的 API 响应 | 运行期（`Fastest`） | 每请求一次快速编码 |

**Trade-off**：内嵌 UI 与 API 响应走不同路径，不是实现分裂，而是中间件挂载顺序的必然结果 —— `build_router` 的 `.layer()` 只对当时已注册的路由生效，`main.rs` 在 `build_router` 返回后才 `.fallback(ui_handler)`，UI fallback 永远不经过压缩层 / CORS / body limit / `http_log`。因此 UI 侧的 `Content-Encoding` / `Vary` / `Cache-Control` 必须由 handler 自己设。

**动态压缩 predicate**：不用 tower-http 的 `DefaultPredicate`（尺寸下限 32 字节，对网关响应太低），改取 `SizeAbove(1024) ∧ ¬SSE ∧ ¬GRPC ∧ ¬IMAGES`。`SizeAbove` 把「尺寸未知」视为可压缩，而 SSE 正是尺寸未知，所以 SSE 必须显式排除。级别取 `CompressionLevel::Fastest`：网关延迟敏感，压缩比的边际收益不如 CPU 时间。默认开启，无配置开关。

**压缩层必须在 `http_log` 之外**：`log_http` 缓冲响应体以记录明文预览与 `content-length`；若压缩层在其内侧，日志会记录压缩后的乱码且 `content-length` 被 tower-http 移除。

**已知边界**：`Accept-Encoding: identity;q=0` 时 tower-http 返回 406（无可用编码），不额外兜底；该 406 对 SSE 路径同样生效（发生在 predicate 判定之前）。

### 发布二进制体积：release profile + UI 分包

根 `Cargo.toml` 的 `[profile.release]` 取 `lto = "thin"`、`codegen-units = 1`、`strip = "symbols"`：内嵌 UI 后单二进制体积是第一观感，`strip` 去符号表、cgu=1 让跨 crate 内联更充分。代价是构建变慢（决策阶段单次采样：体积 −34%、构建时长 +31.6%）与 panic backtrace 无符号名。注意 `.cargo/config.toml` 曾把 `[profile.release] codegen-units` 设为 16 **覆盖** manifest 的同名字段（cargo 配置优先级高于 manifest），使 cgu=1 在本地与 CI 均失效；该覆盖行已删除，cgu=1 现生效。`.cargo/config.toml` 现已不含**任何** `[profile.release]` 覆盖（连重复写一遍的 `lto = "thin"` 也已删除），release 调优的唯一来源是根 `Cargo.toml`——改体积只需改 manifest。文件里保留的 `[profile.dev] codegen-units = 256` 是开发构建专用（加快本地链接），manifest 无同名字段可被遮盖。

前端侧对应的是 chunk 结构：`sag-ui/vite.config.ts` 用 rolldown 的 `output.codeSplitting.groups` 把 chart.js / vue-chartjs 拆成独立 `vendor-chart`（`AnalyticsPage` 258 kB → 95.52 kB，`vendor-chart` 162.76 kB），两 chunk 各带 content hash —— 改页面不再让图表库缓存失效（`assets/**` 是 `immutable` 一年）。首屏 `modulepreload` 仍为 11 条，`vendor-chart` 不在其中。

### 日志输出：TTY 检测 + 双重路径

日志根据 `std::io::stdout().is_terminal()` 选择输出目标：
- **TTY（开发）**：仅输出到 stdout，保持开发体验简洁
- **非 TTY（生产/test-env）**：写入 `$XDG_STATE_HOME/sag/logs/sag.*.log` 每日轮转文件

**Trade-off**: 生产环境中 stdout/stderr 被 DEVNULL 丢弃，日志仅存于文件。意味着 `panic!` 导致的非 tracing 输出会丢失。但 tracing 覆盖了所有正常的日志路径，panic 消息通过 tracing-subscriber 的 panic hook 也能捕获。

### 单一二进制 vs 微服务

SAG 选择单进程架构，所有功能在一个二进制中。

**Trade-off**: 
- ✅ 部署简单（一个文件）、无进程间通信开销、资源开销低
- ❌ 无法独立扩缩容子功能、一个模块 panic 影响全局

对于 LLM 网关的场景，请求量瓶颈在上游 API 而非网关本身，单进程架构足够。

### 共享状态：Arc + RwLock

所有共享状态（providers、config、analytics）通过 `Arc<RwLock<T>>` 在线程间共享。

**Trade-off**: `RwLock` 在读多写少场景（路由查询远多于配置更新）下比 `Mutex` 高效。但也意味着需要显式 `.read().await` / `.write().await`，不能隐式地跨 `.await` 持有锁。

### WorkerGuard 生命周期

`tracing_appender::non_blocking()` 返回 `(NonBlocking, WorkerGuard)`。Guard 管理一个后台线程，drop 时 flush 并关闭。

Guard 在 `main()` 中声明为第一个局部变量，利用 Rust 的**反向 drop 顺序**确保它在所有其它资源之后释放——包括 `hot_reload_handle` 和 axum server。这保证了所有 tracing 消息在进程退出前被 flush。

## 版本升级脚本

版本唯一源是根 `Cargo.toml` 的 `[workspace.package] version`；9 个成员 crate 通过 `version.workspace = true` 继承，升级脚本不再改写成员 `Cargo.toml`。一次升级只写入并提交四类文件：根 `Cargo.toml`、`Cargo.lock`（成员条目以 crate 名从根版本 (旧, 新) 推导）、`sag-ui/package.json`、`docs/package.json`。

`scripts/release.py` 将每个版本源文件实际修改后的路径收集为候选变更文件，行为与 `bumpp` 的 `updatedFiles` 类似：只有检测到替换的文件才进入候选列表。自动提交前通过 `git ls-files --cached` 过滤候选列表，仅向 `git commit -- <paths>` 传入已被 Git 跟踪的路径。

因此，Cargo workspace 即使因项目策略将 `Cargo.lock` 放入 `.gitignore`，脚本仍会同步本地 lockfile，但会跳过该文件的自动提交，不会因无效 pathspec 失败。其它未跟踪或忽略的版本文件遵循同样规则。

CI 的版本门禁（`.github/workflows/release.yml`）同样从根 `Cargo.toml` 的 `[workspace.package] version` 读取，维持单一版本源。

## 不变式

- `sag-core` 不依赖任何工作区子包
- dependents 只向下依赖（无循环依赖）
- 配置文件路径解析支持 `--config <path>`、`--config=<path>`、位置参数三种形式
- Shutdown 顺序：server（drain 到最后一个连接结束）→ hot_reload → analytics → WorkerGuard
- 网关不给 drain 设超时、不取消在途响应；唯一在信号上提前结束的响应是 `GET /api/inflight` 观察流（`InflightDrain`），且它以正常 EOF 结束、不合成错误帧
- `serve_with_graceful_shutdown` 是唯一的 serve / drain 接线点；`InflightDrain` 的 sender 只在那里的信号 future 里翻成 `true`
- `/api/inflight` 的 drain 短路是**可选扩展**：缺少 `InflightDrain` 时流只在 registry 被 drop 时结束（历史行为）
- `just test-env restart` 永不发 `SIGKILL` 且无 deadline；`just test-env stop` 的 5s `SIGTERM` → `SIGKILL` 只属于显式 `stop`，且 SIGKILL 之后必须经 `SIGKILL_CONFIRM_SECS` 有界确认才释放状态
- `.test-env/pid` 永远是一行裸数字；进程身份只存在于 `lock` 的发布记录（`generation + pid + source + token` 同一次原子替换），`pid` / `lock` 的记录不一致即 `invalid`（fail closed）
- 只有数字、没有身份记录的**遗留状态**在进程存活时一律 `legacy`：绝不采纳、绝不发信号、绝不清理；只有确认退出 / 僵尸才释放
- 持久化身份必须能区分启动周期，且来源钉死：proc token 形如 `proc-starttime:boot:<boot_id>:<ticks>`，唯一来源 `/proc/sys/kernel/random/boot_id`（**不设 `btime` 等回退** —— 换来源会让"boot_id 暂时读不到"变成"网关已退出"）；读不到 boot_id ⇒ 探针 `unknown`（不产生 token）；两段式旧 proc token 与 `btime:` token 一律按 `invalid` 拒绝
- ready 字节是 `start` 的最后一步，也是**不可逆提交点**：提交之后的任何异常（含 stdout 关闭导致的 `flush` 失败）都不得回收进程或清理状态；提交前失败必须先确认 shim 回收（关写端 → EOF → 有界 `wait`），确认不到就保留状态并非零退出
- `claim + 指针` 与 `claim` 无指针（未确认回收）状态永不被当作"可清"：前者只验证该 pid 的缺席，后者无法证明"没 spawn 过"；两者存活 / 未知一律 fail closed，绝不凭裸 pid 发信号
- 成功提交后 stdout 真实断管时，`log_quiet` 把 stdout `dup2` 到 `/dev/null`（只在真实 `flush` 失败时），成功的 `start` / `stop` / `restart` 退出码不得被解释器退出 flush 改成 120
- 进程存活/身份判定只用 `_capture_identity` / `_probe_identity`（来源在捕获时钉死：`/proc` start-time 或 `ps`；僵尸 state `Z` 一律视为已退出；探针失败抛 `ProbeUnavailable`，绝不返回"已退出"）
- 探针错误与"已退出"绝不混用：只有成功读到的可比 token，或 `/proc` ENOENT **且** procfs 仍可信（`self/stat` 可读）**且** `kill(pid, 0)` 返回 `ESRCH`，或 `ps` 无输出 + 正常状态 0/1 + `kill(pid, 0)` 的 `ESRCH`，才能判定退出；`kill(pid, 0)` 的成功/EPERM 一律是未知，而且它永远不产生身份令牌
- 所有权只用 `_state_generation()`（`lock` 标记里的发布令牌，每次占用实例由 `_acquire_lock` 写入新 UUID）；OS 身份绝不参与清理/发布判定，generation 绝不参与等待/信号判定，且 generation 不依赖 inode / 时间戳等可回收元数据
- `.test-env/guard` 永不被 `_cleanup_state` 删除（重建会换 inode，两个 launcher 可同时持锁）；`flock` 不跨 drain 等待持有
- `lock` 标记只在 `_start_locked` 的持锁临界区内以 `O_EXCL` 创建并写入 claim 记录（`pid:null`），完整记录随后以原子替换写入；`_cleanup_state` 连同 pid / build-info 一起删除它
- `start` 的 spawn 目标是 `scripts/test_env_exec.py`（exec shim），不是二进制本身；shim 只用 `pass_fds` 继承 pipe 读端，`start` 不使用 `preexec_fn`；ready 字节在指针 / 记录 / build-info 之后才写
- `CompressionLayer` 始终注册在 `http_log` 之后（更外层），顺序不可调换
- UI fallback 永远不经过 `build_router` 的中间件栈；其 `Content-Encoding` / `Vary` / `Cache-Control` 由 `ui_handler` 自己设置
- UI 静态资源缓存头按 `assets/` 前缀分档：`assets/**` 为 `public, max-age=31536000, immutable`，`index.html`（及未来根级无 hash 文件）为 `no-cache` 且带 `ETag`，`If-None-Match` 命中返空 body `304`；ETag 取自**实际下发表示**（`.br`/`.gz` sibling 与 identity 各自独立）
- 兜底顺序不可调换：`api/` / `v1/` 前缀先返 404 JSON（`NOT_FOUND`，与已注册路由同形），静态面的 `405 + Allow: GET, HEAD` 与 `404` 只在非 API 命名空间生效；`assets/` 前缀永远不回 shell
- 「子资源探针」的判定是静态扩展名白名单（`ASSET_EXTENSIONS`，26 项，覆盖构建会产出的文件类型——含 `postbuild-compress.mjs` 的 `TEXT_EXTENSIONS` 及压缩脚本跳过的二进制类型），不是「末段含点」：带点的客户端路由（`/providers/v1.2`）必须仍能拿到 shell，否则非浏览器客户端会被 404；判定取路径的**最后一个非空段**，所以 `/gone.js/` 这类带尾斜杠的探针同样 404
- `*.br` / `*.gz` 预压缩件不可作为独立资源访问（404），且仅在收益 ≥ 2% 时才随构建产出

## 测试策略

- 单元测试：各子包 `#[cfg(test)] mod tests`
- 集成测试：`sag-router/tests/auth_regression.rs`、`sag-router/tests/compression.rs`
- 单元测试（无特性依赖）：`sag-gateway/src/ui_routes/negotiate.rs` 的 `Accept-Encoding` 协商
- 单元测试（需 `embed-ui`）：`sag-gateway/src/ui_routes/mod.rs` 的预压缩下发与兜底判定；`#[exclude]` 用 `sag-gateway/tests/fixtures/embed/`（`sample.js` + `sample.js.map`）的 `FixtureAssets` 验证非空转；`just clippy` / `just test-rust` 各带一条 `--features embed-ui` 命令覆盖该门控代码（需先有 `sag-ui/dist/`）
- 端到端：`scripts/test-env.py` 启动 release 二进制测试真实行为
- 优雅关闭（bin 测试）：`sag-gateway/src/main.rs` 的 `graceful_shutdown_ends_dashboard_stream_and_drains_started_response` 用真实 localhost socket + 真实 admin router（`/api/inflight`）+ 合成 gated SSE handler，断言三者：观察流在信号后立即 EOF、信号前开始的流仍能送达最后一帧、serve future 只在最后一个连接结束后 resolve。gated handler 用 `oneshot` 放行，不靠 sleep 排序
- 观察流短路（单元）：`sag-admin/src/admin_inflight.rs` 的 `stream_ends_on_shutdown_signal_with_live_registry` / `stream_first_polled_after_shutdown_ends_without_a_frame` / `pending_snapshot_does_not_outrun_the_drain_signal`
- launcher 策略（单元 + 真实进程）：`scripts/tests/test_test_env.py`（108 例：103 例假时钟 / 假进程 / 伪 procfs + 5 例真实隔离进程）覆盖：
`restart` 超过 5s 仍只发 SIGTERM 且旧进程退出后才 start；`stop` 到点 SIGKILL / 及时退出不 SIGKILL；**两个并发 restart**（后到者检测到 generation 变化后放弃，不 spawn、不动新实例）；**restart + 显式 stop + 后续 start**（只剩一个实例，后续 start 被拒绝）；**PID 复用**（等待立即结束、不向复用者发信号、重启照常继续）；**僵尸 + 既有 lock 的 start**（整组清理后成功占位）；generation 与 OS 身份互不影响；**探针失败**（drain 中瞬时 `ps`/`/proc` 失败后重试成功、连续失败到上限后 fail closed、`start` / `stop` 首次探测未知即失败、`status` 报 unknown）；**遗留裸 pid 状态**的拒绝（有无 generation / 探针未知）与"仅确认退出后释放"；`ps` 静默被杀（`-9`）/ 意外状态 / 带诊断输出为未知、空输出 0/1 的 `ESRCH` 佐证（含真实 `ps` 结果序列贯穿 restart：无提前清理/启动/`SIGKILL`）、`stop` 升级复核不可用时的非零退出；**发布期身份**（`lock` 记录 / 裸数字指针 / claim 记录 / 严格解析 / 原子替换 / 发布期探针重试）；**握手**（真实进程：ready 字节前不 exec、exec 后 pid 与身份不变、EOF 不启动、发布异常回收真实 shim）；**未完成 claim**（`claim + 指针` 与 `claim` 无指针都 fail closed 保态；指针写失败（ENOSPC）+ 回收未确认的窗口；确认回收后本次失败可清）；**dangling / invalid** fail closed；**SIGKILL 确认**（延迟退出仍释放、永不退出保态、确认期未知保态）；**procfs ENOENT**（procfs 不可信 / 存活 / EPERM / 非正 pid 一律 unknown，`ESRCH` 才确认缺席）；**boot 标签**（跨重启同 pid 同 tick ⇒ `gone` 且不发信号、无 `btime` 回退、`boot_id` 暂时不可读 ⇒ `unknown` 保态且恢复后可继续（双方向）、旧两段式 / `btime` token 拒绝）；**提交点**（真实进程：ready 后 stdout 关闭不再回收网关 / 不清状态）；**未确认回收**（`claim + 指针` 与 `claim` 无指针都跨命令 fail closed、指针写失败 + 回收未确认的窗口、确认回收后本次失败可清理、确认缺席后才释放）；**真实断管**（子进程 stdout 读端关闭 ⇒ 启动退出码仍为 0、stderr 无 `Exception ignored`）

## 变更记录
- [0001 初始化](changes/0001-initial.md)
- [0002 版本升级提交按实际变更文件过滤](changes/0002-version-bump-commit-files.md)
- [0003 HTTP 响应压缩：SSE 防护头、UI 构建期预压缩、动态压缩层](changes/0003-http-response-compression.md)
- [0004 内嵌 UI 静态服务：缓存分档、兜底收窄、零拷贝与 ETag](changes/0004-ui-static-cache-and-fallback.md)
- [0005 优雅重启：连接 drain、观察流短路与无截止时间的重启](changes/0005-graceful-restart.md)
- [0006 test-env 启动器：发布期持久化身份、exec 握手与失败保态](changes/0006-test-env-identity-and-exec-handshake.md)
