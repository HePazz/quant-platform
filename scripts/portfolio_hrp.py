# -*- coding: utf-8 -*-
"""组合层：分层风险平价 HRP（建议 6，试验中）。

只用协方差矩阵、不用收益预测（Lopez de Prado 2016 的 HRP）：
日收益矩阵 -> Ledoit-Wolf 收缩协方差 -> 相关性分层聚类 -> 递归二分，
按各簇方差倒数分权重。skfolio 实现。

输入：自选股（latest.json 的 watchlist，正常是 002242 / 000625 /
600176 / 601727）+ 当日入选股（latest.json 的 picks 段；为空时回落
读 docs/data/picks/<当日>/report.json 或 summary.json）。
日收益：过去 60 个交易日的收盘价算日收益，收盘价优先走东财 push2his
日线（前复权，klt=101，fqt=1），标准库 urllib 直调，不装 AkShare
（AkShare 的 stock_zh_a_hist 底层也是东财，且要多装 pandas 等一整套；
push2his 已够用，见 PATCHES.md 的选型说明）。东财失败时单只改走
新浪日线备用（getKLineData，不复权——只在东财失败时用，不和东财
前复权序列混进同一只的缓存：缓存分东财 / 新浪两个桶，见 compute）。

Fail-soft 是本脚本的第一要求（19:22 重建绝不能被它拖垮）：
  - 行情抓不到 / 抓不全 / skfolio 没装上 / 拟合抛错，全部写
    hrp 段（weights 为 null + note 写清原因），exit 0，绝不抛错；
  - 只有命令行参数本身非法时才非零退出。
  - 单只权重封顶 25%（skfolio 的 max_weights 原生约束；不到 4 只时
    封顶自动放宽到 1/n，否则权重和凑不够 1——5% 的封顶在篮子占比
    口径下根本不可行，见 PATCHES.md）。

权重是“组合内占比”（篮子里各占百分之几），不是账户仓位：
半凯利（position.py）是逐只占账户比例、单只 <5%、单笔 ≤2% 封顶，
两者口径不同，不能直接对比、不能相加。权重只是建议，绝不自动交易。

缓存：docs/data/hrp_cache.json（随 docs/data 一起提交）：
  - closes：{code: {date: close}}，东财抓回来的收盘价并进去，
    只留最近 120 天；closes_sina：同一结构，只放新浪备用抓回来的
    （不复权，和东财桶分开，绝不混进同一只的序列里）；
    抓失败时只要对应桶的缓存里还有够用的数据就用缓存算，
    note 写明数据截至哪天；
  - result：当天已算好的 hrp 段；同一天、同一批代码、同一 lookback
    时直接复用，不重抓、不重算。

用法：
  python scripts/portfolio_hrp.py --data-dir docs/data [--date YYYY-MM-DD]
      [--lookback 60]
  调试用（不进工作流）：
      --codes 002242,600176     只对这几只算（跳过 picks 读取）
      --returns-file tests/returns.json
                                直接用文件里的 {code: {date: close}} 当收盘价，
                                不走网络（给测试用）
  测试钩子（环境变量）：QP_HRP_KLINE_BASE 可改 kline 接口根地址，
  断网测试时指到不可达地址即可验证 fail-soft。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from common import load_json, repo_root, save_json, setup_logging, today_cst

log = setup_logging("portfolio_hrp")

# 自选股 4 只（2026-11-27 定，不许动）。只在 latest.json 里完全没有
# watchlist 时当兜底用；正常走 latest.json 的 watchlist。
WATCHLIST_FALLBACK = ["002242", "000625", "600176", "601727"]

LOOKBACK_DEFAULT = 60          # 目标：过去 60 个交易日
MIN_COMMON_DAYS = 30           # 公共交易日少于 30 天就不算（样本太少）
MAX_WEIGHT = 0.25              # 单只权重封顶 25%（篮子内占比口径）
FETCH_CALENDAR_DAYS = 110      # 抓 110 个自然日 ≈ 75 个交易日，留对齐余量
CACHE_KEEP_DAYS = 120          # 缓存里收盘价只留最近 120 天
STALE_DAYS = 7                 # 某只最新收盘价超过 7 天算过期，剔除
KLINE_TIMEOUT = 15             # 单次请求超时（秒）
KLINE_ATTEMPTS = 3             # 每只最多试 3 次
KLINE_BASE_DEFAULT = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
SINA_BASE_DEFAULT = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
SINA_TIMEOUT = 15             # 新浪单次请求超时（秒）
SINA_ATTEMPTS = 2             # 新浪每只最多试 2 次（备用，别拖时间）
SINA_DATALEN = 120            # 新浪每次取最近 120 根日线（够 110 天窗口）

HRP_NOTE_PREFIX = (
    "试验中：HRP 权重是组合内占比（篮子里各占百分之几），不是账户仓位；"
    "半凯利（仓位页另一张卡）是逐只占账户比例、单只 <5%、单笔 ≤2% 封顶，"
    "两者口径不同，不能直接对比、不能相加。只用过去收益的协方差、"
    "不预测收益；权重只是建议，绝不自动交易。"
)


def _kline_base() -> str:
    """kline 接口根地址；QP_HRP_KLINE_BASE 只给测试改（断网演练用）。"""
    return os.environ.get("QP_HRP_KLINE_BASE", KLINE_BASE_DEFAULT)


def _secid(code: str) -> str:
    return ("1." if code.startswith("6") else "0.") + code


def fetch_closes(code: str, beg: str, end: str) -> dict[str, float] | None:
    """抓一只的日收盘价 {date: close}；3 次都失败返回 None（不抛错）。

    东财 push2his 实测（2026-12-09 本机）：沪深都能通，但会间歇性
    RemoteDisconnected（约一半请求要重试），所以必须重试 + 单只失败
    不影响其它只。klines 每行：日期,开,收,高,低,量,额,...，取第 3 列。
    """
    query = urllib.parse.urlencode(
        {
            "secid": _secid(code),
            "klt": "101",  # 日线
            "fqt": "1",    # 前复权
            "beg": beg,
            "end": end,
            "fields1": "f1,f2,f3,f4,f5",
            "fields2": "f51,f52,f53,f54,f55,f56,f57",
        }
    )
    url = _kline_base() + "?" + query
    last_exc: Exception | None = None
    for attempt in range(1, KLINE_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=KLINE_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            klines = (data.get("data") or {}).get("klines") or []
            out: dict[str, float] = {}
            for line in klines:
                parts = str(line).split(",")
                if len(parts) < 3:
                    continue
                try:
                    close = float(parts[2])
                except ValueError:
                    continue
                if close > 0:
                    out[parts[0]] = close
            if out:
                return out
            log.warning("东财 kline %s 返回空（第 %d 次）", code, attempt)
            return None  # 接口通了但没数据，重试也没用
        except Exception as exc:  # noqa: BLE001 - 任何抓取失败都重试/记 None
            last_exc = exc
            log.warning("抓 %s 日线失败（第 %d/%d 次）：%s", code, attempt, KLINE_ATTEMPTS, exc)
            if attempt < KLINE_ATTEMPTS:
                time.sleep(2 * attempt)
    log.warning("抓 %s 日线 3 次全失败：%s", code, last_exc)
    return None


def _sina_base() -> str:
    """新浪日线接口根地址；QP_HRP_SINA_BASE 只给测试改（断网演练用）。"""
    return os.environ.get("QP_HRP_SINA_BASE", SINA_BASE_DEFAULT)


def _sina_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def fetch_closes_sina(code: str, beg: str, end: str) -> dict[str, float] | None:
    """新浪日线备用：getKLineData，scale=240 日线，取最近 120 根再按
    beg~end 过滤；返回 {date: close}，失败返回 None（不抛错）。

    注意：这口返回的收盘价是不复权的，只在东财失败时备用；调用方
    必须把它放进新浪缓存桶（closes_sina），绝不能和东财前复权序列
    混进同一只股票的缓存——混了会在交界日造出一个假收益，直接污染
    协方差。2026-12-09 本机实测：money.finance.sina.com.cn 能通，
    hq.sinajs.cn 403 也能照常用这口。
    """
    query = urllib.parse.urlencode(
        {
            "symbol": _sina_symbol(code),
            "scale": "240",  # 日线
            "ma": "no",
            "datalen": str(SINA_DATALEN),
        }
    )
    url = _sina_base() + "?" + query
    last_exc: Exception | None = None
    for attempt in range(1, SINA_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=SINA_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict):
                # 报错时新浪有时回 {"error": ...} 之类的对象
                log.warning("新浪 kline %s 返回非列表（第 %d 次）：%s", code, attempt, str(data)[:80])
                return None
            out: dict[str, float] = {}
            for row in data or []:
                if not isinstance(row, dict):
                    continue
                day = str(row.get("day") or "")
                try:
                    close = float(row.get("close") or 0)
                except (TypeError, ValueError):
                    continue
                if day and beg <= day <= end and close > 0:
                    out[day] = close
            if out:
                return out
            log.warning("新浪 kline %s 返回空（第 %d 次）", code, attempt)
            return None  # 接口通了但没数据，重试也没用
        except Exception as exc:  # noqa: BLE001 - 任何抓取失败都重试/记 None
            last_exc = exc
            log.warning("新浪抓 %s 日线失败（第 %d/%d 次）：%s", code, attempt, SINA_ATTEMPTS, exc)
            if attempt < SINA_ATTEMPTS:
                time.sleep(2 * attempt)
    log.warning("新浪抓 %s 日线 %d 次全失败：%s", code, SINA_ATTEMPTS, last_exc)
    return None


def _load_universe(data_dir: Path, trade_date: str, codes_override: list[str] | None) -> tuple[list[str], str]:
    """篮子 = 自选股 + 当日入选股（去重）。返回（代码列表，入选股日期）。"""
    if codes_override:
        return codes_override, trade_date
    latest = load_json(data_dir / "latest.json", {}) or {}
    watchlist = [str(c).strip() for c in (latest.get("watchlist") or []) if str(c).strip()]
    if not watchlist:
        watchlist = list(WATCHLIST_FALLBACK)
        log.warning("latest.json 里没有 watchlist，用 4 只自选股兜底")
    picks_date = ""
    picks_codes: list[str] = []
    picks = (latest.get("picks") or {}) if isinstance(latest.get("picks"), dict) else {}
    if picks.get("strategies"):
        picks_date = str(picks.get("trade_date") or "")
        for strat in picks.get("strategies") or []:
            for p in (strat or {}).get("picks") or []:
                if isinstance(p, dict) and p.get("code"):
                    picks_codes.append(str(p["code"]).strip())
    if not picks_codes:
        # latest.json 里还没当日选股：直接读当日的 report.json / summary.json
        #（和 merge_data.py 同一个回落顺序：report 优先，summary 兜底）。
        report = load_json(data_dir / "picks" / trade_date / "report.json")
        if isinstance(report, dict):
            picks_date = str(report.get("trade_date") or trade_date)
            for strat in report.get("strategies") or []:
                for p in (strat or {}).get("picks") or []:
                    if isinstance(p, dict) and p.get("code"):
                        picks_codes.append(str(p["code"]).strip())
        if not picks_codes:
            summary = load_json(data_dir / "picks" / trade_date / "summary.json")
            if isinstance(summary, dict):
                for run in ((summary.get("latest") or {}).get("cn") or []):
                    if isinstance(run, dict):
                        picks_date = str(run.get("date") or picks_date or trade_date)
                        for p in run.get("picks") or []:
                            if isinstance(p, dict) and p.get("code"):
                                picks_codes.append(str(p["code"]).strip())
    seen: set[str] = set()
    universe: list[str] = []
    for code in watchlist + picks_codes:
        code = str(code).strip()
        if len(code) == 6 and code.isdigit() and code not in seen:
            seen.add(code)
            universe.append(code)
    log.info("篮子 %d 只：自选 %d 只 + 当日入选 %d 只（入选日期 %s）",
             len(universe), len(watchlist), len(picks_codes), picks_date or "无")
    return universe, picks_date or trade_date


def _daily_returns(closes: dict[str, float]) -> dict[str, float]:
    """收盘价 -> 日收益 {date: pct}（后一天 / 前一天 - 1，首日没有）。"""
    dates = sorted(closes)
    out: dict[str, float] = {}
    for prev_d, d in zip(dates, dates[1:]):
        prev, cur = closes[prev_d], closes[d]
        if prev > 0 and cur > 0:
            out[d] = cur / prev - 1.0
    return out


def _build_matrix(
    closes_map: dict[str, dict[str, float]], trade_date: str, lookback: int = LOOKBACK_DEFAULT
) -> tuple[dict[str, dict[str, float]], list[str], list[str]]:
    """对齐成收益矩阵：取各只公共交易日，再截到最近 lookback 天；
    每只有效日收益 ≥30 天、最新收盘价 7 天内、方差 >0 才留用。

    返回（{code: {date: ret}}，留用代码，剔除说明 ["代码：原因"]）。
    """
    trade_d = date.fromisoformat(trade_date)
    rets = {c: _daily_returns(cl) for c, cl in closes_map.items()}
    dropped: list[str] = []
    usable: dict[str, dict[str, float]] = {}
    for code, cl in closes_map.items():
        r = rets.get(code) or {}
        if len(r) < MIN_COMMON_DAYS:
            dropped.append(f"{code}：有效日收益只有 {len(r)} 天（要 ≥{MIN_COMMON_DAYS} 天）")
            continue
        last_close = max(cl) if cl else ""
        try:
            stale = (trade_d - date.fromisoformat(last_close)).days
        except ValueError:
            stale = 999
        if stale > STALE_DAYS:
            dropped.append(f"{code}：最新收盘价 {last_close}，已过期 {stale} 天")
            continue
        vals = list(r.values())
        mean = sum(vals) / len(vals)
        var = sum((v - mean) ** 2 for v in vals) / len(vals)
        if var <= 1e-12:
            dropped.append(f"{code}：窗口内价格不变（方差为 0，可能是停牌）")
            continue
        usable[code] = r
    if len(usable) == 1:
        # 只有 1 只也截到最近 lookback 天，n_trading_days 口径一致。
        only = next(iter(usable.values()))
        keep = sorted(only)[-lookback:]
        usable = {c: {d: r[d] for d in keep} for c, r in usable.items()}
        return usable, list(usable), dropped
    if len(usable) >= 2:
        common = set.intersection(*[set(r) for r in usable.values()])
        # 公共日太少时逐只砍：先砍公共日最少的？这里直接判——公共日是
        # 对齐后的真实样本，<30 天说明各只交易日错位太多，不硬算。
        if len(common) < MIN_COMMON_DAYS:
            dropped.append(f"公共交易日只有 {len(common)} 天（要 ≥{MIN_COMMON_DAYS} 天）")
            return {}, list(usable), dropped
        # 截到最近 lookback 个交易日（正常就是 60 天）。
        keep = sorted(common)[-lookback:]
        usable = {c: {d: r[d] for d in keep} for c, r in usable.items()}
    return usable, list(usable), dropped


def _fit_hrp(matrix: dict[str, dict[str, float]]) -> dict[str, float] | None:
    """skfolio HRP 拟合。返回 {code: 权重（0~1 小数）}，失败返回 None。"""
    try:
        import numpy as np
        import pandas as pd
        from skfolio import RiskMeasure
        from skfolio.moments import LedoitWolf
        from skfolio.optimization import HierarchicalRiskParity
        from skfolio.prior import EmpiricalPrior
    except ImportError as exc:
        log.warning("skfolio 未装上（%s），HRP 跳过", exc)
        return None
    codes = sorted(matrix)
    dates = sorted(next(iter(matrix.values())))
    try:
        frame = pd.DataFrame(
            {c: [matrix[c][d] for d in dates] for c in codes}, index=pd.Index(dates)
        )
        n = len(codes)
        # 封顶不能低于 1/n，否则权重和凑不够 1（skfolio 会直接抛错）；
        # n<4 时放宽到 1/n。25% 是安全阀，不是目标权重。
        cap = max(MAX_WEIGHT, 1.0 / n)
        model = HierarchicalRiskParity(
            risk_measure=RiskMeasure.VARIANCE,
            prior_estimator=EmpiricalPrior(covariance_estimator=LedoitWolf()),
            max_weights=cap,
        )
        model.fit(frame)
        weights = np.asarray(model.weights_, dtype=float).ravel()
    except Exception as exc:  # noqa: BLE001 - 拟合失败 = 写 null + note，不崩
        log.warning("HRP 拟合失败：%s: %s", type(exc).__name__, exc)
        return None
    if len(weights) != n or not all(math.isfinite(float(w)) for w in weights):
        log.warning("HRP 权重异常（长度/非有限数），跳过")
        return None
    weights = [max(0.0, float(w)) if float(w) > -1e-9 else float(w) for w in weights]
    if any(w < 0 for w in weights):
        log.warning("HRP 出现负权重，跳过")
        return None
    total = sum(weights)
    if abs(total - 1.0) > 0.01:
        log.warning("HRP 权重和 %.4f，偏离 1 超过 0.01，跳过", total)
        return None
    # 四舍五入到 4 位小数，余差补到最大权重那只，保证和正好为 1。
    rounded = [round(w, 4) for w in weights]
    residual = round(1.0 - sum(rounded), 4)
    if residual != 0:
        idx = max(range(n), key=lambda i: rounded[i])
        rounded[idx] = round(rounded[idx] + residual, 4)
    if abs(sum(rounded) - 1.0) > 1e-9 or any(w < 0 for w in rounded):
        log.warning("HRP 权重舍入后校验失败，跳过")
        return None
    return {c: w for c, w in zip(codes, rounded)}


def _null_result(trade_date: str, codes: list[str], reason: str,
                 data_source: str = "东财 push2his 日线（前复权）",
                 sina_codes: list[str] | None = None, **extra) -> dict:
    result = {
        "trade_date": trade_date,
        "status": "试验中",
        "method": "HRP（分层风险平价，skfolio）",
        "weights": None,
        "codes": codes,
        "lookback_days": LOOKBACK_DEFAULT,
        "n_trading_days": None,
        "max_weight_pct": None,
        "capped": False,
        "dropped_codes": [],
        "data_source": data_source,
        "sina_codes": sorted(set(sina_codes or [])),
        "cache_reused": False,
        "note": HRP_NOTE_PREFIX + "本次未算出权重：" + reason,
    }
    result.update(extra)
    return result


def compute(
    data_dir: Path,
    trade_date: str,
    lookback: int = LOOKBACK_DEFAULT,
    codes_override: list[str] | None = None,
    returns_file: Path | None = None,
) -> dict:
    """算 HRP 并写进 latest.json 的 hrp 段；任何失败都写 null 段、返回它。"""
    universe, _picks_date = _load_universe(data_dir, trade_date, codes_override)
    cache_path = data_dir / "hrp_cache.json"
    cache = load_json(cache_path, {}) or {}
    if not isinstance(cache, dict):
        cache = {}
    closes_cache: dict[str, dict[str, float]] = cache.get("closes") or {}
    if not isinstance(closes_cache, dict):
        closes_cache = {}
    # 新浪备用桶（不复权）和东财桶（前复权）分开，绝不混进同一只的序列。
    closes_sina_cache: dict[str, dict[str, float]] = cache.get("closes_sina") or {}
    if not isinstance(closes_sina_cache, dict):
        closes_sina_cache = {}

    # 1) 当天已算过（同一批代码、同一 lookback）直接复用，不重抓。
    cached_result = cache.get("result") or {}
    if (
        isinstance(cached_result, dict)
        and cached_result.get("trade_date") == trade_date
        and sorted(cached_result.get("codes") or []) == sorted(universe)
        and cached_result.get("lookback_days") == lookback
        and cached_result.get("weights")
    ):
        result = dict(cached_result)
        result["cache_reused"] = True
        result["note"] = (result.get("note") or "") + "（复用当日已算结果，未重抓行情。）"
        latest = load_json(data_dir / "latest.json", {}) or {}
        latest["hrp"] = result
        save_json(data_dir / "latest.json", latest)
        log.info("HRP 复用当日缓存：%d 只", len(result["weights"]))
        return result

    # 2) 抓收盘价（或读测试文件）。sina_codes：本趟走新浪备用的代码。
    fetch_beg = (date.fromisoformat(trade_date) - timedelta(days=FETCH_CALENDAR_DAYS)).isoformat()
    closes_map: dict[str, dict[str, float]] = {}
    failed: list[str] = []
    sina_codes: list[str] = []
    if returns_file is not None:
        injected = load_json(returns_file, {}) or {}
        for code, cl in (injected or {}).items():
            if isinstance(cl, dict):
                closes_map[str(code)] = {str(d): float(v) for d, v in cl.items()
                                         if isinstance(v, (int, float)) and float(v) > 0}
    else:
        for code in universe:
            got = fetch_closes(code, fetch_beg, trade_date)
            if got:
                closes_map[code] = got
                merged = dict(closes_cache.get(code) or {})
                merged.update(got)
                closes_cache[code] = merged
            else:
                # 东财失败：改走新浪备用（不复权），成功就记进新浪桶。
                sina_got = fetch_closes_sina(code, fetch_beg, trade_date)
                if sina_got:
                    closes_map[code] = sina_got
                    sina_codes.append(code)
                    merged = dict(closes_sina_cache.get(code) or {})
                    merged.update(sina_got)
                    closes_sina_cache[code] = merged
                    log.warning("%s 东财失败，改走新浪备用", code)
                else:
                    failed.append(code)
                    # 缓存里有就用缓存（旧价，先东财桶、后新浪桶）；
                    # 没有才算抓不到。
                    if closes_cache.get(code):
                        closes_map[code] = dict(closes_cache[code])
                    elif closes_sina_cache.get(code):
                        closes_map[code] = dict(closes_sina_cache[code])
                        sina_codes.append(code)
            time.sleep(0.5)  # 对接口客气一点，别连发
        # 缓存只留最近 120 天，省文件体积（两个桶分开剪）。
        cutoff = (date.fromisoformat(trade_date) - timedelta(days=CACHE_KEEP_DAYS)).isoformat()
        closes_cache = {
            c: {d: v for d, v in cl.items() if d >= cutoff}
            for c, cl in closes_cache.items()
            if any(d >= cutoff for d in cl)
        }
        closes_sina_cache = {
            c: {d: v for d, v in cl.items() if d >= cutoff}
            for c, cl in closes_sina_cache.items()
            if any(d >= cutoff for d in cl)
        }
        cache["closes"] = closes_cache
        cache["closes_sina"] = closes_sina_cache
        save_json(cache_path, cache)

    # 数据来源口径：走新浪备用的代码要在结果和 note 里写明（不复权）。
    sina_codes = sorted(set(sina_codes))
    if sina_codes:
        data_source = "东财 push2his 日线（前复权）；新浪日线备用（不复权，仅东财失败时）"
        sina_note = f"其中 {','.join(sina_codes)} 因东财失败改走新浪日线（不复权，仅备用）。"
    else:
        data_source = "东财 push2his 日线（前复权）"
        sina_note = ""

    if not closes_map:
        reason = "行情全抓不到" + (f"（{len(failed)} 只都失败，含自选股和入选股）" if failed else "")
        reason += "，缓存里也没有可用收盘价；明天重建再试，不影响其它段落。"
        result = _null_result(trade_date, universe, reason,
                              data_source=data_source, sina_codes=sina_codes)
        latest = load_json(data_dir / "latest.json", {}) or {}
        latest["hrp"] = result
        save_json(data_dir / "latest.json", latest)
        log.warning("HRP：%s", reason)
        return result

    # 3) 对齐 + 清洗（截到最近 lookback 个交易日）。
    matrix, usable_codes, dropped = _build_matrix(closes_map, trade_date, lookback)
    if sina_codes:
        dropped.append(f"东财失败改走新浪备用：{', '.join(sina_codes)}")
    if failed:
        dropped.append(f"行情抓取失败（已用缓存或剔除）：{', '.join(failed)}")
    if len(usable_codes) < 2 or not matrix:
        if len(usable_codes) == 1:
            only = usable_codes[0]
            result = {
                "trade_date": trade_date,
                "status": "试验中",
                "method": "HRP（分层风险平价，skfolio）",
                "weights": {only: 1.0},
                "codes": [only],
                "lookback_days": lookback,
                "n_trading_days": len(next(iter(matrix.values()))) if matrix else None,
                "max_weight_pct": 100.0,
                "capped": False,
                "dropped_codes": dropped,
                "data_source": data_source,
                "sina_codes": sina_codes,
                "cache_reused": False,
                "note": HRP_NOTE_PREFIX + "篮子里只有 1 只可用，权重 100%（HRP 退化为单只持有）。"
                      + sina_note
                      + ("剔除：" + "；".join(dropped) if dropped else ""),
            }
            latest = load_json(data_dir / "latest.json", {}) or {}
            latest["hrp"] = result
            save_json(data_dir / "latest.json", latest)
            cache["result"] = result
            save_json(cache_path, cache)
            log.info("HRP：只有 1 只可用，权重 100%%")
            return result
        reason = "可用股票不足 2 只，算不出组合权重。"
        if dropped:
            reason += "剔除：" + "；".join(dropped)
        result = _null_result(trade_date, universe, reason, dropped_codes=dropped,
                              data_source=data_source, sina_codes=sina_codes)
        latest = load_json(data_dir / "latest.json", {}) or {}
        latest["hrp"] = result
        save_json(data_dir / "latest.json", latest)
        log.warning("HRP：%s", reason)
        return result

    # 4) 拟合。lookback 只影响记录口径：窗口就是最近 60 个交易日
    # （上面对齐后 n_trading_days 即实际天数，正常 60 天左右）。
    weights = _fit_hrp(matrix)
    if weights is None:
        reason = "HRP 拟合失败（可能是 skfolio 未装上，或协方差奇异）；已跳过，不影响其它段落。"
        if dropped:
            reason += "剔除：" + "；".join(dropped)
        result = _null_result(trade_date, universe, reason, dropped_codes=dropped,
                              data_source=data_source, sina_codes=sina_codes)
        latest = load_json(data_dir / "latest.json", {}) or {}
        latest["hrp"] = result
        save_json(data_dir / "latest.json", latest)
        return result

    n_days = len(next(iter(matrix.values())))
    max_w = max(weights.values())
    capped = max_w >= MAX_WEIGHT - 1e-9 and len(weights) >= 4
    result = {
        "trade_date": trade_date,
        "status": "试验中",
        "method": "HRP（分层风险平价，skfolio；Ledoit-Wolf 收缩协方差）",
        "weights": weights,
        "codes": sorted(weights),
        "lookback_days": lookback,
        "n_trading_days": n_days,
        "max_weight_pct": round(max_w * 100, 2),
        "capped": capped,
        "dropped_codes": dropped,
        "data_source": data_source,
        "sina_codes": sina_codes,
        "cache_reused": False,
        "note": (
            HRP_NOTE_PREFIX
            + f"过去 {n_days} 个交易日（目标 {lookback} 天）日收益，"
            + "Ledoit-Wolf 收缩协方差，单只权重封顶 25%（篮子内占比口径）。"
            + ("最大权重触及 25% 封顶。" if capped else "没有权重触及 25% 封顶。")
            + sina_note
            + ("剔除：" + "；".join(dropped) if dropped else "")
        ),
    }
    latest = load_json(data_dir / "latest.json", {}) or {}
    latest["hrp"] = result
    save_json(data_dir / "latest.json", latest)
    cache["result"] = result
    save_json(cache_path, cache)
    log.info("HRP 已写：%d 只，最大权重 %.2f%%（trade_date=%s）",
             len(weights), max_w * 100, trade_date)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="组合层 HRP 权重（试验中，fail-soft）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--date", default="", help="交易日，默认今天")
    parser.add_argument("--lookback", type=int, default=LOOKBACK_DEFAULT, help="回望交易日数，默认 60")
    parser.add_argument("--codes", default="", help="调试用：只对这些代码算，逗号分隔")
    parser.add_argument("--returns-file", default="", help="调试/测试用：收盘价 JSON 文件，不走网络")
    args = parser.parse_args()

    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    trade_date = args.date or today_cst()
    codes = [c.strip() for c in args.codes.split(",") if c.strip()] or None
    returns_file = Path(args.returns_file) if args.returns_file else None
    # compute() 内部已把所有数据/依赖失败都转成 null 段 + exit 0；
    # 这里不包 try/except：参数非法、日期非法才非零退出。
    compute(data_dir, trade_date, lookback=args.lookback,
            codes_override=codes, returns_file=returns_file)


if __name__ == "__main__":
    main()
