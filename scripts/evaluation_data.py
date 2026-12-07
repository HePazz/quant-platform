# -*- coding: utf-8 -*-
"""读上游 evaluate 的已实现收益（evaluation.json）——三处离线脚本的唯一入口。

背景（2026-12-07 诊断）：AlphaSift 的 evaluate 步骤（vendor 上游
scripts/track_record.py evaluate，pin 的 SHA 6b779f23）从来不把
t5_return / t10_return / t20_return / realized_return 写回 run 文件，
它只写 track/site/evaluation.json：

    runs.<run_id>.windows.{5,10,20}.picks.<code> = {
        "status": "ok" | "pending" | "untradable_limit_up"
                  | "missing" | "bad_entry_price",
        "return_pct": float | None,         # 持有期 raw 收益（%）
        "excess_return_pct": float | None,  # 相对基准的超额收益（%）
        "entry_open" / "entry_date" / "exit_date" / "tradability_flags"}

本平台之前三处（evaluate_track / backtest / factors）都去
docs/data/picks/*/runs/*.json 里找 t*_return 字段，所以样本永远是 0——
与时间无关，结构性为零（2026-12-07 实测：137 个 run 文件、643 只入选股，
0 个带收益字段；同期 summary.json 的 scorecard 里 T+5 已有 218 只已实现）。

用法：选股 job 先把 track/site/evaluation.json 拷到 docs/data/evaluation.json
（累计文件，evaluate 每趟全量重写、往期 run 的窗口随到期陆续补全），
本模块用 run_id 反查 docs/data/picks/<日期>/runs/<run_id>.json 拿到
strategy / 日期 / 打分。evaluation.json 不存在时回落到老字段扫描
（runs/*.json 里的 t*_return），兼容未来上游万一写回的情况。

注意：
  - 只收 status == "ok" 且 return_pct 为数字的；pending（未到期）、
    untradable_limit_up（一字涨停不可成交）、missing（缺价）、
    bad_entry_price 都没有已实现收益，跳过。
  - return_pct 是持有期 raw 收益；上游 evaluation_cost_bps 默认 0.0，
    即未扣交易成本——backtest.py 另扣的 0.96% 往返成本不算重复扣。
  - evaluation.json 里个别 run_id 若在 docs/data 里找不到对应的 run 文件
    （只会发生在平台建账之前就有的 run），跳过并记一条 warning，不中断。
"""
from __future__ import annotations

from pathlib import Path

from common import load_json, setup_logging

log = setup_logging("evaluation_data")

HORIZONS = ("t5", "t10", "t20")
WINDOW_KEY = {"t5": "5", "t10": "10", "t20": "20"}
LEGACY_FIELDS = {"t5": "t5_return", "t10": "t10_return", "t20": "t20_return"}
# evaluate 已实现收益的唯一有效状态
OK_STATUS = "ok"


def _index_runs(picks_root: Path) -> dict[str, dict]:
    """run_id -> {date, strategy, track, scores{code: final_score}}。"""
    index: dict[str, dict] = {}
    if not picks_root.is_dir():
        return index
    for run_file in sorted(picks_root.glob("*/runs/*.json")):
        data = load_json(run_file)
        if not isinstance(data, dict):
            continue
        run_id = str(data.get("run_id") or run_file.stem)
        scores: dict[str, float] = {}
        for pick in data.get("picks") or []:
            if not isinstance(pick, dict):
                continue
            score = pick.get("final_score", pick.get("screen_score"))
            if isinstance(score, (int, float)) and not isinstance(score, bool):
                scores[str(pick.get("code", ""))] = float(score)
        index[run_id] = {
            "date": run_file.parent.parent.name,
            "strategy": str(data.get("strategy", "")),
            "track": str(data.get("track") or ("ai" if data.get("llm_ranked") else "rules")),
            "scores": scores,
        }
    return index


def _legacy_scan(picks_root: Path) -> list[dict]:
    """回落：runs/*.json 里真有 t*_return 字段时读出来（目前没有，留作兼容）。"""
    rows: list[dict] = []
    if not picks_root.is_dir():
        return rows
    for run_file in sorted(picks_root.glob("*/runs/*.json")):
        data = load_json(run_file)
        if not isinstance(data, dict):
            continue
        date = run_file.parent.parent.name
        strategy = str(data.get("strategy", ""))
        track = str(data.get("track") or ("ai" if data.get("llm_ranked") else "rules"))
        for pick in data.get("picks") or []:
            if not isinstance(pick, dict):
                continue
            score = pick.get("final_score", pick.get("screen_score"))
            for horizon, field in LEGACY_FIELDS.items():
                value = pick.get(field)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    rows.append(
                        {
                            "date": date,
                            "strategy": strategy,
                            "track": track,
                            "code": str(pick.get("code", "")),
                            "horizon": horizon,
                            "return_pct": float(value),
                            "excess_return_pct": None,
                            "score": float(score) if isinstance(score, (int, float)) else None,
                            "source": "legacy",
                        }
                    )
    return rows


def load_evaluated_returns(data_dir: Path) -> list[dict]:
    """已实现收益行，每行：

    {"date", "strategy", "track", "code", "horizon" ("t5"/"t10"/"t20"),
     "return_pct", "excess_return_pct", "score", "source" ("evaluation"|"legacy")}
    """
    picks_root = data_dir / "picks"
    index = _index_runs(picks_root)
    rows: list[dict] = []
    skipped = 0
    data = load_json(data_dir / "evaluation.json", None)
    if isinstance(data, dict):
        for run_id, entry in (data.get("runs") or {}).items():
            meta = index.get(str(run_id))
            if meta is None:
                skipped += 1
                continue
            windows = (entry or {}).get("windows") or {}
            for horizon, wkey in WINDOW_KEY.items():
                picks = (windows.get(wkey) or {}).get("picks") or {}
                for code, p in picks.items():
                    if not isinstance(p, dict):
                        continue
                    if p.get("status") != OK_STATUS:
                        continue
                    ret = p.get("return_pct")
                    if not isinstance(ret, (int, float)) or isinstance(ret, bool):
                        continue
                    exc = p.get("excess_return_pct")
                    rows.append(
                        {
                            "date": meta["date"],
                            "strategy": meta["strategy"],
                            "track": meta["track"],
                            "code": str(code),
                            "horizon": horizon,
                            "return_pct": float(ret),
                            "excess_return_pct": (
                                float(exc)
                                if isinstance(exc, (int, float)) and not isinstance(exc, bool)
                                else None
                            ),
                            "score": meta["scores"].get(str(code)),
                            "source": "evaluation",
                        }
                    )
        if skipped:
            log.warning("evaluation.json 里 %d 个 run 在 docs/data 找不到对应 run 文件，已跳过", skipped)
    if not rows:
        # evaluation.json 缺失或里面尚无已实现收益时，回落到老字段扫描。
        rows = _legacy_scan(picks_root)
    return rows


def load_run_calendar(picks_root: Path) -> list[str]:
    """交易日历 = 所有含 run 文件的日期（即使当日没有任何已实现收益，
    当天也算一个建仓日，对应子池按现金计）。"""
    dates = set()
    if picks_root.is_dir():
        for run_file in picks_root.glob("*/runs/*.json"):
            dates.add(run_file.parent.parent.name)
    return sorted(dates)
