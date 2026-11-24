# 美股来源扩充与采集优化

适用上游：`D:\financial_data_project2`。本次修改只涉及采集、筛选和来源调度，未修改 StockMixer 主干、损失、训练或评估。

## 新增网站及实际检查

共评估21个新增候选；用当前采集器的代理、robots与访问规则检查后，16个入口可下载，默认启用。美股允许网站从34个增加到50个。入口可下载并不证明每篇文章都能解析或通过日期、事实验收。

|类别|默认新增域名|重点内容|
|---|---|---|
|宏观及能源|eia.gov、census.gov、dol.gov|能源供需、零售住房贸易、劳工政策|
|政策及历史资料|ustr.gov、govinfo.gov、whitehouse.gov、obamawhitehouse.archives.gov、trumpwhitehouse.archives.gov|贸易、政府发布、历届政策；按原始公开日期使用|
|行业监管|ftc.gov、fda.gov、justice.gov、cftc.gov|竞争并购、医药审批、金融执法、商品与衍生品监管|
|公司公告|globenewswire.com|公司新闻稿、业绩与经营变化|
|财经及经济新闻|cbsnews.com、ibtimes.com|公开商业、经济与政策新闻|
|论坛|siliconinvestor.com|有独立发布时间的具体帖子，保留观点归属|

论坛原有 Reddit、Stocktwits、Bogleheads、Elite Trader 等继续保留。论坛主题列表和混入多年回复的整帖不能当成单篇早期新闻；需要正文和来源时间通过核验。转载新闻稿不等于独立事件。

以下5个新增来源暂不默认启用，保留在 `us_source_catalog.json`：

|来源|本机本次检查|
|---|---|
|federalregister.gov|入口路径被robots拒绝|
|spglobal.com、investopedia.com、investorshub.advfn.com|HTTP 403|
|rollcall.com|读取超时|

没有绕过登录、付费墙或robots。其他旧网站也可能随时改变访问方式。

完整来源入口、用途、类别、检查状态：`us_source_catalog.json`。实际下载检查：`logs/source_checks/20261121_023138_US_sources.json`。网站类别用于说明；运行时允许范围仍由 `config.yaml → search.market_domains.US` 控制。

## 适度放宽与效率调整

|配置/逻辑|之前|本次|
|---|---:|---:|
|search.domains_per_query|1个轮转网站|3个轮转网站|
|collection.screen_in_read_max_chunks|1片|2片|
|collection.max_documents_per_cycle|10篇|20篇|
|ollama.max_calls_per_cycle|30次|60次|

`domains_per_query`只作用于启用来源轮转的月度历史/常规轮转检索；年度历史首轮仍使用全部允许网站。旧默认值1保留兼容。每个请求仍最多20条候选，每轮搜索80次未提高。

最多两片的文章先校验日期，再由正文提炼本身判断useful，省去独立的相关性筛选。三片及以上仍保留独立筛选，避免长篇无关材料消耗。日期、数字、实体、字典选择、原文引文、行业传播范围的核验没有关闭。

提示词明确允许普通经营变化、短讯、计划及有事实依据和归属的论坛观点，不要求新闻重大、新颖、含ticker或讨论股价。政治消息需要政策、贸易、成本、资金或风险方面的金融联系；不将公司事件扩散至全行业。`semantic_evidence_v2`、0.75阈值及类型化市场范围继续使用。

RSS现在会跨来源公平取候选、按规范URL去重、正确选择Atom文章链接；一个订阅读取失败不阻断其他订阅，全部失败会明确报错。当前仍为Tavily历史检索，RSS未启用；近期RSS不能替代2013—2022年的历史补采。

20篇/60次是每批调度上限，并非文章数或速度翻倍承诺。完整模式原本会自动续批；提高批次上限主要减少额度切换并容纳较多正文处理。

## 如何运行

先检查配置和本机模型：

```powershell
conda activate finance_crawler
cd D:\financial_data_project2
python main.py --validate-config
python main.py --doctor
```

当前生产采集器处于暂停。本轮修改了来源及配置，首次恢复使用：

```powershell
python resume_crawler.py --new-config
```

此命令会实际启动采集及可能计费的搜索。它归档暂停描述，保留已有新闻、队列及旧搜索断点；新配置使用自己的发现范围，新闻仍按来源ID去重。不保证不同搜索范围间没有重复搜索请求。

来源自检：

```powershell
python check_us_sources.py                          # 配置检查，不联网
python check_us_sources.py --network --timeout 15   # 仅公开入口下载；不搜索、不Qwen、不保存正式新闻
```

新新闻仍保存12字段JSON、审计、短原文证据及实际处理时间。标题未知为null，不影响合法摘要接入；行业和市场来自字典/枚举选择。来源不提供的身份、日期或行业影响依据不会被补造。当前成功后删除全文，只保留摘要、短证据和哈希，不能据此重建全文。

采集一段后安全暂停，再冻结导出：

```powershell
python pause_crawler.py
python export_ready_news.py
```

导出无Qwen或网络请求，合并已验收旧批次和新版新采集结果。将打印的快照路径写入下游 `D:\finance\model\StockMixer+llm\StockMixer\configs\llm.yaml → pipeline.retrace_artifact`，核验抽检绑定后运行下游 `python main.py --step check`、`python main.py --new`。新采集成功的同一批字段不需额外retrace。

## 覆盖仍要按有效输入衡量

优先NASDAQ/NYSE的2013-01-02至2017-12-08，以及SP500的2016-01-04至2022-05-25。分别统计训练/验证/测试的有效独立事件、活跃交易日和股票覆盖，不能只看JSON总量，也不能按测试收益挑新闻。

`news_backfill.yaml`中的月度市场8篇、行业16篇仍只是候选规划目标；`plan_news_backfill.py`没有自动驱动爬虫逐项执行缺口任务。当前优化扩大了现有发现能力，尚未承诺补满每个月、每个行业。下一步可将缺口计划作为单独受预算约束的发现任务，并按有效事件反馈停止。

增加新闻不能补齐未知历史行业成员，也不能保证融合IC或收益提高。旧新闻不会自动重判；若希望恢复被旧规则拒绝的记录，应另建受控重审版本，不能清空原断点或混用旧面板。

## 验证记录

新增10项离线专项测试，覆盖多源轮转及断点恢复、双片文章省略筛选但仍由正文拒绝、RSS公平去重、Atom链接及故障处理、EIA正文标题和日期绑定。完整回归结果见 `logs/20261121_source_expansion/regression.log`。

真实检查下载21个网站入口，另抽查一篇2013年EIA历史文章，修复了原解析器误取网站h1且漏掉文章日期的问题。只对该来源detail.php的单一文章容器绑定标题、正文和日期；日期仍由正常发布时间流程核验，歧义不强填。未调用付费搜索或Qwen、未启动正式采集、未写入正式新闻或训练。上述下载和解析检查不能替代真实文章摘要、字典分类及FinBERT面板验收。
