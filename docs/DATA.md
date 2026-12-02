# 数据规范（DATA）

实现：`custody/dataset.py`（读取与校验）、`custody/freeze.py`（每日冻结）。总则见 [custody 数据](../custody/AGENTS.md#数据) 与根规范的 [数据](../AGENTS.md#数据)。

## 1. Release 是什么

- 数据只通过 GitHub 仓库 `QSothoth/s-alpha` 的 **Release** 发布：一个 git tag + 一个或多个 zip 附件（附 SHA256）。Custody 当前 canonical 为 umbrella tag `custody-pack-20261025`（多附件、角色分册，训练与验证不混装）。
- Release **不可变**：发布后不改文件、不换附件。数据有任何变化都发新 tag。
- 代码不走 Release；代码只在 git 分支里。
- 解压后的 Release 目录就是一个**数据集**，评测直接读取它。

## 2. 数据集布局

```text
<dataset>/
  manifest.json          数据集名、角色、窗口、跳过记录等元数据
  cases.json             {"cases": [ 每个期权合约一条 ]}
  CHECKSUMS.sha256       每个数据文件一行 "<sha256>  <相对路径>"
  underlying/<SYMBOL>.csv   正股 1m K 线（可包含多个交易日）
  option/<CONTRACT>.csv     期权 1m K 线
```

CSV 列：`code,close_time,interval,open,high,low,close,volume`。`close_time` 是带美东时区偏移的 ISO-8601 K 线**收盘**时间（第一根常规时段 K 线是 `09:31:00-04:00`）。
Release 里可能同时有 parquet 副本；本项目只读 CSV。

`cases.json` 每条 case 的字段：

| 字段 | 必需 | 说明 |
|---|---|---|
| `symbol` | 是 | 例如 `US.SPY` |
| `contract` | 是 | Futu 期权代码，例如 `US.SPY260914C600000` |
| `trade_date` | 是 | 交易日，必须等于合约到期日 |
| `right` / `direction` | 否 | 如有，必须与合约代码一致（CALL = LONG，PUT = SHORT） |
| `prev_close` | V5 起必需 | 正股上一交易日收盘价，用于评测形态标签，禁止传给策略；freeze 未取到时写 null |
| `session_close` | V5 起必需 | 当日收盘时间（提前收盘日为 13:00） |
| `selection` | V5 起必需 | 合约选择方式；V5 起必须是 `both_sides_atm_at_open` |

### CALL 和 PUT 必须一起验证（统一要求）

训练集和验证集都适用：

- 每个 (标的, 交易日) 同时包含**同一行权价**的 CALL 和 PUT 两张 0DTE 合约（行权价取开盘第一根 1m 开盘价最近的挂牌行权价），各算一个 case；
- 方向不得由当天结果挑选。两边都评测，当天无论涨跌，方向对和方向错的合约各占一半，结果与上游选方向的能力无关；这时「方向对错各半」的加权与简单平均完全一致；
- 两边不全的数据集只能做诊断，评测报告会标出「两边不全」，结论最高 PROVISIONAL；
- 发布前必须通过 `python3 -m custody check --dataset <目录>`：哈希全部一致、每个 case 行情完整、两边齐全，否则退出码非 0。

### 训练集必须排除验证集（硬隔离）

验证集是留出集，绝不参与拟合；训练集绝不能包含任何验证交易日或验证的 `(标的, 交易日)` 会话：

- 训练集 manifest 角色为 `train/custody`，验证集为 `validation/custody`，两者不可相同；
- `set(训练 trade_date) ∩ set(验证 trade_date) == ∅`；
- `set(训练 (symbol, trade_date)) ∩ set(验证 (symbol, trade_date)) == ∅`。

发布训练集前，除单数据集检查外还必须运行隔离检查（任一角色不对、或任何日期/会话重叠都会使退出码非 0，从而阻止发布）：

```bash
python3 -m custody check --dataset <训练目录> --validation <验证目录>
```

单侧 `custody check` 只保证一个目录自身合法；`--validation` 才会把「训练不得混入留出验证日」变成发布前的自动门槛。脚本可用 `custody.dataset.isolation_report` 复用同一判定。

读取时的强制检查（元数据和哈希在打开目录时检查，行情在加载 case 时检查；失败直接报错）：

1. 每个数据文件都有 SHA256：`CHECKSUMS.sha256`，或（验证集 Release 的布局）`manifest.json` 里 `series` 条目逐文件的 `sha256`；全部一致，且案例读取的文件必须在其中；
2. 每个 case 都是真 0DTE，合约属于该标的，存储的方向与合约一致；
3. 没有重复的 (合约, 交易日)；
4. 正股 K 线覆盖开盘到收盘的每一分钟；
5. 合约在交易时段内至少有一根成交量和收盘价均大于 0 的 K 线。

`check` 校验上述项目及同一行权价的两边是否存在；它不能仅凭数据文件证明行情来源真实或行权价确为挂牌最近值。合约选择必须使用 freeze 流程，不能把检查通过当成对任意外部数据的背书。

## 3. 可用数据集

**当前 canonical**：umbrella Release [`custody-pack-20261025`](https://github.com/QSothoth/s-alpha/releases/tag/custody-pack-20261025)（2026-10-25）。一个 tag、多份角色分册 zip；**训练与验证不在同一 zip**。旧离散 custody tag **保留不删**，仅 superseded。

| 附件（pack 内） | 解压目录 / 数据集名 | 角色 | 用途 |
|---|---|---|---|
| `train-custody-0dte-v6-work.zip` | `custody-0dte-v6-work` | `train/custody` | **当前唯一训练**（496 case / 40 日，至 2026-10-22） |
| `validation-custody-eval-2026-09-18-v2.zip` | `custody-eval-2026-09-18-v2` | `validation/custody` | **正式留出验证**，只评测绝不调参 |
| `validation-custody-eval-holdout-20261023.zip` | `custody-eval-holdout-20261023` | `validation/custody` | Reserved Friday holdout（10-02 / 10-09 / 10-23）；不取代 09-18 |
| `stress-custody-stress-v1.zip` | `custody-stress-v1` | `diagnostic/stress` | 压力诊断；禁止调参、不作正式门槛 |
| `slices-custody-eval-crwd-20261023.zip` | `custody-eval-crwd-20261023` | `validation/custody` | CRWD 切片；不取代 09-18、不进训练 |

只使用此处登记的数据集。发布前：`python3 -m custody check --dataset <train> --validation <09-18|holdout|crwd>` 须通过（无重叠交易日或会话）。本 pack 发布前已全部通过。

### Pack 附件哈希（`PACK_CHECKSUMS.sha256`）

| 文件 | SHA256 | 字节 |
|---|---|---|
| `train-custody-0dte-v6-work.zip` | `072cdc470530a3d494d0f728ad8e7e256ead75717f7f8ab073e2bedd535462f9` | 3,663,466 |
| `validation-custody-eval-2026-09-18-v2.zip` | `8bf9eb37d7372dce30c4ca37188e11c45a5fddb744ef0c5de120a61f3d139253` | 210,014 |
| `validation-custody-eval-holdout-20261023.zip` | `1e8a49d7a70442e10e9788fb3bafa95e3febab12b2360350cfa761edb824f0db` | 574,630 |
| `stress-custody-stress-v1.zip` | `1b59427186381b380fa1f690babaa306a879da77a956c3d264aa13e07616a525` | 26,421 |
| `slices-custody-eval-crwd-20261023.zip` | `51718299cab57e0046a710ed31c43f6d61eceeec6d3c0a280652d1290d58af9f` | 13,695 |
| `README_CN.md` | `3856673389b19121de6a3eb3a72d85d8452980e2b98a8770f520e8ab81154417` | 3,020 |
| `PACK_MANIFEST.json` | `7a0653eed3219adf88f832204dc3144a01cadb1bafb911eb0c94f484a7d7bf5c` | 3,108 |

（09-18-v2 / stress-v1 / CRWD 三份 zip 字节级复用历史离散 Release，SHA256 与旧登记一致。）

### 训练 custody-0dte-v6-work（pack 内）

- 40 个交易日（2026-08-18 → 2026-10-22），496 个 case，248 组 CALL/PUT 双边；15 标的
- 来源：本地冻结真值（审计 2026-10-23），**不是** 旧离散 `custody-0dte-v6.1`（146 case / 至 09-16）
- 不含 2026-09-18，也不含 reserved Friday 2026-10-02 / 10-09 / 10-23
- `custody check` 通过；与 pack 内各验证附件隔离通过

### 验证 custody-eval-2026-09-18-v2（pack 内，正式留出）

- zip SHA256 `8bf9eb37d7372dce30c4ca37188e11c45a5fddb744ef0c5de120a61f3d139253`
- 2026-09-18，14 标的双边共 28 case；带事后标签（`ex_post`，不得进入策略）
- 只评测，绝不调参；一个交易日结论最高 PROVISIONAL

### Holdout custody-eval-holdout-20261023（pack 内）

- zip SHA256 `1e8a49d7a70442e10e9788fb3bafa95e3febab12b2360350cfa761edb824f0db`
- 2026-10-02（30）、2026-10-09（30）、2026-10-23（18）共 78 case / 39 双边会话
- 角色 `validation/custody`；**不**取代 09-18 正式留出，**不**进训练

### 诊断 custody-stress-v1（pack 内）

- zip SHA256 `1b59427186381b380fa1f690babaa306a879da77a956c3d264aa13e07616a525`
- 2026-09-18，SNDK + SKHY 共 4 case；禁止调参

### 切片 custody-eval-crwd-20261023（pack 内）

- zip SHA256 `51718299cab57e0046a710ed31c43f6d61eceeec6d3c0a280652d1290d58af9f`
- 2026-10-23，US.CRWD ATM 双边 2 case；不取代 09-18、不进训练
- 原独立 tag 仍保留：[custody-eval-crwd-20261023](https://github.com/QSothoth/s-alpha/releases/tag/custody-eval-crwd-20261023)

### 已被取代的数据集（tag 保留）

- **离散训练** `custody-0dte-v6.1`（146 case / 至 09-16）：由本 pack 的 `custody-0dte-v6-work` 取代为当前训练登记
- **离散验证 / 诊断 / 切片** `custody-eval-2026-09-18-v2`、`custody-stress-v1`、`custody-eval-crwd-20261023`：内容已作为本 pack 附件收录；优先从 umbrella 下载
- `custody-0dte-v5` 与 `custody-eval-2026-09-16-v2`：2026-09-20 起由 V6.1 / 09-18-v2 取代；09-16 已在训练侧
- `custody-0dte-v6` 与 `custody-eval-2026-09-18`：同行情缺标签版本，不再单独登记

### 已停用的数据集

旧 tag `custody-train-0dte`（V4，单边 36 个 case）和 `custody-eval-2026-09-16`（单边 10 个 CALL）的附件在 2026-09-17 被原地替换，与原登记的哈希（`65398673…`、`58f0af99…`）不再一致，已停用；原内容与结论查 Git 历史。今后不得原地替换附件，数据变化一律发新 tag，也不以本地目录代替 Release。

### 下载并校验（umbrella）

```bash
set -euo pipefail
mkdir -p data
gh release download custody-pack-20261025 --repo QSothoth/s-alpha --dir data/custody-pack-20261025
cd data/custody-pack-20261025
sha256sum -c PACK_CHECKSUMS.sha256
python3 -m zipfile -e train-custody-0dte-v6-work.zip .
python3 -m zipfile -e validation-custody-eval-2026-09-18-v2.zip .
python3 -m zipfile -e validation-custody-eval-holdout-20261023.zip .
# 可选：stress / CRWD
python3 -m custody check --dataset custody-0dte-v6-work --validation custody-eval-2026-09-18-v2
python3 -m custody check --dataset custody-0dte-v6-work --validation custody-eval-holdout-20261023
```

sha256sum -c
python3 -m zipfile -e data/custody-eval-2026-09-18-v2.zip data
```


## 4. 每日冻结（V5 起的数据来源）

先配置 [OpenD 环境](OPEND_SETUP.md)。OpenD 很快就会丢弃过期周权的历史，期权历史配额也有限，所以**每个交易日收盘 20 分钟后当天就要冻结**：

```bash
python3 -m custody freeze --dataset data/custody-0dte-work
python3 -m custody check --dataset data/custody-0dte-work
```

每个 (标的, 交易日) 的处理：

1. 读取完整的常规时段正股 1m（不完整则跳过并记录原因）；
2. 读取日线得到昨收；
3. 查当日到期的期权链，没有当日到期则跳过并记录；
4. 取离第一根 K 线开盘价最近的行权价，**CALL 和 PUT 两边**都拉 1m，各写一个 case；
5. 追加写入 CSV（按时间去重）、更新 `cases.json` / `manifest.json`、重算 `CHECKSUMS.sha256`，最后重新校验哈希与 case 元数据；完整行情和两边要求仍须运行 `custody check`。

重复运行同一天不会重复添加已有 case，但会重写行情、更新时间并追加跳过记录，不保证字节不变。默认标的见 `custody/freeze.py` 的 `DEFAULT_SYMBOLS`，可用 `--symbols` 覆盖。

工作目录 `data/custody-0dte-work` **不是** Release，可以一直追加；不要指向任何已解压的 Release；命令无法自动识别所有已发布目录。训练和验证使用不同工作目录，角色不能混用。

### 生成验证集

验证集和训练集用同一个命令、同样两边一起冻结，只是角色不同、交易日要晚于策略的开发截止日，并且绝不用来调参：

```bash
set -euo pipefail
python3 -m custody freeze --dataset data/custody-eval-2026-09-17 --date 2026-09-17 --role validation/custody \
  --symbols US.INTC,US.AMD,US.TSLA,US.NVDA,US.MU,US.AVGO,US.AMZN,US.GOOGL,US.META,US.MSFT
python3 -m custody check --dataset data/custody-eval-2026-09-17
```

OpenD 保留过期周权的时间很短，最好当天收盘 20 分钟后就冻结；多天的验证集就对同一个目录每天追加一次。

## 5. 发布新 Release

攒够一批交易日（建议至少 20 个新交易日，才够做样本外判定），并且 `custody check` 通过后：

先停止向工作目录追加数据，选择未使用的新 tag。以下以 V6 为例，目录或附件已存在就停止，避免复制嵌套或更新旧 zip：

```bash
set -euo pipefail
test ! -e data/custody-0dte-v6
test ! -e data/custody-0dte-v6.zip
test ! -e data/custody-0dte-v6.zip.sha256
cp -r data/custody-0dte-work data/custody-0dte-v6
python3 -m custody check --dataset data/custody-0dte-v6      # 必须 "ok": true（含 CALL/PUT 两边齐全）
sha256sum data/custody-0dte-v6/CHECKSUMS.sha256
python3 -m custody.release --dataset data/custody-0dte-v6 --out data/custody-0dte-v6.zip
(cd data && sha256sum custody-0dte-v6.zip > custody-0dte-v6.zip.sha256)
cat data/custody-0dte-v6.zip.sha256
```

安全打包器只接受登记的 CSV 行情及规定的文本元数据，拒绝额外文件、二进制文件和符号链接，在临时副本上重新验证数据并扫描密钥。含 Parquet 副本的目录需另备 CSV 发布目录并更新校验清单，不修改原数据。工具缺失或扫描失败不会生成发布包。首次使用先按 [密钥提交保护](SECRET_PROTECTION.md) 安装检查工具。

核对检查结果、窗口、标的、case 数和上面两个 SHA256，将它们填写到发布说明后再执行发布：

```bash
gh release create custody-0dte-v6 data/custody-0dte-v6.zip data/custody-0dte-v6.zip.sha256 \
  --repo QSothoth/s-alpha --title "Custody 0DTE dataset V6 (both sides)" --notes "<窗口、标的、case 数、两个 SHA256>"
```

发布后只在本文件登记 tag、角色、窗口和两个 SHA256（zip 与 `CHECKSUMS.sha256`）。若正式替换当前训练集，再更新 `custody/AGENTS.md` 的可用数据约束；发布验证集不会自动使它成为训练集。

## 附录：港股近月流量研究数据（非 custody Release）

与上文 0DTE custody 冻结/Release 流程无关。研究已结束（[结论](../studies/archive/README.md)）；原先提交在仓库内的 `studies/hk_near_expiry_flow/dataset/`（`manifest.json` + CSV，约 6MB）已于 2026-10-12 随目录移出仓库，原样保存在本机 `/root/opend-us-options-archive-20261012/`，也可从 Git 提交 `39bb800` 取回。未发布 Release。


## 附录：开盘区间研究数据与 Release

仅用于 [us_opening_range](../studies/archive/README.md) 研究；不更改上文 custody 当前数据集和默认策略。原目录名中的 `validation` 不代表它对后续反复研究仍是未见样本，使用历史见 [审计](../studies/archive/README.md)。

| 本机工作目录 | 身份与内容 | 状态 |
|---|---|---|
| `data/or-alpha-2026-09-25-holdout-work` | OpenD当日期权链、26标的依盘后链与当日开盘价选择ATM双边共52个0DTE合约、正股完整1m与期权成交1m；`validation/custody`（不是09:30链的PIT存档） | 2026-09-25盘后有限采集，0历史请求；106个文件校验通过，未评测。CHECKSUMS.sha256哈希 `e729dd3c11f61328e2cf996bd2eb0592baed733ad35a89c75ce20a5a67fbf1af` |
| `data/or-option-history-pilot-20260918-work` | 已知真实SPY09-18到期CALL/PUT原始分钟及元数据；仅接口质量试验，不是新验证 | 另获最多1条期权历史链额度许可，两腿各405根/1页；成功、不评测。CHECKSUMS.sha256哈希 `4da443f830cbbcd86290bc085cca02bbe55c635f879ce406089191e084d239c7`，边界见 [试验记录](../studies/archive/README.md) |
| `data/or-context-etf-k5-2018-2026-retry1-work` | 获准12个ETF的OpenD QFQ常规5m，发布时角色`holdout/underlying-context`；实际2018-09-20→2026-09-25，每只2,014日，总1,877,760根 | 25文件哈希通过。RG1于09/26评测XLV/XLI/XLY截至09/24；另九ETF分钟及全部09/25仍未评测。CHECKSUMS.sha256哈希 `5ac28d322f91c5877349a2d1021bfabecce98c74e09f83cb45192d1f35cc66ee`；请求前缀缺12交易日，[质量记录](../studies/archive/README.md) |

以上三个目录已按原字节发布，数据未进 Git。ZIP 内仍以各自原工作目录名为顶层，manifest、CHECKSUMS 及原角色均未修改；对应发布如下：

| Release tag | 对应目录 | ZIP SHA256 |
|---|---|---|
| [or-alpha-20260925-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-alpha-20260925-v1) | `or-alpha-2026-09-25-holdout-work` | `9e7d30740fef01792ac433e6e4121d1ec217dcd98a2cb9b4bbea12bbcb912cd5` |
| [or-option-history-pilot-20260918-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-option-history-pilot-20260918-v1) | `or-option-history-pilot-20260918-work` | `77e956cd14f75b49c60138680117b569b095ef86c2a41585fc1fb8dfa65de490` |
| [or-context-etf-k5-2018-2026-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-context-etf-k5-2018-2026-v1) | `or-context-etf-k5-2018-2026-retry1-work` | `7a11094d6841e316d2a6b789aa09866a69204c248e46b4b8f5bd4715355902a8` |

各 Release 附 ZIP 与同名 `.zip.sha256`；已从 GitHub 回下载，逐包 SHA256 及包内所有成员哈希均与原数据一致。共约49MiB，打包器 [package_data.py](../studies/archive/README.md) 采用流式复制、精确校验和覆盖及拒绝覆盖已有附件；它只生成本地包，不自动上传。遵守「发布后不替换、变化另发 tag」的项目协议；GitHub 当前返回 `immutable: false`，不宣称服务端已锁定。

三个 tag 均锚定远端既有提交 `45d0b620c6c05729adbe19daecb8cffe0fb218e3`，仅作数据快照锚点。采集发生于本地工作树，provenance 以原 manifest 与 SHA 为准，**不宣称该 tag 的代码可重现采集**；未推送本地未发布提交或工作区代码。

保存及完整性检查不等于验证 Alpha；单日不足独立验证门槛。12 ETF 分钟数据发布时未评测，但共享旧市场日期，其中9个标的有旧日线研究暴露，不能称全新时间或全新资产验证。订阅已释放，未启动后台采集。12个ETF采集恰新增12个普通历史额度、剩余72；期权pilot另获独立许可，具体范围/未用身份见 [研究计划](../studies/archive/README.md)。原 `or-context-etf-k5-2018-2026-work` 是零行情/零新额度的启动失败目录，保留原因，不作数据集使用。

### 固定旧日来源复核

[or-source-recheck-spy-20240530-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-source-recheck-spy-20240530-v1) 保存 `data/or-source-recheck-spy-20240530-work` 的 8 个原始／审计文件：SPY 2024-05-30 的 OpenD 5m、日 K、延长 30m，以及 Yahoo／腾讯日线原始响应、manifest、比较报告与校验和。仅质量抽查，不是新验证数据；3 次历史请求没有新增额度，前后剩余均为72。

ZIP SHA256 `94b137be27757635c4271a299c59d14b0750580610435d7b6ccb8ae29c2488e7`；CHECKSUMS SHA256 `0abc2178327c1b0c4db7281cb03e261e31b0fc273758c78434976771b4b12ee3`。已回下载核对 ZIP、sidecar、全部成员和哈希。tag 同样使用远端既有 `45d0b620...` 作快照锚点，不代表该提交已含采集脚本。单日同源重取一致不能替全部历史背书；跨源复权、跨周期量与零量平价条目（成因未确认）的限制见 [复核记录](../studies/archive/README.md)。

### 近期分钟跨源复核

[or-recent-crosscheck-20260924-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-recent-crosscheck-20260924-v1)另保存三ETF在09/24的Yahoo原始5m响应、已固定OpenD当日摘录及比较manifest，共8文件；仅3次HTTP，没有历史额度。ZIP SHA256 `99310665c4b8a5223dd14d2ce2fd38e952eb0e779a5ddf9acefe7c6d1fdee703`，17100字节；CHECKSUMS `7be5369bde6b50bde44ab55d0406895d3c2b24adc261c0b8c18769d76bf70ce1`。已回下载核验ZIP、sidecar、精确成员与逐文件SHA，原响应仅按字节验签未提取越界行情。主+5分钟标签对齐下，929/936个OHLC相对误差≤1e-6，226/234根成交量仍不同；不能替全部历史背书。请求虽止于09/25零点，Yahoo每份额外返回09/25 16:00条目：原字节保留，但按时间戳跳过，未用于比较、特征或收益。完整边界见[复核说明](../studies/archive/README.md)。

### 冻结的派生信号／标签快照

推荐使用纯数据[or-signal-research-20260926-v2](https://github.com/QSothoth/s-alpha/releases/tag/or-signal-research-20260926-v2)：`data/or-signal-research-20260926-v2-work`，5报告＋5预登记＋5事件文件＋manifest/CHECKSUMS，共17成员；不含源码，代码仅校验并保存SHA。15个研究文件与v1原字节一致，研究结论及7373条重叠记录不变。ZIP SHA256 `35b40250ae5489feff669a1b8cd5bd84b12567ec21fbcf49d64bc025d2adb92c`，2591768字节；CHECKSUMS `09c24fee70e550fc9c71414e8e825aa1221fce343216ef30e50730240231f8bb`。远端回下载、sidecar、精确成员／逐成员SHA／CRC均通过。

已撤下的`or-signal-research-20260926-v1`本地备份保留于 `data/or-signal-research-20260926-work`及同名v1 ZIP／sidecar：DS1、DS2、PERSISTENCE、AH1、RG1首次运行的5份机器报告、5份预登记、5个事件／标签文件及合并去重的实现指纹源码，共31文件。**流程偏差：其中14份源码不符合本文“代码只走Git”的约定；已另发纯数据v2，并于2026-09-26获用户同意后删除旧v1 Release、两个附件及同名远端tag，回读确认均不存在；其他Release不变。打包器已修正为仅保存数据及代码SHA。** 7373行派生记录包含重复候选和跨期限描述，不是7373个独立样本；没有原始行情重发，不接入custody交易。

旧ZIP SHA256 `eb42661f10192bd2ce69f85786c5787889376bfc139fe85619052258076f7b1f`，2,652,364字节；CHECKSUMS SHA256 `9e7867f9f6902288361e338abf0d960a3227365c038add93a8d1531974755d2f`。本地31成员在删除远端前重新通过逐SHA／CRC校验，可恢复包内容，不承诺恢复远端对象ID或下载统计；不自动重发。旧tag原锚定`45d0b620c6c05729adbe19daecb8cffe0fb218e3`。已暴露标签不能恢复留出身份，重新生成还需固定原行情与匹配源码；角色及处置见[发布说明](../studies/archive/README.md)。

[or-rg1-cards-20260926-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-rg1-cards-20260926-v1)为全部118个RG1提示提供因果SVG图卡、绘图输入与独立事后标签表，共123文件。ZIP SHA256 `337f11771d1aadfb30f68a12c022351f1da6cba0db1d23442a50d332ee60c739`，349349字节；CHECKSUMS `ac50dd50fe0b354149c629e29d6af9629d81154ddccec2e2941f7b2e41776d21`。解压后直接打开index.html，无CDN；只画提示之前的日K/早盘，不挑赢家、不改变原NOT_PASSED状态。见[图卡说明](../studies/archive/README.md)。派生快照及图卡都已回下载核验ZIP、sidecar、精确成员与逐文件SHA。

### S22旧口径复现、日K来源质量与OM1图卡

[or-s22-audit-20260926-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-s22-audit-20260926-v1)保存旧选择／原验证的审计报告、计划、运行记录及2696条重叠派生事件，共7成员，无源码／原行情。原CLI显示字段逐行MATCH，不是新增验证；实际原验证日线截至09/23。ZIP SHA256 `45ee76f214e2e0d36665d107f884da61acd0944a23e527435ddaf917778f42f0`，312355字节；CHECKSUMS `66e62b927bde7705e5cc410d6b6ebf1d2f70f689dab656f73920edf37b9c650b`。范围和指纹见[发布说明](../studies/archive/README.md)。

[or-daily-source-check-20260926-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-daily-source-check-20260926-v1)保存三ETF当前日K只读返回与质量manifest，共8成员；截至09/24的20日、240个OHLC及21项历史levels精确一致，60项volume均不同。6次有限行情调用、0历史请求；09/25附带返回只原始留存，不提取比较其价格。ZIP SHA256 `7646483bbf15f8b3fdc722adde02bf14fef1977474c0648de84bd499379dd7a2`，18627字节；CHECKSUMS `51a21afa5c9e09f3a081c7a045e79225bdb928158f9888f19f12d6e7add54bee`。仍保留全局来源等价性未验证，详见[发布说明](../studies/archive/README.md)。

[or-om1-cards-20260926-v1](https://github.com/QSothoth/s-alpha/releases/tag/or-om1-cards-20260926-v1)保存OM1全部7个独立提示的因果图卡、绘图输入、原231候选记录、机器报告及预登记，共14成员，无源码。期权6个有效毛标价、1个缺端点，不是购买胜率或净收益验证；图只含当时已知历史／早盘，已有事后标签另表。ZIP SHA256 `807107c5fdda318764a8ddad13ede873ff7e96883324503e90a0f28eee29d729`，40997字节；CHECKSUMS `b548a56a6356a770edd8ea7c750a355f5d612530a22e849acd54580c8af9966e`。本机初版仍保留，本包只修复文字遮挡而未改行情、规则或标签；远端回下载的ZIP／sidecar、精确14成员及逐文件SHA／CRC均通过，见[发布说明](../studies/archive/README.md)。

上述三包均已独立回下载核验远端ZIP/sidecar、精确成员、逐文件SHA和CRC；tag仍锚定既有远端提交，不代表该tag包含后续研究实现。代码另由Git提交保存，不重指向数据tag；包内“未发布”是创建时的事实快照，发布后不回改字节。

## 附录：末日期权选标的研究数据（本机，尚未发布 Release）

[studies/us_0dte_picks/](../studies/us_0dte_picks/README.md) P2–P4 于 2026-09-26 一次性拉取，均为 OpenD 只读接口；除 `p3-k5-validation-raw` 用了 35 个历史 K 线额度（用户同意 ≤ 40）外不扣额度。**不接入 `custody check` / `evaluate`**；发布 Release 前以本地 CHECKSUMS 为准。

| 本机目录 | 内容 | CHECKSUMS.sha256 的 SHA256 |
|---|---|---|
| `data/p2-rank-20260924-raw` | 2026-09-24 期权成交量排名 31 页原始返回与 ETF 代码表；重建与 `universe_stocks300.json`、`universe_stocks301_600.json` 逐一一致，第 601–900 名见 `studies/us_0dte_picks/notes/universe_stocks601_900.json` | `5f0f839377f20b14106e2ca06b78ef174bb06897664be7b1bace7ce65b724777` |
| `data/p2-601-900-raw` | 第 601–900 名日线（前复权 / 不复权，K_DAY 订阅接口，约 2022-10 → 2026-09-25）、期权统计与 IV / HV（2023-06 起）；P2 验证段只用过一次 | `a213d60bce299fb2366cb2fde93adb2e9d6a06a3240238f313b88a551a0b6e87` |
| `data/p2-events-raw` | 第 1–900 名的历次财报（16 期，发布日与盘前 / 盘后）与 2026-09-26 的当前到期日原始返回 | `b3fefef0e1e28c3cbdf745fc258f887ee0c70573ff8d433bd3546eebda459869` |
| `data/p3-option-events-raw` | 505 只有周度 / 周一三到期个股的 OpenD 期权异动原始返回（滚动约一年，2025-09-29 → 2026-09-25），不扣额度；P3b 选择段用过 | `829e7d1affc0ae2f2bac569246b646b9eff6321afc0e06ac8550a85347f8dd59` |
| `data/p3-k5-validation-raw` | 35 只新个股常规时段 5 分钟 K（2023-05 → 2026-09-25，前复权），动用 35 个历史 K 线额度（已用 228 → 263）；**P4 验证已用一次** | `dd2eba4e353aba90d7e52877f3b9016cf36a228c02198de8c39e7dc1ccc2f506` |
| `data/p5-parity-raw` | 10 只个股各 1000 根 5／30 分钟原始 K；用于跨周期口径审计，30 分钟有 76 个完整日、共同完整日 12 个；成交量近似相等、存在少数异常，见[比对报告](../studies/archive/us_0dte_picks/P5_PARITY_CN.md)。没有原采集 manifest，不补写成当时已有的参数凭证 | `1981ad1a712f73e702cd32a9543e0fdf6f9a0ef547daaf84678de15656e843f6` |
| `data/p5-k30-validation-raw` | P5：145 只此前未有分钟数据的周度股、53 个细行业，每股 1000 根原生 RTH K_30M（QFQ）；2026-09-28 有界一次性采集，评测截止 09-25。名单、行业、日历在采分钟前锁定，全部158个成员验签通过，未扣历史额度；**P5 已验证一次且失败**，见[报告](../studies/archive/us_0dte_picks/P5_RESULTS_CN.md) | `f5f8541994749f63708e000e2d0eb941bb2d624c0ad8f3649c6c04be81ba7f0b` |
| `data/human-top10-2026-09-28-090327` | 09-28 09:05 ET 盘前人工候选：11 股股票快照、各 1000 根 RTH K_30M、IV/HV、财报、期权量、当日到期及标准 Call／Put 链，冻结方法与完整排名；74 个成员校验通过，未用历史额度、订阅已释放。排序组合未经回测验证，见Top 10 报告（已归档）；本机采集脚本副本仅供复核，未来数据发布包不含源码 | `9f9ad51925e0bd36572dba6537c8e75047528c09600f35b84d7a896f1e9fabfe` |
| `data/human-trial-2026-09-28` | 用户授权的有限只读盘中观察：10 股冻结 15／30 分钟量分母、开盘快照、真实期权报价、相对排名及 v3 预演，后纳入 AAPL 共 11 股；首次监测止于 09:44、无 09:45 结果，10:00 恢复，最后输出至 10:30、10:31:01 正常结束。仅人工候选试验，非独立验证、非成交记录，未调用历史 K 线请求；见试验报告（已归档）与全天复盘（已归档）。账户原始返回和含账户 ID 的人工启动脚本仅本机私有保存，未来发布时排除 | 观察已结束，父目录未整体封存或发布 |

完整样本名单、逐股窗口、校验与已用轮次见[测试集清单](../studies/us_0dte_picks/notes/TEST_SETS.md)。P4 旧样本的 30 分钟精度重算是数据审计，不恢复其验证资格。

`human-trial-2026-09-28/sector_review` 另保存当天 10:08／10:16 的 11 大行业代理与半导体／生物科技／软件代理、代表个股快照、正股与期权分钟数据、未改参数的策略重放及新增到期日检查，见盘中复盘（已归档）。仅作当日描述性复核，不是新验证集；重放旧信号不证明当时已监测到或可按某价格成交。后续 `supervised_v4` 从修改时点才纳入 AAPL 后备并展示全部被检查合约的策略状态，旧分钟记录不回改。

`human-trial-2026-09-28/day_after_review` 保存 09-29 有界只读补取的 09-28 全天材料：37 标的完整 RTH 30m、11 股完整 RTH 1m、四个既有合约完整 1m，META 717.5 Put 末 60 根 1m，另有五合约完整 15m；包括实际运行摘要、合约标价及盘中／盘后数据差异审计。只作描述性复盘，不接入 custody 正式评测，不把不完整的 1m 用 15m 伪补；未调用历史额度接口。详情见全天复盘（已归档）。

### SV1 会话验证段（已放弃，未评测）

11 只会话池股票 8 个交易日（09-21、09-23 仅 AAPL、09-25 留出、10-02 → 10-12 收盘采集）的当天到期平值 CALL/PUT 1m，本机 `data/sv1-*`，未发布。2026-10-16 用户放弃 SV1，代码移出（见 [archive](../studies/archive/README.md)）；数据从未用于评测，仍可作验证段。

### Martin Luk 复刻 R8 新取数据（日 K 与 5 分钟已并入 trader-pack-20261025）

用户 2026-10-17 同意取数，见 [PREREG_R8](../studies/martin_luk/notes/PREREG_R8.md)。

- 原 `data/martin-luk-universe-us/us`（2026-10-25 起并入 `data/trader-data-v1/us`，逐字节相同，旧目录已删）：现价 ≥ 1 美元、20 日均成交额 ≥ 200 万美元的美股 3433 只（取到 3424）日 K 1000 根，`get_cur_kline` 订阅接口，不扣历史额度，141MB。用于按历史各日条件抽样和日线回测；初始名单由2026-10现价/流动性筛选，有幸存者及初始名单偏差，不能称完整点时股票全集。
- `data/martin-luk-k5-r8`：按当时领涨条件随机抽出的 200 只（`sample.json` 记录候选池、种子与名单）常规时段前复权 5 分钟 K，2023-10-02 → 2026-10-16，`request_history_kline` 扣历史额度 200（18/282 → 218/82），212MB。R8 已评测一次（样本外，未通过）。2026-10-25 随 `trader-pack-20261025` 发布。
- `data/martin-luk-cache`：本研究的 npz 缓存，可由上述及既有 5 分钟数据重建。
- `data/martin-luk-benchmarks-v1`：2026-10-18前台重取已占用额度的QQQ/IWM前复权日线，各1202根，2022-01-03→2026-10-16；用于核查用股票池等权指数代替本人指数观察的输入差距。前后历史额度218/82不变；metadata.json登记文件SHA256；2026-11-09经用户同意补CHECKSUMS.sha256（只列两个日K文件）。未发布，不进Git。
- `data/martin-luk-etf-v1`：用户 2026-11-11 说“ETF可以去拉日k行情 这个我觉得ok的”，据此前台取得 GLD、SLV、USO、GDX、TQQQ 的前复权日 K，各 951 根，2023-01-03→2026-10-16。来源、额度前后值、授权原话和文件 SHA256 见 `metadata.json` 与 `CHECKSUMS.sha256`；只供情境评测。此补充数据可缺席，缺席时 ETF 记为数据不可达；若目录存在但校验错误则停止。未发布，不进 Git，Release 留给 owner。
- `data/martin-luk-cache/r77/verify`：五只已占用股票的异常日期日线/5分钟/1分钟原始响应，用于R77数据核验，前后额度218/82不变；不作为新增独立验证段。

### 交易员小时线 trader-hourly-v1

看小时线的交易员系统（首个使用者：Emanuela 小时线关键价位）只通过统一数据接口读取：`TD.load_hourly('us')`，规范见 [TRADER_PROTOCOL_CN](TRADER_PROTOCOL_CN.md) 第 6 节。2026-10-26 用户同意取数并发布为 [trader-hourly-v1](https://github.com/QSothoth/s-alpha/releases/tag/trader-hourly-v1)：ZIP SHA256 `f87a038c15874226bf680cc3045349e207b6d4cd8fb0b39125fb2319a9f0cfe1`，`CHECKSUMS.sha256` 的 SHA256 `b4b3f7c6e0d82a1ca45d24370d5fac61bbf3c4a56a0d45d282e47d7e39c05816`，已从 GitHub 回下载核对。

- 内容：美股 81 只（trader-data-v1 中 2023-01-03 → 2026-10-16 任一交易日进过 20 日均成交额前 20、价格 ≥ 5 的股票，加 QQQ、SPY）常规时段 60 分钟 K，2020-01-02 → 2026-10-23，每天 7 根；不复权 `bars_raw.csv.gz`、OpenD 前复权 `bars_qfq.csv.gz`（只作核对）、`actions.csv.gz`（get_rehab）、`universe.json`。48 MB。
- 来源与额度：OpenD `request_history_kline(K_60M)`（`python -m studies.trader_data.hourly fetch`），扣历史 K 线额度 61（36 / 264 → 97 / 203）；其余 20 只为 30 天内已扣费标的。
- 核对：小时线重建的日收盘与 trader-data-v1 重叠期 70,723 对全部在 0.5% 内；与 OpenD 前复权的差异集中在 BX、TSM、ASML（现金分红的复权口径不同，2020 年最大约 2.4%，沿用日线约定）；成交量为 0 的 2,088 根（BMNR 2,012 根，含一根合股前旧报价）在面板中视为无成交跳过。
- 用途：2024–2025 选择、**2020–2023 验证**（用户同意）、2026 已用过；期权定价只能从 2023-06 起。
- 名单偏差：2020–2022 的“当日前 N”只能在这 81 只里取，会漏掉当时大、后来变小的股票。
- live：`data/trader-live-hourly/trader-hourly-v1/`（订阅接口只追加，未发布）。

### David Trullás 复刻：QQQ 1 分钟（本机，未发布）

`data/trullas-qqq-k1/QQQ_k1_raw.csv.gz`：QQQ 1 分钟 K（含盘前盘后 04:00–20:00 ET，不复权，time 为 OpenD 的 K 线结束时刻），2024-01-02 → 2026-10-27，708 个交易日、678,600 根，8.5 MB，SHA256 `ed0286a1d3a1ee1cae4e7205ab8acb8e85a3456104eb55d610e97f02e20de0a7`。2026-10-28 `python -m studies.david_trullas.fetch` 取得：QQQ 当天已被 custody 扣过额度，历史 K 线额度前后 109 / 191 未变。用途：代替纳指期货（OpenD 无美股期货行情权限）；2025 选择、2026 Q1–Q3 已评过一次（见 [报告](../studies/david_trullas/reports/REPLICATION_CN.md)），2024 只作指标预热。`k1.npz` 是可重建的缓存。尚未发布 Release。

### 期权统计的 live 叠加层（未发布）

`data/trader-options-live/us/{iv,stat}/<code>.csv` 与 `earnings.csv`：冻结的期权统计（`data/trader-options-v1/us`，到 2026-10-23，取数说明见 `studies/trader_options/fetch.py`）之后的日子，只为看板上的期权交易员（Holguin 名单约 140 只）补。`python -m studies.trader_screens.scan refresh us`（以及 `run us` 的 live 模式）按需调用 `studies/trader_options/live.py`，走 OpenD、不扣 K 线额度、不定时；读取时先用冻结数据，只从这里补缺的日子。

### 交易员统一数据层 trader-data-v1

所有交易员复刻研究、横向比对和看板冻结回放共用的日 K，规范见 [TRADER_PROTOCOL_CN](TRADER_PROTOCOL_CN.md)。2026-10-19 发布为 [trader-data-v1](https://github.com/QSothoth/s-alpha/releases/tag/trader-data-v1)：ZIP SHA256 `109799cbaa64e73efe1634e953dd381159d19c5b5b4197df2b9bbecdf4f068ce`，`CHECKSUMS.sha256` 的 SHA256 `812054a6f67600b4df2dde3d093c1a8062ae9632d1c9f34e7f8189aaf301d9ca`，已从 GitHub 回下载核对；解压到 `data/` 即可。面板摘要固定在 `studies/trader_replication/DATA_PIN.json`。目录 `data/trader-data-v1/{us,hk,cn}`，格式同 `trend_breakout.fetch`（不复权日 K、源前复权日 K、公司行动、名单、进度），面板由统一数据接口 `studies/trader_data` 构建；本地 live 增量在 `data/trader-live/trader-data-v1/`（未发布）。

- 美股：即 Martin R8 的日 K 取数（3433 只，取到 3424；2023-01-03 → 2026-10-16），原样放入，不重拉。
- 港股、A 股：名单沿用 `data/trend-scan/2026-10-15` 的 505 只（20 日均成交额 ≥ 2000 万港元）/ 1697 只（市值 ≥ 100 亿元、不含北交所），2026-10-19 前台一次性补取 2023-01-01 → 2026-10-16（OpenD `get_cur_kline` / 新浪），不扣历史 K 线额度，均无失败。
- 公共评测区间 2024-01-02 → 2026-10-16，2023 年只作指标暖机。名单是 2026-10 快照，期间退市的不在内。

- `data/trader-data-v2`（2026-10-19 取数，2026-10-25 随 `trader-pack-20261025` 发布）：名单放宽的对照版本。美股 4462 只（不限价格、20 日均成交额 ≥ 50 万美元，2026-10-19 快照；含 v1 全部 3433 只，取到 4451），港股 758 只（≥ 500 万港元，含 v1 全部 505 只）；v1 已有股票的日 K 直接复制，其余同窗口补取，不扣额度。比对结果见 `studies/trader_replication/reports/VERSIONS_CN.md`。
- `data/trader-options-v1`（2026-10-25 取数，用户同意，随 `trader-pack-20261025` 发布）：v1 美股名单 3,433 只的每日 30 天 IV / HV（`us/iv/`）、期权成交量与持仓（`us/stat/`），2023-06 → 2026-10-23；财报日历 45,867 条（`us/earnings.csv`）。OpenD 只读接口，不扣历史 K 线额度。没有期权报价，期权收益用正股加 IV 近似（`studies/trader_options/pricing.py`）。纯正股看板已放弃期权线，本目录仅留历史研究归档。

### 统一日 K 公共基准 ETF：`trader-benchmarks-v1` 与 `trader-benchmarks-live`（2026-11-23 用户批准收编，本机未发布）

经用户 2026-11-22 / 11-23 明确批准，将已有的 10 只纯日 K 公共基准 ETF（`US.QQQ`、`US.IWM`、`US.SPY`、`US.SMH`、`US.XLF`、`US.XLE`、`US.XLU`、`US.GDX`、`US.JETS`、`US.IBIT`）去私有化收编进 `studies/trader_data` 统一日 K 数据底座，供所有纯正股交易员系统共用（接口 `studies/trader_data/benchmarks.py`、`TD.benchmark` / `TD.benchmark_ohlc` / `TD.load_benchmarks`，并由 `panels.arrays('us', ...)` 自动挂载到 `A['benchmarks']`）：

- **`data/trader-benchmarks-v1`**（冻结底座，严格 `<= 2026-10-16`，**不复权原始日 K + `actions.csv` 前复权前截断结构**）：从本地既有原始日 K 与精确除权除息事件离线汇总（0 历史额度、0 网络请求），10 个不复权 OHLCV CSV + `actions.csv`（109 条精确除权除息因子，重建前复权与原始 QFQ 相对误差 `<= 5.4e-11`）+ `metadata.json` + `CHECKSUMS.sha256`（`CHECKSUMS.sha256` 的 SHA256：`c3c243e5bc40b9f68a198e39279dd6feda4ec0c3d726ca42a1098b265702cbca`）。其中 `US.QQQ` / `US.IWM` / `US.SPY` / `US.SMH` / `US.XLF` / `US.XLE` / `US.XLU` / `US.GDX` / `US.JETS` 各 975 行（2022-11-28 → 2026-10-16），`US.IBIT` 694 行（2024-01-11 → 2026-10-16）。`frozen` 模式只读本目录，绝不打开 live 目录；传入 `end=` 时在**前复权之前**同时截断原始行情与 `ex_date <= end` 的公司行动（任何截点后分红/拆股不改变历史值与摘要）。
- **`data/trader-benchmarks-live`**（追加增量，严格 `> 2026-10-16`）：10 只 ETF 各 25 行不复权日 K（2026-10-19 → 2026-11-20，锚点 `2026-10-16`，`frozen_rows_included: false`）+ `actions.csv`（当前 0 条）。仅在 `live` 模式叠加且冻结行优先，缺失/盘中临时日返回 `NaN`（不前向填充，档位计算 `regime.benchmark_tier` 沿用上一已知防守档，绝不静默放宽风险上限）。手动更新命令为 `python -m studies.trader_data.benchmarks_live refresh`（OpenD `get_cur_kline` raw，0 历史额度），**严禁接入任何定时采集任务**。
- 原 `data/martin-luk-benchmarks-v1` / `data/martin-luk-benchmarks-live` 保留于本机仅供历史研究脚本复现，不再允许任何上板交易员读取。

### 交易员数据总包 trader-pack-20261025

交易员研究用到的数据统一从这一个 Release 取：[trader-pack-20261025](https://github.com/QSothoth/s-alpha/releases/tag/trader-pack-20261025)，2026-10-25 发布并回下载核对。每个 zip 以本机目录名为顶层，解压到 `data/` 后代码路径不变；本机不保留 zip，只留 `data/trader-pack-20261025/` 下的 README、manifest 和校验文件。

| 附件 | 解压目录 | ZIP SHA256 | `CHECKSUMS.sha256` 的 SHA256 |
|---|---|---|---|
| `trader-data-v1.zip` | `data/trader-data-v1` | `109799cbaa64e73efe1634e953dd381159d19c5b5b4197df2b9bbecdf4f068ce`（与原 tag 相同） | `812054a6f67600b4df2dde3d093c1a8062ae9632d1c9f34e7f8189aaf301d9ca` |
| `trader-data-v2.zip` | `data/trader-data-v2` | `f2fbc11393a49002b39316161a6d4dcad65e3e0cd4abbcba0ab78515d7b17ec3` | `009df01d4e87d68b068a3d489eb35c252414d498b4bda6724fdf938d09f7e4f1` |
| `trader-options-v1.zip` | `data/trader-options-v1` | `78c674b205b425ead4073cf9e021028865b70f494c2839b69d32ddf478a2320a` | `ad35e5da3be288c72230201fddae8722cb4dd7a99e25b5f8bde4b723d345f69b` |
| `martin-luk-k5-r8.zip` | `data/martin-luk-k5-r8` | `7076bb0cf1d8c850a87ca38e3bf14fb001951a0decca1528169e40d7e360c662` | `855b4d05fe630a84fe962b15a946ce454608407270c58ec879915fbcab74fc03` |

```bash
gh release download trader-pack-20261025 --repo QSothoth/s-alpha --dir data/trader-pack-20261025
cd data/trader-pack-20261025 && sha256sum -c PACK_CHECKSUMS.sha256 && for z in *.zip; do python3 -m zipfile -e "$z" ..; done
```

不在包里、只留本机的：`data/trader-live`（看板增量）、`data/trader-data/cache`、`data/martin-luk-cache`（可重建的缓存），以及 `data/new-styles-sources-20261025`（新流派交易员的一手材料：Karl 结单 PDF、Holguin 台账网页、Sam 访谈字幕，含他人公开的个人资料，不转发到公开仓库）。

## 附录：Martin Luk v5 复刻模型与基准 live 叠加层（本机，未发布）

2026-11-22（M2）起看板 `martin_luk` 迁到统一底座（`studies/martin_luk/replicate.py`），运行时只读 `trader_data` 日 K 面板和仓库里的 `reports/v5_preference.json`，**不再读下面三处**。它们只服务已退役的 lab 版（`twin_v5.py`，见 git 历史）和 M2 阶梯诊断，留在本机供复现，尚未发 Release；发布要用户同意。

- `data/martin-luk-v5-model/refs.npz`：冻结 U-nb-11 的精确参考分布，34 列（`r00`–`r33`，按 asset `model.technical` 顺序），2024–25 选择期快照的负样本、前 20 日均额 ≥ 6500 万，每列升序，共 5,888,262 个 float32。文件 11,143,864 字节，**SHA256 `532da30b510454e8be9acc5704b7e2bbc952bfe799738930f2844b8f17655927`**；内容摘要（每列 8 字节小端长度 + float32 字节）等于 `studies/martin_luk/reports/v5_mw_b_skwc_asset.json` 的 `model.reference_sha256`，两重校验都在 `twin_v5.load_asset`。它已经是 `np.savez_compressed` 存的 float32，再压缩不变小，也没有无损的更小类型；改成分位点近似会改变排序，账户就复现不了，所以保留原样。生成：`python -m studies.martin_luk.v5_export asset`（一次性，读 `/root/replication-jobs` 的 FZ4 拟合与 gap-review 里未跟踪的 R028 选择期快照，用法见脚本说明）。文件缺失时 `twin_v5` 抛 `FileNotFoundError` 指向本节，校验不符抛 `ValueError`，都不会静默降级。
- `data/martin-luk-benchmarks-live/US.<代码>.csv` 与 `metadata.json`：twin 用的 10 只 ETF 日 K（QQQ、IWM、SPY、SMH、XLF、XLE、XLU、GDX、JETS、IBIT）。QQQ / IWM 只存 2026-10-16 锚点之后的行（之前用 `data/martin-luk-benchmarks-v1`），其余 8 只是完整序列（SPY 不复权，其余前复权）；2026-11-21 由 `v5_export benchmarks` 从 2026 live 评估的取数导出，截至 2026-11-20。来源、锚点、拼接比例、源文件和每个文件的 SHA256 在 `metadata.json`。之后只用 `python -m studies.trader_data.benchmarks_live refresh` 手动追加已收盘交易日（OpenD `get_cur_kline`，不占历史 K 线额度；锚点收盘对不上就停；`metadata.json` 每次按磁盘上的 CSV 重算），**没有接进定时任务**。
- `data/cache/martin_v5/<面板摘要>_<基准摘要>_<模型摘要>.npz`：regime 与打分矩阵的缓存，可随时删掉重建（每个面板冷构建约 19 分钟），最多保留 4 份。模型摘要覆盖 asset 与 refs 的 SHA256、打分依赖的模块文件、`twin_v5.py` 里打分函数的源码和 `SCORE_VERSION`。2026-11-21 改键时，两份既有缓存（11-21 06:19 / 06:48 构建）只是改名：构建之后 asset、refs、打分函数和所依赖的模块都没有改过。

## 附录：日 K 突破趋势跟随研究数据（已发布 Release）

[studies/trend_breakout/](../studies/trend_breakout/README.md) TF1–TF14 用到的数据，2026-10-12～13 一次性前台取数（不是后台或定时采集），2026-10-13 发布到 `QSothoth/s-alpha`。研究已结束，结论为负，见该切片 README。

| Release tag | 本机目录 | 内容 | ZIP SHA256 | `CHECKSUMS.sha256` 的 SHA256 |
|---|---|---|---|---|
| [trend-breakout-v1](https://github.com/QSothoth/s-alpha/releases/tag/trend-breakout-v1) | `data/trend-breakout-v1` | 美股 1,439 只、港股 504 只、A 股 1,773 只日 K（2023-09-01 → 2026-10-09；不复权、源复权、除权系数）；A 股另含新浪历史总股本 `shares*.csv.gz` | `4948c690cfcf850159f5deec17f9cb8292e9e007eb145103b24df1a552ae3d19` | `9e2fe2082a3293d6bd811d9fc82e216b19b3385779857a0f1e7c408306472eb7` |
| [trend-breakout-cn-pit-v1](https://github.com/QSothoth/s-alpha/releases/tag/trend-breakout-cn-pit-v1) | `data/trend-breakout-cn-pit-v1` | A 股点时补充：`hist/` 主池 2018-01 → 2023-08 日 K；`hist-cnx/` 当前市值 30 亿～100 亿的 2,603 只 2018-01 → 2026-10 日 K；`cnx/` 这批股票的名单，以及其中 1,978 只的复权因子和历史总股本 | `706512142702d5a655f201fe87f8ba276853b942546e6d617c44c62e70a6d10e` | `064761a48fc87c67757b4d08b56cfac1d9ee53bb6f4a2d8156358d833b2d3cf7` |
| [index-cn-daily-v1](https://github.com/QSothoth/s-alpha/releases/tag/index-cn-daily-v1) | `data/index-cn-daily-v1` | 上证综指、沪深 300、中证 500、创业板指、中证 1000 日线（2005 年或发布日起 → 2026-10-09） | `d518967a198002f270a8bb7cc05b9fe8a291687e6377efafd799ecbe91240c87` | `5d8d9b7465d3b8efef3b797dbbe467cc0d6fa884ef89bd01efdac8cad2f81c2c` |

每个 Release 附 ZIP 与同名 `.zip.sha256`；发布后已从 GitHub 回下载核对 SHA256。ZIP 内以本机目录名为顶层，解压到 `data/` 即可直接被代码读取。

来源与口径：
- 美股、港股：OpenD 条件选股 + 订阅 `get_cur_kline`（最近 1000 根）+ `get_rehab`，不扣历史 K 线额度（取数前后额度均为 18 / 282）。
- A 股：新浪全市场列表、日 K、`qfq.js` 复权因子、「股本结构历史」总股本；2022-10-24 以前的历史日 K 用腾讯静态年文件（腾讯 API 有 2,000 根上限且会限流）。成交量统一换算为股（腾讯科创板原为股，其余为手）；成交额为「成交量 × 不复权收盘价」的估算。
- 股票池按 2026-10-12 的当前流动性 / 市值粗筛，**有幸存者偏差**；A 股的点时研究用 `cnx` 的补充股票和历史股本做了部分修正，但仍缺已退市股票、当前市值不足 30 亿的股票和历史 ST 状态。

已用过的验证数据（以后不能再当样本外）：test 段 2025-10-01 → 2026-10-09（TF5）；A 股 2019-03 → 2023-08（TF6 B，W4）；A 股点时 2022-07 → 2026-10（TF12 验证，K1）；指数 2016–2026（TF9 的 Z3、TF11 的春节前效应）。

各轮逐笔交易和中间输出（原 `data/trend-breakout-v1-results/`、`data/trend-breakout-pb*/`）已于 2026-10-15 随研究收敛移到 `/root/opend-us-options-archive-20261015/data/`，不发布；最终方案可用 `run_final.py` 从上述 Release 数据重算。

## 附录：盯盘信号研究数据（非 custody Release）

`studies/watch_signal/`（盯盘 `watch/` 的信号研究）的数据，按用途分成 6 个 Release。只供该研究使用，**不接入 `custody check` / `evaluate`**，
也不受上文 0DTE 冻结流程约束；但同样不可变，变化发新 tag。每个 zip 内有 `manifest.json`（来源、窗口、行数、字段说明）和 `CHECKSUMS.sha256`。

| tag | 角色 | 内容 | zip SHA256 | CHECKSUMS.sha256 的 SHA256 |
|---|---|---|---|---|
| `watch-hk1m-train-v1` | 训练 / 选择 | 140 只港股通 1m（QFQ），2025-12-01 → 2026-08-14，172 天，774.9 万行 | `cd1af1ab66a6591f33b3b230e047a94c6a5fc010fd0ef8122e6b443618ab49ce` | `93b010478ea49b474de4b5352ba8e3884967808db455ce32748b217aeb4aab26` |
| `watch-hk1m-valid-v1` | 验证（只评测） | 同 140 只，2026-08-17 → 09-23，28 天，129.8 万行 | `ffc9cc3f0be2197cfd67d681aef22d3e9f5a4e94dbccf9d530cb4576d7045ad8` | `0283e569bb34d9b0dcfda12b7e80e0b9c2d84c92a54ff2c2b29a1afcdd5d3c6a` |
| `watch-hk-index1m-v1` | 大盘参照 | 恒指 2025-12-01 → 2026-09-23；恒生科技、盈富 2026-06-01 → 09-23 | `f140204d499ac8ee389cd8ffdbd43f97aab3a659fb9fd7b597059db911f5500d` | `30a6c836373c2564f94c5d5f349d5b408b35336bcbfe549187a74eef44d1183d` |
| `watch-hk1m-holdout-2025h2-v1` | 第二留出段（W9–W11） | 同批港股通 1m（QFQ），2025-06-02 → 11-28，126 天，560 万行；当时已上市的 135 只 | `a67cee50306aef78d427ea098b05113fa9e53ae1daca987911f85f6b43a46b32` | `dbc9d965bed45c4fd894c92889c7b4684c1add23e9592556177d03df631f57a5` |
| `watch-hk-daily-v1` | 日线背景（W6） | 140 只 + 恒指日 K（QFQ），2024-06-03 → 2026-09-23，569 天，7.7 万行 | `e40e5e6c417059da7e2f35f3fe595afedb57a54a7666faa51c1a6355f7aa8e8f` | `d12bb68a266fa1a7e9b783848813fe09e2b36f3a42f7eec84a16952c1ce9d4f2` |
| `watch-hk-flow-2026-09-24-partial` | 资金流单日测试 | 140 只分钟资金流 + 同日 1m，**只到 13:53 HKT（未收盘）** | `0ed5c3c13801954e0b07ae3b7f1d5178891b7a77dd3fe12c8462d310bcd0be50` | `b2c7d6c5f11fd01bf7d023e5e139d0979785e8002cd969e265e777ba5584b387` |

```bash
gh release download watch-hk1m-train-v1 --repo QSothoth/s-alpha --dir data
cd data && sha256sum -c watch-hk1m-train-v1.zip.sha256 && unzip watch-hk1m-train-v1.zip
```

全部为只读行情；1m K 线只拉了 30 天内已扣费的标的，没有消耗新的历史 K 线额度。

### 多周期盯盘统一数据集包 `watch-mtf-pack-20261122`（W36）

2026-11-22 发布至 [watch-mtf-pack-20261122](https://github.com/QSothoth/s-alpha/releases/tag/watch-mtf-pack-20261122)，已回下载并通过 `PACK_CHECKSUMS.sha256` 与逐包 `.zip.sha256` 校验。训练分册与盲测分册分包封装、标的与日期双重严格互斥、不含源码；三地所有文件采用统一 7 列 CSV（`code,time_key,open,high,low,close,volume`），包含预聚合高周期（`15m/30m/60m/65m/120m` + `daily`）与紧凑 1m 切片，供 `studies/watch_signal/code/w36_mtf_eval.py --pack-dir` 直接复用，不消耗新历史 K 线额度。

| 附件 | 解压目录 | 角色 | 内容 | ZIP SHA256 | `CHECKSUMS.sha256` 的 SHA256 |
|---|---|---|---|---|---|
| `train-watch-mtf-v1.zip`（19.3 MB） | `data/watch-mtf-train-v1` | `train/watch_mtf` | 港股 12 只非关注标的（`2025-12-01..2026-04-30`）、美股 5 只非 AAPL 标的（`2024-01-02..2025-06-30`）、A 股 3 只大盘股及对应大盘指数 | `b2ab102c5cd7f75d3ba4857e1d55e3e4a590ad741a42a736c3da5e826307f52f` | `a2415a3138618813726c06f1758e609607c56aae9b9406d0a90a9ebbfad808e1` |
| `test-watch-mtf-v1.zip`（38.7 MB） | `data/watch-mtf-test-v1` | `validation/watch_mtf` | 盲测留出（W36 已评测一次，后续不可再当未见留出）：港股 21 只（含 6 只用户常盯标的 + 15 只随机，`2026-06-01..2026-09-23`）、美股 1m 10 只（含 `US.AAPL` + 9 只随机，`2025-07-01..2026-08-14`）、美股 5m 广截面 20 只（`2025-07-01..2026-10-16`）、A 股 11 只（含 `SZ.300795` + 10 只随机） | `dd6b9d49a80c6281498e49889892ba5d43c3ec013f1602af79fbe220c692bf03` | `8974114a1af74c8f3552d87874b7ec37ea90d77bae10a200e6d5f04a43a24822` |

```bash
gh release download watch-mtf-pack-20261122 --repo QSothoth/s-alpha --dir data/watch-mtf-pack-20261122
cd data/watch-mtf-pack-20261122 && sha256sum -c PACK_CHECKSUMS.sha256
python3 -m zipfile -e train-watch-mtf-v1.zip .. && python3 -m zipfile -e test-watch-mtf-v1.zip ..
```

### 港股全市场期权标的 1 年对齐数据集 `hk-options-universe-v1`（2026-11-28）

2026-11-28 经用户批准方案 B 后一次性前台采集并发布至 [hk-options-universe-v1](https://github.com/QSothoth/s-alpha/releases/tag/hk-options-universe-v1)（锚定远端既有提交 `1b6f66cbc3fb074a53f8dee261a644670a94b602`），已从 GitHub 回下载核验 ZIP、`hk-options-universe-v1.zip.sha256` 及解压后全部 507 个文件的 `CHECKSUMS.sha256` 全部一致；不含源码，通过 `scripts/secret_guard.py directory` 扫描。本机保留解压目录 `data/hk-options-universe-v1/`，不保留 zip。

- **内容**：港交所全部 `166` 只活跃期权标的（159 只正股 + 7 只 ETF）+ `2` 只恒生指数（`HK.800000`、`HK.800700`），5 层严格对齐原始数据：
  - `bars_1m/<CODE>.csv.gz`（QFQ 1m，`2025-11-03 → 2026-11-27`，265 个交易日，1,416 万行）
  - `daily/<CODE>.csv.gz`（QFQ 日 K，`2024-01-02 → 2026-11-27`，中位 716 个交易日）
  - `index/HK.{800000,800700}_{1m,daily}.csv.gz`（恒指与恒生科技原生 1m 265 日 + 日 K 716 日）
  - `hkex_otm_daily_all.json.gz`（HKEX `dqe` 日报全链明细，`2025-11-25 → 2026-11-27`，249 个交易日，172 代码含 6 只 Q1 退市类，21 字段含净增仓与全链 OI，与交易所 SUMMARY 0 偏差）
  - `features/<CODE>_daily.json`（OpenD 资金流 `2025-12-01 → 2026-11-27` 245 日；期权统计与 IV/HV `2025-05-02 → 2026-11-27` 391 日；缺失键省略不填 0）
- **对齐评测窗口**：4 层核心交集 `2025-11-25 → 2026-11-27`（249 日）；5 层全交集（含资金流）`2025-12-01 → 2026-11-27`（245 日）。
- **来源与额度**：HKEX 官网免费直连 + 复用本地既有 140 股 1m（09-23 前）+ OpenD `request_history_kline` 补齐 166 股 + 2 指数（历史额度前后 `13/287 → 177/123`）；日 K、资金流与期权统计 0 额外额度；不接入 `custody check` / `evaluate`。
- **校验哈希**：
  - `hk-options-universe-v1.zip`（120,076,890 字节，508 成员）SHA256：`bf62ad7cd4ff7713a9ad0a2be10dec2e66fd344adc8e212df08555dbd66f0736`
  - `CHECKSUMS.sha256` SHA256：`adba9d55e154068eb144da1eab54a151c8fa413a566ecd1c1e02f12b458ba8c6`

```bash
gh release download hk-options-universe-v1 --repo QSothoth/s-alpha --dir data
(cd data && sha256sum -c hk-options-universe-v1.zip.sha256 && python3 -m zipfile -e hk-options-universe-v1.zip .)
(cd data/hk-options-universe-v1 && sha256sum -c CHECKSUMS.sha256)
```


## 附录：开盘方向预判研究数据（非 custody Release）

[归档研究 studies/archive/us_preopen_bias/](../studies/archive/README.md)（T 日开盘时判断各标的开盘 → 收盘方向，给 0DTE 上游选边）的数据。全部来自本机 OpenD、一次性拉取，
不需要逐日采集；历史 K 线只拉 30 天内已扣费的标的（S10 新标的的日 K 走订阅接口）。只用技术面 / 交易数据，不含财报、宏观日历。
**不接入 `custody check` / `evaluate`**；同样不可变，变化发新 tag。每个 zip 内有 `manifest.json`（来源、窗口、行数、字段说明）和 `CHECKSUMS.sha256`。

| tag | 角色 | 内容 | zip SHA256 | CHECKSUMS.sha256 的 SHA256 |
|---|---|---|---|---|
| `preopen-us-train-v1` | 选择段 | 16 只：日 K（2022-06 起）、单标的期权成交量 / Put/Call / 持仓与 IV / HV（2023-06 起）、每日卖空量（2022-05 起）、全市场期权统计，全部截止 2025-06-30 | `5cb028da09d597f2cf5301a59496c7dfbc06a25760b4fed9fa40440eda0934e8` | `dca1d6241507d48a1bf917af483acee6ca130afac72895f1c319955458d5f3bb` |
| `preopen-us-valid-v1` | 验证段（S1–S5 已用过一次，之后只作选择） | 同样的表 2025-07-01 → 2026-09-23，另含日级资金流（只有 2025-09-24 起）；特征热身需与训练 Release 一起加载 | `851a3efa588226e3228409c4a79d1b45040fee767abc5099987e0c4d17203bbc` | `6be1052129e17dfdb94e6a6a93e67b7035d4b1315f11ae511e90a278b271fbf4` |
| `preopen-us-holdout-2016-v1` | 原日 K 留出段，后续部分已暴露 | 14 只日 K 2015-06-01 → 2022-05-31。S1–S10 旧台账称 2016-01 → 2020-01 未用，但 S18 已使用 2018-12 → 2019-12 的重叠分钟段，AH1 又引用该包的 2019-11 起预热与后续日线；不能整体称未见样本，细分边界见已归档的趋势研究数据盘点（`/root/opend-us-options-archive-20261015/studies/trend_breakout/reports/PB_RESEARCH_STATUS_CN.md`） | `86be1b66851c522f2af9c3ab7fbc3cc11eaf9a761d60e8018e21c37599a757d0` | `64383dc75c60e3bf8eef6c87b96a319e86b67e32d61849f9e82d4742225912d7` |
| `preopen-us-ext30-select-v1` | 选择段 | 16 只延长时段 30 分钟 K 线（只含盘前 ≤ 09:30、盘后 > 16:00，time_key 为 K 线收盘，美东），2023-06-01 → 2026-09-23 | `f36b7985cc37b9dad17bf877b2edb723a93aae070c0e4b1390b300852ef792ba` | `2360ff1584010aeede834a8d011a72944e129338190803fef0738fbb27b63df7` |
| `preopen-s21-select-v1` | 每日多空名单选择段（S21 / S22） | 34 只热门中小盘（AI / 创新药 / 资源，规则见 `notes/universe_smallmid.json`）：日 K、期权统计、IV / HV、卖空量、资金流、盘前盘后 30 分钟 K、不复权日 K，2025-01-01 之前；日收盘与 Yahoo / 腾讯交叉核对一致 | `762850fb79ec7b95f10cb87be99452b624d45d01e5b3df8acf22bac915fe85ff` | `9fd9ece38757cfe115512b7c94d78ee7da2930ef3cdbf1448072484587e7f1a0` |
| `preopen-s21-valid-v1` | 每日多空名单验证段（S22 已用一次） | 声明窗口2025-01-01→2026-09-24；daily／option_stats实际01/02→09/23共432日，部分辅助表到09/24；09/26旧口径审计未补齐或新增验证 | `f200246fb99bbc729f9b12b16c3990c471d86e89592fe10b09d90f215c097d74` | `42b8a0b53c69cac1152696de25e61660ff79f036b4e1534b343ec2b88c55e677` |
| `preopen-s23-select-v1` | 全市场名单选择段（S23） | 期权成交量排行前 120 中的 114 个（剔除杠杆 / 反向 ETF 与 VXX）：日 K（前复权与不复权，订阅接口、不扣历史 K 线额度）、期权统计、IV / HV，2025-01-01 之前；与 Yahoo（部分含腾讯）核对，NOK、SPCX 不达标、评测时剔除 | `b10c7e73d51c0b266d05518b8c2a84720bd67e2965aec4fe1f5e3c25ef741138` | `49fb68958ce4bd72d025dd624308c9ac62ddb4435d215d80877ff84c1a59098c` |
| `preopen-s23-valid-v1` | 全市场名单验证段（未用） | 同样的表 2025-01-01 → 2026-09-24 | `0477edd1ac22c86befe9cbe2813057e6d63c7a45ae5927e1d1b35c72bde260c8` | `397771322a5b3c2d901b3c2313d4165e86548cd5e7e4f2132cb971672fb263cd` |
| `preopen-s24-select-v1` | 个股多空 Top N 选择段（S24–S26） | 期权成交量排行前 300 只股价 ≥ 3 美元的个股：日 K（前复权与不复权，订阅接口分批、不扣历史 K 线额度）、期权统计、IV / HV，2025-01-01 之前；与 Yahoo 核对，BRK、SPCX、B 剔除 | `f1f0244a63e3e28990d5ee8254b0f9991bd6f7a6bd9a613a8943e9010c3ed1ed` | `79a7a4830c9aa924ac7dacb4ce39b2a2461eeda1e70c2bb0271c00716ef9b2bf` |
| `preopen-s24-valid-v1` | 个股多空 Top N 验证段（S26 已用一次） | 同样的表 2025-01-01 → 2026-09-24 | `8de2e76dddd3fc966b1761e85d409825074f1521d55e726dd56225ad97ab3b10` | `1ee2292985bce9d407203d151126b0015c38dc0c380fd57666224670897191c3` |
| `preopen-s27-holdout-v1` | 个股多空 Top N 截面留出（S27 已用一次） | 同一排名日紧接前 300 只之后的第 301–600 名个股：同样的表，2022-09 → 2026-09-24 不切段；与 Yahoo 核对 300 只全部通过；历史 K 线额度前后 216 / 84 | `0a709367405828d48ba4c2a142f0e36f189bae412b58953dd910eb5dd5cb9817` | `4cfaa0ca3f19599a8eb08e34e5ddb80a9d20de72989b6e8dc382eed97ee4e4f6` |
| `preopen-us-xsec-v1` | 截面新检验（S10 已用一次） | 2026-09-23 期权成交量排行里原 16 只以外的前 40 只：日 K 最近 1000 根（`get_cur_kline` 订阅接口，不扣历史 K 线额度，订阅随后释放）+ 资金流 2025-09-24 → 2026-09-23 | `cb4a0dfc0e7cd09ed9f28d790e0223898c506ddbb266cae3f44366d2293b6495` | `0584d9361b77b9870cb78ffb10de73264407ddf3358931fa46b73635b106691f` |
| `preopen-us-ext30-holdout-v1` | 留出段（S9 已用一次） | 14 只同样的 K 线，2019-12-02 → 2023-07-31（盘前成交量 2020-01 起才有） | `badfb8d2e1972a69b09b061d3f06d6efafaf1f6566bb240294490018d69eb21a` | `990ce3293d24dda71eb9ea82668c39f5aa4fa071445e2846cdf6b57d6450ce2c` |

**已删除的 Release（2026-09-25，用户决定）**：`preopen-us-k5-select-v1`（`e096594f…6e38`）、`preopen-us-k5-valid-v1`（`dfa2f591…7f24`）、
`preopen-us-k1-o4-select-v1`（`6bfc744e…ab9d`）、`preopen-us-k5-2019-holdout-v1`（`f2a28315…316a`）、`preopen-s20-select-v1`（`98e3d658…e8f6`）、
`preopen-s20-valid-v1`（`60b1d55b…2230`）（括号内为 zip SHA256 首尾）。这是已撤掉的日内规则（S11–S20）的 5 分钟 / 1 分钟 K；S28 / S29 用过其中 k5 与 s20 四个，
**这两轮结果不能再从 Release 复现**，只有本机 `data/` 的副本（可按上面的哈希核对）。

```bash
gh release download preopen-us-train-v1 --repo QSothoth/s-alpha --dir data
cd data && sha256sum -c preopen-us-train-v1.zip.sha256 && unzip preopen-us-train-v1.zip
```

## 附录：2026-09-29 最近到期人工观察输入（本机，未发布）

`data/human-nearest-2026-09-29-pre`：11 只科技股的真实最近到期日与标准 Call／Put 链、盘前快照、IV／HV、期权量、财报辅助、原生 RTH 15／30 分钟 K、冻结排名与量基准、请求日志和采集源码；2026-09-29 06:30 ET 完成。只用订阅接口，未调用历史 K 线配额接口。

87 个冻结输入成员已逐项核验；`CHECKSUMS.sha256` 的 SHA256：`a818551c5cb5df379d0a8ac1372a83b71f87c89ade5713f27239512329e4a3d8`。量基准为 09-09→09-28 的 14 个完整日；15／30 分钟开盘量最大差 1 股。角色是人工试运行输入，不是新增独立验证集。`monitor/` 为随后产生的分钟记录，不包含在该冻结输入清单内；尚未收盘，不提前声明输出完整。数据未进 git，未发布 Release。

## 附录：智能买卖执行测试集采集（本机，未发布）

用户 2026-10-26 同意：为“智能买 / 智能卖”执行测试补非 0DTE 期权分钟线。`studies/us_0dte_picks/exec_capture.py` 在每个交易日收盘后，用订阅接口（不扣历史额度）抓 14 个标的四档到期（当天、1–4、5–30、31–75 天）开盘平值 CALL + PUT 的当天 1m，写到 `data/exec-capture-<日期>/`。用户 2026-10-26 决定本机不运行采集，由其他人在其他机器上进行；本机未产生任何采集数据。设计与用途见 [EXEC_TESTSET_CN](../studies/us_0dte_picks/notes/EXEC_TESTSET_CN.md)；攒够交易日后发 Release 再登记哈希。另下载了已归档的 `custody-train-dte4` 到 `data/custody-train-dte4-dl/`，单边且按事后走势选方向，只作诊断。

## 附录：本机研究工作数据（未发布）

2026-10-02 之后的 TS / FD 择时研究和历法研究都已归档（[失败经验](../studies/archive/us_0dte_picks/FAILED_TRIALS.md)、[历法归档](../studies/archive/calendar_weekly/README.md)），逐轮的数据登记不再保留。本机 `data/` 下仍有这些目录，都没进 git、没发布 Release：

| 目录 | 内容 | 状态 |
|---|---|---|
| `data/sv2-stock-raw` | SV2（已放弃）重拉的 12 只股票真实不复权日 K、原生 RTH 1m、IV/HV、财报辅助数据（已扣费标的，没有扣新额度） | 有用；TS 系列的开发集，已经用烂了，不能再当验证 |
| `data/ux1-stock-raw` | 扩展的 8 只（BA、BAC、COIN、NFLX、ORCL、PLTR、SOFI、WMT）日 K 和 1m；ORCL 有 11 个异常股票日 | 有用；用过 TS5 起的开发，同样不能再当验证 |
| `data/sv1-*`、`data/fd2-capture-2026-10-02` | 真实 0DTE 期权 1m 采集，见上文 SV1 | 有用；未评测过的验证段 |
| `data/ts*-*`、`data/fd*-*`、`data/me*-*`、其余以研究代号开头的目录 | TS / FD 各轮的回放单位、模型、宏观日历、外部来源原件（SEC、BLS、Fed、Cboe 等） | 中间产物，研究已归档；其中 `data/ts<编号>-*` 已于 2026-10-17 按用户决定删除，fd / me 与 `tsu1-upstream-monthly-source`（归属未确认）仍在 |
| `data/calendar-*`（81 个） | 历法研究的指数日线、HKO 历表、封存的预测包 | 研究已归档；2026-10-17 用户决定删除（含 NA2 前向预测） |

各目录自带 `CHECKSUMS.sha256` 或 manifest。需要发布的，先固定 zip 和 SHA256，发布后不改。

- Martin R77/R91分钟输入审计（2026-10-18，本地未发布）：`data/martin-luk-cache/r77/rehab_detail_20261018.json`（85只公司行动完整字段，SHA256 `3988d65c0f440a1f2e63bf0c9f26921dd86603d8501757b841d58036bcec5048`）；`data/martin-luk-cache/r77/units_verify/`（5只NONE/QFQ五分钟对照及2只ALL一分钟，12个原始CSV，每文件SHA在metadata.json，其SHA256 `8a5268626de2172e924c4b7238c0697b7482adf4c40c9a0d4dc5093b71ce6c4c`）。仅输入口径核验、非策略行情修订；历史额度前后均218/82。原始数据忽略不进Git，未发布Release，不替代既有固定数据版本。
