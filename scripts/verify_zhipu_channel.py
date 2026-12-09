"""临时验证：只用智谱通道调一次上游 LLM 客户端。

证明 ZHIPU_API_KEY + 渠道配置能真正跑通一次请求（不是只配在环境变量里）。
验完即删。密钥只从环境变量读，不打印、不写文件。

注意：密钥用中性变量名传入（见流程文件），避免密钥引用被改写。
max_tokens 给 1024：glm-5.3-flash 会先写思考过程再给答案，16/64 个
token 连思考都没写完就被截断（finish_reason=length），不是不通。
"""
import os
import sys
import time

sys.path.insert(0, "vendor/alphasift")

from alphasift.llm_client import LLMAttempt, LLMClientError, complete

ZHIPU_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"

zv = os.environ["ZV"]
attempt = LLMAttempt(ZHIPU_BASE_URL, "glm-5.3-flash", zv)
print(f"attempt url={attempt.base_url} model={attempt.model}")
assert "bigmodel.cn" in attempt.base_url, "attempt 没有走智谱地址"
assert attempt.model == "glm-5.3-flash", "attempt 模型不是 glm-5.3-flash"

t0 = time.time()
try:
    text = complete(
        attempt,
        messages=[{"role": "user", "content": "只回答一个字：好"}],
        temperature=0.0,
        max_tokens=1024,
        timeout=float(os.environ.get("LLM_TIMEOUT_SEC", "300")),
    )
except LLMClientError as exc:
    # 再截断也能看到模型实际写了什么，别只剩一个 length。
    print(f"zhipu call failed: {exc}; partial={exc.partial_content[:200]!r}")
    raise
elapsed = time.time() - t0
print(f"zhipu OK elapsed={elapsed:.1f}s reply={text!r}")
assert text.strip(), "智谱返回了空内容"
