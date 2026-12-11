# SAG — Smart AI Gateway 开发任务
#
# 用法:
#   just              # 列出所有任务
#   just dev           # 一键启动前后端开发环境
#   just build         # Release 构建
#   just test          # 运行所有测试

# 默认配置
config := "gateway.toml"
# ── 构建 ────────────────────────────────────────────────────────────

# Release 构建 Rust 项目
build:
    cargo build --release

# 单二进制部署构建（嵌入前端）。顺序串死避免 stale dist：
# 必须先 pnpm build 产 sag-ui/dist/，再让 cargo 把 dist/ 嵌入二进制。
build-test:
    pnpm -C sag-ui run build
    cargo build --release --features embed-ui

# Debug 构建
build-debug:
    cargo build

# 构建前端 (Vue + Vite)
ui-build:
    pnpm -C sag-ui run build

# 安装前端依赖
ui-install:
    pnpm -C sag-ui install

# ── 测试 ────────────────────────────────────────────────────────────

# 运行全部测试（Rust + 前端 + scripts/ 下的 python 工具）。Rust 默认只跑
# 单元/集成测试（跳过 doc test），追加参数会覆盖默认值，例如 `just test --doc`
# 只跑文档测试。
test *args:
    just test-rust {{ args }}
    just ui-test
    just test-scripts

# 运行 Rust 测试（无参数时默认 `--tests`，即跳过 doc test）。
# 第二条命令补跑 `embed-ui` 特性下的 sag-gateway：`sag-gateway/src/ui_routes/`
# 的 handler 由 `#[cfg(feature = "embed-ui")]` 门控，默认特性下完全不参与编译，
# 不显式开特性就会成为测试盲区。注意它需要 `sag-ui/dist/`（rust-embed 在编译期
# 读取该目录），未构建过 UI 时先跑 `just ui-build` 或 `just build-test`。
test-rust *args:
    cargo test --no-fail-fast {{ if args == "" { "--tests" } else { args } }}
    cargo test -p sag-gateway --features embed-ui --no-fail-fast {{ if args == "" { "--tests" } else { args } }}

# 可选本地提速：nextest 跑与 `test-rust` 相同的两条全量通路，不进 `just verify` / pre-commit / CI。
# 刻意不接受参数 —— 过滤条件会静默缩小范围。`--workspace` 不可省：本 workspace 无
# 默认成员，省略时 nextest 会选中 0 个包并安静通过（`--no-tests fail` 兜住空清单）。
# `embed-ui` 那条读 `sag-ui/dist/`，没跑过 `just ui-build`（或 `just build-test`）时先构建 UI。
# 工具需自备，本 recipe 不自动安装、不强制版本：
#   cargo install cargo-nextest --locked --version 0.9.152   # 实测版本
# 未装时 `cargo nextest` 直接报 `error: no such command: nextest`（exit 101）。
test-rust-nextest:
    cargo nextest run --workspace --tests --no-fail-fast --retries 0 --no-tests fail --status-level fail
    cargo nextest run -p sag-gateway --features embed-ui --tests --no-fail-fast --retries 0 --no-tests fail --status-level fail

# 运行前端测试
ui-test:
    pnpm -C sag-ui run test

# 运行 scripts/ 下 python 工具的单元测试（标准库 unittest，无第三方依赖）
test-scripts:
    python3 -m unittest discover -s scripts/tests -t scripts

# 运行单个 crate 的测试 (e.g. just test-crate sag-config)
test-crate crate:
    cargo test -p {{ crate }} --no-fail-fast

# ── 运行 ────────────────────────────────────────────────────────────

# dev 轨 XDG 隔离：经 scripts/dev_env.py 注入 `.dev/xdg/`，analytics 库 / 滚动
# 日志 / 配置 fallback 都落在项目内，不碰生产数据（滚动日志仅非 TTY 时落盘，TTY 下
# 只输出终端、不写文件）。
# 逃生口：绕过 launcher 直接 `cargo run`（无注入，可再自行导出 XDG_*）；本 recipe
# 会无条件覆盖 XDG_*，预先导出无效。
# 仅启动后端 (debug 模式)
run config=config:
    python3 scripts/dev_env.py -- cargo run -- {{ config }}

# 仅启动后端 (release 模式)，XDG 隔离同 run
run-release config=config:
    python3 scripts/dev_env.py -- cargo run --release -- {{ config }}

# 启动前端开发服务器
ui-dev:
    cd sag-ui && pnpm -C sag-ui run dev

# 预览前端构建产物
ui-preview:
    cd sag-ui && pnpm -C sag-ui run preview

# 启动 Histoire 组件文档开发服务器
ui-story:
    cd sag-ui && pnpm run story:dev

# ── 开发环境 ────────────────────────────────────────────────────────

# 后端子进程同样注入 dev 轨 XDG_* 覆盖，数据落在 `.dev/xdg/`，与生产 XDG
# 目录、`.test-env/` 均互不感知。
# 一键启动前后端开发环境 (推荐)
dev *args:
    python3 scripts/dev.py {{ args }}

# ── 代码质量 ────────────────────────────────────────────────────────

# 格式化 Rust + 前端（会改写文件）
fmt: fmt-rust ui-fmt

# 运行 rustfmt 格式化
fmt-rust:
    cargo fmt --all

# 运行 oxfmt 格式化
ui-fmt:
    pnpm -C sag-ui run format

# 格式化检查 Rust + 前端（只读，不改写文件）
fmt-check: fmt-check-rust ui-fmt-check

# 运行 rustfmt 格式化检查（只读）
fmt-check-rust:
    cargo fmt --all --check

# 运行 oxfmt 格式化检查（只读）
ui-fmt-check:
    pnpm -C sag-ui run format:check

# 运行 clippy 检查（第二条覆盖 `embed-ui` 门控代码，见 test-rust 注释）
clippy:
    cargo clippy --all-targets -- -D warnings
    cargo clippy -p sag-gateway --all-targets --features embed-ui -- -D warnings

# 运行前端 oxlint
ui-lint *args:
    pnpm -C sag-ui run lint {{ args }}

# 运行前端类型检查 (vue-tsc)
ui-typecheck:
    pnpm -C sag-ui run typecheck

# 运行 i18n 反回归检查（键/占位符/大括号奇偶、CJK 字面量扫描、死键报告）
ui-i18n-check:
    pnpm -C sag-ui run check:i18n

# 运行所有 lint (Rust clippy + 前端 oxlint + vue-tsc)
lint: clippy ui-lint ui-typecheck

# ── 验证门禁 ────────────────────────────────────────────────────────

# 全量验证：fmt-check + lint + test（前后端 + scripts/ python 工具）。
# pre-commit hook 的等价入口
verify: verify-rust verify-ui test-scripts

# Rust 轨验证：fmt-check + clippy + test
verify-rust: fmt-check-rust clippy test-rust

# 前端轨验证：fmt-check + oxlint/typecheck + test + i18n 反回归检查
verify-ui: ui-fmt-check ui-lint ui-typecheck ui-test ui-i18n-check

# ── 清理 ────────────────────────────────────────────────────────────

# dev 轨隔离数据在 `.dev/xdg/`，由 `just dev-clean` 显式删除（clean 不触碰）；
# 生产 analytics 数据库与滚动日志在用户级 XDG 目录（$XDG_DATA_HOME/sag、
# $XDG_STATE_HOME/sag，默认 ~/.local/share/sag 与 ~/.local/state/sag），属用户
# 数据，clean 也不触碰；测试轨的全部产物在 .test-env/ 下，`just test-env stop`
# 后可整体删除。
# 清理所有构建产物
clean:
    cargo clean
    rm -rf sag-ui/dist sag-ui/node_modules

# 只清理 Rust 构建产物
clean-rust:
    cargo clean

# 删除 dev 轨隔离数据（.dev/，含 dev 用 analytics 库与日志）
dev-clean:
    rm -rf .dev

# ── 文档 ────────────────────────────────────────────────────────────

# 构建文档网站
docs:
    pnpm -C docs run build

# 启动文档开发服务器 (热重载)
docs-serve:
    pnpm -C docs run dev

# ── 审计 ────────────────────────────────────────────────────────────

# cargo audit (需要先安装: cargo install cargo-audit)
audit:
    cargo audit

# ── 辅助 ────────────────────────────────────────────────────────────

# dev 轨注入了 XDG_*，配置也可改放 .dev/xdg/config/sag/gateway.toml（删掉项目根
# 的 gateway.toml 即可）。
# 一键初始化开发环境（可重复运行）；默认配置写在项目根目录（CWD 回退命中）
setup:
    git config core.hooksPath scripts/hooks
    @echo "✓ Git hooks installed"
    @if [ ! -f gateway.toml ]; then cp gateway.example.toml gateway.toml && echo "✓ Created gateway.toml"; else echo "  gateway.toml already exists"; fi
    pnpm -C sag-ui install
    @echo "✓ Frontend dependencies installed"
    @echo ""
    @echo "Development environment is ready!"
    @echo "Run 'just dev' to start."

# 查看项目树 (排除 target / node_modules)
tree:
    find . -not -path './target/*' -not -path './sag-ui/node_modules/*' -not -path './.git/*' -not -name '*.db*' | head -120

# 升级 Rust + npm 项目版本号、自动提交并打 tag：`just release minor`
# （major/minor/patch；升级后自动 git commit "chore: release vX.Y.Z" 并在该
# 提交上创建轻量 tag vX.Y.Z，不推送，只提交本次升级文件；成功后打印 push 命令；
# --dry-run 预览、--no-commit 跳过提交与打 tag、--npm 指定 package.json）
release *args:
    python3 scripts/release.py {{ args }}

# ── 测试环境 (test-env) ─────────────────────────────────────────────────

# 转发到 scripts/test-env.py：`just test-env start` / `stop` / `restart` / `status`
test-env *args:
    python3 scripts/test-env.py {{ args }}
