# -*- coding: utf-8 -*-
"""回测层（视频 1.4/1.5 节）：用已提交的选股历史做简单复盘。

口径（2026-12-02 重写，修 Antigravity P0-2）：
  - T+5 / T+10 / T+20 三档分开独立统计，不再混池。旧版按
    t10→t5→t20→realized 取第一个有的值混在一起算，等于把不同持有期
    的收益当成同一种收益；新版每档只用自己的 t{H}_return。
  - 组合净值曲线用“N 份等权子资金池滚动建仓”：T+N 策略把资金分成 N 等份，
    每天一份到期结算、一份新开仓；未到期的份按成本计，净值只在到期
    结算日变动（日净值 = 各子池价值之和）。持有期内的浮盈浮亏不可见，
    因为没有逐日盯市价——不编日收益，最大回撤也只反映已结算收益的回撤。
  - 收益扣往返成本 0.96%（config/strategy.yaml 的 cost_round_trip_pct）。
  - 每档输出：样本数、平均净收益、胜率、累计净收益、最大回撤、夏普。
    顶层 cumulative_net_pct / max_drawdown_pct / sharpe 仍保留，取样本
    最多的那档（并列时优先 T+10，与旧版“优先 T+10”一致），保证前端
    与监控面板的旧读取方式不坏；headline_horizon 注明取的是哪档。

做法（等权、按策略汇总）：
  - 每只入选股按次日开盘价附近入场（AlphaSift 的口径是 next_open，
    并扣除一字涨停不可成交的比例——直接用它 evaluate 后的收益字段，
    存在 docs/data/evaluation.json 里，不是 run 文件里的 t*_return）。
  - 持有到 T+5 / T+10 / T+20，收益扣掉往返成本 0.96%。

样本不足（没有任何已实现收益）时，所有指标写 null 并注明原因，
不编造曲线。这是脚手架阶段的诚实做法：回测要等 track-record
积累几周才有意义。

显著性（建议 1，2026-12-09）：每档补 t 值、95% 置信区间、
“需要多少样本才能证明有效”（n_needed），全部用 math 手算，
不加依赖。注意 T+5 窗口重叠、样本不独立，t 值会虚高——见
SIGNIFICANCE_NOTE，不能单看这一项。

风险指标（建议 2，2026-12-09）：headline 档的净值曲线另算
quantstats 指标（Sortino、Calmar、95% VaR/CVaR、滚动回撤序列、
月度收益），A 股年化用 250 个交易日（quantstats 默认 252，
这里显式传 250）。quantstats 是可选依赖：build 工作流里
pip install quantstats；导入或计算失败时只写 null + note，
记 warning，脚本照常 exit 0，绝不拖垮 19:22 重建。
净值只在到期结算日变动，quantstats 指标继承这个局限
（持有期内浮亏不可见）；月度收益按结算日归属月份。

用法：
  python scripts/backtest.py --data-dir docs/data [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import math
from pathlib import Path

from common import (
    load_json,
    load_strategy_config,
    repo_root,
    save_json,
    setup_logging,
    strategy_number,
    today_cst,
)
from evaluation_data import load_evaluated_returns, load_run_calendar

log = setup_logging("backtest")

HORIZONS = (("t5", 5), ("t10", 10), ("t20", 20))

# 95% 置信区间 / 显著性检验用的正态临界值（双侧 95%）
Z_95 = 1.96
# A 股年化交易日数。quantstats 默认 252，这里一律显式传 250。
TRADING_DAYS_PER_YEAR = 250

# 显著性警告（每档和顶层都写同一份）：T+5 窗口重叠导致样本不独立，
# t 值和置信区间会虚高，必须和时间隔离检验（建议 4）一起看。
SIGNIFICANCE_NOTE = (
    "注意：T+5 窗口重叠，样本不独立——同一批交易日入选的股票、"
    "相邻日期建仓的持仓窗口大量重叠，有效样本远少于样本数，"
    "t 值和置信区间会虚高。显著性结论要和时间隔离检验（建议 4）"
    "一起看，不能单看这一项。"
)

# quantstats 指标的共同局限：净值只在到期结算日变动，
# 持有期内的浮盈浮亏不可见，quantstats 指标继承这个局限；
# 月度收益按结算日归属月份（不是按持仓月份）。
QUANTSTATS_LIMITATION_NOTE = (
    "净值只在到期结算日变动，quantstats 指标继承这个局限"
    "（持有期内浮亏不可见）；月度收益按结算日归属月份。"
)


def _load_cost(root: Path) -> float:
    """读往返成本。文件缺失/语法错/值不是数字时直接抛异常中断，
    不再记 warning 用默认值（P0-1）。"""
    cfg = load_strategy_config(root)
    return strategy_number(cfg, "cost_round_trip_pct", 0.96, "cost_round_trip_pct")


def _collect(data_dir: Path, cost: float) -> tuple[list[str], dict[str, dict[str, list[float]]], list[float]]:
    """收集已实现收益（净收益 = 持有期收益 - 往返成本）。

    返回：(交易日历, 每档 {日期: [当日各只净收益]}, realized 档净收益列表)。
    每档只用自己的持有期收益；realized 档恒为空——上游没有
    realized_return 这个概念，各窗口的收益本身就是已实现收益。
    交易日历 = 所有含 run 文件的日期（即使当日没有任何已实现收益，
    当天也算一个建仓日，对应子池按现金计）。
    数据源（2026-12-07 修正）：收益只在 docs/data/evaluation.json 里，
    上游 evaluate 从不把 t*_return 写回 run 文件（之前从 runs/*.json
    里找，样本永远是 0）。return_pct 是上游的持有期 raw 收益，
    上游 evaluation_cost_bps 默认 0.0，即未扣成本——这里扣的 0.96%
    往返成本不算重复扣。
    """
    picks_root = data_dir / "picks"
    dates = load_run_calendar(picks_root)
    by_horizon: dict[str, dict[str, list[float]]] = {h: {} for h, _ in HORIZONS}
    realized: list[float] = []
    for row in load_evaluated_returns(data_dir):
        by_horizon[row["horizon"]].setdefault(row["date"], []).append(
            float(row["return_pct"]) - cost
        )
    return dates, by_horizon, realized


def _horizon_stats(rows: list[float]) -> dict:
    """一档的样本统计：样本数、平均净收益、胜率（净收益 > 0）。"""
    if not rows:
        return {"n": 0, "mean_net_pct": None, "win_rate_pct": None}
    wins = sum(1 for r in rows if r > 0)
    return {
        "n": len(rows),
        "mean_net_pct": round(sum(rows) / len(rows), 2),
        "win_rate_pct": round(wins / len(rows) * 100, 1),
    }


def _significance(rows: list[float]) -> dict:
    """一档净收益的显著性三件套（建议 1，纯 math 手算）。

    t 值 = 均值 ÷ (样本标准差 ÷ √n)，样本标准差分母 n-1；
    95% 置信区间 = 均值 ± 1.96 × 标准差 ÷ √n；
    n_needed = 均值 > 0 时 (1.96 × 标准差 ÷ 均值)² 向上取整，
    均值 ≤ 0 时为 null（n_needed_note 注明原因）。
    样本为空、只有 1 只、或波动率为 0 时，算不出的项写 null，
    不崩、不编数。
    """
    empty = {
        "t_stat": None,
        "ci95_lower_pct": None,
        "ci95_upper_pct": None,
        "n_needed": None,
        "n_needed_note": "样本为空，无法计算。",
    }
    if not rows:
        return empty
    n = len(rows)
    mean = sum(rows) / n
    if n < 2:
        return {**empty, "n_needed_note": "样本不足 2 只，无法估计波动率。"}
    var = sum((r - mean) ** 2 for r in rows) / (n - 1)
    std = math.sqrt(var)
    if std <= 0:
        # 全部收益相同：标准误为 0，置信区间退化为一点；t 值无定义。
        if mean > 0:
            return {
                "t_stat": None,
                "ci95_lower_pct": round(mean, 2),
                "ci95_upper_pct": round(mean, 2),
                "n_needed": 1,
                "n_needed_note": None,
            }
        return {
            "t_stat": None,
            "ci95_lower_pct": round(mean, 2),
            "ci95_upper_pct": round(mean, 2),
            "n_needed": None,
            "n_needed_note": "当前均值不为正，且波动率为 0，无法算出需要多少样本。",
        }
    se = std / math.sqrt(n)
    t_stat = mean / se
    half = Z_95 * se
    if mean > 0:
        n_needed = max(1, math.ceil((Z_95 * std / mean) ** 2))
        n_needed_note = None
    else:
        n_needed = None
        n_needed_note = "当前均值不为正，无法算出需要多少样本。"
    return {
        "t_stat": round(t_stat, 2),
        "ci95_lower_pct": round(mean - half, 2),
        "ci95_upper_pct": round(mean + half, 2),
        "n_needed": n_needed,
        "n_needed_note": n_needed_note,
    }


def _build_nav_curve(dates: list[str], by_date: dict[str, list[float]], horizon_days: int) -> list[tuple[str, float]]:
    """N 份等权子资金池滚动建仓的日净值（只算已结算收益）。

    资金分成 N 等份（N = 持有期交易日数），每条 lane 每 N 天轮到一次
    建仓：到期那份按已实现收益结算，成本基数滚入下一轮；未到期的份
    按成本基数计，不编收益；没有建仓的日子对应份按现金计。
    净值只在到期结算日变动——持有期内的浮盈浮亏不可见（没有逐日
    盯市价，不编日收益）。净值起点 100。
    """
    n_days = len(dates)
    if n_days == 0:
        return []
    horizon = horizon_days
    # 每日新开仓的已实现净收益（均值；无数据 = None，即该份按现金计）
    vintage: list[float | None] = []
    for d in dates:
        rets = by_date.get(d) or []
        vintage.append(sum(rets) / len(rets) if rets else None)
    # lane 状态：成本基数、本轮已实现净收益（None = 未知/无数据）
    lanes = [{"basis": 1.0, "r": None} for _ in range(horizon)]
    curve: list[tuple[str, float]] = []
    for t in range(n_days):
        # 今天轮到第 t % N 条 lane 建仓：先按上一轮的到期收益结算成本基数
        lane = lanes[t % horizon]
        if lane["r"] is not None:
            lane["basis"] = max(0.0, lane["basis"] * (1.0 + lane["r"] / 100.0))
        lane["r"] = vintage[t]
        total = sum(other["basis"] for other in lanes)
        curve.append((dates[t], round(100.0 * total / horizon, 2)))
    return curve


def _nav_metrics(curve: list[tuple[str, float]]) -> dict:
    """从日净值序列算累计收益、最大回撤、夏普、平均日收益。"""
    if len(curve) < 2:
        return {
            "cumulative_net_pct": None,
            "max_drawdown_pct": None,
            "sharpe": None,
            "mean_daily_pct": None,
        }
    navs = [nav for _date, nav in curve]
    cumulative = round(navs[-1] - 100.0, 2)
    peak = navs[0]
    max_dd = 0.0
    daily: list[float] = []
    for prev, cur in zip(navs, navs[1:]):
        if prev > 0:
            daily.append((cur / prev - 1.0) * 100.0)
        if cur > peak:
            peak = cur
        if peak > 0:
            max_dd = max(max_dd, (peak - cur) / peak * 100.0)
    if not daily:
        return {
            "cumulative_net_pct": cumulative,
            "max_drawdown_pct": round(max_dd, 2),
            "sharpe": None,
            "mean_daily_pct": None,
        }
    mean = sum(daily) / len(daily)
    var = sum((v - mean) ** 2 for v in daily) / len(daily) if len(daily) > 1 else 0.0
    std = math.sqrt(var)
    sharpe = (mean / std * math.sqrt(250)) if std > 0 else None
    return {
        "cumulative_net_pct": cumulative,
        "max_drawdown_pct": round(max_dd, 2),
        "sharpe": round(sharpe, 2) if sharpe is not None else None,
        "mean_daily_pct": round(mean, 3),
    }


def _daily_returns_from_curve(curve: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """从日净值曲线算日收益（小数，如 0.01 = +1%），供 quantstats 用。

    第一天没有前一日净值，从第二天起算；净值只在结算日变动，
    所以很多天的日收益是 0——这是口径本身的局限，不是 bug。
    """
    out: list[tuple[str, float]] = []
    for (_prev_date, prev_nav), (date, nav) in zip(curve, curve[1:]):
        if prev_nav and prev_nav > 0:
            out.append((date, nav / prev_nav - 1.0))
    return out


def _monthly_returns_from_curve(curve: list[tuple[str, float]]) -> dict[str, float | None]:
    """月度收益（%），按结算日归属月份：每月末净值 ÷ 上月末净值 - 1。

    用净值曲线手算（标准库），结果与 quantstats.stats.monthly_returns
    （compounded=True）逐月复利一致——测试里已逐项核对过，
    这样 quantstats 导入失败时月度收益照样能出。
    第一个月以上一月末净值 100（起点）为基准。
    """
    if not curve:
        return {}
    month_end: dict[str, float] = {}
    for date, nav in curve:
        month_end[date[:7]] = nav  # 后面的覆盖前面的，留每月最后一个
    monthly: dict[str, float | None] = {}
    prev = 100.0
    for month in sorted(month_end):
        nav = month_end[month]
        monthly[month] = round((nav / prev - 1.0) * 100.0, 2) if prev > 0 else None
        prev = nav
    return monthly


def _finite(value) -> float | None:
    """quantstats 可能返回 nan/inf：能用的数才留，nan/inf 一律变 None。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _quantstats_metrics(curve: list[tuple[str, float]]) -> tuple[dict | None, str]:
    """headline 档净值曲线的 quantstats 风险指标（建议 2）。

    返回 (quantstats_dict 或 None, note)。quantstats 未安装、导入失败、
    日收益不足时返回 None + 说明原因的 note，记 warning，不抛异常。
    单个指标算失败只把该项写 null，不连累其他指标。
    口径：Sortino/Calmar 年化一律传 periods=250（A 股，不用 quantstats
    默认的 252）；VaR/CVaR 是参数法（正态假设，quantstats 默认），
    cvar_95_hist_pct 另给历史法 CVaR 作对照；VaR/CVaR/最大回撤
    一律存成“亏损幅度 %”（正数 = 亏这么多，负数 = 95% 分位仍为正收益）。
    """
    daily = _daily_returns_from_curve(curve)
    if len(daily) < 2:
        return None, "日收益不足 2 个，quantstats 指标无法计算。"
    try:
        import quantstats as qs
        import pandas as pd
    except Exception as exc:  # noqa: BLE001 - 可选依赖缺失是预期内的降级路径
        log.warning("quantstats 导入失败，风险指标暂缺：%s", exc)
        return None, f"quantstats 导入失败（{exc}），风险指标暂缺；核心回测不受影响。"
    try:
        returns = pd.Series(
            [v for _, v in daily],
            index=pd.to_datetime([d for d, _ in daily]),
        )
        navs = pd.Series(
            [nav for _, nav in curve],
            index=pd.to_datetime([d for d, _ in curve]),
        )
    except Exception as exc:  # noqa: BLE001 - Series 构造失败也走降级路径
        log.warning("quantstats 输入构造失败，风险指标暂缺：%s", exc)
        return None, f"quantstats 输入构造失败（{exc}），风险指标暂缺；核心回测不受影响。"

    errors: list[str] = []

    def _calc(name: str, fn):
        try:
            return _finite(fn())
        except Exception as exc:  # noqa: BLE001 - 单个指标失败不连累其他指标
            errors.append(f"{name}：{exc}")
            log.warning("quantstats 指标 %s 计算失败：%s", name, exc)
            return None

    sortino = _calc(
        "sortino",
        lambda: qs.stats.sortino(returns, rf=0, periods=TRADING_DAYS_PER_YEAR),
    )
    calmar = _calc(
        "calmar",
        lambda: qs.stats.calmar(returns, periods=TRADING_DAYS_PER_YEAR),
    )
    var_95 = _calc(
        "var_95",
        lambda: qs.stats.value_at_risk(returns, confidence=0.95),
    )
    cvar_95 = _calc(
        "cvar_95",
        lambda: qs.stats.conditional_value_at_risk(returns, confidence=0.95),
    )
    cvar_95_hist = _calc(
        "cvar_95_hist",
        lambda: qs.stats.conditional_value_at_risk(
            returns, confidence=0.95, method="historical"
        ),
    )
    max_dd = _calc("max_drawdown", lambda: qs.stats.max_drawdown(navs))

    # 滚动回撤序列（underwater）：每天相对前期峰值的回撤幅度 %（≥0）。
    drawdown_series: list[list] | None = None
    longest_dd = None
    try:
        dd_raw = qs.stats.to_drawdown_series(returns)
        drawdown_series = []
        run = 0
        longest_dd = 0
        for ts, value in dd_raw.items():
            number = _finite(value)
            pct = round(-number * 100.0, 2) if number is not None else None
            drawdown_series.append([ts.strftime("%Y-%m-%d"), pct])
            if number is not None and number < -1e-12:
                run += 1
                longest_dd = max(longest_dd, run)
            else:
                run = 0
    except Exception as exc:  # noqa: BLE001 - 回撤序列失败不连累其他指标
        errors.append(f"drawdown_series：{exc}")
        log.warning("quantstats 指标 drawdown_series 计算失败：%s", exc)
        drawdown_series = None
        longest_dd = None

    computed = [sortino, calmar, var_95, cvar_95, cvar_95_hist, max_dd]
    if all(v is None for v in computed) and drawdown_series is None:
        return None, "quantstats 指标全部计算失败（" + "；".join(errors) + "），风险指标暂缺；核心回测不受影响。"

    note = QUANTSTATS_LIMITATION_NOTE
    if errors:
        note += "部分指标计算失败：" + "；".join(errors) + "。"
    return {
        "sortino": round(sortino, 2) if sortino is not None else None,
        "calmar": round(calmar, 2) if calmar is not None else None,
        "var_95_pct": round(-var_95 * 100.0, 2) if var_95 is not None else None,
        "cvar_95_pct": round(-cvar_95 * 100.0, 2) if cvar_95 is not None else None,
        "cvar_95_hist_pct": (
            round(-cvar_95_hist * 100.0, 2) if cvar_95_hist is not None else None
        ),
        "max_drawdown_pct": round(-max_dd * 100.0, 2) if max_dd is not None else None,
        "drawdown_series": drawdown_series,
        "longest_drawdown_days": longest_dd,
        "periods_per_year": TRADING_DAYS_PER_YEAR,
        "library": f"quantstats {getattr(qs, '__version__', 'unknown')}",
        "note": QUANTSTATS_LIMITATION_NOTE,
    }, note


def compute(data_dir: Path, trade_date: str) -> dict:
    cost = _load_cost(repo_root())
    dates, by_horizon, realized = _collect(data_dir, cost)

    horizons: dict[str, dict] = {}
    for horizon, days in HORIZONS:
        rows = [r for day_rows in by_horizon[horizon].values() for r in day_rows]
        stats = _horizon_stats(rows)
        if stats["n"] == 0:
            horizons[horizon] = {
                **stats,
                **_significance([]),
                "significance_note": SIGNIFICANCE_NOTE,
                "cumulative_net_pct": None,
                "max_drawdown_pct": None,
                "sharpe": None,
                "mean_daily_pct": None,
                "trading_days": len(dates),
                "nav_curve": [],
            }
            continue
        curve = _build_nav_curve(dates, by_horizon[horizon], days)
        metrics = _nav_metrics(curve)
        horizons[horizon] = {
            **stats,
            **_significance(rows),
            "significance_note": SIGNIFICANCE_NOTE,
            **metrics,
            "trading_days": len(dates),
            "nav_curve": [[d, nav] for d, nav in curve],
        }

    realized_stats = _horizon_stats(realized)
    total_obs = sum(h["n"] for h in horizons.values()) + realized_stats["n"]

    # 顶层 headline：样本最多的那档（并列优先 T+10），保证旧读取方式不坏
    headline = None
    for horizon, _days in (("t10", 10), ("t5", 5), ("t20", 20)):
        if horizons[horizon]["n"] > 0 and (
            headline is None or horizons[horizon]["n"] > horizons[headline]["n"]
        ):
            headline = horizon

    # quantstats 与月度收益只算 headline 档（与顶层累计/夏普口径一致）。
    if headline:
        headline_curve = [
            (str(d), float(nav)) for d, nav in horizons[headline]["nav_curve"]
        ]
        quantstats_result, quantstats_note = _quantstats_metrics(headline_curve)
        monthly_returns = _monthly_returns_from_curve(headline_curve)
    else:
        quantstats_result, quantstats_note = (
            None,
            "没有任何已实现收益数据，quantstats 指标暂无。",
        )
        monthly_returns = {}

    result: dict = {
        "trade_date": trade_date,
        "observations": total_obs,
        "cost_round_trip_pct": cost,
        "cumulative_net_pct": horizons[headline]["cumulative_net_pct"] if headline else None,
        "max_drawdown_pct": horizons[headline]["max_drawdown_pct"] if headline else None,
        "sharpe": horizons[headline]["sharpe"] if headline else None,
        "mean_return_pct": horizons[headline]["mean_daily_pct"] if headline else None,
        "headline_horizon": headline,
        "horizons": horizons,
        "realized": realized_stats if realized_stats["n"] > 0 else None,
        "significance_note": SIGNIFICANCE_NOTE,
        "quantstats": quantstats_result,
        "quantstats_note": quantstats_note,
        "monthly_returns": monthly_returns,
        "note": "",
    }
    if total_obs == 0:
        result["note"] = "没有任何已实现收益数据，回测暂无结果。等历史战绩积累后再看。"
        log.info("回测：暂无数据")
    else:
        parts = "、".join(
            f"{h} {horizons[h]['n']} 只" for h, _ in HORIZONS if horizons[h]["n"] > 0
        )
        result["note"] = (
            f"三档分开统计（{parts}），已扣往返成本 {cost}%；"
            f"净值按 {headline or '-'} 档 N 份等权子资金池滚动建仓，"
            "未到期子池按成本计、只算已结算收益（持有期内浮亏不可见）；"
            "AlphaSift 口径为 next_open 并扣除一字涨停。"
            "显著性见各档 t_stat / 95% 置信区间 / n_needed；"
            "风险指标见 quantstats（headline 档，年化 250 天）。"
        )
        log.info(
            "回测：headline=%s，累计净收益 %s%%，MaxDD %s%%，夏普 %s（%d 只）",
            headline,
            result["cumulative_net_pct"],
            result["max_drawdown_pct"],
            result["sharpe"],
            total_obs,
        )

    latest = load_json(data_dir / "latest.json", {}) or {}
    latest["backtest"] = result
    save_json(data_dir / "latest.json", latest)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="选股历史简单回测")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    compute(data_dir, args.date or today_cst())


if __name__ == "__main__":
    main()
