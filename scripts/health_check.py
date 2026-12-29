# -*- coding: utf-8 -*-
"""每日健康检查：AI 轨道一降级当天就报出来。

背景（2026-12-09 蒸馏建议 3）：12-04 的 402 余额耗尽让 AI 轨道停更，
12-08 验收才发现，中间竞价池混了过期选股、研报缺只、AI 简报降级成
规则版，页面上没有任何告警。本脚本每天 19:22 重建里跑，读
latest.json + 当天 5 趟 run 的结论，输出 latest["health"]。

真实数据核实（2026-12-09，线上 latest.json + days 快照）：
  - latest.json 里**没有** `last_date`、`skipped_llm_degraded` 这类字段，
    降级标记要从真实字段推导，见 _check_llm_degraded / _ai_last_date；
  - AI 正常时 ai_brief 是 dict 且 mode="llm"（app.js 只认这个值），
    降级时 mode="rule_fallback"、model=None；纯规则兜底时 ai_brief 是
    字符串 "纯规则选股：AI 复核报告未产出…"（merge_data.py）；
  - 正常日 10 个策略里 9~10 个有 AI 复核表（source="ai"），降级日
    （12-07、12-08）只有 2 个；
  - track_record.history[].track_comparison[] 里的 ai_runs 是累计数，
    且会滞后：12-04 事件只在 12-07 的条目里才体现为 ai_missing_days=1，
    所以 AI 最后日期以 picks 当日数据为准，track 只做佐证；
  - auction.picks_trade_date 正常就是昨天（竞价复核的是昨晚选股），
    所以"池子过期"不能按字面理解成"早于今天"或"比最新选股旧"：
    19:22 时最新选股已经是今天的，拿 09:21 的竞价跟它比会天天误报。
    正确基准是昨天 19:22 时最新鲜的池子（昨天快照的 picks.trade_date）。
    12-09 线上 auction 用的是 12-08 的池子、昨天最新也是 12-08，
    完全正常；12-08 那天 auction 用的却是 12-04 的池子、昨天最新
    是 12-07，这才是过期。

只分两级报：今天有问题 / 连续两天有问题（读最近一次 days 快照里的
health.status 判断连续性；没有快照时当作第一天，不升级）。

本脚本绝不能拖垮 19:22 重建：run 结论 API 不可用时该项写"未知"、
exit 0、记 warning；任何未预料的异常也只记日志、写一份 status="未知"
的 health、exit 0。

用法：
  python scripts/health_check.py --date YYYY-MM-DD [--data-dir docs/data]
      [--runs-json tests/runs-mock.json]
  --runs-json 只用于测试：注入当天 5 趟 run 的结论（GitHub conclusion
  字符串 success / failure / timed_out / cancelled / skipped，
  "missing" 表示当天没找到这趟 run；{"__error__": "..."} 模拟 API 失败）。
  生产环境不传，脚本用 GITHUB_TOKEN 调 GitHub API 查。
"""
from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from datetime import date as date_cls, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from common import (
    load_json,
    now_cst_iso,
    repo_root,
    save_json,
    setup_logging,
    today_cst,
)
from market_regime import FRESH_DAYS as REGIME_FRESH_DAYS

log = setup_logging("health_check")

BEIJING = ZoneInfo("Asia/Shanghai")
WATCHLIST = ["002242", "000625", "600176", "601727"]

# 当天 5 趟 run：key -> workflow 文件名（.github/workflows 下）
RUN_WORKFLOWS = {
    "auction": "auction-check.yml",
    "fill": "auction-fill.yml",
    "intraday": "intraday-check.yml",
    "analysis": "daily-analysis.yml",
    "picks": "daily-picks.yml",
}
RUN_CN = {
    "auction": "09:21 竞价",
    "fill": "09:25 补量",
    "intraday": "14:30 尾盘",
    "analysis": "18:07 研报",
    "picks": "18:37 选股",
}
# 每趟到点后多久才算"该有 run 了"（含看门狗补触发窗口）。
# 健康检查若在凌晨被迟到定时带起来（2026-12-29 05:45 实测），
# 没到点的趟次报"今天没跑"是时点误报，按此表抑制。
RUN_DUE = {
    "auction": (9, 40),
    "fill": (9, 40),
    "intraday": (14, 50),
    "analysis": (18, 30),
    "picks": (19, 0),
}
# 本地产物佐证（API 查不到时只写进 detail，不改变结论）：
# key -> (相对 data_dir 的路径模板，{date} 为当日)
RUN_ARTIFACTS = {
    "auction": "auction/{date}.json",
    "fill": "auction/{date}.json",  # 补量写进同一份 auction 文件的 filled_at
    "intraday": "intraday/{date}.json",
    "analysis": "reports/{date}/dsa.json",
    "picks": "picks/{date}/report.json",
}

STATUS_OK = "正常"
STATUS_PROBLEM = "今天有问题"
STATUS_CONSECUTIVE = "连续两天有问题"
STATUS_UNKNOWN = "未知"


def _as_date(value) -> str | None:
    """是合法 YYYY-MM-DD 就原样返回，否则 None。"""
    if not isinstance(value, str):
        return None
    try:
        date_cls.fromisoformat(value)
    except ValueError:
        return None
    return value


def _is_weekend(trade_date: str) -> bool:
    """trade_date 是周六/周日。周末重建（手动或迟到定时）时多项检查
    按日历日比会误报：AI 最后日期是周五 < 周六、5 趟 run 今天没跑、
    竞价池还是周五的。2026-12-13 凌晨的健康提示就是这么来的，
    一直挂到周一晚上重建才刷新。"""
    try:
        return date_cls.fromisoformat(trade_date).weekday() >= 5
    except ValueError:
        return False


def _last_weekday(trade_date: str) -> str:
    """trade_date 当天或之前最近的工作日（周六→周五，周日→周五）。"""
    try:
        day = date_cls.fromisoformat(trade_date)
    except ValueError:
        return trade_date
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def _prev_weekday(trade_date: str) -> str:
    """trade_date 之前最近的工作日（周一→上周五）。"""
    day = date_cls.fromisoformat(trade_date) - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day.isoformat()


def _ai_last_date_from_picks(picks: dict | None) -> str | None:
    """picks 当日数据推导：有 AI 复核表的那天就是 AI 跑过的最后日期。"""
    if not isinstance(picks, dict):
        return None
    trade_date = _as_date(picks.get("trade_date"))
    if not trade_date:
        return None
    for strat in picks.get("strategies") or []:
        if isinstance(strat, dict) and strat.get("source") == "ai":
            return trade_date
    return None


def _ai_last_date_from_track(track_record: dict | None) -> str | None:
    """track_record 佐证：ai_runs（累计）比上一条目增加的那天，AI 跑过。

    注意它会滞后（12-04 事件只在 12-07 条目里体现），所以只做佐证，
    不单独做判断；最后取 picks / track / 昨天 health 三路的最大值。
    """
    if not isinstance(track_record, dict):
        return None
    history = [h for h in (track_record.get("history") or []) if isinstance(h, dict)]
    history.sort(key=lambda h: str(h.get("date") or ""))
    last_date: str | None = None
    prev: dict[str, int] = {}
    for entry in history:
        entry_date = _as_date(entry.get("date"))
        if not entry_date:
            continue
        current: dict[str, int] = {}
        increased = False
        for comp in entry.get("track_comparison") or []:
            if not isinstance(comp, dict):
                continue
            name = comp.get("strategy")
            runs = comp.get("ai_runs")
            if not name or not isinstance(runs, int):
                continue
            current[str(name)] = runs
            if name not in prev and runs > 0:
                increased = True
            elif name in prev and runs > prev[name]:
                increased = True
        if increased:
            last_date = entry_date
        prev = current
    return last_date


def _prev_snapshot(data_dir: Path, trade_date: str) -> tuple[str | None, dict | None]:
    """最近一次 days 快照（4 天内；覆盖周五→周一）。返回（日期，快照）。"""
    days_dir = data_dir / "days"
    if not days_dir.is_dir():
        return None, None
    try:
        today = date_cls.fromisoformat(trade_date)
    except ValueError:
        return None, None
    candidates = []
    for path in days_dir.glob("*.json"):
        day = _as_date(path.name[: -len(".json")])
        if not day:
            continue
        delta = (today - date_cls.fromisoformat(day)).days
        if 1 <= delta <= 4:
            candidates.append((day, path))
    if not candidates:
        return None, None
    candidates.sort()
    day, path = candidates[-1]
    snapshot = load_json(path) or {}
    return day, snapshot if isinstance(snapshot, dict) else None


def _prev_health(data_dir: Path, trade_date: str) -> dict | None:
    """最近一次 days 快照里的 health（4 天内；覆盖周五→周一）。

    任务说的"昨天"是按交易日理解的：周一的"昨天"是周五，不是周日。
    超过 4 天的快照不认，当作第一天。
    """
    _, snapshot = _prev_snapshot(data_dir, trade_date)
    if not snapshot:
        return None
    health = snapshot.get("health")
    return health if isinstance(health, dict) else None


def _artifact_exists(data_dir: Path, key: str, trade_date: str) -> bool:
    """本地有没有当日产物（只做佐证）。fill 看 auction 文件的 filled_at。"""
    rel = RUN_ARTIFACTS[key].format(date=trade_date)
    path = data_dir / rel
    if not path.is_file():
        return False
    if key == "fill":
        auction = load_json(path) or {}
        return bool(isinstance(auction, dict) and auction.get("filled_at"))
    if key == "picks":
        if path.is_file():
            return True
        return (data_dir / f"picks/{trade_date}/summary.json").is_file()
    return True


def _map_conclusion(conclusion) -> tuple[str, str]:
    """GitHub run conclusion -> （健康检查用状态，备注）。"""
    if conclusion is None:
        return "未找到", "今天没有找到这趟 run（定时可能没触发）"
    mapping = {
        "success": ("成功", ""),
        "skipped": ("成功", "整趟被跳过"),
        "failure": ("失败", ""),
        "timed_out": ("失败", "超时"),
        "startup_failure": ("失败", "启动失败"),
        "cancelled": ("未知", "被取消"),
        "action_required": ("未知", "需人工处理"),
        "stale": ("未知", "结论过期"),
        "neutral": ("未知", "结论中性"),
    }
    return mapping.get(str(conclusion), ("未知", f"结论 {conclusion}"))


def _fetch_runs_from_api(repo: str, branch: str, trade_date: str) -> dict:
    """调 GitHub API 查当天 5 趟 run 的最新结论。任一失败就抛异常，
    调用方把 5 项全降级为"未知"（健康检查本身绝不能因此失败）。"""
    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError("未提供 GITHUB_TOKEN，无法查询 run 结论")
    if "/" not in repo:
        raise RuntimeError(f"GITHUB_REPOSITORY 不合法：{repo!r}")
    results: dict = {}
    for key, workflow_file in RUN_WORKFLOWS.items():
        url = (
            f"https://api.github.com/repos/{repo}/actions/workflows/"
            f"{workflow_file}/runs?per_page=10&branch={branch}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "quant-platform-health-check",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"查询 {workflow_file} 失败：{exc}") from exc
        best = None
        failures_today = 0
        for run in payload.get("workflow_runs") or []:
            if not isinstance(run, dict) or run.get("head_branch") != branch:
                continue
            created = run.get("created_at") or ""
            try:
                created_cst = datetime.fromisoformat(
                    created.replace("Z", "+00:00")
                ).astimezone(BEIJING)
            except ValueError:
                continue
            if created_cst.date().isoformat() != trade_date:
                continue
            if run.get("conclusion") in ("failure", "timed_out", "startup_failure"):
                failures_today += 1
            if best is None or created > str(best.get("created_at") or ""):
                best = run
        if best is None:
            status, detail = "未找到", "今天没有找到这趟 run（定时可能没触发）"
            conclusion = None
        elif best.get("status") != "completed":
            status, detail, conclusion = "未知", "到 19:22 还在跑", best.get("conclusion")
        else:
            status, detail = _map_conclusion(best.get("conclusion"))
            conclusion = best.get("conclusion")
        if failures_today and status == "成功":
            detail = (detail + "；" if detail else "") + f"今天早些时候失败过 {failures_today} 次"
        results[key] = {"status": status, "conclusion": conclusion, "detail": detail}
    return results


def _runs_from_mock(path: Path) -> dict:
    """测试注入：--runs-json 文件。{"__error__": "..."} 模拟 API 失败。"""
    raw = load_json(path)
    if not isinstance(raw, dict):
        raise RuntimeError(f"--runs-json 不是 JSON 对象：{path}")
    if "__error__" in raw:
        raise RuntimeError(f"模拟 API 失败：{raw['__error__']}")
    results: dict = {}
    for key in RUN_WORKFLOWS:
        value = raw.get(key, "missing" if key in raw else None)
        if value == "missing":
            status, detail, conclusion = "未找到", "今天没有找到这趟 run（定时可能没触发）", None
        elif value is None:
            status, detail, conclusion = "未知", "测试注入未提供这趟 run", None
        else:
            status, detail = _map_conclusion(value)
            conclusion = value
        results[key] = {"status": status, "conclusion": conclusion, "detail": detail}
    return results


def _check_ai_track_stale(latest: dict, prev_health: dict | None, trade_date: str) -> dict:
    """AI 轨道是否过期：最后 AI 日期早于今天。"""
    picks = latest.get("picks")
    track = latest.get("track_record")
    candidates = [
        _ai_last_date_from_picks(picks if isinstance(picks, dict) else None),
        _ai_last_date_from_track(track if isinstance(track, dict) else None),
    ]
    if isinstance(prev_health, dict):
        prev_check = prev_health.get("checks") or {}
        prev_ai = prev_check.get("ai_track_stale") or {}
        if isinstance(prev_ai, dict):
            candidates.append(_as_date(prev_ai.get("ai_last_date")))
    dated = [c for c in candidates if c]
    ai_last_date = max(dated) if dated else None
    if ai_last_date is None:
        return {
            "status": STATUS_UNKNOWN,
            "ai_last_date": None,
            "detail": "无 AI 轨道数据（选股与跟踪验收均为空），无法判断",
        }
    if ai_last_date < trade_date:
        try:
            gap = (date_cls.fromisoformat(trade_date) - date_cls.fromisoformat(ai_last_date)).days
        except ValueError:
            gap = 0
        return {
            "status": "有问题",
            "ai_last_date": ai_last_date,
            "detail": f"AI 轨道最后更新 {ai_last_date}（今天 {trade_date}），已停更 {gap} 天",
        }
    return {
        "status": STATUS_OK,
        "ai_last_date": ai_last_date,
        "detail": f"AI 轨道最新：{ai_last_date}",
    }


def _check_llm_degraded(latest: dict) -> dict:
    """是否触发过降级：ai_brief 的 mode 与 AI 复核表数量。

    等价标记（真实数据核实过，仓库里没有 skipped_llm_degraded 字段）：
      - ai_brief 是 dict 且 mode != "llm"（如 rule_fallback，model=None）；
      - ai_brief 是字符串 "纯规则选股：AI 复核报告未产出…"；
      - 有选股策略但一张 AI 复核表都没有（source 全是 rules）。
    picks.stale（数据包过期）只记录、不单独触发——它说的是数据包旧，
    不是 LLM 降级；要不要把它也算成问题，由 W-Tao 定（见 PATCHES.md）。
    """
    picks = latest.get("picks")
    if not isinstance(picks, dict):
        return {
            "status": STATUS_UNKNOWN,
            "mode": None,
            "ai_strategies": None,
            "rules_strategies": None,
            "stale_pack": None,
            "detail": "无选股数据，无法判断",
        }
    brief = picks.get("ai_brief")
    strategies = [s for s in (picks.get("strategies") or []) if isinstance(s, dict)]
    ai_count = sum(1 for s in strategies if s.get("source") == "ai")
    rules_count = sum(1 for s in strategies if s.get("source") == "rules")
    stale_pack = bool(picks.get("stale"))
    if isinstance(brief, dict):
        mode = brief.get("mode")
        model = brief.get("model")
    elif isinstance(brief, str):
        mode = "rule_fallback(字符串)" if brief.startswith("纯规则选股") else "string"
        model = None
    else:
        mode, model = None, None
    degraded = False
    reasons: list[str] = []
    if isinstance(mode, str) and mode.startswith("rule_fallback"):
        degraded = True
        reasons.append("AI 简报已降级为规则版")
    elif mode is not None and mode != "llm":
        degraded = True
        reasons.append(f"AI 简报不是 AI 版（mode={mode}）")
    if strategies and ai_count == 0:
        degraded = True
        reasons.append(f"{len(strategies)} 个策略全是规则表，无 AI 复核")
    if not strategies and mode is None:
        # 一张策略表都没有、简报也没有：不是"正常"，是没数据可判。
        return {
            "status": STATUS_UNKNOWN,
            "mode": mode,
            "ai_strategies": ai_count,
            "rules_strategies": rules_count,
            "stale_pack": stale_pack,
            "detail": "无选股策略数据，无法判断",
        }
    if degraded:
        detail = "；".join(reasons) + f"（AI 复核 {ai_count}/{len(strategies)} 个策略"
        if isinstance(brief, dict) and brief.get("model"):
            detail += f"，模型 {brief['model']}"
        detail += "）"
    else:
        detail = f"AI 复核正常（mode=llm，AI 复核 {ai_count}/{len(strategies)} 个策略"
        if model:
            detail += f"，模型 {model}"
        detail += "）"
    if stale_pack:
        detail += "；注意：数据包过期（stale）"
    return {
        "status": "有问题" if degraded else STATUS_OK,
        "mode": mode,
        "ai_strategies": ai_count,
        "rules_strategies": rules_count,
        "stale_pack": stale_pack,
        "detail": detail,
    }


def _check_reports_missing(latest: dict) -> dict:
    """研报是否缺只：reports 的 key 对照自选股 4 只。"""
    reports = latest.get("reports")
    reports_date = _as_date(latest.get("reports_date"))
    if not isinstance(reports, dict):
        return {
            "status": STATUS_UNKNOWN,
            "missing": list(WATCHLIST),
            "reports_date": reports_date,
            "detail": "无研报数据，4 只自选股均无研报",
        }
    missing = [c for c in WATCHLIST if c not in reports]
    if missing:
        return {
            "status": "有问题",
            "missing": missing,
            "reports_date": reports_date,
            "detail": f"研报缺 {len(missing)} 只：{'、'.join(missing)}",
        }
    detail = "研报齐全：4 只自选股都有"
    if reports_date:
        detail += f"（研报日期 {reports_date}）"
    return {
        "status": STATUS_OK,
        "missing": [],
        "reports_date": reports_date,
        "detail": detail,
    }


def _expected_pool_date(latest: dict, prev_snapshot: dict | None, trade_date: str) -> str | None:
    """09:21 竞价应该用的池子日期 = 昨天 19:22 时最新鲜的选股日期。

    昨天快照的 picks.trade_date 优先（昨天收盘后最新鲜的池子就是它）；
    没有昨天快照时兜底用 track_record 里今天之前最近一次有选股汇总的日期。
    """
    if isinstance(prev_snapshot, dict):
        picks = prev_snapshot.get("picks")
        if isinstance(picks, dict):
            day = _as_date(picks.get("trade_date"))
            if day:
                return day
    track = latest.get("track_record")
    if isinstance(track, dict):
        days = [
            _as_date(h.get("date"))
            for h in (track.get("history") or [])
            if isinstance(h, dict) and _as_date(h.get("date")) and h.get("date") < trade_date
        ]
        days = [d for d in days if d]
        if days:
            return max(days)
    return None


def _check_auction_pool_stale(
    latest: dict, prev_snapshot: dict | None, trade_date: str
) -> dict:
    """池子日期是否过期：竞价用的选股比昨天最新鲜的池子还旧。

    不是字面"早于今天"——正常日子竞价复核的就是昨晚选股，
    picks_trade_date 比今天早一天是正常的（12-09 线上数据即如此）；
    而且 19:22 时最新选股已经是今天的，拿竞价（09:21 的产物）跟
    今天 18:37 的选股比，会天天误报。正确基准是昨天 19:22 时最新
    鲜的池子：12-08 那天竞价用的 12-04 的池子、昨天最新是 12-07，
    这才是过期。
    """
    auction = latest.get("auction")
    pool_date = _as_date((auction or {}).get("picks_trade_date")) if isinstance(auction, dict) else None
    expected = _expected_pool_date(latest, prev_snapshot, trade_date)
    if pool_date is None or expected is None:
        return {
            "status": STATUS_UNKNOWN,
            "picks_trade_date": pool_date,
            "expected_picks_date": expected,
            "detail": "竞价或昨天选股日期缺失，无法判断池子是否过期",
        }
    if pool_date < expected:
        return {
            "status": "有问题",
            "picks_trade_date": pool_date,
            "expected_picks_date": expected,
            "detail": f"竞价池过期：用的是 {pool_date} 的选股，昨天最新是 {expected}",
        }
    return {
        "status": STATUS_OK,
        "picks_trade_date": pool_date,
        "expected_picks_date": expected,
        "detail": f"竞价池最新：用的 {pool_date} 的选股，与昨天最新一致",
    }


def _check_regime_fresh(data_dir: Path, trade_date: str) -> dict:
    """市场状态（regime.json）是否新鲜：market_regime.py 失败时 exit 0
    不拖垮重建，靠这里兜底告警。缺失或停更超过 FRESH_DAYS 天算有问题
    （刹车会静默失效）；单源降级（status=degraded）状态照常产出，
    只在 detail 里注明，不算问题。"""
    regime = load_json(data_dir / "regime.json")
    if not isinstance(regime, dict) or not regime.get("date"):
        return {
            "status": "有问题",
            "regime_date": None,
            "detail": "市场状态文件缺失（regime.json 不存在），刹车未生效",
        }
    regime_date = str(regime["date"])
    try:
        gap = (date_cls.fromisoformat(trade_date) - date_cls.fromisoformat(regime_date)).days
    except ValueError:
        gap = REGIME_FRESH_DAYS + 1
    if gap > REGIME_FRESH_DAYS or gap < 0:
        return {
            "status": "有问题",
            "regime_date": regime_date,
            "detail": f"市场状态停更（最后 {regime_date}，今天 {trade_date}），刹车可能失效",
        }
    detail = f"市场状态最新：{regime_date}（{regime.get('label') or regime.get('state') or ''}）"
    if regime.get("status") == "degraded":
        detail += "，单源降级判定"
    return {"status": STATUS_OK, "regime_date": regime_date, "detail": detail}


def compute(data_dir: Path, trade_date: str, runs_json: str | None, now: datetime | None = None) -> dict:
    """算出 health 段并写进 latest.json。返回 health。"""
    latest_path = data_dir / "latest.json"
    if latest_path.is_file():
        try:
            latest = json.loads(latest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.error("latest.json 损坏（%s），跳过健康检查，不覆盖原文件", exc)
            return {
                "trade_date": trade_date,
                "status": STATUS_UNKNOWN,
                "checks": {},
                "note": "latest.json 损坏，健康检查无法判断。",
                "warnings": [f"latest.json 损坏：{exc}"],
            }
        if not isinstance(latest, dict):
            log.error("latest.json 顶层不是对象，跳过健康检查，不覆盖原文件")
            return {
                "trade_date": trade_date,
                "status": STATUS_UNKNOWN,
                "checks": {},
                "note": "latest.json 格式异常，健康检查无法判断。",
                "warnings": ["latest.json 顶层不是对象"],
            }
    else:
        latest = {}

    _, prev_snapshot = _prev_snapshot(data_dir, trade_date)
    prev_health = _prev_health(data_dir, trade_date)
    prev_status = prev_health.get("status") if isinstance(prev_health, dict) else None

    weekend = _is_weekend(trade_date)
    last_weekday = _last_weekday(trade_date)

    # 时点判断（2026-12-29 修）：健康检查正常在 19:22 重建里跑，但
    # GitHub 迟到定时凌晨也能把它带起来（05:45 实测）。那时今天的
    # 竞价/选股还没到点，拿"今天"当基准必然误报停更/过期/没跑。
    # 只在检查日就是今天时按钟点抑制；查历史日期照旧全查。
    now = now or datetime.now(BEIJING)
    is_today = trade_date == now.date().isoformat()
    minutes = now.hour * 60 + now.minute

    def not_due(key: str) -> bool:
        if not is_today or weekend:
            return False
        due_h, due_m = RUN_DUE[key]
        return minutes < due_h * 60 + due_m

    checks: dict = {}
    # 周末按最近工作日比：AI 最后日期是周五就是正常，不是停更。
    # 工作日选股到点（19:00）之前，AI 最新只能是上一个工作日的，
    # 基准同样退到上一个工作日；真停更昨晚已报过，不重复误报。
    ai_expected = _prev_weekday(trade_date) if not_due("picks") else last_weekday
    checks["ai_track_stale"] = _check_ai_track_stale(latest, prev_health, ai_expected)
    checks["llm_degraded"] = _check_llm_degraded(latest)
    checks["reports_missing"] = _check_reports_missing(latest)
    checks["auction_pool_stale"] = _check_auction_pool_stale(latest, prev_snapshot, trade_date)
    checks["regime_fresh"] = _check_regime_fresh(data_dir, trade_date)

    # 当天 5 趟 run 的结论：API 优先，失败则全写"未知"，不拖垮重建。
    warnings: list[str] = []
    try:
        if runs_json:
            runs = _runs_from_mock(Path(runs_json))
        else:
            repo = os.environ.get("GITHUB_REPOSITORY", "HePazz/quant-platform")
            branch = os.environ.get("GITHUB_REF_NAME", "main")
            runs = _fetch_runs_from_api(repo, branch, trade_date)
    except RuntimeError as exc:
        log.warning("run 结论查不到，5 趟全部记为未知：%s", exc)
        warnings.append(f"run 结论未知（{exc}）")
        runs = {
            key: {"status": STATUS_UNKNOWN, "conclusion": None, "detail": f"查询失败：{exc}"}
            for key in RUN_WORKFLOWS
        }
    for key, entry in runs.items():
        note = "本地有当日产物" if _artifact_exists(data_dir, key, trade_date) else "本地无当日产物"
        entry["detail"] = (entry.get("detail") + "；" + note) if entry.get("detail") else note
    checks["runs"] = runs

    problems: list[str] = []
    unknowns: list[str] = []
    ai = checks["ai_track_stale"]
    if ai["status"] == "有问题":
        problems.append(f"AI 轨道停更（最后 AI 日期 {ai.get('ai_last_date')}）")
    elif ai["status"] == STATUS_UNKNOWN:
        unknowns.append("AI 轨道未知")
    llm = checks["llm_degraded"]
    # 周末看到的降级是周五选股的旧账（周五健康检查已报过），不重复报；
    # 周末手动 force 跑出的新选股降级（picks 日期晚于最近工作日）照报。
    picks_date = _as_date((latest.get("picks") or {}).get("trade_date")) if isinstance(latest.get("picks"), dict) else None
    weekend_old_picks = weekend and (picks_date is None or picks_date <= last_weekday)
    if llm["status"] == "有问题" and not weekend_old_picks:
        problems.append(llm["detail"].split("（")[0])
    elif llm["status"] == STATUS_UNKNOWN:
        unknowns.append("AI 降级未知")
    rep = checks["reports_missing"]
    if rep["status"] == "有问题":
        problems.append(f"研报缺 {len(rep['missing'])} 只：{'、'.join(rep['missing'])}")
    elif rep["status"] == STATUS_UNKNOWN:
        unknowns.append("研报未知")
    pool = checks["auction_pool_stale"]
    # 周末竞价池本来就是周五的，不算过期（工作日已报过的也不重复）。
    # 今天竞价到点前，池子还是昨天的竞价，昨晚已查过，不重复报。
    if pool["status"] == "有问题" and not weekend and not not_due("auction"):
        problems.append(
            f"竞价池过期（用的 {pool.get('picks_trade_date')}，昨天最新 {pool.get('expected_picks_date')}）"
        )
    elif pool["status"] == STATUS_UNKNOWN:
        unknowns.append("竞价池未知")
    regime_check = checks["regime_fresh"]
    if regime_check["status"] == "有问题":
        problems.append(regime_check["detail"].split("（")[0])
    elif regime_check["status"] == STATUS_UNKNOWN:
        unknowns.append("市场状态未知")
    for key, entry in runs.items():
        if entry["status"] == "失败":
            problems.append(f"{RUN_CN[key]}失败")
        elif entry["status"] == "未找到" and not weekend and not not_due(key):
            # 周末本来就不跑这 5 趟，没找到是正常；真跑了且失败照报。
            # 没到点的趟次没找到同样正常（凌晨误报就是这么来的）。
            problems.append(f"{RUN_CN[key]}今天没跑")
        elif entry["status"] == STATUS_UNKNOWN:
            unknowns.append(f"{RUN_CN[key]}未知")

    data_checks_unknown = all(
        checks[k]["status"] == STATUS_UNKNOWN
        for k in ("ai_track_stale", "llm_degraded", "reports_missing", "auction_pool_stale", "regime_fresh")
    )
    if problems:
        status = STATUS_CONSECUTIVE if prev_status in (STATUS_PROBLEM, STATUS_CONSECUTIVE) else STATUS_PROBLEM
        note = "；".join(problems) + "。"
    elif data_checks_unknown:
        status = STATUS_UNKNOWN
        note = "暂无数据，健康检查无法判断。"
    else:
        status = STATUS_OK
        note = "各项检查均正常。"
    if unknowns and status != STATUS_UNKNOWN:
        note += f"（其中未知：{'、'.join(unknowns)}。）"

    health = {
        "trade_date": trade_date,
        "generated_at": now_cst_iso(),
        "status": status,
        "checks": checks,
        "note": note[:200],
        "warnings": warnings,
        "yesterday_status": prev_status,
    }
    latest["health"] = health
    save_json(latest_path, latest)
    log.info("健康检查：%s——%s", status, note)
    return health


def main() -> None:
    parser = argparse.ArgumentParser(description="每日健康检查（写 latest.json 的 health 段）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    parser.add_argument("--runs-json", default="", help="测试注入 run 结论的 JSON 文件")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    trade_date = args.date or today_cst()
    # 健康检查本身绝不能拖垮 19:22 重建：任何异常都只记日志、写一份
    # status="未知" 的 health、exit 0，让后面的 merge_data 照常跑。
    try:
        compute(data_dir, trade_date, args.runs_json or None)
    except Exception as exc:  # noqa: BLE001 - 兜底，见上
        log.error("健康检查异常（不影响重建）：%s", exc, exc_info=True)
        try:
            latest = load_json(data_dir / "latest.json", {}) or {}
            if isinstance(latest, dict):
                latest["health"] = {
                    "trade_date": trade_date,
                    "generated_at": now_cst_iso(),
                    "status": STATUS_UNKNOWN,
                    "checks": {},
                    "note": "健康检查异常，无法判断。",
                    "warnings": [f"健康检查异常：{exc}"],
                    "yesterday_status": None,
                }
                save_json(data_dir / "latest.json", latest)
        except Exception:  # noqa: BLE001 - 写都写不出去时也只记日志
            log.error("连未知状态的 health 也写不出去", exc_info=True)
    raise SystemExit(0)


if __name__ == "__main__":
    main()
