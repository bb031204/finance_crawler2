# 覆盖率改进（2026-11-24）

分支 `feat/coverage-validation-edgar-8k`。所有改动在采集器**下次启动**时生效，不影响正在运行的进程；本次未停止、重启或恢复采集。

## 1. 校验误杀

`.runtime/simple/model_errors` 中有 2,655 条"数字缺少同单位原文证据"。其中 1,318 条是无单位数字：784 条像日期里的日（1–31），405 条是年份，其余多为 `Form 8-K`、`Item 2.02` 这类编号。

- `numeric_qualifiers.py`（`numeric-evidence-2`）：位于日期（英文月日年、ISO、美式、中文年月日）、单独四位年份、SEC 表单/Item/Rule/Section/Exhibit/File No. 中的**无单位数字**只作标签，不再要求原文数值证据。金额、百分比、股数、人数仍严格校验，例如 "Apple opened 1,950 stores" 仍会被拒。
- `summary_quality.py`：200–350 字 / 120–190 词仍是提示词目标，改为软约束；只有超过硬上限（中文 600 字或 1500 可见字符；英文 320 词或 2700 字符）才要求修复。原规则下两次修复失败会丢掉整篇。
- 这两个文件属于 `market_relations.EXTRACTION_DEPENDENCIES`，语义缓存指纹会随之变化：重启后已缓存的片段会重新调用 Qwen，此前因模型错误被暂停的候选也会按新指纹重新尝试。已保存的正式 JSON 不受影响。
- 已经超时删除的失败原文不会自动重评。
- 未实施"失败稿件降级保存"：它会改变正式 JSON 契约和原文留存规则，需要单独确认。

## 2. 采集时间窗

原窗口 2013-01-01~2022-05-25 正好是 NASDAQ/NYSE（2013-01-02~2017-12-08）与 SP500（2016-01-04~2022-05-25）行情轴的并集，**不收窄**。另外，修改日期会改变 `collection_scope_digest`，使约 3 万个已排队候选失效。

改为新增 `collection.priority_years`（`config.yaml` 设为 2013–2017）：只调整处理顺序，先处理这些年份的候选，其余年份随后处理。它不进入 `collection_scope_digest`。注意：`config.yaml` 变化后，旧的暂停描述符不能用 `resume_crawler.py` 混用，需要正常启动。

## 3. EDGAR 8-K 定向采集（`edgar_8k.py`）

独立工具，不调用 LLM，不写正式 JSON、`state.json` 或审计。复用 `Sources.sec_get`（SEC 联系头、robots、代理），请求间隔默认 0.25 秒（SEC 上限 10 次/秒）。

```powershell
& C:/Users/marti/anaconda3/envs/finance_crawler/python.exe -X utf8 -B edgar_8k.py resolve --pool "D:/finance/model/StockMixer+llm/StockMixer/docs/stock_company_mapping.csv" --dataset NASDAQ --start 2013-01-02 --end 2017-12-08 --output data_enriched/edgar_8k/NASDAQ_2013_2017
& C:/Users/marti/anaconda3/envs/finance_crawler/python.exe -X utf8 -B edgar_8k.py collect --output data_enriched/edgar_8k/NASDAQ_2013_2017
```

- **resolve**：候选 CIK 来自 SEC 当前 ticker 表，以及窗口内季度主索引中 8-K/10-K/10-Q 申报人的历史名称（可找到已退市或改名的公司）。接受条件：窗口内有申报，并且（SEC 名称或窗口内曾用名与股票池名称匹配，或两个来源一致）。多个 CIK 同时通过时报告冲突，不猜。
  - Wikidata 的 SPARQL 端点被 robots.txt 禁止，未使用。
  - 输出 `cik_resolution.jsonl`、`resolution_manifest.json`，并附当前 SEC SIC。
- **collect**：对核验通过的 CIK 读取 submissions（含历史分卷），取窗口内 8-K/8-K/A。每份申报读取索引页，记录：
  - SEC **Accepted 时间**（美东，秒级）——真实的历史可得时间；
  - Item 编号；
  - 索引页 SIC（带日期的观察）；
  - 优先 EX-99 新闻稿，否则从 8-K 第一个 Item 标题起的正文首段（≤2000 字符，留存文本哈希）。
  - 输出 `filings_8k.jsonl`、`errors.jsonl`、`filings_manifest.json`；按 accession 断点续跑。
- **NASDAQ 核验结果**（2013-01-02~2017-12-08）：1026 只中 **831 只核验通过**（825 个 CIK），7 只冲突，188 只未解决（159 只无候选，28 只名称不符，1 只窗口内无申报）。
  - 两源一致 450 只；仅窗口历史名称 322 只（多为已退市或改名的公司）；仅当前 ticker 52 只；10 只通过"唯一两源一致"打破平局。
  - 名称检查拦下了 ticker 被复用的情况，例如 ACET 现属 Adicet Bio，已正确对应到当年的 Aceto Corp。
  - 公司在窗口结束后才启用的名称不参与匹配，例如 COHR：II-VI 在 2022 年改名为 Coherent Corp.。
- 30 份 8-K 冒烟测试：28 份成功，2 份索引 404（下次运行会重试）。Accepted 时间与 submissions 的 UTC 时间全部一致，索引页 SIC 全部取到。新闻稿摘录开头常带公司地址抬头，暂未剔除。
- `data_enriched/edgar_8k/` 已加入 `.gitignore`：全量文件预计较大，可用本工具重建。
- 首段摘录是为离线 FinBERT 编码而保存的有界原文片段（SEC 公开申报），与"不永久保存完整正文"的约定不同，如需改为只存向量请告知。

测试：`python -B -m unittest discover -s tests -p "test_edgar_8k.py"`。
