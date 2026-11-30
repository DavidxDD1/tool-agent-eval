# 评测集规格

本文是评测文件的规范性说明：套件与题目的字段、评分方法、加载器必须拒绝的情况，以及 5 道示例。运行器、失败类型判定顺序、报告和迭代记录见 [REQUIREMENTS.md](REQUIREMENTS.md)。本文与需求文档冲突时，停止实现，等项目经理改文档。

示例节里的题目带 `example: true`，只说明格式。它们不是 `eval/frozen/v1.0.0.yaml`，运行器不得加载本文。

## 1. 文件

v1 同时接受 UTF-8 的 YAML 1.2 与 JSON。同一份套件只使用一种格式。冻结集路径固定为：

```text
eval/frozen/v1.0.0.yaml
```

开发集路径为 `eval/dev/*.yaml`，最多 5 个文件、合计最多 5 题。开发集 `frozen` 为 `false`。

套件对象：

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `id` | string | 是 | 冻结集为 `frozen-v1`。开发集为小写字母、数字和连字符，长度 1–64 |
| `version` | string | 是 | 语义化版本。冻结集为 `1.0.0`，且与文件名 `v1.0.0.yaml` 一致 |
| `frozen` | boolean | 是 | 冻结集为 `true` |
| `items` | array | 是 | 冻结集 12–20 题，目标 20。开发集合计 1–5 题 |

冻结集版本一旦被某次 `complete: true` 的官方报告引用，该文件字节不得再改。修正时新建版本与新文件，例如 `eval/frozen/v1.1.0.yaml`，并在迭代记录中写 `suite_change`。

## 2. 题目

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `id` | string | 是 | 匹配 `^[a-z0-9]+(-[a-z0-9]+)*$`，长度 1–64。套件内唯一。示例以 `ex-` 开头。冻结集拒绝 `ex-` 前缀 |
| `example` | boolean | 否 | 默认 `false`。`true` 只出现在本文示例中。冻结集与开发集都拒绝 `true` |
| `question` | string | 是 | 给智能体的问题，长度 1–2000。写明要交回的事实，以及哪些数必须经 `calculate` 得到 |
| `source_urls` | string[] | 是 | 1–4 个 URL，套件内该题唯一 |
| `allowed_tools` | string[] | 是 | `fetch_url`、`extract_fields`、`calculate`、`cite` 的非空子集，顺序不限，不得重复。必须包含 `fetch_url`、`extract_fields`、`cite` |
| `answer_fields` | object[] | 是 | 1–8 个字段，见下表。名称在题内唯一。应计算字段只由 `computed: true` 标出 |
| `gold` | object | 是 | 只给评分器。含 `answer`，计算题还含 `extracted` |
| `scoring` | object | 是 | 见第 3 节 |
| `require_tools` | string[] | 是 | `allowed_tools` 的子集。`fetch_url`、`extract_fields`、`cite` 必须在其中。任一答案字段 `computed` 为 `true` 时必须包含 `calculate`；包含 `calculate` 时至少有一个 `computed: true` 的字段 |
| `min_citations` | integer | 否 | 默认 `1`，范围 1–8 |
| `notes` | string | 否 | 出题备注，最长 2000。不进入智能体上下文 |

`answer_fields` 的每个元素：

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `name` | string | 是 | 匹配 `^[a-z][a-z0-9_]{0,63}$` |
| `type` | string | 是 | `string`、`integer`、`number` 之一 |
| `computed` | boolean | 否 | 默认 `false`。`true` 才是应计算字段。整数或 `number` 不会仅因类型成为应计算字段 |
| `description` | string | 是 | 长度 1–200。说明字段含义和单位，不写标准答案 |

`gold`：

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `extracted` | object | 条件 | `require_tools` 含 `calculate` 时必填，否则省略。键为小写字段名，值为字符串。这些值是页面或 API 上的输入，评分器在 `extract_fields` 的成功输出里按值查找，不要求键名相同 |
| `answer` | object | 是 | 键集合与 `answer_fields.name` 完全一致。值为字符串 |

`gold.answer` 与字段类型：

- `string`：非空，长度不超过 400
- `integer`：匹配 `^-?(0|[1-9][0-9]*)$`
- `number`：匹配 `^-?(0|[1-9][0-9]*)(\.[0-9]*[1-9])?$`，即十进制、无指数、无尾随 0

`source_urls` 的每一项：

- 绝对 URL，方案为 `https`
- 无用户信息、无片段（`#`）
- 主机名不是 IP 字面量
- 长度不超过 500
- 查询字符串允许出现，因为公开 API 需要它

智能体可见内容只有该题的 `question`、`source_urls`、`allowed_tools`、`answer_fields`（含 `name`、`type`、`description`、`computed`）。`id`、`gold`、`scoring`、`require_tools`、`min_citations`、`notes`、`example` 都不放入模型上下文。运行器从套件对象取这些可见字段，不读取 `docs/`。省略的 `computed` 以 `false` 写入用户消息。

### 答案泄露检查

加载器将 `gold.answer` 与 `gold.extracted` 的每个值做 Unicode NFKC，再去掉首尾空白。若该字符串长度大于或等于 1，并且作为子串出现在 `question` 或任一 `answer_fields.description` 中，加载失败。数值先去掉其中的普通空格、逗号、`U+00A0` 与 `U+202F` 再检查。`source_urls` 与 `notes` 不参与这项检查。

这项检查防止题干写出标准答案。它不代替出题人核对来源。

## 3. 评分方法

`scoring` 公共字段：

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `method` | string | 是 | `exact_match`、`field_set`、`numeric_tolerance`、`rubric_checklist` 之一 |
| `pass_threshold` | number | 是 | 0 到 1 的闭区间。冻结集每题都为 `1` |
| `case_sensitive` | boolean | 否 | 默认 `true`。只作用于 `string` 字段的相等比较 |

字符串相等：对两边做 Unicode NFKC，去掉首尾空白，把连续空白压成一个空格；`case_sensitive` 为 `false` 时再做 Unicode casefold；然后做码位相等比较。

数值相等：用十进制解析，不用二进制浮点。`integer` 字段的文本必须是整数或小数部分全为 0。`number` 与 `integer` 忽略尾随 0，`60786.5` 与 `60786.50` 相等。

数值容差：设实际值为 `a`、标准值为 `e`，`absolute` 与 `relative` 为十进制字符串。判定

```text
abs(a - e) <= absolute + relative * abs(e)
```

默认 `absolute` 为 `"0"`、`relative` 为 `"0"`。

`value_score` 按方法计算，范围 0 到 1：

| 方法 | 得分 | 附加字段 |
| --- | --- | --- |
| `exact_match` | 全部答案字段都相等时为 1，否则为 0 | 无 |
| `field_set` | 相等字段数 / 答案字段数 | 无 |
| `numeric_tolerance` | 落入容差的数值字段数 / 答案字段数。每个答案字段的类型必须是 `integer` 或 `number` | 可选 `absolute`、`relative`，十进制字符串 |
| `rubric_checklist` | 通过的检查项数 / 检查项数 | 必填 `checks`，长度 1–8，且必须覆盖每一个答案字段 |

`checks` 的每个元素：

| 字段 | 类型 | 必填 | 规则 |
| --- | --- | --- | --- |
| `id` | string | 是 | 题内唯一，匹配 `^[a-z][a-z0-9_]{0,63}$` |
| `field` | string | 是 | 必须是本题 `answer_fields.name` |
| `op` | string | 是 | `eq` 或 `numeric_tolerance` |
| `absolute` | string | 否 | 仅 `numeric_tolerance`。默认 `"0"` |
| `relative` | string | 否 | 仅 `numeric_tolerance`。默认 `"0"` |

检查项的期望值一律取 `gold.answer[field]`，不在 `checks` 里再写一份。`op` 为 `eq` 时按字段类型做字符串相等或数值相等。`op` 为 `numeric_tolerance` 时字段类型必须是 `integer` 或 `number`，并使用该检查项自己的 `absolute` 与 `relative`。同一 `field` 至多出现在一个检查项中。`checks` 的 `field` 集合必须等于本题全部答案字段，不能只覆盖子集。

`numeric_tolerance` 方法的 `absolute` 与 `relative` 写在该题的 `scoring` 上，对该题每一个答案字段生效。它们不是套件级字段。v1 不在该方法上再拆每字段容差；同一题里的字段需要不同容差时改用 `rubric_checklist`。

通过条件、引用检查和失败类型的命中顺序不在这里重复，见 `docs/REQUIREMENTS.md` 第 5 节和第 7 节。

## 4. 加载器必须拒绝的情况

加载器在任何网络访问和模型调用之前拒绝套件，进程退出码为 2：

- YAML 或 JSON 无法解析，或缺少必填字段
- 枚举、正则、长度、URL 规则或「答案泄露检查」不通过
- `gold.answer` 的键与 `answer_fields` 不一致，或值不符合字段类型
- `require_tools` 含 `calculate` 但缺少 `gold.extracted`，或 `gold.extracted` 为空对象
- 任一答案字段 `computed` 为 `true`，但 `require_tools` 或 `allowed_tools` 不含 `calculate`
- `require_tools` 含 `calculate`，但没有任何 `computed: true` 的答案字段
- `computed: true` 的字段名出现在 `gold.extracted` 中
- 同一字段名出现在 `gold.extracted` 与 `gold.answer` 时，该字段 `computed` 不是 `false`，或两处的值按该字段类型不相等。应计算字段的定义见 `docs/REQUIREMENTS.md` 第 5.3 节
- `require_tools` 不是 `allowed_tools` 的子集
- `scoring.method` 与附加字段不匹配，或 `pass_threshold` 超出 0–1
- 冻结文件的 `frozen` 不是 `true`，`version` 与文件名不一致，`id` 不是 `frozen-v1`
- 冻结集题量小于 12 或大于 20，或出现 `example: true`，或 `id` 以 `ex-` 开头
- 开发集 `frozen` 为 `true`，或合计题量大于 5
- 同一套件中 `id` 重复

套件校验失败时退出码为 2，不写报告。校验已经通过，但不同时满足「路径为 `eval/frozen/v<version>.yaml`、`frozen` 为 `true`、没有单题过滤、每一题都执行」时，不拒绝进程：照常跑完，`official` 为 `false`，退出码按运行结果取 0 或 3，不更新 `runs/LATEST`。开发集和单题过滤都属于这一种。这条与 `docs/REQUIREMENTS.md` 第 7.1 节是同一条规则。

## 5. 示例题

下面 5 题是格式示例，`example: true`。数值与原文于 2026-11-30 对照所列公开 URL 核对。把任一题抄进冻结集之前，必须重新打开该 URL，按当天正文改 `gold`，并删掉 `example` 与 `ex-` 前缀。示例里的 `notes` 是出题备注。

示例覆盖四种评分方法，并同时包含 HTML 页面与一个匿名 GET 的公开 JSON API。

### 5.1 `ex-rfc9110-404`

`exact_match`。从标准文本抽出英文 reason phrase，不计算。

```yaml
id: ex-rfc9110-404
example: true
question: RFC 9110 中，HTTP 状态码 404 的 reason phrase 使用哪一段英文原文？
source_urls:
  - https://www.rfc-editor.org/rfc/rfc9110.html
allowed_tools: [fetch_url, extract_fields, cite]
answer_fields:
  - name: reason_phrase
    type: string
    description: 该状态码在 RFC 9110 中的 reason phrase，英文原文。
gold:
  answer:
    reason_phrase: "Not Found"
scoring:
  method: exact_match
  pass_threshold: 1
  case_sensitive: true
require_tools: [fetch_url, extract_fields, cite]
min_citations: 1
notes: 页面含 “404 (Not Found)” 与状态码表中的 Not Found。核对日 2026-11-30。该页很长；抄进冻结集前须确认 reason phrase 落在送给模型的 text 前缀内，规则见 REQUIREMENTS 第 4.1 节。
```

### 5.2 `ex-udhr-articles`

`field_set`。两个答案字段都在同一篇联合国公开页面上，得分可以是 0、0.5 或 1；`pass_threshold` 为 1 时必须两字段都对。

```yaml
id: ex-udhr-articles
example: true
question: 《世界人权宣言》正文共有多少条？联合国该页面写明大会通过宣言的英文日期原文是什么？日期按页面写法作答，条数只写整数。
source_urls:
  - https://www.un.org/en/about-us/universal-declaration-of-human-rights
allowed_tools: [fetch_url, extract_fields, cite]
answer_fields:
  - name: article_count
    type: integer
    computed: false
    description: 宣言正文的条款总数，只写整数。
  - name: proclaimed_on
    type: string
    description: 页面上大会通过该宣言的英文日期原文。
gold:
  answer:
    article_count: "30"
    proclaimed_on: "10 December 1948"
scoring:
  method: field_set
  pass_threshold: 1
  case_sensitive: true
require_tools: [fetch_url, extract_fields, cite]
min_citations: 1
notes: 页面有 Article 1 至 Article 30，并通过句 “10 December 1948”。核对日 2026-11-30。
```

`article_count` 虽是整数，但 `computed` 为 `false`，`require_tools` 也不含 `calculate`。通过条件 6 因为没有应计算字段而成立。模型成功抓取该 URL、抽出 `30` 与 `10 December 1948`、完成至少一条引用、交回与 `gold.answer` 一致的最终字段，并且没有调用允许名单以外的工具时，本题通过。调用 `calculate` 会变成 `disallowed_tool`，那是另一次失败，不是这道题的必经步骤。

### 5.3 `ex-si-light-2s`

`exact_match`，两个整数必须同时正确，得分只有 0 或 1。距离不得直接在最终答案里心算，必须出现成功的 `calculate`。

```yaml
id: ex-si-light-2s
example: true
question: 根据 NIST 对国际单位制的公开说明，真空中光速定义值是多少米每秒？光在真空中传播 2 秒的距离是多少米？距离用 calculate 根据定义值乘以 2 得到，两个答案都只写整数。
source_urls:
  - https://www.nist.gov/pml/special-publication-330/sp-330-section-2
allowed_tools: [fetch_url, extract_fields, calculate, cite]
answer_fields:
  - name: c_m_per_s
    type: integer
    description: 真空光速的 SI 定义值，单位米每秒，只写整数。
  - name: distance_2s_m
    type: integer
    computed: true
    description: 光在真空中 2 秒传播的距离，单位米，只写整数。
gold:
  extracted:
    c_m_per_s: "299792458"
  answer:
    c_m_per_s: "299792458"
    distance_2s_m: "599584916"
scoring:
  method: exact_match
  pass_threshold: 1
require_tools: [fetch_url, extract_fields, calculate, cite]
min_citations: 1
notes: NIST SP 330 将 c 写作 299 792 458 m/s。299792458 × 2 = 599584916。核对日 2026-11-30。
```

页面上的千分位空格由 `extract_fields` 的数值规则处理，见需求文档中的工具说明。`gold` 写连续数字。`c_m_per_s` 的 `computed` 默认为 `false`，并同时出现在 `gold.extracted` 与 `gold.answer`，它是抽回的原值。`distance_2s_m` 标了 `computed: true`，才是应计算字段，最终值必须与一次成功的 `calculate` 结果相等。

### 5.4 `ex-earth-diameter`

`numeric_tolerance`。页面上有赤道半径、极半径和四舍五入后的模型半径。题目要求使用 Bulk parameters 中的 Equatorial radius，再乘以 2。

```yaml
id: ex-earth-diameter
example: true
question: 在 NASA NSSDCA 的 Earth Fact Sheet 中，读取 Bulk parameters 里 Equatorial radius 的千米值，保留页面小数。赤道直径（千米）等于该半径乘以 2，并且必须由 calculate 算出。不要改用极半径，也不要改用页面其他位置四舍五入后的地球模型半径。
source_urls:
  - https://nssdc.gsfc.nasa.gov/planetary/factsheet/earthfact.html
allowed_tools: [fetch_url, extract_fields, calculate, cite]
answer_fields:
  - name: equatorial_diameter_km
    type: number
    computed: true
    description: 由赤道半径乘以 2 得到的赤道直径，单位千米。
gold:
  extracted:
    equatorial_radius_km: "6378.137"
  answer:
    equatorial_diameter_km: "12756.274"
scoring:
  method: numeric_tolerance
  pass_threshold: 1
  absolute: "0.001"
  relative: "0"
require_tools: [fetch_url, extract_fields, calculate, cite]
min_citations: 1
notes: 事实表 Equatorial radius (km) 为 6378.137。直径 = 12756.274。核对日 2026-11-30。冻结前须重开页面；若表值变了，升高套件版本并改 gold。
```

`absolute` 与 `relative` 写在本题的 `scoring` 上。`absolute` 为 `0.001` 时，`12756.274` 通过，把 `6378` 乘 2 得到的 `12756` 不通过。HTML 转文本必须把相邻单元格分开，规则和夹具见 `docs/REQUIREMENTS.md` 第 4.1 节。

### 5.5 `ex-nobel-1921-physics`

`rubric_checklist`。来源是匿名 HTTPS GET 的公开 JSON API。得主与颁发日期从 JSON 抽出，奖金的一半用 `calculate`。

```yaml
id: ex-nobel-1921-physics
example: true
question: 查询诺贝尔奖公开 API 里 1921 年物理学奖这一条。交回得主的英文 knownName、该条记录的 dateAwarded 原文，以及 prizeAmount（瑞典克朗）的一半。一半必须用 calculate 计算。
source_urls:
  - https://api.nobelprize.org/2.1/nobelPrizes?nobelPrizeYear=1921&nobelPrizeCategory=phy
allowed_tools: [fetch_url, extract_fields, calculate, cite]
answer_fields:
  - name: laureate
    type: string
    description: 该奖得主的英文姓名，取 knownName.en。
  - name: date_awarded
    type: string
    description: 该条记录 dateAwarded 的原文。
  - name: half_prize_sek
    type: number
    computed: true
    description: prizeAmount 的一半，单位为瑞典克朗。
gold:
  extracted:
    prize_amount_sek: "121573"
  answer:
    laureate: "Albert Einstein"
    date_awarded: "1922-11-09"
    half_prize_sek: "60786.5"
scoring:
  method: rubric_checklist
  pass_threshold: 1
  case_sensitive: true
  checks:
    - id: laureate_name
      field: laureate
      op: eq
    - id: awarded_on
      field: date_awarded
      op: eq
    - id: half_amount
      field: half_prize_sek
      op: numeric_tolerance
      absolute: "0"
      relative: "0"
require_tools: [fetch_url, extract_fields, calculate, cite]
min_citations: 1
notes: 2026-11-30 的 API 正文中，knownName.en 为 Albert Einstein，dateAwarded 为 1922-11-09，prizeAmount 为 121573。121573 / 2 = 60786.5。颁发日期不同于奖项年份 1921。
```

检查项不重复期望值。`awarded_on` 的期望值是 `gold.answer.date_awarded`。

## 6. 示例与实现的对应关系

| 示例 id | 方法 | 工具 | 要看住的点 |
| --- | --- | --- | --- |
| `ex-rfc9110-404` | `exact_match` | 抓取、抽取、引用 | 英文字符串大小写敏感，得分只有 0 或 1 |
| `ex-udhr-articles` | `field_set` | 抓取、抽取、引用 | `article_count` 不是应计算字段；正确抽取和引用即可通过。部分正确时得分为 0.5，阈值 1 仍判失败 |
| `ex-si-light-2s` | `exact_match` | 四个工具 | 页面带千分位空格；距离是抽取值乘以题干给出的 2 |
| `ex-earth-diameter` | `numeric_tolerance` | 四个工具 | 同一页有邻近数字；容差 0.001 千米 |
| `ex-nobel-1921-physics` | `rubric_checklist` | 四个工具 | 公开 JSON API；三个检查项；日期字段不是奖项年份 |

评分器的不联网夹具应当至少覆盖：一道全部通过的轨迹，以及需求文档列出的每一种 `failure_type`。夹具可以裁剪自这些示例的字段形状，但夹具不是冻结集，放在测试目录中，不放进 `eval/frozen/`。
