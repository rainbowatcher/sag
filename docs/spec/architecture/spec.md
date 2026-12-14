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

### test-env：两个独立作用域（OS 身份 / launcher generation）+ 短锁

`scripts/test-env.py` 的 `stop` 与 `restart` 是两种不同策略，不是同一个函数的两个参数，并且刻意把两类"同一个"拆开：

| 作用域 | 载体 | 决定什么 |
|---|---|---|
| OS 进程身份 | `ProcessIdentity(pid, token, source)`：`token` 来自 `/proc/<pid>/stat` 的 start-time（field 22），无 procfs 时来自 `ps -o stat= -o lstart=`；`source` 在观察开始时**钉死**，之后只用它（不做来源切换，也没有 `kill(pid, 0)` 存在性兜底）。探针三态：匹配 / 确认已退出（`/proc` ENOENT、僵尸 state `Z`、`ps` 无输出且状态为 0/1 **且** `kill(pid, 0)` 返回 `ESRCH`）/ **未知**（读失败、`ps` 起不来、`ps` 被信号杀死（负返回码）、状态 0/1 但 `kill(pid, 0)` 成功或 EPERM、其他状态、带诊断输出、无法解析 ⇒ `ProbeUnavailable`）。`kill(pid, 0)` 只在这一步佐证缺席，绝不当作身份令牌或发信号授权 | 等待（`_wait_for_exit`）、发信号（`_send_signal`）与 SIGKILL 升级。PID 被无关进程复用 ⇒ 视为"我们的进程已退出"，绝不跟随、绝不向复用者发信号。**未知绝不当成已退出**：等待重试（连续失败 `PROBE_ERROR_LIMIT` 后无界等待放弃），信号前复核失败则 fail closed（不发信号、不清理、不启动） |
| launcher generation | `_state_generation()` = 既有 `lock` 标记的内容：`_acquire_lock` 每次占用实例时写入一枚新 UUID（发布令牌）。刻意不用 pid 文件的 inode / mtime —— inode 会被回收，"每次发布都是新 inode"不成立 | 清理（`_release_if_ours`）与发布（`_start_locked`）。generation 变了 ⇒ 状态已被并发操作重新发布，不删、不覆盖；锁标记消失 ⇒ 已被释放 |

- **为什么必须分开**：只用 OS 身份判所有权，会把"旧进程退出 + PID 被无关进程复用（状态没人改）"误判成"新实例接管"，从而让正常重启放弃；只用 generation 判存活，则 PID 复用时会把陌生进程当成自己的实例继续等待/发信号。两者混用正是要避免的。
- **遗留回退**：早期 `lock` 没有令牌（空文件），或状态里根本没有 `lock`（PID-only）。此时没有 generation 可比，`_state_is_ours` 退化为「尚无更新发布 + pid 指针一致」，无法区分"旧进程退出"与"新 launcher 复用了同一 pid"；该回退只在遗留状态上生效。`_release_if_ours` 以 `_state_is_ours` 为唯一所有权判定，所以这类 PID-only 状态在 pid 指针仍指向被观察进程时照样被释放（否则 `stop` 会终止网关却留下规范指针）。
- `pid_running` = token 可读（僵尸 state `Z` ⇒ 已退出，容器里未 reap 的尸体不阻塞重启）；`PROC_ROOT` 是可替换常量，测试用临时目录伪造 procfs。
- `_ownership_guard()` 是 `.test-env/guard`（稳定 inode、永不删除；不复用会被清理重建的 `lock`）上的 `flock(LOCK_EX)`，只覆盖短临界区：快照 / 信号发起（含身份复核）/ 清理 / `start` 的占用与发布。**drain 等待期间不持锁**，所以显式 `stop` 仍能对 `restart` 正在等的 PID 发信号。`open(..., O_EXCL)` 的 `lock` 仍是"实例已占用"的标记，`_start_locked` 在锁内把陈旧/僵尸 pid 与它的 lock/build-info 作为**一组**清掉再占位（否则会先删 pid、再被旧 lock 挡住）。
- `restart`：`SIGTERM` → 无界等待（identity）→ 持锁判定 generation：仍是自己 ⇒ 清理并发布；已被重新发布 ⇒ 放弃（exit 1，不动新手实例）；已被释放（例如显式 `stop` 清掉了）⇒ 直接发布新实例。没有 deadline，也不发 `SIGKILL`。
- 平台限制：Python 未暴露 `pidfd_send_signal`，身份复核与 `kill` 是两次系统调用（`guard` 把 TOCTOU 压到临界区内，但仍不是原子）；`ps` 的 `lstart` 只有秒级精度；遗留的裸 pid 文件没有原始身份，无法区分真实例与复用该号的无关进程；`guard` 只约束协作的 launcher，不约束外部 `kill`。
- 探针不可用时的语义：drain 等待把失败当"还没退出"重试，不重置换源、不当作退出；`restart` 的无界等待在连续 `PROBE_ERROR_LIMIT` 次失败（约 5s）后抛 `ProbeUnavailable` 并以可操作性错误退出（状态与进程都保留）；`stop` 的有界等待只受 deadline 约束，升级前复核失败则 **exit 1** 并保留进程与状态（失败的应急停止不得以 0 退出）；`start` 的存活判定未知时拒绝清理与启动；`status` 打印 `unknown (...)`。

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
- `just test-env restart` 永不发 `SIGKILL` 且无 deadline；`just test-env stop` 的 5s `SIGTERM` → `SIGKILL` 只属于显式 `stop`
- 进程存活/身份判定只用 `_capture_identity` / `_probe_identity`（来源在捕获时钉死：`/proc` start-time 或 `ps`；僵尸 state `Z` 一律视为已退出；探针失败抛 `ProbeUnavailable`，绝不返回"已退出"）
- 探针错误与"已退出"绝不混用：只有成功读到的可比 token，或 `ps` 无输出 + 正常状态 0/1 + `kill(pid, 0)` 的 `ESRCH` 佐证，才能判定退出；`kill(pid, 0)` 的成功/EPERM 一律是未知，而且它永远不产生身份令牌
- 所有权只用 `_state_generation()`（`lock` 标记里的发布令牌，每次占用实例由 `_acquire_lock` 写入新 UUID）；OS 身份绝不参与清理/发布判定，generation 绝不参与等待/信号判定，且 generation 不依赖 inode / 时间戳等可回收元数据
- `.test-env/guard` 永不被 `_cleanup_state` 删除（重建会换 inode，两个 launcher 可同时持锁）；`flock` 不跨 drain 等待持有
- `lock` 标记只在 `_start_locked` 的持锁临界区内以 `O_EXCL` 创建并写入令牌；`_cleanup_state` 连同 pid / build-info 一起删除它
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
- launcher 策略（单元）：`scripts/tests/test_test_env.py`（50 例）用假时钟 + 假进程 + 伪 procfs 覆盖：`restart` 超过 5s 仍只发 SIGTERM 且旧进程退出后才 start；`stop` 到点 SIGKILL / 及时退出不 SIGKILL；**两个并发 restart**（后到者检测到 generation 变化后放弃，不 spawn、不动新实例）；**restart + 显式 stop + 后续 start**（只剩一个实例，后续 start 被拒绝）；**PID 复用**（等待立即结束、不向复用者发信号、重启照常继续）；**僵尸 + 既有 lock 的 start**（整组清理后成功占位）；generation 与 OS 身份互不影响；**探针失败**（drain 中瞬时 `ps`/`/proc` 失败后重试成功、连续失败到上限后 fail closed、`start` / `stop` 首次探测未知即失败、`status` 报 unknown）；**PID-only（遗留）状态**的 graceful / forced 释放与并发替换保护；`ps` 静默被杀（`-9`）/ 意外状态 / 带诊断输出为未知、空输出 0/1 的 `ESRCH` 佐证（含真实 `ps` 结果序列贯穿 restart：无提前清理/启动/`SIGKILL`）、`stop` 升级复核不可用时的非零退出

## 变更记录
- [0001 初始化](changes/0001-initial.md)
- [0002 版本升级提交按实际变更文件过滤](changes/0002-version-bump-commit-files.md)
- [0003 HTTP 响应压缩：SSE 防护头、UI 构建期预压缩、动态压缩层](changes/0003-http-response-compression.md)
- [0004 内嵌 UI 静态服务：缓存分档、兜底收窄、零拷贝与 ETag](changes/0004-ui-static-cache-and-fallback.md)
- [0005 优雅重启：连接 drain、观察流短路与无截止时间的重启](changes/0005-graceful-restart.md)
