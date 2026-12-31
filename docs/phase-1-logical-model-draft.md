# Phase 1 草案逻辑模型

状态：草案。基于[概念设计](phase-1-data-model.md)，不含 SQL、字段类型、主键以外的唯一性约束或枚举值。标记 **【待确认】** 的内容必须在取得样本或业务确认后才能固化；未标记的“内部 ID”仅表示系统生成的内部身份。

## ER 图（概念关系）

```mermaid
erDiagram
    USER ||--o{ TEAM_MEMBERSHIP : has
    TEAM ||--o{ TEAM_MEMBERSHIP : has
    DATA_SOURCE ||--o{ SOURCE_ACCESS_GRANT : grants
    DATA_SOURCE ||--o{ INGESTION_RUN : runs
    INGESTION_RUN ||--o{ INGESTION_ERROR : records
    INGESTION_RUN ||--o{ RAW_SOURCE_RECORD : observes
    RAW_SOURCE_RECORD ||--o{ SOURCE_RECORD_VERSION : versions
    FIELD_MAPPING_VERSION ||--o{ TRANSFORMATION_RECORD : applies
    SOURCE_RECORD_VERSION ||--o{ TRANSFORMATION_RECORD : input

    ASSET ||--o{ ASSET_IDENTIFIER : identified_by
    ASSET ||--o| CUSTOMER_BOARD_PROFILE : may_be
    ASSET ||--o| INTERNAL_DEVICE_PROFILE : may_be
    ASSET_IDENTIFIER ||--o{ IDENTIFIER_MATCH_CANDIDATE : from
    IDENTIFIER_MATCH_CANDIDATE ||--o{ IDENTIFIER_MATCH_DECISION : resolved_by

    CUSTOMER_BOARD_PROFILE ||--o{ CUSTOMER_CAL_TASK : has
    CUSTOMER_CAL_TASK ||--o{ CUSTOMER_TASK_SOURCE_LINK : sourced_from
    INTERNAL_DEVICE_PROFILE ||--o{ INTERNAL_CAL_RECORD : has
    INTERNAL_CAL_RECORD ||--o{ DUE_INFO : has

    CERT_DOCUMENT ||--o{ CERT_PARSE_RECORD : parsed_by
    CERT_DOCUMENT ||--o{ CERT_TASK_LINK_CANDIDATE : candidate
    CUSTOMER_CAL_TASK ||--o{ CERT_TASK_LINK_CANDIDATE : candidate
    CERT_TASK_LINK_CANDIDATE ||--o{ CERT_TASK_LINK_DECISION : resolved_by

    RULE ||--o{ RULE_VERSION : versions
    RULE_VERSION ||--o{ RULE_APPROVAL_DECISION : approved_by
    RULE_VERSION ||--o{ RULE_EXECUTION : executed_as
    RULE_EXECUTION ||--o{ RULE_RESULT : produces
    AUDIT_EVENT }o--|| USER : actor
```

## 实体字段清单

### 身份与权限
| 实体 | 草案字段 | 待确认 |
| --- | --- | --- |
| user | 内部 ID、显示名、身份标识 | 身份接入方式（SSO/本地） |
| team / team_membership | 内部 ID、名称；成员关系含 user、team、角色、生效区间 | 角色集合 |
| data_source | 内部 ID、类型（网站/Excel/文件夹/API）、名称、定位说明、启用状态 | 凭据存放方式（不入业务表） |
| source_access_grant | data_source、被授权主体（用户/团队）、权限范围、授权时间 | 授权模型 |

### 采集与追溯
| 实体 | 草案字段 |
| --- | --- |
| ingestion_run | 内部 ID、data_source、执行身份、开始/结束时间、状态 |
| ingestion_error | ingestion_run、错误类型、信息、发生位置 |
| raw_source_record | 内部 ID、data_source、来源定位键、首次观察时间 |
| source_record_version | raw_source_record、ingestion_run、原始内容或受控引用、内容摘要、观察时间 |
| field_mapping_version | 内部 ID、data_source、版本号、映射定义、发布时间 |
| transformation_record | 输入 source_record_version、field_mapping_version、输出对象引用、执行时间、错误 |

**【待确认】** 来源定位键的构成；保留期限；原始内容存数据库还是文件引用。

### 资产与标识
| 实体 | 草案字段 | 待确认 |
| --- | --- | --- |
| asset | 内部 ID、创建来源 | — |
| asset_identifier | asset、标识类型（SN/设备 ID/…）、标识值、所属系统/命名空间、来源 source_record_version | SN/设备 ID 的唯一范围、是否可复用或变更 |
| identifier_match_candidate | SN 侧标识、设备 ID 侧标识、证据（Borrow List 版本）、置信说明 | 一对多/多对一是否存在 |
| identifier_match_decision | candidate、决定、决定人、时间、备注 | 无法匹配时的处理流程 |
| customer_board_profile | asset、客户相关属性 | 板卡属性字段（客户、型号等） |
| internal_device_profile | asset、设备属性 | 设备属性字段（Excel 列） |

### 校准任务与记录
| 实体 | 草案字段 | 待确认 |
| --- | --- | --- |
| customer_cal_task | 内部 ID、customer_board_profile、交付日期、查询年度 | 交付日期字段含义；任务状态集合 |
| customer_task_source_link | customer_cal_task、data_source、来源任务编号、source_record_version | 编号字段名、格式、命名空间范围（是否按客户/站点）、跨来源同一任务的判定 |
| internal_cal_record | 内部 ID、internal_device_profile、校准日期 | Excel 是否有任务编号 |
| due_info | internal_cal_record、到期日期、来源 | 到期日期的计算含义 |

### 证书
| 实体 | 草案字段 | 待确认 |
| --- | --- | --- |
| cert_document | 内部 ID、文件定位、内容摘要、版本、来源 ingestion_run | 文件夹结构、版本/更正处理 |
| cert_parse_record | cert_document、提取 SN、提取日期、日期来源（文件名/内容）、提取位置、解析器版本、错误 | 通用文件名日期与 Infineon Wuxi 证书内容日期两种解析规则 |
| cert_task_link_candidate | cert_document、customer_cal_task、匹配依据、规则/解析版本 | 任务与证书数量关系（1:N / N:1） |
| cert_task_link_decision | candidate、决定（确认/拒绝/撤销）、决定人、时间 | 撤销与更正业务规则；状态集合（证据不足/待确认/已确认完成） |

### 规则与审计
| 实体 | 草案字段 | 待确认 |
| --- | --- | --- |
| rule | 内部 ID、范围（个人/团队）、所有者、适用对象类型 | — |
| rule_version | rule、版本号、受控条件定义（JSONB，受 Schema 校验）、状态、发布时间 | 提醒窗口、边界日期、时区、逾期处理；状态流转 |
| rule_approval_decision | rule_version、决定、决定人、时间 | 审批流程 |
| rule_execution | rule_version、执行身份、输入 source_record_version 集合、执行时间 | — |
| rule_result | rule_execution、对象引用、结果、解释 | 结果结构 |
| audit_event | 操作者（用户/服务）、操作类型、对象、对象版本、时间 | 审计保留期限 |

## 不变式（来自已确认依据，不依赖样本）
- 任务身份 = 内部 ID；来源任务编号只作为 (data_source, 编号) 的来源关联，不等同于 SN 或年份。
- 重复采集只新增 source_record_version，不新建校准任务。
- 候选（匹配/关联）与决定分表保存，候选不等于确认。
- 个人规则结果与团队规则结果分开保存，不修改原始业务记录。
- 所有追溯链路读取均受 source_access_grant 约束。

## 样本发现（客户 APEX Backlog，2026-11-30 采集）

来源：APEX p=123 页 12（NI Global Backlog Report），经 `scripts/probe_apex.py --csv` 登录后导出；样本在仓库外 `C:\Coding\08 2027 Project\samples\customer-apex\`。导出 260 行、50 列，列名含 SR#、SO#、Latest Job Number、Latest Job Name、SN、Part Number、Service Status、DTG、Customer Request Date、Dock Date、Receipt Date、Org 等。

| 观察 | 对设计的含义 |
| --- | --- |
| SN 在导出内无重复（260/260 唯一） | 单次导出内 SN 唯一，不代表跨年份或历史唯一，不能据此建 SN 唯一约束。 |
| SO# 非空时 198/198 唯一，空 62 行 | **候选**来源任务编号，但可能为空；是否等于“每次校准任务编号”待用户确认。 |
| SR# 重复 216 行（73 个值） | 一个 SR 对应多块板卡，SR# 是批次/服务请求，不能单独作为任务身份。 |
| Latest Job Number 空 141 行（未接收/未开工） | 任务号可能在流程中后期才产生；不能作为任务创建时的身份。 |
| Service Status 有 `Calibration In Progress` 与 `Calibration in Progress` 两种写法 | 来源状态需保留原值，归一化在转换层做。 |
| Customer Request Date（`02-NOV-26`）与 Dock/Receipt Date（`05-NOV-2026`）格式不同，Customer Request Date 空 131 行 | 日期解析需按列定义格式；交付日期含义待确认（Customer Request Date vs DTG/EDTG）。 |
| 页面带位置、队列、技术员筛选与保存报表（当前用 CSC CAL 最新模板） | 采集需固定位置与报表模板作为采集参数并记录到采集运行。 |

登录账号为 APEX 用户名 `wwang`（`ni\wwang` 形式无法登录）；凭据仅存放在被忽略的 `.env`。

**用户确认（2026-11-30）**：
- 来源任务唯一编号为 `SO#`。`SO#` 为空时改用 SN 定位任务；同一 SN 有多条时按日期从新到旧排序，以最新一条为当前任务。SN 回退身份与 SO# 身份需在来源关联中区分标注，后续补到 SO# 时关联到同一任务而不新建。具体“日期”取哪一列（如 Receipt Date、Dock Date）待确认。
- 交付日期对应 `DTG` 列，其值是剩余天数（如 `1.31` 即 1.31 天），不是日历日期。DTG 是相对采集时刻的天数，必须随采集时间保存，不能当作固定日期；换算出的到期日期由采集时间加 DTG 得到。
- Borrow List 的 ID↔SN 对应以 Standards List 为准，Sheet1 仅作借用事件记录。
- 证书文件名中的日期（如 `100105_20241205.pdf`）就是校准日期。
- SN 回退时排序所用日期为 `Dock Date`；`DTG` 不取整，按原值保存。

仍待确认：DTG 换算到期日期时的时区边界。

## 样本发现（Borrow List 与证书目录）

来源：`01 BorrowList&Standards list 2026.xlsx`（只读）与证书根目录。工作表：Sheet1（借用记录，14 列）、Standards List（304 行）、DeactiveOfStandardsList、Calibration Date、Overseas Calibration、Repair、2027 Budget Cal。

| 观察 | 对设计的含义 |
| --- | --- |
| Sheet1 共 1240 行，ID 131 个、SN 仅 51 个，SN 空 1025 行 | Borrow List 的 SN 大多缺失，SN↔ID 对应只覆盖少数设备；其余需其他来源或人工确认。 |
| 同一 ID 对应多个 SN 的有 36 个；一个 SN 对应多个 ID 的有 1 个 | SN/ID 关系确实非一对一，验证了候选加人工确认的设计。 |
| Sheet1 同 ID+SN 重复 1099 行（按 OSS 编号等拆行） | Borrow List 是借用事件而非资产主数据，一行不等于一个资产。 |
| Standards List：ID、SN 各 304 个唯一，其中仅 20 行 ID==SN | Standards List 可作 ID↔SN 对应的更可靠来源；需确认两表何者为准。 |
| 证书目录 2365 个以 ID 命名的子文件夹，文件名形如 `100105_20241205.pdf`（ID_日期） | 文件夹名即设备 ID，文件名日期可能为校准日期（待确认）；同 ID 多次校准以多个文件保存历史。 |
| 313 个 Borrow/Standards 的 ID 能匹配到证书文件夹 | 匹配率需另查，不匹配的 ID 进入待确认。 |

## 样本发现（内部设备 APEX 与 SN 查询）

来源：`NI_CALIBRATED_INSTRUMENTS` 页面 CSV 导出（样本在仓库外 `samples\internal-apex\`）。

| 观察 | 对设计的含义 |
| --- | --- |
| 9342 行、29 列，覆盖 5 个站点（CN-SHA 仅 757 行） | 这是全球设备库，采集时必须按 Location Name 过滤上海，并把过滤条件记录到采集运行。 |
| Instrument ID 9290 个唯一/9342 行，103 行重复 | 内部设备 ID 在全局导出内不唯一；资产标识需带站点命名空间，不能建全局唯一约束。 |
| Instrument Serial Num 空 139 行 | 内部设备并非都有 SN。 |
| 含 Calibration Date、Calib Interval、Calibration Due（如 `26-NOV-2025`/`12`/`26-NOV-2026`），无任务编号 | 内部设备校准有日期与到期信息，导出无任务编号；每次校准的历史需另查（本导出只是最新一次）。 |
| Status 有 Active、Out for Service、For Preventative Maintenance、Loaner、Deactivated | 状态保留来源原值。 |
| 导出含 `RKTEST` 等测试数据 | 转换层需有排除或标记测试记录的规则。 |

`sine.ni.com` 的 SN 查询受 Cloudflare 人机验证保护。已确认页面为 Instrument Certificate Generator，仅有 `serial_number` 一个输入项；手动通过验证后，每次提交仍会触发新验证，且站点目前无法稳定进入。**决定（2026-11-30）：该来源暂缓，后续再加入**；客户证书判断先不依赖此来源，保持“证据不足/待确认”。不绕过验证；`scripts/sine_session.py` 保留为由用户手动验证后接手的半自动入口，尚未验证可用。

## 需要的样本清单（回答“什么样本”）
均需脱敏，只要结构和少量代表行即可：
1. **客户网站**：一次校准任务的页面/导出字段（含任务编号、SN、交付日期、状态）；若有多个客户/站点，各一例。
2. **内部设备 Excel**：列名 + 3–5 行脱敏数据（设备 ID、校准日期、到期日期、是否有任务编号）。
3. **Borrow List**：列名 + 脱敏的 SN↔设备 ID 示例，含一对多/无法匹配的例子（如有）。
4. **证书**：文件夹目录结构、10 个左右脱敏文件名，及 1–2 份脱敏证书（看日期/SN/任务编号位置），含扫描件示例。
5. **边界案例**：同一 SN 同一年两次任务及其证书。
6. **业务规则**：提醒提前天数、到期当天算不算、时区、逾期怎么处理；规则审批人是谁。

样本可放在仓库外（如本地目录），告诉我路径即可；不要提交含真实客户信息的文件。

## 首版 SQL 迁移

- `db/migrations/0001_phase1_foundation.sql`：只强制已确认约束（SO#/SN 回退键、DTG 不取整、证书文件名日期=校准日期、标识符带站点命名空间且不强制唯一）；其余标 `TODO(confirm)`。
- 目前仅通过 pglast 语法校验，尚未在 PostgreSQL 上执行（本机无 psql）。

## 整体流程确认（2026-11-30）

- 目标流程：自动采集 → 入库 → 规则计算到期 → 提醒/看板（已确认）。
- 输出形式：网页看板和 Excel/邮件日报都要（已确认）。
- 规则区分个人与团队（已确认）。
