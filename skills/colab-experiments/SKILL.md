---
name: colab-experiments
description: 通过 scripts/colab_rep.py 在 Google Colab 上运行本仓库的离线实验、回测与训练，统一管理代码同步、rclone 数据拉取、产物归档与多实例并行会话。用于“在 Colab 上跑实验”“提交到 Colab 算”“并行开 Colab 实例”“查 Colab 余额和在线会话”；只做离线算力调度，不连 OpenD，不拉实盘行情，不接 custody，不上传密钥。
---

# Colab 离线实验调度

本 skill 负责把本仓库（含 Git worktree）的离线重计算、重渲染与临时实验任务调度到 Google Colab，入口统一为 [scripts/colab_rep.py](../../scripts/colab_rep.py)。日常改代码、轻单测及连 OpenD / 涉及密钥的流程留在本机；实验逻辑归各研究 skill（如 [trader-replication](../trader-replication/SKILL.md)）；实盘与交易接口仍归 `custody`。

## 多实例并行与命名隔离

默认允许同时开启多个独立的 Colab 实例（不同任务、不同交易员或 CPU/GPU 可自由并行），不再拦截多开。

1. **按任务独立命名 `-s <名称>`**：并行跑多个任务或不同 worktree 时，各自指定不同的 `-s` 会话名（如 `-s v2-martin`、`-s v2-minervini`、`-s v2-gpu`），互不覆盖 `/content/opend-us-options`。
2. **同名自动复用，异名独立新建**：`scripts/colab_rep.py` 的 `select_session_action` 只在遇到**完全同名**且硬件匹配的在线会话时复用该实例；传入新 `-s` 名称时直接新开独立 VM，不再抢占其他任务的会话，也不再要求 `--allow-extra`。同名但硬件不匹配时仍会报错提示更换 `-s` 名称或先停旧会话。
3. **同一波次连续跑可不带 `--stop`**：保留 `/content/opend-us-options/data` 与面板缓存，增量 `rsync` 只需 1 到 3 秒；整波结束后只停掉自己这一批 `-s` 会话，不误停其他并行任务。
4. **收尾清理自己会话**：单次独立任务在 `run` 上加 `--stop`；连续波次结束后执行 `python3 scripts/colab_rep.py stop -s <名称>` 释放自己的实例。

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

### 2. 连续多轮实验与并行多机

```bash
# 按独立会话名开机（并行多任务直接换不同 -s 名称即可）
python3 scripts/colab_rep.py up -s v2-cpu --repo .claude/worktrees/rep-v2-base

# 同名会话后续多轮自动复用（增量同步代码，不重拉数据）
python3 scripts/colab_rep.py run -s v2-cpu --repo .claude/worktrees/rep-v2-base --single-blas \
  --pull studies/trader_replication/reports/ \
  --push-gdrive studies/trader_replication/reports --gdrive-label r2-run1 \
  -- python3 -m unittest discover -s custody/tests

# 本波全部结束且产物已拉回或归档后，按名称释放自己的实例
python3 scripts/colab_rep.py stop -s v2-cpu
```

- 仅修改代码且实例已就绪，不想重跑数据检查时，`run` 默认已自动增量 `sync` 且不重拉数据；如连代码也未改动可加 `--no-sync`。
- 明确只需要跑单个脚本且跑完即走时，给 `run` 加 `--stop`。

### 3. 使用 GPU（T4）

直接指定新的 `-s` 会话名即可与 CPU 实例并行运行：

```bash
python3 scripts/colab_rep.py run -s v2-gpu --gpu T4 --repo .claude/worktrees/rep-v2-base \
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

- **提示同名会话硬件不匹配**：换一个新的 `-s <名称>` 即可直接开新机，或先 `python3 scripts/colab_rep.py stop -s <旧名称>`。
- **SSH 连接超时或会话已过期**：跑 `colab sessions` 会自动清理失效本地记录；如仍不通，先 `python3 scripts/colab_rep.py stop -s <名称>` 再重新 `up`。
- **OAuth 登录失效**：本机凭据存于 `~/.local/share/python_keyring/keyring_pass.cfg`（`chmod 600`，由 `keyrings.alt` 持久化）。失效时由用户在本机重新执行 `colab auth login`。
- **远端报 `rclone` 缺失**：`scripts/colab_rep.py` 会在远端自动安装 `rclone` 并以 `0600` 权限同步本机 `~/.config/rclone/rclone.conf`；若失败先检查本机 `rclone lsd gdrive:` 是否正常。
