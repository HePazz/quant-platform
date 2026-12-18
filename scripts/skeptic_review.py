# -*- coding: utf-8 -*-
"""挑刺者复核（蒸馏自 "One-Person AI Hedge Fund" 提示词的 SKEPTIC：
写策略的不给自己打分，另找一个专门挑刺的）。

选股跑完后，挑共识最高的入选股（被最多策略选中、AI 轨优先，最多
8 只），连同 AI 简报观点一起喂给大模型做对抗复核：每只给出最强
反驳理由 + 一个可观察的证伪条件（什么情况出现就证明选错了）。
结果写 docs/data/skeptic.json，merge_data.py 并进 latest.picks.skeptic，
前端选股页在 AI 简报下方显示。

大模型走上游 AlphaSift 的 llm_client（build_attempts/complete），
渠道与密钥全从环境变量读（LLM_CHANNELS=gemini,zhipu 那套，和筛选
步骤同一份 env）：Gemini 免费优先、智谱兜底。max_tokens 默认
16384（智谱 glm 先写思考再答，给小了会被截断）、timeout 默认
300 秒，均可被 LLM_MAX_TOKENS / LLM_TIMEOUT_SEC 环境变量覆盖。

失败隔离：任何失败（无选股、无密钥、大模型报错、输出解析不了）
都写 status="failed"、items=[] 并 exit 0，绝不拖垮选股本身；
前端只在 status="ok" 时显示。

用法：
  python scripts/skeptic_review.py [--date YYYY-MM-DD] [--data-dir docs/data]
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from common import load_json, now_cst_iso, repo_root, save_json, setup_logging, today_cst

log = setup_logging("skeptic_review")

MAX_CANDIDATES = 8


# ---------------------------------------------------------------- 选股挑选

def select_candidates(summary: dict, trade_date: str, limit: int = MAX_CANDIDATES) -> list[dict]:
    """从 summary.json 挑共识最高的入选股：只看当日 run，AI 轨优先；
    按被选中策略数降序、同数看最好名次、再看综合得分。"""
    runs = [
        r for r in ((summary.get("latest") or {}).get("cn") or [])
        if isinstance(r, dict) and r.get("date") == trade_date
    ]
    if not runs:
        return []
    ai_runs = [r for r in runs if r.get("llm_ranked")]
    chosen = ai_runs or runs
    strategy_names = summary.get("strategy_names") or {}

    agg: dict[str, dict] = {}
    for run in chosen:
        strat = str(run.get("strategy") or "")
        strat_cn = strategy_names.get(strat) or strat
        for pick in run.get("picks") or []:
            if not isinstance(pick, dict):
                continue
            code = str(pick.get("code") or "").strip()
            if not code:
                continue
            entry = agg.setdefault(code, {
                "code": code,
                "name": "",
                "industry": "",
                "pe_ratio": None,
                "pb_ratio": None,
                "final_score": None,
                "ranking_reason": "",
                "count": 0,
                "strategies": [],
                "best_rank": 999,
            })
            entry["count"] += 1
            if strat_cn and strat_cn not in entry["strategies"]:
                entry["strategies"].append(strat_cn)
            rank = pick.get("rank")
            if isinstance(rank, (int, float)):
                entry["best_rank"] = min(entry["best_rank"], int(rank))
            for field in ("name", "industry", "ranking_reason"):
                if not entry[field] and pick.get(field):
                    entry[field] = str(pick[field])
            for field in ("pe_ratio", "pb_ratio", "final_score"):
                if entry[field] is None and isinstance(pick.get(field), (int, float)):
                    entry[field] = pick[field]
    ranked = sorted(
        agg.values(),
        key=lambda e: (-e["count"], e["best_rank"], -(e["final_score"] or 0)),
    )
    return ranked[:limit]


# ---------------------------------------------------------------- 提示词

def _brief_text(ai_brief) -> str:
    if isinstance(ai_brief, dict):
        parts = [
            str(ai_brief.get(k) or "").strip()
            for k in ("headline", "consensus_and_ai_edge", "risk_warnings")
        ]
        return "\n".join(p[:600] for p in parts if p)
    if isinstance(ai_brief, str):
        return ai_brief[:600]
    return ""


def build_messages(candidates: list[dict], ai_brief, trade_date: str) -> list[dict]:
    lines = []
    for c in candidates:
        bits = [f"{c['code']} {c['name']}".strip()]
        if c.get("industry"):
            bits.append(f"行业：{c['industry']}")
        if c.get("pe_ratio") is not None:
            bits.append(f"市盈率 {c['pe_ratio']:.1f}")
        if c.get("pb_ratio") is not None:
            bits.append(f"市净率 {c['pb_ratio']:.2f}")
        if c.get("final_score") is not None:
            bits.append(f"综合得分 {c['final_score']:.1f}")
        bits.append(f"被 {c['count']} 个策略选中（{'、'.join(c['strategies'])}）")
        if c.get("ranking_reason"):
            bits.append(f"入选理由：{c['ranking_reason']}")
        lines.append("- " + "；".join(bits))
    brief = _brief_text(ai_brief)
    user = f"""交易日：{trade_date}
{f"AI 简报观点：{chr(10)}{brief}{chr(10)}" if brief else ""}
今日共识最高的入选股：
{chr(10).join(lines)}

请逐只挑刺，并给一句总评。只输出一个 JSON 对象，不要输出任何其它文字，不要用代码围栏：
{{"overall": "一句话总评：这批共识股共同的风险或拥挤点", "items": [{{"code": "股票代码", "attack": "最强反驳理由（一两句）", "invalidator": "证伪条件：出现什么可观察的情况就证明选错了（一句，尽量带阈值）"}}]}}
要求：items 与上面每只股票一一对应，code 原样照抄；attack 要具体（估值、拥挤、逻辑漏洞、数据问题），不要泛泛而谈；不要编造上面没给的数据，不确定就明说不确定。字符串内部引用词句一律用「」，禁止使用英文双引号，否则 JSON 会坏。"""
    return [
        {
            "role": "system",
            "content": (
                "你是量化选股的挑刺者（怀疑者）。你的工作不是夸选股，而是找漏洞："
                "入选理由哪里站不住、共识是不是拥挤交易、什么信号出现就该认错。"
                "只依据用户给的数据说话，不编造行情、财报或新闻。"
            ),
        },
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------- 输出解析

def parse_skeptic_json(text: str, candidate_codes: set[str]) -> dict:
    """解析大模型输出（容忍代码围栏和前后废话），只保留候选股的代码。"""
    cleaned = re.sub(r"```(?:json)?", "", text or "").strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("大模型输出里没有 JSON 对象")
    blob = cleaned[start:end + 1]
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        # 常见坏法：中文字符串里裸用英文双引号（2026-12-13 实测 char 1112 处断）、
        # 尾逗号。只做保守修复：汉字/中文标点两侧的裸引号换成单引号，去尾逗号。
        repaired = re.sub(r"(?<=[\u4e00-\u9fff，。；：、])\"(?=[\u4e00-\u9fff，。；：、])", "'", blob)
        repaired = re.sub(r",\s*([}\]])", r"\1", repaired)
        data = json.loads(repaired)
    if not isinstance(data, dict):
        raise ValueError("大模型输出不是 JSON 对象")
    items = []
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        # 2026-12-18：智谱兜底把 code 写成「600256 广汇能源」（代码+名称），
        # 纯代码校验把条目全过滤掉、挑刺整块失败。先提取 6 位数字代码再校验，
        # 提取不到就保留原样（仍会被候选集过滤，不放行编造代码）。
        m = re.search(r"\d{6}", str(item.get("code") or ""))
        code = m.group(0) if m else str(item.get("code") or "").strip()
        attack = str(item.get("attack") or "").strip()
        invalidator = str(item.get("invalidator") or "").strip()
        if code in candidate_codes and (attack or invalidator):
            items.append({"code": code, "attack": attack, "invalidator": invalidator})
    if not items:
        raise ValueError("大模型输出里没有可用的挑刺条目")
    return {"overall": str(data.get("overall") or "").strip(), "items": items[:MAX_CANDIDATES]}


# ---------------------------------------------------------------- 大模型调用

def _call_llm(messages: list[dict]) -> tuple[str, str]:
    """走上游 llm_client 的渠道链（Gemini→智谱）。返回 (文本, 模型名)。
    alphasift 只在选股 workflow 里装了，所以延迟 import，本地没装时
    由调用方按失败处理。"""
    from alphasift.config import Config
    from alphasift.llm_client import build_attempts, complete

    cfg = Config.from_env()
    attempts = build_attempts(
        cfg.llm_model,
        api_key=cfg.llm_api_key,
        base_url=cfg.llm_base_url,
        channels=cfg.llm_channels,
        fallback_models=cfg.llm_fallback_models,
    )
    if not attempts:
        raise RuntimeError("无可用大模型配置（检查 LLM_CHANNELS 与密钥环境变量）")
    max_tokens = int(os.environ.get("LLM_MAX_TOKENS") or 16384)
    timeout = float(os.environ.get("LLM_TIMEOUT_SEC") or 300)
    last_exc: Exception | None = None
    for attempt in attempts:
        try:
            text = complete(
                attempt,
                messages=messages,
                temperature=0.3,
                max_tokens=max_tokens,
                timeout=timeout,
            )
            return text, attempt.model
        except Exception as exc:  # noqa: BLE001 - 换下一个渠道试
            log.warning("挑刺者调用 %s 失败，换下一个：%s", attempt.model, exc)
            last_exc = exc
    raise RuntimeError(f"所有大模型渠道都失败：{last_exc}")


# ---------------------------------------------------------------- 主流程

def run(data_dir: Path, trade_date: str, complete_fn=None) -> dict:
    """跑一次挑刺复核并写 skeptic.json。complete_fn 可注入（测试用），
    签名 complete_fn(messages) -> (文本, 模型名) 或只返回文本。
    任何失败都写 status=failed 并返回该记录，不抛错。"""
    record: dict = {
        "date": trade_date,
        "model": None,
        "status": "failed",
        "overall": "",
        "items": [],
        "generated_at": now_cst_iso(),
    }
    try:
        # 日期口径：传入的是日历日，选股 run 记的是交易日（周末重跑时
        # 日历日=周六、交易日=周五）。以 summary 里最新 run 日期为准，
        # 否则周末/节假日重跑会误判"无入选股"（2026-12-12 实测）。
        summary_dir = data_dir / "picks" / trade_date
        summary = load_json(summary_dir / "summary.json")
        if not isinstance(summary, dict):
            dirs = sorted((data_dir / "picks").glob("*/summary.json"))
            if not dirs:
                raise RuntimeError(f"无当日选股 summary.json（{trade_date}）")
            summary_dir = dirs[-1].parent
            summary = load_json(dirs[-1])
            if not isinstance(summary, dict):
                raise RuntimeError(f"无当日选股 summary.json（{trade_date}）")
        run_dates = [
            r.get("date") for r in ((summary.get("latest") or {}).get("cn") or [])
            if isinstance(r, dict) and r.get("date")
        ]
        effective_date = max(run_dates) if run_dates else trade_date
        record["date"] = effective_date
        candidates = select_candidates(summary, effective_date)
        if not candidates:
            raise RuntimeError("当日无入选股可复核")
        report = load_json(summary_dir / "report.json")
        if not isinstance(report, dict):
            report = load_json(data_dir / "picks" / effective_date / "report.json")
        ai_brief = report.get("ai_brief") if isinstance(report, dict) else None
        messages = build_messages(candidates, ai_brief, effective_date)

        def _ask(msgs):
            if complete_fn is not None:
                result = complete_fn(msgs)
                return result if isinstance(result, tuple) else (result, "mock")
            return _call_llm(msgs)

        text, model = _ask(messages)
        try:
            parsed = parse_skeptic_json(text, {c["code"] for c in candidates})
        except Exception as parse_exc:
            # 输出 JSON 不合法：带错误信息重试一次，再失败才记 failed（detail 带原文头便于诊断）
            log.warning("挑刺者输出解析失败，重试一次：%s", parse_exc)
            retry = messages + [
                {"role": "assistant", "content": (text or "")[:4000]},
                {"role": "user", "content": (
                    f"上次输出不是合法 JSON（错误：{parse_exc}）。"
                    "请重新只输出一个合法 JSON 对象：字符串内部引用词句用「」，"
                    "禁止英文双引号，不要代码围栏，不要任何其它文字。")},
            ]
            text, model = _ask(retry)
            try:
                parsed = parse_skeptic_json(text, {c["code"] for c in candidates})
            except Exception as parse_exc2:
                raise ValueError(
                    f"JSON 解析失败：{parse_exc2}；原文头：{(text or '')[:150]}") from parse_exc2
        record.update({
            "model": model,
            "status": "ok",
            "overall": parsed["overall"],
            "items": parsed["items"],
        })
        log.info("挑刺者复核完成：%d 只，模型 %s", len(parsed["items"]), model)
    except Exception as exc:  # noqa: BLE001 - 绝不拖垮选股
        record["detail"] = str(exc)[:200]
        log.warning("挑刺者复核失败（不影响选股）：%s", exc)
    save_json(data_dir / "skeptic.json", record)
    return record


def main() -> None:
    parser = argparse.ArgumentParser(description="挑刺者对抗复核")
    parser.add_argument("--date", default="", help="交易日 YYYY-MM-DD，默认今天（北京时间）")
    parser.add_argument("--data-dir", default="", help="数据目录，默认 docs/data")
    args = parser.parse_args()
    root = repo_root()
    data_dir = Path(args.data_dir) if args.data_dir else root / "docs" / "data"
    run(data_dir, args.date or today_cst())


if __name__ == "__main__":
    main()
