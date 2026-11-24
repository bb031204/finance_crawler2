# 2026-11-20：语义筛选、字典分类补充与旧库处理

本次目标是增加有效市场信息、提高三个数据集的覆盖，并保留证据与映射准确性。已修改上下游新增新闻模块；StockMixer网络、原始价格数组、窗口、损失、训练及测试实现不变。没有启动正式采集、1948篇全库重审或训练。

## 1. 为什么改为语义筛选

旧实现不仅用关键词召回候选，还会要求行业引文包含固定群体词、市场引文包含固定宏观/地域词。即使Qwen能理解正文，不命中这些词也可能没有输出选项。

新配置 `semantic_evidence_v2` 下：

1. 字典检索使用原词、版本化召回提示，以及字典本身的大类候选。总候选仍为24；其中可配置保留11个SP500-SECTOR大类，允许正文没有同词时按含义选择。提示词和大类候选不是证据，也不代表自动认定行业。
2. Qwen在同一次正文分析中选择代码、范围和证据，解释受影响对象与经济传导。行业需求句不再必须出现industry；每条宏观引文不再必须重复U.S.。
3. 程序核对代码属于候选及字典、引文确在来源中、置信度与理由完整、范围字段一致；交易所专属范围仍须有实际交易所证据。
4. 行业传播需明确的行业语义范围证据。公司自身财报、授信、合作、产品公告不能因行业已知就自动扩散。
5. 下游回放同版本审计和引文哈希，再确定股票成员；不重新调用Qwen，不由FinBERT猜股票。

固定关键词的否决被放宽，不是删除事实验证。发布时间、身份、数组顺序、证据归属、去重和未来信息检查继续执行。0.75置信度、市场事件数/活跃日门槛、5日新闻窗口没有降低或延长。

## 2. 字典分类如何补充

保留原587个字典条目、代码和字典SHA，新增有来源的证券分类关系：

| 目标数据集 | 补充关系数 | 补充的字典体系 |
|---|---:|---|
| NASDAQ | 86 | SP500-SECTOR |
| NYSE | 239 | SP500-SECTOR |
| SP500 | 441 | TRSR-INDUSTRY |

共766条。这是同一证券可以在另一分类体系下获得参考标签，不是766只新股票。匹配同时要求精确证券代码和规范化法律实体名称，保留股类后缀；6个分类冲突被排除。基金/ETF没有被赋予管理公司的经营行业。

未创建“所有SIC码等于TRSR码”之类的通用猜测对照。三种体系分别保存，以来源支持的证券成员关系衔接。新增关系无连续历史有效期，只能用于当前显式的reference_retrospective探索实验。

原先剩余未匹配股票仍为NASDAQ147只、NYSE392只；本轮没有把它们强行配满。按日期核验的历史观察覆盖也没有被扩大成全历史证明。

上游字典包：`D:\financial_data_project2\industry_data_semantic_20261120`。

下游字典包：`D:\finance\model\StockMixer+llm\StockMixer\news_assets\industry_dictionary_20261120_semantic`。

下游映射：`outputs/artifacts/news/industry_mapping/20261120_NASDAQ_NYSE_SP500_reference_v5_semantic`，其中 `reference_experiment_memberships.jsonl` 包含补充关系，股票轴和下标保持原样。

## 3. 已经测得的覆盖变化

只重放原有新闻和新映射，没有对真实旧新闻重新运行Qwen：

| 数据集 | 行业训练篇数 | 行业验证篇数 | 行业测试篇数 |
|---|---:|---:|---:|
| NASDAQ | 24 → 39 | 15 → 16 | 14 → 16 |
| NYSE | 35 → 44 | 16 → 16 | 14 → 16 |
| SP500 | 13 → 55 | 3 → 8 | 11 → 21 |

公司和市场通道数量没有因此增加。最新隔离报告：

`outputs/artifacts/news/diagnostics/20261120_015843_NASDAQ_NYSE_SP500_checks/REPORT.md`

这些是编码前候选，尚未应用全部旧抽检限制、FinBERT事件去重与最终面板验收，不能当成已完成的训练输入或准确率。语义规则对真实旧库的增量须重审后才能统计；没有把合成测试算作真实新闻。

## 4. 配置在哪里

上游 `config.yaml`：

```yaml
market_information:
  industry_dictionary:
    grounding_policy: semantic_evidence_v2
    semantic_anchor_count: 11
    directory: industry_data_semantic_20261120
    candidate_limit: 24
    min_confidence: 0.75
  scope_min_confidence: 0.75
```

`lexical_v1`保留为兼容选项；`semantic_anchor_count`支持0..11，总数受candidate_limit约束。召回提示在字典包 `retrieval_hints.json`，只用于检索排序，不写进原文引文。

下游 `configs/llm.yaml` 的industry_dictionary.directory/output已经切换新包、新映射。仍采用NASDAQ先行、market+industry、original训练复现和retrospective新闻时间口径；本次没有更改StockMixer主干参数。

上游 `news_backfill.yaml` 的月度候选规划目标提高为市场8篇、行业16篇，作为补采方向，不能当成训练门槛、独立事件数量或已补齐承诺。运行 `python plan_news_backfill.py` 仅生成规划，不启动搜索。优先补NASDAQ/NYSE训练期空缺月、不同产业和真实发布的宏观资料，联合去重，避免三数据集重复采集同一篇。

## 5. 旧数据是否需要重处理

| 数据 | 是否需要重做 |
|---|---|
| NASDAQ/NYSE/SP500行情数组、股票顺序 | 不需要 |
| E0基线权重 | 不因本次数据映射变动重训；已核验现有NASDAQ E0仍兼容 |
| 已合格新闻，仅使用新增分类成员 | 不需要重新Qwen分析；重建关系和面板即可 |
| 想恢复被旧关键词规则拒绝的行业/市场信息 | 需要用新版Qwen重新审查元数据 |
| 新版快照的路由、抽检绑定、PCA/面板 | 必须按新快照核验或重建；不能混用旧面板 |
| 文本向量 | 标题/摘要相同且模型版本一致才有复用条件，由缓存校验决定；不能只凭文件名复用 |

已准备独立v6配置，原v5和原JSON保留。当前生产采集器仍暂停。需要重审时运行：

```powershell
conda activate finance_crawler
cd D:\financial_data_project2
python offline_enrichment/run_retrace.py --config offline_enrichment/retrace_semantic_config.yaml
```

此命令按配置对1948篇冻结旧库重审，可尝试重新获取原文，不做付费搜索。它不是瞬间的字段迁移；Qwen、正文重取和审核均有耗时。不要用旧v5配置继续跑新代码到旧目录。v6写入路径查看 `retrace_semantic_config.yaml` 的output。

新批次会保存12字段JSON及必要GLOBAL同内容副本，包含标准代码、名称、语义范围、证据和实际推理版本/时间。没有原文时明确标记摘要依据，不冒充历史PIT可交易特征。

新批次全量完成且acceptance通过后，运行 `export_ready_news.py --base-retrace <v6输出目录>`，再将导出的完整快照路径填入下游 `pipeline.retrace_artifact`。旧22篇抽检的哈希不能无条件沿用：语义不变可用23_rebind_news_reviews.py严格重绑定，语义变化须重新核验；用户明确排除的3篇公司事件仍由配置保留。

最后用下游 `python main.py --step check` 和 `python main.py --new` 完成新版本准备、验收及训练。第一次采用本轮新映射应加--new，保留旧产物并建立新的准备版本，避免沿用旧状态；之后同一版本续跑仍可用python main.py。check只证明源快照/配置/行情轴通过，不证明FinBERT和最终面板已经准备好。

## 6. 数量和质量的边界

新规则允许更多有证据的候选，不会自动补出缺少的历史新闻。更多覆盖不等于收益改善；应比较固定协议E0及融合/通道消融结果。模型自评0.95不是95%准确率；合成案例通过也不是全库语义质量验收。真正提升质量还需要新批次分通道抽检和错误率统计。
