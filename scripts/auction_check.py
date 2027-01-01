# -*- coding: utf-8 -*-
"""开盘竞价复核：09:21（北京时间）用集合竞价状态复核昨晚的选股。

背景：AlphaSift 每天收盘后筛出次日选股，写在 docs/data/picks/<日期>/summary.json；
次日 09:15–09:25 是集合竞价，价格会动——09:20 之后不能撤单，但仍可下买单，
09:25 定开盘价，09:30 开始连续竞价。本脚本在 09:21 触发（workflow 定时），
用当时的竞价状态给每只昨晚的选股一个结论，提交后约 09:23 能在页面上看到，
还剩约 2 分钟竞价时间可以下单。

只做规则判断，不跑 LLM。输入：
  - 昨晚选股：docs/data/picks/ 下最近一个日期的 summary.json
    （latest.cn[]，每只 pick 有 rank/code/name/industry/price/final_score）
  - 竞价行情：腾讯免费行情接口 qt.gtimg.cn（不用 Key），
    09:21 时返回的是指示性竞价（撮合价、昨收）；但腾讯的成交量字段
    在集合竞价时段恒为 0（当日累计量，09:25 撮合前没有成交），
    所以竞价量改从东财、同花顺、新浪三路并行取（东财 push2
    ulist.np 的 f5、同花顺 realhead 的 field 13、新浪 hq 的
    第 8 字段），哪个先给数用哪个；三路都拿不到时回落到腾讯，
    为 0 则按未取到处理，不拿 0 算量比。
  - 5 日均量：新浪免费日 K（CN_MarketDataService.getKLineData），
    只用来算量比的分母；新浪失败时用东财历史 K 线兜底
    （push2his，f56 已是手，不用除 100）。
输出：
  docs/data/auction/<YYYY-MM-DD>.json（前端接线后由 merge_data.py 并进 latest.json）

结论规则（与用户约定的阈值，一个字不改）：
  - 涨幅 > +5%            → 高开勿追（开盘涨幅已吃掉预期）
  - +3% < 涨幅 ≤ +5%      → 谨慎，减半
  - -2% ≤ 涨幅 ≤ +3%      → 值得入
  - 涨幅 < -2%            → 跳空走弱，谨慎（低开，先查有无利空再决定）
  量比叠加（只追加到理由里，不单独改结论；只看上涨的）：
  - 量比 > 2 且上涨 → 资金强；量比 < 1 且上涨 → 量能不足。
  量比的定义：竞价量（手）/ 5 日均量（手）再除以 24——
  竞价只有 10 分钟，一天交易 240 分钟，所以分母是“10 分钟窗口的平均量”
  （5 日均量 / 24）；再按取数时已过的竞价分钟数折算
  （09:21 时只过了 6 分钟，分母再 ×6/10），量比 1 就是到目前为止的
  平均速度，>2 是两倍速度，直接拿竞价量比全日均量会永远 <1，
  那个比法没有意义。
  理由里一定写清数字（竞价价、涨幅、量比），不编基本面。

其它约定：
  - 同一只股被多个策略选中时只留一条，取最高分，记下所有选中它的策略；
  - 行情取不到 → 该只记一条 error，不影响其他只；
  - 休市日（行情拿到了，但时间戳不是今天）→ 写空结果，退出 0；
  - 早于 09:15 的运行（集合竞价还没开始）→ 不写文件直接退出，避免误判休市；
  - 当天已有 market_open=True 的好记录 → 不覆盖直接退出（2026-12-07
    17:52 GitHub 定时晚到重跑覆盖了 09:26 补好的 50/50 量比）；market_open
    为 null 的记录可以被后面的重跑覆盖；--force 可绕过（手动恢复重跑用）；
  - 整批行情拉不到（网络问题）→ 写带 error 的结果，market_open 为 null，
    不报「休市」，退出 0；
  - 选股的交易日一定写进输出（picks_trade_date），不拿过期数据冒充当天的；
    如果选股比今天早 3 天以上，小结里会提醒一句。

用法：
  python3 scripts/auction_check.py [--date YYYY-MM-DD] [--data-dir docs/data] [--force]
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date as date_cls
from datetime import timedelta
from pathlib import Path

from common import (
    load_json,
    now_cst_hhmm,
    now_cst_iso,
    repo_root,
    save_json,
    setup_logging,
    today_cst,
    trading_days_between,
)
from market_regime import BRAKE_FACTORS, SEVERITY, STATE_LABELS, load_brake

log = setup_logging("auction_check")

TENCENT_URL = "https://qt.gtimg.cn/q={codes}"
SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/"
    "CN_MarketDataService.getKLineData?symbol={symbol}&scale=240&ma=no&datalen=6"
)
# 东财：竞价量 + 5 日均量兜底。腾讯 qt 的成交量字段在集合竞价时段恒为 0
#（当日累计量，09:25 撮合前没有成交），所以竞价量改从东财取；但注意
# 东财在 09:25 前也返回 0（2026-12-03 探针证实：四家在 09:25 前全为 0，
# 没有“指示性撮合量”这个字段），09:25 撮合后才有量——09:21 复核的量比
# 由 09:26 补量一趟填。注意 ulist.np/get 的字段号与 stock/get 不同：
# 不同：这里成交量是 f5（手），代码是 f12——stock/get 里 f47 才是量，
# ulist 里 f47 是别的大数，千万别用错。东财 push2 从 GitHub Actions
# 机房时好时坏，取不到就回落到腾讯（为 0 时按未取到处理，不拿 0 算量比）。
EASTMONEY_QUOTE_URL = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get"
    "?secids={secids}&fields=f5,f12&fltt=2"
)
EASTMONEY_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&klt=101&fqt=1&beg={beg}&end={end}"
    "&fields1=f1,f2,f3,f4,f5&fields2=f51,f52,f53,f54,f55,f56,f57"
)
EM_QUOTE_TIMEOUT = 8
EM_KLINE_TIMEOUT = 15
# 竞价量多源：东财、同花顺、新浪三路并行取，哪个先给数用哪个。
# 东财 push2 从 GitHub Actions 机房时好时坏（常 502），同花顺
# realhead 与新浪 hq 是另外两路独立源；三路都拿不到才回落腾讯
#（腾讯竞价时段恒为 0），为 0 时按未取到处理，不拿 0 算量比。
# 注意各家量的单位：东财 f5 已是手；同花顺 field 13 与新浪第 8
# 字段都是股，要除 100 才是手。
TONGHUASHUN_QUOTE_URL = "http://d.10jqka.com.cn/v2/realhead/hs_{code}/last.js"
SINA_QUOTE_URL = "https://hq.sinajs.cn/list={symbols}"
THS_QUOTE_TIMEOUT = 5
SINA_QUOTE_TIMEOUT = 8
THS_WORKERS = 8
QUOTE_TIMEOUT = 30
QUOTE_RETRIES = 1
KLINE_TIMEOUT = 15
KLINE_WORKERS = 8

# 结论阈值（与用户约定的，不改）
CHASE_LIMIT = 5.0    # 高于此 → 高开勿追
HALF_LIMIT = 3.0     # 高于此 → 谨慎，减半
WEAK_LIMIT = -2.0    # 低于此 → 跳空走弱，谨慎
STRONG_RATIO = 2.0   # 量比高于此且上涨 → 资金强
WEAK_RATIO = 1.0     # 量比低于此且上涨 → 量能不足

NOTE = (
    "结论按约 09:21 的集合竞价状态算出，不是 09:25 的最终开盘价；"
    "最后几分钟价格仍可能变动，下单前以实际开盘价为准，"
    "开盘价冲出阈值时仍按规则不追。"
    "若运行时间已过 09:30（开盘后补跑），则改用开盘价算涨幅、量比不显示，"
    "因为盘中累计量没法和 10 分钟竞价窗口比。"
)


def _tencent_symbol(code: str) -> str:
    """A 股代码转腾讯行情前缀：6 开头上交所，其余深交所。"""
    return ("sh" if code.startswith("6") else "sz") + code


def _sina_symbol(code: str) -> str:
    """A 股代码转新浪日 K 前缀（小写）。"""
    return ("sh" if code.startswith("6") else "sz") + code


def _eastmoney_secid(code: str) -> str:
    """A 股代码转东财 secid：6 开头沪市 1.，其余深市 0.。"""
    return ("1." if code.startswith("6") else "0.") + code


def fetch_eastmoney_volumes(codes: list[str]) -> dict[str, int]:
    """东财批量行情取竞价量（ulist.np/get 的 f5，手）。集合竞价时段东财
    也返回 0（2026-12-03 探针证实：四家在 09:25 前全为 0），09:25 撮合
    后才有量；所以 09:21 复核时量比算不出，缺的量由 09:26 补量一趟填。
    只收 >0 的；取不到或为 0 时返回空 dict，调用方再用腾讯的量。
    失败不抛异常、不重试（快失败，不拖慢复核）。"""
    secids = ",".join(_eastmoney_secid(c) for c in codes)
    try:
        req = urllib.request.Request(
            EASTMONEY_QUOTE_URL.format(secids=secids),
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=EM_QUOTE_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        log.warning("拉取东财竞价量失败：%s", exc)
        return {}
    out: dict[str, int] = {}
    for item in (payload.get("data") or {}).get("diff") or []:
        code = str(item.get("f12") or "")
        vol = item.get("f5")
        if code and isinstance(vol, (int, float)) and vol > 0:
            out[code] = int(vol)
    return out


def fetch_tonghuashun_volumes(codes: list[str]) -> dict[str, int]:
    """同花顺 realhead 取竞价量。单只一个请求（批量接口不支持多码），
    用线程池并行拉；items 里 field 13 是成交量（股），除 100 得手。
    只收 >0 的；失败不抛异常。"""
    def _one(code: str) -> tuple[str, int | None]:
        try:
            req = urllib.request.Request(
                TONGHUASHUN_QUOTE_URL.format(code=code),
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=THS_QUOTE_TIMEOUT) as resp:
                text = resp.read().decode("utf-8", errors="ignore")
            start = text.find("(")
            end = text.rfind(")")
            if start < 0 or end <= start:
                return code, None
            payload = json.loads(text[start + 1 : end])
            vol = (payload.get("items") or {}).get("13")
            if isinstance(vol, (int, float, str)):
                try:
                    v = float(vol) / 100.0  # 股 → 手
                except (TypeError, ValueError):
                    return code, None
                if v > 0:
                    return code, int(v)
            return code, None
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            log.warning("拉取 %s 同花顺行情失败：%s", code, exc)
            return code, None

    with ThreadPoolExecutor(max_workers=THS_WORKERS) as pool:
        results = list(pool.map(_one, codes))
    return {c: v for c, v in results if v is not None}


def fetch_sina_volumes(codes: list[str]) -> dict[str, int]:
    """新浪 hq.sinajs.cn 批量取竞价量。第 8 字段是成交量（股），除 100 得手。
    必须带 Referer，否则返回 Forbidden。只收 >0 的；失败不抛异常。"""
    symbols = ",".join(_sina_symbol(c) for c in codes)
    try:
        req = urllib.request.Request(
            SINA_QUOTE_URL.format(symbols=symbols),
            headers={
                "User-Agent": "Mozilla/5.0",
                "Referer": "https://finance.sina.com.cn",
            },
        )
        with urllib.request.urlopen(req, timeout=SINA_QUOTE_TIMEOUT) as resp:
            text = resp.read().decode("gbk", errors="ignore")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        log.warning("拉取新浪竞价量失败：%s", exc)
        return {}
    out: dict[str, int] = {}
    for line in text.splitlines():
        m = re.match(r'var hq_str_(sh|sz)(\d+)="([^"]*)";?\s*$', line.strip())
        if not m:
            continue
        code = m.group(2)
        fields = m.group(3).split(",")
        if len(fields) < 9:
            continue
        try:
            vol = float(fields[8]) / 100.0  # 股 → 手
        except (TypeError, ValueError):
            continue
        if vol > 0:
            out[code] = int(vol)
    return out


def fetch_auction_volumes(codes: list[str]) -> dict[str, int]:
    """竞价量多源并行取：东财、同花顺、新浪三路同时拉，合并时按
    东财 > 同花顺 > 新浪的优先级，第一个 >0 的为准。任一路失败
    不影响其他路；三路都拿不到返回空 dict，调用方再用腾讯的量。"""
    with ThreadPoolExecutor(max_workers=3) as pool:
        fut_em = pool.submit(fetch_eastmoney_volumes, codes)
        fut_ths = pool.submit(fetch_tonghuashun_volumes, codes)
        fut_sina = pool.submit(fetch_sina_volumes, codes)
        em_vols = fut_em.result()
        ths_vols = fut_ths.result()
        sina_vols = fut_sina.result()
    merged: dict[str, int] = {}
    for code in codes:
        v = em_vols.get(code) or ths_vols.get(code) or sina_vols.get(code)
        if v:
            merged[code] = v
    log.info(
        "竞价量取数：东财 %d 只、同花顺 %d 只、新浪 %d 只，合并后 %d 只",
        len(em_vols),
        len(ths_vols),
        len(sina_vols),
        len(merged),
    )
    return merged


def _parse_quote_line(line: str) -> dict | None:
    """解析一行 v_sz002242="51~九阳股份~002242~45.27~41.90~42.82~981855~...~20261127135606~3.37~8.04~..."。

    字段（按 ~ 切）：0 市场，1 名称，2 代码，3 现价（竞价时为指示性撮合价），
    4 昨收，5 今开，6 成交量（手；竞价时为已撮合量），
    ……，时间戳（14 位数字 YYYYMMDDHHMMSS），随后是涨跌额、涨跌幅。
    涨跌幅优先读时间戳后第 2 个字段，读不到就用（现价-昨收）/昨收算。
    """
    m = re.match(r'v_\w+="([^"]*)";?\s*$', line.strip())
    if not m:
        return None
    fields = m.group(1).split("~")
    if len(fields) < 7:
        return None
    name = fields[1]
    code = fields[2]
    try:
        price = float(fields[3])
        prev_close = float(fields[4])
        volume = int(float(fields[6]))
    except (TypeError, ValueError):
        return None
    # 今开（字段 5）：竞价时还没定（为 0 或空），开盘后才有。晚跑时用它算开盘涨幅。
    open_price = None
    if len(fields) > 5:
        try:
            v = float(fields[5])
            if v > 0:
                open_price = v
        except (TypeError, ValueError):
            open_price = None
    change_pct = None
    quote_time = None
    quote_date = None
    for i, f in enumerate(fields):
        if re.fullmatch(r"\d{14}", f or ""):
            quote_date = f[:8]
            quote_time = f"{f[8:10]}:{f[10:12]}"
            try:
                change_pct = float(fields[i + 2])
            except (IndexError, TypeError, ValueError):
                change_pct = None
            break
    if change_pct is None and prev_close:
        change_pct = round((price - prev_close) / prev_close * 100, 2)
    if change_pct is None:
        return None
    return {
        "code": code,
        "name": name,
        "price": price,
        "prev_close": prev_close,
        "open_price": open_price,
        "volume": volume,
        "change_pct": round(change_pct, 2),
        "quote_time": quote_time,
        "quote_date": quote_date,
    }


def fetch_quotes(codes: list[str]) -> dict[str, dict]:
    """一次请求拉全部代码的行情（含上证指数 sh000001 也放进来一起拉）。
    返回 code -> 行情 dict；整次请求失败或某只解析失败时，该只记 error，不抛异常。"""
    symbols = ",".join(_tencent_symbol(c) for c in codes)
    text = None
    last_exc: Exception | None = None
    for attempt in range(QUOTE_RETRIES + 1):
        try:
            req = urllib.request.Request(
                TENCENT_URL.format(codes=symbols),
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=QUOTE_TIMEOUT) as resp:
                text = resp.read().decode("gbk", errors="ignore")
            break
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_exc = exc
            log.warning("拉取腾讯行情失败（第 %d 次）：%s", attempt + 1, exc)
            if attempt < QUOTE_RETRIES:
                import time

                time.sleep(5)
    if text is None:
        return {c: {"error": f"行情拉取失败：{last_exc}"} for c in codes}
    quotes: dict[str, dict] = {}
    for line in text.splitlines():
        parsed = _parse_quote_line(line)
        if parsed is not None:
            quotes[parsed["code"]] = parsed
    for code in codes:
        if code not in quotes:
            quotes[code] = {"error": "行情无返回（可能停牌或代码有误）"}
    return quotes


def _eastmoney_avg5_volume(code: str) -> float | None:
    """东财历史 K 线取最近 5 根的均量（手）。失败返回 None，不抛异常。
    东财 K 线 f56 成交量单位已是手（与新浪的股不同），不用除 100。
    注意：2026-12-04 之前这个函数体曾以孤儿代码的形式落在
    fetch_auction_volumes 的 return 之后、没有任何 def——调用处
    fetch_avg5_volume_hands 走到兜底分支就报 NameError，整批崩掉。
    2026-12-04 起恢复为正常函数定义。"""
    today = today_cst()
    beg = (date_cls.fromisoformat(today) - timedelta(days=21)).strftime("%Y%m%d")
    end = today.replace("-", "")
    try:
        req = urllib.request.Request(
            EASTMONEY_KLINE_URL.format(
                secid=_eastmoney_secid(code), beg=beg, end=end
            ),
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(req, timeout=EM_KLINE_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        log.warning("拉取 %s 东财 K 线失败：%s", code, exc)
        return None
    klines = (payload.get("data") or {}).get("klines") or []
    vols = []
    for line in klines[-5:]:
        try:
            vols.append(float(line.split(",")[5]))
        except (IndexError, TypeError, ValueError):
            continue
    if not vols:
        return None
    return sum(vols) / len(vols)


def fetch_avg5_volume_hands(code: str) -> float | None:
    """新浪日 K 取最近 5 个完整交易日的均量（手）。失败返回 None。
    新浪先重试一次（SSL 握手超时多为瞬时网络抖动）；仍失败则用东财
    历史 K 线兜底（f56 已是手），都失败才返回 None。"""
    for attempt in range(2):
        try:
            req = urllib.request.Request(
                SINA_KLINE_URL.format(symbol=_sina_symbol(code)),
                headers={"User-Agent": "Mozilla/5.0"},
            )
            with urllib.request.urlopen(req, timeout=KLINE_TIMEOUT) as resp:
                bars = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if isinstance(bars, list) and bars:
                vols = []
                for bar in bars[-5:]:
                    try:
                        vols.append(float(bar["volume"]))
                    except (KeyError, TypeError, ValueError):
                        continue
                if vols:
                    return sum(vols) / len(vols) / 100.0  # 股 → 手
            break
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            log.warning("拉取 %s 日 K 失败（第 %d 次）：%s", code, attempt + 1, exc)
            if attempt == 0:
                import time

                time.sleep(2)
    return _eastmoney_avg5_volume(code)


def _safe_avg5_volume_hands(code: str) -> tuple[str, float | None]:
    """单只 5 日均量取数（带异常隔离）：任何异常只记这只为 None，
    绝不能拖垮整批。2026-12-04 的教训：pool.map 会把第一个异常
    抛出来杀掉全批，58 只全没出。"""
    try:
        return code, fetch_avg5_volume_hands(code)
    except Exception as exc:  # noqa: BLE001 - 单只失败必须就地消化
        log.warning("取 %s 5 日均量失败（已隔离，不影响其他只）：%s", code, exc)
        return code, None


def fetch_avg5_volumes(codes: list[str]) -> dict[str, float | None]:
    """并行拉多只的 5 日均量。单只失败只记这只为 None，不拖垮整批。"""
    with ThreadPoolExecutor(max_workers=KLINE_WORKERS) as pool:
        results = list(pool.map(_safe_avg5_volume_hands, codes))
    return dict(results)


def latest_picks_summary(data_dir: Path) -> tuple[str | None, dict | None]:
    """读 docs/data/picks/ 下最近一个日期目录的 summary.json。
    返回 (选股交易日, summary 原文)，没有则 (None, None)。
    选股交易日取各 run 的 date（都一样，如 2026-11-26）。"""
    picks_dir = data_dir / "picks"
    if not picks_dir.is_dir():
        return None, None
    for day_dir in sorted(picks_dir.iterdir(), reverse=True):
        if not day_dir.is_dir():
            continue
        data = load_json(day_dir / "summary.json")
        if isinstance(data, dict) and isinstance((data.get("latest") or {}).get("cn"), list):
            runs = data["latest"]["cn"]
            # 取各 run 里最新的日期，不能取第一个：部分策略停更时
            # summary 里混着旧日期的 run，第一个恰好是旧的就会把
            # 整个竞价池标成过期（2026-12-14 健康检查报竞价池
            # 过期用的 12-09，实际最新选股是 12-11）。
            run_dates = [
                run["date"]
                for run in runs
                if isinstance(run, dict) and run.get("date")
            ]
            trade_date = max(run_dates) if run_dates else None
            return trade_date or day_dir.name, data
    return None, None


def dedup_picks(summary: dict, trade_date: str | None = None) -> list[dict]:
    """把 summary.json 里各策略的选股按代码去重：同一只取最高分，
    记下选中它的全部策略。返回 [{code, name, industry, final_score, strategies}]。
    给了 trade_date 时只收该日期的 run：停更策略的旧选股不混进竞价池。"""
    best: dict[str, dict] = {}
    for run in (summary.get("latest") or {}).get("cn") or []:
        if not isinstance(run, dict):
            continue
        if trade_date and run.get("date") and run["date"] != trade_date:
            continue
        strategy = run.get("strategy", "")
        for p in run.get("picks") or []:
            if not isinstance(p, dict):
                continue
            code = str(p.get("code", "")).strip()
            if not re.fullmatch(r"\d{6}", code):
                continue
            score = p.get("final_score")
            score = score if isinstance(score, (int, float)) else 0.0
            cur = best.get(code)
            if cur is None:
                best[code] = {
                    "code": code,
                    "name": p.get("name", ""),
                    "industry": p.get("industry", ""),
                    "final_score": score,
                    "strategies": [strategy] if strategy else [],
                }
            else:
                if strategy and strategy not in cur["strategies"]:
                    cur["strategies"].append(strategy)
                if score > cur["final_score"]:
                    cur["final_score"] = score
                    cur["name"] = p.get("name", "") or cur["name"]
                    cur["industry"] = p.get("industry", "") or cur["industry"]
    return sorted(best.values(), key=lambda p: p["final_score"], reverse=True)


def verdict_for(change_pct: float) -> str:
    """按约定阈值给结论（边界：+5% 算谨慎减半，+3% 和 -2% 算值得入）。"""
    if change_pct > CHASE_LIMIT:
        return "高开勿追"
    if change_pct > HALF_LIMIT:
        return "谨慎，减半"
    if change_pct >= WEAK_LIMIT:
        return "值得入"
    return "跳空走弱，谨慎"


def _pct_text(pct: float) -> str:
    return f"{'+' if pct >= 0 else ''}{pct:.2f}%"


def build_reason(
    quote: dict, volume_ratio: float | None, price_label: str = "竞价"
) -> tuple[str, str]:
    """按规则拼一只股的复核理由。返回 (结论, 理由)。
    理由一定写清数字（竞价价/开盘价、涨幅、量比），不编基本面。
    price_label：按时跑是“竞价”，开盘后补跑是“开盘”（用开盘价算涨幅）。
    补跑时不显示量（盘中累计量没法和竞价窗口比）和量比。"""
    if "error" in quote:
        return "", f"竞价行情未取到（{quote['error']}），无法复核。"
    price = quote["price"]
    prev_close = quote["prev_close"]
    pct = quote["change_pct"]
    volume = quote["volume"]
    verdict = verdict_for(pct)
    reason = f"{price_label} {price} 元（昨收 {prev_close} 元），{_pct_text(pct)}"
    if price_label == "开盘":
        # 补跑：量是盘中累计量，不是竞价量，不显示；量比也不算
        reason += "；量比未取到（开盘后补跑）。"
    else:
        # 竞价量为 0 说明行情没给数（腾讯竞价时段恒为 0），不是真没量：
        # 明说未取到，不拿 0 去算量比（0.00 会误标“量能不足”）。
        if volume > 0:
            reason += f"；竞价量 {volume} 手"
        else:
            reason += "；竞价量未取到（行情返回 0 手）"
        if volume_ratio is None:
            reason += "，量比未取到。"
        else:
            reason += f"，量比 {volume_ratio:.2f}。"
    if verdict == "高开勿追":
        reason += "开盘涨幅已吃掉预期，不追。"
    elif verdict == "谨慎，减半":
        reason += "高开较多，减半参与。"
    elif verdict == "值得入":
        reason += "在买入区间内。"
    else:
        reason += "低开，先查有无利空再决定。"
    if pct > 0 and volume_ratio is not None:
        if volume_ratio > STRONG_RATIO:
            reason += "资金强。"
        elif volume_ratio < WEAK_RATIO:
            reason += "量能不足。"
    return verdict, reason


def auction_brake(data_dir: Path, date: str, index_pct) -> dict | None:
    """竞价刹车提示：昨晚市场状态（regime.json）+ 今早指数竞价修正，
    取更差者——竞价指数 ≤-2% 至少紧张、≤-3.5% 暴跌。只加提示数据，
    不改 verdict 判定和阈值（保回测口径）。无状态且指数无信号时
    返回 None，前端不显示横幅，行为与旧版一致。"""
    brake = load_brake(data_dir, date)
    state = brake["state"] if brake else None
    implied = None
    if isinstance(index_pct, (int, float)):
        if index_pct <= -3.5:
            implied = "freefall"
        elif index_pct <= -2:
            implied = "nervous"
    from_index = bool(implied and (state is None or SEVERITY[implied] > SEVERITY[state]))
    if from_index:
        state = implied
    if state is None:
        return None
    factor = BRAKE_FACTORS[state]
    label = STATE_LABELS[state]
    if factor == 0:
        note = f"市场{label}，刹车×0：今日不开新仓。"
    elif factor < 1:
        note = f"市场{label}，刹车×{factor}：建议仓位按 {factor} 倍下调。"
    else:
        note = f"市场{label}，刹车×1.0：建议照常。"
    if from_index:
        note = f"指数竞价 {index_pct:.2f}%，" + note
    return {
        "state": state,
        "label": label,
        "factor": factor,
        "note": note,
        "regime_date": brake["regime_date"] if brake else None,
    }


def check(data_dir: Path, date: str) -> dict:
    """跑一次竞价复核，返回要写进 auction/<date>.json 的内容。"""
    trade_date, summary = latest_picks_summary(data_dir)
    if summary is None:
        log.warning("没有找到选股 summary.json，无法复核")
        return {
            "date": date,
            "generated_at": now_cst_iso(),
            "note": NOTE,
            "picks_trade_date": None,
            "market_open": None,
            "market_regime": {"index_change_pct": None, "note": "无选股数据，未复核。"},
            "brake": auction_brake(data_dir, date, None),
            "picks": [],
            "summary": "没有找到昨晚的选股数据，无法复核。",
        }
    picks = dedup_picks(summary, trade_date)
    log.info("昨晚选股：交易日 %s，去重后 %d 只", trade_date, len(picks))
    codes = [p["code"] for p in picks] + ["000001"]
    quotes = fetch_quotes(codes)
    fetched = [q for c, q in quotes.items() if c != "000001" and "error" not in q]
    if not fetched:
        # 整批行情都没拿到：网络问题，不是休市——不能报「休市」，退出 0。
        log.warning("行情整批拉取失败，无法判断是否开市")
        index_quote = quotes.get("000001", {})
        return {
            "date": date,
            "generated_at": now_cst_iso(),
            "note": NOTE,
            "picks_trade_date": trade_date,
            "market_open": None,
            "market_regime": {
                "index_change_pct": index_quote.get("change_pct"),
                "note": "行情拉取失败，无法判断今日盘面。",
            },
            "brake": auction_brake(data_dir, date, index_quote.get("change_pct")),
            "picks": [
                {
                    "code": p["code"],
                    "name": p["name"],
                    "industry": p["industry"],
                    "prev_close": None,
                    "auction_price": None,
                    "change_pct": None,
                    "auction_volume": None,
                    "volume_ratio": None,
                    "final_score": p["final_score"],
                    "strategies": p["strategies"],
                    "verdict": "",
                    "reason": f"竞价行情未取到（{quotes[p['code']].get('error', '')}），无法复核。",
                    "error": quotes[p["code"]].get("error", ""),
                }
                for p in picks
            ],
            "summary": "行情拉取失败，无法判断今日盘面；按昨晚选股自行看盘。",
        }
    # 休市判断：行情拿到了，但时间戳都不是今天 → 今天没交易
    stamped_today = any(
        q.get("quote_date") == date.replace("-", "") for q in fetched
    )
    if not stamped_today:
        log.info("今日无行情时间戳（休市日），写空结果")
        return {
            "date": date,
            "generated_at": now_cst_iso(),
            "note": NOTE,
            "picks_trade_date": trade_date,
            "market_open": False,
            "market_regime": {
                "index_change_pct": None,
                "note": "今日休市（无交易），无竞价复核。",
            },
            "brake": auction_brake(data_dir, date, None),
            "picks": [],
            "summary": "今日休市（无交易），无竞价复核。",
        }
    # 是否开盘后补跑：行情时间戳 >= 09:30 说明集合竞价已结束，
    # 此时现价是盘中价、量是盘中累计量，都不能按竞价口径用。
    # 补跑改用开盘价算涨幅（开盘缺口才是要判断的），量比不算。
    late_run = False
    for q in fetched:
        qt = q.get("quote_time") or ""
        if qt >= "09:30":
            late_run = True
            break
    if late_run:
        log.info("开盘后补跑（行情时间已过 09:30）：改用开盘价算涨幅，不算量比")
    index_quote = quotes.get("000001", {})
    index_pct = index_quote.get("change_pct")
    # 补跑时指数也改用开盘价算（和个股一致），标签改为“开盘”
    index_label = "竞价"
    if late_run and index_quote.get("open_price") and index_quote.get("prev_close"):
        index_pct = round(
            (index_quote["open_price"] - index_quote["prev_close"])
            / index_quote["prev_close"] * 100, 2
        )
        index_label = "开盘"
    if isinstance(index_pct, (int, float)):
        regime_note = f"上证指数{index_label}{_pct_text(index_pct)}"
        if index_pct < -1:
            regime_note += "，低开超 1%，整体宜降仓或不做"
        regime_note += "。"
    else:
        regime_note = "指数行情未取到。"
    # 取数时已过的竞价分钟数（09:15 起算，夹在 1–10 分钟之间）：
    # 量比分母要按已过的时间折算，否则 09:21 只过了 6 分钟，
    # 用满 10 分钟的分母会把平均速度的股也算成“量能不足”。
    elapsed_min = 6  # 默认按 09:21 算
    for q in fetched:
        qt = q.get("quote_time") or ""
        m = re.fullmatch(r"(\d{2}):(\d{2})", qt)
        if m:
            elapsed_min = max(
                1, min(10, (int(m.group(1)) * 60 + int(m.group(2))) - (9 * 60 + 15))
            )
            break
    avg5 = fetch_avg5_volumes([p["code"] for p in picks])
    # 竞价量：东财、同花顺、新浪三路并行取，哪个先给数用哪个；三路都
    # 拿不到就回落到腾讯（竞价时恒为 0），为 0 时按未取到处理。
    em_vols = fetch_auction_volumes([p["code"] for p in picks])
    rows = []
    for p in picks:
        quote = quotes.get(p["code"], {"error": "行情无返回"})
        if "error" in quote:
            verdict, reason = build_reason(quote, None)
            rows.append(
                {
                    "code": p["code"],
                    "name": p["name"],
                    "industry": p["industry"],
                    "prev_close": None,
                    "auction_price": None,
                    "change_pct": None,
                    "auction_volume": None,
                    "volume_ratio": None,
                    "final_score": p["final_score"],
                    "strategies": p["strategies"],
                    "verdict": verdict,
                    "reason": reason,
                    "error": quote.get("error", ""),
                }
            )
            continue
        # 补跑：用开盘价重算涨幅，价格字段也换成开盘价，量比置空
        price_label = "竞价"
        if late_run and quote.get("open_price") and quote.get("prev_close"):
            open_pct = round(
                (quote["open_price"] - quote["prev_close"]) / quote["prev_close"] * 100, 2
            )
            quote = dict(quote)
            quote["price"] = quote["open_price"]
            quote["change_pct"] = open_pct
            price_label = "开盘"
        avg5_hands = avg5.get(p["code"])
        # 竞价量：优先东财（指示性撮合量），其次腾讯；为 0 时不算量比
        #（0.00 会误标“量能不足”，应显示“量比未取到”）。
        auction_vol = em_vols.get(p["code"])
        if not isinstance(auction_vol, (int, float)) or auction_vol <= 0:
            auction_vol = quote["volume"]
        if auction_vol > 0:
            quote = dict(quote)
            quote["volume"] = auction_vol
        volume_ratio = None
        if (
            not late_run
            and isinstance(avg5_hands, (int, float))
            and avg5_hands > 0
            and auction_vol > 0
        ):
            # 竞价 10 分钟 vs 全天 240 分钟：分母取 5 日均量 / 24，
            # 再按已过的竞价分钟数折算（09:21 时 ×6/10）
            volume_ratio = round(
                auction_vol / (avg5_hands / 24.0 * (elapsed_min / 10.0)), 2
            )
        verdict, reason = build_reason(quote, volume_ratio, price_label)
        rows.append(
            {
                "code": p["code"],
                "name": p["name"] or quote.get("name") or "",
                "industry": p["industry"],
                "prev_close": quote["prev_close"],
                "auction_price": quote["price"],
                "change_pct": quote["change_pct"],
                "auction_volume": quote["volume"],
                "volume_ratio": volume_ratio,
                "final_score": p["final_score"],
                "strategies": p["strategies"],
                "verdict": verdict,
                "reason": reason,
                "error": "",
            }
        )
    n_ok = sum(1 for r in rows if r["verdict"] == "值得入")
    n_chase = sum(1 for r in rows if r["verdict"] == "高开勿追")
    n_half = sum(1 for r in rows if r["verdict"] == "谨慎，减半")
    n_weak = sum(1 for r in rows if r["verdict"] == "跳空走弱，谨慎")
    n_err = sum(1 for r in rows if r["error"])
    parts = [f"昨日 {len(rows)} 只选股（交易日 {trade_date}）"]
    if n_ok:
        parts.append(f"{n_ok} 只值得入")
    if n_half:
        parts.append(f"{n_half} 只谨慎减半")
    if n_chase:
        parts.append(f"{n_chase} 只高开勿追")
    if n_weak:
        parts.append(f"{n_weak} 只跳空走弱")
    if n_err:
        parts.append(f"{n_err} 只行情未取到")
    # 选股过期提醒：按交易日算（2027-01-01 修）。旧版按自然日 >3 天，
    # 元旦长假后周一（选股 12-31、今天 01-04，隔 4 个自然日）会误报
    # 过期。正常选股是上一个交易日的，中间隔 0 个交易日；隔了 ≥1 个
    # 交易日说明中间有晚选股没更新，才提醒。
    missed = trading_days_between(trade_date, date)
    if missed is not None and missed >= 1:
        parts.append(
            f"注意：选股是 {trade_date} 的，中间隔了 {missed} 个交易日没更新，已过期"
        )
    summary_text = "；".join(parts) + "。"
    return {
        "date": date,
        "generated_at": now_cst_iso(),
        "note": NOTE,
        "picks_trade_date": trade_date,
        "market_open": True,
        "market_regime": {"index_change_pct": index_pct, "note": regime_note},
        "brake": auction_brake(data_dir, date, index_pct),
        "picks": rows,
        "summary": summary_text,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="开盘竞价复核：09:21 用集合竞价状态复核昨晚的选股，输出结论。"
    )
    parser.add_argument(
        "--date", default="", help="交易日 YYYY-MM-DD，默认今天（北京时间）"
    )
    parser.add_argument(
        "--data-dir", default="", help="数据目录，默认 docs/data"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制重跑：绕过已有好记录不覆盖的关卡（手动恢复重跑用）",
    )
    args = parser.parse_args()

    date = args.date or today_cst()
    data_dir = Path(args.data_dir) if args.data_dir else repo_root() / "docs" / "data"

    # 集合竞价 09:15 才开始：早于 09:15 的运行拿不到今天的行情时间戳，
    # 会误判成休市并写一条空记录（2026-12-02 凌晨 01:27 GitHub 定时晚到
    # 16 小时就是这么干的）。未到时间直接退出，不写文件，等 09:21 的正常运行。
    # 只拦当天的复核，--date 指定过去日期的补跑不受影响。
    if date == today_cst() and now_cst_hhmm() < "09:15":
        log.info("未到 09:15 集合竞价时间，不写竞价复核，等正常运行")
        return

    # 已有好记录时不覆盖：09:21 的记录是权威的，09:26 补量已经把量比和
    # filled_at 写进去了；GitHub 自带定时晚到的重跑只会重算一遍结论，还会把
    # 补好的量比全清掉（2026-12-07 17:52 晚到重跑覆盖了 09:26 补量
    # commit 6e81e51 的 50/50 量比，commit 35fb3b8）。只拦当天的复核，
    # --date 指定过去日期的补跑不受影响；--force 可绕过。
    # 只有 market_open=True 的记录才拦：09:21 那趟行情拉不到（market_open
    # 为 null）时，后面的重跑可以补一张好记录。
    if date == today_cst() and not args.force:
        out_path = data_dir / "auction" / f"{date}.json"
        existing = load_json(out_path)
        if isinstance(existing, dict) and existing.get("market_open") is True:
            log.info("今日已有竞价复核好记录（market_open=True），不覆盖，保留 09:26 补量结果")
            return

    result = check(data_dir, date)
    out_path = data_dir / "auction" / f"{date}.json"
    save_json(out_path, result)
    log.info("已写 %s（market_open=%s）", out_path, result["market_open"])
    log.info("小结：%s", result["summary"])


if __name__ == "__main__":
    main()
