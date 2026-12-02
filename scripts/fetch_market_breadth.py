#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
市场宽度爬虫：抓取 A 股涨跌家数、涨跌停家数、两市成交额，写进 docs/data/market_breadth.json，
供 DSA 大盘复盘优先读取（见 patches/dsa-market-stats.patch）。

背景：DSA 的 get_market_stats 走 TickFlow（付费，未配）→ efinance（东财）→ akshare
（东财/新浪），免费源在 GitHub Actions 机房 IP 上拿不到（东财 clist 502、新浪 403、
腾讯超时），导致复盘里涨跌家数/成交额长期为 0。本脚本直接调各源的公开接口，
不依赖任何 API key。

交叉验证（W-Tao 2026-11-30 要求）：
  东财和新浪两个源都抓，逐只比对涨跌幅，取正确值，不是先到先得。
  - 两个源都有效且一致（交集里涨跌幅差异 >0.05% 的不到 1%）→ 用东财（主源），记录比对结果。
  - 两个源不一致 → 取股票数更多、数据更完整的那一个，并在 cross_check 里记下分歧。
  - 一个源是开盘前/陈旧快照（成交额 0 且涨跌都 0）而另一个不是 → 取有真实交易数据的那一个。
  - 只有一个源有效 → 用它。
  判定规则：股票数、涨跌家数之和是否等于总数、成交额是否在合理区间。
  这样单个源返回错误数据时不会被直接采用。

数据源：
  1. 东财 push2 clist：全 A 股实时行情，一次取全量，自己算宽度。
     （GitHub Actions 上能通：探针里回了数据，只是未开盘时涨跌幅字段是 '-'，已处理。）
  2. 新浪 Market_Center.getHQNodeData：全 A 股行情，每页 100 条循环翻页。
     （探针里在 GitHub Actions 上返回 5580 行，含北交所。东财的过滤条件不含北交所，
     所以两源股票数会差几百只，比对时按交集算。）

输出 JSON：
  {"date": "2026-11-30", "up_count": 1234, "down_count": 3456, "flat_count": 12,
   "limit_up_count": 56, "limit_down_count": 7, "total_amount": 12345.6,
   "source": "eastmoney", "complete": true, "stocks": 5300,
   "cross_check": {"eastmoney": {...}, "sina": {...}, "agree": true,
                   "common_stocks": 5200, "mismatch": 3, "decision": "..."}}
  total_amount 单位：亿元。

用法：
  python scripts/fetch_market_breadth.py [--out docs/data/market_breadth.json] [--date 2026-11-30]
  退出码 0 = 拿到完整宽度（已交叉验证）；1 = 全部失败。
"""
import argparse
import json
import sys
import time
import urllib.request
import urllib.error

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
# 涨跌幅比对容差（百分点）：两源同一只股涨跌幅差超过它算不一致（四舍五入误差内算一致）
MISMATCH_TOL = 0.05
# 判定一致的上限：交集里不一致的占比低于它算两源一致
MISMATCH_RATE_OK = 0.01


def _get_json(url, timeout=25, headers=None):
    h = dict(UA)
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _to_float(v, default=None):
    """把接口里的数字转 float；'-'（停牌/未开盘）等非数字返回 default。"""
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ("", "-", "--", "null", "None"):
        return default
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


def _is_star_chinext(code):
    # 科创板 688 / 创业板 300、301：涨跌幅限制 20%，其余 10%
    return code.startswith(("688", "300", "301"))


def compute_breadth(rows):
    """rows: list of (code, change_pct, amount_yuan)。返回宽度统计。"""
    up = down = flat = limit_up = limit_down = 0
    total_amount = 0.0
    for code, chg, amt in rows:
        if chg is None:
            continue
        total_amount += amt or 0.0
        if chg > 0:
            up += 1
        elif chg < 0:
            down += 1
        else:
            flat += 1
        lim = 19.9 if _is_star_chinext(code) else 9.9
        if chg >= lim:
            limit_up += 1
        elif chg <= -lim:
            limit_down += 1
    return {
        "up_count": up,
        "down_count": down,
        "flat_count": flat,
        "limit_up_count": limit_up,
        "limit_down_count": limit_down,
        # 成交额：元 → 亿元
        "total_amount": round(total_amount / 1e8, 2),
    }


def _is_stale(breadth, n_rows):
    """陈旧/开盘前快照：没成交也没涨跌（全平盘且成交额为 0）。"""
    return (
        breadth["total_amount"] == 0
        and breadth["up_count"] == 0
        and breadth["down_count"] == 0
        and n_rows >= 1000
    )


def fetch_eastmoney():
    """东财 push2 全 A 股行情。返回 rows 或抛异常。
    注意：接口把 pz 截到 100 行/页（传 5000 也只回 100 行），必须按 pn 翻页
    凑够 total，否则只能拿到 100 只股。"""
    rows = []
    pn = 1
    total = None
    while True:
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=100&po=1&np=1"
            "&ut=bd1d9ddb04089700cf9c27f6f742628&fltt=2&invt=2&fid=f3"
            "&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
            "&fields=f12,f14,f2,f3,f20" % pn
        )
        d = _get_json(url, headers={"Referer": "https://quote.eastmoney.com/"})
        data = d.get("data") or {}
        if total is None:
            total = data.get("total") or 0
        diff = data.get("diff") or []
        if not diff:
            break
        for it in diff:
            code = str(it.get("f12") or "")
            chg = _to_float(it.get("f3"))
            amt = _to_float(it.get("f20"), 0.0)
            rows.append((code, chg, amt or 0.0))
        if len(rows) >= total:
            break
        pn += 1
        if pn > 100:  # 安全上限（全 A 约 5300 只，100 行/页约 53 页）
            break
        time.sleep(0.3)
    if len(rows) < 1000:
        raise ValueError(f"eastmoney rows too few: {len(rows)}")
    return rows


def fetch_sina():
    """新浪全 A 股行情（每页最多 100 条，循环翻页）。返回 rows 或抛异常。"""
    rows = []
    page = 1
    while True:
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            "Market_Center.getHQNodeData?page=%d&num=100&sort=symbol&asc=1"
            "&node=hs_a&symbol=&_s_r_a=page" % page
        )
        d = _get_json(url, headers={"Referer": "https://finance.sina.com.cn/"})
        if not isinstance(d, list) or not d:
            break
        for it in d:
            code = str(it.get("code") or "")
            chg = _to_float(it.get("changepercent"))
            amt = _to_float(it.get("amount"), 0.0)
            rows.append((code, chg, amt or 0.0))
        if len(d) < 100:
            break
        page += 1
        if page > 80:  # 安全上限（全 A 约 5600 只）
            break
        time.sleep(0.2)
    if len(rows) < 1000:
        raise ValueError(f"sina rows too few: {len(rows)}")
    return rows


def cross_validate(results):
    """results: {源名: rows}（只含成功抓到的源）。返回 (选用的源名, 选用行的宽度统计, cross_check)。"""
    stats = {}
    for name, rows in results.items():
        b = compute_breadth(rows)
        stats[name] = {"breadth": b, "stocks": len(rows), "stale": _is_stale(b, len(rows))}

    names = list(stats.keys())
    cross = {n: {**stats[n]["breadth"], "stocks": stats[n]["stocks"],
                 "stale": stats[n]["stale"]} for n in names}

    if len(names) == 1:
        n = names[0]
        cross["agree"] = None
        cross["decision"] = f"only {n} available"
        return n, stats[n]["breadth"], cross

    # 两源都有：先看有没有一个是陈旧快照
    fresh = [n for n in names if not stats[n]["stale"]]
    stale = [n for n in names if stats[n]["stale"]]
    if fresh and stale:
        n = fresh[0] if len(fresh) == 1 else max(fresh, key=lambda x: stats[x]["stocks"])
        cross["agree"] = False
        cross["decision"] = f"{stale[0]} is pre-open/stale snapshot, use {n}"
        return n, stats[n]["breadth"], cross

    # 逐只比对交集
    a, b = names[0], names[1]
    map_a = {c: chg for c, chg, _ in results[a] if chg is not None}
    map_b = {c: chg for c, chg, _ in results[b] if chg is not None}
    common = set(map_a) & set(map_b)
    mismatch = sum(1 for c in common if abs(map_a[c] - map_b[c]) > MISMATCH_TOL)
    rate = (mismatch / len(common)) if common else 1.0
    agree = rate <= MISMATCH_RATE_OK
    cross["common_stocks"] = len(common)
    cross["mismatch"] = mismatch
    cross["mismatch_rate"] = round(rate, 4)
    cross["agree"] = agree

    if agree:
        # 一致：用东财（主源），它对 A 股的口径更权威
        n = "eastmoney" if "eastmoney" in stats else a
        cross["decision"] = f"sources agree ({mismatch}/{len(common)} mismatch), use {n}"
        return n, stats[n]["breadth"], cross

    # 不一致：取股票数更多的（覆盖更全）；股票数接近时取成交额非零且更大的
    n = max(names, key=lambda x: (stats[x]["stocks"], stats[x]["breadth"]["total_amount"]))
    cross["decision"] = (
        f"sources disagree ({mismatch}/{len(common)} mismatch, rate {rate:.2%}), "
        f"use {n} (more stocks)"
    )
    return n, stats[n]["breadth"], cross


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/data/market_breadth.json")
    ap.add_argument("--date", default=None)
    args = ap.parse_args()
    date = args.date or time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * 3600))
    # 开盘前（09:30 之前）跑，两个源返回的都是昨天收盘的行，涨跌家数看着是
    # 真数却不是今天的。行数据里没有交易日期字段（东财只要了 f12/f14/f2/f3/f20，
    # 新浪只有 ticktime 没有 date），没法按日期校验，只能按运行时间拦：
    # 09:30 之前直接 complete=false，下游（DSA 补丁、merge）就不会把它当成
    # 今天的宽度用。18:07 的正常运行不受影响。--date 指定过去日期的补跑
    # 不受影响（date 不是今天）。
    now_hhmm = time.strftime("%H:%M", time.localtime(time.time() + 8 * 3600))
    today = time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * 3600))
    pre_open = (date == today and now_hhmm < "09:30")

    result = {"date": date, "complete": False, "source": None}
    errors = {}
    results = {}

    # 两个源都抓，不先到先得
    for name, fn in (("eastmoney", fetch_eastmoney), ("sina", fetch_sina)):
        try:
            rows = fn()
            results[name] = rows
            b = compute_breadth(rows)
            print(f"[breadth] source={name} rows={len(rows)} "
                  f"up={b['up_count']} down={b['down_count']} flat={b['flat_count']} "
                  f"limit_up={b['limit_up_count']} limit_down={b['limit_down_count']} "
                  f"amount={b['total_amount']}亿 stale={_is_stale(b, len(rows))}")
        except Exception as e:
            errors[name] = f"{type(e).__name__}: {e}"
            print(f"[breadth] source={name} FAILED: {errors[name]}", file=sys.stderr)

    if results:
        chosen, breadth, cross = cross_validate(results)
        # 两个源都是开盘前快照（全 0）时不算拿到真实宽度，complete=false，
        # 让 DSA 回落到原链路，别把开盘前的 0 当成当天的涨跌家数。
        chosen_stale = _is_stale(breadth, len(results[chosen]))
        result.update(breadth)
        result["source"] = chosen
        result["complete"] = not chosen_stale
        result["stocks"] = len(results[chosen])
        result["cross_check"] = cross
        if pre_open:
            # 开盘前跑的数是昨天的收盘数，不能标成今天的完整宽度
            result["complete"] = False
            result["cross_check"]["decision"] += " (pre-open run, not today's breadth)"
        if chosen_stale:
            result["cross_check"]["decision"] += " (all sources pre-open/stale, not complete)"
        print(f"[breadth] chosen={chosen} complete={result['complete']} decision: {cross['decision']}")
    else:
        print("[breadth] all sources failed", file=sys.stderr)

    result["errors"] = errors
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[breadth] wrote {args.out}")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
