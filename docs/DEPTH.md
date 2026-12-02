# 电子发票自助入口实验业务模块和回归

- 领域为 AI/ML - 搜索与推荐。
- 电子票据产品运营由开电子发票入口曝光请求生成同层实验中可用的自助开票分流单。
- 状态路径为 入口发布版 → 人群纳入 → 流量互斥与曝光统计 → 开票入口分流。

## 功能模块

| 模块 | 工作内容 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 开票发布簿 | 开票发布簿 | `/api/invoice/entry` | `src/invoice_entry/invoice_rollouts/contracts.py` `src/invoice_entry/invoice_rollouts/index_storage.py` `src/invoice_entry/invoice_rollouts/service.py` | `tests/test_invoice_rollouts.py` |
| M2 渠道筛选 | 渠道筛选 | `/api/invoice/entry` | `src/invoice_entry/journey_facets/contracts.py` `src/invoice_entry/journey_facets/formulation.py` `src/invoice_entry/journey_facets/service.py` | `tests/test_journey_facets.py` |
| M3 开票入口检索 | 开票入口检索 | `/api/invoice/entry` | `src/invoice_entry/channel_register/contracts.py` `src/invoice_entry/channel_register/matching.py` `src/invoice_entry/channel_register/service.py` | `tests/test_channel_register.py` |
| M4 参与人群判定 | 参与人群判定 | `/api/invoice/entry` | `src/invoice_entry/billing_cohorts/contracts.py` `src/invoice_entry/billing_cohorts/conditions.py` `src/invoice_entry/billing_cohorts/service.py` | `tests/test_billing_cohorts.py` |
| M5 实验分桶及熔断 | 实验分桶及熔断 | `/api/invoice/entry` | `src/invoice_entry/exposure_breaker/contracts.py` `src/invoice_entry/exposure_breaker/observations.py` `src/invoice_entry/exposure_breaker/service.py` | `tests/test_exposure_breaker.py` |
| M6 入口选择 | 入口选择 | `/api/invoice/entry` | `src/invoice_entry/entry_selection/contracts.py` `src/invoice_entry/entry_selection/selection.py` `src/invoice_entry/entry_selection/service.py` | `tests/test_entry_selection.py` |
| M7 开票分流回执 | 开票分流回执 | `/api/invoice/entry` | `src/invoice_entry/invoice_assignment/contracts.py` `src/invoice_entry/invoice_assignment/receipt.py` `src/invoice_entry/invoice_assignment/service.py` | `tests/test_invoice_assignment.py` |
| M8 词表试查 | 检索词表改版试查与整批/部分上线判定 | `/api/trials` | `src/invoice_entry/catalog_trials/contracts.py` `src/invoice_entry/catalog_trials/service.py` | `tests/test_catalog_trials.py` |

## 边界条件与证据

| 类型 | 触发 | 影响 | 处理 | 处理位置 | 测试 |
| --- | --- | --- | --- | --- | --- |
| TRAP-54 | 发布版本与倒排错配 | 变更后历史版误用新倒排 | 按历史版本读取索引并验证回滚 | `src/invoice_entry/invoice_rollouts/index_storage.py` | `tests/test_invoice_rollouts.py::TestReleaseLedger::test_release_restores_previous_postings` |
| TRAP-45 | Unicode 展开偏移 | 用归一化字符位置切原文 | 保留原始字符区间 | `src/invoice_entry/journey_facets/formulation.py` | `tests/test_journey_facets.py::TestQueryIntake::test_offsets_point_back_to_original_input` |
| TRAP-53 | 批次内输入顺序变化 | 同一个检索被同批其他记录影响 | 按独立查询评分并确定性打破并列 | `src/invoice_entry/channel_register/matching.py` | `tests/test_channel_register.py::TestRetrieval::test_permuting_visible_records_keeps_same_order` |
| TRAP-44 | 异常行污染候选 | 无效时钟越过资格筛选 | 逐条掩码和记录原因 | `src/invoice_entry/billing_cohorts/conditions.py` | `tests/test_billing_cohorts.py::TestEligibility::test_malformed_dates_are_masked_independently` |
| TRAP-42 | 观察数据发生在请求以后 | 未来记录抬高线上值 | 观测和接收时间同时对齐 | `src/invoice_entry/exposure_breaker/observations.py` | `tests/test_exposure_breaker.py::TestOperationalSignals::test_invalid_source_clock_is_excluded` |
| TRAP-32 | 无效排序数值 | NaN 破坏顺序和 JSON | 在排序前拦截非有限值 | `src/invoice_entry/entry_selection/selection.py` | `tests/test_entry_selection.py::TestLiveSelection::test_irrelevant_numeric_outlier_does_not_propagate` |
| TRAP-19 | 异常发布中的业务前置条件 | 按正常流程继续下发项目 | 输出领域兜底或对应经核验的备用估算 | `src/invoice_entry/invoice_assignment/receipt.py` | `tests/test_invoice_assignment.py::TestIssuedResult::test_malformed_input_yields_an_auditable_fallback` |
| TRAP-55 | 词表改版伤及必达自助样例 | 原本能自助开票的用户被送去客服 | 试查必达样例并退回伤及样例的单个词 | `src/invoice_entry/catalog_trials/service.py` | `tests/test_catalog_trials.py::TestMustPassGuard::test_revision_that_sends_a_self_serve_sample_to_support_rejects` |
| TRAP-56 | 词条合用的组合伤害 | 单看每个词都无损，组合起来送去客服 | 逐词回退无法修复时整批退回 | `src/invoice_entry/catalog_trials/service.py` | `tests/test_catalog_trials.py::TestPartialRollout::test_combination_break_with_no_safe_subset_rejects_whole_batch` |
| TRAP-57 | 复验遇到晚到曝光/后续发布 | 已交付的试查结论被改写 | 结论按 trial_id 一次性冻结 | `src/invoice_entry/catalog_trials/service.py` `src/invoice_entry/invoice_rollouts/service.py` | `tests/test_catalog_trials.py::TestFrozenVerdict::test_late_exposure_cannot_change_a_returned_trial` |
| TRAP-58 | 试查熔断波及线上实验 | 试查触发的熔断停掉线上分流 | 试查熔断只存在于评估内存，不写持久化 latch | `src/invoice_entry/catalog_trials/service.py` | `tests/test_catalog_trials.py::TestBreakerIsolation::test_trial_cannot_latch_the_live_experiment` |
