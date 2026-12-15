"""release.py 的失败回滚测试（临时 git 仓库 + 离线 bare origin）。

覆盖五条路径：
1. 成功：升级四个版本文件、创建 release commit 与轻量 tag。
2. `git commit` 失败：脚本改过的文件（含被 .gitignore 忽略的 Cargo.lock）恢复原样。
3. `git tag` 非零：CAS 撤销本次 commit，恢复目标路径提交前的暂存内容；无关的已
   暂存内容与工作区改动保持不变。
4. `git tag` 启动抛 OSError：与 3 走同一回滚路径。
5. tag 成功后的提示输出失败：不得回滚已发布的 commit / tag。
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import release  # noqa: E402  (需先修好 sys.path)

GIT = shutil.which("git")

# pre-commit hook 跑本套件时 Git 会注入这些定位变量（GIT_INDEX_FILE 尤其危险）：
# 临时仓库必须用干净环境，否则 git add / commit 会改写真实仓库的索引。
_GIT_LOCATING_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
    "GIT_PREFIX",
    "GIT_QUARANTINE_PATH",
)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [GIT or "git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@unittest.skipUnless(GIT, "git 不可用")
class ReleaseRollbackTest(unittest.TestCase):
    def setUp(self) -> None:
        env_patch = mock.patch.dict(os.environ, {}, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        for name in _GIT_LOCATING_ENV:
            os.environ.pop(name, None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        _git(self.root, "init", "-q", "-b", "main")
        _git(self.root, "config", "user.email", "test@example.com")
        _git(self.root, "config", "user.name", "test")
        _git(self.root, "config", "commit.gpgsign", "false")
        self.original = {
            "Cargo.toml": '[workspace.package]\nversion = "0.1.0"\n',
            "member/Cargo.toml": '[package]\nname = "demo"\nversion.workspace = true\n',
            "Cargo.lock": '[[package]]\nname = "demo"\nversion = "0.1.0"\n',
            "sag-ui/package.json": '{\n  "version": "0.1.0"\n}\n',
            "docs/package.json": '{\n  "version": "0.1.0"\n}\n',
            "notes.txt": "unrelated\n",
            # Cargo.lock 被忽略：脚本仍会同步它，失败时也必须恢复
            ".gitignore": "Cargo.lock\n",
        }
        for rel, text in self.original.items():
            self._write(rel, text)
        _git(
            self.root,
            "add",
            "Cargo.toml",
            "member/Cargo.toml",
            "sag-ui/package.json",
            "docs/package.json",
            "notes.txt",
            ".gitignore",
        )
        _git(self.root, "commit", "-q", "-m", "init")
        self.old_head = _git(self.root, "rev-parse", "HEAD")
        origin = Path(self._tmp.name) / "origin.git"
        _git(Path(self._tmp.name), "init", "-q", "--bare", str(origin))
        _git(self.root, "remote", "add", "origin", str(origin))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _read(self, rel: str) -> str:
        return (self.root / rel).read_text(encoding="utf-8")

    def _run(self, fail_tag: str | None = None) -> tuple[int, str]:
        out = io.StringIO()
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if list(cmd[:4]) == ["git", "-C", str(self.root.resolve()), "tag"]:
                if fail_tag == "raise":
                    raise OSError("simulated spawn failure")
                return subprocess.CompletedProcess(cmd, 1, "", "simulated tag failure")
            return real_run(cmd, *args, **kwargs)

        argv = ["release.py", "patch", "--root", str(self.root)]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with mock.patch.object(sys, "argv", argv):
                if fail_tag is not None:
                    with mock.patch.object(release.subprocess, "run", side_effect=fake_run):
                        code = release.main()
                else:
                    code = release.main()
        return code, out.getvalue()

    def _assert_untouched(self) -> None:
        self.assertEqual(_git(self.root, "rev-parse", "HEAD"), self.old_head)
        self.assertEqual(_git(self.root, "status", "--porcelain"), "")
        self.assertEqual(_git(self.root, "tag", "--list"), "")
        for rel, text in self.original.items():
            self.assertEqual(self._read(rel), text, rel)

    def test_success_commits_and_tags(self) -> None:
        code, out = self._run()
        self.assertEqual(code, 0, out)
        self.assertEqual(self._read("Cargo.toml"), '[workspace.package]\nversion = "0.1.1"\n')
        self.assertEqual(self._read("Cargo.lock"), '[[package]]\nname = "demo"\nversion = "0.1.1"\n')
        self.assertEqual(self._read("sag-ui/package.json"), '{\n  "version": "0.1.1"\n}\n')
        self.assertEqual(self._read("docs/package.json"), '{\n  "version": "0.1.1"\n}\n')
        self.assertEqual(_git(self.root, "log", "-1", "--format=%s"), "chore: release v0.1.1")
        self.assertEqual(
            _git(self.root, "rev-parse", "v0.1.1^{commit}"),
            _git(self.root, "rev-parse", "HEAD"),
        )
        self.assertEqual(_git(self.root, "status", "--porcelain"), "")

    def test_commit_failure_restores_files(self) -> None:
        hook = self.root / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        code, out = self._run()
        self.assertEqual(code, 1, out)
        self.assertIn("git commit 失败", out)
        self._assert_untouched()

    def _prepare_dirty_state(self) -> str:
        """目标路径有旧暂存内容，无关文件有 staged / worktree 改动；返回暂存版 Cargo.toml。"""
        staged_cargo = '[workspace.package]\nversion = "0.0.9"\n'
        self._write("Cargo.toml", staged_cargo)
        _git(self.root, "add", "Cargo.toml")
        self._write("Cargo.toml", self.original["Cargo.toml"])
        self._write("notes.txt", "staged notes\n")
        _git(self.root, "add", "notes.txt")
        self._write("notes.txt", "worktree notes\n")
        return staged_cargo

    def _assert_rolled_back(self, staged_cargo: str, status_before: str) -> None:
        self.assertEqual(_git(self.root, "rev-parse", "HEAD"), self.old_head)
        self.assertEqual(_git(self.root, "tag", "--list"), "")
        self.assertEqual(_git(self.root, "show", ":Cargo.toml"), staged_cargo.strip())
        self.assertEqual(_git(self.root, "show", ":notes.txt"), "staged notes")
        self.assertEqual(_git(self.root, "status", "--porcelain"), status_before)
        for rel in ("Cargo.toml", "Cargo.lock", "sag-ui/package.json", "docs/package.json"):
            self.assertEqual(self._read(rel), self.original[rel], rel)
        self.assertEqual(self._read("notes.txt"), "worktree notes\n")

    def test_tag_failure_undoes_commit_and_index(self) -> None:
        staged_cargo = self._prepare_dirty_state()
        status_before = _git(self.root, "status", "--porcelain")
        code, out = self._run(fail_tag="rc")
        self.assertEqual(code, 1, out)
        self.assertIn("git tag 失败", out)
        self.assertIn("已撤销 release commit", out)
        self._assert_rolled_back(staged_cargo, status_before)

    def test_tag_oserror_undoes_commit_and_index(self) -> None:
        staged_cargo = self._prepare_dirty_state()
        status_before = _git(self.root, "status", "--porcelain")
        code, out = self._run(fail_tag="raise")
        self.assertEqual(code, 1, out)
        self.assertIn("git tag 失败", out)
        self.assertIn("simulated spawn failure", out)
        self._assert_rolled_back(staged_cargo, status_before)

    def test_hint_failure_after_tag_keeps_published_state(self) -> None:
        real_branch = release.current_branch
        calls = {"n": 0}

        def flaky(root):
            calls["n"] += 1
            if calls["n"] > 1:  # 第一次是提交前解析 ref，之后是发布后打印提示
                raise OSError("simulated output failure")
            return real_branch(root)

        with mock.patch.object(release, "current_branch", side_effect=flaky):
            code, out = self._run()
        self.assertEqual(code, 0, out)
        self.assertEqual(_git(self.root, "log", "-1", "--format=%s"), "chore: release v0.1.1")
        self.assertEqual(
            _git(self.root, "rev-parse", "v0.1.1^{commit}"),
            _git(self.root, "rev-parse", "HEAD"),
        )
        self.assertEqual(self._read("Cargo.toml"), '[workspace.package]\nversion = "0.1.1"\n')


if __name__ == "__main__":
    unittest.main()
