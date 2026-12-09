"""临时验证：把东财资金流函数改成抛错（模拟限流），调上游函数。

证明同花顺备用在 GitHub Actions 环境里真能拉到数据（走真实的
AkShare + hexin-v JS + 全市场排行表），而不是只在本机跑通过。
验完即删。
"""
import sys
import time

sys.path.insert(0, "vendor/alphasift")

import akshare as ak
from alphasift.candidate_context import fetch_stock_fund_flow_summary


def _boom(*args, **kwargs):
    raise RuntimeError("模拟东财限流")


ak.stock_fund_flow_individual_hist_em = _boom
ak.stock_individual_fund_flow = _boom

t0 = time.time()
text = fetch_stock_fund_flow_summary("603369")
elapsed = time.time() - t0
print(f"elapsed={elapsed:.1f}s result={text!r}")
assert "同花顺" in text and "净额" in text, "备用没返回同花顺数据"
print("ths fallback OK")
