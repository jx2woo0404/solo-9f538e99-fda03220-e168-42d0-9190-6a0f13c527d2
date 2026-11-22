#!/usr/bin/env bash
# 生成一个带线性历史的本地样例仓库（提交时间/作者固定，SHA 可复现）。
# 用法: make_sample_repo.sh <目标路径>
#
# main 历史共 10 个提交（旧 -> 新）：
#   1 Add calculator and tests        通过
#   2 Add power function              通过
#   3 Improve division error message  通过
#   4 Refactor factorial loop         失败 ← 首个失败提交（off-by-one）
#   5 Add README                      失败
#   6 Rename module (WIP)             不可测（calc.py 被改名，脚本应退出 125）
#   7 Restore module name             失败
#   8 Add CLI interface               失败
#   9 Bump version                    失败
#  10 Fix factorial off-by-one        通过 ← 只有一个父提交的修复（回补素材）
#
# 另有四条未检出的本地维护分支（用于回补演示）：
#   maint/1.0  从提交 5 拉出，含 factorial bug、不含修复 → 回补可干净应用
#   maint/1.1  从提交 5 拉出，并在同一循环上做过维护线改动 → 回补单侧冲突
#   maint/2.0  指向修复提交本身（文件树已含修复）→ 回补后文件树不变，沿用原 SHA
#   maint/2.1  从提交 7 拉出（同样含 bug）→ 回补可干净应用，与 maint/1.0 组双成功
set -euo pipefail

REPO="${1:?用法: make_sample_repo.sh <目标路径>}"
mkdir -p "$REPO"
cd "$REPO"

if [ -d .git ]; then
  echo "仓库已存在: $REPO" >&2
  exit 1
fi

git init -q -b main
export GIT_AUTHOR_NAME="Demo Author" GIT_AUTHOR_EMAIL="demo@example.com"
export GIT_COMMITTER_NAME="Demo Author" GIT_COMMITTER_EMAIL="demo@example.com"
BASE=1704067200  # 2024-01-01T00:00:00Z
STEP=0

commit() {
  STEP=$((STEP + 1))
  export GIT_AUTHOR_DATE="@$((BASE + STEP * 60)) +0000"
  export GIT_COMMITTER_DATE="@$((BASE + STEP * 60)) +0000"
  git add -A
  git commit -q -m "$1"
}

# --- 提交 1: 计算器 + 测试 ---------------------------------------------
cat > calc.py <<'EOF'
"""Tiny calculator module."""


def add(a, b):
    return a + b


def sub(a, b):
    return a - b


def mul(a, b):
    return a * b


def div(a, b):
    if b == 0:
        raise ValueError("division by zero")
    return a / b


def factorial(n):
    if n < 0:
        raise ValueError("negative input")
    result = 1
    for i in range(1, n + 1):
        result *= i
    return result
EOF

cat > test_calc.py <<'EOF'
"""固定的验收测试：全部通过退出 0，否则退出 1。"""
import sys

import calc

failures = []


def check(name, got, want):
    if got != want:
        failures.append(f"{name}: got {got!r}, want {want!r}")


check("add", calc.add(2, 3), 5)
check("sub", calc.sub(10, 4), 6)
check("mul", calc.mul(3, 4), 12)
check("div", calc.div(10, 4), 2.5)
check("factorial(1)", calc.factorial(1), 1)
check("factorial(3)", calc.factorial(3), 6)
check("factorial(5)", calc.factorial(5), 120)

if failures:
    print("FAILURES:")
    for f in failures:
        print(" -", f)
    sys.exit(1)
print("ok")
sys.exit(0)
EOF
commit "Add calculator and tests"

# --- 提交 2: power 函数 -------------------------------------------------
cat >> calc.py <<'EOF'


def power(a, b):
    return a ** b
EOF
python3 - <<'EOF'
import re
src = open("test_calc.py").read()
src = src.replace('check("factorial(5)", calc.factorial(5), 120)',
                  'check("factorial(5)", calc.factorial(5), 120)\ncheck("power", calc.power(2, 10), 1024)')
open("test_calc.py", "w").write(src)
EOF
commit "Add power function"

# --- 提交 3: 改错误信息（仍然通过） -------------------------------------
sed -i 's/division by zero/cannot divide by zero/' calc.py
commit "Improve division error message"

# --- 提交 4: 引入 bug（factorial 差一） ---------------------------------
sed -i 's/range(1, n + 1)/range(1, n)/' calc.py
commit "Refactor factorial loop"

# --- 提交 5: 加 README --------------------------------------------------
cat > README.md <<'EOF'
# calc

A tiny calculator module used to demo the bisect tool.
EOF
commit "Add README"

# --- 提交 6: 改名（该提交不可测） ---------------------------------------
git mv calc.py calculator.py
commit "Rename module (WIP)"

# --- 提交 7: 改回来 -----------------------------------------------------
git mv calculator.py calc.py
commit "Restore module name"

# --- 提交 8: CLI --------------------------------------------------------
cat >> calc.py <<'EOF'


if __name__ == "__main__":
    import sys

    print(factorial(int(sys.argv[1])) if len(sys.argv) > 1 else "usage: calc.py N")
EOF
commit "Add CLI interface"

# --- 提交 9: 版本号 -----------------------------------------------------
cat > version.txt <<'EOF'
1.1
EOF
commit "Bump version"

# 记录关键提交，供下面拉维护分支使用
C5=$(git rev-parse HEAD~4)   # Add README（含 factorial bug）
C7=$(git rev-parse HEAD~2)   # Restore module name（仍含 factorial bug）
FIX_PARENT=$(git rev-parse HEAD)

# --- 提交 10: 修复 factorial 差一（单父修复，回补素材） -----------------
sed -i 's/range(1, n)/range(1, n + 1)/' calc.py
commit "Fix factorial off-by-one"
FIX=$(git rev-parse HEAD)

# --- 维护分支（均保持未检出状态，最后回到 main） ------------------------
# maint/1.0：从提交 5 拉出，含 bug，干净适用
git branch maint/1.0 "$C5"

# maint/2.1：从提交 7 拉出，同样含 bug、干净适用（与 maint/1.0 组成双成功演示）
git branch maint/2.1 "$C7"

# maint/2.0：直接指向修复提交，文件树已含修复 -> 回补为空改动，沿用原 SHA
git branch maint/2.0 "$FIX"

# maint/1.1：从提交 5 拉出，并在同一循环上做维护线自己的改动 -> 与修复冲突
git checkout -q -b maint/1.1 "$C5"
# 维护线保留 bug（range(1, n)），只把循环体改成自己的写法，使修复补丁
# 的上下文不再一致 -> 回补在该分支上冲突
python3 - <<'PY'
src = open("calc.py").read()
old = "    result = 1\n    for i in range(1, n):\n        result *= i\n    return result\n"
new = ("    result = 1\n    # maintenance line: keep an explicit accumulator\n"
       "    for i in range(1, n):\n        result = result * i\n    return result\n")
assert old in src, "maint/1.1 基线内容与预期不符"
open("calc.py", "w").write(src.replace(old, new))
PY
git add -A
STEP=$((STEP + 1))
export GIT_AUTHOR_DATE="@$((BASE + STEP * 60)) +0000"
export GIT_COMMITTER_DATE="@$((BASE + STEP * 60)) +0000"
git commit -q -m "maint: rewrite factorial accumulator"
git checkout -q main

echo "样例仓库已生成: $REPO"
git log --oneline --reverse
echo "--- 本地维护分支（均未检出）---"
git branch -vv
echo "--- 回补素材：修复提交 $FIX（父提交 $FIX_PARENT）---"
