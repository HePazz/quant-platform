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
    并扣除一字涨停不可成交的比例——直接用它 evaluate 后的收益字段）；
  - 持有到 T+5 / T+10 / T+20，收益扣掉往返成本 0.96%。

样本不足（没有任何已实现收益）时，所有指标写 null 并注明原因，
不编造曲线。这是脚手架阶段的诚实做法：回测要等 track-record
积累几周才有意义。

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

log = setup_logging("backtest")

HORIZONS = (("t5", 5), ("t10", 10), ("t20", 20))
RETURN_FIELD = {"t5": "t5_return", "t10": "t10_return", "t20": "t20_return"}


def _load_cost(root: Path) -> float:
    """读往返成本。文件缺失/语法错/值不是数字时直接抛异常中断，
    不再记 warning 用默认值（P0-1）。"""
    cfg = load_strategy_config(root)
    return strategy_number(cfg, "cost_round_trip_pct", 0.96, "cost_round_trip_pct")


def _collect(picks_root: Path, cost: float) -> tuple[list[str], dict[str, dict[str, list[float]]], list[float]]:
    """收集已实现收益（净收益 = 持有期收益 - 往返成本）。

    返回：(交易日历, 每档 {日期: [当日各只净收益]}, realized 档净收益列表)。
    每档只用自己的 t{H}_return；realized_return 单独成档（没有固定
    持有期，不进净值曲线，只统计样本/均值/胜率）。
    交易日历 = 所有含 run 文件的日期（即使当日没有任何已实现收益，
    当天也算一个建仓日，对应子池按现金计）。
    """
    dates: set[str] = set()
    by_horizon: dict[str, dict[str, list[float]]] = {h: {} for h, _ in HORIZONS}
    realized: list[float] = []
    if not picks_root.is_dir():
        return [], by_horizon, realized
    for run_file in sorted(picks_root.glob("*/runs/*.json")):
        date = run_file.parent.parent.name
        dates.add(date)
        data = load_json(run_file)
        if not isinstance(data, dict):
            continue
        for pick in data.get("picks") or []:
            if not isinstance(pick, dict):
                continue
            for horizon, _days in HORIZONS:
                value = pick.get(RETURN_FIELD[horizon])
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    by_horizon[horizon].setdefault(date, []).append(float(value) - cost)
            value = pick.get("realized_return")
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                realized.append(float(value) - cost)
    return sorted(dates), by_horizon, realized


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


def compute(data_dir: Path, trade_date: str) -> dict:
    cost = _load_cost(repo_root())
    dates, by_horizon, realized = _collect(data_dir / "picks", cost)

    horizons: dict[str, dict] = {}
    for horizon, days in HORIZONS:
        rows = [r for day_rows in by_horizon[horizon].values() for r in day_rows]
        stats = _horizon_stats(rows)
        if stats["n"] == 0:
            horizons[horizon] = {
                **stats,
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
