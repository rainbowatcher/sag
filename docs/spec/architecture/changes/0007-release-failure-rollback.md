---
created: 2026-12-14
updated: 2026-12-14
type: 修改
---

# 0007 — release.py 失败时回滚自身改动

## 动机

`scripts/release.py` 的顺序是「写版本文件 → `git commit -- <paths>` → `git tag`」。任一步失败只返回非零退出码，已写入的版本号会留在工作区；tag 失败时还会留下一个没有 tag 的 release commit。

## 需求变更

- 写文件前记录目标文件（根 `Cargo.toml`、`Cargo.lock`、npm 文件）的原始字节；失败时恢复，被 `.gitignore` 忽略的 `Cargo.lock` 同样恢复。
- `git commit` 失败：恢复文件，工作区回到运行前。
- `git tag` 失败：用 CAS `update-ref` 撤销本次 commit（校验分支仍指向该提交、父提交是原 HEAD），并把目标路径的索引条目恢复为提交前的暂存内容；不删除任何 tag，不动无关的已暂存内容或工作区改动。
- `git tag` 子进程启动失败（`OSError`）与 tag 非零退出走同一回滚路径；提交前的索引快照获取失败直接失败，不在空快照上继续。
- tag 创建成功后只剩提示输出；其失败不回滚已发布的 commit / tag。
- 普通异常恢复文件。不处理并发写、信号与断电。

## 代码变更

| 文件 | 变更 |
|------|------|
| [`scripts/release.py`](../../../../scripts/release.py) | 写前快照 + 失败恢复；tag 失败用 CAS 撤销 commit 并恢复目标路径索引；原主流程提取为 `_release()` |
| [`scripts/tests/test_release.py`](../../../../scripts/tests/test_release.py) | 新增：临时仓库（离线裸 `origin`）覆盖成功、commit 失败、tag 失败三条路径 |

## 测试

- 成功：四个版本文件升级，创建 `chore: release vX.Y.Z` commit 与轻量 tag。
- `git commit` 失败（pre-commit hook 拒绝）：文件（含被忽略的 `Cargo.lock`）与 HEAD / 索引 / tag 全部保持原样。
- `git tag` 失败（非零退出与启动 `OSError` 各一例）：撤销 commit 使 `HEAD` 回到原提交；目标路径恢复提交前的暂存内容与工作区字节；无关的已暂存内容与工作区改动不变。
- tag 创建成功后的提示输出失败：退出码仍为 0，commit 与 tag 保留、文件保持升级后版本。
- 测试 `setUp` 清除宿主注入的 `GIT_DIR` / `GIT_INDEX_FILE` / `GIT_WORK_TREE` 等定位变量，保证 pre-commit 期间跑测试不触碰真实仓库索引。
