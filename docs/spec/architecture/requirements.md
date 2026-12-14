---
created: 2026-06-03
updated: 2026-12-14
---

# 架构

## 目标

定义 SAG 项目的模块划分、子包职责边界和请求生命周期，确保代码组织清晰、可维护、可扩展。

## 子包职责

| 子包 | 职责 |
|------|------|
| `sag-core` | 共享类型（ChatCompletionRequest/Response）、错误枚举（AppError）、工具函数 |
| `sag-config` | TOML 配置定义与反序列化、热重载（notify 监听文件变化）、配置验证 |
| `sag-providers` | LLM 供应商适配器 trait、OpenAI / Anthropic 实现、格式翻译 |
| `sag-router` | Axum 路由注册、中间件链、Handler |
| `sag-dispatch` | 请求分发逻辑：路由匹配、目标选择、重试退避、熔断器、流式处理 |
| `sag-analytics` | SQLite 调用日志记录、统计聚合查询 |
| `sag-admin` | 管理 API 端点：CRUD 供应商/路由、模型测试、日志查询 |
| `sag-gateway` | 二进制入口：启动编排、配置加载、依赖注入、embed-ui 可选特性 |
| `sag-ui` | Vue 3 管理面板（Vite + shadcn-vue + Pinia） |

## 预期行为

### 启动流程

1. 解析 `--config` 参数，确定配置文件路径
2. Peek 配置文件中的 `[logging]` 段，初始化 tracing（TTY → stdout，非 TTY → 每日轮转文件）
3. 清理 7 天前的旧日志
4. 加载完整配置，启动热重载监听
5. 初始化 SQLite 分析收集器
6. 构建供应商注册表
7. 构建 AppState + DispatchRuntime
8. 构建 Axum 路由器 + 中间件链
9. bind + listen，注册 shutdown signal handler
10. shutdown 时：停止 accept 新连接并等待已接受连接上的响应全部结束（drain）→ 关闭热重载 → 等待分析任务完成 → WorkGuard drop（flush 日志）

### 优雅关闭与连接 drain

正常路径：

- 进程收到 `SIGINT` 或 `SIGTERM` 后**立即停止接受新连接**，已建立的连接继续服务；两者的行为完全相同，只有日志文案不同。
- 已接受连接上的响应都跑到自然结束：模型 SSE 流、普通 JSON 响应一律不截断。进程在所有连接结束后才继续后续收尾（关闭 watcher → 等待分析后台任务 → 排空事件队列 → flush 日志）并退出。
- 日志用两行标示边界：`received SIGTERM/SIGINT, shutting down`（开始 drain）与 `all connections drained, gateway shut down`（drain 完成）。
- 管理面板的 `GET /api/inflight` 是唯一在信号上被**主动结束**的响应：它是一条无终止条件的观察流、不承载业务工作，因此在关闭信号上以正常 EOF 结束（不合成错误帧，不发终止事件），即使 in-flight 注册表仍然存活。若该订阅在信号**之后**才第一次被轮询，也同样直接 EOF、不补发连接时的快照帧。快照帧格式、心跳与响应头在关闭信号之前不受影响。

边界与错误路径：

- 网关**没有** drain 截止时间、取消或中断策略：一个语义上永不结束的请求会让进程无限期等待，强制结束只能靠外部 `SIGKILL`（或 supervisor 的强制终止）。
- 没有第二次信号升级：信号被接管后，重复 `SIGINT` / `SIGTERM` 不会强制退出。
- 没有任何 draining / readiness 状态暴露：不新增健康检查端点，也不在 drain 期间返回 503。drain 期间新连接直接不可用（listening socket 已停止 accept），客户端需要重试。
- drain 期间被 supervisor 强制终止时，正在写的响应被截断：客户端看到连接中断，且没有 `[DONE]` / `message_stop` 这类终止符。

运维约定：

- 生产 supervisor 的强制终止时间必须大于最长在途响应，否则"不打断完整结束"无从保证；仓库不提供生产 unit（systemd / docker compose），该策略由部署方负责。
- 仓库内的重启入口是测试轨启动器：`just test-env restart` 发 `SIGTERM` 后**无 deadline、永不 `SIGKILL`** 地等待旧进程真正退出，随后才启动新实例；`just test-env stop` 保留 5 秒 `SIGTERM` → `SIGKILL` 的应急语义（会截断在途响应）。
- 启动器的并发契约：状态迁移由 `.test-env/guard` 上的短 `flock` 串行化（drain 等待期间不持锁，所以显式 `stop` 仍能对同一个 PID 发信号）；**清理与发布**按 launcher generation（`lock` 记录里每次占用实例时写入的新发布令牌）判定，**等待与信号**按 OS 进程身份（`/proc` start-time，macOS / BSD 用 `ps` 的 `lstart`，来源在观察开始时钉死）判定。被并发操作取代的 `restart` 以失败退出且不动新手实例；PID 在等待期间被无关进程复用时视为旧进程已退出，不跟随、不再发信号，重启继续。身份探针失败是"未知"而非"已退出"：等待重试，持续失败则 `restart` / `stop` 以可操作错误退出并保留状态（不发信号、不启动替代实例、不清理）。
- 启动器的身份契约：`.test-env/pid` 始终是一行裸数字（外部脚本 / `kill $(cat …)` 可用），**身份随发布持久化在 `lock` 记录里**（generation + pid + source + token 同一次原子替换）；四个子命令在做任何动作前先按该记录分类，只有"完整记录 + 指针一致 + token 匹配"才允许发信号。只有数字、没有身份记录的遗留状态在进程存活时一律拒绝（不采纳、不发信号、不清理，exit 1 提示人工核实），只有确认退出 / 僵尸才释放。`/proc/<pid>/stat` 的 ENOENT 也不再直接等于退出：需 procfs 仍可信（`self/stat` 可读）且 `kill(pid, 0)` 返回 `ESRCH` 才确认缺席（成功 / EPERM 均为未知）。`stop` 的 SIGKILL 之后必须以有界确认（2s）看到进程真正退出才释放状态，确认超时或未知一律非零退出并保留状态。**持久身份必须能区分启动周期**：proc token 带 `/proc/sys/kernel/random/boot_id` 作为唯一 boot 标签（`proc-starttime:boot:<boot_id>:<ticks>`），跨重启必然不匹配 ⇒ 视为已退出（释放死状态、绝不发信号）。**不得回退到其他 boot 来源**（如 `btime`）：换来源等于换身份方案，`boot_id` 暂时不可读时会被读成"网关已退出"并释放活实例状态；读不到 `boot_id` 一律探针未知（不产生 token）。发布前就存在的两段式 token 与 `btime:` 方案都无法验证，按不可用状态拒绝（fail closed）。
- 启动器的发布契约：`start` 先 spawn 一个只等待 pipe 字节的 exec shim，身份在它尚未 exec 时被捕获并连同裸数字指针一起发布，**最后**才发 ready 字节让 shim 在同 pid 上 exec 网关。因此"发布成功前绝不执行"、"launcher 中途死亡时 shim 读到 EOF 即退出、不留未跟踪网关"、"发布异常必须先确认回收 shim，确认不到则保留状态并非零退出"三者成立。**ready 字节是不可逆提交点**：提交之后的任何输出 / 关闭失败都不得回收网关或清理其状态；stdout 真正断管时必须把 stdout 切到 `/dev/null`（仅真实 `flush` 失败时），成功的 `start` / `stop` / `restart` 退出码不得被解释器退出 flush 改成 120。数字 pid 指针在捕获身份之前就已写入，所以"发布失败且无法确认回收"留下的可能是 `claim + 指针`，也可能是 `claim` **无指针**（指针写入失败，如 ENOSPC，或 launcher 在写指针前退出）：两者都**不能**被下一次操作假定为"没 spawn 过 / 没网关"而在无证据的情况下清除——前者只能验证该 pid 缺席，后者无法验证，存活 / 未知一律 fail closed 并给出人工核实与手工清理步骤；只有**本次失败已确认回收**时才能就地清理。确认缺席（僵尸 / 不存在）后才释放。
- 重启仍不是零停机（旧进程退出前没有新实例），也不是"任意两次并发命令的原子事务"：没有 pidfd 时身份复核与 `kill` 是两次系统调用，`guard` 只约束协作的 launcher。本次之前发布的裸 pid 状态没有原始身份，无法区分真实例与复用该号的无关进程：这类状态**不会被自动采纳**，升级后旧实例仍在运行时需要人工核实并自行停止（已知代价），状态只在一个确认退出之后被释放。

### 请求生命周期

```
Client → Router (auth → trace → http_log → rate_limit) → Dispatch
  → Match Route → Select Target → Call Provider → Translate Response → Client
  ↓ (async)
  Analytics Collector (SQLite)
```

### 响应传输与压缩

响应离开进程有三条独立路径，各自负责自己的编码：

- **SSE（`text/event-stream`）**：响应必须带 `Cache-Control: no-cache, no-transform` 与 `X-Accel-Buffering: no`，避免 nginx / CDN 类中间层缓冲或转码事件流导致 token 一次性倾倒。SSE 永不压缩。
- **内嵌 UI 静态资源**：由 `sag-gateway/src/ui_routes/` 的 SPA fallback serve。UI 构建会为文本产物生成 `.br`（brotli q11）与 `.gz`（gzip 9）副本，handler 按 `Accept-Encoding` 直接下发预压缩件（`br` 优先于 `gzip`）并带 `Vary: Accept-Encoding`；无预压缩副本或客户端不支持时裸发兜底。运行期不压缩 UI。
  - **缓存分两档**：hash 化资产（`assets/**`）为 `public, max-age=31536000, immutable`；`index.html` 等根级文件为 `no-cache`，并带构建期 sha256 强 `ETag`（按**实际下发表示**取值，`If-None-Match` 命中返回空 body `304`）。
  - **缺失资源返 404**：`assets/**` 与末段扩展名属静态扩展名白名单（`js` / `css` / `map` / `svg` / `ico` / `woff2` 等 26 项）的子资源探针返回 `404` 且**不**回 SPA shell；`*.br` / `.gz` 不作为独立资源可访问（`404`）。带点但不是静态文件的客户端路由（如 `/providers/v1.2`）仍回 shell。
  - **方法限制**：静态面只接受 `GET` / `HEAD`，其它方法返回 `405` + `Allow: GET, HEAD`。
  - **API 命名空间**：**未注册**的 `/api/*`、`/v1/*` 返回 `404` JSON（`{"error":{"code":"NOT_FOUND",...}}`，已注册路由不经 fallback）；API 命名空间的未知路径永远先拿 `404`，不走 `405`。
  - **响应头**：所有响应（含 `304`）带 `X-Content-Type-Options: nosniff`。
- **API 响应**：由 `sag-router` 的 `CompressionLayer` 动态压缩，默认开启、无配置开关。predicate 为「响应体 ≥ 1 KiB（含 1024 字节整）且非 SSE / gRPC / 图片」；级别 `Fastest`（延迟敏感优先于压缩比）。

压缩层注册在 `http_log` 之外（更外层），使日志仍记录明文预览与 `content-length`。UI fallback 在 `build_router` 返回后才挂载，不经过中间件栈，因此 UI 的 `Content-Encoding` / `Vary` / `Cache-Control` 由 handler 自己设置。

### 模块隔离

- `sag-core` 不依赖任何其它子包
- `sag-config` 只依赖 `sag-core`
- `sag-providers` 依赖 `sag-core`
- `sag-router` 依赖 `sag-core` + `sag-config`
- `sag-dispatch` 依赖 `sag-core` + `sag-config` + `sag-providers`
- `sag-analytics` 只依赖 `sag-core`
- `sag-admin` 依赖 `sag-core` + `sag-config` + `sag-providers` + `sag-analytics`
- `sag-gateway` 依赖所有子包（组装层）

## 功能边界

### 包含
- Rust 2024 edition，Axum 0.8 HTTP 框架
- 共享状态通过 `Arc<RwLock<T>>` 在线程间传递
- 配置热重载通过 `notify` crate 文件监听实现
- 单个二进制部署（可选 embed-ui 特性嵌入前端 SPA）
- HTTP 响应压缩：内嵌 UI 走构建期预压缩，API 响应走动态压缩层，两者默认开启且无配置开关

### 不包含
- 分布式部署 / 多实例协调
- gRPC / WebSocket 协议（仅 HTTP/1.1）
- 插件系统（通过 Rust trait 实现扩展，非动态加载）

### 版本升级脚本
- `scripts/release.py` 升级版本时仅将实际发生变更且已被 Git 跟踪的文件传给自动提交。
- 被 `.gitignore` 忽略或未被 Git 跟踪的派生文件可以在工作区同步，但不得导致 `git commit` 因无效 pathspec 失败。
- 版本唯一源为根 `Cargo.toml` 的 `[workspace.package] version`；成员 crate 通过 `version.workspace = true` 继承，升级脚本不得改写成员 `Cargo.toml`。
- 一次升级写入并提交的文件固定为：根 `Cargo.toml`、`Cargo.lock`（成员条目由根版本推导）、`sag-ui/package.json`、`docs/package.json`。

## 与其它模块的交互
- 所有子包通过 `sag-core` 的类型定义通信
- `sag-gateway` 是唯一包含 `main()` 的 crate
- 前端 `sag-ui` 通过 HTTP 调用管理 API 和模型 API

## 变更记录

- [0001 初始化](changes/0001-initial.md)
- [0002 版本升级提交按实际变更文件过滤](changes/0002-version-bump-commit-files.md)
- [0003 HTTP 响应压缩：SSE 防护头、UI 构建期预压缩、动态压缩层](changes/0003-http-response-compression.md)
- [0004 内嵌 UI 静态服务：缓存分档、兜底收窄、零拷贝与 ETag](changes/0004-ui-static-cache-and-fallback.md)
- [0005 优雅重启：连接 drain、观察流短路与无截止时间的重启](changes/0005-graceful-restart.md)
- [0006 test-env 启动器：发布期持久化身份、exec 握手与失败保态](changes/0006-test-env-identity-and-exec-handshake.md)
