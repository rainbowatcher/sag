# SAG (Smart AI Gateway) 项目指南

## 关键命令

### 门禁 / 跨前后端（推荐入口）
- `just verify` — 全量验证：`fmt-check` + `lint` + `test`（前后端 + scripts/ python 工具），等价于 pre-commit hook 三条轨之和
- `just verify-rust` / `just verify-ui` / `just test-scripts` — 只跑单轨验证（hook 按暂存文件类型分别调用）
- `just fmt` — rustfmt + oxfmt 格式化（**会改写文件**）
- `just fmt-check` — 格式化检查（只读，不改写文件）
- `just lint` — `cargo clippy --all-targets -- -D warnings` + oxlint + vue-tsc
- `just test` — Rust 单元/集成测试（默认跳过 doc test）+ 前端测试 + scripts/ python 工具测试；`just test --doc` 只跑 doc test

### 后端 (Rust)
- `just build` — 构建 release
- `just test-rust` — 仅 Rust **全量**测试（无参数时默认 `--tests`，跳过 doc test；另外固定再跑一遍 `-p sag-gateway --features embed-ui`，故需要 `sag-ui/dist/`）
- `just test-rust --doc` — 仅文档测试
- `just test-rust-nextest` — **可选**的本地全量 Rust 提速路径：用 nextest 跑与 `just test-rust` 相同的两条通路（默认特性 + `-p sag-gateway --features embed-ui`），同样跳过 doc test；不参与 `just verify` / pre-commit / CI。需自备工具（`cargo install cargo-nextest --locked --version 0.9.152`，实测版本，不强制对齐），recipe 不会自动安装；未装时 `cargo nextest` 直接报 `error: no such command: nextest`（exit 101）。
- `just test-crate sag-config` — 单个 crate 的**全部**测试（包级，含 doc test）
- `just clippy` — 仅 clippy
- `just run` / `just run-release` — 以 debug / release 模式运行网关（经 `scripts/dev_env.py` 注入 `.dev/xdg/` 的 `XDG_*` 覆盖，不碰生产数据）
- `just dev` — 通过 `scripts/dev.py` 同时启动前后端（后端同样注入 `.dev/xdg/`）
- `just dev-clean` — 删除 dev 轨隔离数据（`.dev/`，含 dev 用 analytics 库与日志）；`just clean` 只清构建产物，不碰 `.dev/`

### 前端 (`sag-ui/`)
- `pnpm dev` — 启动 Vite 开发服务器
- `pnpm build` — 生产构建
- `just ui-lint` — oxlint 检查（`just lint` 的子步骤）
- `just ui-typecheck` — vue-tsc 类型检查（`just lint` 的子步骤）
- `just ui-fmt` — oxfmt 格式化（`just fmt` 的子步骤）
- `just ui-test` — 前端测试（迭代时跑这个；`just test` 的子步骤）

### 测试节奏：聚焦迭代 → 集成阶段全量

- **迭代时**直接调 `cargo test` 并带过滤，不经 `just`：
  - 单元测试按模块路径过滤：`cargo test -p sag-dispatch --lib dispatch::resolve::tests`
  - 集成测试按 target 过滤：`cargo test -p sag-router --test systemone_ingress`
  - 特性门控的网关用例必须显式开特性：`cargo test -p sag-gateway --features embed-ui --bin sag ui_routes::tests`（需先 `just ui-build` 产出 `sag-ui/dist/`）
- `just test-rust -p …` **不是**聚焦入口：`justfile` 的 `test-rust` 固定跑两条 `cargo test`，你的参数会原样追加到第二条 `-p sag-gateway --features embed-ui` 上（如 `just test-rust -p sag-config` 会连网关一起跑），用 `cargo test` 直接过滤。
- `just test-crate <crate>` 是包级入口（`cargo test -p <crate>`，跑该包所有 target 含 doc test）：适合单 crate 收尾，不适合单测级迭代。
- `just test-rust-nextest` 是**可选**的本地全量提速入口（nextest，本机实测全量约 4.4s vs `cargo test` 约 16.7s，1938 tests / 34 binaries）：范围与 `just test-rust` 完全一致（默认特性 + `embed-ui` 两条，跳过 doc test），因而不接受参数——过滤会静默缩小范围，需要聚焦就直调 `cargo nextest run -p … -- <过滤>`。它不属于 `just verify` / pre-commit / CI，缺失 nextest 时不做回退；先 `just ui-build` 才能跑 `embed-ui` 那条（读 `sag-ui/dist/`），且 `--workspace` 不可省（本 workspace 无默认成员，否则选中 0 个包而安静通过）。
- **按依赖面扩大范围**：改动共享层（`sag-core` / `sag-config` / IR、trait、公开签名）时，把受影响的下游 crate 一并聚焦测（如改 `sag-dispatch` 后补 `cargo test -p sag-router`），再决定是否升全量。
- **别把零测试当通过**：过滤串写错时 cargo 仍 exit 0 并打 `0 passed; 0 filtered out`。先用 `cargo test -p <crate> --lib <过滤> -- --list` 确认命中数（如 `28 tests, 0 benchmarks`）。
- **集成阶段 / 准备提交时**才跑全量：`just verify`（fmt-check + lint + Rust/前端/scripts 测试），或单轨 `just verify-rust` / `just verify-ui`；提交门禁由 pre-commit hook 复查同三条轨（见「重要规则 → Git」），不需要手工先跑一遍。

## 代码规范

### Rust

- **错误处理**: 使用 `AppError` (thiserror) + `sag_core::Result<T>`，通过 `IntoResponse` 转为 JSON 错误响应
- **测试**: 使用 `#[cfg(test)] mod tests` + `#[tokio::test]`，优先内联测试
- **单元测试 vs 集成测试目录规范**:
  - **单元测试**: 放在 `src/` 文件中，通过 `#[cfg(test)] mod tests` 内联于被测模块底部。只测试当前模块的内部细节，不依赖外部资源（文件系统、网络、环境变量、config handle）。使用 `test_dispatch_runtime()` 或 `test_app_state()` 等内存 fixture
  - **集成测试**: 放在 crate 级 `tests/` 目录下（如 `sag-router/tests/auth_regression.rs`）。测试跨模块的公共 API 或完整请求生命周期，允许配置文件和端到端请求
  - **何时写哪个**: 逻辑正确性验证 → 单元测试（内联）；跨模块协作 / 完整流程 / admin API → 集成测试（`tests/` 目录）
- **验证 codebase**: 迭代时用上面「测试节奏」里的聚焦 `cargo test -p …`；集成阶段 / 准备提交时才跑 `just verify`（全量）或 `just verify-rust`（只 Rust）。`just test` 是「Rust + 前端 + scripts 全量」，不是每次改动的默认入口；需要 doc test 时用 `just test-rust --doc`
- **当前仓库现状**: 无 examples；暂无会执行的 doc test；bin 测试仅 `sag-gateway` 的 `--bin sag`（含 `ui_routes` 时需 `--features embed-ui`）
- **共享状态**: `AppState` 使用 `Arc<RwLock<...>>` + `ConfigHandle`
- **Provider 模式**: `#[async_trait] pub trait LlmProvider`，通过 `Arc<dyn LlmProvider>` 存储
- **导入顺序**: 标准库 → 外部 crate → 内部 crate, 空行分组
- **模块导出**: `lib.rs` 统一 `pub use ...` 重新导出公开类型
- **格式化**: 任何对 `.rs` 文件的修改完成后，必须运行 `just fmt`（rustfmt + oxfmt）确保代码符合 rustfmt / oxfmt 风格。pre-commit hook 会以 `just verify-rust` / `just verify-ui` 复查（只读，详见「重要规则 → Git」），未格式化的代码无法通过。

### 前端 (Vue/TypeScript)
- **组件**: `<script setup lang="ts">` Composition API
- **命名**: 组件 `PascalCase`, 文件 `kebab-case`, 变量/函数 `camelCase`
- **状态管理**: Pinia (composition API 风格)
- **样式**: Tailwind CSS utility 类, 不使用 scoped CSS
- **路径别名**: `@/` 映射到 `src/`
- **验证**: 改动 `.ts` / `.vue` 后迭代跑 `just ui-test`，收尾跑 `just verify-ui`（只含前端轨；`just lint` 会连 Rust clippy 一起跑）；pre-commit hook 会自动执行 `just verify-ui`

## 重要规则

### UI 组件
`sag-ui/src/components/ui/` 目录由 shadcn-vue 自动生成，规则见该目录下的 [`AGENTS.md`](sag-ui/src/components/ui/AGENTS.md)。

### Git
- **完成工作后必须提交**：任何代码改动在收尾时都要 commit，不允许留下未提交的改动（未完成、被阻塞或用户明确要求不提交时除外，需在回复中说明原因）
- **提交门禁由 `scripts/hooks/pre-commit` 自动执行**，不需要在提交前手动跑一遍验证；hook 按暂存文件类型分轨，纯文档改动不会拖起 `cargo test`：

  | 暂存文件 | 执行的 recipe | 具体动作（全部只读） |
  |---|---|---|
  | `*.rs` / `Cargo.toml`（含 `**/Cargo.toml` 嵌套 manifest）/ `Cargo.lock` / `justfile` / `.cargo/*` + `.cargo/**/*` / `rust-toolchain.toml` | `just verify-rust` | `cargo fmt --all --check` → `cargo clippy --all-targets -- -D warnings` → `cargo test --no-fail-fast --tests` |
  | `sag-ui/**` / `justfile` | `just verify-ui` | `oxfmt --check` → `oxlint` → `vue-tsc --noEmit` → 前端测试 |
  | `scripts/**` | `just test-scripts` | python unittest（`scripts/release_notes.py` 等的单元测试，当前仅 release_notes 有用例，只读） |

  - 三条轨相加 = `just verify`（前后端 + scripts/ 全量）；本地想提前自查就手动跑它们
  - hook **只检查不改写**（一律 `--check` / `--noEmit`），不会静默修改你暂存的内容；格式报错请跑 `just fmt` 修好再提交
  - 任一步失败即中止提交，失败信息里会打印修复命令与绕过方式
  - hook 由 `just setup` 安装（`git config core.hooksPath scripts/hooks`）；GUI git 客户端不加载 shell rc，找不到 `just`/`cargo`/`pnpm` 时会以 `[ERROR] 找不到 just` 报错，去终端提交即可
- 跳过 git hooks：`SKIP_SIMPLE_GIT_HOOKS=1 git commit`（应急用；hook 失败信息里也会提示）
- `cargo clippy` 和 `cargo check` 请通过 `just lint` / `just test` 手动执行
- `gateway.toml` 已 gitignored，不要提交
- 不要修改已存在的 commit，除非用户明确要求

### API 设计
- 遵循 OpenAI `/v1/chat/completions` 接口格式
- 错误响应格式: `{ "error": { "code": "...", "message": "..." } }`
- 避免使用路径参数

### 网关设计原则
- **对网关而言，拒绝未知值是反模式**：解析配置或请求体时应容忍未知**字段**（额外字段），采取「忽略 / 透传」而非「报错拒绝」的策略，以保证前向兼容与多 provider 适配。
- **边界——类型化枚举值除外**：配置中带语义的枚举（`strategy` / `key_strategy` / `provider_type` / `proxy_mode` 等）遵循 loader 的严格校验，未知枚举值直接报错（请求体则 422）。静默回退到默认值可能改变行为（如 `proxy_mode = "enabled"` 意外回退为 `inherit` 导致直连），比报错更危险。新增枚举时应沿用此模式。

### 文档优先原则
- 遇到框架/库相关的使用问题、API 语法、配置选项或版本迁移时，**优先通过 `find-docs` skill 查阅最新官方文档**，不要依赖训练数据中的知识。
- **排查问题时尤其要遵循此原则**——先查官方文档确认 API 签名、配置项、版本差异，再下结论，避免凭记忆或过时经验猜测。

## 测试环境

`scripts/test-env.py` 提供与开发环境物理隔离的 release 路径，agent 工具与运维脚本均通过 `just test-env <子命令>` 操作。

### 两轨对比

两轨都通过向子进程注入 `XDG_*` 覆盖把数据关在项目内：开发轨 → `.dev/xdg/`（`scripts/dev_env.py`），测试轨 → `.test-env/xdg/`（`scripts/test-env.py`）。生产路径只在直接 `cargo run`（不经注入）时生效。

| 维度 | 开发轨 (`just dev` / `just run`) | 测试轨 (`just test-env`) |
|---|---|---|
| Rust 二进制 | `cargo run` 的 debug 实例 | `./target/release/sag`（事先 `just build-test`） |
| 前端 | Vite dev server 独立 HMR | emit 后的产物通过 `rust-embed` 嵌入二进制（`--features embed-ui`） |
| 默认端口 | 37210（读 `gateway.toml`） | 37211（读 `gateway.test.toml`） |
| 状态目录 | `.dev/xdg/{config,data,state}` | `.test-env/{pid,lock,build-info.json,guard,stderr.log}` + `.test-env/xdg/`（`pid` 一行裸数字，身份在 `lock` 的单行 JSON 记录里） |
| 日志（仅非 TTY） | `.dev/xdg/state/sag/logs/sag.log.YYYY-MM-DD`（`XDG_STATE_HOME` → `.dev/xdg/state`，每日滚动，tracing-appender 写入；`just dev` 的 stdout 走管道故为非 TTY，dev.py 捕获该管道并以 `[BE]` 标签回显；TTY 下直接 `just run` 只输出终端、不写文件） | `.test-env/xdg/state/sag/logs/sag.log.YYYY-MM-DD`（每日滚动，grep 友好；stdout 重定向到 DEVNULL，**stderr 捕获到 `.test-env/stderr.log`**） |
| 配置 | `gateway.toml`；fallback 为 `.dev/xdg/config/sag/gateway.toml`（`XDG_CONFIG_HOME` → `.dev/xdg/config`） | `gateway.test.toml`（从 `gateway.test.example.toml` 复制） |
| SQLite | `.dev/xdg/data/sag/analytics.db`（`XDG_DATA_HOME` → `.dev/xdg/data`） | `.test-env/xdg/data/sag/analytics-test.db` |
| 清理 | `just dev-clean`（删 `.dev/`；`just clean` 不触碰） | `just test-env stop` 后可整体删 `.test-env/` |

### 启动顺序

```bash
just build-test                # 一次性：pnpm build UI → cargo --features embed-ui
just test-env start            # 后台拉起，写入 .test-env/{pid,lock,build-info.json}（见「身份记录」）
just test-env status           # 查看 pid / 记录的身份 / 启动时间 / uptime / binary mtime / config mtime / log tail
just test-env restart          # 优雅重启：SIGTERM → 等旧进程真正退出（无 deadline、不 SIGKILL）→ start
just test-env stop             # SIGTERM → 5s grace → SIGKILL（应急路径，会截断在途响应；SIGKILL 后有界确认退出）
```

### 默认子命令：status（不是 start）

不带任何子命令直接调用 `just test-env` 等价于 `just test-env status`。这是 `scripts/test-env.py` 中 argparse `args.cmd` 为 `None` 时 fallback 到 `cmd_status()` 的有意设计 —— status 是 read-only、副作用为零，作默认安全；start 会 fork + 写 pid + 占 37211 端口，作为默认会让 `<tab>` 补全误起实例。

```bash
just test-env          # → status（不是 start）
just test-env status   # 显式声明，与上面等价
just test-env start    # 真正启动 gateway；同上必须显式写
```

误输 `just test-env` 看到 `[ERR] no test-env state (`.test-env/pid` missing)` 不是错，是状态为空 —— 跑 `just test-env start` 即可拉起。启动路径上的 4 类常见 bail 见下一小节。

State（`.test-env/`）、配置（`gateway.test.toml`）、分析库（`.test-env/xdg/data/sag/analytics-test.db`）、日志（`.test-env/xdg/state/sag/logs/sag.log.*`）均列入 `.gitignore`，不会污染版本控制。

### XDG Base Directory

SAG 遵循 XDG 标准（`sag-core/src/paths.rs` 是唯一解析点）：配置 → `$XDG_CONFIG_HOME/sag`，analytics 数据库 → `$XDG_DATA_HOME/sag`，滚动日志 → `$XDG_STATE_HOME/sag/logs`；三个变量未设置/为空/相对路径时回退 `$HOME` 下的规范默认值（`~/.config`、`~/.local/share`、`~/.local/state`）。配置查找顺序：`--config` / 位置参数 > 项目根 `gateway.toml`（存在时，向后兼容）> `$XDG_CONFIG_HOME/sag/gateway.toml`。配置里的相对 `sqlite://` DSN 锚定到 `$XDG_DATA_HOME/sag`，老配置无感迁移。

**双注入**：两轨都靠 launcher 向子进程注入项目内 `XDG_*` 覆盖实现物理隔离，Rust 侧无「测试/开发模式」分支：

| 轨 | 注入者 | XDG 根 | 实际落点 |
|---|---|---|---|
| 开发轨（`just dev` / `just run` / `just run-release`） | `scripts/dev_env.py` 的 `dev_env()`（`dev.py` 在拉起 `watchexec → cargo run` 时复用同一函数） | `.dev/xdg/` | 库 `.dev/xdg/data/sag/analytics.db`、日志（仅非 TTY）`.dev/xdg/state/sag/logs/`、配置 fallback `.dev/xdg/config/sag/gateway.toml` |
| 测试轨（`just test-env`） | `scripts/test-env.py` 的 `child_env()` | `.test-env/xdg/` | 库 `.test-env/xdg/data/sag/analytics-test.db`、日志 `.test-env/xdg/state/sag/logs/` |

注入值必须是**绝对路径**：`paths.rs` 会把空的或相对的 `XDG_*` 视为未设置并静默回退到 `$HOME` 默认值，隔离会无声失效。

**迁移提示（唯一有意 break）**：以前靠 `~/.config/sag/gateway.toml` fallback 的开发者，dev 轨现在读不到它了 —— 把该文件复制成项目根 `gateway.toml`，或放到 `.dev/xdg/config/sag/gateway.toml`。**逃生口**：绕过 launcher 直接 `cargo run`（不带注入，可再自行导出 `XDG_*` 指到任意位置）；`just dev` / `just run` / `just run-release` 会**无条件覆盖**这三个变量，预先导出无效。

### Agent 工具接入要点

- **工作面是 `just test-env <subcommand>`**，所有子命令与 `--binary` / `--config` 参数透传给 `python3 scripts/test-env.py`。
- **start 的 fail-fast 路径**：缺 `./target/release/sag` → exit 1 + `[ERR] binary not found ... did you run \`just build-test\`?` ；缺 `gateway.test.toml` → exit 1 + `[ERR] config not found`。Agent 拿到 exit code 后追查即可，无须自己预先验证。
- **状态迁移自串行化**：`start` / `stop` / `restart` 的每次状态迁移都在 `.test-env/guard` 上取短 `flock`（`start` 的占用与发布也在锁内），agent 无须自己加锁。`lock` 的首行是 claim 记录（`{"v":2,"generation":…,"pid":null}`），发布后原子替换为完整记录：generation + pid + `source` + `token` 绑在同一个单行 JSON 里，**generation 仍判清理与发布，OS 身份仍判等待与信号**。四个子命令动作前先分类（absent / ours / gone / legacy / unpublished / dangling / unknown / invalid），只有"完整记录 + 指针一致 + token 匹配"才发信号。探针**来源钉死**、三态（匹配 / 确认退出 / 未知）：未知绝不当成"已退出"——drain 等待重试，连续失败约 5s 后 `restart` 以可操作错误放弃并保留状态（不发信号、不启动替代实例），`stop` 升级前复核失败以 **exit 1** 退出并保留进程与状态。缺席确认只有两种合法组合：`/proc` ENOENT **且** procfs 仍可信（`self/stat` 可读）**且** `kill(pid, 0)` 返回 `ESRCH`；或 `ps` 无输出 + 正常状态 0/1 + 同一 `ESRCH`（成功 / EPERM 为未知，`ps` 被信号杀死或带诊断输出一律为未知）。`kill(pid, 0)` 只作佐证，不作身份、不授权发信号。proc token 形如 `proc-starttime:boot:<boot_id>:<ticks>`（唯一来源 `/proc/sys/kernel/random/boot_id`，**不设 `btime` 等回退** —— 换来源等于换方案，`boot_id` 暂时读不到会被误读成"已退出"）：start-time 只是"自本次启动起的 tick"，不带 boot 标签就无法区分重启后的同 pid 同 tick，因此跨 boot 的记录必然 token 不匹配 ⇒ 视为已退出（不发信号）；读不到 boot_id 则不产生 token（unknown，状态保留，恢复后可继续）；两段式旧 token 与 `btime:` token 一律拒绝（fail closed）。
- **身份记录与 fail-closed**：`.test-env/pid` 永远是一行裸数字（`kill $(cat .test-env/pid)` 照旧可用），身份只在 `lock` 里。**只有数字、没有身份记录的遗留状态**在进程存活时一律拒绝（不采纳、不发信号、不清理，exit 1 并提示 `ps -o pid,lstart,stat,command -p <pid>` 人工核实），只有确认退出 / 僵尸才释放 —— 升级前启动的旧实例若还在跑，需要手动 `kill` 后再让启动器清理。`claim` 记录（无身份）**不能**当作"没 spawn 过"直接清理：带指针的 `claim`（`unconfirmed`）只验证该 pid 是否真的不在（存活 / 未知一律 exit 1 保态），不带指针的 `claim`（`unpublished`，指针写入失败如 ENOSPC 或 launcher 提前退出）同样 fail closed 保态，需 `ps -ef | grep test_env_exec` 人工核实后手工删 `.test-env/{lock,pid,build-info.json}`（**本次失败已确认回收**时启动器会自己就地清理）。完整记录缺指针 / 指针与记录不一致 / 记录不可解析一律 exit 1 不动。`stop` 的 SIGKILL 之后要经 2s 有界确认看到进程真正退出才释放，超时或未知一律非零退出并保态。
- **发布顺序（不要绕过 launcher 手工起实例）**：`start` 先 spawn `scripts/test_env_exec.py`（exec shim），它阻塞在 pipe 上等 ready 字节；launcher 在它尚未 exec 时捕获身份、写裸数字指针与完整记录、写 build-info，**最后**才发字节让 shim 在同 pid 上 exec `sag`。所以"发布成功前绝不执行"、"launcher 中途死亡时 shim 读到 EOF 即退出、不留未跟踪网关"、"发布失败必须先确认回收 shim，确认不到则保态并非零退出"成立。**ready 字节是不可逆提交点**：提交之后（包括 stdout 已关闭时 `log` 的 `flush` 抛 `BrokenPipeError`）任何错误都不会回收网关、不会清状态；真实的断管会被 `log_quiet` 识别（重新 `flush` 仍失败）并把 stdout `dup2` 到 `/dev/null`，避免解释器退出时的再次 flush 让成功的 `start` / `stop` / `restart` 变成 **exit 120**（只在真实断管时重定向，不动别人的 stdout）。指针在捕获身份**之前**就已写入，所以"发布失败且无法确认回收"留下的可能是 `claim + 裸数字指针`（下次命令只验证该 pid 是否真的不在，存活 / 未知一律 exit 1 保态，绝不凭裸 pid 发信号），也可能是 `claim` **无指针**（指针写入失败如 ENOSPC，或 launcher 在写指针前退出）——后者无法证明"没 spawn 过"，同样 fail closed 保态，提示 `ps -ef | grep test_env_exec` 人工核实后再手工删 `.test-env/{lock,pid,build-info.json}`；只有本次失败**已确认回收**时才就地清理。确认缺席（僵尸 / 不存在）后才释放。
- **`stop` 与 `restart` 的停止语义不同**：`restart` 只发 SIGTERM 且**无 deadline、永不 SIGKILL**，一直等旧进程真正退出（在途模型流可能跑几分钟），随后才 start；要强制结束在途响应只能用 `stop`（5s SIGTERM → SIGKILL）或 `kill -9`。网关自身没有 drain 超时，所以 `restart` 在遇到永不结束的请求时会一直等 —— 这是设计，不是挂死。
- **并发契约**：`guard` 的 `flock` 不跨 drain 等待，所以 `restart` 等的时候 `stop` 仍能对同一个 PID 发信号；若另一个 `start` / `restart` 在此期间替换了实例，被取代的 `restart` 以 exit 1 退出且**不动**新手实例（check `just test-env status`）。PID 在等待期间被无关进程复用视为"旧进程已退出"：不跟随、不再发信号，`restart` 继续。
- **PID 文件是 canonical pointer**：status 路径先看 `.test-env/pid`（一行裸数字），再读 `lock` 记录验证身份、best-effort 读 `build-info.json`（缺失时打 `(build-info.json unavailable — partial state)` 而不是硬退）。status 会额外打印 `Identity: <token>  (<source>)`（遗留状态打印 `(not recorded …)`），状态字符串区分 `alive (identity verified)` / `DEAD (recorded identity confirms it exited)` / `alive, but no recorded identity` / `nothing running (publication never completed)` / `unknown (...)`。无状态 → exit 1 + `[ERR] no test-env state`；状态非法 / 完整记录缺指针 → exit 1 + 提示手工检查。agent 可作为运行探针使用。
- **日志路径**：`.test-env/xdg/state/sag/logs/sag.log.YYYY-MM-DD` 每日滚动（tracing-appender 管理；test-env 向子进程注入 `XDG_STATE_HOME=$PROJECT/.test-env/xdg/state`）；SAG 进程不会自己重开该文件，reader agent 可放心 `tail -f` 或 `grep`。非 tracing 的 stderr（panic、`Error:`）落到 `.test-env/stderr.log`，排查静默失败时优先看它。
- **隐式前置依赖**：改 `sag-ui/**.{ts,vue}` 之后必须重跑 `just build-test`，不然 `./target/release/sag` 仍是上一版 UI；改 `gateway.test.toml` 不需重建二进制（文件级 notify 热重载）。

## 开发环境与测试环境的边界

`just dev` 与 `just test-env` 共用 `.gitignore` 的 categorical 排除（`*.db` / `target/` / `node_modules/` / `.dev/` / `.test-env/`），但两者各自**不**感知对方的状态：开发轨的可变状态全在 `.dev/xdg/`（`just dev-clean` 显式删除，`just clean` 只清构建产物、不碰它），测试轨的在 `.test-env/`。开发轨禁用 test-env launcher，测试轨禁用 watchexec —— 否则 watch 触发 cargo 重建会让测试实例的 PID 失效，但 launcher 的状态目录不会自动清理，留下幽灵 pid 文件。

生产路径（`~/.local/share/sag`、`~/.local/state/sag`、`~/.config/sag`）在两轨下都不再被写入，只有绕过 launcher 直接 `cargo run` 才会命中。