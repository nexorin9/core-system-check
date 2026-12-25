# 金标准夹具（tests/gold/）

> **这里的每一条，都是判定的「标准答案」**。对拍时用比对 precision / recall / 拒判率；
> 门槛不达标，判定内核不得进入批量运行。

## 为什么单独立一个目录

判定内核有几十条规则，规则越多越容易「自证循环」：拿规则生成器造一批数据，
再拿同一套规则去判，规则当然全过 —— 那不是验证，是自己给自己判卷。

所以这里有三条硬规矩：

1. **夹具由人工标注**：`annotation_source` 恒为 `manual_review`，每例都带标注人角色、标注时间
   与判读理由（`annotator_note`）。合成数据只允许出现在 `tests/stress/`（压力与鲁棒性）
   与 `tests/scale/`（规模底座），两者**不参与**通过判定，也不得写进本目录。
2. **依据能回指原文**：每条用例的 `expected_basis` 给出文号（国卫医发〔2018〕8号）、条款号与
   原文摘录；加载时逐条比对产品自带的依据正文（`src/core_system_check/clauses/basis/core_systems_18.txt`），
   摘录不在该条款正文里就直接报错 —— 依据不是装饰字段。
3. **缺字段必须申报**：故意缺失的字段写进 `intentional_gaps`。不申报的空字段一律加载失败，
   免得「缺列」和「漏填」混为一谈。

## 目录结构

```
tests/gold/
├── README.md          # 本文件：标注口径说明
└── cases/             # 按标注会话分文件，每个文件一批同主题用例
    ├── S1_ward01_round_frequency.json
    ├── S2_ward02_round_frequency.json
    ├── S3_202604_two_wards_calendar.json
    ├── S4_consultation_rescue.json
    ├── S5_preop_critical_value.json
    ├── S6_semantic_binding_exemption.json
    ├── S7_entity_merge_boundary.json
    └── S8_element_gap_batch.json
```

会话文件顶层结构：

```json
{
  "session_id": "S1",
  "annotation_note": "本批次的标注背景（谁标的、标的哪一批、注意点）",
  "cases": [ { "case_id": "GOLD-S1-001", "...": "..." } ]
}
```

## 单条用例的字段

| 字段 | 必填 | 说明 |
|------|------|------|
| `case_id` | 是 | `GOLD-<会话>-<序号>`，全局唯一 |
| `clause_code` | 是 | 对应条款码（CS-R01…CS-R14） |
| `is_negative` | 是 | 负样本为 `true` |
| `negative_kind` | 负样本必填 | `应判不出` / `应拒绝` / `应判错` |
| `expected_verdict` | 是 | `达标` / `不达标` / `待人工` / `本期豁免` |
| `naive_verdict` | 「应判错」必填 | 朴素规则会给出的结论，必须与期望结论不同 |
| `expected_basis` | 是 | `basis_doc` / `basis_no` / `basis_clause` / `quote` |
| `expected_evidence` | 是 | `must_include_record_ids` / `must_include_text` / `expect_roster_evidence` |
| `input` | 是 | `ward_code` / `period` / `records` / `duty_slots` / `operations` |
| `annotation_source` | 是 | 恒为 `manual_review` |
| `annotator_role` | 是 | 临床科室质控员 / 科主任 / 医务科质控岗 / 质控科院级质控数据岗 |
| `annotated_at` | 是 | `YYYY-MM-DD` |
| `annotator_note` | 是 | 人工判读理由（为什么是这条结论） |
| `intentional_gaps` | 否 | 故意缺失的字段名清单 |

## 负样本的三类打标

| 打标 | 含义 | 期望结论 |
|------|------|----------|
| **应判不出** | 输入不足以判定（口径未登记、精度不足、语义待判、条款本期不适用） | `待人工` 或 `本期豁免` |
| **应拒绝** | 该记录 / 该声明不成立，不得作为证据（申请单误当记录、跨科室代管、同键冲突） | `待人工`（拒判） |
| **应判错** | 朴素规则会给相反结论（按星期推断工作日、只查「有没有记录」、只看「有没有签字」） | 确定结论（`达标` / `不达标`） |

三类都要有样本 —— 只靠某一类凑不出可证伪的金标准。

## 输入切片的补充字段

`input.records` 的每条记录除基础字段外，可携带算子需要的结构化补充字段：

| 补充字段 | 用于 | 语义 |
|----------|------|------|
| `is_urgent` / `requested_at` / `arrived_at` / `completed_at` | 会诊时限 | 请求发出 / 到位 / 完成时刻 |
| `rescue_started_at` / `rescue_ended_at` / `charted_at` | 抢救记录 | 抢救起止与记入病历时刻 |
| `host_staff_id` / `signed_by` | 抢救审签 | 主持人与签字人 |
| `participants` / `participant_titles` | 疑难病例讨论 | 参加人及其职称 |
| `has_conclusion` / `in_chart` | 术前讨论 | 是否有结论段、是否已入病历 |
| `handled_by` / `handled_at` / `handle_note` | 危急值处置 | 人员 / 时间 / 内容三要素 |

补充字段缺失一律写进 `intentional_gaps`（如 `requested_at`、`rescue_ended_at`、`staff_level`），
加载时若有空值未申报即报错。

## 新增用例的规矩

1. 先在 `cases/` 下按会话建文件，写清 `annotation_note`（谁标的、标的哪一批）；
2. 依据必须从产品自带的依据正文里取条款号与原文，**不许凭印象写阈值**；
3. 负样本必须写清 `negative_kind`，「应判错」必须同时写 `naive_verdict`；
4. `annotator_note` 要写「为什么」，不是写「是查房记录」；
5. 改完跑 `python -m pytest tests/test_gold_fixtures.py -q`。
