# -*- coding: utf-8 -*-
"""把各 job 的产物合并成前端要读的数据。

输入（由两个每日 job 写到 docs/data/ 下）：
  docs/data/picks/<YYYY-MM-DD>/report.json   AlphaSift daily-report 的 DailyReport JSON
  docs/data/picks/<YYYY-MM-DD>/summary.json  AlphaSift screen 的汇总（report.json 缺失时兜底）
  docs/data/picks/<YYYY-MM-DD>/runs.json     AlphaSift 各策略 ScreenResult 汇总（可选）
  docs/data/reports/<YYYY-MM-DD>/           DSA 的 reports/ 原样拷贝（HTML 为主）
  docs/data/reports/<YYYY-MM-DD>/dsa.json   extract_dsa.py 解析出的结构化研报（可选）

输出：
  docs/data/latest.json    前端首页唯一要读的文件
  docs/data/history.json   日期索引（前端做历史切换用）
  docs/data/days/<YYYY-MM-DD>.json  当日快照归档

合并是幂等的：哪个 job 先跑、哪个后跑，结果一样；没跑的 job 对应段落
就是 null，前端会显示"暂无数据"，不会报错。只有内容真变了才刷新
generated_at / trade_date 并归档快照——失败运行、误跑、空跑不再刷新鲜。

latest.json 的 schema（schema_version=1）：
  {
    "schema_version": 1,
    "generated_at": "2026-11-27T19:15:00+08:00",
    "trade_date": "2026-11-27",
    "sample": false,               # true 表示这是仓库自带的示例数据，还没跑过
    "watchlist": ["002242", ...],  # 当日分析用的自选股（由分析 job 写入）
    "watchlist_names": {"002242": "九阳股份", ...},  # 自选股中文名（研报/选股/行情配出来）
    "intraday": {...},             # 14:30 尾盘检查（没有就是 null）
    "auction": {...},              # 09:21 竞价复核（当天没有文件时保留昨日值，不写 null）
    "picks": {                     # AlphaSift DailyReport 的精简版
      "trade_date": ..., "stale": bool, "ai_brief": "...",
      "market_regime": {...}, "announcement_risks": [...],
      "strategies": [{"strategy": "dual_low", "source": "ai", "picks": [
        {"rank":1,"code":"601997","name":"贵阳银行","final_score":78,
         "screen_score":80,"risk_level":"中","risk_flags":[],
         "industry":"银行","concepts":[],"ranking_reason":"..."}]}]
    },
    "reports": {                   # DSA 结构化研报（有才有）
      "002242": {"code":...,"name":...,"score":null,"advice":"...",
                 "summary":"...","html":"data/reports/2026-11-27/xxx.html"}
    },
    "market": {"review": "...", "data_missing": False},  # 大盘复盘文字；
      # 涨跌家数/成交额没采到时 DSA 会写明数据缺失、但结论句照样下，
      # 这种情况下 data_missing 为 true，前端加一句提示，不改原文。
    "track_record": {...},         # evaluate_track.py 写的结果（T+5/T+10/T+20）
    "position": {...},             # position.py 写的结果（含 brake 刹车段）
    "regime": {...},               # market_regime.py 写的结果（市场状态+刹车倍数）
                                   # picks.skeptic 是挑刺者复核（skeptic_review.py）
    "backtest": {...},             # backtest.py 写的结果
    "factors": {...},              # factors.py 写的结果
  }

用法：
  python scripts/merge_data.py [--date YYYY-MM-DD] [--data-dir docs/data]
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path

from common import load_json, now_cst_iso, repo_root, save_json, setup_logging, today_cst

log = setup_logging("merge_data")

# 大盘复盘是 DSA 模板生成的文字；涨跌家数/成交额没采到时，模板会写明
# 数据缺失（比如“涨跌家数与成交额数据缺失”“成交额0亿元”），但结论句
# 照样下（比如“指数集体飙升”），读起来自相矛盾。DSA 自己的排名也
# 可能标错（比如“概念领跌”里混进正涨幅的）。我们不改上游的文字，
# 只在这些标记出现时记 data_missing，让前端加一句提示。
# 注意：裸的“数据缺失”不能算——复盘里常写“新闻数据缺失”“筹码数据缺失”，
# 那些说的不是涨跌家数/成交额。2026-11-30 就因此误判：宽度数据 4958/524 全，
# 却因一句“新闻数据缺失”挂了提示。“数据缺失”只在同一句提到涨跌家数或
# 成交额时才算；宽度数据文件（market_breadth.json）是 ground truth，
# 当日完整且有上涨家数时直接判不缺。
MARKET_DATA_MISSING_MARKERS = (
    "数据未采集",
    "数据为空",
    "成交额0亿元",
    "上涨0家",
)

_BREADTH_MISSING_RE = re.compile(
    r"(涨跌家数|成交额)[^。\n]{0,30}数据缺失|数据缺失[^。\n]{0,30}(涨跌家数|成交额)"
)


def _market_data_missing(review: str, breadth: dict | None = None) -> bool:
    """复盘文字里有没有“涨跌家数/成交额没采到”的标记。"""
    # 宽度数据文件是 ground truth：当日完整且有上涨家数，就不缺。
    if isinstance(breadth, dict) and breadth.get("complete") and (breadth.get("up_count") or 0) > 0:
        return False
    text = review or ""
    if any(m in text for m in MARKET_DATA_MISSING_MARKERS):
        return True
    return bool(_BREADTH_MISSING_RE.search(text))

def _has_new_content(latest: dict, baseline: dict) -> bool:
    """本次 merge 是否真有新内容：任一段落有了非空的新值（和基线不一样），
    就算有。段落被清空（变成 null，比如新的一天还没跑出竞价/尾盘记录）
    不算新内容——那只是“今天还没数据”，不是“今天有了新数据”。"""
    for k, v in latest.items():
        if k in ("generated_at", "trade_date", "schema_version", "sample"):
            continue
        if v is None:
            continue
        if v != baseline.get(k):
            return True
    return False


def _last_snapshot(data_dir: Path, trade_date: str) -> dict:
    """最近一次归档的当日快照：今天的优先，没有就取最近的更早日期。
    没有任何快照时返回 {}（当天第一次 merge，一定算有新内容）。
    注意不能拿磁盘上的 latest.json 当基线——19:22 重建那趟，
    evaluate_track / position / backtest 在 merge 之前就已经把新段落
    直接写进 latest.json 了，拿文件当基线会漏掉它们。"""
    days_dir = data_dir / "days"
    if not days_dir.is_dir():
        return {}
    names = sorted(p.name for p in days_dir.glob("*.json"))
    earlier = [n for n in names if n <= f"{trade_date}.json"]
    if not earlier:
        return {}
    return load_json(days_dir / earlier[-1]) or {}


def _pick_fields(pick: dict) -> dict:
    """只留前端要显示的字段，多余的扔掉，文件小一点。"""
    return {
        "rank": pick.get("rank"),
        "code": str(pick.get("code", "")).strip(),
        "name": pick.get("name", ""),
        "final_score": pick.get("final_score"),
        "screen_score": pick.get("screen_score"),
        "risk_level": pick.get("risk_level", ""),
        "risk_flags": pick.get("risk_flags") or [],
        "industry": pick.get("industry", ""),
        "concepts": pick.get("concepts") or [],
        "ranking_reason": pick.get("ranking_reason", ""),
        "llm_ranked": bool(pick.get("llm_ranked")),
    }


def _summarise_picks(report: dict | None) -> dict | None:
    """把 AlphaSift DailyReport 精简成前端要的形状。

    report.json 里同一策略会出现两次：llm_ranked=False 是纯规则筛选，
    llm_ranked=True 是 AI 复核过的（LLM 重排）。两张表标题中文名相同、
    分数不同，不标出来前端根本分不清，所以每条策略记一个 source
    字段（"ai" / "rules"），前端按它标“AI 复核 / 规则筛选”。
    注意：pick 自己的 llm_ranked 在 report.json 里没有，两张表都
    是 False，不能用来区分——只能看策略这一层的 llm_ranked。"""
    if not isinstance(report, dict):
        return None
    strategies = []
    for strat in report.get("strategies") or []:
        if not isinstance(strat, dict):
            continue
        picks = [_pick_fields(p) for p in (strat.get("picks") or []) if isinstance(p, dict)]
        strategies.append(
            {
                "strategy": strat.get("strategy", ""),
                "market": strat.get("market", "cn"),
                "source": "ai" if strat.get("llm_ranked") else "rules",
                "picks": picks,
            }
        )
    return {
        "trade_date": report.get("trade_date") or report.get("expected_trade_date"),
        "stale": bool(report.get("pack_is_stale")),
        "stale_reason": report.get("stale_reason", ""),
        "ai_brief": report.get("ai_brief", ""),
        "market_regime": report.get("market_regime") or {},
        "announcement_risks": report.get("announcement_risks") or [],
        "strategies": strategies,
    }


# 策略中文名与选股逻辑短语（取自上游 AlphaSift strategies/README.md 的官方名称与说明；
# 前端 app.js 里也有一份同样的中文名映射，改名时两处一起改）。
STRATEGY_CN = {
    "balanced_alpha": "均衡多因子",
    "blue_chip_income": "蓝筹收益质量",
    "capital_heat": "资金热度",
    "dual_low": "双低选股",
    "low_volatility_quality": "低波质量",
    "momentum_quality": "趋势质量",
    "oversold_reversal": "超跌反转",
    "quality_value": "稳健价值",
    "shrink_pullback": "缩量回踩",
    "volume_breakout": "放量突破",
}
STRATEGY_PHRASE = {
    "balanced_alpha": "多因子综合",
    "blue_chip_income": "蓝筹红利",
    "capital_heat": "资金活跃",
    "dual_low": "低 PE + 低 PB",
    "low_volatility_quality": "低波防守",
    "momentum_quality": "趋势 + 质量",
    "oversold_reversal": "超跌修复",
    "quality_value": "估值合理",
    "shrink_pullback": "均线回踩",
    "volume_breakout": "放量突破",
}


def _rule_risk_level(pe) -> str:
    """纯规则兜底的风险等级：只按 PE 定，简单透明。
    PE>=50 高；30-50 中高；15-30 中；<15 低；缺 PE 默认中。
    有 AI 复核（report.json）时不用它，AI 的 risk_level 优先。"""
    try:
        pe = float(pe)
    except (TypeError, ValueError):
        return "中"
    if pe >= 50:
        return "高"
    if pe >= 30:
        return "中高"
    if pe >= 15:
        return "中"
    return "低"


def _rule_reason(strategy: str, score, pe, pb) -> str:
    """纯规则兜底的入选理由：只写能从数据里直接算出来的东西——
    策略逻辑短语 + 综合评分 + PE/PB，不编基本面结论。
    有 AI 复核（report.json）时不用它，AI 的 ranking_reason 优先。"""
    phrase = STRATEGY_PHRASE.get(strategy) or STRATEGY_CN.get(strategy) or strategy
    score_s = f"{score:.2f}" if isinstance(score, (int, float)) else "—"
    text = f"{phrase}，综合评分 {score_s} 分"
    vals = []
    try:
        vals.append(f"PE {float(pe):.1f}")
    except (TypeError, ValueError):
        pass
    try:
        vals.append(f"PB {float(pb):.2f}")
    except (TypeError, ValueError):
        pass
    if vals:
        text += "；" + "，".join(vals)
    return text


def _quote_names(codes: list[str]) -> dict[str, str]:
    """从行情拉自选股的中文名（兜底用：研报/选股里没有名字时才调）。

    先试新浪（快），不行再试腾讯。两个返回的都是 GBK 编码：
    新浪 `hq_str_sz002242="九阳股份,42.82,..."`，名字是逗号前第一段；
    腾讯 `v_sz002242="51~九阳股份~002242~..."`，名字是 ~ 分隔的第 2 段。
    拉不到或解析失败就返回空，不让合并炸掉。"""
    missing = [c for c in codes if c]
    if not missing:
        return {}
    prefixed_sina = ",".join(("sh" if c.startswith("6") else "sz") + c for c in missing)
    out: dict[str, str] = {}
    try:
        req = urllib.request.Request(
            f"https://hq.sinajs.cn/list={prefixed_sina}",
            headers={"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("gbk", errors="ignore")
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("var hq_str_") or "=" not in line:
                continue
            key = line.split("=", 1)[0].removeprefix("var hq_str_").strip()
            body = line.split("=", 1)[1].strip().strip('";')
            parts = body.split(",")
            if len(parts) >= 1 and parts[0] and key[2:] in missing:
                out[key[2:]] = parts[0]
    except Exception as exc:  # noqa: BLE001 - 新浪不行就试腾讯
        log.warning("拉新浪行情取中文名失败：%s", exc)
    still = [c for c in missing if c not in out]
    if not still:
        return out
    prefixed_tencent = ",".join(("sh" if c.startswith("6") else "sz") + c for c in still)
    try:
        req = urllib.request.Request(
            f"https://qt.gtimg.cn/q={prefixed_tencent}",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode("gbk", errors="ignore")
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("v_") or "=" not in line:
                continue
            body = line.split("=", 1)[1].strip().strip('";')
            parts = body.split("~")
            if len(parts) >= 3 and parts[1] and parts[2] in still:
                out[parts[2]] = parts[1]
    except Exception as exc:  # noqa: BLE001 - 行情拉不到就留空，前端只显示代码
        log.warning("拉腾讯行情取中文名失败：%s", exc)
    return out


def _resolve_watchlist_names(latest: dict, codes: list[str]) -> dict[str, str]:
    """给自选股代码配中文名：先找研报和选股里已有的名字，
    找不到的再去腾讯行情拉。拉不到的留空，前端只显示代码。"""
    names: dict[str, str] = {}
    for rep in (latest.get("reports") or {}).values():
        if isinstance(rep, dict) and rep.get("code") and rep.get("name"):
            names[str(rep["code"])] = str(rep["name"])
    for strat in ((latest.get("picks") or {}).get("strategies") or []):
        for p in (strat.get("picks") or []):
            if isinstance(p, dict) and p.get("code") and p.get("name"):
                names.setdefault(str(p["code"]), str(p["name"]))
    missing = [c for c in codes if c not in names]
    if missing:
        names.update(_quote_names(missing))
    return {c: names[c] for c in codes if c in names}


def _summarise_summary(summary: dict | None, trade_date_fallback: str) -> dict | None:
    """report.json 缺失时的兜底：把 AlphaSift screen 的 summary.json
    映射成和 _summarise_picks 一样的形状。

    summary.json 的结构（AlphaSift 实际写出的）：
      latest.cn[]：每项是一次策略运行，含 strategy / market / date /
        llm_ranked / picks[]；每个 pick 只有 rank / code / name /
        industry / price / pe_ratio / pb_ratio / final_score，没有
        screen_score / risk_level / risk_flags / concepts / ranking_reason。
    其中 risk_level / ranking_reason 不留空，改按规则版填：
    风险只按 PE 定（见 _rule_risk_level），理由只写策略逻辑 + 评分 +
    PE/PB（见 _rule_reason）。report.json 一回来（AI 复核产出），
    merge 优先读它，AI 的值会把规则版覆盖掉。
    trade_date 优先取各 run 的 date（都一样，如 2026-11-26），取不到
    再用 --date 参数。summary 里没有 ai_brief / market_regime /
    announcement_risks：没有 AI 复核时 ai_brief 写一句原因说明，
    前端照常显示，其余两项留空。"""
    if not isinstance(summary, dict):
        return None
    latest = summary.get("latest") or {}
    runs = [r for r in (latest.get("cn") or []) if isinstance(r, dict)]
    if not runs:
        return None
    strategies = []
    trade_date = None
    for run in runs:
        if not trade_date:
            trade_date = run.get("date") or None
        llm = bool(run.get("llm_ranked"))
        picks = []
        for p in (run.get("picks") or []):
            if not isinstance(p, dict):
                continue
            f = _pick_fields(
                {
                    "rank": p.get("rank"),
                    "code": p.get("code"),
                    "name": p.get("name"),
                    "final_score": p.get("final_score"),
                    "industry": p.get("industry"),
                    "llm_ranked": llm,
                }
            )
            # summary.json 里没有 risk_level / ranking_reason，按规则版填，
            # 不留空；AI 复核的 report.json 回来后走另一条路，会覆盖这里。
            if not f["risk_level"]:
                f["risk_level"] = _rule_risk_level(p.get("pe_ratio"))
            if not f["ranking_reason"]:
                f["ranking_reason"] = _rule_reason(
                    run.get("strategy", ""),
                    f["final_score"],
                    p.get("pe_ratio"),
                    p.get("pb_ratio"),
                )
            picks.append(f)
        strategies.append(
            {
                "strategy": run.get("strategy", ""),
                "market": run.get("market", "cn"),
                # 和 _summarise_picks 一样：llm_ranked 的那次运行是 AI 排过的表，
                # 没排过的是纯规则表；前端按 source 标“AI 复核 / 规则筛选”。
                "source": "ai" if llm else "rules",
                "picks": picks,
            }
        )
    if not strategies:
        return None
    artifacts = summary.get("artifacts") or {}
    reason = (artifacts.get("report") or {}).get("reason", "")
    # summary 路径只在没有 report.json 时走，说明 AI 复核报告没产出，
    # 简报必须写规则版原因，不能留空：llm_ranked 只表示筛选时 LLM
    # 排过部分策略，它不产出简报和理由（今晚 6/16 个策略 llm_ranked
    # 为真，ai_brief 却留空，就是这个条件写错了）。
    ai_brief = "纯规则选股：AI 复核报告未产出"
    if reason == "cn_daily_pack_unavailable":
        ai_brief += "（每日数据包不可用）。"
    else:
        ai_brief += "。"
    ai_brief += "风险与入选理由为规则版，AI 复核后会被覆盖。"
    return {
        "trade_date": trade_date or trade_date_fallback,
        "stale": False,
        "stale_reason": "",
        "ai_brief": ai_brief,
        "market_regime": {},
        "announcement_risks": [],
        "strategies": strategies,
    }


def merge(data_dir: Path, trade_date: str) -> tuple[dict, bool]:
    """合并当日产物，返回 (latest.json 的内容, 本次是否有新内容)。

    不含 track/position 等段落，那些段落由各自的脚本原地更新——merge 只负责
    picks/reports/market/watchlist，绝不覆盖别的脚本已经写好的段落。
    是否有新内容是拿合并结果和上一次归档快照比出来的：内容没变就不刷新
    trade_date / generated_at，main() 也不归档快照——失败运行、误跑、空跑
    不再让 latest.json 看起来新鲜。"""
    picks_dir = data_dir / "picks" / trade_date
    reports_dir = data_dir / "reports" / trade_date

    latest_path = data_dir / "latest.json"
    latest = load_json(latest_path, {}) or {}
    if not isinstance(latest, dict):
        latest = {}

    # 基线：上一次归档的快照（今天的优先，否则最近的更早日期）。
    # 本次 merge 的结果和它比：内容变了才算有新产物。
    baseline = _last_snapshot(data_dir, trade_date)

    # --- AlphaSift 选股 ---
    # 优先 report.json（daily-report 的 DailyReport，带 AI 复核）；
    # 它缺失时（比如每日数据包不可用导致 daily-report 没跑出来）
    # 兜底读 summary.json（screen 的汇总，纯规则打分）。
    report = load_json(picks_dir / "report.json")
    picks = _summarise_picks(report)
    if picks is None:
        summary = load_json(picks_dir / "summary.json")
        picks = _summarise_summary(summary, trade_date)
        if picks is not None:
            log.info(
                "选股无 report.json，改用 summary.json：%s，%d 个策略",
                trade_date,
                len(picks["strategies"]),
            )
    if picks is not None:
        latest["picks"] = picks
        log.info("已并入选股：%s，%d 个策略", trade_date, len(picks["strategies"]))
    else:
        log.info("当日无选股产物（%s），保留旧值", picks_dir)

    # --- 挑刺者复核（skeptic_review.py 写 skeptic.json）---
    # 日期与选股 trade_date 对得上才挂进 picks.skeptic，防旧挑刺挂在
    # 新选股上；对不上或文件缺失就摘掉旧的。status 非 ok 也照挂，
    # 前端只在 status=ok 时显示。
    skeptic = load_json(data_dir / "skeptic.json")
    picks_now = latest.get("picks")
    if isinstance(picks_now, dict):
        if (
            isinstance(skeptic, dict)
            and skeptic.get("date")
            and skeptic.get("date") == picks_now.get("trade_date")
        ):
            picks_now["skeptic"] = skeptic
        else:
            picks_now.pop("skeptic", None)

    # 宽度数据文件（DSA 爬虫写）是判断涨跌家数/成交额是否缺失的 ground truth；
    # 日期对不上（陈旧）时不认，退回文字标记判断。
    breadth = load_json(data_dir / "market_breadth.json")
    if not isinstance(breadth, dict) or breadth.get("date") != trade_date:
        breadth = None

    # --- DSA 研报 ---
    dsa = load_json(reports_dir / "dsa.json")
    if isinstance(dsa, dict) and dsa.get("reports"):
        latest["reports"] = dsa["reports"]
        # 研报的实际日期就是这次并入的 dsa.json 所在的日期；周末没有新
        # dsa.json 时沿用旧研报，reports_date 也沿用旧值，前端标题不再
        # 拿当日 trade_date 充数（11-29 标题写 11-29、报告却是 11-28 的）。
        latest["reports_date"] = trade_date
        if dsa.get("watchlist"):
            latest["watchlist"] = dsa["watchlist"]
        if dsa.get("market_review"):
            latest["market"] = {
                "review": dsa["market_review"],
                "data_missing": _market_data_missing(dsa["market_review"], breadth),
            }
        log.info("已并入研报：%d 只", len(dsa["reports"]))
    else:
        # 没解析出结构化数据，但 HTML 报告可能在：给前端留一个目录提示
        htmls = sorted(p.name for p in reports_dir.glob("*.html")) if reports_dir.is_dir() else []
        if htmls and not latest.get("reports"):
            latest["reports"] = {}
            log.info("研报只有 HTML（%d 个），未解析结构化数据", len(htmls))
        else:
            log.info("当日无研报产物（%s），保留旧值", reports_dir)

    # 当日没有新 dsa.json 时沿用旧的大盘复盘：旧数据没有 data_missing 字段，
    # 在这里补算一次，否则周末（无新研报）那条提示永远出不来。
    market = latest.get("market")
    if isinstance(market, dict) and market.get("review") and "data_missing" not in market:
        market["data_missing"] = _market_data_missing(market["review"], breadth)

    # 研报沿用旧值时 reports_date 也要沿用；老数据没有这个字段时从报告
    # 链接里反推（data/reports/<日期>/<代码>.html），推不出来就留空，
    # 前端回退到当日 trade_date。
    if latest.get("reports") and not latest.get("reports_date"):
        for _r in (latest.get("reports") or {}).values():
            _m = re.search(r"data/reports/(\d{4}-\d{2}-\d{2})/", (_r or {}).get("html") or "")
            if _m:
                latest["reports_date"] = _m.group(1)
                break

    # --- 尾盘检查 / 竞价复核（当日有才并入）---
    intra = load_json(data_dir / "intraday" / f"{trade_date}.json")
    latest["intraday"] = intra if isinstance(intra, dict) else None
    auction = load_json(data_dir / "auction" / f"{trade_date}.json")
    if isinstance(auction, dict):
        latest["auction"] = auction
    else:
        # 当天无竞价文件时保留昨日值，不要写 null——否则连昨天的展示
        # 也一起清掉（2026-12-04：09:21 复核崩了没出文件，补量空跑
        # 调 merge 后 latest.json 的 auction 被写成 null）。和上面选股/
        # 研报缺失时保留旧值的做法一致。
        log.info("当日无竞价复核文件（%s），保留旧值", data_dir / "auction" / f"{trade_date}.json")

    # --- 市场状态（market_regime.py 写 regime.json）---
    # 独立段 latest.regime（平稳/震荡/紧张/暴跌 + 刹车倍数），不要和
    # picks.market_regime（上游 AlphaSift 的情绪统计）混。history 不进
    # latest.json（文件已经够大），只留在 regime.json。文件缺失时不写
    # 这一段，行为与旧版一致。
    regime = load_json(data_dir / "regime.json")
    if isinstance(regime, dict) and regime.get("state"):
        latest["regime"] = {k: v for k, v in regime.items() if k != "history"}

    # --- 自选股中文名 ---
    # watchlist 是代码数组（上面由 dsa.watchlist 写入，或保留旧值）；
    # watchlist_names 是给前端显示用的代码→中文名，来源是研报/选股，
    # 都没有的去腾讯行情拉。拉不到的留空，前端只显示代码。
    codes = [str(c) for c in (latest.get("watchlist") or []) if c]
    if codes:
        latest["watchlist_names"] = _resolve_watchlist_names(latest, codes)
        log.info("已配自选股中文名：%d 只", len(latest["watchlist_names"]))

    latest["schema_version"] = 1
    latest["sample"] = False
    # 只有内容真变了才刷新 trade_date / generated_at：失败运行、
    # 误跑、空跑不再让 latest.json 看起来新鲜（2026-12-01 中午两次
    # 失败选股运行只改了一行 generated_at，就是这个毛病）。
    changed = _has_new_content(latest, baseline)
    if changed:
        latest["trade_date"] = trade_date
        latest["generated_at"] = now_cst_iso()
        log.info("本次有新内容，刷新 trade_date/generated_at")
    else:
        # 首次运行（文件里还没有这两个字段）才补一个，避免写出缺字段的文件；
        # 已有旧值时保持不动——失败运行不再刷新鲜。
        latest.setdefault("trade_date", trade_date)
        latest.setdefault("generated_at", now_cst_iso())
        log.info("本次无新内容，trade_date/generated_at 保持旧值")
    return latest, changed


def update_history(data_dir: Path, latest: dict) -> None:
    """把当日快照归档，并更新日期索引。"""
    trade_date = latest["trade_date"]
    days_dir = data_dir / "days"
    save_json(days_dir / f"{trade_date}.json", latest)
    history = load_json(data_dir / "history.json", {}) or {}
    entries = history.get("dates") or []
    if trade_date not in entries:
        entries.append(trade_date)
    history["dates"] = sorted(entries)
    history["latest"] = trade_date
    history["updated_at"] = now_cst_iso()
    save_json(data_dir / "history.json", history)


def main() -> None:
    parser = argparse.ArgumentParser(description="合并当日产物为前端数据")
    parser.add_argument("--date", default="", help="交易日 YYYY-MM-DD，默认今天（北京时间）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    trade_date = args.date or today_cst()

    latest, changed = merge(data_dir, trade_date)
    save_json(data_dir / "latest.json", latest)
    if changed:
        update_history(data_dir, latest)
    else:
        log.info("本次无新内容，不归档快照")
    log.info("已写 %s（trade_date=%s）", data_dir / "latest.json", latest["trade_date"])


if __name__ == "__main__":
    main()
