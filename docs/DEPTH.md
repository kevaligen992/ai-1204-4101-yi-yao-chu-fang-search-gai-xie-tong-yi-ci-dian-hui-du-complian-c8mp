# DEPTH — rx_synonym_router 工程深度与模块隔离登记

- 项目：`rx_synonym_router`（医药电商处方/OTC搜索查询改写、通用名同义词典灰度生效与合规词拦截引擎）
- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 HTTP JSON API + SQLite WAL 持久化）
- 主业务对象：患者购药搜索请求与药品同义词典版本
- 主业务结果：受版本约束的改写查询树与合规禁售阻断单

## 功能模块

| 模块 | 子系统名称 | 职责说明 | 核心源码 | 独立测试 |
| --- | --- | --- | --- | --- |
| M1 | `pharma_tokenizer` | 中英剂型混合查询的 Unicode NFKC 归一化、原串字符偏移映射与药名词素切分 | `src/rx_synonym_router/pharma_tokenizer/contracts.py` `src/rx_synonym_router/pharma_tokenizer/offset_normalizer.py` `src/rx_synonym_router/pharma_tokenizer/service.py` | `tests/test_pharma_tokenizer.py` |
| M2 | `dosage_extractor` | 剂量强度/复方浓度/包装规格解析、单位换算、剂型分类与给药途径推导 | `src/rx_synonym_router/dosage_extractor/contracts.py` `src/rx_synonym_router/dosage_extractor/strength_parser.py` `src/rx_synonym_router/dosage_extractor/service.py` | `tests/test_dosage_extractor.py` |
| M3 | `lexicon_release` | SQLite WAL 词典版本库、生效时间窗×流量桶重叠校验、确定性灰度路由与事务回滚 | `src/rx_synonym_router/lexicon_release/contracts.py` `src/rx_synonym_router/lexicon_release/window_registry.py` `src/rx_synonym_router/lexicon_release/service.py` | `tests/test_lexicon_release.py` |
| M4 | `generic_expander` | 商品名→通用名无序等价类归并（并查集）与词典指纹隔离缓存自动失效 | `src/rx_synonym_router/generic_expander/contracts.py` `src/rx_synonym_router/generic_expander/canonical_union.py` `src/rx_synonym_router/generic_expander/service.py` | `tests/test_generic_expander.py` |
| M5 | `rx_compliance_gate` | 按监管优先级仲裁的管制/处方禁售拦截与温度缩放校准 OOD 未知词拒识 | `src/rx_synonym_router/rx_compliance_gate/contracts.py` `src/rx_synonym_router/rx_compliance_gate/embargo_evaluator.py` `src/rx_synonym_router/rx_compliance_gate/service.py` | `tests/test_rx_compliance_gate.py` |
| M6 | `query_tree_builder` | 带长度上限与 n-gram 重复抑制的束搜索改写器及布尔/加权查询 AST 编译 | `src/rx_synonym_router/query_tree_builder/contracts.py` `src/rx_synonym_router/query_tree_builder/beam_rewriter.py` `src/rx_synonym_router/query_tree_builder/service.py` | `tests/test_query_tree_builder.py` |
| M7 | `rewrite_audit_log` | SQLite WAL 哈希链改写回执账本、跨模块版本血缘追踪与回滚影响对账 | `src/rx_synonym_router/rewrite_audit_log/contracts.py` `src/rx_synonym_router/rewrite_audit_log/lineage_ledger.py` `src/rx_synonym_router/rewrite_audit_log/service.py` | `tests/test_rewrite_audit_log.py` |
| M8 | `review_release` | 人工复核单闭环、系统裁定放行覆盖层（原词/已核实别名集/钉住通用名组）与依据链、可复用 SHA-256 放行凭据、管制收紧实时守卫与发布/回滚墓碑失效、M8 链式审计回执与幂等签发 | `src/rx_synonym_router/review_release/contracts.py` `src/rx_synonym_router/review_release/scope_adjudicator.py` `src/rx_synonym_router/review_release/control_guard.py` `src/rx_synonym_router/review_release/credential_ledger.py` `src/rx_synonym_router/review_release/service.py` | `tests/test_review_release.py` |

## 模块依赖有向无环图（DAG）

```text
M1 (pharma_tokenizer) ──► M2 (dosage_extractor) ──┐
                                                  ├──► M5 (rx_compliance_gate) ──► M8 (review_release) ──► M6 (query_tree_builder) ──┐
M3 (lexicon_release)  ──► M4 (generic_expander) ──┤            ▲                    │  (OOD 复核闭环/凭据回灌)                    ├──► M7 (rewrite_audit_log)
      │                                           └────────────┤                    └──────────────────────────────────────────────┘
      │                          发布/回滚传播失效 ◄──────────┘
      └──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────┘
```

- 跨模块调用仅经由公开 `contracts.py` / `service.py` 门面衔接，严禁跨包访问私有算法文件。
- 词典发布或回滚状态通过 SQLite WAL 持久化，真实传播至 `generic_expander`（缓存失效）、`rx_compliance_gate`（合规规则切换）、`rewrite_audit_log`（版本血缘与回滚对账）与 `review_release`（凭据墓碑失效与 M8 审计）。
- M8 仅在 M5 裁定 `DEFER_OOD_REVIEW` 时介入；M5 的 BLOCK/Rx 结论不经过凭据，凭据实时守卫还会用当前规则对覆盖集（含确认通用名）做 fail-closed 姿态仲裁。

## 深度登记表（TRAP 矩阵）

| 编号 | 风险类别 | 业务场景与防错机制 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-19 | 规则优先级仲裁 | 患者混合搜索 OTC 药名与麻醉/精神管制词（如「美林 退烧药 芬太尼透皮贴剂」或别名「海乐神」），若按出现顺序命中会被 OTC 放行遮蔽；引擎汇总全部原始词与通用名展开规则后按 `动作等级 > 规则优先级 > 匹配特异度 > rule_id` 严格仲裁并签发禁售阻断单 | `src/rx_synonym_router/rx_compliance_gate/embargo_evaluator.py:148` | `tests/test_rx_compliance_gate.py::TestRxComplianceGate::test_contraband_overrides_earlier_otc_term_trap19` `tests/test_rx_compliance_gate.py::TestRxComplianceGate::test_synonym_alias_triggers_canonical_embargo_trap19` |
| TRAP-22 | 等价类归并顺序无关 | 商品名/通用名/英文名同义边以任意排列或双向翻转导入时，并查集代表元与类别风险等级必须完全确定；通过无向图度数、合规优先词集、中文通用名倾向与字典序固定选主，风险级别按管制严重度取上界 | `src/rx_synonym_router/generic_expander/canonical_union.py:103` | `tests/test_generic_expander.py::TestGenericExpander::test_order_and_direction_independent_equivalence_classes_trap22` `tests/test_generic_expander.py::TestGenericExpander::test_mixed_otc_severity_resolution_order_independent_trap22` |
| TRAP-25 | 生效区间重叠校验 | 同一渠道发布新词典或灰度版本时，按半开时间窗 `[effective_from, effective_to)` 与半开流量桶 `[bucket_start, bucket_end)` 做二维交集校验；允许首尾相接或互斥分桶，存在真实重叠时事务回滚并抛出 `LexiconOverlapError` | `src/rx_synonym_router/lexicon_release/window_registry.py:189` | `tests/test_lexicon_release.py::TestLexiconRelease::test_overlapping_time_and_bucket_rejected_trap25` `tests/test_lexicon_release.py::TestLexiconRelease::test_adjacent_time_boundaries_and_disjoint_canary_buckets_allowed_trap25` |
| TRAP-44 | 置信度校准与 OOD 拒识 | 面对未知化学编号（如 `xq9z-8841-alpha-flux-000 !!!`）或高噪声乱码时，结合词典覆盖率、符号噪声占比与未知编码罚分经温度缩放计算校准置信度，低于阈值返回 `DEFER_OOD_REVIEW` 并禁止幻觉同义词展开 | `src/rx_synonym_router/rx_compliance_gate/embargo_evaluator.py:171` | `tests/test_rx_compliance_gate.py::TestRxComplianceGate::test_ood_unknown_chemical_code_rejected_with_calibrated_confidence_trap44` `tests/test_rx_compliance_gate.py::TestRxComplianceGate::test_in_distribution_otc_high_calibrated_confidence_trap44` |
| TRAP-45 | Unicode NFKC 偏移保真 | 含全角数字、合字单位（`㎎`→`mg` 1 变 2）、组合重音（`e\u0301`→`e` 2 变 1）、零宽字符与 Emoji 的脏查询在 NFKC 归一化后仍需精确回指原串索引；逐簇维护 `CharOffsetSpan` 映射表以保证高亮切片无偏移漂移 | `src/rx_synonym_router/pharma_tokenizer/offset_normalizer.py:61` | `tests/test_pharma_tokenizer.py::TestPharmaTokenizer::test_nfkc_ligature_and_fullwidth_offset_alignment_trap45` `tests/test_pharma_tokenizer.py::TestPharmaTokenizer::test_combining_diacritic_folding_offset_alignment_trap45` |
| TRAP-49 | 束搜索长度与重复抑制 | 面对恶意或重复同义词堆叠查询（如连续重复「布洛芬 芬必得 美林 缓释」），展开前先按等价类去重，并在束搜索中执行 unigram/n-gram 重复拦截、单支路长度上限与全局展开词数预算截断，防止查询树退化膨胀 | `src/rx_synonym_router/query_tree_builder/beam_rewriter.py:100` | `tests/test_query_tree_builder.py::TestQueryTreeBuilder::test_repeat_flood_pruned_without_duplicate_clauses_trap49` `tests/test_query_tree_builder.py::TestQueryTreeBuilder::test_hard_length_and_term_budget_caps_enforced_trap49` |
| TRAP-54 | 版本指纹缓存失效 | 通用名展开缓存以 `(channel, lexicon_fingerprint, terms)` 强隔离；当灰度发布新版本或渠道回滚产生新指纹时，自动驱逐旧指纹缓存项并记录失效次数，杜绝回滚后继续返回已下线别名 | `src/rx_synonym_router/generic_expander/canonical_union.py:193` | `tests/test_generic_expander.py::TestGenericExpander::test_fingerprint_cache_hit_and_invalidation_on_version_switch_trap54` `tests/test_generic_expander.py::TestGenericExpander::test_rollback_invalidates_canary_alias_cache_trap54` |
| TRAP-61 | 复核放行覆盖层越权 | 人工复核结论不得被原样放大为整组放行：系统按证据级联裁定 `TERM_EXACT → ALIAS_SET → GENERIC_GROUP`；组层仅在通用名身份显式 attest、风险等级属 OTC 允许集、当前规则姿态不高于 OTC 且成员摘要钉死时授予，依据码与中文理由随凭据与审计持久化；同组未核实/新增别名因不在钉住集合或摘要漂移而拒绝沿用；管制/处方身份在任何层都不签发 | `src/rx_synonym_router/review_release/scope_adjudicator.py:120` | `tests/test_review_release.py::TestScopeAdjudicationAndCredentialCoverage::test_generic_group_attested_cluster_is_pinned_with_basis_and_reusable_by_variants` `tests/test_review_release.py::TestScopeAdjudicationAndCredentialCoverage::test_group_request_without_identity_evidence_downgrades_to_exact` `tests/test_review_release.py::TestScopeAdjudicationAndCredentialCoverage::test_controlled_identity_is_never_issued_even_at_exact_layer` |
| TRAP-62 | 凭据失效、回滚复活与重复签发 | 凭据绑定词典指纹与管制规则摘要；发布/回滚/实时收紧经清扫或守卫把凭据持久化为 `INVALIDATED` 墓碑（存储层禁止终态回 ACTIVE），回滚到旧版本不会复活失效结论；`release_credentials.ticket_id` UNIQUE 加服务端已决回放保证同一复核单重复提交只生成一张凭据与一次签发事件；M8 独立 SHA-256 链可验篡改 | `src/rx_synonym_router/review_release/service.py:330` `src/rx_synonym_router/review_release/credential_ledger.py:236` | `tests/test_review_release.py::TestIdempotencyAndLifecycle::test_duplicate_submission_of_same_ticket_mints_exactly_one_credential` `tests/test_review_release.py::TestIdempotencyAndLifecycle::test_policy_change_sweep_invalidates_and_rollback_never_revives` `tests/test_review_release.py::TestOrchestratorIntegrationAndHardInvariants::test_full_loop_release_reuse_tightening_and_rollback_no_resurrect` |
