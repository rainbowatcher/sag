# 部署

## 构建

### 普通构建（不含 UI）

```bash
cargo build --release
```

产物位于 `target/release/sag`。此模式下 UI 需单独部署（`pnpm -C sag-ui preview` / Nginx / CDN），网关本身只 serve API。

### 单二进制构建（嵌入 UI）

把 `sag-ui/dist/` 在编译期嵌入二进制，得到完全自包含的部署单元 —— API 与管理面板共存于一个进程，只需一个文件即可下发到任意目标机器。

```bash
just build-test
```

> 等价手写步骤：`pnpm -C sag-ui run build && cargo build --release --features embed-ui`。**顺序不可调换** —— 必须先 `pnpm build` 产出 `sag-ui/dist/`，rust-embed 才有的可嵌；否则编译期失败，或运行时 `ui_handler` 直接返回 500 并提示「`UiAssets::get("index.html")` missing — run `pnpm -C sag-ui build`」。

构建后 `./target/release/sag` 已自带全部前端资源，由 `sag-gateway/src/ui_routes/` 在 `/` 与 `/assets/*` 上自动 serve（SPA history-mode 兜 `/index.html`）。release profile 开了 `lto = "thin"` / `codegen-units = 1` / `strip = "symbols"`（体积与构建时长的权衡见 [`docs/spec/architecture/spec.md`](../spec/architecture/spec.md) 的「发布二进制体积」）。浏览器侧效果：`/assets/**` 的 hash 化产物带 `Cache-Control: public, max-age=31536000, immutable`，发版后强刷才会重下；`index.html` 为 `no-cache` + `ETag`，未变化时以 `304` 收尾（0 字节 body）。未注册的 `/api/*`、`/v1/*` 路径与缺失的静态资源均返回 404（前者为 JSON 错误体），静态面只接受 `GET`/`HEAD`；`chart.js` 已拆成独立的 `vendor-chart` chunk，只随 `/analytics` 路由懒加载，不进首屏 preload。

`pnpm -C sag-ui run build` 末尾还会自动跑 `scripts/postbuild-compress.mjs`，为 `sag-ui/dist/` 下的文本产物（`.html` / `.js` / `.css` / `.svg` / `.json` / `.webmanifest`）各生成一份 `.br`（brotli quality 11）与 `.gz`（gzip level 9）副本；`.map`、图片、字体等已压缩格式跳过，压缩收益不足 2% 的文件不落盘。这些副本随 `rust-embed` 一起嵌入二进制（当前约 715 KiB：55 个 `.br` + 53 个 `.gz` 实测 732,111 B；随前端演进浮动。只嵌 `.br` 不嵌 `.gz` 可减半，属可选优化），网关按请求的 `Accept-Encoding` 直接下发预压缩件（`br` 优先于 `gzip`）并带上 `Vary: Accept-Encoding`；客户端不支持或该文件没有预压缩副本时回退裸文件。运行期不做任何压缩，热路径零 CPU 开销。因此三条构建链（`just build-test`、release 工作流、上面的 Dockerfile）都经 `pnpm run build` 自动生效，无需额外步骤。

## 运行

```bash
./target/release/sag --config /path/to/gateway.toml
```

构建时启用 `--features embed-ui` 的二进制自带 UI，浏览器访问 `http://<host>:<port>/` 即看到管理面板；未启用时需要把 Vite preview 反向代理到网关 `/v1` 与 `/admin`。

## Homebrew 安装（macOS Apple Silicon）

macOS arm64 的预编译单二进制（已内嵌 UI）通过 Homebrew tap 分发，本机无需 Rust / Node 工具链：

```bash
brew install rainbowatcher/tap/sag
```

以服务方式常驻前，先准备配置文件 `$(brew --prefix)/etc/sag/gateway.toml`（内容可参考仓库根 `gateway.example.toml`），然后：

```bash
brew services start sag
```

`brew services` 走 formula 的 `service` 块，等价于 `sag --config $(brew --prefix)/etc/sag/gateway.toml`；日志写入 `$(brew --prefix)/var/log/sag.log`。该二进制与本地 `just build-test` 产物同源（tag 触发的 release 工作流在 `macos-26` 上构建并内嵌 `sag-ui/dist/`）。

### 发布流程

版本由 tag 触发的 GitHub Actions 工作流（`.github/workflows/release.yml`）自动维护：先跑测试，再在 Apple Silicon runner 上构建内嵌 UI 的单二进制，创建 GitHub Release，并把 tarball 的版本 / URL / sha256 写回 `rainbowatcher/homebrew-tap`。创建 GitHub Release 前会用 `scripts/release_notes.py` 从上一版本 tag 以来的 conventional commits 自动生成 release 说明（按 新增/修复/重构/文档/杂项 分组，展示在 GitHub Release 页面）。日常发版只需升级版本号并推送 tag：

```bash
just release minor          # 升级 Rust + npm 版本号并提交
git push origin main vX.Y.Z
```

## 热重载边界

`notify` 监听 `gateway.toml` 变更并热替换 providers / routes / backoff / circuit_breaker / analytics。**`[server].host` 与 `[server].port` 改动不会触发 listen socket 重新 bind** —— 已绑定的 listening socket 不会在端口 / 地址变更时迁移。修改这两个字段后必须停止进程再启动。`[gateway_auth]` 改动则经热重载即时生效（认证中间件每次请求读取当前内存配置，无需重建 router）。详见 [配置 → 热重载](/guide/configuration#热重载)。

## Docker

```dockerfile
FROM rust:alpine AS build
RUN apk add --no-cache musl-dev nodejs npm
RUN npm install -g pnpm
WORKDIR /app
COPY . .
RUN pnpm -C sag-ui install
RUN pnpm -C sag-ui run build
RUN cargo build --release --features embed-ui

FROM alpine
COPY --from=build /app/target/release/sag /usr/local/bin/sag
COPY gateway.toml /etc/sag/
EXPOSE 37210
CMD ["sag", "--config", "/etc/sag/gateway.toml"]
```

该 Dockerfile 走 embed-ui 单二进制路径，镜像只有 `/usr/local/bin/sag` + `/etc/sag/gateway.toml` 两个 SAG 相关文件，不需要再挂载前端资源目录。

若不需要嵌入 UI，可省略 `pnpm install` / `pnpm build` 两行，并去掉 `--features embed-ui`。此时网关只 serve API，UI 走 `pnpm -C sag-ui preview` 或独立前端服务，由 reverse proxy 把 `/assets/*` 与 `/` 指过去。

## 环境变量

| 变量 | 说明 |
|----------|------|
| `RUST_LOG` | Tracing 过滤器（例如 `info,sag=debug`） |
| Provider-level `${VAR}` | 在 TOML 中以 `${OPENAI_API_KEY}` 等形式展开 provider API key 与 route 的 `real_model` |

## 测试环境

`scripts/test-env.py` 提供与开发环境**物理隔离**的 release 路径 —— 真实 release 二进制、内嵌 UI、独立端口、独立 SQLite。`start` / `stop` / `restart` / `status` 四子命令对应 systemd / supervisor 风格的 ops 下命令。详见仓库根 [`AGENTS.md`](../../AGENTS.md) 的「测试环境」节。

```bash
just build-test        # 一次性：pnpm build UI → cargo --features embed-ui
just test-env start    # 后台拉起，pid / lock / build-info 写入 .test-env/（发布成功后才 exec 网关）
just test-env status   # 查 pid / 记录的身份 / uptime / binary mtime / config mtime / log tail
just test-env restart  # SIGTERM → 等旧进程真正退出（无 deadline，不 SIGKILL）→ start
just test-env stop     # SIGTERM → 5s grace → SIGKILL（应急路径，会截断在途响应）
```

> **默认行为提醒**：裸 `just test-env`（不带子命令）等价于 `just test-env status`，源自 `scripts/test-env.py` 中 argparse `args.cmd` 为 `None` 时 fallback 到 `cmd_status()` 的有意设计 —— status 是 read-only、作默认安全。想真正启动 gateway 必须**显式**写 `just test-env start`。无参调用看到 `[ERR] no test-env state` 不是错，是状态为空指针 —— 此时跑 `just test-env start` 即可拉起。

State（`.test-env/`）、配置（`gateway.test.toml`）、分析库（`.test-env/xdg/data/sag/analytics-test.db`）均与开发环境互不干扰。开发轨（`just dev` / `just run`）同样注入了项目内 `XDG_*`（`.dev/xdg/`），其分析库在 `.dev/xdg/data/sag/analytics.db`、日志（仅非 TTY，见下节）在 `.dev/xdg/state/sag/logs/`，生产 XDG 路径（`~/.local/share/sag`、`~/.local/state/sag`、`~/.config/sag`）在两轨下都不会被写入 —— 逃生口是绕过 launcher 直接 `cargo run`（无注入，可再自行导出 `XDG_*` 指到任意位置）；`just dev` / `just run` / `just run-release` 会无条件覆盖这三个变量，预先导出无效。

### 日志轮转与清理

SAG 遵循 XDG Base Directory 标准，在非 TTY 环境（生产部署、test-env、`just dev` 的管道）下自动将日志写入 `$XDG_STATE_HOME/sag/logs/` 目录的**每日轮转文件**（默认 `~/.local/state/sag/logs/sag.log.2026-06-26`）。test-env 启动器向子进程注入项目内的 `XDG_*` 覆盖（`.test-env/xdg/`），日志落在 `.test-env/xdg/state/sag/logs/`；开发轨的 `scripts/dev_env.py` 同理注入 `.dev/xdg/`，非 TTY 时（`just dev` 的 stdout=PIPE、`just run 2>&1 | cat` 等重定向）落在 `.dev/xdg/state/sag/logs/`，TTY 交互下（直接 `just run`）仍只输出终端、不产生文件。test-env 不再重定向 stdout，但会**捕获 stderr 到 `.test-env/stderr.log`**（每次 start 覆盖），panics 与非 tracing 的 `Error:` 输出不会静默丢失。

- **轮转**：每日自动切换新文件（`tracing-appender` `Rotation::DAILY`）
- **清理**：每次启动时自动删除 **7 天前**的旧日志文件，保留最近一周
- **格式**：配置文件 `[logging].format` 控制（`compact` / `json`），TTY 环境默认 `compact` 输出到终端
- **启动失败可见性**：启动任一步骤失败时，`main` 会通过 tracing 写入 `startup failed error=...` 到日志文件，并同时打印到 stderr（test-env 下落在 `.test-env/stderr.log`），避免仅剩一行 `starting SAG gateway` 的静默退出

`just test-env status` 会从最新的轮转日志文件中读取末尾 20 行，并在存在时展示 `.test-env/stderr.log` 的末尾内容。

## 优雅关闭与重启

SAG 处理 `SIGINT` 与 `SIGTERM` 信号以实现优雅关闭：收到信号后**立即停止接受新连接**，已建立的连接继续服务，进程等它们全部结束后才做后续收尾（关闭热重载 / 轮转调度器 → 排空分析事件队列 → 退出）。日志里能看到两行边界：`received SIGTERM, shutting down`（开始 drain）与 `all connections drained, gateway shut down`（drain 完成）。

### 没有自动截止时间

网关自身**不设 drain 超时、不取消、不中断**：已接受连接上的响应（模型 SSE 流、普通 JSON 响应）都跑到自然结束。因此

- 一个语义上永不结束的请求（例如上游一直不关闭流的模型调用）会让进程**无限期等待**——这是有意行为，让"连接正常结束再重启"成立；要不要切断只能由外部决定；
- drain 期间**新连接不可用**：listening socket 已停止 accept，客户端在这段时间拿到的是连接失败 / 重试，直到新实例起来。不是零停机；
- 关闭没有"第二次信号升级"：`tokio::signal` 接管信号后，再发一次 `SIGINT` / `SIGTERM` 不会强制退出，只有 `SIGKILL` 能立刻结束进程。

**唯一的例外是管理面板的 `GET /api/inflight`**：它是一条无终止条件的观察流（面板打开时每秒都在挂着），不含任何业务工作。若等它自然结束，进程会等浏览器关页面——所以它随同一个关闭信号立即以正常 EOF 结束（不是错误帧，客户端重连即可）。模型流不受此影响，照常跑完。

### supervisor 必须给足 drain 时间

仓库本身**不提供生产 unit**（没有 systemd / docker compose 文件），生产侧的 stop 策略由部署方决定：

- `docker stop` 默认 10 秒后 `SIGKILL`、systemd 默认 `TimeoutStopSec=90`；只要它们的强制终止早于最长在途响应，正在写的响应就会被截断（客户端看到连接中断，且没有 `[DONE]` / `message_stop` 这类终止符）。
- 需要"不被打断的完整结束"时，请把 supervisor 的 stop 超时设为大于最长可能响应（或设为无限），并让新实例在旧进程退出后启动（端口占用会导致新实例 bind 失败）。
- 应急切断：`kill -9 <pid>`，或 test-env 轨的 `just test-env stop`。

### `just test-env restart` 的语义

仓库内唯一的"重启"入口是测试轨启动器：

| 命令 | 行为 |
|---|---|
| `just test-env restart` | `SIGTERM` → **无 deadline、永不 SIGKILL** 地等待旧进程真正退出 → 清状态 → 启动新实例。在途响应因此总能跑完 |
| `just test-env stop` | `SIGTERM` → 5 秒宽限 → `SIGKILL`。**应急路径**，会截断在途响应 |

`restart` 遇到缺失 / 陈旧 pid 文件、进程已自行退出（含 Linux 容器里未被 reaped 的僵尸进程）都会当作"已停止"继续启动。`restart` 期间旧进程退出前不会有新实例，所以重启窗口内请求会失败。

### 并发操作与恢复契约

启动器的状态迁移动由 `.test-env/guard` 上的 `flock` 串行化（短临界区：快照、发信号、清理、`start` 的占用与发布），**drain 等待期间不持锁**，所以 `restart` 正在等的时候显式 `stop` 仍然能对同一个 PID 发信号。两个独立作用域：

- **launcher generation**（`lock` 记录里的 `generation`：`_acquire_lock` 每次占用实例都以 claim 记录写入一枚新 UUID）决定**清理与发布**：状态已被并发操作重新发布（generation 变了）时，旧操作不删、不覆盖新手实例。刻意不用 pid 文件的 inode / mtime 当 generation —— inode 会被回收，"每次发布都有不同 inode"并不成立。
- **身份随发布持久化**：`.test-env/pid` 始终是一行裸数字（`kill $(cat .test-env/pid)` 与旧脚本可用），身份写在同一份 `lock` 记录里 —— `{"v":2,"generation":…,"pid":…,"source":"proc"|"ps","token":…}`，与 generation、pid 一次原子替换。四个子命令动作前先分类：只有"完整记录 + 指针一致 + token 匹配"才发信号；token 不匹配（已退出 / 僵尸 / 号被复用）只释放死 claim；`claim`（无身份）表示 ready 字节从未发出、不可能有网关，可直接清理；**只有数字、没有身份记录的遗留状态**在存活时一律拒绝（exit 1 + 人工核实提示），确认退出才释放。`/proc` ENOENT 也不再直接算退出：需 procfs 仍可信（`self/stat` 可读）且 `kill(pid, 0)` 返回 `ESRCH`；`stop` 的 SIGKILL 之后要经 2s 有界确认看到进程真正退出才宣布"已停止"。Linux 的 proc token 还带 boot 标签（唯一来源 `/proc/sys/kernel/random/boot_id`，**不设 `btime` 等回退** —— 换来源会让"boot_id 暂时读不到"变成"网关已退出"）：不带它的话，重启后同一 pid 的同一起始 tick 会被误认成旧网关；带上之后跨重启必然不匹配（按"已退出"释放，绝不发信号），读不到 boot_id 则不产生 token（未知、保态、恢复后可继续），旧的两段式与 `btime:` token 一律拒绝。
- **OS 进程身份**（Linux `/proc/<pid>/stat` 的 start-time；macOS / BSD 用 `ps -o stat= -o lstart=`，秒级）决定**等待与信号**：PID 在等待期间被无关进程复用时视为"旧进程已退出"，绝不会跟到、也不会再向复用者发信号；重启照常继续。观察开始时**钉死一个探针来源**，之后只用它；探针读不到（`ps` 起不来、`ps` 被信号杀死即负返回码、`/proc` 读失败、带诊断输出或无法解析）是"未知"而**不是**"已退出"：drain 等待会重试，连续失败约 5s 后 `restart` 放弃并以可操作错误退出（保留状态、不再发信号、不启动替代实例），`stop` 则等满自己的 5s 上限、升级前复核失败就以 **exit 1** 退出并保留进程与状态（自动化不会把失败的应急停止当成成功）。`ps` 无输出且状态为正常的 0/1 时只算"候选缺席"，还要 `kill(pid, 0)` 拿到 `ESRCH` 才算确认退出；成功（进程还在）或 EPERM 都算未知。`kill(pid, 0)` 只用于这一步**佐证**，从不作为身份令牌、也从不授权发信号 —— 不存在"退化为 `kill(pid, 0)` 存在性"的兜底（那无法区分 pid 复用）。

由此得到：

- 两个并发 `restart`：一个完成替换并发布新实例，另一个在等待结束后发现 generation 变了，以 exit 1 + 日志放弃，**不动**新手实例，也不产生第二个进程；
- `restart` 等待中执行显式 `stop`：`stop` 按自己的 5s 上限切断并释放状态，`restart` 随后正常启动一个新实例；再执行 `start` 会因实例已在运行而被拒绝（不会出现两个未跟踪的进程）；
- `start` 的僵尸 / 陈旧状态清理是整组（pid + lock + build-info）的原子占位，不会先删 pid 再被旧 lock 挡住。

**发布顺序**：`start` 先 spawn `scripts/test_env_exec.py`（exec shim），它阻塞在 pipe 读端等待 ready 字节；launcher 在它尚未 exec 时捕获身份、写裸数字指针与完整记录、写 build-info，**最后**才发这一字节，shim 随即在同 pid 上 `execv` 网关（exec 不改变 start-time / `lstart`，身份因此继续有效）。所以：发布成功前绝不执行；launcher 中途死亡时写端关闭，shim 读到 EOF 就以 `EXIT_NO_LAUNCHER` 退出、永不启动；发布异常时先关写端并用有界 `wait` 确认回收，确认不到就保留状态并以非零退出，不谎报已清理。**ready 字节是不可逆提交点**：提交之后的任何错误（包括 stdout 关闭时 `log` 抛 `BrokenPipeError`）都不会回收网关或清掉状态；真实断管被 `log_quiet` 识别后把 stdout 切到 `/dev/null`，成功操作的退出码不会被解释器退出 flush 改成 120（只在真实断管时重定向）。数字 pid 指针在捕获身份之前就已写入，所以"发布失败且无法确认回收"留下的是 `claim + 裸数字指针`（后续命令只验证该 pid 是否真的不在，存活 / 未知一律保态并非零退出），也可能是 `claim` **无指针**（指针写入失败如 ENOSPC 或 launcher 提前退出）——后者无法证明"没 spawn 过"，同样 fail closed 保态，需人工核实（`ps -ef | grep test_env_exec`）后手工删 `.test-env/{lock,pid,build-info.json}`；只有本次失败已确认回收时才就地清理。

**遗留状态回退**：早期版本写的 `lock` 没有令牌（空文件），或状态里根本没有 `lock`。这种遗留状态在存活时一律 `legacy` → fail closed（不会被采纳），确认退出 / 僵尸后才按「尚无更新发布 + pid 指针一致」释放。

**平台限制**：没有 pidfd（Python 未暴露 `pidfd_send_signal`），身份复核与 `kill` 是两次独立系统调用；`guard` 只对同一 launcher 的协作进程生效（它不约束任意外部 `kill`），且只能把 TOCTOU 窗口压到临界区内。本次之前发布的裸 pid 状态没有原始身份，无法区分"真实例"与"复用该号的无关进程"：升级后旧实例仍在运行时，`stop` / `restart` / `start` 一律 exit 1，需要人工 `ps` 核实并自行停止进程 —— 状态只在一个确认退出之后被释放。
