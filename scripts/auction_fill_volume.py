# -*- coding: utf-8 -*-
"""09:26 撮合后补量：给今早 09:21 竞价复核记录补上量比。

背景（2026-12-03 探针证实，运行 47009957556）：09:15–09:25 集合竞价
期间，东财/同花顺/新浪/腾讯四家的成交量字段全为 0——都是当日累计
已成交量，09:25 撮合前没有成交，根本没有“指示性撮合量”这个字段。
09:21 的复核只能按价格给结论，量比一律未取到。09:25 撮合瞬间量就
出来了（东财 get f47 当时就有全部样本股的量；ulist f5 个别股慢一
分钟），09:26 各家量已齐全。所以本脚本在 09:26 跑：读今早的
auction/<日期>.json，给量比为空的行补上撮合量与量比，再由 workflow
调 merge_data.py 并进 latest.json，页面和监控面板 09:30 刷新时就能
看到带量比的复核。

量比口径与 09:21 一致，只是时间窗口是完整的 10 分钟：
  量比 = 撮合量（手）/（5 日均量（手）/ 24）
09:21 时分母还要 ×6/10（只过了 6 分钟），09:26 已过满 10 分钟，
不再折算。结论（值得入/谨慎减半/高开勿追/跳空走弱）是价格算的，
补量不动结论，只重拼理由里的量比数字与资金强/量能不足。

只做规则计算，不跑 LLM。复用 auction_check.py 的取数函数
（东财>同花顺>新浪三路并行、5 日均量）与 build_reason。
输入：docs/data/auction/<日期>.json（09:21 复核已写好的记录）
输出：同一文件（只改量比为空的行，顶层加 filled_at），
  再由 workflow 调 merge_data.py 并进 latest.json。

约定：
  - 早于 09:25 跑（当天）→ 直接退出，不写文件（量还没撮合出来）；
  - 当天没有复核文件 / 休市 / 全部已有量比 → 退出 0，不写文件；
    其中没有复核文件时 main() 以退出码 1 结束，让工作流明确失败，
    不再静默 success（2026-12-04：无文件空跑 success，还调 merge
    把 latest.json 的 auction 写成 null）；
  - 竞价记录 generated_at 已过 09:30（开盘后补跑的记录）→ 拒绝补量，
    那个时间点的成交量字段已是盘中累计量，不是撮合量，算出的量比是错的；
    只给 09:21–09:30 之间生成的记录补量；
  - 某只量取不到 → 该只保持未取到，不拿 0 算量比，不影响其他只；
  - generated_at 保持 09:21 原值不动（前端按它判断记录新鲜度）；
  - 量取数失败重试 2 次（间隔 20 秒），09:25 刚撮合完个别源可能慢一拍。

用法：
  python3 scripts/auction_fill_volume.py [--date YYYY-MM-DD] [--data-dir docs/data] [--dry-run]
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from auction_check import build_reason, fetch_auction_volumes, fetch_avg5_volumes
from common import load_json, now_cst_hhmm, now_cst_iso, repo_root, save_json, setup_logging, today_cst

log = setup_logging("auction_fill_volume")

FILL_EARLIEST_HHMM = "09:25"  # 撮合时刻；早于它量还没出来
FILL_LATEST_HHMM = "09:30"  # 最晚只给 09:30 前生成的记录补量；之后是开盘后补跑
VOLUME_RETRIES = 3  # 取量总共试几次（含第一次）
VOLUME_RETRY_SLEEP_S = 20


def _record_generated_hhmm(record: dict) -> str | None:
    """取竞价记录 generated_at 的 HH:MM（取不到返回 None，不拦）。"""
    gen = str(record.get("generated_at") or "")
    m = re.match(r"^\d{4}-\d{2}-\d{2}T(\d{2}):(\d{2})", gen)
    return f"{m.group(1)}:{m.group(2)}" if m else None


def too_early(date: str, now_hhmm: str, today: str) -> bool:
    """当天早于 09:25 时不能补量（量还没撮合出来）。补跑过去的日期不受影响。"""
    return date == today and now_hhmm < FILL_EARLIEST_HHMM


def fill(
    data_dir: Path,
    date: str,
    dry_run: bool = False,
    fetch_volumes=None,
    fetch_avg5=None,
    sleep=None,
) -> dict:
    """给 auction/<date>.json 里量比为空的行补撮合量与量比。

    fetch_volumes / fetch_avg5 / sleep 可注入（测试用桩），默认用
    auction_check 的真实取数函数与 time.sleep。返回
    {"filled": n, "targets": n, "wrote": bool, ...}。
    没得补时不写文件，返回 wrote=False。
    """
    fetch_volumes = fetch_volumes or fetch_auction_volumes
    fetch_avg5 = fetch_avg5 or fetch_avg5_volumes
    sleep = sleep or time.sleep

    path = data_dir / "auction" / f"{date}.json"
    record = load_json(path)
    if not isinstance(record, dict):
        log.warning("没有找到竞价复核文件 %s，无法补量", path)
        return {"filled": 0, "targets": 0, "wrote": False, "reason": "no-auction-file"}
    if record.get("market_open") is not True:
        log.info("当日 market_open 不是 True（休市或行情失败），不补量")
        return {"filled": 0, "targets": 0, "wrote": False, "reason": "not-open"}
    gen_hhmm = _record_generated_hhmm(record)
    if gen_hhmm is not None and gen_hhmm > FILL_LATEST_HHMM:
        # 开盘后补跑的记录：成交量字段已是盘中累计量，不是 09:25 的撮合量，
        # 用它算量比是错的（2026-12-04 的教训：今天只补跑 09:21 出结论，
        # 不重跑补量）。只允许给 09:21–09:30 之间生成的记录补量。
        log.warning(
            "竞价记录生成于 %s（已过 09:30，开盘后补跑），拒绝补量",
            gen_hhmm,
        )
        return {"filled": 0, "targets": 0, "wrote": False, "reason": "record-too-late"}
    picks = record.get("picks") or []
    targets = [
        p
        for p in picks
        if isinstance(p, dict)
        and p.get("volume_ratio") is None
        and not p.get("error")
        and p.get("verdict")
        and isinstance(p.get("auction_price"), (int, float))
        and isinstance(p.get("prev_close"), (int, float))
        and isinstance(p.get("change_pct"), (int, float))
    ]
    if not targets:
        log.info("没有待补量比的行，不写文件")
        return {"filled": 0, "targets": 0, "wrote": False, "reason": "nothing-to-fill"}

    codes = [p["code"] for p in targets]
    # 取撮合量：三路并行，缺的再试两次（09:25 刚撮合完个别源可能慢一拍）
    vols: dict[str, int] = {}
    missing = list(codes)
    for attempt in range(VOLUME_RETRIES):
        got = fetch_volumes(missing)
        vols.update({c: v for c, v in got.items() if isinstance(v, (int, float)) and v > 0})
        missing = [c for c in missing if c not in vols]
        if not missing:
            break
        log.info("第 %d 次取量后仍缺 %d 只：%s", attempt + 1, len(missing), ",".join(missing))
        if attempt < VOLUME_RETRIES - 1:
            sleep(VOLUME_RETRY_SLEEP_S)
    log.info("撮合量取数：%d 只（目标 %d 只）", len(vols), len(codes))

    # 5 日均量：只给取到量的股拉
    avg5: dict[str, float | None] = {}
    if vols:
        avg5 = fetch_avg5([c for c in codes if c in vols])

    filled = 0
    missing_avg5: list[str] = []
    for p in targets:
        code = p["code"]
        vol = vols.get(code)
        if not vol:
            continue
        a5 = avg5.get(code)
        if not isinstance(a5, (int, float)) or a5 <= 0:
            missing_avg5.append(code)
            continue
        # 满 10 分钟窗口：分母 = 5 日均量 / 24，不再按分钟折算
        ratio = round(vol / (a5 / 24.0), 2)
        quote = {
            "price": p["auction_price"],
            "prev_close": p["prev_close"],
            "change_pct": p["change_pct"],
            "volume": int(vol),
        }
        verdict2, reason = build_reason(quote, ratio, "竞价")
        if verdict2 != p["verdict"]:
            # 结论是价格算的，理论上不会变；万一变了保持 09:21 的原结论
            log.warning("%s 结论重算不一致：存量 %s，重算 %s，保持存量", code, p["verdict"], verdict2)
        p["auction_volume"] = int(vol)
        p["volume_ratio"] = ratio
        p["reason"] = reason
        filled += 1
    log.info("补量完成：%d 只；缺均量 %d 只：%s", filled, len(missing_avg5), ",".join(missing_avg5))
    if filled == 0:
        return {
            "filled": 0,
            "targets": len(targets),
            "wrote": False,
            "reason": "nothing-filled",
            "missing_volume": missing,
            "missing_avg5": missing_avg5,
        }
    record["filled_at"] = now_cst_iso()
    if dry_run:
        log.info("dry-run：不写文件")
    else:
        save_json(path, record)
        log.info("已写 %s（补 %d 只，filled_at=%s）", path, filled, record["filled_at"])
    return {
        "filled": filled,
        "targets": len(targets),
        "wrote": not dry_run,
        "missing_volume": missing,
        "missing_avg5": missing_avg5,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="09:26 撮合后补量：给今早 09:21 竞价复核记录补上量比。"
    )
    parser.add_argument("--date", default="", help="交易日 YYYY-MM-DD，默认今天（北京时间）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    parser.add_argument("--dry-run", action="store_true", help="只算不写，用于测试")
    args = parser.parse_args()

    date = args.date or today_cst()
    data_dir = Path(args.data_dir) if args.data_dir else repo_root() / "docs" / "data"

    # 撮合 09:25 才发生：当天早于 09:25 跑，量还没出来，直接退出不写文件。
    # 只拦当天的补量，--date 指定过去日期的补跑不受影响。
    if too_early(date, now_cst_hhmm(), today_cst()):
        log.info("未到 09:25 撮合时间，不补量，等正常运行")
        return

    result = fill(data_dir, date, dry_run=args.dry_run)
    log.info("补量结果：%s", result)
    if result.get("reason") == "no-auction-file":
        # 没有竞价复核文件就是上游出问题了（09:21 复核没跑出来），
        # 必须让工作流明确失败，不能静默 success 再去调 merge——
        # 2026-12-04 就是这样把 latest.json 的 auction 写成 null。
        log.error("没有竞价复核文件，补量无法进行，工作流失败退出")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
