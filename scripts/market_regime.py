# -*- coding: utf-8 -*-
"""市场状态分类 + 刹车倍数（蒸馏自 "One-Person AI Hedge Fund" 提示词的
regime / emergency brake 两节，改造成 A 股建议版：只定性、只调建议强度，
不下单）。

每天收盘后给大盘定性四档：
  平稳 calm     刹车 ×1.0  建议照常
  震荡 ranging  刹车 ×0.8  建议仓位打八折
  紧张 nervous  刹车 ×0.5  建议仓位减半
  暴跌 freefall 刹车 ×0    不开新仓（建议仓位归零）

判定是确定性规则（classify 纯函数），输入两路数据：
  - 上证指数日线（新浪主源、腾讯备用）：收盘 vs 20 日均线、1 日/5 日
    涨跌、20 日波动（日收益标准差）；
  - 涨跌家数宽度（docs/data/market_breadth.json，DSA 爬虫写）：
    上涨家数占比、涨停/跌停家数。
可选补一个封板率（picks/<日期>/report.json 的 market_regime），只进
metrics 展示，不参与判定。

迟滞（防状态一天一跳、刹车反复踩放）：
  - 变差立即生效（平稳→紧张当天就刹）；
  - 变好每天最多好一档；恢复平稳须 raw 判定连续 2 天平稳，
    未满 2 天先停在震荡（暴跌后第一天转好先到紧张）。

失败隔离：指数抓不到就只用宽度判定（反之亦然），status 记 degraded；
两路都拿不到就不写新文件、保留旧 regime.json。本脚本永远 exit 0，
绝不拖垮选股/重建；新鲜度由 health_check.py 兜底告警。

输出 docs/data/regime.json：
  {date, state, label, reason, brake_factor, raw_state, calm_streak,
   status, metrics, generated_at, history[约60天]}
merge_data.py 把它并进 latest.json 的 regime 段（不含 history）；
position.py / auction_check.py 读它算刹车。刹车倍数映射只放本文件
一处（BRAKE_FACTORS），别处 import，不要抄第二份。

用法：
  python scripts/market_regime.py [--date YYYY-MM-DD] [--data-dir docs/data]
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path

from common import (
    load_json,
    now_cst_iso,
    prev_trading_day,
    repo_root,
    save_json,
    setup_logging,
    today_cst,
    trading_days_between,
)

log = setup_logging("market_regime")

# 状态 → 中文名 / 刹车倍数 / 严重程度（越大越差）。映射只放这一处。
STATE_LABELS = {
    "calm": "平稳",
    "ranging": "震荡",
    "nervous": "紧张",
    "freefall": "暴跌",
}
BRAKE_FACTORS = {
    "calm": 1.0,
    "ranging": 0.8,
    "nervous": 0.5,
    "freefall": 0.0,
}
SEVERITY = {"calm": 0, "ranging": 1, "nervous": 2, "freefall": 3}
STATE_BY_SEVERITY = {v: k for k, v in SEVERITY.items()}

# 平稳要求的波动上限：20 日日收益标准差（%/日）。A 股指数平时约
# 0.8–1.5，超过 1.2 算波动偏高，不给平稳。
VOL_CALM_MAX_PCT = 1.2
# 数据新鲜度（自然日，旧口径保留兼容）：实际判定已改按交易日——
# 数据日与运行日之间隔超过 FRESH_TRADING_GAP 个交易日就当没有。
# 旧自然日 4 天在春节长假后首日（隔 11 个自然日）会把刹车误杀。
FRESH_DAYS = 4
FRESH_TRADING_GAP = 2
HISTORY_KEEP = 60

SINA_BASE_DEFAULT = (
    "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
    "CN_MarketData.getKLineData"
)
TENCENT_BASE_DEFAULT = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
FETCH_TIMEOUT = 10
FETCH_ATTEMPTS = 2


# ---------------------------------------------------------------- 判定（纯函数）

def classify(metrics: dict) -> str:
    """按指标判定 raw 状态（不含迟滞）。指标缺失（None）时对应条件不触发；
    单源降级时另有平稳兜底，避免"缺数据"本身误踩刹车。"""
    chg_1d = metrics.get("chg_1d_pct")
    chg_5d = metrics.get("chg_5d_pct")
    adv = metrics.get("advance_ratio_pct")
    limit_down = metrics.get("limit_down_count")
    above_ma20 = metrics.get("above_ma20")
    vol = metrics.get("vol_20d_pct")

    # 暴跌：单日大跌、5 日深跌，或普跌 + 跌停潮
    if (
        (chg_1d is not None and chg_1d <= -3)
        or (chg_5d is not None and chg_5d <= -6)
        or (adv is not None and adv < 20 and limit_down is not None and limit_down >= 50)
    ):
        return "freefall"
    # 紧张：破 20 日线且 5 日走弱，或普跌，或跌停偏多
    if (
        (above_ma20 is False and chg_5d is not None and chg_5d < -2)
        or (adv is not None and adv < 35)
        or (limit_down is not None and limit_down >= 30)
    ):
        return "nervous"
    # 平稳：站上 20 日线 + 上涨家数过半 + 波动不高
    index_calm = above_ma20 is True and vol is not None and vol <= VOL_CALM_MAX_PCT
    breadth_calm = adv is not None and adv >= 50
    if index_calm and breadth_calm:
        return "calm"
    # 单源降级兜底：只有宽度时，上涨占比明显过半且跌停少，算平稳；
    # 只有指数时，站上 20 日线、波动不高且 5 日为正，算平稳。
    if above_ma20 is None and adv is not None and adv >= 55 and (limit_down is None or limit_down <= 20):
        return "calm"
    if adv is None and index_calm and chg_5d is not None and chg_5d > 0:
        return "calm"
    return "ranging"


def apply_hysteresis(raw: str, prev_state: str | None, prev_calm_streak: int) -> tuple[str, int]:
    """迟滞：变差立即生效；变好每天最多好一档，恢复平稳须连续 2 天
    raw 平稳（未满先停在震荡）。返回 (state, calm_streak)。"""
    streak = prev_calm_streak + 1 if raw == "calm" else 0
    if prev_state not in SEVERITY:
        return raw, streak
    if SEVERITY[raw] >= SEVERITY[prev_state]:
        return raw, streak
    # 变好
    if raw == "calm" and streak >= 2:
        return "calm", streak
    capped = max(SEVERITY[raw], SEVERITY[prev_state] - 1)
    if raw == "calm":
        capped = max(capped, SEVERITY["ranging"])
    return STATE_BY_SEVERITY[capped], streak


def _reason_text(state: str, raw: str, metrics: dict, degraded: bool) -> str:
    """一行中文原因，带数字。总览页直接显示。"""
    parts: list[str] = []
    chg_1d = metrics.get("chg_1d_pct")
    chg_5d = metrics.get("chg_5d_pct")
    adv = metrics.get("advance_ratio_pct")
    limit_down = metrics.get("limit_down_count")
    limit_up = metrics.get("limit_up_count")
    above_ma20 = metrics.get("above_ma20")
    if chg_1d is not None and chg_1d <= -2:
        parts.append(f"上证单日跌{abs(chg_1d):.1f}%")
    elif above_ma20 is True:
        parts.append("上证收于20日线上方")
    elif above_ma20 is False:
        parts.append("上证收于20日线下方")
    if chg_5d is not None and chg_5d < -2:
        parts.append(f"5日跌{abs(chg_5d):.1f}%")
    if adv is not None:
        parts.append(f"上涨家数占比{adv:.0f}%")
    if limit_down is not None and limit_down >= 30:
        parts.append(f"跌停{limit_down}家")
    elif state == "calm" and limit_up is not None:
        parts.append(f"涨停{limit_up}家")
    if not parts:
        parts.append("数据不足，按震荡处理")
    text = "，".join(parts)
    if raw == "calm" and state != "calm":
        text += "；刚转好，连续2天平稳才解除刹车"
    if degraded:
        text += "（数据不全，单源判定）"
    return text


# ---------------------------------------------------------------- 指标计算

def metrics_from_index(closes: list[tuple[str, float]]) -> dict:
    """closes 为 [(日期, 收盘), ...] 升序。算均线/涨跌/波动。"""
    out: dict = {
        "index_date": None,
        "index_close": None,
        "ma20": None,
        "above_ma20": None,
        "chg_1d_pct": None,
        "chg_5d_pct": None,
        "vol_20d_pct": None,
    }
    if not closes:
        return out
    out["index_date"] = closes[-1][0]
    out["index_close"] = round(closes[-1][1], 2)
    vals = [c for _, c in closes]
    if len(vals) >= 20:
        ma20 = sum(vals[-20:]) / 20
        out["ma20"] = round(ma20, 2)
        out["above_ma20"] = vals[-1] > ma20
    if len(vals) >= 2 and vals[-2] > 0:
        out["chg_1d_pct"] = round((vals[-1] / vals[-2] - 1) * 100, 2)
    if len(vals) >= 6 and vals[-6] > 0:
        out["chg_5d_pct"] = round((vals[-1] / vals[-6] - 1) * 100, 2)
    rets = [
        (vals[i] / vals[i - 1] - 1) * 100
        for i in range(max(1, len(vals) - 20), len(vals))
        if vals[i - 1] > 0
    ]
    if len(rets) >= 10:
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        out["vol_20d_pct"] = round(math.sqrt(var), 2)
    return out


def metrics_from_breadth(breadth: dict) -> dict:
    up = breadth.get("up_count")
    down = breadth.get("down_count")
    flat = breadth.get("flat_count") or 0
    adv = None
    if isinstance(up, (int, float)) and isinstance(down, (int, float)) and (up + down + flat) > 0:
        adv = round(up / (up + down + flat) * 100, 1)
    return {
        "breadth_date": breadth.get("date"),
        "advance_ratio_pct": adv,
        "up_count": up,
        "down_count": down,
        "limit_up_count": breadth.get("limit_up_count"),
        "limit_down_count": breadth.get("limit_down_count"),
        "breadth_source": breadth.get("source"),
    }


def _breadth_from_picks_report(
    data_dir: Path, index_date: str | None, trade_date: str
) -> dict | None:
    """宽度爬虫挂了时的兜底：选股侧 report.json 的大盘统计。

    2026-12-31 东财 502 + 新浪 SSL 超时，market_breadth.json 写出
    complete=false、计数全空，刹车被迫单源降级；同一天 AlphaSift
    报告里有完整涨跌家数（上涨占比 85.3%），接过来用。只认与指数
    同一天的报告（指数也拿不到时认运行日/上一交易日的），日期对不
    上宁可不用，避免混天判定。
    """
    candidates = [index_date] if index_date else [trade_date, prev_trading_day(trade_date)]
    for day in candidates:
        if not day:
            continue
        report = load_json(data_dir / "picks" / day / "report.json")
        if not isinstance(report, dict):
            continue
        mr = report.get("market_regime")
        if not isinstance(mr, dict):
            continue
        if mr.get("trade_date") and str(mr["trade_date"]) != day:
            continue
        up, down = mr.get("advancing_count"), mr.get("declining_count")
        if not isinstance(up, (int, float)) or not isinstance(down, (int, float)):
            continue
        return {
            "date": day,
            "up_count": up,
            "down_count": down,
            "flat_count": mr.get("flat_count"),
            "limit_up_count": mr.get("limit_up_count"),
            "limit_down_count": mr.get("limit_down_count"),
            "source": "picks_report",
        }
    return None


# ---------------------------------------------------------------- 指数抓取

def _fetch_index_sina() -> list[tuple[str, float]] | None:
    """新浪上证指数日线（sh000001；注意 000001 不加 sh 前缀是平安银行）。"""
    base = os.environ.get("QP_REGIME_SINA_BASE", SINA_BASE_DEFAULT)
    query = urllib.parse.urlencode(
        {"symbol": "sh000001", "scale": "240", "ma": "no", "datalen": "60"}
    )
    req = urllib.request.Request(base + "?" + query, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not isinstance(data, list):
        return None
    out = []
    for row in data:
        if not isinstance(row, dict):
            continue
        try:
            close = float(row.get("close") or 0)
        except (TypeError, ValueError):
            continue
        day = str(row.get("day") or "")
        if day and close > 0:
            out.append((day, close))
    return out or None


def _fetch_index_tencent() -> list[tuple[str, float]] | None:
    """腾讯上证指数日线备用：行格式 [日期, 开, 收, 高, 低, 量]。"""
    base = os.environ.get("QP_REGIME_TENCENT_BASE", TENCENT_BASE_DEFAULT)
    url = base + "?param=sh000001,day,,,60,qfq"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    node = ((data.get("data") or {}).get("sh000001") or {})
    rows = node.get("qfqday") or node.get("day") or []
    out = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 3:
            continue
        try:
            close = float(row[2])
        except (TypeError, ValueError):
            continue
        if row[0] and close > 0:
            out.append((str(row[0]), close))
    return out or None


def fetch_index_closes() -> tuple[list[tuple[str, float]] | None, str | None]:
    """新浪主源、腾讯备用，各试 2 次。返回 (closes, 来源) 或 (None, None)。"""
    for name, fn in (("sina", _fetch_index_sina), ("tencent", _fetch_index_tencent)):
        for attempt in range(1, FETCH_ATTEMPTS + 1):
            try:
                closes = fn()
            except Exception as exc:  # noqa: BLE001 - 抓不到就换源/降级
                log.warning("抓上证指数日线失败（%s 第 %d 次）：%s", name, attempt, exc)
                closes = None
            if closes:
                return sorted(closes), name
            if attempt < FETCH_ATTEMPTS:
                time.sleep(2)
    return None, None


# ---------------------------------------------------------------- 组装

def build_regime(
    data_dir: Path,
    trade_date: str,
    index_data: tuple[list[tuple[str, float]] | None, str | None] | None = None,
) -> dict | None:
    """算出 regime 段。两路数据都拿不到时返回 None（调用方保留旧文件）。
    index_data 可注入（测试用），不传则真抓。"""
    closes, index_source = index_data if index_data is not None else fetch_index_closes()
    index_metrics = metrics_from_index(closes or [])
    index_date = index_metrics.get("index_date")
    index_missed = trading_days_between(index_date, trade_date) if index_date else None
    index_ok = bool(
        closes and index_date and index_missed is not None and index_missed <= FRESH_TRADING_GAP
    )
    if closes and not index_ok:
        log.warning("上证指数日线日期 %s 与运行日 %s 对不上，弃用指数源", index_date, trade_date)
        index_metrics = metrics_from_index([])
        index_source = None

    breadth = load_json(data_dir / "market_breadth.json")
    breadth_metrics: dict = {}
    breadth_ok = False
    if isinstance(breadth, dict) and breadth.get("date"):
        gap = trading_days_between(str(breadth["date"]), trade_date)
        if gap is not None and gap <= FRESH_TRADING_GAP:
            if index_ok and str(breadth["date"]) != index_date:
                # 宽度和指数不是同一天（比如 DSA 那趟挂了、宽度停在昨天），
                # 混着判会判错，宁可单源降级。
                log.warning(
                    "宽度日期 %s 与指数日期 %s 不一致，弃用宽度源",
                    breadth["date"], index_date,
                )
            else:
                breadth_metrics = metrics_from_breadth(breadth)
                breadth_ok = breadth_metrics.get("advance_ratio_pct") is not None

    if not breadth_ok:
        fallback = _breadth_from_picks_report(
            data_dir, index_date if index_ok else None, trade_date
        )
        if fallback is not None:
            breadth_metrics = metrics_from_breadth(fallback)
            breadth_ok = breadth_metrics.get("advance_ratio_pct") is not None
            if breadth_ok:
                log.info("宽度改用选股报告的大盘统计（%s）", fallback["date"])

    if not index_ok and not breadth_ok:
        log.warning("指数与宽度两路数据都拿不到，本次不更新市场状态")
        return None

    degraded = not (index_ok and breadth_ok)
    metrics = {**index_metrics, **breadth_metrics, "index_source": index_source}
    data_date = index_date if index_ok else str(breadth_metrics.get("breadth_date"))

    # 封板率（可选，只展示不判定）：上游 report.json 的 market_regime 里有。
    report = load_json(data_dir / "picks" / data_date / "report.json")
    seal = None
    if isinstance(report, dict):
        seal = (report.get("market_regime") or {}).get("seal_rate_pct")
    metrics["seal_rate_pct"] = seal

    raw = classify(metrics)

    # 迟滞的上一状态从已有 regime.json 的 history 取（同日重跑先剔掉今天，
    # 保证 18:37 / 19:22 两趟跑结果一致、不重复计天）。
    existing = load_json(data_dir / "regime.json", {}) or {}
    history = [
        h for h in (existing.get("history") or [])
        if isinstance(h, dict) and h.get("date") and h["date"] < data_date
    ]
    history.sort(key=lambda h: h["date"])
    prev = history[-1] if history else None
    prev_state = prev.get("state") if prev else None
    prev_streak = prev.get("calm_streak") if prev else 0
    if not isinstance(prev_streak, int):
        prev_streak = 0
    state, streak = apply_hysteresis(raw, prev_state, prev_streak)

    history = history[-(HISTORY_KEEP - 1):] + [{
        "date": data_date,
        "state": state,
        "raw_state": raw,
        "brake_factor": BRAKE_FACTORS[state],
        "calm_streak": streak,
    }]
    return {
        "date": data_date,
        "state": state,
        "label": STATE_LABELS[state],
        "reason": _reason_text(state, raw, metrics, degraded),
        "brake_factor": BRAKE_FACTORS[state],
        "raw_state": raw,
        "calm_streak": streak,
        "status": "degraded" if degraded else "ok",
        "metrics": metrics,
        "generated_at": now_cst_iso(),
        "history": history,
    }


def load_brake(data_dir: Path, trade_date: str) -> dict | None:
    """给 position / auction 用的刹车读取：regime.json 存在且与运行日
    之间隔不超过 FRESH_TRADING_GAP 个交易日才生效（长假不算过期，
    春节后首日刹车照常），返回 {state, label, factor, regime_date}；
    缺失/过期/损坏返回 None（调用方按无刹车处理，行为与旧版一致）。"""
    regime = load_json(data_dir / "regime.json")
    if not isinstance(regime, dict):
        return None
    state = regime.get("state")
    regime_date = regime.get("date")
    if state not in BRAKE_FACTORS or not regime_date:
        return None
    missed = trading_days_between(str(regime_date), trade_date)
    if missed is None or missed > FRESH_TRADING_GAP:
        return None
    return {
        "state": state,
        "label": STATE_LABELS[state],
        "factor": BRAKE_FACTORS[state],
        "regime_date": str(regime_date),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="市场状态分类 + 刹车倍数")
    parser.add_argument("--date", default="", help="运行日 YYYY-MM-DD，默认今天（北京时间）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    trade_date = args.date or today_cst()
    try:
        regime = build_regime(data_dir, trade_date)
        if regime is None:
            log.warning("本次无可用数据，保留旧 regime.json（如有）")
            return
        save_json(data_dir / "regime.json", regime)
        log.info(
            "市场状态：%s（%s）刹车×%s，raw=%s，status=%s，数据日 %s",
            regime["label"], regime["state"], regime["brake_factor"],
            regime["raw_state"], regime["status"], regime["date"],
        )
    except Exception as exc:  # noqa: BLE001 - 绝不拖垮选股/重建
        log.warning("市场状态分类失败（不影响其它步骤）：%s", exc)


if __name__ == "__main__":
    main()
