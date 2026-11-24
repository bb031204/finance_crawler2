# 新新闻直接保存行业、范围与证据：使用说明

本次修改位于 `D:\financial_data_project2`。新闻采集时完成 Qwen 字典选择、范围判定和证据校验；无需再用 retrace 给新新闻补同一批字段。旧原始记录及已完成的 v5 批次保持原样。

## 保存内容

原有字段继续保留，新增顶层 `market_information`，形成 12 字段版本；读取兼容旧版本。有真实标题则保存，未知标题为 null，不能拿摘要冒充原始标题。

`market_information` 中保存：

- `industry_dictionary`：所用行业字典标识。
- `industries`、`industry_impacts`：Qwen 只能选择候选字典代码，程序回填标准名称；涉及行业与具备行业传播证据分别处理。
- `impact_scope`：company / industry / market，可多选，无证据不强填。
- `market_scope`：有市场影响依据后，选择 US_EQUITY / NASDAQ_LISTED / NYSE_LISTED。
- `scope_evidence`、`impact_scope_evidence`：对应范围的原文引文、理由及置信度。
- `entity_details`、`events`：实体与事件。
- `provenance`、`payload_sha256`：源ID/URL、正文哈希、字典/模型/提示词/代码版本及真实处理时间等溯源信息。

完整审计与证据包继续保存在配套目录，导出时一起打包。单独复制 JSON 会失去正文与哈希验证闭环；请复制导出的完整目录。不支持的可选行业影响会单独剔除并记质量标志，不应连同合法摘要一起丢弃。

## 下次采集

采集器目前仍暂停。本次配置已更新，第一次恢复新配置时运行：

```powershell
conda activate finance_crawler
cd D:\financial_data_project2
python resume_crawler.py --new-config
```

该显式选项归档旧控制状态并沿用队列、去重库及新闻，不清空旧数据。同配置下以后普通暂停恢复仍用 `python resume_crawler.py`。本次没有替你启动采集或付费搜索。

采集范围改为 2013-01-01 至 2022-05-25。`config.yaml` 的 `market_information.inline_json_details` 开启内嵌字段；`ready_export_base_retrace` 指向已完成的旧 v5，用于保留旧新闻；`ready_export_root` 指定新快照位置。

## 导出并交给下游

```powershell
python export_ready_news.py
```

只做本地校验和快照导出，不重新调用 Qwen、不联网。将已验收旧 v5 与新增采集 JSON 合并，原文件不修改。输出 `adapted/data/US`、必要的 `adapted/data/GLOBAL` 同内容视图、审计、证据、8 个结构化 Parquet 表和验收清单。更新快照用新时间戳，不覆盖旧产物。

将打印的输出路径写入下游 `StockMixer/configs/llm.yaml` 的 `pipeline.retrace_artifact`。这个配置名保留以兼容现有主程序，也接受新 collector-ready 快照；不表示新新闻还要重跑 retrace。

下游启用相应通道后执行 `python main.py`，依次导入、FinBERT 编码、投影/面板验收、训练、测试和预测。源快照验收通过不等于最终训练输入已通过；证据、历史成员、事件去重、价格窗口和训练样本门槛仍须通过。

当前已配置的旧库兼容快照：

`D:\financial_data_project2\data_enriched\ready_exports\20261119_230446_US_GLOBAL_collector_ready_v1`

1948 篇中成功导出 1942 篇，6 篇待复核排除。该快照从已接受的旧分析构建，没有重新推理、没有改写旧文章的处理时间。

## 补采稀疏时段

```powershell
python plan_news_backfill.py
```

`news_backfill.yaml` 配置日期、月度候选目标、官方来源和输出目录。该脚本仅生成缺口计划，不会启动爬虫或自动改队列。当前计划 393 条数据集/通道/月度缺口任务，跨数据集可重叠，不能当成 393 篇不同新闻。

优先补 NASDAQ 训练段的空缺月份，按宏观政策、行业监管/供需、样本公司公告定向采集。官方历史来源：

- [美联储历史 FOMC 资料](https://www.federalreserve.gov/monetarypolicy/fomchistorical2013.htm)：采用当时发布的声明，不能把多年后公开的会议实录按会议日期提前使用。
- [BLS 新闻发布](https://www.bls.gov/bls/news-release/)：保留真实发布时间和原始版本。
- [BEA 历史发布](https://www.bea.gov/news/archive)：不能用事后修订值冒充当时可得数据。

月度候选目标不是训练质量门槛。不得通过重复转载、延长新闻有效期、把公司事件扩散到整个行业或把未知行业强行回填制造覆盖。

## 本次验证及边界

上游 615 项离线测试通过。另用本地 qwen3:8b 对公司、行业、市场三个合成案例实测，3 次调用均通过，未写入正式新闻。该验证不能代表所有真实文章语义判断都正确。新采集 JSON 直接保存结构化结果；缺正文、时间、证据或实体关系的文章仍可能待复核。
