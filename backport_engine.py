"""构建修复回补（backport）引擎。

把一个**只有一个父提交**的修复（非合并提交）相对其父提交的改动，同时
移植到两条**未被任何 worktree 检出**的本地维护分支。整个过程满足：

- 受理时记录两条分支各自的分支头（accepted_head），并在真正写入前
  再次核对；准备期间任一分支头发生变化，则两条分支都不推进；
- 移植只取修复相对父提交的 diff（`git diff <parent> <fix>`），在各自
  独立的临时 worktree 中以 `git apply --3way` 应用，不触碰当前工作区，
  也不触碰定位引擎正在使用的 worktree（回补使用独立的根目录）；
- 应用后文件树与分支头文件树相同的分支，不产生新提交，沿用原 SHA；
- 任一分支冲突、分支头变化或无法加锁，本次两条分支都不推进（ref 更新
  使用单条 `git update-ref --stdin` 原子事务，CAS 失败整体回滚）；
- 成功返回两条分支的结果 SHA；失败指出受阻分支，冲突时列出冲突文件。

并发与锁：
- 进程间：对回补根目录下的锁文件 flock（非阻塞），拿不到即“无法加锁”；
- 进程内：threading.Lock 串行化回补请求并保护内存中的最近一次结果。
"""

from __future__ import annotations

import fcntl
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field

# 回补结果状态
BP_SUCCESS = "success"  # 两条分支都处理完（可能含“无改动、沿用原 SHA”）
BP_CONFLICT = "conflict"
BP_HEAD_CHANGED = "head_changed"
BP_LOCK_FAILED = "lock_failed"
BP_INVALID = "invalid"          # 入参/前置条件不满足
BP_FAILED = "failed"            # 其他 git/IO 失败

# 单个分支的处理结果
BR_OK = "applied"               # 应用成功并产生新提交
BR_NOOP = "no_change"           # 文件树未变，沿用原 SHA
BR_CONFLICT = "conflict"
BR_HEAD_CHANGED = "head_changed"
BR_BLOCKED = "blocked"          # 另一条分支失败，本分支未推进
BR_SKIPPED = "skipped"          # 前置校验未过，未开始处理


class BackportError(Exception):
    """可展示给用户的错误（入参非法、git 失败等）。"""


@dataclass
class BranchResult:
    branch: str
    accepted_head: str
    result_sha: str | None = None        # 成功后分支指向的 SHA
    status: str = BR_SKIPPED
    new_commit: str | None = None        # 实际新建的提交（no_change 时为 None）
    conflict_files: list[str] = field(default_factory=list)
    detail: str = ""

    def as_dict(self) -> dict:
        return {
            "branch": self.branch,
            "status": self.status,
            "accepted_head": self.accepted_head,
            "accepted_short": self.accepted_head[:10],
            "result_sha": self.result_sha,
            "result_short": self.result_sha[:10] if self.result_sha else None,
            "new_commit": self.new_commit,
            "new_short": self.new_commit[:10] if self.new_commit else None,
            "conflict_files": list(self.conflict_files),
            "detail": self.detail,
        }


def _run_git(repo: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    """执行 git，返回 CompletedProcess（不抛异常，由调用方判断 returncode）。"""
    return subprocess.run(
        ["git", "-C", repo, *args],
        input=stdin,
        capture_output=True,
        text=True,
    )


def _git(repo: str, *args: str, stdin: str | None = None) -> str:
    proc = _run_git(repo, *args, stdin=stdin)
    if proc.returncode != 0:
        raise BackportError(
            f"git {' '.join(args)} 失败: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


class BackportEngine:
    """在独立 worktree 根目录中完成双分支回补。"""

    def __init__(self, repo_path: str, worktree_root: str, tick_seam=None):
        self.repo_path = os.path.abspath(repo_path)
        self.worktree_root = os.path.abspath(worktree_root)
        # 测试/演示用接缝：每个 worktree 准备好后、应用补丁前调用，
        # 可在此时从外部推动分支头，以复现“准备期间分支头已变”。
        self._tick_seam = tick_seam
        self._proc_lock = threading.Lock()
        self._last_result: dict | None = None
        self._in_validation = True
        os.makedirs(self.worktree_root, exist_ok=True)
        self._lock_path = os.path.join(self.worktree_root, "backport.lock")
        # 持锁清理，避免删掉另一进程正在使用的 run 目录；拿不到锁说明
        # 另有回补正在进行，跳过清理即可。
        with open(self._lock_path, "w") as lock_file:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError):
                pass
            else:
                try:
                    self._startup_cleanup()
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    # ------------------------------------------------------------------
    # 清理与锁
    # ------------------------------------------------------------------

    def _startup_cleanup(self) -> None:
        """清掉本引擎根目录下上次遗留的临时 worktree（只清理自己的目录）。"""
        try:
            for name in os.listdir(self.worktree_root):
                if name == os.path.basename(self._lock_path):
                    continue
                shutil.rmtree(os.path.join(self.worktree_root, name), ignore_errors=True)
            prune = _run_git(self.repo_path, "worktree", "prune")
            if prune.returncode != 0:
                pass  # 清理失败不致命，正式流程里的失败会照常报错
        except FileNotFoundError:
            pass

    def _checked_out_branches(self) -> set[str]:
        """当前被任意 worktree（含主工作区）检出的本地分支。"""
        out = _git(self.repo_path, "worktree", "list", "--porcelain")
        checked: set[str] = set()
        for line in out.splitlines():
            if line.startswith("branch refs/heads/"):
                checked.add(line[len("branch refs/heads/"):])
        return checked

    # ------------------------------------------------------------------
    # 对外查询
    # ------------------------------------------------------------------

    def list_branches(self) -> list[dict]:
        """列出本地分支及其分支头、是否被检出。"""
        if not os.path.isdir(os.path.join(self.repo_path, ".git")):
            raise BackportError(f"仓库不存在: {self.repo_path}")
        checked = self._checked_out_branches()
        out = _git(
            self.repo_path, "for-each-ref",
            "--format=%(refname:short)%00%(objectname)%00%(contents:subject)"
            "%00%(HEAD)",
            "refs/heads",
        )
        branches = []
        for line in out.splitlines():
            if not line:
                continue
            name, sha, subject, head_mark = (line.split("\x00", 3) + [""] * 4)[:4]
            branches.append({
                "branch": name,
                "sha": sha,
                "short": sha[:10],
                "subject": subject,
                "checked_out": name in checked,
                "is_head": head_mark == "*",
            })
        return branches

    def last_result(self) -> dict | None:
        with self._proc_lock:
            return dict(self._last_result) if self._last_result else None

    # ------------------------------------------------------------------
    # 回补主流程
    # ------------------------------------------------------------------

    def backport(self, fix_ref: str, branch_a: str, branch_b: str) -> dict:
        """同步执行一次双分支回补，返回结构化结果。"""
        with self._proc_lock:
            self._in_validation = True
            try:
                result = self._backport_locked(fix_ref, branch_a, branch_b)
            except BackportError as exc:
                # 入参校验阶段抛出的错误归为 invalid；受理之后的内部失败
                # 归为 failed（两类分支都不推进）。
                status = BP_INVALID if self._in_validation else BP_FAILED
                result = {
                    "status": status,
                    "ok": False,
                    "fix": fix_ref,
                    "branches": [],
                    "blocked": [b for b in (branch_a, branch_b) if b],
                    "conflict_files": [],
                    "reason": str(exc),
                    "ts": time.time(),
                }
            finally:
                self._in_validation = False
            self._last_result = result
            return result

    def _backport_locked(self, fix_ref: str, branch_a: str, branch_b: str) -> dict:
        if not os.path.isdir(os.path.join(self.repo_path, ".git")):
            raise BackportError(f"不是 git 仓库: {self.repo_path}")

        fix_ref = (fix_ref or "").strip()
        branch_a = (branch_a or "").strip()
        branch_b = (branch_b or "").strip()
        if not fix_ref or not branch_a or not branch_b:
            raise BackportError("需要提供修复提交和两条维护分支")
        if branch_a == branch_b:
            raise BackportError("两条维护分支不能相同")

        # ---- 1. 进程间加锁（非阻塞）------------------------------------
        lock_file = open(self._lock_path, "w")
        try:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                return self._fail(
                    BP_LOCK_FAILED, [],
                    reason=f"无法获得回补锁（可能有另一个回补正在进行）: {exc}",
                    blocked=[branch_a, branch_b],
                    fix_ref=fix_ref,
                )

            # ---- 2. 校验修复提交：必须存在且只有一个父提交 --------------
            fix_sha = self._resolve(fix_ref)
            parents = _git(self.repo_path, "rev-list", "--parents", "-n", "1",
                           fix_sha).split()
            # 输出: <commit> <parent1> [<parent2> ...]
            if len(parents) < 2:
                raise BackportError(
                    f"修复提交 {fix_sha[:10]} 没有父提交，无法取相对父提交的改动"
                )
            if len(parents) > 2:
                raise BackportError(
                    f"修复提交 {fix_sha[:10]} 是合并提交（有多个父提交），"
                    "请选择只有一个父提交的修复"
                )
            parent_sha = parents[1]
            fix_subject = _git(
                self.repo_path, "show", "-s", "--format=%s", fix_sha
            ).strip()

            # ---- 3. 校验两条分支：本地存在、互不相同、均未被检出 --------
            local_branches = {b["branch"] for b in self.list_branches()}
            for name in (branch_a, branch_b):
                if name not in local_branches:
                    raise BackportError(f"本地分支不存在: {name}")
            checked = self._checked_out_branches()
            for name in (branch_a, branch_b):
                if name in checked:
                    raise BackportError(
                        f"分支 {name} 正被某个 worktree 检出，回补要求分支未检出"
                    )

            # ---- 4. 受理：记录各自分支头 --------------------------------
            accepted = {
                name: self._branch_head(name) for name in (branch_a, branch_b)
            }
            # 受理完成，后续失败属于执行期失败而非入参非法
            self._in_validation = False
            results = {
                name: BranchResult(branch=name, accepted_head=accepted[name])
                for name in (branch_a, branch_b)
            }
            run_dir = os.path.join(
                self.worktree_root, f"run-{os.getpid()}-{int(time.time() * 1000)}"
            )
            os.makedirs(run_dir, exist_ok=True)

            # 修复补丁（二进制安全），只含该修复相对其父提交的改动
            patch_proc = _run_git(
                self.repo_path, "diff", "--binary", parent_sha, fix_sha
            )
            if patch_proc.returncode != 0:
                raise BackportError(f"生成修复补丁失败: {patch_proc.stderr.strip()}")
            patch = patch_proc.stdout

            # ---- 5. 逐分支在独立临时 worktree 中应用 --------------------
            prepared: list[tuple[str, str]] = []  # (branch, worktree_path)
            try:
                for name in (branch_a, branch_b):
                    wt_path = os.path.join(run_dir, name.replace("/", "__"))
                    add = _run_git(
                        self.repo_path, "worktree", "add", "--quiet", "--detach",
                        wt_path, accepted[name],
                    )
                    if add.returncode != 0:
                        results[name].status = BR_SKIPPED
                        results[name].detail = (
                            f"无法创建临时 worktree: {add.stderr.strip()}"
                        )
                        return self._fail(
                            BP_FAILED, list(results.values()),
                            reason=results[name].detail,
                            blocked=[branch_a, branch_b], fix_ref=fix_ref,
                        )
                    prepared.append((name, wt_path))

                    # 接缝：模拟准备期间外部把分支推到新头
                    if self._tick_seam is not None:
                        self._tick_seam(name, accepted[name])

                    # 应用前再次核对分支头是否仍是受理时的 SHA
                    current_head = self._branch_head(name)
                    if current_head != accepted[name]:
                        results[name].status = BR_HEAD_CHANGED
                        results[name].detail = (
                            f"受理时分支头 {accepted[name][:10]}，"
                            f"准备期间已变为 {current_head[:10]}"
                        )
                        results[name].result_sha = current_head
                        other = branch_b if name == branch_a else branch_a
                        results[other].status = BR_BLOCKED
                        results[other].detail = (
                            f"因 {name} 的分支头在准备期间变化，本次不推进"
                        )
                        return self._fail(
                            BP_HEAD_CHANGED, list(results.values()),
                            reason=results[name].detail,
                            blocked=[other], fix_ref=fix_ref,
                        )

                    apply_proc = _run_git(
                        wt_path, "apply", "--3way", "--index", stdin=patch
                    )
                    if apply_proc.returncode != 0:
                        conflict_files = self._unmerged_files(wt_path)
                        results[name].status = BR_CONFLICT
                        results[name].conflict_files = conflict_files
                        results[name].detail = (
                            apply_proc.stderr.strip()
                            or "补丁无法干净应用（存在冲突）"
                        )
                        other = branch_b if name == branch_a else branch_a
                        results[other].status = BR_BLOCKED
                        results[other].detail = (
                            f"因 {name} 应用冲突，本次两条分支都不推进"
                        )
                        return self._fail(
                            BP_CONFLICT, list(results.values()),
                            reason=results[name].detail,
                            blocked=[other], fix_ref=fix_ref,
                            conflict_files=conflict_files,
                        )

                    # ---- 6. 比较应用后文件树与分支头文件树 --------------
                    head_tree = _git(wt_path, "rev-parse", "HEAD^{tree}").strip()
                    index_tree_proc = _run_git(wt_path, "write-tree")
                    if index_tree_proc.returncode != 0:
                        raise BackportError(
                            f"读取应用后文件树失败: {index_tree_proc.stderr.strip()}"
                        )
                    new_tree = index_tree_proc.stdout.strip()
                    if new_tree == head_tree:
                        # 文件树没有变化：不产生新提交，沿用原 SHA
                        results[name].status = BR_NOOP
                        results[name].result_sha = accepted[name]
                        results[name].detail = "应用后文件树未变，沿用原分支头 SHA"
                        prepared.pop()  # 该 worktree 无需保留到提交阶段
                        self._remove_worktree(wt_path)
                        continue

                    new_commit = self._commit_backport(
                        wt_path, accepted[name], fix_sha, fix_subject
                    )
                    results[name].status = BR_OK
                    results[name].new_commit = new_commit
                    results[name].result_sha = new_commit

                # ---- 7. 原子事务更新两条分支 ref（CAS 旧头 -> 新 SHA）--
                cmd_lines = []
                for name in (branch_a, branch_b):
                    r = results[name]
                    cmd_lines.append(
                        f"update refs/heads/{name} {r.result_sha} {r.accepted_head}"
                    )
                upd = _run_git(
                    self.repo_path, "update-ref", "--stdin",
                    stdin="\n".join(cmd_lines) + "\n",
                )
                if upd.returncode != 0:
                    # 分支头在受理后被外部改动，CAS 失败 -> 整体不推进
                    stale = []
                    for name in (branch_a, branch_b):
                        cur = self._branch_head(name)
                        if cur != accepted[name]:
                            stale.append(name)
                            results[name].status = BR_HEAD_CHANGED
                            results[name].result_sha = cur
                            results[name].detail = (
                                f"受理时分支头 {accepted[name][:10]}，"
                                f"写入时已变为 {cur[:10]}"
                            )
                        else:
                            results[name].status = BR_BLOCKED
                            results[name].detail = (
                                "原子更新被拒绝，本次两条分支都不推进"
                            )
                    return self._fail(
                        BP_HEAD_CHANGED, list(results.values()),
                        reason=upd.stderr.strip() or "分支头校验失败，事务已回滚",
                        blocked=[n for n in (branch_a, branch_b) if n not in stale],
                        fix_ref=fix_ref,
                    )

                # 成功：核对分支头确实指向结果 SHA
                for name in (branch_a, branch_b):
                    expected = results[name].result_sha
                    actual = self._branch_head(name)
                    if actual != expected:
                        raise BackportError(
                            f"{name} 写入后分支头核对失败：期望 "
                            f"{expected[:10]}，实际 {actual[:10]}"
                        )
                    results[name].result_sha = actual
                return self._success(fix_sha, fix_subject, list(results.values()))
            finally:
                # 无论成功失败，清理本次创建的全部临时 worktree
                for _, wt_path in prepared:
                    self._remove_worktree(wt_path)
                shutil.rmtree(run_dir, ignore_errors=True)
        finally:
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_file.close()

    # ------------------------------------------------------------------
    # 提交与清理
    # ------------------------------------------------------------------

    def _commit_backport(
        self, wt_path: str, head_sha: str, fix_sha: str, fix_subject: str
    ) -> str:
        """在临时 worktree 中基于当前 index 生成回补提交。"""
        tree = _git(wt_path, "write-tree").strip()
        # 复用原修复的作者与提交说明，追加 Backport-of 尾注；提交者用原作者身份，
        # 时间取当前时间，避免依赖仓库里的 user.name/user.email 配置。
        author_name = _git(wt_path, "show", "-s", "--format=%an", fix_sha).rstrip()
        author_email = _git(wt_path, "show", "-s", "--format=%ae", fix_sha).rstrip()
        body = _git(wt_path, "show", "-s", "--format=%b", fix_sha).rstrip()
        message = fix_subject
        if body:
            message += "\n\n" + body
        message += f"\n\nBackport-of: {fix_sha}\n"
        # commit-tree 的作者/提交者身份都取自环境变量（提交者时间取当前时间），
        # 因此不依赖仓库里的 user.name/user.email 配置。
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME=author_name,
            GIT_AUTHOR_EMAIL=author_email,
            GIT_COMMITTER_NAME=author_name,
            GIT_COMMITTER_EMAIL=author_email,
        )
        proc = subprocess.run(
            ["git", "-C", wt_path, "commit-tree", tree, "-p", head_sha,
             "-m", message],
            capture_output=True, text=True, env=env,
        )
        if proc.returncode != 0:
            raise BackportError(f"创建回补提交失败: {proc.stderr.strip()}")
        return proc.stdout.strip()

    def _unmerged_files(self, wt_path: str) -> list[str]:
        proc = _run_git(wt_path, "diff", "--name-only", "--diff-filter=U")
        if proc.returncode != 0 or not proc.stdout.strip():
            # 退路：从 status --porcelain 里取 U 状态条目
            st = _run_git(wt_path, "status", "--porcelain")
            files = [
                line[3:] for line in st.stdout.splitlines()
                if line[:2] in {"UU", "AA", "DU", "UD", "AU", "UA", "DD"}
            ]
            return sorted(set(files))
        return [f for f in proc.stdout.splitlines() if f]

    def _remove_worktree(self, wt_path: str) -> None:
        proc = _run_git(self.repo_path, "worktree", "remove", "--force", wt_path)
        if proc.returncode != 0:
            shutil.rmtree(wt_path, ignore_errors=True)
            _run_git(self.repo_path, "worktree", "prune")

    # ------------------------------------------------------------------
    # 小工具与结果封装
    # ------------------------------------------------------------------

    def _resolve(self, rev: str) -> str:
        proc = _run_git(self.repo_path, "rev-parse", "--verify", f"{rev}^{{commit}}")
        if proc.returncode != 0:
            raise BackportError(f"无法解析提交: {rev}")
        return proc.stdout.strip()

    def _branch_head(self, branch: str) -> str:
        proc = _run_git(self.repo_path, "rev-parse", "--verify",
                        f"refs/heads/{branch}")
        if proc.returncode != 0:
            raise BackportError(f"无法读取分支头: {branch}")
        return proc.stdout.strip()

    def _success(self, fix_sha: str, fix_subject: str, branches: list[BranchResult]) -> dict:
        return {
            "status": BP_SUCCESS,
            "ok": True,
            "fix": {"sha": fix_sha, "short": fix_sha[:10], "subject": fix_subject},
            "branches": [b.as_dict() for b in branches],
            "blocked": [],
            "conflict_files": [],
            "reason": "",
            "ts": time.time(),
        }

    def _fail(
        self,
        status: str,
        branches: list[BranchResult],
        reason: str,
        blocked: list[str],
        fix_ref: str,
        conflict_files: list[str] | None = None,
    ) -> dict:
        return {
            "status": status,
            "ok": False,
            "fix": fix_ref,
            "branches": [b.as_dict() for b in branches],
            "blocked": blocked,
            "conflict_files": conflict_files or [],
            "reason": reason,
            "ts": time.time(),
        }
