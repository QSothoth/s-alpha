# 已结束研究归档

当前用户入口统一见 [skills](../../README.md)。本页区分本轮固定 Git 快照和此前仓库外归档；结论、失败与验证数据使用状态都继续保留。

## 2026-11-18：trader_replication 的一次性脚本

复刻评审之后整理 gap-review 分支：`studies/trader_replication/` 下有 196 个一次性脚本，它们只被自己的同名测试引用，其余代码、测试和 shell 脚本都没有按名字提到它们（反复检查直到没有新增引用）。这些脚本连同 92 个同名测试一起移出当前目录，主要是 `martin_continue_*` 的大部分、`ie24–27_report`、`martin_m2–m6`、部分 `martin_profile_*`、`ticket_*`、`anatomy*`、`hold_*`。结论在各自的报告里，不改写；用过的数据仍算用过。

仍被引用的 `martin_continue_*`（IE47、看板 `martin_candidates`、快速工具和现役测试经它们取特征）留在原处；把这条链压平成一个模块属于第二批改造。

完整快照：`1f3f948f6644f154bbff2022156e492114d2a469`（移出前最后一次提交）。

```bash
git worktree add --detach /tmp/s-alpha-replication-20261118 1f3f948f6644f154bbff2022156e492114d2a469
```

移出的模块：`anatomy`, `anatomy2`, `hold_forward`, `hold_map`, `ie24_report`, `ie25_report`, `ie26_report`, `ie27_report`, `martin_budget_metric`, `martin_continue_aa`, `martin_continue_ab`, `martin_continue_ac`, `martin_continue_ad`, `martin_continue_ae`, `martin_continue_af`, `martin_continue_ag`, `martin_continue_ai`, `martin_continue_ak`, `martin_continue_al`, `martin_continue_am`, `martin_continue_an`, `martin_continue_ao`, `martin_continue_ap`, `martin_continue_aq`, `martin_continue_as`, `martin_continue_at`, `martin_continue_au`, `martin_continue_av`, `martin_continue_aw`, `martin_continue_ay`, `martin_continue_az`, `martin_continue_b_random`, `martin_continue_ba`, `martin_continue_bc`, `martin_continue_bd`, `martin_continue_be`, `martin_continue_bf`, `martin_continue_bg`, `martin_continue_bi`, `martin_continue_bj`, `martin_continue_bk`, `martin_continue_bl`, `martin_continue_bn`, `martin_continue_bo`, `martin_continue_bp`, `martin_continue_br`, `martin_continue_bx`, `martin_continue_by`, `martin_continue_c`, `martin_continue_cb`, `martin_continue_cc`, `martin_continue_cd`, `martin_continue_ce`, `martin_continue_cf`, `martin_continue_cg`, `martin_continue_ch`, `martin_continue_ci`, `martin_continue_ck`, `martin_continue_cl`, `martin_continue_cm`, `martin_continue_cn`, `martin_continue_co`, `martin_continue_cp`, `martin_continue_cs`, `martin_continue_cu`, `martin_continue_cw`, `martin_continue_cz`, `martin_continue_db`, `martin_continue_dd`, `martin_continue_de`, `martin_continue_df`, `martin_continue_dh`, `martin_continue_dl`, `martin_continue_dm`, `martin_continue_ds`, `martin_continue_dv`, `martin_continue_e`, `martin_continue_eb`, `martin_continue_ec`, `martin_continue_ed`, `martin_continue_eg`, `martin_continue_ei`, `martin_continue_ej`, `martin_continue_ek`, `martin_continue_el`, `martin_continue_em`, `martin_continue_en`, `martin_continue_eo`, `martin_continue_eq`, `martin_continue_es`, `martin_continue_et`, `martin_continue_eu`, `martin_continue_ev`, `martin_continue_ew`, `martin_continue_ex`, `martin_continue_ey`, `martin_continue_ez`, `martin_continue_f`, `martin_continue_fa`, `martin_continue_fb`, `martin_continue_fd`, `martin_continue_ff`, `martin_continue_fg`, `martin_continue_fh`, `martin_continue_fh_compare`, `martin_continue_fi`, `martin_continue_fj`, `martin_continue_fj_verify`, `martin_continue_fk`, `martin_continue_fl`, `martin_continue_fm`, `martin_continue_fr`, `martin_continue_fs`, `martin_continue_fu`, `martin_continue_fw`, `martin_continue_fy`, `martin_continue_fz`, `martin_continue_ga`, `martin_continue_gb`, `martin_continue_gc`, `martin_continue_ge`, `martin_continue_gg`, `martin_continue_gh`, `martin_continue_gj`, `martin_continue_gk`, `martin_continue_gl`, `martin_continue_gm`, `martin_continue_gn`, `martin_continue_go`, `martin_continue_gp`, `martin_continue_gq`, `martin_continue_gr`, `martin_continue_gs`, `martin_continue_gt`, `martin_continue_gy`, `martin_continue_h`, `martin_continue_ha`, `martin_continue_ha_check`, `martin_continue_hc_marks`, `martin_continue_hd_verify`, `martin_continue_hi`, `martin_continue_hq`, `martin_continue_hr`, `martin_continue_hs`, `martin_continue_hu`, `martin_continue_hw`, `martin_continue_hy`, `martin_continue_hz`, `martin_continue_i`, `martin_continue_ib`, `martin_continue_ic`, `martin_continue_id`, `martin_continue_ie10`, `martin_continue_ie11`, `martin_continue_ie12`, `martin_continue_ie13`, `martin_continue_ie19`, `martin_continue_ie20`, `martin_continue_ie21`, `martin_continue_ie22`, `martin_continue_ie24`, `martin_continue_ie25`, `martin_continue_ie26`, `martin_continue_ie27`, `martin_continue_l`, `martin_continue_m`, `martin_continue_n`, `martin_continue_o`, `martin_continue_p`, `martin_continue_q`, `martin_continue_r`, `martin_continue_s`, `martin_continue_t`, `martin_continue_u`, `martin_continue_v`, `martin_continue_w`, `martin_continue_x`, `martin_continue_y`, `martin_continue_z`, `martin_day`, `martin_f4`, `martin_funnel`, `martin_ladder`, `martin_m2`, `martin_m3`, `martin_m4`, `martin_m5`, `martin_m6`, `martin_profile_ie28`, `martin_profile_ie41`, `martin_t9`, `martin_w1`, `signal_lift`, `ticket_placebo`, `ticket_round`, `ticket_t6`。

## 2026-10-15：退出当前工作目录的研究

- [盯盘 W1–W33](watch_signal/README.md)：保留结论索引；完整脚本、预登记、结果和测试在固定 Git 快照。当前实现继续在 `watch/`。
- [近到期期权研究](us_0dte_picks/README.md)：保留 P 系列、OH3、R27–R29 的中文结果和失败经验；R27–R30 实验代码及逐 case 输出进入同一快照。被会话调用的公共函数继续留在原路径。
- 趋势 TF/PB 已在此前收敛，最终方案和当前扫描依赖继续留在 [trend_breakout](../trend_breakout/README.md)；未被 skill 调用的 [一次性指定名单扫描脚本](https://github.com/QSothoth/s-alpha/blob/63ab1aa27ae9a56b423ce2b57ac06729c5f96edc/studies/trend_breakout/scan_candidates.py) 一并归档。

完整快照：`63ab1aa27ae9a56b423ce2b57ac06729c5f96edc`。需要复刻核对或查看旧研究测试时恢复独立 checkout，原模块、相对路径和指纹因此保持一致：

```bash
git worktree add --detach /tmp/s-alpha-research-20261015 63ab1aa27ae9a56b423ce2b57ac06729c5f96edc
```

数据不含在 checkout 中；按原登记与 SHA256 指定已有本地数据或 Release。恢复代码不代表获准重新跑已看过的验证段、拉新历史额度或启用旧策略。注册策略的资格报告仍在根 `reports/`，本轮不移动。

## 2026-10-16：SV1/SV2 会话验证（未评测即放弃）

用户认为盘中策略只作参考，验证 v6.6 会话改动没有实际用途，要求清理。

- SV1：v6.6 两边独立 对 open_hold_v3 开盘缺口方向，8 个交易日真实 0DTE 期权 1m 已采齐，**从未评测、未看收益**。本机 `data/sv1-*`、`data/fd2-capture-2026-10-02` 保留，仍是没用过的验证段。
- SV2：正股回放代理校准通过（k=0.46，w=0.04），第 2 步三年回放未跑。
- 代码（`sv1.py`、`sv2*.py`、`fetch_sv*.py`、`proxy.py`、`us_opening_range/capture.py` 等）与预登记在快照 `ea9cf048c4c4d1ed1ad06dec89dc9566c3f7bd27`。v6.6 会话因此没有样本外证据，继续只做 mock。

## 此前归档

下列研究都已结束，结论为负或未晋级；代码、预登记、报告和测试已移出仓库，原文件按原路径放在本机 `/root/opend-us-options-archive-20261012/`，也可从 Git 历史取回（最后一次在仓库内的提交：`39bb800`）。失败结果不改写；已用过的验证段仍视为已用，不能因移动目录重新成为样本外数据。

新研究登记前先对照本页和 [FAILED_TRIALS](us_0dte_picks/FAILED_TRIALS.md)，不重开已失败的机制。

## us_preopen_bias：美股盘前选股 S1–S29

**「今天谁会大动」可以在开盘时挑出来，「往哪边动」用开盘前的日线级信息判断不了。**

- 大波动名单（S22，验证段成立）：34 只热门中小盘里按开盘跳空或盘前放量（≥2 倍）挑出的票，当天 |开→收| 是同日准入池的 1.25x / 1.32x（验证段 2025-01 → 2026-09），不给方向。
- 方向：5 种方向规则命中率 48%–52%，全部未过门槛。
- 每日多空 Top 3（S24–S27）：约 15 个排序规则只有一个合成分在选择段过关，验证段 +17bp/天、扣成本后为负；在第 301–600 名上一次性验证仍低于成本——未成立。
- 09:45 版（S28/S29）：5 个规则选择段全败，事后提出的篮子口径验证段也失败。
- S11–S20 的完整代码与报告当时就未保留；S28/S29 的四个源 Release 已删除，只能用本机副本，见 [DATA](../../docs/DATA.md)。
- `us_0dte_picks` 仍在用的股票池 `universe_stocks300.json`、`universe_stocks301_600.json` 已移到 [us_0dte_picks/notes/](../us_0dte_picks/notes/)。

## us_opening_range：日 K 位置与早盘突破（DS / OR / RG / AH / OM）

- DS1（NR7、内包日对昨日高低突破）：都未稳定好过对照，未晋级。DS2（20 日边界突破、跳空守住／收回）：三项全败。
- RG1（三 ETF 反向观察）：局部 30 分钟胜率 55.9%、盈亏比 1.90，但对照差值下限未过，约 80% 净标签收益来自两个日期——看过 DS2 后提出，未晋级。AH1（盘后背景 + 09:45 卖压确认）未晋级。
- OM1（真实 0DTE 桥接）：77 个标的日只有 7 次提示，样本太小，不认证期权净收益。
- OR1–OR4 开盘区间交易回放全部未过。收盘采集 `capture.py` 随 SV1 于 2026-10-16 移出。`daily_scan` 只读扫描输出均为 `UNVALIDATED`，从未作选股依据。
- 已发布的 Release（RG1/OM1 图卡、信号快照等）照旧登记在 [DATA](../../docs/DATA.md)。归档时 RG1 图卡导出因冻结了 `custody/models.py` 的哈希（custody 2026-09-30 改过）已无法在当前代码上重跑，需从对应 Git 版本复现。

## agent_card_eval：agent 审择时卡片

- A1：Codex 审 v6.6 卡片，接受 9/96，接受部分 −155 美元，全部接受 +612 美元；赚钱的 22 张只接受 1 张。
- A2：告诉收益结构、改打分、加摘要、提高推理强度——三个退化为全部接受，打分版概率无信息。
- 结论：审卡不应否决 v6.6 的信号；agent 的价值在执行与运维。09-25 验证段**未使用**，以后仍可当样本外。

## hk_open_scan：港股通开盘窗口扫描

- 大盘港股通 140 只、69 个交易日、10 个候选按预登记全部失败：追涨是负期望，越晚越差（同一跳空排序竞价时点 +31.9bp/天，09:45 只剩 +6.9bp，去掉最好一天为 −10.0bp）。
- R3（大盘 ORB 只做多）、R4（中小盘 515 只、Yahoo 5m）十二档全部失败，中小盘没有救活追涨。
- 目录里另有 OpenD 港股能力实测（额度、全市场接口、竞价历史）和对 `watch/smc_watch.py` 的复核报告，原文见归档目录。

## hk_near_expiry_flow：港股正股期权近月异动

- R1–R3 共 13 个候选（相对放量、V/OI、彩票档、集中度、IV 抬升、新合约、末日占比等）全部不达标。
- 现行 aggressive 门槛是显著的负向筛子：扣大盘后 T+2 超额 −1.03%（同日置换 p=0.013）。旧报告的「3 日内冲高胜率 54%–58%」只是基准率。
- 多个候选的正超额在剔除单一标的（MiniMax）后归零。排行历史只能回到约 2026-08-07，且只有 CALL。
- 原仓库内 CSV（约 6MB，根规范「数据不进 git」的唯一例外）随目录一并移出。

## calendar_weekly、TS 系列、opend_probes

| 目录 | 结论 |
|---|---|
| [calendar_weekly](calendar_weekly/README.md) | 易学／历法预测指数周月走势约 60 轮，无增量 |
| [us_0dte_picks TS 系列](us_0dte_picks/FAILED_TRIALS.md) | TS1–TS67、FD 等开盘择时与准入研究全部未过 |
| opend_probes | 单次已知过期期权取数试验脚本与预登记，仅供核对已发布 manifest 指纹；再次执行会扣历史额度 |
