# -*- coding: utf-8 -*-
"""公共小工具：日期、JSON 读写、日志。

本平台所有脚本只用 Python 标准库，不额外装包。
所有时间都用北京时间（Asia/Shanghai）。
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

BEIJING = ZoneInfo("Asia/Shanghai")


def setup_logging(name: str = "quant-platform") -> logging.Logger:
    """统一日志格式，输出到 stdout（Actions 日志里能看到）。"""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    return logging.getLogger(name)


def today_cst() -> str:
    """今天（北京时间），YYYY-MM-DD。"""
    return datetime.now(BEIJING).date().isoformat()


def now_cst_iso() -> str:
    """现在（北京时间），ISO 8601 带时区。"""
    return datetime.now(BEIJING).isoformat(timespec="seconds")


def now_cst_hhmm() -> str:
    """现在（北京时间），HH:MM。"""
    return datetime.now(BEIJING).strftime("%H:%M")


def repo_root() -> Path:
    """仓库根目录（脚本在 scripts/ 下，根是上一级）。"""
    return Path(__file__).resolve().parent.parent


def load_json(path: Path, default=None):
    """读 JSON；文件不存在或解析失败返回 default（并记一条 warning）。"""
    log = logging.getLogger("quant-platform")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("读 JSON 失败 %s：%s", path, exc)
        return default


def save_json(path: Path, data, indent: int = 2) -> None:
    """写 JSON（先写临时文件再改名，避免写一半被读到）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def fail(message: str, code: int = 1):
    """打印错误并退出（Actions 里会把这一步标红）。"""
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(code)


def load_strategy_config(root: Path) -> dict:
    """严格读取 config/strategy.yaml（纯标准库迷你解析器，不依赖 PyYAML）。

    背景：build 任务的 Python 不带 PyYAML；旧代码在库缺失、文件缺失、
    解析失败时都只记一条 warning 然后用默认值静默跑下去，等于配置
    文件实际上没被读过也没人知道。strategy.yaml 只是两层键值结构，
    迷你解析器足够，不需要 yaml 库。

    文件缺失、语法错误、值类型不对时直接抛异常中断，不用默认值兜底。
    单个 key 缺失时由调用方用代码默认值（文件本身读成功了，只是
    不覆盖该 key——这是有文档的默认值，不是静默失败）。
    """
    path = root / "config" / "strategy.yaml"
    if not path.is_file():
        raise FileNotFoundError(f"缺少策略配置文件：{path}（config/strategy.yaml 必须存在）")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise OSError(f"读策略配置文件失败：{path}：{exc}") from exc
    data = _parse_simple_yaml(text, path)
    if not isinstance(data, dict):
        raise ValueError(f"策略配置文件顶层不是映射：{path}")
    return data


def _parse_scalar(value: str, path: Path, lineno: int):
    """解析一个 YAML 标量值：bool / int / float / 带引号字符串 / 裸字符串。"""
    if value in ("true", "True"):
        return True
    if value in ("false", "False"):
        return False
    if value in ("null", "Null", "~"):
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def _parse_simple_yaml(text: str, path: Path) -> dict:
    """解析 strategy.yaml 用的极简 YAML 子集：两层映射 + 标量值。

    支持：# 注释（行首或“ #”后）、顶层 key、两空格缩进的嵌套 key、
    int / float / true / false / null / 带引号或裸字符串。
    不支持：列表、锚点、多行值、制表符缩进、两层以上的嵌套——遇到
    直接抛错，不要静默误读。升级成完整 YAML 时再换回 PyYAML。
    """
    root: dict = {}
    current: dict | None = None  # 最近一个 `key:` 打开的嵌套映射
    for lineno, raw in enumerate(text.splitlines(), 1):
        if "\t" in raw:
            raise ValueError(f"{path}:{lineno}：YAML 不允许用制表符缩进")
        # 去注释：行首 # 或空白后的 # 开始注释（值里本身不含 #，够用了）
        line = raw
        for i, ch in enumerate(line):
            if ch == "#" and (i == 0 or line[i - 1] in " \t"):
                line = line[:i]
                break
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent not in (0, 2):
            raise ValueError(f"{path}:{lineno}：只支持 0 或 2 空格缩进，实际 {indent} 空格")
        content = line.strip()
        if ":" not in content:
            raise ValueError(f"{path}:{lineno}：无法解析的行（缺少冒号）：{content!r}")
        key, _, value = content.partition(":")
        key = key.strip()
        value = value.strip()
        if not key:
            raise ValueError(f"{path}:{lineno}：空 key")
        if indent == 0:
            parent = root
            current = None
        else:
            if current is None:
                raise ValueError(f"{path}:{lineno}：缩进的 key 没有对应的父 key：{content!r}")
            parent = current
        if key in parent:
            raise ValueError(f"{path}:{lineno}：重复的 key：{key!r}")
        if value == "":
            if indent != 0:
                raise ValueError(f"{path}:{lineno}：只支持两层结构，不支持更深嵌套：{content!r}")
            child: dict = {}
            parent[key] = child
            current = child
        else:
            parent[key] = _parse_scalar(value, path, lineno)
    return root


def strategy_number(container: dict, key: str, default: float, where: str) -> float:
    """从已解析的策略配置里取一个数值。

    key 缺失时用代码默认值；key 存在但不是数字（字符串、bool 等）
    时抛错——不要静默用默认值把配错的值盖过去。
    """
    if not isinstance(container, dict):
        raise ValueError(f"策略配置 [{where}] 不是映射")
    value = container.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"策略配置 [{where}] 不是数字：{value!r}")
    return float(value)


def strategy_section(cfg: dict, name: str) -> dict:
    """取策略配置里的一个小节；缺失返回 {}，存在但不是映射时抛错。"""
    section = cfg.get(name, {})
    if not isinstance(section, dict):
        raise ValueError(f"策略配置 [{name}] 不是映射")
    return section


# ---------------------------------------------------------------- 交易日历
# 2027 年沪深北交易所休市（证监办发〔2026〕105号，2026-12-23 公告）。
# 只列工作日休市，周末由 weekday 判断。每年公告后更新此表；表外年份
# 退化为只按周末判断，长假后可能误报过期，属已知限制（健康检查的
# 休市抑制、竞价过期提醒、刹车新鲜度都靠它，2027-01-01 加入）。
A_SHARE_HOLIDAYS = {
    "2027-01-01",  # 元旦
    "2027-02-05", "2027-02-08", "2027-02-09", "2027-02-10",
    "2027-02-11", "2027-02-12",  # 春节（2-05 至 2-13 休市，2-15 开市）
    "2027-04-05",  # 清明
    "2027-05-03", "2027-05-04", "2027-05-05",  # 劳动节
    "2027-06-09",  # 端午
    "2027-09-15",  # 中秋
    "2027-10-01", "2027-10-04", "2027-10-05", "2027-10-06",
    "2027-10-07",  # 国庆
}


def _parse_day(day: str) -> _date | None:
    try:
        return _date.fromisoformat(day)
    except (TypeError, ValueError):
        return None


def is_trading_day(day: str) -> bool:
    """day（YYYY-MM-DD）是不是 A 股交易日（周末和法定休市都不是）。"""
    parsed = _parse_day(day)
    if parsed is None:
        return False
    return parsed.weekday() < 5 and day not in A_SHARE_HOLIDAYS


def last_trading_day(day: str) -> str:
    """day 当天或之前最近的交易日（周六→周五，元旦→上年最后交易日）。"""
    parsed = _parse_day(day)
    if parsed is None:
        return day
    while not is_trading_day(parsed.isoformat()):
        parsed -= timedelta(days=1)
    return parsed.isoformat()


def prev_trading_day(day: str) -> str:
    """day 之前最近的交易日（长假后首日→假期前最后交易日）。"""
    parsed = _parse_day(day)
    if parsed is None:
        return day
    return last_trading_day((parsed - timedelta(days=1)).isoformat())


def trading_days_between(earlier: str, later: str) -> int | None:
    """严格介于 earlier 与 later 之间的交易日数。

    正常隔夜、周末、长假后首日都是 0（选股是上一个交易日的）；
    中间有交易日没更新才 ≥1。later 早于 earlier 或日期非法返回 None。
    """
    start, end = _parse_day(earlier), _parse_day(later)
    if start is None or end is None or end < start:
        return None
    count = 0
    day = start + timedelta(days=1)
    while day < end:
        if is_trading_day(day.isoformat()):
            count += 1
        day += timedelta(days=1)
    return count
