# -*- coding: utf-8 -*-
"""离线验证：隔夜收益因子（对照用，不进每日流程）。

策略来源
--------
隔夜收益（overnight return）= 当日开盘价 / 前一日收盘价 - 1，即隔夜
时段（收盘到次日开盘）的收益。Lou, Polk & Skouras (2019) 发现美股
隔夜收益与日内收益的截面规律相反：机构倾向在临近收盘时交易，
隔夜收益含机构信息、日内收益多为散户噪音；A 股实行 T+1 且散户占
主导，隔夜跳空更多反映散户隔夜情绪与集合竞价行为。本脚本不照搬
任何一篇论文的收益数字，只检验"过去一段时间平均隔夜收益能否预
测未来 20 日收益"这一个可操作命题。

两个窗口：
- ONRET20：过去 20 日平均隔夜收益；
- ONRET5：过去 5 日平均隔夜收益（更短、更敏感）。

方向假设（事前写定，反转假设）：隔夜跳空高开多为情绪追涨，次日
及随后容易回落，因此**主腿做多 ONRET 最低的十分位**。为避免事后
挑方向，两个窗口同时报告反向腿（做多最高十分位）的均值/t 值作
诊断；结论以 IC 符号与主腿 t 值共同判断，不以反向腿好看就改口。

本脚本只做多、不做空（平台只出买入建议，不做空），也不加杠杆。

回测协议（与平台 backtest.py 对齐处写明）
------------------------------------------
- 标的池：中证 500 成分股（ak.index_stock_cons("000905") 抓取当日的
  成分表）。**注意：这是当前成分表，不是历史成分表，存在幸存者偏差**，
  结果只能作对照参考。
- 数据：AkShare 东财日线（前复权），OHLC + 成交量 + 换手率；
  缓存到 --cache-dir，每只一股一个 CSV，断点可续抓。
- 调仓：每月最后一个交易日收盘后算信号，次一交易日开盘买入，
  持有 20 个交易日（T+20），收盘卖出。
- T+1：信号日收盘后才有信号，买入发生在次一交易日，天然满足 T+1；
  持有 20 日后才卖出，不存在当日卖出问题。
- 涨跌停：买入日开盘价触及涨停价（开盘 >= 前收*(1+涨停幅度)-0.01）
  视为买不进，**该笔直接跳过、不计入样本**；卖出日收盘跌停则顺延
  至下一个非跌停交易日卖出，最多顺延 5 日，仍跌停则按当日收盘价
  强制卖出并计数（顺延次数单独统计）。
  涨停幅度：主板 10%，创业板(300/301)/科创板(688) 20%，北交所 30%。
- ST/*ST：信号日名称以 ST/*ST 开头剔除。
- 最少历史：ONRET20 需 130 个交易日，ONRET5 需 130 个交易日
  （统一留足 warm-up，窗口本身只需 20/5 日）。
- 成本：每笔扣往返 0.96%，与平台 config/strategy.yaml 一致。
- 统计：每笔净收益的均值、胜率、t 值、95% 置信区间；按月等权
  合成组合净值（每月一期 cohort 的平均净收益复利），算累计收益、
  最大回撤、月度夏普（年化 sqrt(12)）；每月算因子值与未来 20 日
  收益的 Spearman IC，汇总平均 IC、ICIR、IC 的 t 值。
  对照基准：同期中证 500 指数月度收益合成的净值。
- 论文的收益数字一律不采信：清单自己的复现统计说一半论文的收益
  分不清是不是零（中位夏普 0.37，48% 通过 t=1.96），以本脚本的
  回测为准。

用法
----
真实数据：
  python scripts/offline_validate_overnight.py \\
      --start 2021-01-01 --end 2025-12-31 \\
      --cache-dir data_cache/overnight --out output/overnight_results.json
合成数据测试（不联网，验证代码逻辑）：
  python scripts/offline_validate_overnight.py --synthetic --synthetic-stocks 60
只抓数据不跑回测：
  python scripts/offline_validate_overnight.py --fetch-only --start ... --end ...

依赖：pandas、numpy、akshare（AkShare 已是 DSA 的依赖，不新增）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

COST_ROUND_TRIP_PCT = 0.96  # 与平台 config/strategy.yaml 一致
HOLD_DAYS = 20
MAX_EXIT_DELAY = 5


def limit_pct(code: str) -> float:
    """涨跌停幅度。code 为 6 位数字代码（不带市场后缀）。"""
    if code.startswith("688"):
        return 0.20
    if code.startswith(("300", "301")):
        return 0.20
    if code.startswith(("43", "83", "87", "92")):
        return 0.30
    return 0.10


def is_st(name: str) -> bool:
    """ST/*ST 判断：只认名称开头的 ST（去星号后），不用子串匹配，
    避免 TEST 之类含 ST 子串的正常名称被误杀。"""
    return str(name).strip().lstrip("*").upper().startswith("ST")


# ---------------------------------------------------------------- 数据
def fetch_constituents(index_code: str = "000905") -> pd.DataFrame:
    import akshare as ak

    df = ak.index_stock_cons(index_code)
    df = df.rename(columns={"品种代码": "code", "品种名称": "name"})
    df["code"] = df["code"].astype(str).str.zfill(6)
    return df[["code", "name"]]


def fetch_daily(code: str, start: str, end: str) -> pd.DataFrame:
    """抓一只的日线（前复权）。返回列：date, open, high, low, close,
    volume, turnover, name。失败抛异常，由调用方重试。"""
    import akshare as ak

    raw = ak.stock_zh_a_hist_em(
        symbol=code, period="daily",
        start_date=start.replace("-", ""), end_date=end.replace("-", ""),
        adjust="qfq",
    )
    colmap = {
        "日期": "date", "开盘": "open", "最高": "high", "最低": "low",
        "收盘": "close", "成交量": "volume", "换手率": "turnover",
        "股票代码": "code", "股票名称": "name",
    }
    raw = raw.rename(columns=colmap)
    keep = ["date", "open", "high", "low", "close", "volume", "turnover"]
    if "name" in raw.columns:
        keep.append("name")
    df = raw[keep].copy()
    df["date"] = pd.to_datetime(df["date"])
    for c in ["open", "high", "low", "close", "volume", "turnover"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.sort_values("date").reset_index(drop=True)


def _sina_symbol(code: str) -> str:
    if code.startswith(("6", "9")):
        return f"sh{code}"
    if code.startswith(("0", "2", "3")):
        return f"sz{code}"
    return f"bj{code}"


def fetch_daily_sina(code: str, start: str, end: str, name: str = "") -> pd.DataFrame:
    """新浪源日线（前复权），绕开东财 push2 限流时用。

    新浪返回的 turnover = 成交量 / 流通股本（与东财换手率同口径），
    volume 为股数。注意：新浪不返回股票名称，名称由成分表传入。
    """
    import akshare as ak

    raw = ak.stock_zh_a_hist_sina(
        symbol=_sina_symbol(code), period="daily",
        start_date=start.replace("-", ""), end_date=end.replace("-", ""),
        adjust="qfq",
    )
    df = raw.rename(columns={"date": "date"}).copy()
    df["date"] = pd.to_datetime(df["date"])
    for c in ["open", "high", "low", "close", "volume", "turnover"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["turnover"] = df["turnover"] * 100.0  # 新浪为小数，东财为百分比，统一成 %
    df["name"] = name
    keep = ["date", "open", "high", "low", "close", "volume", "turnover", "name"]
    return df[keep].sort_values("date").reset_index(drop=True)


def load_or_fetch_panel(codes: list[str], start: str, end: str,
                        cache_dir: Path, sleep: float,
                        max_retries: int, source: str = "em",
                        names: dict[str, str] | None = None) -> dict[str, pd.DataFrame]:
    """逐只读缓存或抓取。缓存文件名为 <code>.csv。抓取失败重试
    max_retries 次；东财限流（Push2RateLimitError）时等 300 秒再试。
    source=sina 时走新浪接口（同样限流风险，见 AkShare 文档"大量抓取
    容易封 IP"，sleep 不宜小于 1 秒）。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    names = names or {}
    panel: dict[str, pd.DataFrame] = {}
    for i, code in enumerate(codes):
        f = cache_dir / f"{code}.csv"
        if f.exists():
            df = pd.read_csv(f, parse_dates=["date"])
            # 缓存命中（2026-12-09 修正）：旧判断要求首日 <= start，但 2021 年
            # 第一个交易日是 01-04，字符串比较下永远不命中，导致每次全量重抓。
            # 改判末日：末日距 end 在 10 天内即算覆盖全程——上市晚的票首日自然
            # 靠后，也靠末日判断；末日不够近的视为缺口，重抓。
            end_limit = (pd.to_datetime(end) - pd.Timedelta(days=10)).date().isoformat()
            if len(df) > 0 and str(df["date"].iloc[-1].date()) >= end_limit:
                panel[code] = df
                continue
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            try:
                if source == "sina":
                    df = fetch_daily_sina(code, start, end, names.get(code, ""))
                else:
                    df = fetch_daily(code, start, end)
                if len(df) == 0:
                    raise ValueError("empty data")
                df.to_csv(f, index=False)
                panel[code] = df
                break
            except Exception as exc:  # noqa: BLE001 - 限流/网络错误都要重试
                last_exc = exc
                name = type(exc).__name__
                wait = 300 if "RateLimit" in name or "限流" in str(exc) else 10 * (attempt + 1)
                print(f"[{i+1}/{len(codes)}] {code} 抓取失败({name})，"
                      f"{wait}s 后重试（{attempt+1}/{max_retries}）", flush=True)
                time.sleep(wait)
        else:
            print(f"[{i+1}/{len(codes)}] {code} 跳过：{last_exc}", flush=True)
        if i + 1 < len(codes):
            time.sleep(sleep)
    return panel


def fetch_index_daily(index_code: str, start: str, end: str) -> pd.DataFrame:
    import akshare as ak

    raw = ak.index_zh_hist_em(symbol=index_code, period="daily",
                             start_date=start.replace("-", ""),
                             end_date=end.replace("-", ""))
    raw = raw.rename(columns={"日期": "date", "收盘": "close"})
    raw["date"] = pd.to_datetime(raw["date"])
    return raw[["date", "close"]].sort_values("date").reset_index(drop=True)


def fetch_index_daily_sina(index_code: str, start: str, end: str) -> pd.DataFrame:
    """新浪源指数日线（000905 等沪市指数用 sh 前缀）。"""
    import akshare as ak

    raw = ak.index_zh_daily_sina(symbol=f"sh{index_code}")
    raw = raw.rename(columns={"date": "date", "close": "close"})
    raw["date"] = pd.to_datetime(raw["date"])
    df = raw[["date", "close"]].sort_values("date")
    df = df[(df["date"] >= pd.Timestamp(start)) & (df["date"] <= pd.Timestamp(end))]
    return df.reset_index(drop=True)


# ---------------------------------------------------------------- 因子
def add_factors(df: pd.DataFrame) -> pd.DataFrame:
    """给一只的日线加 ONRET20 / ONRET5 两列（只用当日及之前的数据，
    无前视）。隔夜收益 = 当日开盘 / 前一日收盘 - 1。"""
    df = df.copy()
    df["prev_close"] = df["close"].shift(1)
    df["onret"] = df["open"] / df["prev_close"] - 1.0
    df["onret20"] = df["onret"].rolling(20).mean()
    df["onret5"] = df["onret"].rolling(5).mean()
    return df


def month_end_dates(dates: pd.DatetimeIndex) -> list[pd.Timestamp]:
    """交易日历里每个月的最后一个交易日。"""
    s = pd.Series(dates)
    return [g.iloc[-1] for _, g in s.groupby([s.dt.year, s.dt.month])]


# ---------------------------------------------------------------- 统计
def _rank(values: list[float]) -> list[float]:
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
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = math.sqrt(sum((x - mx) ** 2 for x in xs) * sum((y - my) ** 2 for y in ys))
    return num / den if den else None


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    return _pearson(_rank(xs), _rank(ys))


def _t_stat(values: list[float]) -> dict:
    n = len(values)
    if n < 2:
        return {"n": n, "mean": None, "std": None, "t": None, "ci95": None}
    mean = float(np.mean(values))
    std = float(np.std(values, ddof=1))
    se = std / math.sqrt(n) if n else 0.0
    t = mean / se if se > 0 else None
    ci = [round(mean - 1.96 * se, 4), round(mean + 1.96 * se, 4)] if se > 0 else None
    return {"n": n, "mean": round(mean, 4), "std": round(std, 4),
            "t": round(t, 2) if t is not None else None, "ci95": ci}


def _nav_metrics(monthly_rets: list[float]) -> dict:
    """由月度组合收益算累计、最大回撤、夏普（月度收益年化 sqrt(12)）。"""
    if not monthly_rets:
        return {"cumulative_pct": None, "max_drawdown_pct": None, "sharpe": None}
    nav = [100.0]
    for r in monthly_rets:
        nav.append(nav[-1] * (1 + r / 100.0))
    cumulative = round(nav[-1] - 100.0, 2)
    peak, max_dd = nav[0], 0.0
    for v in nav:
        peak = max(peak, v)
        max_dd = max(max_dd, (peak - v) / peak * 100.0)
    if len(monthly_rets) >= 2:
        std = float(np.std(monthly_rets, ddof=1))
        sharpe = (float(np.mean(monthly_rets)) / std * math.sqrt(12)) if std > 0 else None
    else:
        sharpe = None
    return {"cumulative_pct": cumulative, "max_drawdown_pct": round(max_dd, 2),
            "sharpe": round(sharpe, 2) if sharpe is not None else None}


# ---------------------------------------------------------------- 回测
def simulate_trades(panel: dict[str, pd.DataFrame],
                    signal_dates: list[pd.Timestamp],
                    factor: str, long_highest: bool) -> dict:
    """对一个因子跑月度十分位做多回测。

    long_highest=True：做多因子值最高的十分位（CGO）；
    False：做多最低的十分位（ABTURN）。
    返回：每笔净收益、每月 cohort 均值、每月 IC、跳过/顺延统计。
    """
    trades: list[float] = []          # 每笔净收益 %
    monthly_rets: list[float] = []    # 每月 cohort 平均净收益 %
    monthly_dates: list[str] = []
    monthly_ics: list[float] = []
    skipped_limit_up = 0
    delayed_exits = 0
    forced_exits = 0
    months_traded = 0

    for sig_date in signal_dates:
        # --- 截面：取每只在信号日及之前最后一行，算因子值
        rows = []
        for code, df in panel.items():
            idx = df["date"].searchsorted(sig_date, side="right") - 1
            if idx < 0:
                continue
            row = df.iloc[idx]
            if pd.isna(row[factor]):
                continue
            if idx + 1 < 130:
                continue
            name = row["name"] if "name" in df.columns and pd.notna(row["name"]) else ""
            if is_st(name):
                continue
            rows.append({"code": code, "value": float(row[factor]), "idx": int(idx)})
        if len(rows) < 20:
            continue
        rows.sort(key=lambda r: r["value"])
        n = len(rows)
        decile_size = max(1, n // 10)
        leg = rows[-decile_size:] if long_highest else rows[:decile_size]

        # --- 逐笔模拟
        month_trade_rets: list[float] = []
        ic_xs: list[float] = []
        ic_ys: list[float] = []
        for r in rows:  # IC 用全部截面（含非持仓），只剔不可交易的
            code, idx = r["code"], r["idx"]
            df = panel[code]
            ret = _trade_return(df, idx, code)
            if ret is not None:
                ic_xs.append(r["value"])
                ic_ys.append(ret["raw_pct"])
        for r in leg:
            code, idx = r["code"], r["idx"]
            df = panel[code]
            ret = _trade_return(df, idx, code)
            if ret is None:
                skipped_limit_up += 1
                continue
            delayed_exits += ret["delayed"]
            forced_exits += ret["forced"]
            month_trade_rets.append(ret["raw_pct"] - COST_ROUND_TRIP_PCT)
        if month_trade_rets:
            months_traded += 1
            monthly_rets.append(float(np.mean(month_trade_rets)))
            monthly_dates.append(str(sig_date.date()))
            trades.extend(month_trade_rets)
        ic = _spearman(ic_xs, ic_ys) if len(ic_xs) >= 10 else None
        if ic is not None:
            monthly_ics.append(ic)

    stats = _t_stat(trades)
    wins = sum(1 for t in trades if t > 0)
    ic_stats = _t_stat(monthly_ics)
    icir = None
    if ic_stats["mean"] is not None and ic_stats["std"]:
        icir = round(ic_stats["mean"] / ic_stats["std"], 2)
    return {
        "n_trades": len(trades),
        "months_traded": months_traded,
        "mean_net_pct": stats["mean"],
        "std_net_pct": stats["std"],
        "t_stat": stats["t"],
        "ci95_net_pct": stats["ci95"],
        "win_rate_pct": round(wins / len(trades) * 100, 1) if trades else None,
        "monthly_dates": monthly_dates,
        "monthly_net_pct": [round(v, 2) for v in monthly_rets],
        "nav": _nav_metrics(monthly_rets),
        "mean_ic": ic_stats["mean"],
        "icir": icir,
        "ic_t_stat": ic_stats["t"],
        "n_ic_months": len(monthly_ics),
        "skipped_limit_up": skipped_limit_up,
        "delayed_exits": delayed_exits,
        "forced_exits": forced_exits,
    }


def _trade_return(df: pd.DataFrame, sig_idx: int, code: str) -> dict | None:
    """信号行 idx 之后第一个交易日开盘买入，持有 HOLD_DAYS 个交易日
    收盘卖出。返回 {'raw_pct': 毛收益%, 'delayed': 顺延天数,
    'forced': 是否强制卖出}；买入日涨停买不进返回 None。"""
    if sig_idx + 1 >= len(df):
        return None
    entry_idx = sig_idx + 1
    entry = df.iloc[entry_idx]
    prev_close = float(df.iloc[entry_idx - 1]["close"])
    lim = limit_pct(code)
    limit_price = round(prev_close * (1 + lim), 2)
    if float(entry["open"]) >= limit_price - 0.01:
        return None  # 一字/开盘涨停，买不进
    entry_price = float(entry["open"])
    exit_idx = entry_idx + HOLD_DAYS
    if exit_idx >= len(df):
        return None
    delayed = 0
    forced = 0
    while delayed < MAX_EXIT_DELAY:
        exit_row = df.iloc[exit_idx]
        exit_prev = float(df.iloc[exit_idx - 1]["close"])
        floor_price = round(exit_prev * (1 - lim), 2)
        if float(exit_row["close"]) <= floor_price + 0.01 and exit_idx + 1 < len(df):
            exit_idx += 1
            delayed += 1
        else:
            break
    else:
        forced = 1
    if exit_idx >= len(df):
        return None
    exit_price = float(df.iloc[exit_idx]["close"])
    raw = (exit_price / entry_price - 1.0) * 100.0
    return {"raw_pct": raw, "delayed": delayed, "forced": forced}


# ---------------------------------------------------------------- 合成数据
def synthetic_panel(n_stocks: int = 60, n_days: int = 600,
                    seed: int = 42) -> dict[str, pd.DataFrame]:
    """随机游走合成数据，仅用于验证代码逻辑，不代表任何真实收益。"""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2021-01-03", periods=n_days)
    panel: dict[str, pd.DataFrame] = {}
    for i in range(n_stocks):
        code = f"{600000 + i}"
        rets = rng.normal(0.0005, 0.02, n_days)
        close = 10.0 * np.exp(np.cumsum(rets))
        open_ = close * (1 + rng.normal(0, 0.005, n_days))
        high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.01, n_days))
        low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.01, n_days))
        volume = rng.integers(100000, 5000000, n_days).astype(float)
        turnover = rng.lognormal(mean=-4.0, sigma=0.6, size=n_days)
        panel[code] = pd.DataFrame({
            "date": dates, "open": open_, "high": high, "low": low,
            "close": close, "volume": volume, "turnover": turnover,
            "name": f"SYN{i}",
        })
    return panel


# ---------------------------------------------------------------- 主流程
def run(panel: dict[str, pd.DataFrame], index_df: pd.DataFrame | None,
        start: str, end: str, universe: str,
        data_source: str = "em") -> dict:
    panel = {c: add_factors(df) for c, df in panel.items()}
    all_dates = sorted({d for df in panel.values() for d in df["date"]})
    cal = pd.DatetimeIndex(all_dates)
    cal = cal[(cal >= pd.Timestamp(start)) & (cal <= pd.Timestamp(end))]
    signal_dates = [d for d in month_end_dates(cal)
                    if d >= cal[0] + pd.Timedelta(days=200)]
    print(f"标的池 {len(panel)} 只；交易日 {len(cal)} 天 "
          f"({cal[0].date()}~{cal[-1].date()})；调仓 {len(signal_dates)} 次", flush=True)

    factors = {
        "onret20": {"label": "隔夜收益因子 ONRET20（过去 20 日平均隔夜收益，"
                             "主腿做多最低十分位）",
                    "long_highest": False},
        "onret5": {"label": "隔夜收益因子 ONRET5（过去 5 日平均隔夜收益，"
                            "主腿做多最低十分位）",
                   "long_highest": False},
    }
    results: dict[str, dict] = {}
    for factor, cfg in factors.items():
        print(f"回测 {factor}（主腿） ...", flush=True)
        main_leg = simulate_trades(panel, signal_dates, factor,
                                   cfg["long_highest"])
        main_leg["label"] = cfg["label"]
        # 反向腿只作诊断：方向是事前写定的，不因反向腿好看就改口
        print(f"回测 {factor}（反向腿诊断） ...", flush=True)
        opp = simulate_trades(panel, signal_dates, factor,
                              not cfg["long_highest"])
        main_leg["opposite_leg"] = {
            "label": "诊断：做多最高十分位",
            "n_trades": opp["n_trades"],
            "mean_net_pct": opp["mean_net_pct"],
            "t_stat": opp["t_stat"],
            "win_rate_pct": opp["win_rate_pct"],
            "cumulative_pct": opp["nav"]["cumulative_pct"],
        }
        results[factor] = main_leg

    benchmark = None
    if index_df is not None and len(index_df) > 1:
        idx = index_df.set_index("date")["close"]
        ends = month_end_dates(idx.index)
        monthly = []
        for prev_d, d in zip(ends, ends[1:]):
            monthly.append((idx.loc[d] / idx.loc[prev_d] - 1) * 100.0)
        # 只保留与策略同期的月份
        benchmark = {"monthly_net_pct": [round(v, 2) for v in monthly],
                     "nav": _nav_metrics(monthly),
                     "n_months": len(monthly)}
    return {
        "strategy": "overnight_return_cn",
        "paper": "隔夜收益因子（Lou, Polk & Skouras 2019 的隔夜/日内收益思想，"
                 "A 股 T+1 下的独立检验；非逐字复现）",
        "paper_note": "只检验'平均隔夜收益能否预测未来 20 日收益'；方向事前写定为"
                      "反转（做多最低十分位），反向腿仅作诊断，见脚本头注释与 REPORT.md",
        "universe": universe,
        "data_source": data_source,
        "period": {"start": start, "end": end},
        "protocol": {
            "rebalance": "每月最后一个交易日收盘后算信号，次一交易日开盘买入",
            "holding_days": HOLD_DAYS,
            "long_only": True,
            "decile": "十分位等权",
            "cost_round_trip_pct": COST_ROUND_TRIP_PCT,
            "t_plus_1": "信号日收盘后交易，天然满足 T+1",
            "limit_up": "买入日开盘触及涨停价则跳过不计",
            "limit_down": "卖出日跌停顺延至多 5 日，仍跌停则强制按收盘卖出",
            "st_filter": "信号日名称以 ST/*ST 开头剔除",
            "survivorship_bias": "成分表为抓取当日的中证 500 现成分，非历史成分",
        },
        "factors": results,
        "benchmark_csi500": benchmark,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="离线验证隔夜收益因子（ONRET20/ONRET5）")
    ap.add_argument("--start", default="2021-01-01")
    ap.add_argument("--end", default="2025-12-31")
    ap.add_argument("--index", default="000905", help="成分指数代码，默认中证 500")
    ap.add_argument("--cache-dir", default="data_cache/overnight")
    ap.add_argument("--out", default="", help="结果 JSON 路径，留空只打印")
    ap.add_argument("--sleep", type=float, default=1.5, help="逐只抓取间隔秒数")
    ap.add_argument("--max-retries", type=int, default=3)
    ap.add_argument("--source", choices=["em", "sina"], default="em",
                    help="数据源：em=东财（默认），sina=新浪（东财限流时的备用，"
                         "换手率=成交量/流通股本，口径与东财一致）")
    ap.add_argument("--stocks-limit", type=int, default=0, help="只抓前 N 只（调试用）")
    ap.add_argument("--fetch-only", action="store_true")
    ap.add_argument("--synthetic", action="store_true", help="合成数据测试，不联网")
    ap.add_argument("--synthetic-stocks", type=int, default=60)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    if args.synthetic:
        panel = synthetic_panel(args.synthetic_stocks, seed=args.seed)
        result = run(panel, None, args.start, args.end, "synthetic")
    else:
        print("抓成分表 ...", flush=True)
        cons = fetch_constituents(args.index)
        codes = cons["code"].tolist()
        if args.stocks_limit:
            codes = codes[: args.stocks_limit]
        print(f"成分 {len(codes)} 只（数据源 {args.source}）", flush=True)
        names = dict(zip(cons["code"], cons["name"]))
        panel = load_or_fetch_panel(codes, args.start, args.end,
                                    Path(args.cache_dir), args.sleep,
                                    args.max_retries, args.source, names)
        print(f"拿到数据 {len(panel)}/{len(codes)} 只", flush=True)
        if args.fetch_only:
            print("fetch-only：只抓数据，不跑回测。")
            return
        if not panel:
            print("没有拿到任何数据，退出。", file=sys.stderr)
            sys.exit(2)
        index_df = None
        try:
            if args.source == "sina":
                index_df = fetch_index_daily_sina(args.index, args.start, args.end)
            else:
                index_df = fetch_index_daily(args.index, args.start, args.end)
        except Exception as exc:  # noqa: BLE001 - 基准抓不到不阻塞主回测
            print(f"指数日线抓取失败（基准将缺失）：{exc}", flush=True)
        result = run(panel, index_df, args.start, args.end,
                     f"CSI500({args.index})@{pd.Timestamp.now().date()}",
                     data_source=args.source)

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        print(f"结果已写 {args.out}")


if __name__ == "__main__":
    main()
