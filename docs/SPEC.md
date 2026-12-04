# SPEC — rx_synonym_router 领域契约与接口规范

## 1. 业务目标与边界

`rx_synonym_router` 面向医药电商搜索前处理链路，解决三个核心工程问题：

1. **受版本约束的查询理解与改写**：把患者口语化、中英混排、含全角或特殊符号的购药输入归一化为保留原串偏移的词元，抽取剂量与剂型约束，按当前生效的通用名同义词典展开为可执行的布尔/加权查询树（AST）。
2. **灰度生效与事务回滚**：以 SQLite WAL 持久化词典版本，在二维区间（半开生效时间窗 × 半开流量桶）上强制排重，支持确定性分桶灰度发布与一键回滚，并同步更新下游缓存与合规规则。
3. **合规禁售拦截与可审计账本**：对麻醉药、一/二类精神药与处方药实施严格优先级仲裁；对分布外（OOD）未知字符串进行置信度拒识；每次改写或阻断均写入带 SHA-256 链式摘要的审计回执表。

## 2. 数据契约（SQLite WAL 表结构）

核心表均由 `src/rx_synonym_router/core/lexicon_db.py` 初始化并启用 `PRAGMA journal_mode=WAL` 与外键约束：

| 表名 | 主键 | 关键字段 | 业务语义 |
| --- | --- | --- | --- |
| `lexicon_versions` | `version_id` | `channel`, `status`, `effective_from`, `effective_to`, `bucket_start`, `bucket_end`, `fingerprint` | 词典版本主记录与二维生效窗口 |
| `lexicon_synonym_pairs` | `id` | `version_id`, `left_term`, `right_term`, `atc_code`, `otc_class` | 商品名/通用名/英文名无向同义边 |
| `lexicon_compliance_rules` | `id` | `version_id`, `rule_id`, `term`, `action`, `risk_category`, `priority`, `notice_code` | 版本绑定的合规禁售与处方校验规则 |
| `lexicon_rollback_events` | `event_id` | `channel`, `from_version_id`, `to_version_id`, `reason`, `operator`, `rolled_back_at` | 渠道词典回滚操作留痕 |
| `rewrite_audit_receipts` | `receipt_id` | `request_id`, `lexicon_version_id`, `lexicon_fingerprint`, `compliance_action`, `query_dsl`, `lineage_json`, `prev_chain_hash`, `chain_hash` | 链式防篡改改写回执与跨模块血缘 |
| `review_tickets` | `ticket_id` | `idempotency_key`(UNIQUE), `channel`, `subject_term`, `term_key`, `status`(OPEN/APPROVED/REJECTED), `decision`, `reviewer`, `decision_json`(含系统裁定 `adjudication`), `decision_digest`, `basis_json`(签发时词典版本/指纹) | 人工复核单；同一 `ticket_id` 至多一张凭据 |
| `release_credentials` | `credential_id` | `credential_code`(UNIQUE), `ticket_id`(UNIQUE), `scope_layer`(TERM_EXACT/ALIAS_SET/GENERIC_GROUP), `coverage_json`, `group_id`, `group_digest`, `lexicon_fingerprint`, `control_digest`, `status`(ACTIVE/INVALIDATED/EXPIRED/REVOKED), `credential_hash`, `use_count`, `expires_at`, `invalidation_reason_code` | 可复用放行凭据；`ticket_id` 唯一约束保证重复提交只生成一张 |
| `review_release_audit_receipts` | `audit_id` | `event_type`, `ticket_id`, `credential_id`, `payload_json`, `prev_chain_hash`, `chain_hash` | M8 独立 SHA-256 链式审计回执（建单/决策/签发/复用/拒绝/失效/清扫） |
| `review_policy_changes` | `change_id` | `channel`, `version_id`, `fingerprint`, `control_digest`, `reason_code`, `invalidated_credential_ids_json`, `changed_at` | 词典发布/回滚/管制收紧的凭据失效清扫留痕 |

此外，每次词典发布与回滚会通过临时文件 + `fsync` + `os.replace` 原子写入 JSON 清单快照至 `manifest_dir`。

### 2.1 M8 放行覆盖层裁定契约

系统裁定（`review_release.scope_adjudicator.ScopeAdjudicator`）不接受复核员指定的层作为结果，而是按证据与当前管制姿态沿 `GENERIC_GROUP → ALIAS_SET → TERM_EXACT → 不签发` 级联裁定，每次降级/拒绝都写入 `basis`（机器可读 `code` + 中文 `detail`）与 `rationale`：

- `TERM_EXACT`：仅覆盖归一化复核原词；无额外证据时的默认最稳层。
- `ALIAS_SET`：仅覆盖本复核单中复核员显式核实的表面（原词 + `confirmed_aliases`），同组未核实别名不继承。
- `GENERIC_GROUP`：仅当 ①策略允许且风险等级在 `generic_scope_allowed_risk_classes`（默认 OTC_A/OTC_B）；②存在 M4 等价类或复核员显式确认通用名身份的复核组；③对身份全集（原词+确认通用名+核实别名+组内成员）按**当前生效规则**评估的管制姿态不高于 `ALLOW_OTC`；④成员摘要 `group_digest` 被钉死。后续词典新增别名使摘要变化或规则收紧即失效。
- 任何层在签发前若命中更严管制（BLOCK/REQUIRE_RX_VERIFY/RESTRICT_CHANNEL 或 NARCOTIC/PSYCHOTROPIC/RX 隐式类），`issuable=false`，不生成凭据并写 `CREDENTIAL_ISSUANCE_BLOCKED`。
- 校验时（`ReviewReleaseService.check_release`）依次执行：终态墓碑检查 → TTL → 签发指纹与当前解析指纹一致 → 对凭据覆盖集**并含 `canonical_generic`** 的实时管制姿态守卫；任一失败即持久化 `INVALIDATED`（原因码 `POLICY_VERSION_CHANGED` / `CONTROL_TIGHTENED` / `CREDENTIAL_TTL_EXPIRED`）并 fail-closed。

## 3. HTTP JSON API 规范

服务由 `rx_synonym_router.api` 基于 Python 3.11 `http.server.ThreadingHTTPServer` 暴露，默认容器监听 `0.0.0.0:8000`（Compose 映射宿主机 `18201`）：

| 方法 | 路径 | 说明 | 关键返回状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 探活、SQLite WAL 模式、已注册版本数与审计链完整性状态 | `200` |
| `GET` | `/routes` | 返回完整路由目录 | `200` |
| `POST` | `/api/rewrite` | 执行患者购药搜索改写、合规仲裁与审计落库 | `200` / `400` / `404` |
| `POST` | `/api/lexicon/publish` | 发布词典版本并校验生效区间与流量桶重叠 | `201` / `400` / `409` |
| `POST` | `/api/lexicon/rollback` | 回滚指定渠道词典、失效旧缓存并输出影响对账报告 | `200` / `400` / `404` |
| `GET` | `/api/audit` | 按 `version_id` / `action` / `limit` 检索改写回执与缓存统计 | `200` / `400` |
| `POST` | `/api/review/tickets` | 为无法确认的购药词创建人工复核单（支持 `ticket_id` / `idempotency_key` 去重） | `201` / `400` |
| `GET` | `/api/review/tickets` | 按 `status` / `channel` / `limit` 检索复核单 | `200` / `400` |
| `POST` | `/api/review/tickets/{ticket_id}/decision` | 提交复核结论；系统裁定覆盖层、写依据链并签发唯一凭据；重复提交幂等回放 | `200` / `400` / `404` |
| `GET` | `/api/review/credentials` | 按 `channel` / `status` 列放行凭据 | `200` |
| `GET` | `/api/review/credentials/{credential_id}` | 读取单张凭据（含 `credential_hash` 与覆盖项） | `200` / `404` |
| `POST` | `/api/review/verify` | 以当前生效词典/规则校验 `term` 是否被有效凭据覆盖 | `200` / `400` |
| `GET` | `/api/review/audit` | 检索 M8 链式审计回执并验证链完整性 | `200` / `400` |
| `POST` | `/api/review/policy-change` | 通知规则/管制变化，清扫渠道下全部 ACTIVE 凭据并留痕 | `200` / `400` |

### 3.1 `POST /api/rewrite` 请求与响应摘要

请求体：

```json
{
  "query": "芬必得布洛芬缓释胶囊300mg",
  "user_id": "u-10012",
  "channel": "app_search",
  "evaluated_at": "2026-12-01T10:00:00Z"
}
```

响应体包含：`request_id`、`receipt`（含 6 阶段 `lineage` 与 `chain_hash`）、`lexicon`、`dosage`、`expansion`、`compliance`（含 `block_notice` 或 `calibration`）、`query_tree`（含 `must`/`should`/`filter`/`must_not` 与 `dsl`）及 `highlights`（原串偏移切片）。

### 3.2 错误码映射

- `LEXICON_WINDOW_OVERLAP` → HTTP `409 Conflict`
- `LEXICON_VERSION_NOT_FOUND` / `REVIEW_TICKET_NOT_FOUND` / `REVIEW_CREDENTIAL_NOT_FOUND` → HTTP `404 Not Found`
- `QUERY_VALIDATION_ERROR` / `MISSING_FIELD` / `INVALID_JSON` / `REVIEW_DECISION_INVALID` / `INVALID_PARAM` → HTTP `400 Bad Request`
- 其余 `RouterError` → HTTP `422 Unprocessable Entity`

### 3.3 M8 复核决策请求与响应摘要

`POST /api/review/tickets/{ticket_id}/decision` 请求体：

```json
{
  "decision": "APPROVE_RELEASE",
  "reviewer": "pharmacist-7",
  "requested_scope": "GENERIC_GROUP",
  "confirm_generic_group": true,
  "confirmed_canonical": "愈创甘油醚",
  "confirmed_aliases": ["咳舒宁", "愈甘净"],
  "risk_class": "OTC_A",
  "note": "身份与 OTC 分类经药师核实",
  "at": "2026-12-02T10:00:00Z"
}
```

响应体包含 `ticket`（含 `status=APPROVED` 与持久化的 `decision_payload.adjudication`）、`adjudication`（`requested_layer` / `granted_layer` / `issuable` / `coverage` / `basis[{code,detail}]` / `rationale` / `control_posture`）、`credential`（`credential_id`、`credential_code`、`scope_layer`、`coverage`、`group_digest`、`lexicon_fingerprint`、`control_digest`、`credential_hash`、`status=ACTIVE`）、`idempotent_replay` 与 `audit_receipts`。对已决复核单重复提交（含冲突结论）均返回原结论与原凭据，`idempotent_replay=true`。

`POST /api/rewrite` 的响应新增顶层 `review_release`：未放行时为 `{released:false, native_action, review_tickets[], checks[]}`；放行时为 `{released:true, applications[{credential_id, credential_code, matched_layer, canonical_generic, credential, check_receipt}], ...}`，且 `compliance.action` 为 `ALLOW_OTC`、`query_tree.status` 为 `REWRITTEN_OTC`，DSL 的 `MUST(drug.generic_name:"<裁定通用名>")` 与 `SHOULD(drug.synonym:...)}` 即复核结论进入后续搜索结果的落点。

## 4. CLI 命令规范

通过 `PYTHONPATH=src python3 -m rx_synonym_router.cli <subcommand>` 调用，所有子命令输出标准 JSON：

- `demo`：隔离临时库跑通基线 v1 + 灰度 v2 发布、6 条常规购药查询改写、灰度命中验证、回滚对账与哈希链校验。
- `degraded`：隔离临时库验证窗口重叠拒绝（TRAP-25）、全角合字与 Emoji 偏移对齐（TRAP-45）、重复词泛洪剪枝（TRAP-49）、麻醉/精神药高优拦截（TRAP-19）及未知编码 OOD 拒识（TRAP-44）。
- `review-demo`：隔离临时库跑通 M8 全闭环并逐项断言 11 条不变量（入单、组层裁定、依据链、重复提交一张凭据、原词/变体回灌、未核实别名仍拦截、收紧即失效、原生 BLOCK、回滚不复活、双链完整）；任一断言失败退出码为 1。
- `publish --file <json>`：发布词典版本至指定 SQLite DB。
- `rollback --channel <ch> --target-version <vid>`：回滚渠道并输出对账明细（含 `review_credentials_invalidated`）。
- `rewrite --query <q> [--user-id <u>] [--channel <ch>] [--at <iso>]`：单条查询实时改写。
- `audit [--version-id <vid>] [--action <act>] [--limit <n>]`：检索审计回执并验证哈希链。
- `review-ticket --term <t> [--query <q>] [--channel <ch>] [--ticket-id <id>] [--at <iso>]`：创建复核单。
- `review-decide --ticket-id <id> --decision <APPROVE_RELEASE|REJECT> [--scope <layer>] [--confirm-generic-group] [--canonical <g>] [--aliases <a,b>] [--risk-class <c>] [--reviewer <r>] [--at <iso>]`：提交复核结论并输出系统裁定与凭据。
- `review-verify --term <t> [--channel <ch>] [--at <iso>]`：校验词项的凭据覆盖与当前管制姿态。
- `review-audit [--limit <n>]`：检索 M8 链式审计回执并验证链。

> 全局 `--db <path>` 属于主解析器参数，须置于子命令之前，例如 `python -m rx_synonym_router.cli --db /tmp/rx.db review-decide ...`。

## 5. 配置项（`configs/rx_policy.json`）

- `tokenizer`：查询最大字符数、零宽字符剥离、ASCII 大小写折叠与化学编码连字符保留开关。
- `dosage`：单次剂量异常上限（`max_single_mg`）、复方浓度解析开关。
- `expander`：LRU 缓存容量、每等价类最大展开别名数。
- `compliance`：校准温度 `calibration_temperature`、OOD 置信度阈值、词典覆盖率下限与动作优先级权重表。
- `beam_rewriter`：束宽 `beam_width`、全局展开词数预算 `max_expanded_terms`、单子句长度上限 `max_clause_length`、重复 n-gram 阶数与惩罚系数。
- `review_release`（M8）：是否启用 `enabled`、默认覆盖层 `default_scope_layer`（`TERM_EXACT`）、是否允许通用名组层 `allow_generic_group_scope`、组层允许风险等级 `generic_scope_allowed_risk_classes`（默认 `["OTC_A","OTC_B"]`）、凭据 TTL 小时数 `credential_ttl_hours`（0 为不过期，规则变化仍立即失效）、是否记录复用回执 `record_usage_receipts`、OOD 时是否自动幂等开单 `auto_create_tickets_on_defer`。
