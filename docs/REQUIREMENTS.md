# 需求说明

本文是 tool-agent-eval 的实现需求，供后续实现直接遵循。评测文件的字段级规则见 [EVAL_SPEC.md](EVAL_SPEC.md)，分工见 [ROLES.md](ROLES.md)。

本文没有写的能力，都不在 v1 之内。发现本文与 `EVAL_SPEC.md` 冲突时，停止实现，等项目经理改文档。

术语：

| 术语 | 含义 |
| --- | --- |
| 冻结评测集 | `eval/frozen/v1.0.0.yaml`。题目、来源 URL 和 `gold` 在一个版本内不变 |
| 官方运行 | 对该冻结文件的全量运行，`official` 为 `true`，且每题都有结果 |
| 成功率 | 官方运行中通过题数 / 题目总数 |
| 失败类型 | 未通过题目的一个主标签，全集合计 7 个 |
| 可归因对比 | `agent_delta_valid` 为 `true` 的前后对比：套件字节相同，且后一次回放前一次的抓取快照 |

## 1. 背景与使用者需要

维护者修改提示词、工具实现或模型配置后，需要知道冻结题目上的成功率有没有变化，以及新增的失败属于哪一类。使用者是跑这条命令并阅读报告的人。

任务本身是多步的公开信息工作：打开给定的公开网页或公开 API，抽出字段，必要时计算，给出带来源的答案。测量对象是这条回路是否做对，不是开放聊天是否好读。

验证不招募访谈、试玩或标注人员。一次改动是否更好，只由同一冻结集上的运行器结果说明。

## 2. 目标与非目标

目标：

1. 用固定的四个工具完成可评分的公开信息题。
2. 用版本化文件冻结题目和标准答案，使后来的运行面对同一套题。
3. 用一条命令得到总成功率、失败类型，以及相对上一次官方运行的对比。
4. 用迭代记录留下「改了什么、分数如何变化」，并且能区分智能体改动与套件改动、现场抓取与快照回放。
5. 在 2027-01-15 12:00（GMT+8），即 2027-01-15 04:00 UTC 之前，交出可复核原型和至少一次可归因的前后对比。

非目标：

- 通用聊天机器人，或面向终端消费者的问答产品
- 搜索引擎、整站爬虫、登录后页面、付费墙后的正文
- 四个工具以外的能力，包括任意代码执行、邮件、数据库和本地文件写入
- 依赖受访者的评价
- 多租户服务、账号体系和评测集编写界面
- 把图形界面当作跑分的必经步骤

可以依赖常见库完成 HTTP、YAML/JSON、HTML 转文本、十进制算术和 JSON 解析。产品代码按本文从本仓库自行实现，不把别的应用仓库搬进来当作本系统。

## 3. v1 范围

v1 包含：

| 部分 | 范围 |
| --- | --- |
| 语言与入口 | Python 3.11 或更高版本。模块 `tool_agent_eval.runner` |
| 工具 | 仅 `fetch_url`、`extract_fields`、`calculate`、`cite` |
| 模型 | 一个可替换的对话适配器，温度 0。官方报告记录模型标识，不记录密钥 |
| 冻结集 | `eval/frozen/v1.0.0.yaml`，目标 20 题，不少于 12 题 |
| 开发集 | `eval/dev/`，最多 5 题，不计入成功率 |
| 运行产物 | `runs/<run_id>/report.json` 与 `report.md` |
| 迭代记录 | `docs/ITERATION_LOG.md` |
| 界面 | 命令行与上述两个报告文件 |

冻结题只使用下列形状：定义性常数、已发布标准或条约中的固定表述、历史记录的稳定 API 字段、公开页面上点名的表格单元格及其算术结果。题目不采用会随当前日期改变的答案，例如当日天气、未加版本钉住的“最新发布”或未在冻结日钉住的人口数。

每道冻结题在冻结当天重新打开 `source_urls` 核对 `gold`。事实表一类会修订的页面可以入集，但 `gold` 钉在冻结日看到的值上；事后页面变化不反过来改写已有版本。

预批准的范围收缩：到 2026-12-23（GMT+8）结束时若仍凑不齐 20 题，允许以 12–19 题冻结 `1.0.0`，并在迭代记录写明实际题量。少于 12 题则停止，等项目经理改需求。除此以外不缩小工具、报告字段或「一次可归因对比」。

硬截止之后只修正缺陷。缺陷修正不增加工具、不改报告字段、不改已经有官方报告引用的套件字节。新能力先改本文。

## 4. 工具接口

运行器只执行本题 `allowed_tools` 里的工具。模型提出名单之外的工具时，该次调用不执行，记 `ok: false`，`error` 为 `disallowed`，并把这一步计为 `disallowed_calls`。四个工具都不接受模型自由指定的 HTTP 头、文件路径或代码。

单题最多 8 次模型往返，墙钟 120 秒。抓取超时 20 秒。这些上限写进报告的运行配置，使两次运行可以对照。

### 4.1 `fetch_url`

读取一个公开 HTTPS 资源。

参数：`{"url": "<https url>"}`。`url` 必须与本题某个 `source_urls` 字符串完全一致。

行为：

- 只发 GET，无请求体、无 cookie、无模型可控请求头
- `User-Agent` 固定为 `tool-agent-eval/0.1`
- 最多跟随 3 次重定向；每一跳仍是 HTTPS，且主机与最初请求的主机相同
- 拒绝带用户信息的 URL、非 HTTPS、IP 字面量主机
- DNS 结果若含环回、链路本地、私网或未指定地址（`0.0.0.0`、`::`），该次调用失败
- 最多读取 2_000_000 字节。超出则截断并设 `truncated: true`
- 只有最终 HTTP 状态 200 算成功

成功时保存原始字节供回放，并向模型返回：

```json
{
  "source_id": "s1",
  "requested_url": "https://example.invalid/a",
  "final_url": "https://example.invalid/a",
  "status": 200,
  "content_type": "text/html",
  "truncated": false,
  "byte_length": 1200,
  "content_hash": "sha256:<64 hex>",
  "text": "供给模型与证据核对的文本"
}
```

`source_id` 按该题调用顺序编号：`s1`、`s2`…… `content_hash` 是实际保存字节的 SHA-256，前缀 `sha256:`。截断时哈希针对保存下来的前缀。

`text` 的生成必须确定、且不调用模型：

- JSON、XML、纯文本：按 UTF-8 解码，非法字节用替换字符，再按字节上限截断
- HTML：去掉 `script` 与 `style`，去掉标签，按文档顺序保留文本，再做与证据相同的空白规范化

证据核对使用这份 `text`，不再使用另一份可读化结果。因此模型看到的正文和评分器核对的正文是同一段。

失败时不返回 `text`，`ok` 为 `false`，`error` 取 `http_status`、`timeout`、`redirect_rejected`、`address_rejected`、`snapshot_missing`、`snapshot_mismatch` 之一。

### 4.2 `extract_fields`

核对模型从已抓取文本中抽出的值。本工具不调用模型，也不发起网络请求。

参数：

```json
{
  "source_id": "s1",
  "fields": [
    {"name": "population", "value": "1234", "evidence": "population 1 234"}
  ]
}
```

`source_id` 必须指向本题一次成功的 `fetch_url`。`fields` 长度 1–8。`evidence` 长度 1–400。

空白规范化：Unicode NFKC，首尾去空白，连续空白压成一个 U+0020。证据比较始终区分大小写。

工具对每个字段：

1. 规范化后的 `evidence` 必须是该次 `text` 规范化结果的子串。
2. `string`：规范化后的 `value` 必须是规范化 `evidence` 的子串。
3. `integer` 与 `number`：从 `evidence` 去掉空格、逗号、下划线、`U+00A0`、`U+202F` 后，取出其中极大的「数字与小数点」片段；至少有一个片段按十进制解析后等于 `value`。不允许只匹配更长数字串的一部分，因此 `1234` 可以来自 `1 234`，但不能靠截断 `12340` 得到。

全部字段通过则 `ok` 为 `true`，并回传这些字段。任一字段失败则整次 `ok` 为 `false`，指出失败字段，不写入成功抽取结果。

### 4.3 `calculate`

计算一道算术表达式。参数：`{"expression": "100*2"}`。

语法只接受数字、小数点、`+`、`-`、`*`、`/`、括号和空格。表达式最长 200 个字符，运算符最多 32 个。无函数、无变量、无指数、无位运算。实现使用十进制，精度 28，舍入方式为 half-even。除不尽时按该精度给结果。除以零失败。v1 的冻结题使用能除尽的算式。

成功时返回 `{"result": "<canonical decimal>"}`。`100*2` 的结果是 `"200"`。典范形式是定点十进制：无正号、无指数、无尾随小数 0、负零写成 `0`。失败时 `ok` 为 `false`，`error` 为 `syntax` 或 `division_by_zero`。

### 4.4 `cite`

把一条引用记入该题轨迹。参数：

```json
{"url": "https://example.invalid/a", "evidence": "population 1 234", "field": "population"}
```

`url` 必须是本题一次成功抓取的 `requested_url` 或 `final_url`。`field` 必须是本题某个 `answer_fields.name`。`evidence` 使用与 `extract_fields` 相同的子串规则，长度 1–400。成功引用最多 8 条，超出则该次失败。

最终答案里的引用集合就是成功的 `cite` 调用，模型不能在 `final` 消息里另附引用。

## 5. 智能体行为

### 5.1 上下文

系统提示对所有题目相同，存放在仓库内的单一模板中。模板说明四个工具的参数、JSON 输出合同，以及必须依据抓取文本作答。模板不包含任何题目的 `id`、`gold`、来源正文或按题分支。

每题的用户消息只包含 `question`、`source_urls`、`allowed_tools`、`answer_fields` 的 `name`、`type` 与 `description`。

构建该消息的代码不读取 `docs/`。测试必须扫描系统提示与消息构造结果，确认其中不出现冻结集或开发集的 `gold` 值，也不出现按 `id` 分支的条件。

### 5.2 每一步

一步是一次模型往返。模型只输出一个 JSON 对象，UTF-8，外面不加 Markdown 代码围栏。两种形式：

```json
{"type": "tool", "name": "fetch_url", "arguments": {"url": "https://example.invalid/a"}}
```

```json
{"type": "final", "fields": {"population": "1234"}}
```

`final.fields` 的键必须与 `answer_fields` 一致。所有值都用 JSON 字符串，避免二进制浮点。`integer` 与 `number` 由评分器按十进制解析。

第一次输出无法解析为 JSON 时，运行器追加一条指出解析失败的用户消息，该次往返已经计步。不另开聊天通道。步数用尽或墙钟用尽时结束该题。

工具结果以角色 `tool` 的 JSON 消息追加到对话，其中包含 `ok`，以及第 4 节的输出或 `error`。`fetch_url` 返回给模型的 `text` 可以截断到已保存正文；报告不嵌入这段正文。

适配器接口为：给定消息列表，返回一段文本。温度固定为 0。环境变量 `TOOL_AGENT_EVAL_MODEL` 提供写入报告的模型标识。现场运行和回放运行都需要模型；缺少模型配置时退出码为 3，不写官方报告，不更新 `runs/LATEST`。密钥只来自环境变量，不写入仓库、报告和轨迹。

v1 的题目按顺序逐题执行，不并行，以免同时压向同一公开主机，也便于阅读轨迹。

### 5.3 通过条件

应计算字段是 `answer_fields` 里类型为 `integer` 或 `number`、且字段名不是 `gold.extracted` 的键的那些字段。同一字段名若同时出现在 `gold.extracted` 与 `gold.answer`，两处的值必须相等；该字段是从页面抽回的原值，要写入最终答案，但不是应计算字段。`calculate` 只按十进制结果计分。`100*2` 与 `200*1` 的结果相同，都算一次成功计算。

一题通过，当且仅当下面全部成立：

1. 存在结构合法的 `final`。
2. `value_score` 大于或等于该题 `pass_threshold`。
3. 引用成立：成功 `cite` 的次数大于或等于 `min_citations`，且不超过 8。
4. `require_tools` 中每个工具至少有一次 `ok` 为 `true` 的调用。
5. `disallowed_calls` 为 0。
6. 每个应计算字段的最终值都与至少一次成功 `calculate` 的 `result` 数值相等。没有应计算字段时，本条视为成立。

`value_score` 的算法见 `docs/EVAL_SPEC.md` 第 3 节。值的得分与是否通过分开记录，因此「值对了但引用失败」会留下 `value_score` 1 和失败类型 `missing_citation`。

`gold.extracted` 的完整性只看成功 `extract_fields` 的值。字符串抽取值使用该题 `scoring.case_sensitive` 下的字符串相等；数值抽取值按十进制相等。每一个标准抽取值都能在成功抽取结果里找到，`extracted_complete` 才为 `true`。没有 `gold.extracted` 时，该信号为 `null`。

### 5.4 失败类型

未通过时恰好一个 `failure_type`。判定按下面的顺序，命中即停止。顺序先看工具契约和抓取环境，再看有没有答案，然后看抽取、计算、引用，最后才是其余答错。

1. `disallowed_calls > 0` → `disallowed_tool`。
2. 至少一次 `fetch_url` 失败，且该题没有任何一次成功的 `fetch_url` → `tool_error`。详情为 `fetch_failed`；若失败来自回放缺快照或哈希不一致，详情为 `incomplete_snapshot`。
3. 没有结构合法的 `final` → `no_answer`。若该题超时，详情为 `timeout`；否则若曾经提交过无法通过结构校验的 `final`，详情为 `schema_invalid`。
4. `gold.extracted` 存在、`extracted_complete` 为 `false`、且 `value_score` 低于阈值 → `extraction_miss`。
5. 同时满足以下三点时，才在本步判定计算：`calculate` 属于 `require_tools`，`extracted_complete` 为 `true`，且至少一个应计算字段的最终值与 `gold` 不相等。若这些不相等的应计算字段中，存在一个字段没有任何成功 `calculate` 的 `result` 等于它的 `gold`，则类型为 `calculation_error`。一次成功的 `calculate` 都没有时，详情为 `no_calculate_call`，否则为 `bad_calculate_result`。若每个不相等的应计算字段其实都已有一次计算结果等于 `gold`，本步不命中，继续向下判断。
6. `value_score` 达到阈值且引用不成立 → `missing_citation`。若模型提交过引用但证据不在文本中，详情为 `evidence_not_in_source`。
7. 其余 → `wrong_answer`。详情按下面的顺序选取，都不符合则为 `null`。每个与 `gold` 不相等的应计算字段都有一次成功 `calculate` 结果等于该字段的 `gold`，且至少有一个这样的字段：`final_field_mismatch`。否则若规定工具没有全部成功调用：`missing_required_tool`。

`detail_code` 只使用这些值：`timeout`、`fetch_failed`、`incomplete_snapshot`、`schema_invalid`、`no_calculate_call`、`bad_calculate_result`、`evidence_not_in_source`、`missing_required_tool`、`final_field_mismatch`。没有更具体的详情时为 `null`。

通过的题目 `failure_type` 与 `detail_code` 都为 `null`。分类计数只计 `failure_type`。未通过题数等于七类计数之和。

每题同时记录信号，供阅读，不替代主类型：

| 信号 | 含义 |
| --- | --- |
| `disallowed_calls` | 不允许的工具调用次数 |
| `fetch_errors` | 失败的 `fetch_url` 次数 |
| `timeout` | 是否因 120 秒结束 |
| `extracted_complete` | `true`、`false` 或 `null` |
| `citation_ok` | 引用是否成立 |
| `required_tools_ok` | 规定工具是否都有成功调用 |
| `value_score` | 0 到 1 |

## 6. 评测集

字段、评分方法和加载器拒绝条件以 `docs/EVAL_SPEC.md` 为准。这里固定产品要求：

- 每题有 `id`、`question`、`allowed_tools`、`gold`、`scoring`
- `gold.answer` 始终存在。`scoring.method` 为 `rubric_checklist` 时，检查项就是该题的评分细则，期望值取自 `gold.answer`
- 智能体在作答时看不到 `gold` 与 `scoring`
- 冻结集文件一旦被完整官方报告引用，该版本字节不再修改；`report.json` 记录套件文件的 SHA-256
- 开发集只用于打通回路。开发集分数不得写入迭代记录作为成功率，也不得更新 `runs/LATEST`

`docs/EVAL_SPEC.md` 第 5 节的 5 道示例用于统一格式，包含字符串精确匹配、多字段部分得分、定义值乘以题干给定常数、带容差的表格抽取、公开 JSON API 的检查项评分。示例不是冻结集的子集。

冻结题出题时沿用这些形状，并把 `source_urls` 限制为出题人给定的公开地址。v1 没有搜索工具，智能体不得自行发现名单以外的 URL。

## 7. 运行器与报告

### 7.1 命令

官方全量运行：

```bash
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml
```

这是唯一评测入口。对比和回放是同一入口的参数，不是第二个程序。命令实现之后，README 补上这一条命令，以及 `TOOL_AGENT_EVAL_MODEL` 和适配器密钥的配置方式，不另写第二套用法。

- `--baseline runs/<run_id>/report.json`：指定对比对象
- `--replay <run_id>`：`fetch_url` 只读该次运行保存在本地的快照，不访问网络。未同时给出 `--baseline` 时，对比对象就是被回放的那次运行
- 调试时可加单题过滤。只要使用单题过滤，该次就是非官方运行

无参数的官方运行在 `runs/LATEST` 指向同套件字节的完整报告时自动对比；没有可对比对象时，报告里的对比状态为 `no_previous_run`。

退出码：

| 码 | 含义 |
| --- | --- |
| 0 | 每题都有结果，报告已写完。成功率低也使用 0 |
| 2 | 套件校验失败，不写报告 |
| 3 | 配置或运行器错误，例如缺少模型环境变量。不更新 `runs/LATEST` |

单题超时是该题的 `no_answer`，不是退出码 3。

### 7.2 运行编号与快照

`run_id` 形如 `20270108T010203Z-1.0.0-a1b2c3d4`：开始时刻的 UTC 时间、套件版本、8 位十六进制随机后缀。已存在的运行目录不得覆盖。

目录：

```text
runs/<run_id>/report.json
runs/<run_id>/report.md
runs/<run_id>/manifest.json
runs/<run_id>/snapshots/<content_hash>
```

`manifest.json` 列出每个保存字节的 `requested_url`、`final_url`、`content_hash`、`byte_length`、`truncated`。快照正文留在产生报告的环境里，供同一次工作中的 `--replay` 使用，不提交进 git。`report.json` 记录哈希与不超过 400 字的证据引文，不嵌入页面正文。

实现必须忽略 `runs/*/snapshots/` 与 `.env`。提交进 git 的评测证据是官方运行的 `report.json`、`report.md`，以及 `docs/ITERATION_LOG.md`。

`runs/LATEST` 是一行 `run_id`。只有 `official: true` 且 `complete: true` 的运行在报告写完后更新它。

回放时，请求 URL 在基线快照中找不到，或字节哈希与基线 `report.json` 不一致，则该次 `fetch_url` 失败，`error` 为 `snapshot_missing` 或 `snapshot_mismatch`。回放不重新下载公开页面，因此页面后来被修改不会改变这一次的输入。

### 7.3 `report.json`

下面是格式样例，说明字段。其中的题量、得分、哈希和 `run_id` 只展示形状，不是某次真实运行，也不能写入迭代记录。`items` 在真实报告中每题一条。

```json
{
  "complete": true,
  "official": true,
  "suite_id": "frozen-v1",
  "suite_version": "1.0.0",
  "suite_sha256": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "run_id": "20270108T010203Z-1.0.0-a1b2c3d4",
  "mode": "replay",
  "replay_of": "20270107T080000Z-1.0.0-00112233",
  "started_at": "2027-01-08T01:02:03Z",
  "finished_at": "2027-01-08T01:20:00Z",
  "model": "adapter-model-id",
  "temperature": 0,
  "limits": {"max_steps": 8, "item_timeout_s": 120, "fetch_timeout_s": 20},
  "n_total": 20,
  "n_passed": 15,
  "n_failed": 5,
  "success_rate": 0.75,
  "mean_value_score": 0.8,
  "failure_taxonomy": {
    "no_answer": 1,
    "tool_error": 0,
    "disallowed_tool": 0,
    "extraction_miss": 2,
    "calculation_error": 1,
    "missing_citation": 0,
    "wrong_answer": 1
  },
  "comparison": {
    "status": "compared",
    "baseline_run_id": "20270107T080000Z-1.0.0-00112233",
    "baseline_suite_version": "1.0.0",
    "baseline_suite_sha256": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "suite_version_match": true,
    "agent_delta_valid": true,
    "invalid_reason": null,
    "success_rate_before": 0.7,
    "success_rate_after": 0.75,
    "success_rate_delta": 0.05,
    "newly_passed": ["item-a"],
    "newly_failed": [],
    "taxonomy_delta": {
      "no_answer": 0,
      "tool_error": 0,
      "disallowed_tool": 0,
      "extraction_miss": -1,
      "calculation_error": 0,
      "missing_citation": 0,
      "wrong_answer": 0
    }
  },
  "items": []
}
```

总数字段：

- `success_rate` = `n_passed / n_total`，JSON 数字。`report.md` 同时写出分子分母
- `mean_value_score` 是全部题目 `value_score` 的算术平均，含未通过题。它不是成功率
- `failure_taxonomy` 的七个键必须齐全，值是未通过题数，和为 `n_failed`

`comparison.status`：

| 状态 | 何时 |
| --- | --- |
| `no_previous_run` | 没有基线报告 |
| `compared` | 找到基线，且套件版本与 `suite_sha256` 都相同 |
| `suite_version_mismatch` | 找到基线，但版本或套件哈希不同 |

`agent_delta_valid` 仅在下列条件全部成立时为 `true`：

- `status` 为 `compared`
- 本次 `mode` 为 `replay`，且 `replay_of` 等于 `baseline_run_id`
- 本次每一次 `fetch_url` 都命中该基线快照且哈希一致

否则为 `false`，并由 `invalid_reason` 说明：`live_network`（两次都是现场抓取或本次是现场抓取）、`incomplete_snapshot`、`suite_version_mismatch`、`suite_hash_mismatch`。没有基线时 `invalid_reason` 为 `null`。

`success_rate_delta` = 本次成功率减基线成功率，只在 `status` 为 `compared` 时填写，否则为 `null`。套件不一致时不计算差值，`newly_passed` 与 `newly_failed` 为空数组。套件一致时，`newly_passed` 是基线未通过且本次通过的题号，`newly_failed` 相反。`taxonomy_delta` 七个键齐全，值为本次计数减基线计数；无法对比时每个值为 `null`。

`items` 每题必含：`id`、`pass`、`value_score`、`failure_type`、`detail_code`、`signals`、`final_fields`、`citations`（`url`、`evidence`、`field`）、`tool_calls`（`step`、`name`、`ok`、`error`）、`content_hashes`（`url`、`content_hash`、`truncated`）。`tool_calls` 与报告都不包含页面正文。

### 7.4 `report.md` 与锁定用语

报告使用下面的标题和句子。文案若要改字，先改本节。

```markdown
# 评测报告

- 套件：frozen-v1 1.0.0
- 运行：{run_id}
- 模式：live
- 模型：{model}
- 官方运行：是

## 成功率

15/20（0.75）

## 平均分

0.8

## 失败类型

| 失败类型 | 题数 |
| --- | ---: |
| 没有可评分的最终答案（no_answer） | 1 |
| 公开页面或 API 没有取到（tool_error） | 0 |
| 调用了本题不允许的工具（disallowed_tool） | 0 |
| 页面已取到，输入字段没抽对（extraction_miss） | 2 |
| 输入抽对了，计算结果不对（calculation_error） | 1 |
| 答案值通过，引用不成立（missing_citation） | 0 |
| 其余答错或未走完规定工具（wrong_answer） | 1 |

## 与上一次运行对比

这次对比可以归因于智能体改动：套件版本相同，并且本次抓取回放了基线快照。

## 逐题结果

| 题号 | 通过 | 得分 | 失败类型 | 说明 |
| --- | --- | --- | --- | --- |
```

对比节只使用下列句子之一：

| 情况 | 句子 |
| --- | --- |
| `no_previous_run` | 没有上一次官方运行。 |
| `agent_delta_valid` 为 `true` | 这次对比可以归因于智能体改动：套件版本相同，并且本次抓取回放了基线快照。 |
| `live_network` | 这次对比不能归因于智能体改动，因为本次是 live 抓取。 |
| `suite_version_mismatch` | 套件版本不同，不计算成功率差值。 |
| `suite_hash_mismatch` | 套件版本号相同但文件内容已变，不计算成功率差值。 |
| `incomplete_snapshot` | 回放快照不完整，不把分数差归因于智能体。 |

非官方运行在标题下增加一句：`非官方运行，不能写入迭代记录。`

「说明」列写详情的中文，并在括号中保留英文 `detail_code`。无详情时写失败类型的中文加英文代码。通过的题目该列为空。

| `detail_code` | 说明 |
| --- | --- |
| `timeout` | 超出单题时间 |
| `fetch_failed` | 抓取失败 |
| `incomplete_snapshot` | 回放快照缺少该 URL 或哈希不一致 |
| `schema_invalid` | 最终答案结构不合法 |
| `no_calculate_call` | 没有成功的计算 |
| `bad_calculate_result` | 计算工具的结果与标准值不同 |
| `evidence_not_in_source` | 引用证据不在已抓取文本中 |
| `missing_required_tool` | 缺少规定工具的成功调用 |
| `final_field_mismatch` | 计算工具结果正确，最终字段不一致 |

模式在报告里写 `live` 或 `replay`。官方运行写「是」，否则写「否」。

## 8. 迭代记录

实现在首次官方运行时创建 `docs/ITERATION_LOG.md`。此前不要编造运行结果。文件由人根据 `report.json` 填写，每条对应一次已完成的官方运行或一次套件版本变更。

每条使用下面的字段。花括号里是填写说明，不是已经发生的运行，也不要抄进 `docs/ITERATION_LOG.md` 当作基线分数。分数、`run_id` 和哈希都从当次 `report.json` 原样抄入。

```markdown
## {YYYY-MM-DD} — {标题}

- entry_type: baseline
- suite: frozen-v1 1.0.0
- suite_sha256: sha256:{与该次 report.json 的 suite_sha256 相同}
- change: 首次全量运行
- mode: live
- replay_of:
- before_run_id:
- before_success_rate:
- before_passed:
- after_run_id: {run_id}
- after_success_rate: {success_rate}
- after_passed: {n_passed}
- after_total: {n_total}
- agent_delta_valid: false
- invalid_reason:
- newly_passed: []
- newly_failed: []
- taxonomy_delta:
- notes: 没有上一次官方运行。
```

`entry_type` 只取：

| 类型 | 用途 |
| --- | --- |
| `baseline` | 某套件版本的第一次完整官方运行。`before_*` 留空，`agent_delta_valid` 为 `false` |
| `agent_change` | 同一 `suite_sha256` 上的智能体、提示、工具实现或模型变更。必须填写前后 `run_id` 与成功率 |
| `suite_change` | 新建套件版本或改动题目。只记录套件差异，不把成功率增减写成智能体改进 |

可归因的 `agent_change` 必须 `mode: replay`、`replay_of` 等于 `before_run_id`、`agent_delta_valid: true`，且前后 `suite_sha256` 相同。分数下降或不变也按实记录。记录的目的是留下分数如何变化，不是保证分数上升。

`live` 对 `live` 的差异可以写进备注，但 `agent_delta_valid` 必须为 `false`，`invalid_reason` 为 `live_network`，并且不得称作智能体改进的证据。

验收所要求的那一次前后对比，是一条 `agent_change` 且 `agent_delta_valid` 为 `true` 的记录。改动说明写清楚改了提示、工具还是模型，以及对应的提交。

## 9. 架构概要

```mermaid
flowchart LR
  suite[冻结评测集] --> runner[运行器]
  runner --> agent[智能体循环]
  agent --> tools[四个工具]
  tools --> snaps[本地快照]
  agent --> trace[轨迹与最终字段]
  trace --> grader[评分器]
  suite --> grader
  grader --> report[report.json 与 report.md]
  report --> log[迭代记录]
```

评分器读取 `gold`。智能体循环不读取 `gold`。评分器是纯函数：输入为题目、最终字段、工具轨迹，输出为得分、是否通过、失败类型和信号；评分时不访问网络、不调用模型。

建议模块划分，实现时保持这个边界即可：

| 模块 | 职责 |
| --- | --- |
| `tool_agent_eval/runner.py` | 命令行、逐题调度、退出码、更新 `runs/LATEST` |
| `tool_agent_eval/suite.py` | 加载并执行 `EVAL_SPEC.md` 的拒绝规则 |
| `tool_agent_eval/agent.py` | 8 步循环与模型适配器 |
| `tool_agent_eval/tools.py` | 四个工具 |
| `tool_agent_eval/grader.py` | 通过条件与第 5.4 节的判定顺序 |
| `tool_agent_eval/report.py` | 汇总、对比、写出两份报告 |
| `tool_agent_eval/system_prompt.txt` | 与题目无关的系统提示 |

M1 用固定轨迹夹具覆盖「通过」以及全部 7 个失败类型。夹具不访问网络。这些夹具属于测试，不是冻结集。

## 10. 验收标准

下列条目在硬截止前全部成立。证据是测试名称或官方 `report.json` 的路径，写在 `docs/ITERATION_LOG.md` 末尾的「验收」节。

1. 工具只有 `fetch_url`、`extract_fields`、`calculate`、`cite`，行为符合第 4 节。
2. `eval/frozen/v1.0.0.yaml` 通过加载器，题量在 12–20，目标 20。每题含第 6 节要求的字段，且题干不含 `gold`。
3. 系统提示与每题用户消息不含 `gold`，也不按题号分支。
4. 命令 `python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml` 写出 `report.json` 与 `report.md`，其中有总成功率、七类失败计数，以及 `comparison`。首次运行为 `no_previous_run`。
5. 评分器夹具在不访问网络、不调用模型时，覆盖通过和 7 类失败，结果与第 5 节的手算判定一致。
6. 至少一条 `baseline`，以及一条 `agent_change` 且 `agent_delta_valid` 为 `true`。两条的 `suite_sha256` 相同，后一条的 `mode` 为 `replay`。
7. 报告中的中文标题和对比句与第 7.4 节一致。
8. 仓库中的官方证据不包含页面快照正文和密钥。
9. 验收过程没有访谈、试玩或人工打分环节。结论来自上述报告和夹具。
10. 图形界面若存在，只读取 `report.json`，且不是官方运行的必经步骤。没有图形界面也通过本条。

## 11. 里程碑

日期均为 GMT+8。完成定义是该日结束时可以检查的产物。M6 的内部目标是 2027-01-14 18:00。硬截止是 2027-01-15 12:00，此后按第 3 节只修缺陷。

| 里程碑 | 日期 | 完成定义 |
| --- | --- | --- |
| M0 需求入仓 | 2026-12-02 | `README.md`、`docs/REQUIREMENTS.md`、`docs/EVAL_SPEC.md`、`docs/ROLES.md` 进入默认分支 |
| M1 工具与评分器 | 2026-12-09 | 四个工具可用；评分器夹具覆盖通过和 7 类失败；夹具不访问网络、不调用模型 |
| M2 智能体回路 | 2026-12-16 | 开发集至少 2 题在 live 模式下跑完并得到结构合法的 `final`。此时冻结集可以尚未写满 |
| M3 冻结 v1 | 2026-12-23 | `eval/frozen/v1.0.0.yaml` 通过加载器。题量 20；若使用预批准收缩，则不少于 12，并在记录中写明。`gold` 已于冻结日重开来源核对 |
| M4 一条命令与报告 | 2026-12-30 | 第 7.1 节的命令对冻结集写出两份报告。尚无历史时，对比状态为 `no_previous_run`，并使用锁定句子 |
| M5 基线与一次迭代 | 2027-01-08 | 一次完整 live 官方运行成为基线；一次智能体改动用 `--replay` 回放该基线快照；迭代记录中有对应的 `baseline` 与可归因 `agent_change` |
| M6 验收 | 2027-01-14 18:00 | 第 10 节每条都在迭代记录的「验收」节对应到报告路径或测试名。硬截止 2027-01-15 12:00 |

M4 完成时，`report.md` 就是 v1 的阅读界面。前端页面不是任一里程碑的完成条件。分工见 `docs/ROLES.md`。
