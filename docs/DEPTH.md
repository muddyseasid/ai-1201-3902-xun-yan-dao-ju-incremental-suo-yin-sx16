# 巡演道具增量索引的模块与故障回归

- 领域：AI/ML - 搜索与推荐
- 巡演道具库管理员根据跨剧场移库与撤回的巡演道具卡生成保留冻结单的在库道具检索代际。

## 功能模块

| 模块 | 操作 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 prop_generations | 增量登记、发布、回滚并记录当前激活代际 | `POST /releases` | `src/propreturn/prop_generations/contracts.py`  `src/propreturn/prop_generations/service.py` | `tests/test_prop_generations.py` |
| M2 stock_postings | 按变更键更新倒排项，打分使用可见集合内 BM25 统计量 | `POST /find-prop` | `src/propreturn/stock_postings/contracts.py` `src/propreturn/stock_postings/postings.py` `src/propreturn/stock_postings/service.py` | `tests/test_stock_postings.py` |
| M3 transfer_clock | 按半衰期折算观测信号，近期开场作小幅时效加成 | `POST /find-prop` | `src/propreturn/transfer_clock/contracts.py` `src/propreturn/transfer_clock/freshness.py` `src/propreturn/transfer_clock/service.py` | `tests/test_transfer_clock.py` |
| M4 recall_notices | 撤回通知有期限和修订上限，历史版本受到实时隔离单约束 | `POST /find-prop` | `src/propreturn/recall_notices/contracts.py` `src/propreturn/recall_notices/recall_rules.py` `src/propreturn/recall_notices/service.py` | `tests/test_recall_notices.py` |
| M5 shelf_order | 按分数和修订号稳定排序，翻页游标绑定代际与请求身份 | `POST /find-prop` | `src/propreturn/shelf_order/contracts.py` `src/propreturn/shelf_order/cursor.py` `src/propreturn/shelf_order/service.py` | `tests/test_shelf_order.py` |
| M6 circulation_log | 记录决定与后续结果，按窗口查阅去重后的观测 | `GET /activity` | `src/propreturn/circulation_log/contracts.py`  `src/propreturn/circulation_log/service.py` | `tests/test_circulation_log.py` |
| M7 transfer_verification | 按完整的扫描链核验转运、到站和复检 | `POST /find-prop` | `src/propreturn/transfer_verification/contracts.py` `src/propreturn/transfer_verification/transfer_verification_rules.py` | `tests/test_transfer_verification.py` |
| M8 business_facts | 回退后仍有效的撤回令、停办令与放行签核台账，按当前修订重判并产出逐件拦截事实 | `POST /recalls` `/discontinuations` `/sign-offs`、`POST /find-prop` | `src/propreturn/business_facts/contracts.py` `src/propreturn/recall_notices/service.py` `src/propreturn/prop_generations/service.py` | `tests/test_rollback_facts.py` |

## 边界回归

| 编号 | 故障 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 闭区间会重复纳入已经到期的记录 | `src/propreturn/recall_notices/service.py` | `tests/test_recall_notices.py::TestVisibility::test_explicit_end_is_exclusive` |
| TRAP-26 | 陈旧激活代际覆盖新变动 | `src/propreturn/prop_generations/service.py` | `tests/test_prop_generations.py::TestCatalog::test_adjacent_versions_compare_epoch` |
| TRAP-41 | 进程重启不能丢失已发布代际 | `src/propreturn/prop_generations/service.py` | `tests/test_prop_generations.py::TestCatalog::test_commit_and_restart` |
| TRAP-42 | 未来的运营数据不能影响当前请求 | `src/propreturn/transfer_clock/service.py` | `tests/test_transfer_clock.py::TestSignal::test_future_clock_does_not_enter_decay` |
| TRAP-43 | 空查询无候选也有确定结果 | `src/propreturn/stock_postings/service.py` | `tests/test_stock_postings.py::TestRetrieval::test_empty_request_distinct_from_dirty_row` |
| TRAP-53 | 加入其他候选不改变已存在候选的信号 | `src/propreturn/transfer_clock/service.py` | `tests/test_transfer_clock.py::TestSignal::test_candidate_invariance_in_mixed_batch` `tests/test_stock_postings.py::TestRetrieval::test_delta_matches_full_snapshot` |
| TRAP-54 | 修改字典后下游不复用上一份索引 | `src/propreturn/stock_postings/service.py` | `tests/test_stock_postings.py::TestRetrieval::test_upstream_dictionary_replacement` |
| RB-1 | 回退把内容带回旧版却抹掉回退后登记的撤回、停办与签核 | `src/propreturn/prop_generations/service.py` `src/propreturn/business_facts/contracts.py` | `tests/test_rollback_facts.py::TestRollbackRejudgment::test_facts_registered_before_rollback_survive_the_rollback` |
| RB-2 | 撤回令只按精确修订放行，漏掉“覆盖修订及更早版本” | `src/propreturn/recall_notices/recall_rules.py` | `tests/test_rollback_facts.py::TestRollbackRejudgment::test_recall_covers_named_revision_and_earlier_but_not_newer` |
| RB-3 | 旧修订签核被用来放行回退后的当前修订 | `src/propreturn/recall_notices/recall_rules.py` | `tests/test_rollback_facts.py::TestRollbackRejudgment::test_signoff_must_match_the_current_revision` |
| RB-4 | 清单看不出每件道具被哪条事实拦住 | `src/propreturn/recall_notices/service.py` | `tests/test_rollback_facts.py::TestRollbackRejudgment::test_each_item_is_blocked_by_the_specific_current_fact` |

发布安装同一个版本的索引、信号、限制与排序策略。服务以一次读取获得内容和实时限制，每张回执记录使用的版本与激活代际。回滚只切换内容代际指针；撤回令、停办令、放行签核与实时冻结属于跨代际的当前业务事实，每次检索都按激活行的当前修订重新裁决，并在 `find-prop` 的 `blocked` 台账中逐件给出命中事实。
