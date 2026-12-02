# tool-agent-eval

tool-agent-eval 度量一个工具型智能体能否完成可核验的多步公开信息任务。智能体读取公开网页或公开 API，抽出结构化字段，进行计算，并在答案中引用取到的来源。仓库要交付的是可重复的测量：冻结评测集、一条命令、成功率、失败类型，以及智能体改动前后的分数。

## 问题

提示词或工具改动之后，单次演示看不出成功率是否变化，也分不清新增失败属于哪一类。访谈和试玩没有固定样本，不能在同一次改动上按同一标准重跑。

## v1 交付

v1 在 2027-01-15 12:00（GMT+8）之前交出可复核的原型和评测证据：

- 四个工具：`fetch_url`、`extract_fields`、`calculate`、`cite`
- 版本化冻结评测集。每题包含任务编号、问题、允许的工具、标准答案或评分细则、评分方法
- 一条命令跑完冻结集，写出总成功率、失败类型，并在已有上一次官方运行时写出对比
- 迭代记录：改了什么，分数如何变化

v1 的正式冻结集是 `eval/frozen/v1.0.0.yaml`（套件 `frozen-v1`，版本 `1.0.0`，20 题）。`gold` 钉在 2026-12-01（GMT+8）对照各题 `source_urls` 现场页面核对的值上。版本内题目、来源 URL 与 `gold` 不变。不要求在 2026-12-23 再核对一次。

v1 的界面是命令行和报告文件。结论只来自运行器输出，不招募受访对象。

## 运行评测

官方全量运行：

```bash
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml
```

这是唯一评测入口。对比和回放是同一条命令的参数，不是第二个程序：

- `--baseline runs/<run_id>/report.json`：指定对比对象
- `--replay <run_id>`：不访问网络，`fetch_url` 只读该次运行所指向的预抓取快照。未同时给出 `--baseline` 时，对比对象就是被回放的那次运行。要得到可归因对比，就这样调用，不要再给一个不同的 `--baseline`
- `--item <id>`：调试用单题过滤，可重复。加了它的运行不是官方运行

运行前用环境变量配置模型与密钥（现场运行和回放运行都需要）：

| 环境变量 | 说明 |
| --- | --- |
| `TOOL_AGENT_EVAL_MODEL` | 必填。模型标识，原样写入报告的 `model` |
| `OPENAI_API_KEY` | 必填。生产适配器（OpenAI 兼容 Chat Completions）的密钥，只从这个环境变量读取，不写入仓库、报告或轨迹 |
| `OPENAI_BASE_URL` | 可选。OpenAI 兼容接口地址；未设置或为空时使用官方默认地址 `https://api.openai.com/v1` |

缺少 `TOOL_AGENT_EVAL_MODEL` 或 `OPENAI_API_KEY` 时退出码为 3，不创建运行目录。每次运行写出 `runs/<run_id>/report.json` 与 `runs/<run_id>/report.md`；只有官方且完整的运行更新 `runs/LATEST`。退出码与判定规则见 [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) 第 7 节。`.env` 与 `runs/*/snapshots/` 不提交进 git。

## 失败类型

报告里的失败类型只使用下列锁定译名，不得改成第 7.4 节以外的说法。下表按报告中的排列顺序列出，不是判定顺序。含义以 [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) 第 5.4 节与第 7.4 节为准。

| 失败类型 | 代码 |
| --- | --- |
| 没有可评分的最终答案 | no_answer |
| 公开页面或 API 没有取到 | tool_error |
| 调用了本题不允许的工具 | disallowed_tool |
| 页面已取到，输入字段没抽对 | extraction_miss |
| 输入抽对了，计算结果不对 | calculation_error |
| 答案值通过，引用不成立 | missing_citation |
| 其余答错或未走完规定工具 | wrong_answer |

## 报告用语

`report.md` 的标题和对比句以 [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) 第 7.4 节为准。文案若要改字，先改那一节。锁定标题为：评测报告、成功率、平均分、失败类型、与上一次运行对比、逐题结果。官方运行写「是」，否则写「否」。模式写 `live` 或 `replay`。非官方运行在标题下增加一句：`非官方运行，不能写入迭代记录。`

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

## 怎么读

1. 本文说明项目、问题、v1 交付、失败类型、报告用语和文档顺序。
2. [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) 是实现需求，包含范围、工具、智能体行为、运行器、报告、迭代记录、架构、验收和里程碑。
3. [docs/EVAL_SPEC.md](docs/EVAL_SPEC.md) 是评测文件的字段模式，并给出 5 道示例。示例不是冻结集。
4. [docs/ROLES.md](docs/ROLES.md) 划分方案设计与文案、工程协同与后端、开发与前端。范围未写明时停止，等项目经理更新需求。

实现遵循 `docs/REQUIREMENTS.md`。评测文件的字段、枚举和加载校验以 `docs/EVAL_SPEC.md` 为准。两处不一致时停止实现，等项目经理改文档。
