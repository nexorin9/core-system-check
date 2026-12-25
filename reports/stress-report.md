# 压力集鲁棒性批跑报告（tests/stress/，不参与门槛）

> 合成压力集只断言**鲁棒性**（不崩 / 逐行报错定位 / 结论不静默漂移），
> **不断言业务正确性**；判定 truth 以人工标注的金标准夹具为准。
> 本报告与 `reports/gold-matrix.*` 物理分开：压力集用例号前缀
> `STRESS-` 不得出现在金标准对拍报告里。

- 种子：35；用例数：230；鲁棒性通过：230；未通过：0
- 崩溃用例：0

| 形态 | 用例数 | 通过 | 崩溃 | 拒判行合计 | 判定行合计 |
|---|---|---|---|---|---|
| `calendar-gaps` | 20 | 20 | 0 | 0 | 72 |
| `conflicts` | 30 | 30 | 0 | 11 | 108 |
| `dirty-rows` | 80 | 80 | 0 | 80 | 80 |
| `empty-edge` | 12 | 12 | 0 | 0 | 23 |
| `extreme-time` | 24 | 24 | 0 | 0 | 153 |
| `extreme-values` | 20 | 20 | 0 | 0 | 8095 |
| `large-batch` | 3 | 3 | 0 | 0 | 8006 |
| `long-fields` | 16 | 16 | 0 | 0 | 42 |
| `malformed-types` | 25 | 25 | 0 | 0 | 50 |

## 逐例明细（前 40 例）

| case_id | 形态 | 判定行 | 拒判行 | 结论集合 | 通过 |
|---|---|---|---|---|---|
| STRESS-BATCH-0001 | large-batch | 2170 | 0 | 待人工,达标 | 是 |
| STRESS-BATCH-0002 | large-batch | 2666 | 0 | 待人工,达标 | 是 |
| STRESS-BATCH-0003 | large-batch | 3170 | 0 | 待人工,达标 | 是 |
| STRESS-CAL-0001 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0002 | calendar-gaps | 4 | 0 | 待人工 | 是 |
| STRESS-CAL-0003 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0004 | calendar-gaps | 4 | 0 | 待人工 | 是 |
| STRESS-CAL-0005 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0006 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0007 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0008 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0009 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0010 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0011 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0012 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0013 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0014 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0015 | calendar-gaps | 3 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0016 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CAL-0017 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0018 | calendar-gaps | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CAL-0019 | calendar-gaps | 4 | 0 | 待人工 | 是 |
| STRESS-CAL-0020 | calendar-gaps | 3 | 0 | 待人工 | 是 |
| STRESS-CONF-0001 | conflicts | 3 | 1 | 不达标,待人工 | 是 |
| STRESS-CONF-0002 | conflicts | 5 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0003 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0004 | conflicts | 2 | 1 | 待人工 | 是 |
| STRESS-CONF-0005 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0006 | conflicts | 2 | 1 | 不达标,待人工 | 是 |
| STRESS-CONF-0007 | conflicts | 3 | 1 | 不达标,待人工 | 是 |
| STRESS-CONF-0008 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0009 | conflicts | 3 | 1 | 不达标,待人工 | 是 |
| STRESS-CONF-0010 | conflicts | 5 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0011 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0012 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0013 | conflicts | 5 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0014 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0015 | conflicts | 4 | 0 | 不达标,待人工 | 是 |
| STRESS-CONF-0016 | conflicts | 2 | 1 | 不达标,待人工 | 是 |
| STRESS-CONF-0017 | conflicts | 2 | 1 | 待人工 | 是 |
