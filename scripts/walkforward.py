# -*- coding: utf-8 -*-
"""滚动前进验证（walk-forward）+ 自助法（bootstrap）显著性检验。

建议 5（2026-12-09；方法取自清单里的 PyBroker 卖点——walk-forward
分析和 bootstrap 显著性检验，库不装、只取方法，手算）。

解决的问题：现在只有一条不断变长的战绩，没有“样本外”验证；42.4%
的胜率是真本事还是运气，没人能回答。本脚本只回答“历史战绩本身
站不站得住脚”，不产生任何新信号、不改仓位、不自动交易。

数据源：只用 docs/data/evaluation.json 里的已实现收益
（evaluation_data.load_evaluated_returns），不引入任何新数据源。
只用 T+5 档（样本最早到、数量最多；三档混池是 2026-12-02 修过的
错，不重犯），收益扣往返成本（config/strategy.yaml 的
cost_round_trip_pct，默认 0.96%，与 backtest.py 同一口径）。

滚动窗口：按入选日期滚动，窗口长 20 个交易日（约 4 周）、每次滑动
1 个交易日。选 20 天的理由：太短（比如 5 天）每段样本太少、胜率
全是 0% 或 100% 的极端值；太长（比如 60 天）全历史只能切出一两段，
看不出“随时间变没变”；20 天约一个月，每段约有上百只样本（按每天
十几只入选计），胜率/均值才有得看，同时全历史能切出多段。

防未来数据泄漏：
  - evaluation.json 里本来就只有已到期的行：未到期（pending）的
    pick 没有 return_pct，load_evaluated_returns 只收 status == "ok"
    且 return_pct 为数字的行，所以窗口里不可能出现“还没到期”的收益。
  - 除此之外每段窗口只取 date 落在 [start, end] 内的行，并且加了一处
    显式检查：窗口内任何一行的 date 都不晚于窗口结束日，违反就抛错
    中断（正常情况下永不触发，是防呆不断言）。
  - 自助法只对全量已实现样本重抽样，不碰任何未到期数据。

自助法：对全量 T+5 净收益有放回重抽样 1000 次（固定种子，可复现），
每次抽样量与原样本等量，算胜率与均值；输出“胜率高于 50% 的概率”
（1000 次里胜率 > 50% 的占比）和均值 95% 置信区间（2.5% / 97.5%
分位数）。注意：这是对“全历史平均水平”的显著性检验，不是样本外
检验；样本外结论看滚动窗口各段，两个数字要一起看。

数据不足时：各字段写 null（windows 为空列表），note 说清原因，
不崩，exit 0。窗口要满 20 个交易日才有第一段；bootstrap 要全量
样本 >= min_observations（默认 20）才算。

用法：
  python scripts/walkforward.py --data-dir docs/data [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import random
from pathlib import Path

from common import (
    load_json,
    load_strategy_config,
    repo_root,
    save_json,
    setup_logging,
    strategy_number,
    strategy_section,
    today_cst,
)
from evaluation_data import load_evaluated_returns

log = setup_logging("walkforward")

# 滚动窗口长（交易日数，约 4 周）；自助法重抽样次数；固定种子保证可复现。
WINDOW_DAYS = 20
N_RESAMPLES = 1000
BOOTSTRAP_SEED = 20261209


def _collect_net_returns(data_dir: Path, cost: float) -> list[dict]:
    """T+5 已实现收益，扣往返成本得净收益。只用 evaluation.json。"""
    rows = []
    for row in load_evaluated_returns(data_dir):
        if row["horizon"] != "t5":
            continue
        rows.append(
            {
                "date": row["date"],
                "code": row["code"],
                "strategy": row["strategy"],
                "net_pct": float(row["return_pct"]) - cost,
            }
        )
    return rows


def _window_stats(rets: list[float]) -> dict:
    """一段窗口的统计：样本数、胜率（净收益 > 0）、平均净收益。"""
    n = len(rets)
    wins = sum(1 for r in rets if r > 0)
    return {
        "n": n,
        "win_rate_pct": round(wins / n * 100, 1) if n else None,
        "mean_net_pct": round(sum(rets) / n, 2) if n else None,
    }


def _rolling_windows(rows: list[dict], window_days: int = WINDOW_DAYS) -> list[dict]:
    """按入选日期滚动：窗口 [dates[i], dates[i+window_days-1]]，步长 1 天。

    dates 是有 T+5 已实现收益的入选日（已排序）。每段只取 date 落在
    窗口内的行；并显式检查窗口内行的 date 不晚于窗口结束日——违反
    说明上游数据或切分逻辑出了问题，直接抛错中断，不静默出数。
    """
    dates = sorted({r["date"] for r in rows})
    if len(dates) < window_days:
        return []
    windows: list[dict] = []
    for i in range(0, len(dates) - window_days + 1):
        start, end = dates[i], dates[i + window_days - 1]
        in_window = [r for r in rows if start <= r["date"] <= end]
        for r in in_window:
            if r["date"] > end:
                raise ValueError(
                    f"walk-forward 泄漏检查失败：窗口 {start}~{end} 内出现 "
                    f"date={r['date']} 的行（晚于窗口结束日）"
                )
        stats = _window_stats([r["net_pct"] for r in in_window])
        windows.append({"start": start, "end": end, **stats})
    return windows


def _percentile(sorted_values: list[float], pct: float) -> float:
    """线性插值分位数（values 已排好序，pct 为 0~100）。"""
    if not sorted_values:
        raise ValueError("分位数计算收到空列表")
    rank = pct / 100.0 * (len(sorted_values) - 1)
    lo = int(rank)
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = rank - lo
    return sorted_values[lo] * (1 - frac) + sorted_values[hi] * frac


def _bootstrap(
    rets: list[float], n_resamples: int = N_RESAMPLES
) -> dict:
    """有放回重抽样 n_resamples 次：胜率 > 50% 的概率 + 均值 95% CI。"""
    rng = random.Random(BOOTSTRAP_SEED)
    n = len(rets)
    p_gt_50 = 0
    means: list[float] = []
    for _ in range(n_resamples):
        sample = [rets[rng.randrange(n)] for _ in range(n)]
        wins = sum(1 for r in sample if r > 0)
        if wins / n > 0.5:
            p_gt_50 += 1
        means.append(sum(sample) / n)
    means.sort()
    return {
        "n_resamples": n_resamples,
        "p_win_rate_gt_50": round(p_gt_50 / n_resamples, 3),
        "mean_ci_95": [
            round(_percentile(means, 2.5), 2),
            round(_percentile(means, 97.5), 2),
        ],
    }


def compute(data_dir: Path, trade_date: str) -> dict:
    cfg = load_strategy_config(repo_root())
    cost = strategy_number(cfg, "cost_round_trip_pct", 0.96, "cost_round_trip_pct")
    factors_cfg = strategy_section(cfg, "factors")
    min_obs = int(strategy_number(factors_cfg, "min_observations", 20, "factors.min_observations"))

    rows = _collect_net_returns(data_dir, cost)
    result: dict = {
        "trade_date": trade_date,
        "horizon": "t5",
        "window_days": WINDOW_DAYS,
        "observations": len(rows),
        "cost_round_trip_pct": cost,
        "windows": [],
        "bootstrap": {
            "n_resamples": N_RESAMPLES,
            "p_win_rate_gt_50": None,
            "mean_ci_95": [None, None],
        },
        "note": "",
    }
    if len(rows) < min_obs:
        result["note"] = (
            f"只有 {len(rows)} 条 T+5 已实现收益（净收益，扣 {cost}% 往返成本），"
            f"少于 {min_obs} 条，滚动窗口和自助法都不算。等历史战绩积累几周后再看。"
        )
        log.info("滚动前进验证：样本不足（%d 条）", len(rows))
    else:
        windows = _rolling_windows(rows)
        result["windows"] = windows
        # 自助法只看全量样本量，不依赖窗口天数：交易日不够凑窗口时
        # 也能算，note 里照实说窗口暂无、显著性仍可看。
        bootstrap = _bootstrap([r["net_pct"] for r in rows])
        result["bootstrap"] = bootstrap
        if not windows:
            n_dates = len({r["date"] for r in rows})
            result["note"] = (
                f"T+5 已实现收益 {len(rows)} 条，但只有 {n_dates} 个交易日，"
                f"凑不满 {WINDOW_DAYS} 个交易日的滚动窗口，暂无分段结果；"
                f"自助法 {N_RESAMPLES} 次重抽样：胜率高于 50% 的概率 "
                f"{bootstrap['p_win_rate_gt_50']}，均值 95% 置信区间 {bootstrap['mean_ci_95']}。"
            )
            log.info("滚动前进验证：交易日不足（%d 天），无窗口", n_dates)
        else:
            result["note"] = (
                f"{len(windows)} 个滚动窗口（每段 {WINDOW_DAYS} 个交易日，步长 1 天），"
                f"胜率/均值均为扣 {cost}% 往返成本后的净收益；自助法 {N_RESAMPLES} 次重抽样："
                f"胜率高于 50% 的概率 {bootstrap['p_win_rate_gt_50']}，"
                f"均值 95% 置信区间 {bootstrap['mean_ci_95']}。只用已到期收益，窗口内不含未来数据。"
            )
            log.info(
                "滚动前进验证：%d 个窗口，p(胜率>50%%)=%s，均值 95%% CI=%s",
                len(windows),
                bootstrap["p_win_rate_gt_50"],
                bootstrap["mean_ci_95"],
            )

    latest = load_json(data_dir / "latest.json", {}) or {}
    latest["walkforward"] = result
    save_json(data_dir / "latest.json", latest)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="滚动前进验证 + 自助法显著性检验")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    compute(data_dir, args.date or today_cst())


if __name__ == "__main__":
    main()
