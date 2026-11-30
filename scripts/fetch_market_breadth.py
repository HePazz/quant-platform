#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
市场宽度爬虫：抓取 A 股涨跌家数、涨跌停家数、两市成交额，写进 docs/data/market_breadth.json，
供 DSA 大盘复盘优先读取（见 patches/dsa-market-stats.patch）。

背景：DSA 的 get_market_stats 走 TickFlow（付费，未配）→ efinance（东财）→ akshare
（东财/新浪），免费源在 GitHub Actions 机房 IP 上拿不到（东财 clist 502、新浪 403、
腾讯超时），导致复盘里涨跌家数/成交额长期为 0。本脚本直接调各源的公开接口，
按顺序试，能拿到哪个算哪个，不依赖任何 API key。

数据源（按优先级）：
  1. 东财 push2 clist：全 A 股实时行情，一次取全量，自己算宽度（最全）。
  2. 新浪 Market_Center.getHQNodeData：全 A 股行情，每页 100 条循环翻页，备用。

输出 JSON：
  {"date": "2026-11-30", "up_count": 1234, "down_count": 3456, "flat_count": 12,
   "limit_up_count": 56, "limit_down_count": 7, "total_amount": 12345.6,
   "source": "eastmoney", "complete": true}
  total_amount 单位：亿元。

用法：
  python scripts/fetch_market_breadth.py [--out docs/data/market_breadth.json] [--date 2026-11-30]
  退出码 0 = 拿到完整宽度；1 = 全部失败。
"""
import argparse
import json
import sys
import time
import urllib.request
import urllib.error

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"}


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


def fetch_eastmoney():
    """东财 push2 全 A 股行情。返回 rows 或抛异常。"""
    rows = []
    pn = 1
    total = None
    while True:
        url = (
            "https://push2.eastmoney.com/api/qt/clist/get?pn=%d&pz=5000&po=1&np=1"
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
        if len(rows) >= total or len(diff) < 5000:
            break
        pn += 1
        time.sleep(0.5)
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
        if page > 80:  # 安全上限（全 A 约 5300 只）
            break
        time.sleep(0.2)
    if len(rows) < 1000:
        raise ValueError(f"sina rows too few: {len(rows)}")
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/data/market_breadth.json")
    ap.add_argument("--date", default=None)
    args = ap.parse_args()
    date = args.date or time.strftime("%Y-%m-%d", time.localtime(time.time() + 8 * 3600))

    result = {"date": date, "complete": False, "source": None}
    errors = {}

    for name, fn in (("eastmoney", fetch_eastmoney), ("sina", fetch_sina)):
        try:
            rows = fn()
            result.update(compute_breadth(rows))
            result["source"] = name
            result["complete"] = True
            result["stocks"] = len(rows)
            print(f"[breadth] source={name} rows={len(rows)} "
                  f"up={result['up_count']} down={result['down_count']} "
                  f"flat={result['flat_count']} limit_up={result['limit_up_count']} "
                  f"limit_down={result['limit_down_count']} amount={result['total_amount']}亿")
            break
        except Exception as e:
            errors[name] = f"{type(e).__name__}: {e}"
            print(f"[breadth] source={name} FAILED: {errors[name]}", file=sys.stderr)

    if not result["complete"]:
        print("[breadth] all sources failed", file=sys.stderr)

    result["errors"] = errors
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"[breadth] wrote {args.out}")
    return 0 if result["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
