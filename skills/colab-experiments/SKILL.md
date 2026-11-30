---
name: colab-experiments
description: 通过 scripts/colab_rep.py 在 Google Colab 上运行本仓库的离线实验、回测与训练，统一管理代码同步、rclone 数据拉取、产物归档与单实例复用。用于“在 Colab 上跑实验”“提交到 Colab 算”“复用 Colab 实例”“查 Colab 余额和在线会话”；只做离线算力调度，不连 OpenD，不拉实盘行情，不接 custody，不上传密钥。
---

# Colab 离线实验调度

本 skill 负责把本仓库（含 Git worktree）的离线计算调度到 Google Colab，入口统一为 [scripts/colab_rep.py](../../scripts/colab_rep.py)。实验逻辑归各研究 skill（如 [trader-replication](../trader-replication/SKILL.md)）；实盘与交易接口仍归 `custody`。

## 单实例复用原则

多开实例会重复扣算力单元（CU）且重复准备数据，默认严格遵守单实例复用。

1. **先查状态再动手**：启动前先跑 `python3 scripts/colab_rep.py status`，确认余额、当前 `Usage rate` 与在线会话。
2. **默认自动复用（代码已强制拦截）**：`scripts/colab_rep.py` 的 `select_session_action` 会先读 `colab sessions`：
   - 已有同硬件规格的在线会话时，即使 `-s` 名称不同，也会直接复用该实例，不再新开。
   - 已有不同规格或孤立（`?`）在线会话时，默认直接报错拒绝再开第二台，提示先复用或 `stop` 旧实例；确需并行双机时才显式传 `--allow-extra`。
   - 请求的 `-s` 与在线同名会话硬件不匹配时，直接报错退出。
3. **同一波次只 `up` 一次，连续 `run` 不带 `--stop`**：保留 `/content/opend-us-options/data` 与面板缓存，增量 `rsync` 只需 1 到 3 秒；整波全部跑完后统一 `stop`。
4. **切换 CPU 与 GPU 先停再开**：不要同时挂着 CPU 实例和 GPU 实例；用 `stop` 释放旧实例并确认 `Usage rate: 0.00/hr` 后再换规格。
5. **收尾必停机**：单次独立任务在 `run` 上加 `--stop`；连续波次结束后执行 `python3 scripts/colab_rep.py stop` 并核对 `Usage rate: 0.00/hr`。

## 已实测规格与选型

| 规格 | 参数 | 资源 | 实测费率 | 适用场景 |
|---|---|---|---|---|
| High-RAM CPU（默认） | `--gpu none` | 8 核 / 50 GB RAM / 242 GB 盘 | `0.26 CU/hr` | 回测、复刻回放、CMA-ES、门禁检查、多进程扫描 |
| Tesla T4 GPU | `--gpu T4` | T4 15 GB 显存 / 2 核 / 12 GB RAM | `1.24 CU/hr` | PyTorch / CUDA 模型训练与推理 |
| 自动选 GPU | `--gpu auto` | 先探 L4（45 秒超时）再回退 T4 | 视命中型号 | 希望优先 L4 但允许自动降级到 T4 |

- 当前账号实测 High-RAM CPU 与标准 T4 可秒级分配；L4 / A100 / H100 / `--high-mem-gpu` 在资源紧张时会返回 503，不要无限重试，改用 `--alloc-timeout` 有限超时后切回可用规格。
- 纯 CPU 多进程任务加 `--single-blas`，避免 OpenBLAS / OMP 线程互相争抢。

## 标准操作流程

### 1. 检查余额与在线实例

```bash
python3 scripts/colab_rep.py status
```

### 2. 连续多轮实验（推荐：单实例复用）

```bash
# 仅在无匹配在线实例时开机，同步代码并从 rclone 拉取冻结数据集
python3 scripts/colab_rep.py up --repo .claude/worktrees/rep-v10

# 后续多轮直接复用同一实例（自动增量同步代码，不重拉数据）
python3 scripts/colab_rep.py run --repo .claude/worktrees/rep-v10 --single-blas \
  --pull studies/trader_replication/reports/ \
  --push-gdrive studies/trader_replication/reports --gdrive-label r2-run1 \
  -- python3 -m unittest discover -s custody/tests

# 本波全部结束且产物已拉回或归档后释放实例
python3 scripts/colab_rep.py stop
```

- 仅修改代码且实例已就绪，不想重跑数据检查时，`run` 默认已自动增量 `sync` 且不重拉数据；如连代码也未改动可加 `--no-sync`。
- 明确只需要跑单个脚本且跑完即走时，给 `run` 加 `--stop`。

### 3. 使用 GPU（T4）

先确认没有其他规格实例挂着（有则先 `stop`），再切 T4：

```bash
python3 scripts/colab_rep.py run --gpu T4 --repo .claude/worktrees/rep-v10 \
  -- python3 -c "import torch; print(torch.cuda.is_available(), torch.cuda.get_device_name(0))"
```

### 4. 拉回产物与归档

- 轻量结果（JSON / CSV / Markdown 报告）用 `--pull <仓库相对路径>` 拉回本机工作区（目录加末尾 `/`）；也可事后补跑 `python3 scripts/colab_rep.py pull --repo <路径> <相对路径>`。
- 较大日志或整轮快照用 `--push-gdrive <远端路径> --gdrive-label <批次名>` 直接从 Colab 归档到 `gdrive:colab-autoresearch/<批次名>`，不占 4 GB VPS 磁盘。

## 数据、Git 与安全边界

- **数据集来源**：默认 `--data-source rclone`，从 `gdrive:colab-trader-data/` 拉取单包 `.tar` 并做 `sha256sum -c` 校验后解压到 `/content/opend-us-options/data/`（需要 `trader-data-v2` 时加 `--with-v2`）。备用 `--data-source release` 从 GitHub Release 拉取。
- **Worktree 兼容**：`sync_code` 会排除本地 `.git/` 并按本地 `git ls-files -z` 在远端建单提交浅仓库，确保 worktree 同步后 `invariants.py` 与 `lint_trader_base.py` 的 git 检查结果与本地一致。
- **封印期保护**：`run` 默认注入 `TRADER_SEALED_HOLDOUT=1`，防止实验代码误触 2026 封印期；只有在正式终验获批时才显式传 `--no-sealed-holdout`。
- **绝不上传密钥**：`RSYNC_EXCLUDES` 已排除 `.env`、`.env.local`、`.env.*.local`、`.env.prod*`、`*.key`、`*.pem`、`/.venv/`、`/data/`、`/.claude/worktrees/`；同时不得通过命令行参数或环境变量把 OpenD 交易密码、WxPusher SPT 传到 Colab。
- **拉回路径白名单**：`validate_pull_path` 拒绝绝对路径、`..` 越界以及 `.git`、`.env*`、`.venv`、`.claude` 目录，只允许拉回工作区内的研究产物。

## 常见异常排查

- **提示 `Refusing to open a second Colab VM`**：说明已有其他规格或孤立实例在线。先跑 `python3 scripts/colab_rep.py status` 确认归属；确认无人使用后再 `stop`，不要随手加 `--allow-extra`。
- **SSH 连接超时或会话已过期**：跑 `colab sessions` 会自动清理失效本地记录；如仍不通，先 `python3 scripts/colab_rep.py stop -s <名称>` 再重新 `up`。
- **OAuth 登录失效**：本机凭据存于 `~/.local/share/python_keyring/keyring_pass.cfg`（`chmod 600`，由 `keyrings.alt` 持久化）。失效时由用户在本机重新执行 `colab auth login`。
- **远端报 `rclone` 缺失**：`scripts/colab_rep.py` 会在远端自动安装 `rclone` 并以 `0600` 权限同步本机 `~/.config/rclone/rclone.conf`；若失败先检查本机 `rclone lsd gdrive:` 是否正常。
