# 量化平台 · 部署说明（BUILD-NOTE）

目标仓库：**HePazz/quant-platform**。本文档写给部署的人（W-Tao / 宝贝）。

## 一、架构

```
GitHub Actions（定时，无外部服务器）
  ├─ 18:00 daily-analysis.yml   DSA：自选股深度研报 + 大盘复盘
  ├─ 18:30 daily-picks.yml      AlphaSift：盘后选股 + T+5/T+10/T+20 验收
  └─ 19:15 build-site-data.yml  离线层：回测/归因/半凯利/风控/因子IC + 合并
        │ 产物全部提交到 main 分支 docs/data/
        ▼
GitHub Pages（main 分支 /docs）
  └─ docs/index.html：看（选股/研报/跟踪/复盘）+ 管（自选股）+ 设置（PAT）
        │ 改自选股时调 GitHub REST API
        ▼
  仓库 Secret STOCK_LIST（页面用仓库公钥 sealed-box 加密后写回）
```

**数据流（关键）：**

- 选股的原始 run 文件存在 `docs/data/picks/<日期>/runs/`；`scripts/sync_runs.py` 在每次选股前把历史拷进上游的 `track/data/runs/`（seed），跑完再按日期分回（sync），这样 evaluate 才能给旧入选股算 T+N 收益。
- 前端唯一入口是 `docs/data/latest.json`（`scripts/merge_data.py` 合并生成，幂等）；历史快照在 `docs/data/days/<日期>.json`，索引在 `docs/data/history.json`。
- 两个每日 job 都往 main 分支提交数据，用同一个并发组 `quant-platform-data` 串行跑，避免 push 冲突；提交时 `git pull --rebase` + 一次 push 重试。

**上游怎么用（不 Fork、不复制代码）：**

- 每次运行在 Actions 里用 `actions/checkout` 按 pin 的 commit SHA 检出到 `vendor/`（运行时目录，不提交）：
  - DSA `a780a5b15d8d67639c9db61a4d7914166c34e9ab`（MIT）
  - AlphaSift `6b779f23797773d28b6a960d853f81bf8451eecd`（Apache-2.0）
- 升级上游版本 = 改 `config/upstream.json` 里的 SHA + 对应 workflow 里的 SHA（两个地方要一起改），然后手动触发一次验证。

## 二、部署步骤

### 1. 建仓库

- GitHub 上新建 **HePazz/quant-platform**（Public，README 不用勾，空仓开始）。
- 把本目录内容推上去（`main` 分支）：
  ```bash
  cd ~/workspace/new-quant-platform
  git init -b main
  git add .
  git commit -m "init: quant-platform scaffold"
  git remote add origin git@github.com:HePazz/quant-platform.git
  git push -u origin main
  ```
  注意：`.gitignore` 已排除 `vendor/`、`track/`、`pack/`，这些是运行时目录，不会进仓库。

### 2. 贴 Secrets（Settings → Secrets and variables → Actions → New repository secret）

| Secret 名 | 值 | 备注 |
| --- | --- | --- |
| `GEMINI_API_KEY` | W-Tao 已有的 Gemini Key（AI Studio 的那个） | DSA 必填；AlphaSift 可选（没有就纯规则模式） |
| `STOCK_LIST` | `002242,600519,000625` | 自选股，逗号分隔，6 位代码 |

- **不要贴**任何推送类 Secret（没有 NOTIFY_URLS、EMAIL_*、SERVERCHAN_* 等）。本平台没有推送。
- 之前两个已删的 Fork 里贴过的 `GEMINI_API_KEY` 和 `STOCK_LIST` 已随删库一起删了，**要在新仓库重新贴**。

### 3. 开 Pages

Settings → Pages → Build and deployment → Source 选 **Deploy from a branch**，Branch 选 **main**，文件夹选 **/docs**，保存。地址约是 `https://hepazz.github.io/quant-platform/`。

### 4. 手动触发一次，验证

Actions 页 → 依次点 **每日分析（DSA）** 和 **每日选股（AlphaSift）** → Run workflow。两个都跑通后，等 19:15 的重建任务（或手动触发「重建前端数据」），再打开 Pages 看数据。

### 5. 前端设置里贴 PAT

- PAT **已经建好了**（2026-11-27 01:48，classic，Note `quant-platform`，No expiration，勾选 `repo`，W-Tao 自己存着）。**不要问他要值、不要让他发聊天里**——他自己在前端页面「设置」里粘贴就行。
- 贴完点「测试令牌」，显示账号名即有效。令牌只存在他自己浏览器的 localStorage 里，页面不会把它发到 api.github.com 以外的任何地方。
- 没有 PAT 也能看数据，只是不能改自选股、不能手动触发运行。

## 三、首次运行检查点（跑通一次后逐项确认）

1. **选股 job 耗时**：AlphaSift 全量数据包构建（250 日）第一次可能较久，看 Actions 日志确认在 120 分钟超时内完成；后续走缓存。
2. **run 文件名**：`scripts/sync_runs.py` 按文件名里的 `YYYY-MM-DD` 或 JSON 里的 `trade_date`/`created_at` 分组；如果上游改了 run 文件命名，看 `docs/data/picks/<日期>/runs/` 里文件是否按日期分对了。
3. **DSA 产物格式**：`scripts/extract_dsa.py` 解析 `reports/` 里的 HTML/JSON；如果上游改了报告文件名或结构，看 `docs/data/reports/<日期>/dsa.json` 有没有正常生成（没有结构化数据时前端只显示「暂无研报」，HTML 原文件仍在目录里）。
4. **stale 提示**：如果选股产物里 `pack_is_stale` 为 true，前端会提示数据包是旧的——一般是数据包缓存没建起来，看 daily-picks 日志里的 pack 步骤。
5. **Gemini 503**：2026-11-26 生成时 gemini-3.8-flash / 4-hydrogen / 3.5-flash / 3.6-flash 都返回过 503（需求过高，暂时的）。DSA 模型默认 `gemini-3.8-flash`（可改 Repository variables `GEMINI_MODEL`），AlphaSift 同理（`LITELLM_MODEL`）。AI 复核失败不影响规则选股。
6. **STOCK_LIST 写回**：在前端改一次自选股、保存成功后，去仓库 Secrets 页确认 `STOCK_LIST` 的 Updated 时间变了（值本身看不到，这是正常的）。

## 四、日常使用

- 每天看一次前端页面即可（18:00 分析、18:30 选股、19:15 数据重建）。
- 改自选股：页面「自选股管理」增删 → 「保存到仓库」→ 下次定时运行生效；也可以在页面点「手动跑一次分析」立即跑。
- 报告 HTML 原文件在 `docs/data/reports/<日期>/` 里，研报卡片上有「看完整报告」链接。

## 五、硬边界（不要碰）

- 不碰 **216.167.114.218**（VPN 专用服务器）。
- 不碰 **38.34.1.108** 旧量化平台（它继续跑它的，两边并行）。
- 不自动交易；A 股 only；没有任何推送。

## 六、还缺用户的什么

- [x] GitHub PAT：已建好（classic，Note `quant-platform`，No expiration，`repo`），W-Tao 自己存着，部署第 5 步他自己在前端设置里粘贴。
- [ ] `GEMINI_API_KEY` Secret：他有 Key 的值，在新仓库重新贴一次（第 2 步）。
- [ ] `STOCK_LIST` Secret：`002242,600519,000625`（第 2 步）。
- [ ] 建仓库 + 推送（第 1 步，由宝贝做）。
- [ ] 首次手动触发验证（第 4 步）。

## 七、已知边界

- **没有 09:26 竞价选股**：AlphaSift 是盘后选股，旧平台的开盘前选股能力没有替代。
- 因子 IC 检验要 ≥20 条带未来收益的样本才下结论，起步几周内都会显示「样本不足」，这是正常的。
- 回测是等权复盘、扣 0.96% 往返成本的历史统计，不是未来收益保证。

## 八、2026-11-29 验收修复（7 项 + 后续 5 项，均已上传）

- 7 项主修 commit `89ffb30`（2026-11-29 16:27 上传）；大盘提示的回填补丁 commit `85cc934`（16:43）；4 个小修 commit `7647c0c`（16:57 上传）。缓存版本现为 `app.js?v=8`、`style.css?v=2`。

1. **T+5 跟踪不再贴原始 JSON**：`renderTrack` 原来把 `track_comparison` 对象 `JSON.stringify` 直接贴出来。现按策略逐行成表（策略中文名 + T+5/T+10/T+20 超额：规则 vs AI + 配对天数），样本不足（`sample_sufficient` 为假或超额全空）时显示“待验收（样本不足）”。
2. **仓位表不再旧一天**：`position.py` / `risk.py` 原来只在 19:22 的汇总建站跑，选股这趟只跑 `merge_data.py`（它不动 position/risk 段落），所以选股更新后仓位表还停在上一趟的选股上。`daily-picks.yml` 在“合并前端数据”后加了“重算仓位与风控”一步，两个脚本都按 `--date` 当天重算。仓位公式与封顶没动。
3. **评分走势图只标最后一点**：原来每个点都标分数，挨得近的（48/46、37/35）在同一个 x 上压在一起。现只标每条线最后一个点（当天的值）。
4. **横向溢出**：主因是第 1 条的没断行 JSON。修好后 `style.css` 又加了兜底：`#track-list, #risks-list, .brief, td { overflow-wrap: anywhere; }`。没用 `overflow-x: hidden`。
5. **选股双表加标注**：`report.json` 里同一策略出现两次，策略层的 `llm_ranked` 区分（False = 纯规则，True = AI 复核）；pick 自己的 `llm_ranked` 两张表都是 False，不能用来区分。`merge_data.py` 的 `_summarise_picks` / `_summarise_summary` 现在给每条策略写 `source`（"ai" / "rules"），前端在策略名后标“AI 复核 / 规则筛选”；老数据没这个字段时不标、不猜。
6. **大盘复盘数据缺失提示**：复盘是 DSA 模板生成的文字，涨跌家数/成交额没采到时模板会写明数据缺失、但结论句照样下。`merge_data.py` 检测标记（“数据缺失 / 数据未采集 / 数据为空 / 成交额0亿元 / 上涨0家”）记 `market.data_missing`，原文不动；前端有标记时在复盘上方加一句“今日涨跌家数、成交额数据缺失，大盘复盘为模板生成，结论仅供参考。”
7. **选股日期说明**：选股（11-27）比研报（11-29）旧时页面没解释。`renderPicks` 在 `picks.trade_date` 与当日 `trade_date` 不同时，在选股区显示“选股为 2026-11-27（最近交易日）；周末无交易，选股停在上周五。”（日期取数据里的实际值）。

8. **大盘提示回填**：`merge_data.py` 只在当天有新 `dsa.json` 时写 `market.data_missing`；周末没有新研报文件时沿用旧的大盘文字，旧文字没有这个字段，提示出不来。现沿用旧 market 时也补算一次 `data_missing`（`85cc934`）。
9. **走势图末尾日期标签被切**：SVG 的 x 轴标签全部 `text-anchor="middle"`，最后一个点在右边缘，`11-29` 的右半边超出画布被卡片切掉。现首标签 `start`、末标签 `end`，中间不变；末点分数标签同样右对齐（`7647c0c`）。
10. **仓位区没写日期**：仓位表不知道对应哪天的选股。`index.html` 在仓位标题加 `<span id="position-date">`，`renderPosition` 填 `position.trade_date`（`7647c0c`）。
11. **0 只入选画空表**：`放量突破 · 规则筛选（0 只）` 只有表头、没有行。0 只时不画表，写“今日无入选。”（`7647c0c`）。
12. **风险列英文**：上游 AI 的风险等级是 `low / medium / high`，前端原样显示。现映射成 低/中/高；规则版已是中文，原样显示（`7647c0c`）。

## 九、验收后确认不是问题的项（2026-11-29）

- AI 复核只有 8 张表（规则 10 张）：低波质量、放量突破本来就没有 AI 复核表，是上游数据，不是 bug。
- 大盘正文仍自相矛盾（提示称数据缺失，正文照样给指数和结论）：上游 DSA 模板原文，提示是能做的上限，不改上游文字。
- T+ 表每天行数不同（11-29 是 8 行、11-28 是 7 行、11-27 是 6 行）：每天有验收记录的策略数本来就不一样。
- 风险全是“低”是正常的：上游 12 分制，<4 分都算低，不能用来排风险高低。
- AI 入选理由里夹杂英文片段（screen、reversal、momentum、RSI）：上游 AI 输出原文，前端不改。

## 十、2026-11-29 最终验收 7 处轻微问题（已修，待上传）

- 验收是 W-Tao 让 Muse 最后全面登页面检查，核心全过，剩 7 处轻微问题，他让 7 处都修。
1. **低波质量、放量突破无 AI 复核表且无说明**：AI 复核那晚只覆盖了 8 个策略（report.json 里低波/放量突破没有 llm_ranked 的那次运行）。前端 `renderPicks` 现在给有规则表、无 AI 表且入选 >0 只的策略补一句“本次无 AI 复核。”（放量突破 0 只时只写“今日无入选。”）。
2. **研报标题日期差一天**：周末沿用周六研报时标题拿当日 trade_date（11-29）充数，报告文件却是 11-28 的。`merge_data.py` 现在记 `reports_date`（并入 dsa.json 的那天；老数据从报告链接 `data/reports/<日期>/` 里反推），前端标题改用 `reports_date`，回退 trade_date。
3. **大盘复盘末尾悬空标题**：`【结构化数据附录（系统解析用）】` 后面没内容。`extract_dsa.py` 的 `_md_to_text` 去掉末尾这个空标题（以后新数据不再有）；前端 `renderMarket` 也 strip 一次，旧数据立即生效。
4. **大盘正文与选股导语看着矛盾**：两处不是一个人说的——选股导语是 DeepSeek 的 AI 复核观点，大盘复盘是 DSA 模板文字，数据还缺。前端现在给 AI 简报加来源标签“AI 复核观点（deepseek-v4-flash）：”，大盘缺数据提示不变。上游原文不动，没改写。
5. **仓位引言与表格不符**：引言写“止损价那栏是空的”，表里根本没这一栏。引言改成“止损价没法算，因为没有你的成本价”。
6. **T+ 表三天行数不同无说明**：说明里加一句“每天只列当天有验收记录的策略，所以三天的行数不一样。”
7. **报告页混英文内部标识**：`extract_dsa.py` 加 `_SOURCE_ID_CN` 映射（storage.get_analysis_context→本地日线缓存、intraday_realtime_overlay→盘中实时叠加、realtime_quote→实时行情、market_review_runtime→大盘复盘（运行时）、news_context_missing→无新闻数据、technical: partial→技术指标：部分等），只翻已知的标识，没见过的原样保留；11-28 的 4 个 HTML 报告页已用新 extract 重新生成并核对过，diff 只有这些翻译。**主站 AI 入选理由里的英文片段（screen、reversal、momentum）是 AI 原文，没动**——那是 AI 自己写的理由，改写等于篡改 AI 的话。
- 缓存版本：`app.js?v=9`、`style.css?v=2`。

## 十一、2026-11-29 英文翻译（W-Tao：看不懂英文）

- AI 入选理由里的英文是上游策略键名和指标缩写，W-Tao 要求翻成中文。前端 `app.js` 加 `translateEn`（只改显示，不改存的数据）：screen→规则筛选、reversal→超跌反转、momentum→趋势质量、RSI→相对强弱指标、PE→市盈率、PB→市净率、MA<n>→<n>日均线；用在选股入选理由、研报 summary、AI 简报三处。实测：规则筛选 74分、超跌反转 84、趋势质量第一、相对强弱指标超买、市盈率 36.6、市净率0.56、20日均线、5日均线，页面上已无 screen/reversal/momentum/RSI/MA。
- 报告页（extract_dsa.py 的 `_translate_source_ids`）同样加了这组映射，11-28 的 4 个 HTML 报告页已用新 extract 重新生成并核对过，diff 只有这些翻译（剩下 4 个 "PE" 是 `<!DOCTYPE html>` 里的，不是内容）。
- 缓存版本：`app.js?v=10`、`style.css?v=2`。

- 续（2026-11-29 17:41 W-Tao：剩下 track-record、ROE、N/A 也翻）：回测/因子那两句“等 track-record 积累后再看”改成“等历史战绩积累后再看”（backtest.py、factors.py 的 note 文案，改完要跑一次 build-site-data 重建数据才生效）；extract 的映射再加 ROE→净资产收益率、N/A→无数据，11-28 的 4 个 HTML 报告页已重新生成并核对过，diff 只有这两处。AlphaSift、DeepSeek、akshare、STOCK_LIST Secret、quant-platform 这些名字不动（专有名词/密钥名）。

- 续（2026-11-29 17:55 验收又发现两处，也翻了）：大盘复盘里的 risk-on→风险偏好、beta→贝塔（app.js 的 translateEn 加映射，renderMarket 也过翻译，之后每天的新复盘自动翻）；报告页置信度理由里的混写“技术partial、新闻missing、基本面partial”（extract 的映射加兜底 partial→部分、missing→缺失，放最后、先跑专名，11-28 的 000625、002709 两页重新生成并核对过，diff 只有这两处；002242、600176 不用重生成）。缓存版本：app.js?v=11。

- 续（2026-11-29 20:46 W-Tao：修标点）：报告页置信度理由里上游原文 “。；” 连用（“故置信度只能为中。；当前市场…”），extract 的映射加 “。；”→“。”，11-28 的报告页重新生成并核对过，diff 只有这两处标点（000625、002709 各一处；002242、600176 没有这处标点，不用重生成——但本次 4 页都重新生成过，内容一致）。大盘复盘里没有 “。；”，不用动前端。

- 续（2026-11-29 22:01 W-Tao：Top 5 也翻）：大盘复盘里 4 处 “行业/概念板块领涨/领跌 Top 5” → “前 5 名”（app.js 的 translateEn 加正则 / Top (\d+)/ → 前 $1 名，以后 Top 10、Top 3 也自动翻）。K 线、H 股、Ⅲ（申万行业代码）是行情简称和代码，不动。缓存版本：app.js?v=12。

## 十二、2026-11-29 全面验收 14 项问题（W-Tao：一次做完，设计/逻辑/显示/使用全查）

桌面 1919px 全验，手机 390px 云端浏览器调不了视口、未直接验（CSS 有 600px 以下适配；AI 表在桌面已折断，手机只会更挤，修完后用真机复查）。

- **高 1 评分日变化日期标错**：导语写“对比 2026-11-29 与 2026-11-27”、列头“今日”，但数字是 11-28 的。根因：renderScoreChange 取 history 最后一天（11-29 顺延快照）当“今天”。修：app.js 加 effectiveDays()，去掉末尾与上一天分数完全相同的顺延天，“今天”取最近一次评分真正变了的那天（现为 11-28）；导语改成“对比 2026-11-28 与 2026-11-27”，列头直接写日期 11-28 / 11-27，不再写“今日/上次”。
- **高 2 走势图虚构 11-29 数据点**：横轴含 11-29，四条线 11-28→11-29 全平。修：同上，走势图只画 effectiveDays（现为 11-27、11-28 两点）。
- **中 3 AI 复核表数字拦腰折断**：76.51 显示成“76.5”/“1”，表头“风险”折成“风”/“险”。根因：style.css 里 `td { overflow-wrap: anywhere }`（之前为修横向溢出加的）把数字也拆了。修：选股表排名/代码/得分/风险列加 `white-space: nowrap`，表头也 nowrap；td 改成 `overflow-wrap: break-word`（只在词本身溢出时才断，入选理由列仍可断行）。
- **中 4 600176“下次检查”晚一天**：写 2026-12-01，其他三份是 11-30（周一才是下一交易日）。上游原文就错了：report_20261127.md 里 600176 那行改成 2026-11-30 09:30（下一交易日开盘），和其余三份统一；600176.html 重新生成，diff 只有这一处。
- **低 5 研报卡片顺序乱**：600176、002242、000625、002709，既非评分降序也非自选股顺序。修：renderReports 按自选股顺序排（002242、000625、600176、002709），不在自选股里的排最后。
- **低 6 自选股输入框占位文字被截断**：“000001”显示成“00000”。修：style.css 加 `#new-code { flex: 1; min-width: 180px; }`，输入框占满行宽。
- **低 7 残留英文 3 处**：主页“STOCK_LIST Secret”→“STOCK_LIST 密钥”（index.html）；002242 页脚“腾讯行情（quote）”去“（quote）”、000625 页脚“行情/日线：tencent”→“行情/日线：腾讯”（extract 映射加 tencent→腾讯、（quote）→""，注意 realtime_quote 先翻成实时行情，不冲突）；4 个 HTML 报告页重新生成，diff 只有这三处。
- **低 8 评分变化/走势首次加载“加载中…”几秒、失败无提示**：loadScoreHistory 加 8 秒超时，超时显示“历史评分加载超时，请刷新重试。”（已有 catch 兜底“暂无历史评分。”）。
- **低 9 页首日期格式混用**：“2026-11-29 更新于 2026/11/29 17:53:02”。根因：`toLocaleString('zh-CN')` 出斜杠。修：手动拼 `YYYY-MM-DD HH:MM:SS`，全用 -。
- **低 10 走势图 Y 轴刻度不均匀**：24、32、41、49、57。修：lo/hi 取 10 的整倍数（现为 20、30、40、50、60）。
- **低 11 大盘复盘正文自相矛盾**：上游模板文字（“权重失血”“上证50止跌”与“全线大幅收涨”同段），原文不动、没改写；已有数据缺失提示“大盘复盘为模板生成，结论仅供参考。”，不修。
- **低 12 四份研报成交量异常放大**（116/188/91/152 倍）：上游数据问题，报告内已标注异常并降权，不是页面显示错误，不修。
- **低 13 只有 002709 页脚多两行**（报告生成时间/分析模型）：上游原文只有最后一份带这两行。修：从 report_20261127.md 里去掉这两行，002709.html 重新生成，四份页脚统一（模型信息主站已有，不丢）。
- **低 14 仓位表标题日期 11-29、选股基础 11-27，没说明口径**：修：renderPosition 在选股日期与仓位日期不一致时加一句“仓位按 2026-11-27 的选股算（最近交易日）。”
- 验收：本地 node harness 用 live 数据跑 app.js v13，13 项检查全过（变化区导语/列头/算术、走势图无 11-29 点、Y 轴 20/30/40/50/60、研报卡片顺序、仓位口径、页首日期、CSS、Secret→密钥、版本 v13/v3）；4 个 HTML 报告页重新生成并 diff 过，diff 只有上面说的改动。dsa.json 没动（重新生成只差市场复盘末尾的系统附录标记，renderMarket 本来就 strip 掉，不上传）。
- 缓存版本：`app.js?v=13`、`style.css?v=3`。

## 十三、2026-11-29 验收复查又发现 4 个新问题（W-Tao：自己检查、自己修复）

- **仓位引言“截断”是误报，不用修**：验收说引言在“所以全是”处断了。查了线上 index.html 源码和 CSS：原句完整（“……所以全是 0%，建议不下注。止损 8%、跟随止盈 5% 是定死的规则；止损价没法算，因为没有你的成本价。只是建议，下单由你在券商 App 里决定。”），没有 line-clamp/max-height 之类裁剪样式，是验收方把换行看成了截断。复查时直接读整段文字确认。
- **大盘复盘指数表没表格样式**：复盘里的指数表（指数/最新/涨跌幅/开盘/最高/最低/振幅/成交额，6 行）是纯文本行，贴出来数字挤在一起。修：app.js 的 renderMarket 认出这 7 行（“指数 最新 涨跌幅”起头、接着 6 行指数），画成真正的 <table>（🟢/🔴 和涨跌幅拼成一格）；认不出来就原样贴，不报错。复盘其余正文不动（“上涨0家”与指数成交额的矛盾是上游数据缺失问题，已有缺失提示，不改写原文）。
- **002709 报告页脚措辞重复**：“本地日线缓存日线”“大盘复盘（运行时）大盘摘要”。根因：extract 的映射把标识翻了，但标识后面直接跟的中文（没括号）又留了一份。修：extract 的 _SOURCE_ID_CN 最前面加三条长串（先跑长串再跑短的）：storage.get_analysis_context日线→本地日线缓存、market_review_runtime大盘摘要→大盘复盘（运行时）、realtime_quote基本面（部分）→实时行情（基本面，部分）。002709.html 重新生成，页脚现为“腾讯行情、本地日线缓存、akshare筹码、实时行情（基本面，部分）、大盘复盘（运行时）；新闻数据缺失”。其他三页重新生成过，diff 为空。
- **AI 复核表行业名还折行**：“非银行金融”拆成“非银行金/融”、“消费电子设备”也折。上一轮只给排名/代码/得分/风险列加了 nowrap，漏了行业列。修：style.css 把第 4 列（行业）也加进 nowrap（只有入选理由列还允许断行）。
- 验收：本地 node harness 用 live 数据跑 app.js v14，16 项检查全过（上一轮 13 项 + 指数表真表格 6 行、仓位引言完整、002709 页脚无重复）；002709.html 重新生成并 diff 过，diff 只有页脚这一行。
- 缓存版本：`app.js?v=14`、`style.css?v=4`。

## 十四、2026-11-29 验收复查又发现 4 个新问题（续：报告页里两处）

- **002709“数据透视”筹码行是裸数字**（“筹码：8.6 | 28.05 | 25.53 警惕”，读不出哪项是哪项）。根因是上游 DSA 原文就没标。顺序是报告自己在“筹码风险”段里写明的，四份报告都对得上（002242: 91.4/31.06/31.46、000625: 42.1/29.55/28.24、600176: 1.8/7.2/23.39、002709: 8.6/28.05/25.53），extract 加两条正则直接标出来：获利比例 X% | 平均成本 Y 元 | 90% 集中度 Z%（第三个数已经带“90%筹码集中度”字样的不动；“警惕”只出现在这 4 行上）。4 个 HTML 报告页重新生成并 diff 过，diff 只有筹码行和信号行。
- **“最强看多信号”和“最强看空信号”挤在同一个段落**：Markdown 里两行连着，生成 HTML 时合成了一个 <p>。修：extract 的段落生成里，遇到 `**🐂` / `**🐻` 开头的行先断段，各自成段（🐂/🐻 只出现在这 8 行上，不会误伤别的行）。
- 另外两处不修：002709 成交量“放大 152 倍”是上游数据问题，报告已降权（见十二、12）；“评分日变化/走势”首次加载显示“加载中…”是正常异步加载（已加 8 秒超时提示），不是故障。
- 缓存版本不变：`app.js?v=14`、`style.css?v=4`（本轮只改了 extract 和 4 个报告页）。

## 十五、2026-11-30 成交量异常放大 + 大盘复盘矛盾（W-Tao：这个问题必须要解决；能不能换上游）

### 结论先说：换上游解决不了这两个问题。根因都在 DSA 内部和免费数据源的机房 IP 封锁上。

### 成交量放大 ~100 倍——根因找到，是 DSA 内部单位换算 bug（已修）
- **根因**：DSA `src/core/pipeline.py` 的 `_enhance_context` 把实时行情量（腾讯，已归一为**股**）除以昨日日线量（efinance/akshare，单位**手**），直接相除放大约 100 倍。基础上下文（`_build_analysis_context_from_daily_df`，pipeline.py:2351）算的日线/日线量比是正确的（同单位），但被实时量覆盖了。
- **证据**：量比（纯日线算）1.5 属正常，而“较昨日”却是 116.84 倍；116.84/100=1.17，与量比一致；四只股全是约 100 倍（002242: 116.84、000625: 188.8、600176: 91.28、002709: 152.31）→ 真实量比约 1.17 / 1.89 / 0.91 / 1.52，全是正常值。DSA 自己也认这是异常（analyzer.py:5504 有 >10 倍降权提示）。
- **为什么换数据源没用**：日线源（efinance/akshare/baostock/Tushare）量全是手，实时源永远是腾讯（股）。换哪个日线源，实时/日线的单位差都在，照样 100 倍。换 DSA 本身等于重建平台，没必要。
- **修法（已做）**：给 DSA 打最小补丁 `patches/dsa-volume-unit.patch`，工作流运行时 `git apply` 到 vendor/dsa（不 Fork 上游）。补丁逻辑：基础上下文已有日线/日线量比时不再用实时量覆盖；仅当基础上下文缺失量比时才用实时量兜底（盘中）。量比、换手率（实时源的正确数据）不受影响。
- **验证**：补丁在 pin 的 SHA（a780a5b）上 `git apply --check` 通过、语法检查通过；逻辑模拟：补丁前 117.0（错）、补丁后 1.17（对）、基础缺失时兜底保留原行为。工作流已加打补丁步骤（`git apply` + `grep` 校验，失败即报错）。升级 DSA_SHA 后若此步失败，需按新版代码重做补丁。
- **待验证**：下次 DSA 运行（2026-11-30 18:07，或手动触发）后，检查新报告的“成交量较昨日”是否为正常值（约 0.5–2 倍），且量比/换手率仍在。

### 大盘复盘自相矛盾 + 宽度数据缺失——免费源系统性拿不到，治本要付费源
- **宽度数据（涨跌家数/成交额）系统性缺失**：`get_market_stats` 的链是 TickFlow（付费，未配）→ efinance（东财）→ akshare（东财/新浪）→ …，免费源在 GitHub Actions 机房 IP 上拿不到。11-27 晚和 11-28 两次运行都是 0/0/0，不是偶发。指数数据和板块榜是好的（来自别的接口）。
- **“自相矛盾”其实是 LLM 表述歧义 + 数据缺失的叠加**：LLM 已正确处理缺失（明确写“数据未采集或采样失败”，结论留余地“宽度待验证”）；矛盾感来自它把“上证50”既指指数（+2.94%）又指权重成分股（银行 -2.17%、电信 -1.96% 跌了）——“上证50能否止跌”说的是权重股，不是指数本身。复盘自己的“指数结构”一节把这个分化解释清楚了。
- **换数据源治标不治本**：Tencent 没有 get_market_stats（返回 None）；baostock/pytdx/yfinance 也没有宽度接口。免费源里只有东财/新浪能给宽度，而它们在机房 IP 上就是拿不到。
- **治本选项（需 W-Tao 决定，要花钱）**：Tushare（需 TUSHARE_TOKEN，2000 积分，约 ¥500/年）或 TickFlow（付费 API）。接上后宽度数据就能正常进复盘。
- **免费修法（待定）**：展示层加一句澄清（“上证50能否止跌”指权重成分股），并把数据缺失提示做得更醒目——治标，不改 LLM 原文。

### 宽度爬虫（2026-11-30，W-Tao：拿不到就用爬虫去爬，不用非要接 API）
- **实测（本地 VM，机房 IP）**：东财 push2 clist 502、新浪 403、腾讯超时——和 DSA 在 GitHub Actions 上的失败一致。**新浪能爬通**：`Market_Center.getHQNodeData` 每页 100 条循环翻页，全 A 5580 只，1 分 44 秒；11-27 数据：上涨 5381、下跌 181、平盘 18、涨停 542、跌停 1、两市成交额 20169.56 亿（上证 9298 + 深证 10700 ≈ 2 万亿，对得上）。
- **同花顺 realhead 是个坑**：通是通的，但 407 字段是总市值不是成交额（上证 4.8 万亿），指数 realhead 里没有成交额字段，已从兜底里去掉。
- **脚本**：`scripts/fetch_market_breadth.py`，东财 → 新浪顺序试，算宽度写 `docs/data/market_breadth.json`（date/up/down/flat/limit_up/limit_down/total_amount/source/complete）。涨停阈值：科创/创业板 19.9%，其余 9.9%。
- **探针**：`.github/workflows/probe-breadth.yml`（手动触发），验证爬虫在 GitHub Actions 机房 IP 上是否能通。已上传并触发，待看结果。验证通过后：把爬虫接进 daily-analysis.yml（DSA 运行前跑），再给 DSA 打补丁让 `get_market_stats` 优先读这个 JSON。

### 宽度爬虫探针结果（2026-11-30 09:05，PR #6，提交 05750cc）
- **探针跑通了**：GitHub Actions 上新浪返回 5580 行，complete=true，工作流 Success（1 分 14 秒）。证明机房 IP 能拿到新浪数据，爬虫路线可行。
- **但这次是开盘前快照**：09:05 跑的，市场 09:30 才开，所以上涨 0、下跌 0、平盘 5580、成交额 0——不是数据错，是还没开盘。交易时段再跑才有真实宽度。
- **东财在 GitHub 上不是 502，是解析错**：`ValueError: could not convert string to float: '-'`——东财回了数据，但未开盘时涨跌幅字段是 '-'，float('-') 崩了。已修：加 `_to_float`，'-'/空/非数字按 None 处理（停牌股不计入涨跌，平盘按 0 算）。
- **接线（已做，待 18:07 验证）**：daily-analysis.yml 里 DSA 运行前先跑爬虫（`continue-on-error`，失败不阻断分析），写 `docs/data/market_breadth.json` 并拷进 vendor/dsa；补丁 `patches/dsa-market-stats.patch` 让 DSA 的 `get_market_stats` 优先读该文件（须为当日北京时间且 complete=true，否则走原链路）；MARKET_BREADTH_FILE 环境变量指向它。补丁在 pin 的 SHA 上验证过可应用、语法通过、逻辑模拟通过（当日+完整命中、旧日期/不完整不命中）。
- **探针工作流**：`.github/workflows/probe-breadth.yml` 验证完可删（暂时保留，交易时段可再触发一次确认真实宽度）。
