# -*- coding: utf-8 -*-
"""仓位层（视频 1.6 节）：半凯利 + 上限。

公式：f* = 0.5 * (b*p - q) / b，其中 p = 胜率，q = 1-p，
b = 平均盈利 / 平均亏损（盈亏比）。
上限：单只 <5%，单笔 ≤2%（占账户比例）。

市场状态刹车（market_regime.py）：平稳 ×1.0 / 震荡 ×0.8 / 紧张 ×0.5 /
暴跌 ×0（不开新仓）。半凯利算完再乘刹车倍数，note 里写明；
regime.json 缺失或过期时不刹车，行为与旧版完全一致。

胜率和盈亏比优先用 track-record 里该策略的真实统计；没有历史时用
config/strategy.yaml 里的先验值，并在结果里写明数据来源。
Kelly 算出来是负数或零 = 数学上不该下注，返回 0 并写清原因。

这只是建议值，最终下单由人在券商 App 里决定。

用法：
  python scripts/position.py --data-dir docs/data [--date YYYY-MM-DD]
  读取 docs/data/latest.json 里的 picks + track_record，写回 position 段落。
"""
from __future__ import annotations

import argparse
import json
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
from market_regime import load_brake

log = setup_logging("position")


def _load_strategy_config(root: Path) -> dict:
    """读策略配置（P0-1：文件缺失/语法错/值不是数字时直接抛异常中断，
    不再记 warning 用默认值）。单个 key 缺失时用代码默认值（文件本身
    读成功了，只是不覆盖该 key）。"""
    cfg = load_strategy_config(root)
    kelly = strategy_section(cfg, "kelly")
    risk = strategy_section(cfg, "risk")
    return {
        "kelly": {
            "default_win_rate": strategy_number(kelly, "default_win_rate", 0.45, "kelly.default_win_rate"),
            "default_payoff_ratio": strategy_number(kelly, "default_payoff_ratio", 1.0, "kelly.default_payoff_ratio"),
            "half_kelly": strategy_number(kelly, "half_kelly", 0.5, "kelly.half_kelly"),
            "max_single_stock_pct": strategy_number(kelly, "max_single_stock_pct", 5.0, "kelly.max_single_stock_pct"),
            "max_single_trade_pct": strategy_number(kelly, "max_single_trade_pct", 2.0, "kelly.max_single_trade_pct"),
        },
        "risk": {
            "stop_loss_pct": strategy_number(risk, "stop_loss_pct", 8.0, "risk.stop_loss_pct"),
            "trailing_take_profit_pct": strategy_number(risk, "trailing_take_profit_pct", 5.0, "risk.trailing_take_profit_pct"),
        },
    }


def half_kelly(win_rate: float, payoff: float, half: float = 0.5) -> float:
    """返回建议仓位比例（0~1 的小数）。负数归零。"""
    if payoff <= 0 or not (0 < win_rate < 1):
        return 0.0
    edge = payoff * win_rate - (1 - win_rate)
    return max(0.0, half * edge / payoff)


def compute(data_dir: Path, trade_date: str) -> dict:
    """给 latest.json 里当天的每个选股算建议仓位。"""
    root = repo_root()
    cfg = _load_strategy_config(root)
    kelly = cfg["kelly"]
    risk = cfg["risk"]

    latest = load_json(data_dir / "latest.json", {}) or {}
    picks = (latest.get("picks") or {}).get("strategies") or []
    track = latest.get("track_record") or {}
    stats = track.get("strategy_stats") or {}
    # 市场状态刹车：regime.json 新鲜才生效，缺失/过期为 None（不刹车）。
    brake = load_brake(data_dir, trade_date)
    factor = brake["factor"] if brake else 1.0

    out: dict[str, dict] = {}
    for strat in picks:
        name = strat.get("strategy", "")
        # 优先用该策略在 track-record 里的真实胜率/盈亏比
        st = stats.get(name) or {}
        win_rate = st.get("win_rate") if isinstance(st.get("win_rate"), (int, float)) else kelly["default_win_rate"]
        payoff = st.get("payoff_ratio") if isinstance(st.get("payoff_ratio"), (int, float)) else kelly["default_payoff_ratio"]
        source = "track-record 实测" if st else "先验默认值（无历史）"
        frac = half_kelly(float(win_rate), float(payoff), float(kelly["half_kelly"]))
        pct = min(frac * 100, float(kelly["max_single_stock_pct"]), float(kelly["max_single_trade_pct"]))
        # 刹车：半凯利封顶后再乘市场状态倍数（暴跌归零不开新仓）。
        braked_pct = round(pct * factor, 2)
        if pct <= 0:
            note = "半凯利为 0：期望为负，建议不下注"
            if brake and factor < 1:
                note += f"；市场{brake['label']}，刹车×{factor}"
        elif brake and factor == 0:
            note = f"暴跌状态，不开新仓（原半凯利建议 {pct:.2f}%）"
        elif brake and factor < 1:
            note = (
                f"半凯利建议仓位 {pct:.2f}%（已按单只<{kelly['max_single_stock_pct']}%、"
                f"单笔≤{kelly['max_single_trade_pct']}%封顶）；"
                f"市场{brake['label']}，刹车×{factor}，降至 {braked_pct:.2f}%"
            )
        else:
            note = f"半凯利建议仓位 {pct:.2f}%（已按单只<{kelly['max_single_stock_pct']}%、单笔≤{kelly['max_single_trade_pct']}%封顶）"
        for pick in strat.get("picks") or []:
            code = str(pick.get("code", "")).strip()
            if not code:
                continue
            out[code] = {
                "strategy": name,
                "suggested_pct": braked_pct,
                "win_rate": round(float(win_rate), 3),
                "payoff_ratio": round(float(payoff), 2),
                "source": source,
                "stop_loss_pct": risk["stop_loss_pct"],
                "trailing_take_profit_pct": risk["trailing_take_profit_pct"],
                "note": note,
            }
    return {"trade_date": trade_date, "brake": brake, "positions": out}


def main() -> None:
    parser = argparse.ArgumentParser(description="半凯利仓位计算")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    trade_date = args.date or today_cst()

    result = compute(data_dir, trade_date)
    latest_path = data_dir / "latest.json"
    latest = load_json(latest_path, {}) or {}
    latest["position"] = result
    save_json(latest_path, latest)
    log.info("仓位已写：%d 只（trade_date=%s）", len(result["positions"]), trade_date)


if __name__ == "__main__":
    main()
