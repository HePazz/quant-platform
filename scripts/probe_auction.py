#!/usr/bin/env python3
"""集合竞价指示量探针（临时脚本，验证通过后删除）。

背景：2026-12-02 09:21 实跑证实，东财/同花顺/新浪/腾讯四家的“成交量”
字段都是当日累计已成交量，09:25 撮合前恒为 0（诊断见
workspace/quant-audit-1202/AUCTION-VOLUME-1202.md）。本探针在竞价窗口内
每分钟采样四家接口的原始响应，事后扫哪一个字段在动，回答“竞价时段
到底有没有指示撮合量可取”。

用法：
  python3 scripts/probe_auction.py --date 2026-12-03
    # 正式跑：09:15–09:27（北京时间），每分钟整点采样一轮；
    # 09:15 前启动会等到 09:15，09:16 才启动从下一分钟开始；
    # 09:27 之后启动直接退出（错过窗口）。
  python3 scripts/probe_auction.py --rounds 2 --interval 3 --date 2026-12-02
    # 测试跑：立即跑 2 轮（开盘后数据，用来验证取数和写盘）。

样本股：运行时从仓库 latest.json 的 picks 里读（昨晚选股的前 5 只去重）；
读不到就扫 docs/data/picks/*/summary.json；再读不到用硬编码的 5 只。

输出：docs/data/probe/auction-<日期>.json，每轮追加写盘（中途挂了
也不丢已采的数据）；跑完在文件末尾写 summary，并打印小结。
只用标准库。
"""

import argparse
import json
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common import load_json, now_cst_iso, repo_root, save_json, setup_logging, today_cst

log = setup_logging("probe_auction")

BEIJING = timezone(timedelta(hours=8))
WINDOW_START = "09:15"
WINDOW_END = "09:27"  # 最后一轮 09:27（含 09:26/09:27 撮合后对照）
SAMPLE_LIMIT = 5
FALLBACK_CODES = ["601328", "000001", "600519", "000858", "002242"]

EASTMONEY_ULIST_URL = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get"
    "?secids={secids}&fields=f2,f3,f5,f6,f12,f13,f14,f15,f16,f17,f18&fltt=2"
)
# stock/get 的字段号与 ulist 不同：这里 f47 才是成交量（手），f49 是量比。
# 多拿一段字段，事后扫哪一个在竞价时段动。
EASTMONEY_GET_FIELDS = (
    "f43,f44,f45,f46,f47,f48,f49,f50,f51,f52,f57,f58,f60,f71,"
    "f116,f117,f162,f167,f168,f169,f170,f171,"
    "f191,f192,f193,f194,f195,f197,f198,f199,f200"
)
EASTMONEY_GET_URL = (
    "https://push2.eastmoney.com/api/qt/stock/get"
    "?secid={secid}&fields=" + EASTMONEY_GET_FIELDS
)
TONGHUASHUN_URL = "http://d.10jqka.com.cn/v2/realhead/hs_{code}/last.js"
SINA_URL = "https://hq.sinajs.cn/list={symbols}"
TENCENT_URL = "https://qt.gtimg.cn/q={codes}"

EM_TIMEOUT = 8
THS_TIMEOUT = 5
SINA_TIMEOUT = 8
TENCENT_TIMEOUT = 10
UA = {"User-Agent": "Mozilla/5.0"}


def _beijing_now() -> datetime:
    return datetime.now(BEIJING)


def _secid(code: str) -> str:
    return ("1." if code.startswith("6") else "0.") + code


def _sina_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def _tencent_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def load_sample_codes(root: Path) -> list[str]:
    """样本股：latest.json 的 picks → picks/*/summary.json → 硬编码。"""
    codes: list[str] = []

    def _add(code):
        if isinstance(code, str) and re.fullmatch(r"\d{6}", code) and code not in codes:
            codes.append(code)

    latest = load_json(root / "docs" / "data" / "latest.json")
    if isinstance(latest, dict):
        picks = latest.get("picks") or {}
        for group in picks.get("strategies") or []:
            for item in (group or {}).get("picks") or []:
                _add((item or {}).get("code"))
    if not codes:
        picks_dir = root / "docs" / "data" / "picks"
        if picks_dir.is_dir():
            for summary in sorted(picks_dir.glob("*/summary.json")):
                try:
                    text = summary.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for code in re.findall(r'"code"\s*:\s*"(\d{6})"', text):
                    _add(code)
                if codes:
                    break
    if not codes:
        log.info("读不到选股产物，用硬编码样本股")
        codes = list(FALLBACK_CODES)
    return codes[:SAMPLE_LIMIT]


def fetch_eastmoney_ulist(codes: list[str]) -> dict:
    """东财 ulist：整段原始 item 存下来（f5=成交量手，f2=现价，f6=成交额）。"""
    secids = ",".join(_secid(c) for c in codes)
    try:
        req = urllib.request.Request(
            EASTMONEY_ULIST_URL.format(secids=secids), headers=UA
        )
        with urllib.request.urlopen(req, timeout=EM_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return {"status": "error", "error": str(exc), "items": {}}
    items: dict[str, dict] = {}
    for item in (payload.get("data") or {}).get("diff") or []:
        code = str(item.get("f12") or "")
        if code:
            items[code] = dict(item)
    return {"status": "ok", "items": items}


def fetch_eastmoney_get(codes: list[str]) -> dict:
    """东财 stock/get：单只一个请求，并行拉；整段原始 data 存下来。"""
    def _one(code: str) -> tuple[str, dict | None, str | None]:
        try:
            req = urllib.request.Request(
                EASTMONEY_GET_URL.format(secid=_secid(code)), headers=UA
            )
            with urllib.request.urlopen(req, timeout=EM_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return code, None, str(exc)
        data = payload.get("data") or {}
        return code, dict(data), None

    items: dict[str, dict] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for code, data, err in pool.map(_one, codes):
            if data is not None:
                items[code] = data
            elif err:
                errors[code] = err
    status = "ok" if items else "error"
    out: dict = {"status": status, "items": items}
    if errors:
        out["errors"] = errors
    return out


def fetch_tonghuashun(codes: list[str]) -> dict:
    """同花顺 realhead：整段 items 原样存下来（items.13=成交量股）。"""
    def _one(code: str) -> tuple[str, dict | None, str | None]:
        try:
            req = urllib.request.Request(
                TONGHUASHUN_URL.format(code=code), headers=UA
            )
            with urllib.request.urlopen(req, timeout=THS_TIMEOUT) as resp:
                text = resp.read().decode("utf-8", errors="ignore")
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return code, None, str(exc)
        start = text.find("(")
        end = text.rfind(")")
        if start < 0 or end <= start:
            return code, None, "no JSONP parens"
        try:
            payload = json.loads(text[start + 1 : end])
        except ValueError as exc:
            return code, None, f"bad json: {exc}"
        items = payload.get("items") or {}
        return code, dict(items), None

    items: dict[str, dict] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        for code, data, err in pool.map(_one, codes):
            if data is not None:
                items[code] = data
            elif err:
                errors[code] = err
    status = "ok" if items else "error"
    out: dict = {"status": status, "items": items}
    if errors:
        out["errors"] = errors
    return out


def fetch_sina(codes: list[str]) -> dict:
    """新浪 hq：整行原文存下来（第 8 字段=成交量股）。"""
    symbols = ",".join(_sina_symbol(c) for c in codes)
    try:
        req = urllib.request.Request(
            SINA_URL.format(symbols=symbols),
            headers={**UA, "Referer": "https://finance.sina.com.cn"},
        )
        with urllib.request.urlopen(req, timeout=SINA_TIMEOUT) as resp:
            text = resp.read().decode("gbk", errors="ignore")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return {"status": "error", "error": str(exc), "lines": {}}
    lines: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r'var hq_str_(sh|sz)(\d+)="([^"]*)";?\s*$', line.strip())
        if m:
            lines[m.group(2)] = m.group(3)
    return {"status": "ok", "lines": lines}


def fetch_tencent(codes: list[str]) -> dict:
    """腾讯 qt：整行原文存下来（第 6 字段=成交量手，竞价时已知恒为 0）。"""
    symbols = ",".join(_tencent_symbol(c) for c in codes)
    try:
        req = urllib.request.Request(
            TENCENT_URL.format(codes=symbols), headers=UA
        )
        with urllib.request.urlopen(req, timeout=TENCENT_TIMEOUT) as resp:
            text = resp.read().decode("gbk", errors="ignore")
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return {"status": "error", "error": str(exc), "lines": {}}
    lines: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r'v_(sh|sz)(\d+)="([^"]*)";?\s*$', line.strip())
        if m:
            lines[m.group(2)] = m.group(3)
    return {"status": "ok", "lines": lines}


def _volume_hands(source: str, code: str, rec: dict):
    """每家取数记录里抽成交量（手），取不到/不是数返回 None。"""
    try:
        if source == "eastmoney_ulist":
            v = (rec.get("items") or {}).get(code, {}).get("f5")
            return float(v) if v is not None else None
        if source == "eastmoney_get":
            v = (rec.get("items") or {}).get(code, {}).get("f47")
            return float(v) if v is not None else None
        if source == "tonghuashun":
            v = (rec.get("items") or {}).get(code, {}).get("13")
            return float(v) / 100.0 if v is not None else None
        if source == "sina":
            fields = (rec.get("lines") or {}).get(code, "").split(",")
            return float(fields[8]) / 100.0 if len(fields) > 8 else None
        if source == "tencent":
            fields = (rec.get("lines") or {}).get(code, "").split("~")
            return float(fields[6]) if len(fields) > 6 else None
    except (TypeError, ValueError):
        return None
    return None


def one_round(codes: list[str]) -> dict:
    """一轮采样：五路并行拉，返回本轮记录。"""
    stamp = _beijing_now().strftime("%H:%M:%S")
    with ThreadPoolExecutor(max_workers=5) as pool:
        fut = {
            "eastmoney_ulist": pool.submit(fetch_eastmoney_ulist, codes),
            "eastmoney_get": pool.submit(fetch_eastmoney_get, codes),
            "tonghuashun": pool.submit(fetch_tonghuashun, codes),
            "sina": pool.submit(fetch_sina, codes),
            "tencent": pool.submit(fetch_tencent, codes),
        }
        recs = {name: f.result() for name, f in fut.items()}
    log.info(
        "采样 %s：东财ulist %s / 东财get %s / 同花顺 %s / 新浪 %s / 腾讯 %s",
        stamp,
        recs["eastmoney_ulist"]["status"],
        recs["eastmoney_get"]["status"],
        recs["tonghuashun"]["status"],
        recs["sina"]["status"],
        recs["tencent"]["status"],
    )
    return {"time": stamp, **recs}


def _numeric_fields(source: str, rec: dict, code: str) -> dict[str, float]:
    """一家里一只有空的数值字段（供事后扫“哪个字段在动”）。"""
    out: dict[str, float] = {}
    try:
        if source == "eastmoney_ulist":
            for k, v in ((rec.get("items") or {}).get(code) or {}).items():
                if isinstance(v, (int, float)):
                    out[k] = float(v)
        elif source == "eastmoney_get":
            for k, v in ((rec.get("items") or {}).get(code) or {}).items():
                if isinstance(v, (int, float)):
                    out[k] = float(v)
        elif source == "tonghuashun":
            for k, v in ((rec.get("items") or {}).get(code) or {}).items():
                try:
                    out[k] = float(v)
                except (TypeError, ValueError):
                    pass
        elif source in ("sina", "tencent"):
            sep = "," if source == "sina" else "~"
            fields = (rec.get("lines") or {}).get(code, "").split(sep)
            for i, v in enumerate(fields):
                try:
                    out[f"f{i}"] = float(v)
                except (TypeError, ValueError):
                    pass
    except (TypeError, ValueError, AttributeError):
        pass
    return out


def build_summary(codes: list[str], rounds: list[dict]) -> dict:
    """小结：窗口内（09:15–09:25）每家有没有出现过非零量、哪个字段在动；
    09:26/09:27 作撮合后对照。"""
    window = [r for r in rounds if "09:15" <= r["time"][:5] <= "09:25"]
    control = [r for r in rounds if r["time"][:5] in ("09:26", "09:27")]
    sources = ["eastmoney_ulist", "eastmoney_get", "tonghuashun", "sina", "tencent"]
    volume_trace: dict[str, dict[str, list]] = {}
    ever_nonzero: dict[str, dict[str, bool]] = {}
    field_scan: dict[str, dict[str, dict]] = {}
    for src in sources:
        volume_trace[src] = {}
        ever_nonzero[src] = {}
        for code in codes:
            trace = []
            for r in window:
                v = _volume_hands(src, code, r[src])
                trace.append({"time": r["time"][:5], "volume_hands": v})
            volume_trace[src][code] = trace
            ever_nonzero[src][code] = any(
                (t["volume_hands"] or 0) > 0 for t in trace
            )
        # 扫数值字段：窗口内出现过非零、或在窗口内变过值的字段
        scanned: dict[str, dict] = {}
        for code in codes:
            series: dict[str, list] = {}
            for r in window:
                for k, v in _numeric_fields(src, r[src], code).items():
                    series.setdefault(k, []).append(v)
            for k, vals in series.items():
                if any(v != 0 for v in vals) or (vals and vals[0] != vals[-1]):
                    entry = scanned.setdefault(
                        k, {"ever_nonzero": False, "changed": False,
                            "codes": [], "first": None, "last": None}
                    )
                    entry["ever_nonzero"] = entry["ever_nonzero"] or any(
                        v != 0 for v in vals
                    )
                    entry["changed"] = entry["changed"] or (
                        len(vals) > 1 and vals[0] != vals[-1]
                    )
                    if code not in entry["codes"]:
                        entry["codes"].append(code)
                    entry["first"] = vals[0]
                    entry["last"] = vals[-1]
        field_scan[src] = scanned
    control_volumes: dict[str, dict[str, list]] = {}
    for src in sources:
        control_volumes[src] = {}
        for code in codes:
            control_volumes[src][code] = [
                {"time": r["time"][:5], "volume_hands": _volume_hands(src, code, r[src])}
                for r in control
            ]
    verdicts = {}
    if not window:
        for src in sources:
            verdicts[src] = "无窗口内轮次（测试跑或错过窗口）"
    else:
        for src in sources:
            nz = [c for c in codes if ever_nonzero[src].get(c)]
            verdicts[src] = (
                f"窗口内有非零量：{nz}" if nz else "窗口内全为 0/未取到"
            )
    return {
        "window_rounds": len(window),
        "control_rounds": len(control),
        "volume_trace_window_0915_0925": volume_trace,
        "ever_nonzero_in_window": ever_nonzero,
        "field_scan_window": field_scan,
        "control_volumes_0926_0927": control_volumes,
        "verdicts": verdicts,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="集合竞价指示量探针")
    parser.add_argument("--date", default=None, help="探针日期 YYYY-MM-DD（默认今天，北京时间）")
    parser.add_argument("--rounds", type=int, default=0,
                        help="测试用：立即跑 N 轮（0=按窗口跑到 09:27）")
    parser.add_argument("--interval", type=int, default=60,
                        help="测试用：两轮间隔秒数（窗口模式固定 60）")
    args = parser.parse_args()

    root = repo_root()
    date = args.date or today_cst()
    codes = load_sample_codes(root)
    log.info("探针日期 %s，样本股 %s", date, codes)
    out_path = root / "docs" / "data" / "probe" / f"auction-{date}.json"
    result: dict = {
        "date": date,
        "purpose": "集合竞价指示量探针：09:15–09:27 每分钟采样，找竞价时段带指示撮合量的字段",
        "codes": codes,
        "sources": {
            "eastmoney_ulist": "f5=成交量（手），f2=现价，f6=成交额；整段 item 存",
            "eastmoney_get": "f47=成交量（手），f43=现价，f49=量比；整段 data 存",
            "tonghuashun": "items.13=成交量（股）；整段 items 存",
            "sina": "第8字段=成交量（股）；整行原文存",
            "tencent": "第6字段=成交量（手）；整行原文存",
        },
        "rounds": [],
        "summary": None,
    }

    if args.rounds > 0:
        # 测试模式：立即跑 N 轮
        for i in range(args.rounds):
            result["rounds"].append(one_round(codes))
            save_json(out_path, result)
            log.info("已写 %s（第 %d/%d 轮）", out_path, i + 1, args.rounds)
            if i + 1 < args.rounds:
                time.sleep(max(args.interval, 1))
        result["summary"] = build_summary(codes, result["rounds"])
        save_json(out_path, result)
        _print_summary(result["summary"])
        return 0

    # 窗口模式：09:15–09:27 每分钟整点采样（13 轮）
    start = datetime.combine(
        datetime.strptime(date, "%Y-%m-%d").date(),
        datetime.min.time(), tzinfo=BEIJING,
    ) + timedelta(hours=9, minutes=15)
    end = start + timedelta(minutes=12)  # 最后一轮 09:27
    now = _beijing_now()
    if now > end + timedelta(minutes=1):
        log.info("已过 09:27 采样窗口（现在 %s），错过本次探针",
                 now.strftime("%H:%M"))
        return 1
    targets = [start + timedelta(minutes=i) for i in range(13)]
    for target in targets:
        now = _beijing_now()
        # 已过该分钟 30 秒以上：跳过，到下一分钟（09:16 才启动就从 09:17 开始）
        if now > target + timedelta(seconds=30):
            log.info("跳过 %s（已过）", target.strftime("%H:%M"))
            continue
        wait = (target - now).total_seconds()
        if wait > 0:
            log.info("等 %.0f 秒到 %s", wait, target.strftime("%H:%M"))
            time.sleep(wait)
        round_rec = one_round(codes)
        result["rounds"].append(round_rec)
        save_json(out_path, result)
        log.info("已写 %s（%s）", out_path, round_rec["time"])
    result["summary"] = build_summary(codes, result["rounds"])
    save_json(out_path, result)
    _print_summary(result["summary"])
    return 0


def _print_summary(summary: dict) -> None:
    log.info("=== 探针小结 ===")
    for src, verdict in (summary.get("verdicts") or {}).items():
        log.info("%s：%s", src, verdict)
    log.info("窗口内轮数 %d，对照轮数 %d",
             summary.get("window_rounds"), summary.get("control_rounds"))


if __name__ == "__main__":
    raise SystemExit(main())
