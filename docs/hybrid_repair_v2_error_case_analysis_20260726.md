# Hybrid + Repair v2 100x4 错误 Case 分析

## 1. 分析范围

本文分析最新 `100x4` 正式评测中的非 exact 任务：

```text
HDRBench-Exp-Results/extraction_sdk/
glm_flash_latest_hybrid_repair_v2_100x4_20260726/summary.json
```

被测系统 commit 为 `86831c2`。分析只在评测完成后读取 question、generated SQL、
gold SQL 和评分结果，不修改 benchmark，也不向模型暴露 gold。

## 2. 错误总体分布

400 个任务中有 173 个 exact，227 个非 exact。

| Level | Row count mismatch | Partial match | Result empty | 错误合计 |
| --- | ---: | ---: | ---: | ---: |
| l0 | 11 | 7 | 7 | 25 |
| l1 | 12 | 9 | 7 | 28 |
| l2 | 36 | 27 | 13 | 76 |
| l3 | 32 | 15 | 51 | 98 |
| 总计 | 91 | 58 | 78 | 227 |

主要观察：

- 149/227 个错误产生了非空结果，最大问题是“可执行但语义错误”，不是 SQL 语法。
- 78 个任务最终为空；49 个没有保留可接受 generated SQL，30 个 Repair 达到 4 turns
  上限。
- 100 个唯一 case 中，99 个至少在一个 level 出错；这主要由 l3 只有 2 个 exact
  导致，并不表示 l0/l1 的 99 个 case 都有问题。
- 19 个 case 四个 level 全错，说明存在稳定、跨数据形态复现的语义弱点。
- l0 的 25 个错误与 l1 的 28 个错误有 24 个重合，说明大多数 clean-schema 错误
  不是文件格式或数据暴露异常。

## 3. 错误类型一：集合语义被简化

### 3.1 “同时满足 A 和 B”被写成 `IN (A, B)`

Case：`spider__dorm_1__05702`

问题：

```text
Find the name of dorms which have both TV Lounge and Study Room as amenities.
```

Gold 使用两个结果集的 `INTERSECT`。生成 SQL 使用：

```sql
WHERE dorm_amenity.amenity_name IN ('TV Lounge', 'Study Room')
```

`IN` 表示“至少具有其中一个”，不是“两个都具有”，因此返回了额外宿舍。

相同模式还出现在：

- `spider__browser_web__01839`：同时兼容 `CACHEbox` 和 `Fasterfox`。
- `spider__customers_campaigns_ecommerce__04630`：同时出现 `Order` 和
  `No Response` 两种 mailshot outcome。

`customers_campaigns_ecommerce__04630` 虽然使用了 `EXISTS` 表达交集，但主查询没有
去重，同一客户被重复返回，最终仍是 row-count mismatch。

### 3.2 “不兼容/没有/不属于”反连接失败

Case：`spider__browser_web__01840`

问题要求返回与 Opera 不兼容的 accelerator。Gold 使用 `EXCEPT`。系统经过 Direct 和
Repair 后仍没有可接受结果。

相同的反连接/否定集合问题还包括：

- `spider__customer_deliveries__02848`：不住在 California 的客户。
- 部分“没有关联记录”的账户、客户和联系方式问题。

这类问题需要 anti-join、`NOT EXISTS` 或集合差，而不是简单 `!=`。

## 4. 错误类型二：极值、排序和并列处理错误

### 4.1 `ORDER BY ... LIMIT 1` 被改成等于全局最小值

Case：`spider__customer_complaints__05794`

问题要求：

```text
Find the last name of the staff member who processed the complaint
of the cheapest product.
```

Gold：

```sql
ORDER BY products.product_price
LIMIT 1
```

生成 SQL：

```sql
WHERE products.product_price = (
  SELECT MIN(product_price) FROM products
)
```

数据中有多个最低价产品，生成 SQL 返回三个 staff，而 gold 只取排序后的一个，因此是
row-count mismatch。

相同问题出现在 `spider__bike_1__00163`：问题问从 dock count 最大车站出发的“哪一个
trip”，生成 SQL 返回该车站的所有 trip，而 gold 使用 `ORDER BY ... DESC LIMIT 1`。

### 4.2 多层极值顺序错误

Case：`spider__e_government__06324`

问题包含两个步骤：

1. 找 UK VAT number 最大的 organization。
2. 找该 organization 最早联系的 individual。

Gold 先按最大 VAT 过滤，再按 contact date 升序取一个。生成 SQL 直接：

```sql
ORDER BY organizations.uk_vat_number ASC
LIMIT 1
```

它既选择了最小 VAT，又没有在目标 organization 内按联系日期排序。

## 5. 错误类型三：关系路径和额外条件错误

### 5.1 选择了名字相似但错误的 key

Case：`spider__baseball_1__03631`

Gold join：

```sql
salary.team_id = team.team_id_br
```

生成 join：

```sql
salary.team_id = team.team_id
```

生成结果是 `NaN`。模型选择了更直观的同名 key，却没有使用数据值 overlap 或真实外键
证据确认关系。

Baseball 的平均工资、最高 postseason score 和 2010 总工资三个问题在四个 level
都没有 exact，是稳定的关系路径问题。

### 5.2 编造问题中不存在的过滤条件

Case：l1 `spider__aircraft__04822`

问题只要求所有 winning aircraft 的 location 和 name。生成 SQL 额外加入：

```sql
WHERE MATCH.Winning_Pilot = '1'
```

结果只剩一行，造成 row-count mismatch。该条件既不来自问题，也不是输出契约所需。

### 5.3 Join 到不相关实体

Case：l0 `spider__browser_web__01835`

正确关系应为：

```text
accelerator_compatible_browser.browser_id = browser.id
accelerator_compatible_browser.accelerator_id = web_client_accelerator.id
```

生成 SQL 却使用：

```sql
browser.name = web_client_accelerator.name
```

随后又把 `CACHEbox` 和 `Internet Explorer` 绑定到相反实体，最终为空。

## 6. 错误类型四：l2 脏列语义绑定

### 6.1 选中同表中的相邻语义列

Case：l2 `spider__aircraft__04822`

问题要求 aircraft name，生成 SQL 返回：

```sql
aircraft.Description AS Aircraft
```

结果得到 `Light utility helicopter` 等描述，而不是 `Robinson R-22` 等 aircraft name。
SQL 可执行、列别名也正确，因此当前输出契约和风险 gate 都没有拦截。

### 6.2 用 `OR` 拼接多个猜测 join key

Case：l2 `spider__apartment_rentals__01238`

生成 join：

```sql
Apartment_Facilities.k0 = Apartments.k1
OR Apartment_Facilities.k0 = Apartments.k2
```

这是对两个候选物理列无法判定时的宽松合并，会制造重复或错误关联。最终返回
`Boardband`、`Gym` 等 facility，但行数与 gold 不同。

### 6.3 实体值被错误规范化

Case：l2 `spider__customer_deliveries__02850`

问题和数据值使用 `California`，生成 SQL使用：

```sql
WHERE addresses.col_295 = 'CA'
```

系统在没有值命中证据时把州名自行缩写，最终为空。Repair 调用了工具，但 4 turns 内
没有形成可接受修复。

## 7. 错误类型五：l3 干扰文件和错误 provider

l3 每个任务可见 5–8 个 datasource，平均 6.4 个；l0/l1/l2 平均只有 2.3 个。

### 7.1 从干扰表构造“看起来合理”的结果

Case：l3 `spider__culture_company__06997`

正确路径需要：

```text
movie -> culture_company -> book_club
WHERE incorporated_in = 'China'
```

生成 SQL 却把干扰表 `dump_92c5` 与 `book_club` 按相同书名连接：

```sql
FROM dump_92c5
JOIN book_club
  ON dump_92c5.Book_Title = book_club.Book_Title
```

SQL 能执行且返回电影/书名样式的字符串，但缺少 company、China filter 和正确关系
路径，最终 row-count mismatch。当前风险等级仍为 low。

### 7.2 Repair candidate 恢复执行但选错数据源

Case：l3 `spider__aircraft__04821`

Direct 失败后，确定性 candidate 使用：

```sql
FROM tmp_w12j
JOIN export_pvl0
  ON export_pvl0.extra_304 = tmp_w12j.Winning_Pilot
```

它返回了 `New York City / Mil Mi-26`，满足输出列并且非空，因此被 Repair 接受；但
正确数据应来自 aircraft 与 MATCH 的 winning-aircraft 关系。该任务体现了
“执行恢复不等于语义恢复”。

### 7.3 Crowded schema 下无法形成候选

Case：l3 `spider__department_store__04715`

问题只要求 customer 10 的 address，但 full-view 下 Repair 被分类为
`column_provider_mismatch`，达到 4 turns 后仍无可接受 SQL：

```text
Reached maximum number of turns (4)
```

该任务消耗约 19.6k token 和 44.7 秒，最终仍为 `result_empty`。

## 8. Repair 错误形态

125 个任务触发 Repair，其中 47 个恢复为可接受结果，但只有 14 个 exact。

### 8.1 最终为空的 78 个任务

- 49 个没有可接受 generated SQL。
- 29 个保留了曾执行过但为空/无效的 SQL。
- 30 个达到 4 turns 上限。
- 78 个最终 `repair_selected_source=none`。

### 8.2 被接受但仍错误的 33 个任务

| 最终错误 | 数量 |
| --- | ---: |
| Repair 后 row-count mismatch | 21 |
| Repair 后 partial match | 12 |

按来源：

- 确定性 candidate：34 个被接受，只有 5 个 exact，29 个非 exact。
- Claude free repair：7 个被接受，3 个 exact，4 个非 exact。
- 安全机械修复：6 个被接受，6 个 exact。

机械修复最可靠。Candidate 的本地 preflight 只能证明安全、可执行、输出列完整和非空，
不能证明业务语义正确。

### 8.3 高成本失败

token 最高的错误几乎全部来自 l3 `column_provider_mismatch` 或 `empty_result`，单任务约
20k–27k token。典型 case：

- `customers_campaigns_ecommerce__04626`
- `driving_school__06657`
- `department_store__04729`
- `baseball_1__03631`
- `e_government__06324`

这些任务最终仍为空，说明无候选情况下的自由 Repair 是当前主要时延浪费。

## 9. 当前语义风险规则漏检

149 个非空错误中：

- 116 个由 Direct 直接接受。
- 33 个由 Repair 恢复后接受。

116 个 Direct 非 exact 中的风险分布：

| Risk | 数量 |
| --- | ---: |
| low | 91 |
| medium | 14 |
| high | 11 |

即 78.4% 的 Direct 非 exact 被判为 low risk。典型漏检包括：

- 问题要求 `both`，SQL 使用 `IN`。
- 问题要求 top-1，SQL 返回所有并列记录。
- SQL 添加问题中不存在的 predicate。
- l2 返回相邻描述列但 alias 正确。
- l3 从干扰文件构造非空错误结果。

因此 high-risk gate 继续默认关闭是正确的；当前规则不能可靠决定哪些非空结果应触发
Repair。

## 10. 四个 Level 全错的稳定难题

19 个 case 在 l0/l1/l2/l3 都没有 exact，主要分为：

- Baseball：错误 team key、聚合和年份/postseason 过滤。
- Browser：集合交集、反连接和关系路径。
- Bike/customer complaints：极值与 top-1 并列语义。
- Culture company：三表路径和 China filter。
- Customer deliveries：否定条件。
- Campaign/customer account：集合交集、重复行和关联存在性。
- Debate：person、side、debate date/venue 的多表路径。
- Dorm：两个 amenity 必须同时存在。
- E-government：嵌套极值后再取最早联系记录。

这些 case 比单纯的 l3 错源更值得优先优化，因为在干净 schema 下也能稳定复现。

## 11. 修复优先级建议

### P0：Direct SQL 语义约束

1. 对 `both`、`each of`、`A and B` 增加集合基数检查，禁止直接用单表 `IN` 表达交集。
2. 对 singular top/first/lowest/highest 问题检查是否需要 `ORDER BY ... LIMIT 1`，避免
   自动改成返回所有并列值。
3. 检查生成 SQL 是否添加了问题和计划中都不存在的 predicate。
4. 对一对多 join 后的输出检查重复来源，必要时要求 `DISTINCT` 或正确分组。

### P0：关系和 provider evidence

1. Join key 不能只按列名相似度选择，必须加入 dtype、value overlap、uniqueness 和
   fan-out 证据。
2. l2 多候选 key 不应通过 `OR` join 合并猜测。
3. literal 改写必须先查值命中，不能无证据把 `California` 改成 `CA`。

### P1：Repair 收敛

1. `empty_result` 和 `type_mismatch` 本次 exact 贡献为 0，应收紧自由 Repair 预算。
2. Candidate 被接受前增加与 question intent 对齐的风险检查，而不只检查非空。
3. l3 先做 datasource shortlist，再做 join evidence；继续增加通用 turns 收益很低。
4. 对达到 turn 上限的任务保留最后候选、拒绝原因和 evidence 摘要，便于下一轮针对性
   开发工具。

## 12. 结论

当前错误不是单一问题：

- l0/l1：稳定的 SQL 语义、集合逻辑、极值和关系路径错误。
- l2：脏列语义和 join key 绑定错误。
- l3：干扰 datasource 选择错误叠加脏列、多跳 join。
- Repair：能显著恢复执行，但缺少足够强的语义验收条件。
- 风险 gate：目前漏检大量非空错误，不能默认开启。

下一轮最有价值的方向不是增加 Agent turns，而是把集合语义、top-1、predicate
provenance、join evidence 和 datasource shortlist 做成 Direct/Repair 都能使用的
确定性检查与工具。
