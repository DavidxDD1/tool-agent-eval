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
| 可归因对比 | `agent_delta_valid` 为 `true` 的前后对比：套件字节相同，本次是回放，`replay_of` 等于基线，且每题全部 `source_urls` 都来自同一次预抓取快照 |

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

每道冻结题在冻结当天重新打开 `source_urls` 核对 `gold`。事实表一类会修订的页面可以入集，但 `gold` 钉在冻结日看到的值上；事后页面变化不反过来改写已有版本。日后现场页面与已钉住的 `gold` 不同时，升高套件版本，不改写已有版本。

`eval/frozen/v1.0.0.yaml`（套件 `frozen-v1`，版本 `1.0.0`，20 题）是 v1 的正式冻结集。该版本的官方冻结日与 `gold` 核对日为 2026-12-01（GMT+8）：当日已重开各题 `source_urls`，对照现场页面核对并钉住 `gold`。2026-12-02（GMT+8）起，不再等待 2026-12-23 做第二次核对，也不以该日为认定 M3 完成或开始 M4 的前提。版本内题目、来源 URL 与 `gold` 不变，不为此改写套件文件。题内 `notes` 中的「冻结日 2026-12-23 须再核」不构成第二次核对义务。

预批准的 12–19 题收缩未使用：`1.0.0` 已有 20 题。少于 12 题则停止，等项目经理改需求。除此以外不缩小工具、报告字段或「一次可归因对比」。

硬截止之后只修正缺陷。缺陷修正不增加工具、不改报告字段、不改已经有官方报告引用的套件字节。新能力先改本文。

## 4. 工具接口

运行器只执行本题 `allowed_tools` 里的工具。模型提出名单之外的工具时，该次调用不执行，记 `ok: false`，`error` 为 `disallowed`，并把这一步计为 `disallowed_calls`。四个工具都不接受模型自由指定的 HTTP 头、文件路径或代码。

单题最多 8 次模型往返，模型循环墙钟 120 秒。这 120 秒不含过载等待：一次失败的可重试适配器尝试，从发出请求到该次尝试返回（收到错误响应，或发生第 5.2 节所列的连接类失败）的墙钟，以及其后的退避等待，都不计入该题的 `item_timeout_s`；成功调用的耗时照常计入。预抓取仍不计入这 120 秒。这 120 秒只衡量智能体加上正常模型响应的时间，网关故障不得记成单题超时（`no_answer`，详情 `timeout`）。过载等待的两个累计上限见下表，判定见第 5.2 节。抓取超时 20 秒。响应体最多 2_000_000 字节。送给模型的单次 `text` 最多 32_000 个 Unicode 码位。这些上限都写入报告的 `limits`，两次运行对照的是同一组数字：

| `limits` 键 | 值 |
| --- | --- |
| `max_steps` | 8 |
| `item_timeout_s` | 120 |
| `fetch_timeout_s` | 20 |
| `max_body_bytes` | 2000000 |
| `model_text_chars` | 32000 |
| `adapter_retry_wait_step_s` | 1800 |
| `adapter_retry_wait_run_s` | 14400 |

参数不合法与抓取失败使用不同的 `error`。只有下表标成「环境失败」的 `fetch_url` 错误才进入 `tool_error` 和第 5.4 节的 `fetch_errors`。参数错误留在 `tool_calls` 里，不记成环境故障。

| `error` | 适用工具 | 含义 | 环境失败 |
| --- | --- | --- | --- |
| `invalid_arguments` | 四个工具 | 参数缺字段、类型不对、超出长度与条数限制，或取值不在允许范围内 | 否 |
| `url_not_allowed` | `fetch_url`、`cite` | URL 不是本题 `source_urls` 中的字符串；或 `cite` 的 URL 不是一次成功抓取的请求 URL 或最终 URL | 否 |
| `unknown_source` | `extract_fields` | `source_id` 对不上本题一次成功的 `fetch_url` | 否 |
| `evidence_rejected` | `extract_fields`、`cite` | 证据或值没有通过子串或数值规则 | 否 |
| `citation_limit` | `cite` | 成功引用已经有 8 条 | 否 |
| `syntax` | `calculate` | 表达式不符合第 4.3 节的语法 | 否 |
| `division_by_zero` | `calculate` | 除以零 | 否 |
| `disallowed` | 任一 | 工具不在本题 `allowed_tools` 中 | 否 |
| `http_status` | `fetch_url` | 最终 HTTP 状态不是 200 | 是 |
| `timeout` | `fetch_url` | 超过 `fetch_timeout_s` | 是 |
| `redirect_rejected` | `fetch_url` | 重定向超过 3 次，或跳出 HTTPS，或主机改变 | 是 |
| `address_rejected` | `fetch_url` | 解析到环回、链路本地、私网或未指定地址 | 是 |
| `network_error` | `fetch_url` | DNS 解析、连接、TLS 或响应读取失败，且不属于其他环境错误码 | 是 |
| `snapshot_missing` | `fetch_url` | 回放时没有该 URL 的预抓取记录，或成功记录的正文文件不在 | 是 |
| `snapshot_mismatch` | `fetch_url` | 正文哈希与 manifest 记录不一致 | 是 |

### 4.1 `fetch_url`

读取一个公开 HTTPS 资源。

参数：`{"url": "<https url>"}`。`url` 必须与本题某个 `source_urls` 字符串完全一致，否则 `error` 为 `url_not_allowed`。

下面的网络规则只用于运行器的预抓取。模型调用 `fetch_url` 时不再访问网络，只返回第 7.2 节那一条预抓取记录。

行为：

- 只发 GET，无请求体、无 cookie、无模型可控请求头
- `User-Agent` 固定为 `tool-agent-eval/0.1`
- 最多跟随 3 次重定向；每一跳仍是 HTTPS，且主机与最初请求的主机相同
- 拒绝带用户信息的 URL、非 HTTPS、IP 字面量主机
- DNS 结果若含环回、链路本地、私网或未指定地址（`0.0.0.0`、`::`），该次调用失败
- 最多读取 `max_body_bytes` 字节。超出则截断并设 `truncated: true`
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
  "text_truncated": false,
  "byte_length": 1200,
  "content_hash": "sha256:<64 hex>",
  "text": "供给模型与证据核对的文本"
}
```

`source_id` 按该题预抓取顺序编号：`s1`、`s2`……同一题、同一 `requested_url` 只有这一条。`content_hash` 是实际保存字节的 SHA-256，前缀 `sha256:`。字节截断时哈希针对保存下来的前缀。

`text` 的生成必须确定，且不调用模型。证据核对使用送给模型的这段 `text`，不再另做一份可读化结果。

字符集按下面的顺序，只取第一个能确定的结果；非法序列替换为 U+FFFD：

1. BOM：UTF-8、UTF-16LE 或 UTF-16BE。
2. `Content-Type` 的 `charset` 参数。live 取最终响应的头；回放取 manifest 里保存的同一原始头值。
3. 仅当按下面的类型规则把正文当 HTML 时：在原始字节前 1024 字节里做 ASCII 预扫描，读取 `<meta charset="...">`，或 `http-equiv` 为 `content-type` 时的 `charset`。
4. UTF-8。

媒体类型是 `Content-Type` 里分号之前的类型，比较时不分大小写。没有该头时，媒体类型算缺失。live 与回放使用同一套步骤；回放不访问网络，也不另选一套转换。

- 媒体类型含 `html`：按 HTML。
- 媒体类型缺失，且去掉 BOM 与前导空白后的字节以 `<` 开头：按 HTML。
- 其余都按纯文本，只做字符集解码，不去标签。这包括 JSON、XML、`text/plain`，也包括没有单独列出的类型，其中有 `application/octet-stream` 与 `application/pdf`，以及媒体类型缺失且不以 `<` 开头的正文。

HTML 按 HTML5 解析，并按下面的顺序得到文本：

1. 删除整棵子树：`script`、`style`、`noscript`、`template`、`svg`、`math`、`iframe`、`head`。
2. 字符引用使用 HTML5 解析结果。`&amp;` 成为 `&`，`&nbsp;` 与 `&#160;` 成为 U+00A0。
3. 按文档顺序遍历。进入或离开下列元素时，若上一个已输出字符还不是空白，先输出一个 U+0020：`address`、`article`、`aside`、`blockquote`、`br`、`caption`、`dd`、`div`、`dl`、`dt`、`figcaption`、`figure`、`footer`、`h1`、`h2`、`h3`、`h4`、`h5`、`h6`、`header`、`hr`、`li`、`main`、`nav`、`ol`、`p`、`pre`、`section`、`table`、`tbody`、`thead`、`tfoot`、`tr`、`td`、`th`、`ul`。`br` 与 `hr` 本身不另贡献文本。
4. 空白规范化：Unicode NFKC；把 U+0009、U+000A、U+000C、U+000D、U+0020、U+00A0 的连续片段压成一个 U+0020；去掉首尾空白。

送给模型的 `text` 是上述结果的前 `model_text_chars` 个 Unicode 码位。更长时只保留这个前缀，并设 `text_truncated: true`。`extract_fields` 与 `cite` 的证据只在这个前缀里查找。出题时须确认评分要用的原文落在前缀内，否则该题不能进入冻结集。

不联网夹具必须包含这一段 HTML：`<table><tr><td>6378.137</td><td>6356.752</td></tr></table>`。得到的 `text` 必须同时含有被空白隔开的 `6378.137` 与 `6356.752`，且不得含有子串 `6378.1376356.752`。

另一条不联网夹具使用同一份响应字节和同一条 manifest 记录（含 `content_type`）。按 live 与按 replay 走第 4.1 节，得到的 `text` 必须相同。

失败时不返回 `text`，`ok` 为 `false`，`error` 取第 4 节表中适用于 `fetch_url` 的值。`url_not_allowed` 与 `invalid_arguments` 是参数错误，不是 `tool_error`。

### 4.2 `extract_fields`

核对模型从已抓取文本中抽出的值。本工具不调用模型，也不发起网络请求。

参数：

```json
{
  "source_id": "s1",
  "fields": [
    {"name": "population", "type": "integer", "value": "1234", "evidence": "population 1 234"}
  ]
}
```

`type` 必填，取 `string`、`integer`、`number` 之一。工具只根据这个 `type` 选择下面的比对规则，不凭字段名猜测。`name` 若与本题某个 `answer_fields.name` 相同，则 `type` 必须与该答案字段的 `type` 相同，否则 `error` 为 `invalid_arguments`。`name` 可以不是答案字段名，以便抽出只出现在 `gold.extracted` 里的输入；这时使用参数里的 `type`。

`source_id` 必须指向本题一次成功的 `fetch_url`，否则 `error` 为 `unknown_source`。`fields` 长度 1–8。`evidence` 长度 1–400。参数形状不对时 `error` 为 `invalid_arguments`。

空白规范化：Unicode NFKC，首尾去空白，连续空白压成一个 U+0020。这里的空白与第 4.1 节 HTML 文本的空白字符相同。证据比较始终区分大小写。

工具对每个字段：

1. 规范化后的 `evidence` 必须是该次 `text` 规范化结果的子串。
2. `string`：规范化后的 `value` 必须是规范化 `evidence` 的子串。
3. `integer` 与 `number`：从 `evidence` 去掉空格、逗号、下划线、`U+00A0`、`U+202F` 后，取出其中极大的「数字与小数点」片段；至少有一个片段按十进制解析后等于 `value`。不允许只匹配更长数字串的一部分，因此 `1234` 可以来自 `1 234`，但不能靠截断 `12340` 得到。

全部字段通过则 `ok` 为 `true`，并回传这些字段。任一字段的证据或值未通过时，整次 `ok` 为 `false`，`error` 为 `evidence_rejected`，并指出失败字段，不写入成功抽取结果。

### 4.3 `calculate`

计算一道算术表达式。参数：`{"expression": "100*2"}`。

语法只接受数字、小数点、`+`、`-`、`*`、`/`、括号和空格。表达式最长 200 个字符，运算符最多 32 个。无函数、无变量、无指数、无位运算。实现使用十进制，精度 28，舍入方式为 half-even。除不尽时按该精度给结果。除以零失败。v1 的冻结题使用能除尽的算式。

成功时返回 `{"result": "<canonical decimal>"}`。`100*2` 的结果是 `"200"`。典范形式是定点十进制：无正号、无指数、无尾随小数 0、负零写成 `0`。表达式不是字符串、超长或运算符过多时，`error` 为 `invalid_arguments`。语法不通过时 `error` 为 `syntax`。除以零时 `error` 为 `division_by_zero`。

### 4.4 `cite`

把一条引用记入该题轨迹。参数：

```json
{"url": "https://example.invalid/a", "evidence": "population 1 234", "field": "population"}
```

`url` 必须是本题一次成功抓取的 `requested_url` 或 `final_url`，否则 `error` 为 `url_not_allowed`。`field` 不是本题某个 `answer_fields.name` 时，`error` 为 `invalid_arguments`。`evidence` 使用与 `extract_fields` 相同的子串规则，长度 1–400。证据不在送给模型的 `text` 前缀里时，`error` 为 `evidence_rejected`。成功引用最多 8 条，超出时 `error` 为 `citation_limit`。参数形状不对时，`error` 也是 `invalid_arguments`。

最终答案里的引用集合就是成功的 `cite` 调用，模型不能在 `final` 消息里另附引用。

## 5. 智能体行为

### 5.1 上下文

系统提示对所有题目相同，存放在仓库内的单一模板中。模板说明四个工具的参数、JSON 输出合同，以及必须依据抓取文本作答。模板不包含任何题目的 `id`、`gold`、来源正文或按题分支。

每题的用户消息只包含 `question`、`source_urls`、`allowed_tools`、`answer_fields` 的 `name`、`type`、`description` 与 `computed`。省略的 `computed` 在消息里写成 `false`。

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

第一次输出无法解析为 JSON 时，运行器追加一条指出解析失败的用户消息，该次往返已经计步。不另开聊天通道。步数用尽时结束该题。计入的 `item_timeout_s` 用尽时，没有在途的适配器尝试则结束该题；仍有一次尝试在途，则等它返回后再按下文判定，不在返回前结束该题。

工具结果以角色 `tool` 的 JSON 消息追加到对话，其中包含 `ok`，以及第 4 节的输出或 `error`。`fetch_url` 返回给模型的 `text` 只到 `model_text_chars` 个码位，规则见第 4.1 节。报告不嵌入这段正文。

适配器接口为：给定消息列表，返回一段文本。v1 唯一的生产适配器使用 OpenAI 兼容的 Chat Completions 协议，且该协议必须支持 tool / function calling。温度固定为 0，请求里必须带上 temperature 0。环境变量 `TOOL_AGENT_EVAL_MODEL` 提供写入报告的模型标识。密钥只从环境变量 `OPENAI_API_KEY` 读取。接口地址从环境变量 `OPENAI_BASE_URL` 读取；未设置或为空时，使用官方 OpenAI 默认地址，不要在仓库中写死某一家兼容服务或国内厂商的地址。现场运行和回放运行都需要模型；缺少 `OPENAI_API_KEY` 或 `TOOL_AGENT_EVAL_MODEL` 时，退出码为 3，不写官方报告，不更新 `runs/LATEST`，不创建 run 目录。密钥不写入仓库、报告、轨迹和异常文本。

该适配器只对单次 Chat Completions 请求的瞬时传输或上游失败重试：HTTP 429、500、502、503、504；连接类失败（定义见下文）；以及 2xx 响应的正文是错误对象，表明服务器或上游过载（公开措辞可以不同，例如「servers are currently overloaded」）。4xx 不重试，429 是唯一例外，按上一句重试；其余 4xx 包括认证失败、模型缺失或未知、以及 temperature 被拒绝，这些仍立即作为运行器错误，退出码为 3。

连接类失败只包括下面三种。括号中的 Python 异常名只作审计与测试的锚点：

1. 建立连接时超时。建立连接包括经代理的隧道与 TLS 握手。
2. 任何阶段收到对端重置，或连接被中止（`ConnectionResetError`，其中 `http.client.RemoteDisconnected` 除外；`ConnectionAbortedError` 视同重置）。
3. 请求发送完成之前（建立连接、代理隧道、TLS 握手、发送请求头与正文期间），连接被对端关闭或中断。这包括 TLS 未按协议关闭（`ssl.SSLEOFError`，如 `UNEXPECTED_EOF_WHILE_READING`）、TLS 正常关闭（`ssl.SSLZeroReturnError`）、写入时管道断开（`BrokenPipeError`），以及代理隧道阶段对端无响应关闭（此阶段的 `http.client.RemoteDisconnected` 属于本类）。

未列出的情况默认不重试，包括：

- 读超时（已连上但等响应超时）
- 其他 5xx（如 501、520–524）
- 不表示过载的 2xx 错误对象
- 连接被拒绝
- 域名解析失败
- 证书校验失败及其他确定性的 TLS 错误（握手告警、协议版本不符等，上文连接类失败的第 3 类除外）
- 请求发送完成之后、收到任何响应字节之前，对端不发重置而关闭（`http.client.RemoteDisconnected`，包括 HTTPS 下 TLS 截断被读成空响应的情形）
- 已开始收到响应字节之后，对端不发重置而关闭，导致响应不完整（如 `http.client.IncompleteRead`；此阶段收到对端重置或连接被中止，仍属上文连接类失败的第 2 类）

要扩大范围先改本文。不得为了重试而省略或去掉 temperature 0，各次尝试之间不得改变请求体。

退避固定，不使用 `Retry-After`，响应带了该头也一样。第一次失败之后按固定序列等待 2 秒、5 秒、15 秒、30 秒、60 秒、120 秒，此后每次等待 300 秒。HTTP 类失败与连接类失败共用这一条序列和同一个序号，按本步中失败的先后计数，不因失败种类更换而从头计数，也不为连接类失败另设重试预算。重试次数不再以 3 次为上限。过载等待不计入该题的 `item_timeout_s`（120 秒）。一次失败的可重试尝试，从发出请求到该次尝试返回（收到错误响应，或发生第 5.2 节所列的连接类失败）的墙钟，以及其后的退避等待，都不计入这 120 秒。成功调用的耗时照常计入 `item_timeout_s`，不计入过载等待。预抓取仍不计入这 120 秒。这 120 秒只衡量智能体加上正常模型响应的时间，网关故障不得记成该题的单题超时（`no_answer`，详情 `timeout`）。计入的 `item_timeout_s` 用尽时，该题仍是单题超时（`no_answer`，详情 `timeout`），运行继续，不是退出码 3。因该题墙钟不足而停止适配器重试的情形不再存在。计入的 `item_timeout_s` 用尽时，若仍有一次适配器尝试在途，运行器等该次尝试返回后再判定：若它是可重试失败，其耗时按过载等待处理，不计入，该题按本节的退避与上限规则继续；若它成功返回，或在计入时间用尽之后才发生读超时，其耗时计入，该题为单题超时（`no_answer`，详情 `timeout`），丢弃该次回复，运行继续，不是退出码 3。计入时间用尽之前发生的读超时，仍按上文不重试，退出码为 3。

过载等待另有两个累计上限，口径与上一段相同。单步（一次模型往返，即一次适配器调用及其全部重试）累计 1800 秒（30 分钟），对应 `limits` 键 `adapter_retry_wait_step_s`。整次运行（该进程内全部题目与步骤）累计 14400 秒（4 小时），对应 `limits` 键 `adapter_retry_wait_run_s`。若已累计的过载等待加上下一次退避会超过任一上限，则不再等待，也不开始下一次尝试。每次失败尝试返回后，把它的耗时计入累计；累计已超过任一上限即停止。这里的超过指严格大于，累计恰好等于上限时仍可继续。上述停止按超过上限处理，进程是运行器错误：退出码为 3，`official` 为 `false`，`complete` 为 `false`，不更新 `runs/LATEST`。这不是单题超时，也不是记分的 `no_answer`。

每次尝试都记入轨迹，写出尝试次数、错误或状态、该次尝试的时间戳，以及该题累计过载等待时间，供审计。题目正常结束时，记录写在 `report.json` 该题条目的 `adapter_retries` 中。退出码为 3 时，出错那道题没有题目条目，该步每一次尝试的逐次记录（尝试次数、状态、已脱敏的错误、时间戳、累计等待）随运行器错误输出。失败且没有模型输出的尝试不得追加到发给模型的对话历史，也不另计步：重试发生在同一步之内。运行已经开始之后，若超过任一过载等待上限，或发生不可重试的适配器错误，进程是运行器错误：退出码为 3，`official` 为 `false`，`complete` 为 `false`，不更新 `runs/LATEST`。已经开始的题目仍可写出报告，与当前运行中途适配器失败的行为一致。这与缺少 `OPENAI_API_KEY` 或 `TOOL_AGENT_EVAL_MODEL` 不同：后者仍不得创建 run 目录。

v1 的题目按顺序逐题执行，不并行，以免同时压向同一公开主机，也便于阅读轨迹。

### 5.3 通过条件

应计算字段只指 `answer_fields` 里 `computed` 为 `true` 的字段。省略 `computed` 等于 `false`。整数或小数字段不会因为类型就变成应计算字段。`ex-udhr-articles` 的 `article_count` 是整数且 `computed` 为 `false`，本题也不允许 `calculate`，因此正确的抽取、引用和最终答案可以通过，不必也不准调用 `calculate`。

同一字段名若同时出现在 `gold.extracted` 与 `gold.answer`，两处的值必须相等，并且该字段的 `computed` 必须为 `false`。`computed` 为 `true` 的字段名不得出现在 `gold.extracted`。`calculate` 只按十进制结果计分。`100*2` 与 `200*1` 的结果相同，都算一次成功计算。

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
2. 至少一次 `fetch_url` 的 `error` 属于环境失败，且该题没有任何一次成功的 `fetch_url` → `tool_error`。这些环境失败里若有 `snapshot_missing` 或 `snapshot_mismatch`，详情为 `incomplete_snapshot`，否则为 `fetch_failed`。`network_error` 也用 `fetch_failed`，不新增详情码。`invalid_arguments` 与 `url_not_allowed` 不参与本步，也不能单独造成 `tool_error`。
3. 没有结构合法的 `final` → `no_answer`。若该题超时，详情为 `timeout`；否则若曾经提交过无法通过结构校验的 `final`，详情为 `schema_invalid`。
4. `gold.extracted` 存在、`extracted_complete` 为 `false`、且 `value_score` 低于阈值 → `extraction_miss`。
5. 本节里「与 `gold` 不相等」指该字段没有通过本题 `scoring` 的比较。同时满足以下三点时，才在本步判定计算：`calculate` 属于 `require_tools`，`extracted_complete` 为 `true`，且至少一个应计算字段的最终值与 `gold` 不相等。若这些不相等的应计算字段中，存在一个字段没有任何成功 `calculate` 的 `result` 等于它的 `gold`，则类型为 `calculation_error`。一次成功的 `calculate` 都没有时，详情为 `no_calculate_call`，否则为 `bad_calculate_result`。若每个不相等的应计算字段其实都已有一次计算结果等于 `gold`，本步不命中，继续向下判断。没有应计算字段时，本步不命中。
6. `value_score` 达到阈值且引用不成立 → `missing_citation`。若模型提交过引用但证据不在文本中，详情为 `evidence_not_in_source`。
7. 其余 → `wrong_answer`。详情按下面的顺序选取，都不符合则为 `null`。每个与 `gold` 不相等的应计算字段都有一次成功 `calculate` 结果等于该字段的 `gold`，且至少有一个这样的字段：`final_field_mismatch`。否则若规定工具没有全部成功调用：`missing_required_tool`。

`detail_code` 只使用这些值：`timeout`、`fetch_failed`、`incomplete_snapshot`、`schema_invalid`、`no_calculate_call`、`bad_calculate_result`、`evidence_not_in_source`、`missing_required_tool`、`final_field_mismatch`。没有更具体的详情时为 `null`。

通过的题目 `failure_type` 与 `detail_code` 都为 `null`。分类计数只计 `failure_type`。未通过题数等于七类计数之和。

每题同时记录信号，供阅读，不替代主类型：

| 信号 | 含义 |
| --- | --- |
| `disallowed_calls` | 不允许的工具调用次数 |
| `fetch_errors` | `fetch_url` 环境失败的次数。参数错误不计入 |
| `timeout` | 是否因计入的 `item_timeout_s` 模型循环墙钟用尽而结束。不含过载等待 |
| `extracted_complete` | `true`、`false` 或 `null` |
| `citation_ok` | 引用是否成立 |
| `required_tools_ok` | 规定工具是否都有成功调用 |
| `value_score` | 0 到 1 |

## 6. 评测集

字段、评分方法和加载器拒绝条件以 `docs/EVAL_SPEC.md` 为准。这里固定产品要求：

- 每题有 `id`、`question`、`allowed_tools`、`gold`、`scoring`，以及带 `computed` 的 `answer_fields`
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
- `--replay <run_id>`：不访问网络。`fetch_url` 只读该次运行所指向的预抓取快照。未同时给出 `--baseline` 时，对比对象就是被回放的那次运行。要得到可归因对比，就这样调用，不要再给一个不同的 `--baseline`
- 调试时可加单题过滤

官方运行必须同时满足：套件路径是 `eval/frozen/v<version>.yaml`，`frozen` 为 `true`，命令行没有单题过滤，且每一题都执行。套件文件本身校验失败时退出码为 2，不写报告。路径、`frozen` 或单题过滤不满足官方条件，但套件文件校验已经通过时，不拒绝进程：照常跑完，报告写 `official: false`，退出码仍按本节的 0 或 3，不更新 `runs/LATEST`，并使用第 7.4 节的非官方句子。开发集属于这一种。

无参数的官方运行在 `runs/LATEST` 指向同套件字节的完整报告时自动对比；没有可对比对象时，报告里的对比状态为 `no_previous_run`。这次自动对比若本次是 live 抓取，`invalid_reason` 为 `live_network`，不能当作可归因对比。

退出码：

| 码 | 含义 |
| --- | --- |
| 0 | 每题都有结果，报告已写完。成功率低，或该次是 `official: false`，也使用 0 |
| 2 | 套件校验失败，不写报告 |
| 3 | 配置或运行器错误，例如缺少模型环境变量，或运行开始后适配器或传输失败（超过任一过载等待上限，即可重试失败未能恢复；或该错误不可重试）。不更新 `runs/LATEST` |

单题超时是该题的 `no_answer`，不是退出码 3。单题超时只指计入的 `item_timeout_s` 用尽，不含过载等待。超过单步或整次运行的过载等待上限是运行器错误：退出码为 3，`official` 为 `false`，`complete` 为 `false`，不更新 `runs/LATEST`。这不是单题超时，也不是记分的 `no_answer`。

### 7.2 运行编号与快照

`run_id` 形如 `20270108T010203Z-1.0.0-a1b2c3d4`：开始时刻的 UTC 时间、套件版本、8 位十六进制随机后缀。已存在的运行目录不得覆盖。

目录：

```text
runs/<run_id>/report.json
runs/<run_id>/report.md
runs/<run_id>/manifest.json
runs/<run_id>/snapshots/<content_hash>
```

在该题的模型循环之前，运行器自己预抓取本题每一个 `source_urls`，每个 URL 一次。预抓取不占 8 步，也不计入 120 秒。失败的预抓取同样写入 manifest，记下 `ok: false` 与环境 `error`，不写正文。成功的预抓取把字节放进 `snapshots/<content_hash>`。

同一题、同一 `requested_url` 只有这一条预抓取记录。模型再次调用 `fetch_url` 时返回同一条，不新抓，也不另存一份快照。同一 URL 出现在不同题目里时，各题各有一条记录；正文哈希相同时可以共用同一个 `snapshots/<content_hash>` 文件。

`manifest.json` 的每条记录包含 `item_id`、`requested_url`、`ok`、`error`、`final_url`、`content_type`、`content_hash`、`byte_length`、`truncated`。`content_type` 是最终响应 `Content-Type` 头的原始值，含参数；没有该头，或根本没有响应时为 `null`。`content_hash` 在失败时为 `null`。快照正文留在产生预抓取的那次运行目录里，不提交进 git。`report.json` 记录哈希与不超过 400 字的证据引文，不嵌入页面正文。

回放用保存的字节和这条记录里的 `content_type` 重建 `text`，步骤与 live 的第 4.1 节相同。`fetch_url` 返回的 `content_type` 也是这个值。

每次运行都在报告里写 `snapshot_source_run_id`：

- live 运行的 `snapshot_source_run_id` 等于自己的 `run_id`，`replay_of` 为 `null`
- `--replay <run_id>` 不访问网络。它的 `replay_of` 是命令行上的那次运行。它的 `snapshot_source_run_id` 抄被回放运行报告里的 `snapshot_source_run_id`，因此链式回放仍然读到最初那次 live 预抓取的正文
- 回放运行自己可以不复制正文。它的 `manifest.json` 抄来源记录，并写明 `snapshot_source_run_id`。下一次再回放这次运行时，按这个字段找到正文目录

回放时，某题的某个 `source_urls` 在来源 manifest 里没有记录，或成功记录的正文丢失，则模型的 `fetch_url` 得到 `snapshot_missing`。正文哈希与记录不一致时得到 `snapshot_mismatch`。已记录的环境失败按原 `error` 返回，用来复现「当时没有取到页面」，这不是快照缺失。

实现必须忽略 `runs/*/snapshots/` 与 `.env`。提交进 git 的评测证据是官方运行的 `report.json`、`report.md`，以及 `docs/ITERATION_LOG.md`。

`runs/LATEST` 是一行 `run_id`。只有 `official: true` 且 `complete: true` 的运行在报告写完后更新它。

### 7.3 `report.json`

下面是格式样例，说明字段。`suite_id`、版本、题量、得分、哈希、`run_id` 和模型名都是占位符，不是某次真实运行，也不能写入迭代记录。`items` 在真实报告中每题一条。样例里的 `mode` 是 `replay`，且 `replay_of` 与 `baseline_run_id` 相同，所以 `agent_delta_valid` 才能为 `true`。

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
  "snapshot_source_run_id": "20270107T080000Z-1.0.0-00112233",
  "started_at": "2027-01-08T01:02:03Z",
  "finished_at": "2027-01-08T01:20:00Z",
  "model": "adapter-model-id",
  "temperature": 0,
  "limits": {"max_steps": 8, "item_timeout_s": 120, "fetch_timeout_s": 20, "max_body_bytes": 2000000, "model_text_chars": 32000, "adapter_retry_wait_step_s": 1800, "adapter_retry_wait_run_s": 14400},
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
| `suite_version_mismatch` | 找到基线，但版本字符串或套件哈希不同。这两种情况共用这一个 `status`，再用下面的 `invalid_reason` 区分，不另设状态 |

`agent_delta_valid` 仅在下列条件全部成立时为 `true`：

- `status` 为 `compared`
- 本次 `mode` 为 `replay`，且 `replay_of` 等于 `baseline_run_id`
- `snapshot_source_run_id` 能找到预抓取正文
- 套件里每题的每个 `source_urls` 在来源 manifest 里都有恰好一条记录
- 没有发生 `snapshot_missing` 或 `snapshot_mismatch`

记录在案的环境失败（例如当时的 `timeout`）不破坏上面最后一条。`agent_delta_valid` 为 `true` 时 `invalid_reason` 为 `null`。否则按下面的顺序只取第一条：

1. 没有基线：`status` 为 `no_previous_run`，`invalid_reason` 为 `null`。
2. 版本字符串不同：`invalid_reason` 为 `suite_version_mismatch`。
3. 版本字符串相同但套件哈希不同：`invalid_reason` 为 `suite_hash_mismatch`。
4. 本次 `mode` 为 `live`：`invalid_reason` 为 `live_network`。这只表示本次是 live 抓取。
5. 本次是 `replay`，但 `replay_of` 不等于 `baseline_run_id`：`invalid_reason` 为 `replay_baseline_mismatch`。
6. 其余快照不完整：`invalid_reason` 为 `incomplete_snapshot`。

`invalid_reason` 只使用 `null`、`live_network`、`replay_baseline_mismatch`、`incomplete_snapshot`、`suite_version_mismatch`、`suite_hash_mismatch`。

`success_rate_delta` = 本次成功率减基线成功率，只在 `status` 为 `compared` 时填写，否则为 `null`。套件不一致时不计算差值，`newly_passed` 与 `newly_failed` 为空数组。套件一致时，`newly_passed` 是基线未通过且本次通过的题号，`newly_failed` 相反。`taxonomy_delta` 七个键齐全，值为本次计数减基线计数；无法对比时每个值为 `null`。

`items` 每题必含：`id`、`pass`、`value_score`、`failure_type`、`detail_code`、`signals`、`final_fields`、`citations`（`url`、`evidence`、`field`）、`tool_calls`（`step`、`name`、`ok`、`error`）、`content_hashes`（`url`、`content_hash`、`truncated`）。`tool_calls` 与报告都不包含页面正文。

### 7.4 `report.md` 与锁定用语

报告使用下面的标题和句子。文案若要改字，先改本节。

样例里的套件名、题量和得分都是占位符。模式是 `replay`，对比节才能使用可归因句子。`live` 运行不得使用那一句。

```markdown
# 评测报告

- 套件：{suite_id} {suite_version}
- 运行：{run_id}
- 模式：replay
- 模型：{model}
- 官方运行：是

## 成功率

{n_passed}/{n_total}（{success_rate}）

## 平均分

{mean_value_score}

## 失败类型

| 失败类型 | 题数 |
| --- | ---: |
| 没有可评分的最终答案（no_answer） | {count} |
| 公开页面或 API 没有取到（tool_error） | {count} |
| 调用了本题不允许的工具（disallowed_tool） | {count} |
| 页面已取到，输入字段没抽对（extraction_miss） | {count} |
| 输入抽对了，计算结果不对（calculation_error） | {count} |
| 答案值通过，引用不成立（missing_citation） | {count} |
| 其余答错或未走完规定工具（wrong_answer） | {count} |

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
| `replay_baseline_mismatch` | 这次回放的不是对比基线那一次运行，不把分数差归因于智能体。 |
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

评分器读取 `gold`。智能体循环不读取 `gold`。评分器是纯函数：输入为题目、最终字段、工具轨迹，输出为得分、是否通过、失败类型和信号；评分时不访问网络、不调用模型。运行器在模型循环之前预抓取该题全部 `source_urls` 并写入快照；模型的 `fetch_url` 只读取这条记录。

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

1. 工具只有 `fetch_url`、`extract_fields`、`calculate`、`cite`，行为符合第 4 节，并包含第 4.1 节的 HTML 表格夹具，以及同一份字节加同一条 manifest 记录在 live 与 replay 得到相同 `text` 的夹具。
2. `eval/frozen/v1.0.0.yaml` 通过加载器，题量在 12–20，目标 20。每题含第 6 节要求的字段，且题干不含 `gold`。
3. 系统提示与每题用户消息不含 `gold`，也不按题号分支。
4. 命令 `python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml` 写出 `report.json` 与 `report.md`，其中有总成功率、七类失败计数，以及 `comparison`。首次运行为 `no_previous_run`。
5. 评分器夹具在不访问网络、不调用模型时，覆盖通过和 7 类失败，结果与第 5 节的手算判定一致。
6. 至少一条 `baseline`，以及一条 `agent_change` 且 `agent_delta_valid` 为 `true`。两条的 `suite_sha256` 相同。后一条的 `mode` 为 `replay`，`replay_of` 等于基线 `run_id`，`snapshot_source_run_id` 指向该基线，且基线 manifest 含每题全部 `source_urls`。
7. 报告中的中文标题和对比句与第 7.4 节一致。
8. 仓库中的官方证据不包含页面快照正文和密钥。
9. 验收过程没有访谈、试玩或人工打分环节。结论来自上述报告和夹具。
10. 图形界面若存在，只读取 `report.json`，且不是官方运行的必经步骤。没有图形界面也通过本条。

## 11. 里程碑

日期均为 GMT+8。完成定义是该日结束时可以检查的产物。M3 的 2026-12-23 是截止日期，允许提前完成；完成不取决于该日的第二次 `gold` 核对，见第 3 节。M6 的内部目标是 2027-01-14 18:00。硬截止是 2027-01-15 12:00，此后按第 3 节只修缺陷。

| 里程碑 | 日期 | 完成定义 |
| --- | --- | --- |
| M0 需求入仓 | 2026-12-02 | `README.md`、`docs/REQUIREMENTS.md`、`docs/EVAL_SPEC.md`、`docs/ROLES.md` 进入默认分支 |
| M1 工具与评分器 | 2026-12-09 | 四个工具可用；评分器夹具覆盖通过和 7 类失败；HTML 表格夹具证明相邻单元格不会粘成 `6378.1376356.752`；同一份字节加同一条 manifest 记录在 live 与 replay 得到相同 `text`；夹具不访问网络、不调用模型 |
| M2 智能体回路 | 2026-12-16 | 开发集至少 2 题在 live 模式下跑完并得到结构合法的 `final`。此时冻结集可以尚未写满 |
| M3 冻结 v1 | 2026-12-23 | 截止日期，允许提前完成。`eval/frozen/v1.0.0.yaml` 通过加载器，题量 20。预批准收缩未使用。`gold` 已于 2026-12-01（GMT+8）重开各题 `source_urls` 核对并钉住。不要求在 2026-12-23 再核对一次，M4 不因此等待该日 |
| M4 一条命令与报告 | 2026-12-30 | 第 7.1 节的命令对冻结集写出两份报告。尚无历史时，对比状态为 `no_previous_run`，并使用锁定句子 |
| M5 基线与一次迭代 | 2027-01-08 | 一次完整 live 官方运行成为基线，其 manifest 含每题全部 `source_urls`（含失败记录）；一次智能体改动用 `--replay <该基线>` 回放，且 `replay_of` 等于该基线；迭代记录中有对应的 `baseline` 与可归因 `agent_change` |
| M6 验收 | 2027-01-14 18:00 | 第 10 节每条都在迭代记录的「验收」节对应到报告路径或测试名。硬截止 2027-01-15 12:00 |

M4 完成时，`report.md` 就是 v1 的阅读界面。前端页面不是任一里程碑的完成条件。分工见 `docs/ROLES.md`。
