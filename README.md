# Git 构建回归定位页

一个用 Flask 实现的 Git 二分定位（bisect）Web 工具：维护者选定一个已知通过
（good）和一个已知失败（bad）的提交作为边界，工具在 `(good, bad]` 的**线性
历史**上自动定位**首个失败的提交**。假定失败一旦出现就会延续（单调假设）。

页面还提供**修复回补（backport）入口**：把一个只有一个父提交的修复，同时
移植到两条未被任何 worktree 检出的本地维护分支。

## 工作方式

- 有待测提交且有空位时就启动检查，**最多同时检查 2 个提交**（`MAX_CONCURRENT`
  可调）；
- 每个检查在独立的 `git worktree` 中执行**同一个固定脚本**（`CHECK_SCRIPT`），
  互不干扰，也不需要切换当前工作区；
- 脚本退出码约定：
  | 退出码 | 含义 |
  | ------ | ---- |
  | 0      | 该提交通过 |
  | 1      | 该提交失败 |
  | 125    | 该提交不可测（跳过） |
  | 其他   | 本轮立即中止，页面展示原因（提交、退出码、脚本输出末尾） |
- 搜索结果使范围 `(已知通过, 当前最早失败]` 缩小后，**仍在跑但已落在范围外的
  检查会被终止**（先 SIGTERM，超时未退出再 SIGKILL），其退出结果被**丢弃**；
  **进程真正退出后才释放并发名额**；
- 全部可测提交测完后：
  - 能唯一确定时，页面展示首个失败提交的 SHA；
  - 若范围内存在不可测提交导致无法唯一确定，页面列出**所有可能的 SHA**
    （当前最早失败提交 + 缺口内的不可测提交）。

## 修复回补（backport）

页面卡片⑥把一个**单父修复**（非合并提交）相对其父提交的改动，同时移植到
两条**未被任何 worktree 检出**的本地维护分支。语义与保证：

- **受理快照**：请求受理时记录两条分支各自的分支头（`accepted_head`）；
- **只移植修复本身**：补丁取自 `git diff --binary <修复父提交> <修复>`，
  在各自独立的临时 worktree 中 `git apply --3way --index`，不夹带其他历史；
- **空改动沿用原 SHA**：应用后文件树与分支头文件树相同的分支不产生新提交，
  结果 SHA 即原分支头，并再次核对实际分支头；
- **全有或全无**：任一分支冲突、准备期间分支头变化或无法加锁，本次两条
  分支都不推进。分支写入用单条 `git update-ref --stdin` 原子事务，每条都带
  旧值 CAS（`update refs/heads/<b> <新SHA> <受理时SHA>`），任一失配整体回滚；
- **结果展示**：成功显示两条分支的结果 SHA；失败指出受阻分支，冲突时列出
  冲突文件；
- **隔离**：回补 worktree 位于独立的 `BACKPORT_ROOT`（与定位 `WORKTREE_ROOT`
  分离），用完即 `git worktree remove`；不切换、不污染当前工作区，也不触碰
  正在运行的定位 worktree；
- **锁**：进程间对 `BACKPORT_ROOT/backport.lock` 做非阻塞 `flock`，拿不到
  立即返回 `lock_failed`（HTTP 409）；进程内用线程锁串行化请求。

回补提交复用原修复的作者与提交说明，并追加 `Backport-of: <修复SHA>` 尾注。

### 回补 API

| 方法/路径 | 说明 |
| --------- | ---- |
| `GET /api/branches` | 本地分支、分支头、是否正被 worktree 检出 |
| `POST /api/backport` | 入参 `fix`、`branch_a`、`branch_b`，同步返回结构化结果 |
| `GET /api/backport/status` | 最近一次回补结果 |

结果 `status`：`success` / `conflict` / `head_changed` / `lock_failed` /
`invalid` / `failed`；单分支状态：`applied` / `no_change` / `conflict` /
`head_changed` / `blocked`。

### 本地一键演示

```bash
scripts/make_sample_repo.sh ./sample-repo   # 已存在可跳过
scripts/demo_backport.sh                    # 在样例仓库的临时副本上演示
```

依次演示双成功（显示两条结果 SHA）、空改动沿用原 SHA、单侧冲突（列出冲突
文件、两分支均不推进）、准备期间分支头变化（两分支均不推进），并核对隔离性。
演示全程只操作临时副本，不修改样例仓库本身。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

首次启动会在 `/data/sample-repo`（命名卷 `bisect-data`）生成一个带线性历史的
样例仓库：main 上 10 个提交，第 4 个提交（`Refactor factorial loop`）引入了
`factorial` 差一错误，是首个失败提交；第 6 个提交把 `calc.py` 改了名，属于
不可测提交（固定脚本对其退出 125）；第 10 个提交 `Fix factorial off-by-one`
是只有一个父提交的修复，作为回补素材。另有四条未检出的本地维护分支：

| 分支 | 基点 | 回补表现 |
| ---- | ---- | -------- |
| `maint/1.0` | 提交 5（含 bug） | 干净应用，产生新提交 |
| `maint/2.1` | 提交 7（含 bug） | 干净应用，产生新提交 |
| `maint/2.0` | 修复提交本身 | 文件树已含修复，空改动、沿用原 SHA |
| `maint/1.1` | 提交 5 + 维护线自己的循环体改动 | 与修复上下文冲突 |

在页面上选择 good = `Improve division error message`（第 3 个提交）、
bad = `Bump version`（修复的父提交），点击“开始定位”，几秒内即可看到首个
失败提交的完整 SHA。在卡片⑥选择修复提交与两条维护分支即可演示回补。

## 本地开发

```bash
pip install -r requirements-dev.txt
scripts/make_sample_repo.sh ./sample-repo   # 生成样例仓库
python app.py                               # http://localhost:8000
```

环境变量：

| 变量 | 默认值 | 说明 |
| ---- | ------ | ---- |
| `REPO_PATH` | `./sample-repo`（容器内 `/data/sample-repo`） | 目标 Git 仓库 |
| `CHECK_SCRIPT` | `./scripts/sample_check.sh` | 固定检查脚本 |
| `WORKTREE_ROOT` | `./worktrees`（容器内 `/data/worktrees`） | 定位 worktree 临时目录（专用，启动时清空） |
| `BACKPORT_ROOT` | `./backport-worktrees`（容器内 `/data/backport-worktrees`） | 回补临时 worktree 与锁文件目录（与定位目录分离） |
| `MAX_CONCURRENT` | `2` | 并发检查上限 |
| `PORT` | `8000` | 监听端口 |

## 运行自测

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -v
```

定位引擎覆盖：唯一定位、不可测导致的多候选、非法退出码中止、范围缩小后的
终止与结果丢弃、名额在进程退出后才释放、SIGKILL 升级、重置复用、边界校验、
Flask API。

回补引擎覆盖：双成功与分支头核对、空改动沿用原 SHA、单侧冲突两分支不推进、
准备期间/写入阶段分支头变化的原子回滚、加锁失败与请求串行化、入参校验
（合并提交/根提交/分支不存在/相同分支/分支被检出）、工作区与 worktree 隔离、
Flask API。

## 项目结构

```
app.py                      Flask 应用与 API（定位 + 回补）
bisect_engine.py            二分调度引擎（并发、终止、收尾逻辑）
backport_engine.py          修复回补引擎（锁、临时 worktree、原子 ref 事务）
templates/index.html        定位页与回补入口（轮询 /api/status）
scripts/make_sample_repo.sh 生成确定性线性历史与维护分支的样例仓库
scripts/sample_check.sh     样例仓库对应的固定检查脚本
scripts/demo_backport.sh    回补四种情形的本地一键演示
scripts/entrypoint.sh       容器入口（首启生成样例仓库）
tests/test_bisect_engine.py 定位引擎自测
tests/test_backport_engine.py 回补引擎自测
```

## 说明与限制

- 仅支持线性历史（边界之间存在合并提交会被拒绝）；
- 单会话：同一时间只跑一轮定位，重置后可开始下一轮；状态保存在内存中，
  进程重启即清空；
- 单调假设下，范围外检查的退出结果不影响结论，因此丢弃是安全的；
- 固定脚本应对“构建不起来”的提交退出 125，而不是 1，否则会污染结论；
- 回补要求修复提交只有一个父提交、两条目标分支互不相同且均未被任何
  worktree 检出；回补结果保存在内存中，进程重启即清空；
- 回补同步执行（补丁应用通常很快）；并发请求由进程锁串行化，拿锁失败
  返回 409 而不是排队等待。
