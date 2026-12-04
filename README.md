> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# rx_synonym_router

医药电商处方/OTC搜索查询改写、通用名同义词典灰度生效与合规词拦截引擎（Python 3.11 纯标准库实现，无第三方依赖）。

## 核心能力

- **中英剂型混合分词与偏移保真（`pharma_tokenizer`）**：支持全角字符、合字单位（`㎎`→`mg`）、组合重音、零宽字符与 Emoji 清洗，保留每个归一化词元到原始输入字符串的精确字符区间。
- **剂量与剂型结构化解析（`dosage_extractor`）**：解析单剂量、复方浓度比（`100mg/5ml`）、包装规格（`20mg*7片`）、中文单位（`50毫克`）及缓释/肠溶/滴剂/注射液等剂型与给药途径。
- **词典版本灰度发布与回滚（`lexicon_release`）**：基于 SQLite WAL 存储词典版本，强制校验 `[effective_from, effective_to) × [bucket_start, bucket_end)` 窗口重叠，支持确定性用户分桶灰度、事务回滚与原子 JSON 清单快照。
- **顺序无关通用名归并与指纹缓存（`generic_expander`）**：通过无向并查集将商品名/通用名/英文名归并为确定性等价类；展开缓存按词典指纹隔离，发布或回滚后自动失效旧缓存。
- **优先级合规拦截与 OOD 拒识（`rx_compliance_gate`）**：按监管动作优先级仲裁麻醉药、精神药、处方药与 OTC 规则，签发合规禁售阻断单；对分布外未知编码执行温度缩放置信度校准并降级复核。
- **束搜索改写保护与查询树编译（`query_tree_builder`）**：内置重复 n-gram 抑制与展开词数上限，编译输出带版本号与权重提升的 `MUST / SHOULD / FILTER / MUST_NOT` 查询 AST 与 DSL。
- **可审计回执账本与回滚对账（`rewrite_audit_log`）**：SQLite WAL 持久化每次改写与阻断回执，记录 6 个上游模块血缘、SHA-256 链式防篡改摘要及回滚前后的决策差异报告。
- **人工复核放行凭据与审计回执（`review_release`，M8）**：OOD 降级词自动开复核单；复核结论由系统按证据与当前管制姿态裁定覆盖层（`TERM_EXACT` 原词精确层 / `ALIAS_SET` 已核实别名集层 / `GENERIC_GROUP` 钉住成员摘要的通用名组层）并输出依据链与中文裁定理由；签发可复用、带 SHA-256 凭据摘要的放行凭据，回灌后续搜索查询树。凭据绑定词典指纹与管制规则摘要，发布/回滚/实时收紧即持久化失效（墓碑不可复活），同一复核单重复提交只生成一张凭据；M8 自有 SHA-256 链式审计回执账本。

## 目录结构

```text
.
├── configs/rx_policy.json          # 分词、剂量、缓存、合规与束搜索策略配置
├── docs/
│   ├── DEPTH.md                    # 模块清单、DAG 与深度防错矩阵
│   └── SPEC.md                     # 数据表、HTTP API 与 CLI 契约规范
├── sample_data/                    # 正常/脏查询样例与 v1/v2/冲突词典载荷
├── src/rx_synonym_router/
│   ├── core/lexicon_db.py          # SQLite WAL、原子清单写入与异常定义
│   ├── pharma_tokenizer/           # M1：NFKC 偏移保真分词
│   ├── dosage_extractor/           # M2：剂量与剂型抽取
│   ├── lexicon_release/            # M3：词典版本与灰度窗口注册表
│   ├── generic_expander/           # M4：无序等价类与指纹隔离缓存
│   ├── rx_compliance_gate/         # M5：优先级合规拦截与 OOD 校准
│   ├── query_tree_builder/         # M6：束搜索改写与查询 AST 编译
│   ├── rewrite_audit_log/          # M7：哈希链审计账本与回滚对账
│   ├── review_release/             # M8：复核单、系统裁定覆盖层、可复用放行凭据与 M8 审计链
│   ├── release_credential.py       # M8 顶层兼容导出（release_credential 词表）
│   ├── cli.py                      # 命令行入口
│   └── api.py                      # 纯标准库 HTTP JSON 服务
├── tests/                          # 8 个模块独立测试 + 端到端集成测试
├── Dockerfile
├── compose.yaml
├── pyproject.toml
└── requirements.txt
```

## 快速运行

### 1. 运行全部单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. 运行 CLI 演示与降级压测

```bash
# 常规改写、灰度 v2 生效与回滚对账演示
PYTHONPATH=src python3 -m rx_synonym_router.cli demo

# 脏查询、窗口重叠拒绝、禁售拦截与 OOD 拒识验证
PYTHONPATH=src python3 -m rx_synonym_router.cli degraded

# M8 复核放行闭环：OOD 入单 → 系统裁定通用名组层 → 凭据回灌 → 变体复用 → 收紧失效 → 回滚不复活
PYTHONPATH=src python3 -m rx_synonym_router.cli review-demo

# 单条查询改写
PYTHONPATH=src python3 -m rx_synonym_router.cli rewrite --query "芬必得布洛芬缓释胶囊300mg"

# 人工复核与凭据操作（--db 为全局参数，需放在子命令前）
PYTHONPATH=src python3 -m rx_synonym_router.cli --db /tmp/rx.db review-ticket --term "清咳灵糖浆"
PYTHONPATH=src python3 -m rx_synonym_router.cli --db /tmp/rx.db review-decide --ticket-id tkt-xxx \
  --decision APPROVE_RELEASE --scope GENERIC_GROUP --confirm-generic-group \
  --canonical "愈创甘油醚" --aliases "咳舒宁,愈甘净" --risk-class OTC_A
PYTHONPATH=src python3 -m rx_synonym_router.cli --db /tmp/rx.db review-verify --term "咳舒宁"
PYTHONPATH=src python3 -m rx_synonym_router.cli --db /tmp/rx.db review-audit
```

### 3. 启动 HTTP API 服务

```bash
PYTHONPATH=src python3 -m rx_synonym_router.api --host 127.0.0.1 --port 18201
```

常用接口：

- `GET http://127.0.0.1:18201/healthz`
- `GET http://127.0.0.1:18201/routes`
- `POST http://127.0.0.1:18201/api/rewrite`
- `POST http://127.0.0.1:18201/api/lexicon/publish`
- `POST http://127.0.0.1:18201/api/lexicon/rollback`
- `GET http://127.0.0.1:18201/api/audit`
- `POST http://127.0.0.1:18201/api/review/tickets`（创建复核单）
- `GET http://127.0.0.1:18201/api/review/tickets`（复核单列表）
- `POST http://127.0.0.1:18201/api/review/tickets/{ticket_id}/decision`（提交结论，系统裁定覆盖层并签发唯一凭据；重复提交幂等回放）
- `GET http://127.0.0.1:18201/api/review/credentials` / `GET /api/review/credentials/{credential_id}`
- `POST http://127.0.0.1:18201/api/review/verify`（按当前生效规则校验词项是否被有效凭据覆盖）
- `GET http://127.0.0.1:18201/api/review/audit`（M8 链式审计回执与链完整性）
- `POST http://127.0.0.1:18201/api/review/policy-change`（规则/管制收紧通知，立即清扫失效凭据）

`POST /api/rewrite` 在命中 `DEFER_OOD_REVIEW` 时会自动登记幂等复核单，并在响应的 `review_release` 字段返回复核单与凭据校验结果；若存在有效凭据，改写结果直接以 `ALLOW_OTC / REWRITTEN_OTC` 回灌凭据覆盖的通用名与别名。

### 4. 容器构建与启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:18201/healthz
```
