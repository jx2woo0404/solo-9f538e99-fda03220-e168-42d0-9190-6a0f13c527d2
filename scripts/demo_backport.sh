#!/usr/bin/env bash
# 修复回补本地演示：在样例仓库的临时副本上演示三种情形，不污染样例仓库本身。
#
#   1. 双成功：maint/1.0 + maint/2.1 都干净应用，显示两条结果 SHA
#   2. 空改动：maint/2.0 已含修复，沿用原 SHA（不产生新提交）
#   3. 单侧冲突：maint/1.1 冲突，列出冲突文件，两条分支都不推进
#   4. 分支头变化：准备期间外部推动分支头，两条分支都不推进
#
# 用法: scripts/demo_backport.sh [样例仓库路径]
set -euo pipefail

SRC="${1:-$(dirname "$0")/../sample-repo}"
SRC="$(cd "$(dirname "$SRC")" && pwd)/$(basename "$SRC")"
WORK="$(mktemp -d)"
DEMO="$WORK/repo"
BPWT="$WORK/bp-worktrees"
trap 'rm -rf "$WORK"' EXIT

cp -r "$SRC" "$DEMO"
git -C "$DEMO" worktree prune >/dev/null

FIX="$(git -C "$DEMO" rev-parse HEAD)"          # 样例仓库 main 头即单父修复
echo "样例仓库: $DEMO"
echo "修复提交: $(git -C "$DEMO" show -s --format='%h %s' "$FIX")"
echo "维护分支:"
git -C "$DEMO" for-each-ref --format='  %(refname:short) @ %(objectname:short) %(contents:subject)' refs/heads
echo

run_py() {
  PROJECT_ROOT="$(cd "$(dirname "$0")/.." && pwd)" \
  python3 - "$DEMO" "$BPWT" "$FIX" <<'PYEOF'
import os, subprocess, sys, threading

sys.path.insert(0, os.environ["PROJECT_ROOT"])
from backport_engine import BackportEngine

repo, bp_root, fix = sys.argv[1], sys.argv[2], sys.argv[3]
bp = BackportEngine(repo, bp_root)


def show(title, result):
    print(f"--- {title} ---")
    print("状态:", result["status"])
    for b in result["branches"]:
        line = (f"  {b['branch']}: {b['status']}  "
                f"{b['accepted_short']} -> {b['result_short'] or '—'}"
                + (f"（新提交 {b['new_short']}）" if b["new_short"] else ""))
        print(line)
        if b["conflict_files"]:
            print("    冲突文件:", ", ".join(b["conflict_files"]))
    if result["blocked"]:
        print("  受阻分支:", ", ".join(result["blocked"]))
    if result["conflict_files"]:
        print("  冲突文件汇总:", ", ".join(result["conflict_files"]))
    if result["reason"]:
        print("  原因:", result["reason"])
    print()


def head(branch):
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", branch],
        capture_output=True, text=True, check=True).stdout.strip()


# 1. 双成功
before_10, before_21 = head("maint/1.0"), head("maint/2.1")
show("情形 1：双成功（maint/1.0 + maint/2.1）",
     bp.backport(fix, "maint/1.0", "maint/2.1"))
assert head("maint/1.0") != before_10 and head("maint/2.1") != before_21
print("核对：两条分支头均已推进到回补提交\n")

# 2. 空改动（maint/2.0 已含修复；maint/1.0 刚回补过，再补一次也为空）
noop_head = head("maint/2.0")
show("情形 2：文件树未变，沿用原 SHA（maint/1.0 + maint/2.0）",
     bp.backport(fix, "maint/1.0", "maint/2.0"))
assert head("maint/2.0") == noop_head
print("核对：maint/2.0 分支头保持原 SHA\n")

# 3. 单侧冲突
before_10, before_11 = head("maint/1.0"), head("maint/1.1")
show("情形 3：单侧冲突（maint/1.0 + maint/1.1）",
     bp.backport(fix, "maint/1.0", "maint/1.1"))
assert head("maint/1.0") == before_10 and head("maint/1.1") == before_11
print("核对：冲突后两条分支头都未推进\n")

# 4. 准备期间分支头变化
target = head("maint/2.1")
fired = threading.Event()


def seam(branch, accepted):
    if branch == "maint/1.0" and not fired.is_set():
        subprocess.run(
            ["git", "-C", repo, "update-ref",
             "refs/heads/maint/1.0", target, accepted],
            check=True)
        fired.set()


bp2 = BackportEngine(repo, bp_root, tick_seam=seam)
before_20 = head("maint/2.0")
show("情形 4：准备期间分支头变化（maint/1.0 + maint/2.0）",
     bp2.backport(fix, "maint/1.0", "maint/2.0"))
assert fired.is_set()
assert head("maint/2.0") == before_20
print("核对：分支头变化被识别，另一条分支未推进\n")

# 5. 隔离性
wt = subprocess.run(["git", "-C", repo, "worktree", "list"],
                    capture_output=True, text=True, check=True).stdout
assert "bp-worktrees" not in wt, wt
print("隔离核对：临时回补 worktree 已全部清理，主工作区未被切换/污染")
PYEOF
}

run_py
echo "演示完成（临时副本 $WORK 将在退出时自动删除）"
