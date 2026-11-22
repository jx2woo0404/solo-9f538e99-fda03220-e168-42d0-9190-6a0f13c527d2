"""backport_engine 的端到端自测。

覆盖：
- 双分支干净回补成功，结果 SHA 与分支头核对一致
- 一侧应用后文件树不变 -> 不产生新提交、沿用原 SHA
- 单侧冲突 -> 冲突文件列出，两条分支都不推进
- 准备期间分支头被外部推动 -> 两条分支都不推进
- 原子写入阶段分支头变化（CAS 失配）-> 事务整体回滚
- 无法加锁（另一进程/引擎持有锁）
- 入参校验：合并提交/根提交、分支不存在、相同分支、分支被检出
- 全程不改动主工作区与定位 worktree，临时 worktree 用完即清
- Flask API 冒烟（/api/branches、/api/backport、/api/backport/status）
"""

import fcntl
import os
import subprocess
import threading
import time

import pytest

from backport_engine import (
    BP_CONFLICT,
    BP_HEAD_CHANGED,
    BP_INVALID,
    BP_LOCK_FAILED,
    BP_SUCCESS,
    BR_BLOCKED,
    BR_CONFLICT,
    BR_NOOP,
    BR_OK,
    BackportEngine,
    BackportError,
)

GIT_ENV = dict(
    os.environ,
    GIT_AUTHOR_NAME="T",
    GIT_AUTHOR_EMAIL="t@example.com",
    GIT_COMMITTER_NAME="T",
    GIT_COMMITTER_EMAIL="t@example.com",
)


def git(repo, *args, env=None):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=env or GIT_ENV,
    ).stdout.strip()


def make_engine(repo, tmp_path, tick_seam=None):
    return BackportEngine(
        repo_path=str(repo),
        worktree_root=str(tmp_path / "bp-worktrees"),
        tick_seam=tick_seam,
    )


@pytest.fixture()
def repo(tmp_path):
    """构造回补血仓库：

    main: c0(base) - c1(引入 bug) - c2(其他改动) - c3(修复 bug，单父)
    分支：
      m-clean   指向 c1（含 bug，补丁可干净应用）
      m-clean2  指向 c2（含 bug，补丁可干净应用）
      m-conflict 从 c1 拉出并改了同一行（应用冲突）
      m-noop    指向 c3（文件树已含修复，应用为空改动）
      m-noop2   同样指向 c3，用于两个空改动分支的组合
      m-checked 指向 c1，稍后被一个 worktree 检出
    """
    r = tmp_path / "repo"
    r.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)],
                   check=True, env=GIT_ENV)

    def commit(msg, n):
        env = dict(GIT_ENV,
                   GIT_AUTHOR_DATE=f"@{1700000000 + n * 60} +0000",
                   GIT_COMMITTER_DATE=f"@{1700000000 + n * 60} +0000")
        subprocess.run(["git", "-C", str(r), "commit", "-q", "-m", msg],
                       check=True, env=env)

    (r / "calc.py").write_text(
        "def factorial(n):\n    result = 1\n"
        "    for i in range(1, n + 1):\n        result *= i\n"
        "    return result\n"
    )
    (r / "other.txt").write_text("v0\n")
    git(r, "add", "-A")
    commit("base", 0)
    c0 = git(r, "rev-parse", "HEAD")

    # c1：引入 bug（差一）
    (r / "calc.py").write_text(
        "def factorial(n):\n    result = 1\n"
        "    for i in range(1, n):\n        result *= i\n"
        "    return result\n"
    )
    git(r, "add", "-A")
    commit("introduce off-by-one", 1)
    c1 = git(r, "rev-parse", "HEAD")

    # c2：无关改动
    (r / "other.txt").write_text("v2\n")
    git(r, "add", "-A")
    commit("touch other", 2)
    c2 = git(r, "rev-parse", "HEAD")

    # c3：修复（单父）
    (r / "calc.py").write_text(
        "def factorial(n):\n    result = 1\n"
        "    for i in range(1, n + 1):\n        result *= i\n"
        "    return result\n"
    )
    git(r, "add", "-A")
    commit("Fix factorial off-by-one", 3)
    c3 = git(r, "rev-parse", "HEAD")

    git(r, "branch", "m-clean", c1)
    git(r, "branch", "m-clean2", c2)
    git(r, "branch", "m-noop", c3)
    git(r, "branch", "m-noop2", c3)

    # 冲突分支：在 c1 上把同一循环体改成维护线写法
    git(r, "checkout", "-q", "-b", "m-conflict", c1)
    (r / "calc.py").write_text(
        "def factorial(n):\n    result = 1\n"
        "    # maintenance line keeps its own accumulator style\n"
        "    for i in range(1, n):\n        result = result * i\n"
        "    return result\n"
    )
    git(r, "add", "-A")
    commit("maint accumulator", 4)
    c_conf = git(r, "rev-parse", "HEAD")

    git(r, "branch", "m-checked", c1)
    git(r, "checkout", "-q", "main")

    return {
        "path": r,
        "c0": c0, "c1": c1, "c2": c2, "fix": c3, "conflict_head": c_conf,
    }


def head(repo, branch):
    return git(repo, "rev-parse", f"refs/heads/{branch}")


def wait_for(cond, timeout=10.0, interval=0.02, desc="condition"):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return
        time.sleep(interval)
    raise AssertionError(f"超时等待: {desc}")


# ---------------------------------------------------------------------
# 1. 双成功 + 分支头核对
# ---------------------------------------------------------------------

def test_backport_both_branches_success(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    a0, b0 = head(r, "m-clean"), head(r, "m-clean2")

    result = bp.backport(repo["fix"], "m-clean", "m-clean2")
    assert result["status"] == BP_SUCCESS
    rows = {b["branch"]: b for b in result["branches"]}
    assert rows["m-clean"]["status"] == BR_OK
    assert rows["m-clean2"]["status"] == BR_OK
    # 结果 SHA 与实际分支头一致
    assert head(r, "m-clean") == rows["m-clean"]["result_sha"]
    assert head(r, "m-clean2") == rows["m-clean2"]["result_sha"]
    assert rows["m-clean"]["accepted_head"] == a0
    assert rows["m-clean2"]["accepted_head"] == b0
    # 新提交的父是受理时分支头，且内容等于修复补丁
    new = rows["m-clean"]["new_commit"]
    assert git(r, "rev-parse", f"{new}^") == a0
    patch_original = subprocess.run(
        ["git", "-C", str(r), "diff", f"{repo['fix']}^", repo["fix"]],
        capture_output=True, text=True, check=True).stdout
    patch_backport = subprocess.run(
        ["git", "-C", str(r), "diff", f"{new}^", new],
        capture_output=True, text=True, check=True).stdout
    # 去掉 index 行（blob 哈希必然不同）后补丁应一致
    strip = lambda p: "\n".join(l for l in p.splitlines()
                                 if not l.startswith("index "))
    assert strip(patch_original) == strip(patch_backport)
    # 修复说明与 Backport-of 尾注
    msg = git(r, "log", "-1", "--format=%B", new)
    assert "Fix factorial off-by-one" in msg
    assert f"Backport-of: {repo['fix']}" in msg


# ---------------------------------------------------------------------
# 2. 文件树不变 -> 沿用原 SHA，不产生新提交
# ---------------------------------------------------------------------

def test_no_change_branch_keeps_original_sha(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    noop_before = head(r, "m-noop")
    clean_before = head(r, "m-clean")

    result = bp.backport(repo["fix"], "m-clean", "m-noop")
    assert result["status"] == BP_SUCCESS
    rows = {b["branch"]: b for b in result["branches"]}
    noop = rows["m-noop"]
    applied = rows["m-clean"]
    assert noop["status"] == BR_NOOP
    assert noop["new_commit"] is None
    assert noop["result_sha"] == noop_before  # 沿用原 SHA
    assert head(r, "m-noop") == noop_before   # 分支头核对
    assert applied["status"] == BR_OK
    assert head(r, "m-clean") == applied["result_sha"]
    assert applied["result_sha"] != clean_before


def test_both_no_change_keeps_both_heads(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    noop_before = head(r, "m-noop")
    noop2_before = head(r, "m-noop2")
    result = bp.backport(repo["fix"], "m-noop", "m-noop2")
    assert result["status"] == BP_SUCCESS
    for b in result["branches"]:
        assert b["status"] == BR_NOOP
        assert b["new_commit"] is None
    assert head(r, "m-noop") == noop_before
    assert head(r, "m-noop2") == noop2_before


# ---------------------------------------------------------------------
# 3. 单侧冲突 -> 列出冲突文件，两条分支都不推进
# ---------------------------------------------------------------------

def test_one_sided_conflict_blocks_both_branches(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    clean_before = head(r, "m-clean")
    conflict_before = head(r, "m-conflict")

    result = bp.backport(repo["fix"], "m-clean", "m-conflict")
    assert result["status"] == BP_CONFLICT
    assert result["conflict_files"] == ["calc.py"]
    assert result["blocked"] == ["m-clean"]
    rows = {b["branch"]: b for b in result["branches"]}
    assert rows["m-conflict"]["status"] == BR_CONFLICT
    assert rows["m-conflict"]["conflict_files"] == ["calc.py"]
    assert rows["m-clean"]["status"] == BR_BLOCKED
    # 两条分支头都原样不动
    assert head(r, "m-clean") == clean_before
    assert head(r, "m-conflict") == conflict_before


def test_conflict_on_first_branch_blocks_second(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    clean_before = head(r, "m-clean")
    conflict_before = head(r, "m-conflict")
    # 冲突分支排在第一位
    result = bp.backport(repo["fix"], "m-conflict", "m-clean")
    assert result["status"] == BP_CONFLICT
    assert result["blocked"] == ["m-clean"]
    assert head(r, "m-conflict") == conflict_before
    assert head(r, "m-clean") == clean_before


# ---------------------------------------------------------------------
# 4. 准备期间分支头变化 -> 两条都不推进
# ---------------------------------------------------------------------

def test_head_changes_during_preparation(repo, tmp_path):
    r = repo["path"]
    clean_before = head(r, "m-clean")
    clean2_before = head(r, "m-clean2")
    moved = threading.Event()

    def seam(branch, accepted):
        if branch == "m-clean" and not moved.is_set():
            # 在该分支 worktree 准备好后、应用补丁前，从外部把分支头推到 c2
            subprocess.run(
                ["git", "-C", str(r), "update-ref",
                 "refs/heads/m-clean", repo["c2"], accepted],
                check=True, env=GIT_ENV,
            )
            moved.set()

    bp = make_engine(r, tmp_path, tick_seam=seam)
    result = bp.backport(repo["fix"], "m-clean", "m-clean2")
    assert moved.is_set()
    assert result["status"] == BP_HEAD_CHANGED
    rows = {b["branch"]: b for b in result["branches"]}
    assert rows["m-clean"]["status"] == "head_changed"
    assert rows["m-clean"]["result_sha"] == repo["c2"]
    assert rows["m-clean2"]["status"] == BR_BLOCKED
    # 变化的分支停在外部推入的新头；另一条完全不动
    assert head(r, "m-clean") == repo["c2"]
    assert head(r, "m-clean2") == clean2_before
    assert clean_before != repo["c2"]


def test_head_change_at_commit_phase_rolls_back_transaction(repo, tmp_path):
    """两个分支都干净应用，但在 update-ref 前外部改动其中一条分支头。"""
    r = repo["path"]
    clean_before = head(r, "m-clean")
    clean2_before = head(r, "m-clean2")
    moved = threading.Event()

    def seam(branch, accepted):
        # 两个 worktree 都准备完、补丁都应用完之后（第二条分支处理时）
        # 再推动第一条分支的头，触发原子事务 CAS 失配
        if branch == "m-clean2" and not moved.is_set():
            subprocess.run(
                ["git", "-C", str(r), "update-ref",
                 "refs/heads/m-clean", repo["c2"], clean_before],
                check=True, env=GIT_ENV,
            )
            moved.set()

    bp = make_engine(r, tmp_path, tick_seam=seam)
    result = bp.backport(repo["fix"], "m-clean", "m-clean2")
    assert moved.is_set()
    assert result["status"] == BP_HEAD_CHANGED
    # 事务整体回滚：m-clean2 也不能推进
    assert head(r, "m-clean") == repo["c2"]
    assert head(r, "m-clean2") == clean2_before


# ---------------------------------------------------------------------
# 5. 无法加锁
# ---------------------------------------------------------------------

def test_lock_contention_returns_lock_failed(repo, tmp_path):
    r = repo["path"]
    root = tmp_path / "bp-worktrees"
    root.mkdir(parents=True)
    lock_file = open(root / "backport.lock", "w")
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        bp = make_engine(r, tmp_path)
        result = bp.backport(repo["fix"], "m-clean", "m-clean2")
        assert result["status"] == BP_LOCK_FAILED
        assert set(result["blocked"]) == {"m-clean", "m-clean2"}
        # 没有任何分支被推进
        assert head(r, "m-clean") == repo["c1"]
        assert head(r, "m-clean2") == repo["c2"]
    finally:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        lock_file.close()

    # 锁释放后同目录引擎可正常工作
    bp2 = make_engine(r, tmp_path)
    result = bp2.backport(repo["fix"], "m-clean", "m-clean2")
    assert result["status"] == BP_SUCCESS


def test_serial_requests_run_one_after_another(repo, tmp_path):
    """进程内并发两个回补请求：线程锁串行化，二者都应成功。"""
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    results = []

    def run(b1, b2):
        results.append(bp.backport(repo["fix"], b1, b2)["status"])

    # 先把 m-clean/m-clean2 回补，再让第二组用两个空改动分支（必然成功）
    t1 = threading.Thread(target=run, args=("m-clean", "m-clean2"))
    t2 = threading.Thread(target=run, args=("m-noop", "m-noop2"))
    t1.start(); t2.start(); t1.join(); t2.join()
    assert results == [BP_SUCCESS, BP_SUCCESS]


# ---------------------------------------------------------------------
# 6. 入参校验
# ---------------------------------------------------------------------

def test_rejects_merge_commit_fix(repo, tmp_path):
    r = repo["path"]
    # 制造一个合并提交
    git(r, "checkout", "-q", "-b", "side", repo["c1"])
    (r / "side.txt").write_text("side\n")
    git(r, "add", "-A")
    env = dict(GIT_ENV, GIT_AUTHOR_DATE="@1700001000 +0000",
               GIT_COMMITTER_DATE="@1700001000 +0000")
    subprocess.run(["git", "-C", str(r), "commit", "-q", "-m", "side"],
                   check=True, env=env)
    git(r, "checkout", "-q", "main")
    merge = subprocess.run(
        ["git", "-C", str(r), "merge", "--no-ff", "-m", "merge side", "side"],
        capture_output=True, text=True, env=GIT_ENV,
    )
    assert merge.returncode == 0
    merge_sha = git(r, "rev-parse", "HEAD")
    git(r, "checkout", "-q", "main")  # 已是 main
    bp = make_engine(r, tmp_path)
    result = bp.backport(merge_sha, "m-clean", "m-clean2")
    assert result["status"] == BP_INVALID
    assert "合并提交" in result["reason"]
    # 分支未动
    assert head(r, "m-clean") == repo["c1"]


def test_rejects_root_commit_fix(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    result = bp.backport(repo["c0"], "m-clean", "m-clean2")
    assert result["status"] == BP_INVALID
    assert "父提交" in result["reason"]


def test_rejects_missing_or_identical_branches(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    result = bp.backport(repo["fix"], "m-clean", "nope/not-exist")
    assert result["status"] == BP_INVALID and "不存在" in result["reason"]

    result = bp.backport(repo["fix"], "m-clean", "m-clean")
    assert result["status"] == BP_INVALID and "相同" in result["reason"]

    result = bp.backport("", "m-clean", "m-clean2")
    assert result["status"] == BP_INVALID


def test_rejects_checked_out_branch(repo, tmp_path):
    r = repo["path"]
    wt = tmp_path / "co-worktree"
    git(r, "worktree", "add", "--quiet", str(wt), "m-checked")
    try:
        bp = make_engine(r, tmp_path)
        result = bp.backport(repo["fix"], "m-checked", "m-clean")
        assert result["status"] == BP_INVALID
        assert "检出" in result["reason"]
        assert head(r, "m-checked") == repo["c1"]
    finally:
        git(r, "worktree", "remove", "--force", str(wt))


def test_list_branches_marks_checkout(repo, tmp_path):
    r = repo["path"]
    wt = tmp_path / "co-worktree"
    git(r, "worktree", "add", "--quiet", str(wt), "m-checked")
    try:
        bp = make_engine(r, tmp_path)
        rows = {b["branch"]: b for b in bp.list_branches()}
        assert rows["m-checked"]["checked_out"] is True
        assert rows["m-clean"]["checked_out"] is False
        assert rows["main"]["is_head"] is True
    finally:
        git(r, "worktree", "remove", "--force", str(wt))


# ---------------------------------------------------------------------
# 7. 隔离性：不动主工作区、不留临时 worktree、不碰定位 worktree 根
# ---------------------------------------------------------------------

def test_workspace_and_worktree_isolation(repo, tmp_path):
    r = repo["path"]
    bisect_root = tmp_path / "bisect-worktrees"
    bisect_root.mkdir()
    marker = bisect_root / "marker.txt"
    marker.write_text("do-not-touch")
    bp_root = tmp_path / "bp-worktrees"
    bp = BackportEngine(str(r), str(bp_root))

    main_head_before = head(r, "main")
    branch_before = head(r, "m-clean")
    # 主工作区记录初始状态（干净）
    status_before = subprocess.run(
        ["git", "-C", str(r), "status", "--porcelain"],
        capture_output=True, text=True, check=True).stdout

    result = bp.backport(repo["fix"], "m-clean", "m-clean2")
    assert result["status"] == BP_SUCCESS

    # 主工作区仍在 main、文件无脏改动
    assert git(r, "branch", "--show-current") == "main"
    status_after = subprocess.run(
        ["git", "-C", str(r), "status", "--porcelain"],
        capture_output=True, text=True, check=True).stdout
    assert status_after == status_before == ""
    assert head(r, "main") == main_head_before
    assert head(r, "m-clean") != branch_before  # 目标分支确实推进了

    # 回补 worktree 全部清理，只剩锁文件
    leftovers = [n for n in os.listdir(bp_root) if n != "backport.lock"]
    assert leftovers == []
    wt_list = git(r, "worktree", "list")
    assert "bp-worktrees" not in wt_list
    # 定位 worktree 根目录原封不动
    assert marker.read_text() == "do-not-touch"


def test_failed_backport_also_cleans_up_worktrees(repo, tmp_path):
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    bp.backport(repo["fix"], "m-clean", "m-conflict")
    root = tmp_path / "bp-worktrees"
    assert [n for n in os.listdir(root) if n != "backport.lock"] == []
    assert "bp-worktrees" not in git(r, "worktree", "list")


def test_post_write_head_verification_detects_mismatch(repo, tmp_path, monkeypatch):
    """事务写入后若实际分支头与结果 SHA 不符，必须报 failed 而非误报成功。"""
    r = repo["path"]
    bp = make_engine(r, tmp_path)
    real_branch_head = bp._branch_head
    calls = {"n": 0}

    def fake_head(branch):
        # 仅在写入后的核对阶段（m-clean 已被推进之后）返回失配值
        if branch == "m-clean" and head(r, "m-clean") != repo["c1"]:
            calls["n"] += 1
            return repo["c2"]
        return real_branch_head(branch)

    monkeypatch.setattr(bp, "_branch_head", fake_head)
    result = bp.backport(repo["fix"], "m-clean", "m-clean2")
    assert calls["n"] >= 1
    assert result["status"] == "failed"
    assert "核对失败" in result["reason"]


# ---------------------------------------------------------------------
# 8. Flask API 冒烟
# ---------------------------------------------------------------------

def test_flask_backport_api(repo, tmp_path):
    from app import create_app

    app = create_app(
        repo_path=str(repo["path"]),
        script_path="/bin/true",
        worktree_root=str(tmp_path / "wt"),
        backport_root=str(tmp_path / "bp-wt"),
        max_concurrent=2,
    )
    client = app.test_client()

    branches = client.get("/api/branches").get_json()["branches"]
    names = {b["branch"] for b in branches}
    assert {"m-clean", "m-clean2", "m-conflict", "m-noop", "main"} <= names

    resp = client.post("/api/backport", json={
        "fix": repo["fix"], "branch_a": "m-clean", "branch_b": "m-clean2"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == BP_SUCCESS
    assert len(data["branches"]) == 2

    status = client.get("/api/backport/status").get_json()["last_result"]
    assert status["status"] == BP_SUCCESS

    # 冲突 -> 400 且带冲突文件
    resp = client.post("/api/backport", json={
        "fix": repo["fix"], "branch_a": "m-clean", "branch_b": "m-conflict"})
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["status"] == BP_CONFLICT
    assert data["conflict_files"] == ["calc.py"]

    # 缺参 -> 400
    resp = client.post("/api/backport", json={"fix": repo["fix"]})
    assert resp.status_code == 400
