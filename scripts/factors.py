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

时间隔离（embargo，2026-12-09，建议 4；方法取自 MlFinLab /
《机器学习时代的回测协议》，库已停更、只取方法不装库）：
  - T+5 窗口是重叠的：同一只票的 T+5 收益窗口和前后几天的窗口互相
    重叠，316 只样本里的独立信息远少于 316，只按全部样本算 IC 会把
    结论算得比实际更“显著”。
  - 所以按入选日期把观测分成训练段/验证段，验证段开始前空出
    embargo_days（默认 5）个交易日：这 5 天的样本训练、验证两边
    都不用，训练/验证不重叠、不共享任何一个 T+5 窗口。
  - IC / ICIR / verdict 的结论以验证段为准，ic 键仍放验证段 IC，
    前端按 ic / icir / verdict 读取的方式不坏；训练段 IC 只算出来
    放 train_ic 做对照。做完后有效样本更少是预期的、尺子变准了，
    不是因子变差了——验证段能算 IC 的交易日 < 3 天时 verdict 写
    “样本不足”，不硬下结论。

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


def _daily_ics(obs: list[dict]) -> list[float]:
    """按日期分组算每天的 IC（每天 < 3 只的那天跳过，算不出单日 IC）。"""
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
    return daily_ics


def _split_dates(
    dates: list[str], embargo_days: int
) -> tuple[list[str], list[str], list[str]]:
    """按时间分训练段 / 隔离期 / 验证段（都按交易日计，不重叠）。

    验证段 = 最后 1/3 的交易日（向上取整，至少 1 天）；隔离期 = 验证段
    开始前紧邻的 embargo_days 个交易日，两边都不用；训练段 = 隔离期
    之前剩下的全部交易日。返回 (训练段日期，隔离期日期，验证段日期)。
    交易日总数太少时训练段可能为空（隔离期把前面的日子全占了），
    调用方按 train_ic 为 None 处理，不崩。
    """
    n = len(dates)
    if n == 0:
        return [], [], []
    val_count = max(1, -(-n // 3))  # ceil(n / 3)
    val_start = n - val_count
    embargo_start = max(0, val_start - embargo_days)
    train_dates = dates[:embargo_start]
    embargo_dates = dates[embargo_start:val_start]
    validation_dates = dates[val_start:]
    return train_dates, embargo_dates, validation_dates


def _ic_summary(daily_ics: list[float]) -> tuple[float | None, float | None]:
    """每天的 IC 列表 -> (平均 IC，ICIR)；不足 3 天返回 (None, None)。"""
    if len(daily_ics) < 3:
        return None, None
    mean_ic = sum(daily_ics) / len(daily_ics)
    var = sum((v - mean_ic) ** 2 for v in daily_ics) / len(daily_ics)
    std_ic = math.sqrt(var)
    icir = mean_ic / std_ic if std_ic > 0 else None
    return mean_ic, icir


def compute(data_dir: Path, trade_date: str) -> dict:
    # P0-1（顺带修：factors.py 原来也是同一处静默 fallback）：文件缺失/
    # 语法错/值不是数字时直接抛异常中断，不再记 warning 用默认值。
    cfg = load_strategy_config(repo_root())
    factors_cfg = strategy_section(cfg, "factors")
    thresholds = {
        "ic_usable": strategy_number(factors_cfg, "ic_usable", 0.03, "factors.ic_usable"),
        "icir_reliable": strategy_number(factors_cfg, "icir_reliable", 0.5, "factors.icir_reliable"),
        "min_observations": strategy_number(factors_cfg, "min_observations", 20, "factors.min_observations"),
        "embargo_days": int(strategy_number(factors_cfg, "embargo_days", 5, "factors.embargo_days")),
    }
    embargo_days = thresholds["embargo_days"]
    if embargo_days < 0:
        raise ValueError(f"策略配置 [factors.embargo_days] 不能为负：{embargo_days}")

    obs = _collect_observations(data_dir)
    min_obs = int(thresholds["min_observations"])
    # 全部交易日（有 T+5 已实现收益的入选日），排好序后按时间切三段。
    all_dates = sorted({item["date"] for item in obs})
    train_dates, embargo_dates, validation_dates = _split_dates(all_dates, embargo_days)
    train_set = set(train_dates)
    validation_set = set(validation_dates)
    train_obs = [o for o in obs if o["date"] in train_set]
    validation_obs = [o for o in obs if o["date"] in validation_set]
    result: dict = {
        "trade_date": trade_date,
        "observations": len(obs),
        "ic": None,
        "icir": None,
        "verdict": "样本不足",
        "note": "",
        # 建议 4 新增：时间隔离。ic 键仍是验证段 IC（前端读取不坏）。
        "embargo_days": embargo_days,
        "embargo_dropped_days": len(embargo_dates),
        "train_days": len(train_dates),
        "validation_days": len(validation_dates),
        "train_observations": len(train_obs),
        "validation_observations": len(validation_obs),
        "train_ic": None,
        "train_icir": None,
    }
    if len(obs) < min_obs:
        result["note"] = f"只有 {len(obs)} 条带未来收益的样本，少于 {min_obs} 条，不下结论。等历史战绩积累几周后再看。"
        log.info("因子检验：样本不足（%d 条）", len(obs))
    else:
        # 训练段 IC 只做对照（同样按每天 IC 汇总；不足 3 天就是 None）。
        train_daily = _daily_ics(train_obs)
        train_ic, train_icir = _ic_summary(train_daily)
        result["train_ic"] = round(train_ic, 4) if train_ic is not None else None
        result["train_icir"] = round(train_icir, 4) if train_icir is not None else None
        # 结论以验证段为准。
        validation_daily = _daily_ics(validation_obs)
        mean_ic, icir = _ic_summary(validation_daily)
        if mean_ic is None:
            result["note"] = (
                f"验证段只有 {len(validation_daily)} 个能算 IC 的交易日（不足 3 天），暂不下结论。"
                f"已做 {embargo_days} 日时间隔离：验证段 {len(validation_dates)} 天、"
                f"训练段 {len(train_dates)} 天，隔离期 {len(embargo_dates)} 天的样本两边都不用，"
                "有效样本更少是预期的、尺子变准了，不是因子变差了。"
            )
            log.info(
                "因子检验：验证段能算 IC 的交易日不足 3 天（%d 天）", len(validation_daily)
            )
        else:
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
            result["note"] = (
                f"验证段 {len(validation_daily)} 个交易日的 IC 汇总（训练段 {len(train_daily)} 天对照，"
                f"训练段 IC {result['train_ic']}）；已做 {embargo_days} 日时间隔离，"
                "训练/验证不重叠，有效样本更少是预期的、尺子变准了，不是因子变差了。"
            )
            log.info(
                "因子检验（验证段）：IC=%s ICIR=%s（%d 天），训练段 IC=%s",
                result["ic"],
                result["icir"],
                len(validation_daily),
                result["train_ic"],
            )

    latest = load_json(data_dir / "latest.json", {}) or {}
    latest["factors"] = result
    save_json(data_dir / "latest.json", latest)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="因子 IC/ICIR 检验（含时间隔离）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    compute(data_dir, args.date or today_cst())


if __name__ == "__main__":
    main()
