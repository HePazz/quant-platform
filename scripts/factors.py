# -*- coding: utf-8 -*-
"""因子检验层（视频 1.10 节）：IC / ICIR。

IC = 因子值（选股打分）与未来收益的秩相关系数（Spearman）。
标准：|IC| > 0.03 可用；ICIR = mean(IC) / std(IC)，ICIR > 0.5 可靠。

数据来源：docs/data/evaluation.json（上游 evaluate 的出口）里的已实现收益。
每条 run 里的 pick 如果已有已实现收益（status == "ok" 的 T+5 收益），
就拿来算；没有就不算。
注意（2026-12-07 修正）：之前这里假设 evaluate 会把 t5_return /
t10_return / t20_return 写回 runs/*.json 里的 pick，但上游从不写回，
所以样本永远是 0。现在只用 T+5 档（样本最早到、数量最多），不混持有期。
样本少于 config/strategy.yaml 里的 min_observations（默认 20）时，
结论写“样本不足”，不下“可用/不可靠”的判断——刚搭起来头几周必然如此。

用法：
  python scripts/factors.py --data-dir docs/data [--date YYYY-MM-DD]
"""
from __future__ import annotations

import argparse
import json
import math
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

log = setup_logging("factors")


def _rank(values: list[float]) -> list[float]:
    """带并列平均的秩次（Spearman 用）。"""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    if den == 0:
        return None
    return num / den


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    return _pearson(_rank(xs), _rank(ys))


def _collect_observations(data_dir: Path) -> list[dict]:
    """从 evaluation.json 收集（打分，未来收益）对。只用 T+5 档。"""
    obs = []
    for row in load_evaluated_returns(data_dir):
        if row["horizon"] != "t5":
            continue
        score = row.get("score")
        if not isinstance(score, (int, float)):
            continue
        obs.append(
            {
                "date": row["date"],
                "strategy": row["strategy"],
                "code": row["code"],
                "score": float(score),
                "return": float(row["return_pct"]),
            }
        )
    return obs


def compute(data_dir: Path, trade_date: str) -> dict:
    # P0-1（顺带修：factors.py 原来也是同一处静默 fallback）：文件缺失/
    # 语法错/值不是数字时直接抛异常中断，不再记 warning 用默认值。
    cfg = load_strategy_config(repo_root())
    factors_cfg = strategy_section(cfg, "factors")
    thresholds = {
        "ic_usable": strategy_number(factors_cfg, "ic_usable", 0.03, "factors.ic_usable"),
        "icir_reliable": strategy_number(factors_cfg, "icir_reliable", 0.5, "factors.icir_reliable"),
        "min_observations": strategy_number(factors_cfg, "min_observations", 20, "factors.min_observations"),
    }

    obs = _collect_observations(data_dir)
    min_obs = int(thresholds["min_observations"])
    result: dict = {
        "trade_date": trade_date,
        "observations": len(obs),
        "ic": None,
        "icir": None,
        "verdict": "样本不足",
        "note": "",
    }
    if len(obs) < min_obs:
        result["note"] = f"只有 {len(obs)} 条带未来收益的样本，少于 {min_obs} 条，不下结论。等历史战绩积累几周后再看。"
        log.info("因子检验：样本不足（%d 条）", len(obs))
    else:
        # 按日期分组算每天的 IC，再对每天的 IC 求均值/标准差得 ICIR
        by_date: dict[str, list[dict]] = {}
        for item in obs:
            by_date.setdefault(item["date"], []).append(item)
        daily_ics = []
        for date, items in sorted(by_date.items()):
            if len(items) < 3:
                continue
            ic = _spearman([i["score"] for i in items], [i["return"] for i in items])
            if ic is not None:
                daily_ics.append(ic)
        if len(daily_ics) >= 3:
            mean_ic = sum(daily_ics) / len(daily_ics)
            var = sum((v - mean_ic) ** 2 for v in daily_ics) / len(daily_ics)
            std_ic = math.sqrt(var)
            icir = mean_ic / std_ic if std_ic > 0 else None
            result["ic"] = round(mean_ic, 4)
            result["icir"] = round(icir, 4) if icir is not None else None
            usable = abs(mean_ic) > float(thresholds["ic_usable"])
            reliable = icir is not None and abs(icir) > float(thresholds["icir_reliable"])
            if usable and reliable:
                result["verdict"] = "可用且可靠"
            elif usable:
                result["verdict"] = "可用，但 ICIR 未达可靠线"
            else:
                result["verdict"] = "暂不可用（|IC| 未过 0.03）"
            result["note"] = f"按 {len(daily_ics)} 个交易日的 IC 汇总。"
            log.info("因子检验：IC=%s ICIR=%s（%d 天）", result["ic"], result["icir"], len(daily_ics))
        else:
            result["note"] = "能算 IC 的交易日不足 3 天，暂不下结论。"

    latest = load_json(data_dir / "latest.json", {}) or {}
    latest["factors"] = result
    save_json(data_dir / "latest.json", latest)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="因子 IC/ICIR 检验")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    compute(data_dir, args.date or today_cst())


if __name__ == "__main__":
    main()
