# tool-agent-eval

**工具型智能体评测 · Python 3.11+ · 命令行**

智能体能查到网页，也能算出数字。改了一行提示之后，怎样确认它解决了原来的问题？这个项目把每道题看到的网页保存在本地。对同一批网页重新调用模型，就能逐题比较答案、工具调用和失败原因。

[查看完整实验与验收](docs/ITERATION_LOG.md) · [评测规格](docs/EVAL_SPEC.md) · [实现需求](docs/REQUIREMENTS.md)

| 运行 | 改动 | 通过 | 证据 |
| --- | --- | ---: | --- |
| 现场基线 `8df2f02` | 固定 20 题并保存网页 | 19 / 20 | [报告](runs/20261227T151954Z-1.0.0-b6b7b223/report.md) · [JSON](runs/20261227T151954Z-1.0.0-b6b7b223/report.json) |
| 第一次回放 `a60b885` | [一行提示](tool_agent_eval/system_prompt.txt)要求单独复制完整数值 | 20 / 20 | [报告](runs/20261227T152515Z-1.0.0-98ee9713/report.md) · [JSON](runs/20261227T152515Z-1.0.0-98ee9713/report.json) |
| 第二次回放 `11b02ac` | [抽取工具](tool_agent_eval/tools.py)拒绝只截取连续数字中的一段作证据 | 20 / 20 | [报告](runs/20261227T154749Z-1.0.0-9b1c2b33/report.md) · [JSON](runs/20261227T154749Z-1.0.0-9b1c2b33/report.json) |

三轮都使用 `deepseek-flash`、同一接口、温度 0 和相同的[冻结套件](eval/frozen/v1.0.0.yaml)。版本 `1.0.0` 的题目、来源与标准答案于 2026-12-01（GMT+8）核对冻结。上表记录的是各次运行时的成绩。后续维护只做了离线检查。

## 先复核已有结果

在仓库根目录、独立的 Python 环境中运行。安装依赖可能访问软件包仓库。两条测试命令均无需 API 密钥，不调用模型。

```console
python -m pip install -e ".[test]"
python -m pytest -q -s -rs tests/test_v1_evidence.py
python -m pytest
```

第二条命令会输出三次正式运行的编号和成绩。[证据测试](tests/test_v1_evidence.py)按冻结题逐题重算答案值的得分，并核对调用摘要、报告用语和前后差异。原始网页与清单不入仓，干净副本会跳过一项本地存档核验。在原工作区，20 条来源记录对应 17 份去重正文，三轮共 107 条引文能在模型看到的文本中定位。

## 一道题的变化

火星公转周期题在基线里没有得到可评分的最终答案。先查 [`report.json`](runs/20261227T151954Z-1.0.0-b6b7b223/report.json) 中的 `nasa-mars-sidereal-orbit`，再对照[第一次回放](runs/20261227T152515Z-1.0.0-98ee9713/report.json)。

| 轨迹 | 第 1 步 | 后续调用 | 结果 |
| --- | --- | --- | --- |
| 现场基线 | 抓取成功 | 第 2 至 8 步的抽取证据均被拒绝 | 用完步数，`no_answer` |
| 第一次回放 | 读取同一页 | 第 2、3 步被拒绝，第 4 步抽取成功，第 5 步引用成功 | 提交最终答案并通过 |

独立表格样例显示，引用一整行做抽取证据时，两个相邻数字可能在移除分隔符后合为一串。提示只改变抽取证据的选取方式，引用仍可保留上下文。失败调用的原始参数没有进入公开报告，每次拒绝的原因无法逐一还原。

第二次回放增加了数值边界检查。从连续数字 12340 中单独截取 340 会被拒绝。但带逗号的 12,340 仍可能被拆开。负号与列间空格也需要结合原文核验。

**结论边界**　多通过 1 题相当于提高 5 个百分点。第二次回放分数持平，抽取证据被拒次数从 12 增至 13。单组 20 题无法证明泛化能力或长期稳定性。V1 核对计算结果和引用原文，无法保证推导使用了正确的输入。可运行[对应的反例与对照](tests/test_runner.py)。

```console
python -m pytest -q tests/test_runner.py -k test_v1_result_checks_do_not_prove_the_derivation
```

## 工作流程

```mermaid
flowchart LR
  S[冻结题目] --> V[加载器]
  V -->|公开字段| A[模型]
  V -->|标准答案与规则| G[评分器]
  A -->|调用| T[四个工具]
  T -->|返回结果| A
  B[现场预抓取或本地快照] -->|仅 fetch_url 读取| T
  T -->|调用轨迹| G
  A -->|最终字段| G
  G --> O[报告与逐题差异]
```

- [加载器](tool_agent_eval/suite.py)核对套件。模型只接收问题、来源 URL、允许的工具和答案字段描述。
- [运行器](tool_agent_eval/runner.py)按题预抓取。相同内容按 SHA-256 保存一份，回放沿用最初的网页字节与 Content-Type。正文不写入报告。
- [工具层](tool_agent_eval/tools.py)只提供四种操作。用 `fetch_url` 读取来源，`extract_fields` 核对抽取值，`calculate` 计算十进制表达式，`cite` 登记原文引用。
- [适配器](tool_agent_eval/openai_chat.py)处理兼容 Chat Completions 的函数调用。单题最多 8 次往返、计时 120 秒。可重试失败及退避另行计时，单步最多 1,800 秒，全程最多 14,400 秒。
- [评分器](tool_agent_eval/grader.py)对照答案值、规定工具、引用与计算条件判定。[报告模块](tool_agent_eval/report.py)给出成功率、七类失败计数和逐题变化。

## 发起新的真实评测

**现场运行和回放都会调用模型，可能收费。** 确认接口支持函数调用和 `temperature=0`，设置预算后再执行。密钥请在本机环境变量中配置，勿写入代码或提交到 Git。

| 环境变量 | 用途 |
| --- | --- |
| `TOOL_AGENT_EVAL_MODEL` | 必填。写入报告的模型标识 |
| `OPENAI_API_KEY` | 必填。所选接口的凭据，只从环境变量读取 |
| `OPENAI_BASE_URL` | 兼容接口的地址。留空时使用 `https://api.openai.com/v1`，使用其他供应商时请核对目标地址 |

唯一评测入口为 `python -m tool_agent_eval.runner`。开发集只用于冒烟检查。执行第二条命令才会发起冻结集的全量现场运行。

```console
python -m tool_agent_eval.runner --suite eval/dev/m2-smoke.yaml
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml
```

| 选项 | 在同一入口追加 |
| --- | --- |
| `--replay RUN_ID` | 用真实的本机运行编号替换 `RUN_ID`。读取已保存的网页，对比对象默认是被回放的那次运行。公开报告缺少原始快照，无法单独执行回放 |
| `--baseline runs/RUN_ID/report.json` | 指定对比报告。要做单变量回放，直接用上面的 `--replay` 即可 |
| `--item ITEM_ID` | 单题调试，可重复指定。报告为非官方 |

退出码 0 表示已执行完所选题目，2 表示套件校验失败，3 表示配置或运行器出错。运行产物位于 `runs/<run_id>/`。只有完整官方运行才更新 `runs/LATEST`。验收时同时核对前后两份报告的 `official`、`complete`、20 个题号、套件哈希、回放关系与清单完整性。具体判定见[需求第 7 节](docs/REQUIREMENTS.md)。

提交证据时只选脱敏的正式 `report.json`、`report.md` 和迭代记录。请将 `.env`、原始网页、清单、私有日志和开发运行留在本机。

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
