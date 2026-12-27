# V1 迭代记录

三轮均在同一套 20 题上完成。先用现场抓取建立基线，再复用这批网页，每次只改一个变量。点击分数查看运行器生成的报告。

| 运行 | 当时的代码 | 通过题数 | 与上一轮相比 |
| --- | --- | --- | --- |
| 现场基线 | `8df2f02` | [19/20](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md) | 1 题没有可评分的最终答案 |
| 改动一行通用提示后回放 | `a60b885` | [20/20](../runs/20261227T152515Z-1.0.0-98ee9713/report.md) | 1 题转为通过，成功率增加 5 个百分点 |
| 收紧数值证据边界后回放 | `11b02ac` | [20/20](../runs/20261227T154749Z-1.0.0-9b1c2b33/report.md) | 成功率持平，抽取证据多被拒绝 1 次 |

**离线复核**　安装测试依赖后运行 `python -m pytest -q -s -rs tests/test_v1_evidence.py`，可直接看到核对过的运行编号和成绩。此命令不需要密钥。真实 `--replay` 会再次请求模型，可能产生费用。

## 2026-12-27 — 首次官方全量运行

- entry_type: baseline
- suite: frozen-v1 1.0.0
- suite_sha256: sha256:21bef0f6e9d027d9d17263890f572f1ec05d0ec3a52f7fdc5ac1a9bca8e94581
- change: 首次全量运行
- mode: live
- replay_of:
- before_run_id:
- before_success_rate:
- before_passed:
- after_run_id: 20261227T151954Z-1.0.0-b6b7b223
- after_success_rate: 0.95
- after_passed: 19
- after_total: 20
- agent_delta_valid: false
- invalid_reason:
- newly_passed: []
- newly_failed: []
- taxonomy_delta:
- notes: 没有上一次官方运行。题目和标准答案于 2026-12-01（GMT+8）核对冻结。本次版本为 `8df2f02`，退出码 0，`official=true`、`complete=true`，对比状态为 `no_previous_run`。

[基线 JSON](../runs/20261227T151954Z-1.0.0-b6b7b223/report.json) · [基线报告](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md)

命令在仓库根目录执行，模型为 `deepseek-flash`，DeepSeek 官方 Chat Completions 接口，关闭思考模式，`temperature=0`。本地清单覆盖 20 题的 20 条来源，全部抓取成功，共 17 份去重正文。清单与正文留在本机。

```console
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml
```

唯一失败是 `nasa-mars-sidereal-orbit` 的 `no_answer`。第 1 步抓取成功，第 2 至 8 步 `extract_fields` 均返回 `evidence_rejected`，没有提交合法最终答案，未超时。其余 6 类失败均为 0。全卷有 8 题共出现 22 次抽取证据被拒，其中 7 题最终通过。

## 2026-12-27 — 单独截取完整数值作为抽取证据

- entry_type: agent_change
- suite: frozen-v1 1.0.0
- suite_sha256: sha256:21bef0f6e9d027d9d17263890f572f1ec05d0ec3a52f7fdc5ac1a9bca8e94581
- change: `a60b885` 仅在 `tool_agent_eval/system_prompt.txt` 增加一条通用指令。整数和小数的抽取证据只复制原文中的完整数值，保留符号、小数部分和内部的分组分隔符，排除标签、单位和相邻数字。引用要求不变。
- mode: replay
- replay_of: 20261227T151954Z-1.0.0-b6b7b223
- before_run_id: 20261227T151954Z-1.0.0-b6b7b223
- before_success_rate: 0.95
- before_passed: 19
- after_run_id: 20261227T152515Z-1.0.0-98ee9713
- after_success_rate: 1.0
- after_passed: 20
- after_total: 20
- agent_delta_valid: true
- invalid_reason:
- newly_passed: ["nasa-mars-sidereal-orbit"]
- newly_failed: []
- taxonomy_delta: {"no_answer": -1, "tool_error": 0, "disallowed_tool": 0, "extraction_miss": 0, "calculation_error": 0, "missing_citation": 0, "wrong_answer": 0}
- notes: 退出码 0，`comparison.status=compared`，成功率增加 0.05（5 个百分点），平均分从 0.95 变为 1.0。七类失败在回放中均为 0。

[回放 JSON](../runs/20261227T152515Z-1.0.0-98ee9713/report.json) · [回放报告](../runs/20261227T152515Z-1.0.0-98ee9713/report.md)

```console
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml --replay 20261227T151954Z-1.0.0-b6b7b223
```

**依据与局限**　在独立构造的双列表格中，相邻数字之间的空格会在数值核验时被移除。整行作为抽取证据时触发了 `evidence_rejected`，仅取完整目标数字就能通过，引用仍可使用整行。报告不保存失败调用的原始参数，因此不能确认每次被拒的原因。没有根据标准答案调整提示。

回放中，原先未作答的题在两次证据被拒后于第 4 步抽取成功，随后完成引用和作答。两轮各有 8 题遇到证据拒绝，次数从 22 次降至 12 次。这些是工具调用记录，每题的最终失败类型按评分器判定。样本只包含同一套 20 题的一对运行，模型标识未锁定服务端权重，结果不能保证在其他题目或未来运行中重复。

**对比核验**　基线代码为 `8df2f02`，`0455b06` 仅记录基线证据，`a60b885` 只增加一行提示。前后均使用 `deepseek-flash`、同一 DeepSeek 官方接口、关闭思考模式、`temperature=0` 及相同运行上限。工具、评分器、评测集字节和报告格式不变。两轮均满足退出码 0、`official=true`、`complete=true` 和 `n_total=20`，逐题编号与冻结集一致。单题或中断运行即使出现 `agent_delta_valid=true` 也不纳入验收。

回放的 `replay_of`、`snapshot_source_run_id` 和 `comparison.baseline_run_id` 均为 `20261227T151954Z-1.0.0-b6b7b223`。两份清单的 20 条记录逐条一致。逐条复核了基线正文哈希、字节数、模型读取的文本及两份报告中对应的哈希。`runs/LATEST` 从基线更新为回放运行编号。清单和快照仅保存在原运行目录。

## 2026-12-27 — 抽取时拒绝从原文中截短的数值证据

- entry_type: agent_change
- suite: frozen-v1 1.0.0
- suite_sha256: sha256:21bef0f6e9d027d9d17263890f572f1ec05d0ec3a52f7fdc5ac1a9bca8e94581
- change: `11b02ac` 修复 `extract_fields` 的数值边界检查（需求 §4.2）。在原文中查找整段证据，要求目标数字的左右边界在同一次出现处都成立。上一轮的系统提示保持不变。
- mode: replay
- replay_of: 20261227T152515Z-1.0.0-98ee9713
- before_run_id: 20261227T152515Z-1.0.0-98ee9713
- before_success_rate: 1.0
- before_passed: 20
- after_run_id: 20261227T154749Z-1.0.0-9b1c2b33
- after_success_rate: 1.0
- after_passed: 20
- after_total: 20
- agent_delta_valid: true
- invalid_reason:
- newly_passed: []
- newly_failed: []
- taxonomy_delta: {"no_answer": 0, "tool_error": 0, "disallowed_tool": 0, "extraction_miss": 0, "calculation_error": 0, "missing_citation": 0, "wrong_answer": 0}
- notes: 退出码 0，`official=true`、`complete=true`、`comparison.status=compared`。成功率和平均分均保持 1.0，20 题的最终字段与上轮完全一致。

[修复前 JSON](../runs/20261227T152515Z-1.0.0-98ee9713/report.json) · [修复后 JSON](../runs/20261227T154749Z-1.0.0-9b1c2b33/report.json) · [修复后报告](../runs/20261227T154749Z-1.0.0-9b1c2b33/report.md)

```console
python -m tool_agent_eval.runner --suite eval/frozen/v1.0.0.yaml --replay 20261227T152515Z-1.0.0-98ee9713
```

**对照条件**　只追加一次回放。对照为上一轮提示改动后的 20/20 版本，`replay_of` 和 `comparison.baseline_run_id` 指向该轮。网页仍取自原始 live 基线，`snapshot_source_run_id` 为 `20261227T151954Z-1.0.0-b6b7b223`。三份清单的 20 条记录一致，17 份去重快照哈希和长度校验通过。模型、接口、温度、提示、运行上限、套件字节和评分器不变。`runs/LATEST` 已指向本轮。

**修复与局限**　原文只有 `12340` 时，过去截取 `1234` 作为证据和数值会被接受，现返回 `evidence_rejected`。若原文另有完整的相同证据，仍可通过。数值边界按模型可见的规范化文本检查，保留原有证据内的分隔符处理。该检查不能判断取值是否来自正确的表格列。

两轮均有 8 题遇到抽取证据被拒，次数由 12 增至 13。用到第 8 步才通过的题由 2 道增至 3 道。`nasa-venus-eq-diameter` 多一次拒绝，报告未记录失败调用的原始参数，无法确认触发原因。没有适配器重试。此次验证说明在这批快照上收紧检查后成功率持平，不能据此推断稳定性提高。

**评分边界与独立复核**　按需求 §4.4 和 §5.3 保留 V1 规则。离线反例中，页面写有目录年份 2035、单价 47，题目要求两件总价。脚本只抽取并引用年份，计算 `90 + 4` 后提交 `94`。实际得到 `extracted_complete=false`、`citation_ok=true`、`pass=true`。规则按计算结果和有效引用次数判定，不保证每一步都依据正确的输入。该样例未进入评测集或官方成绩。

逐份核对原始快照和三轮报告。基线的 35 条引用及两次回放各自的 36 条引用均能在对应来源中定位。两次回放各有 28 个直接回答字段与各自引文相符，8 个计算字段均可从所引输入按题意独立复算，报告的 `extracted_complete` 均为真。基线有 27 个直接回答字段及 8 个计算字段通过同样复核。报告没有保存原始算式，复算验证的是答案与所引输入一致。

## 验收

2026-12-27（GMT+8）按《需求》第 10 节核验。开发集 live 运行 `20261227T151913Z-0.1.0-ba141e8c` 的 3 题均返回结构合法的 `final`，仅用于 M2。正式成绩取自上列三次官方运行。首次提示改动前后各有 865 项离线测试通过。数值边界修复前，19 个针对性用例中 12 个失败，修复后 19 个全部通过，完整 `python -m pytest` 通过 883 项。

2026-12-28（GMT+8）维护复核至 `bdfe7a8`。本机 Windows、Python 3.12.14 下重新安装 `.[test]`，默认编码和 UTF-8 两次运行各通过 932 项。维护阶段仅做离线验证，未请求模型。三轮成绩仍对应各自的运行版本。`--replay` 复用已抓取的网页，仍会调用模型，可能产生费用。

2026-12-28（GMT+8）复核至 `c235167`。在 Windows 的 Python 3.11.18、3.12.14、3.13.18、3.14.11、3.15.3 上，含原始存档的工作区各通过 1,019 项，公开副本各通过 1,018 项并跳过下面说明的 1 项。五个环境中，套件字节、提示文本和 20 题的模型可见网页文本一致。另用三次运行各自的代码读取对应报告和本机快照，重新核对了逐题答案得分、引文、对比结果与 Markdown。没有发起新的模型请求。

在同一台 Windows 机器上复测原始提交 `3862885`，844 项通过，1 项失败。损坏正文被报告为缺失，原因是文件名中的冒号在 NTFS 下有特殊含义。改用普通文件名并兼容旧快照后，`c0f0077` 的 848 项测试全部通过。后续还复现并修复了格式异常的输入、深层 HTML 解析、同一运行编号对应两份相互矛盾的报告等问题。这些维护改动没有修改已公布的成绩。

2026-12-28（GMT+8）在临时夹具中，保持答案不变，调低一题得分并重算汇总，旧版仍接受这份基线。相同脚本回放后，报告显示多通过一题。`aac83a0` 在套件字节相同时用原评分器核对公开答案值、工具调用摘要和能复算的信号。显式指定矛盾的报告时，运行器在首次模型请求前以 3 退出。计算题仍保留“最终值正确、计算输出不符合要求”的真实失败。上述五个 Python 环境分别通过 1,039 项本机测试，公开副本各通过 1,038 项、跳过 1 项。此次仅做离线验证。

2026-12-28（GMT+8）复核至 `5521d36`。让两道临时开发题共用同一页，模拟第二次写入中断。旧版把第一题已记录的 92 字节正文截成 8 字节。修复后复用相同内容，遇到同名但内容不同的文件则报错并保留原件。见 `test_shared_snapshot_is_not_rewritten_for_another_item` 和 `test_snapshot_conflict_preserves_the_existing_bytes`。上述五个 Python 环境各通过 1,041 项本机测试，公开包各通过 1,040 项、跳过 1 项。另在临时副本还原三份清单及 17 份正文，缺少一份共享正文或只改一个字节时均能检出，完整还原后全部通过。没有改写历史运行或重新请求模型。

`test_published_v1_reports_match_log` 从公开字段复算答案得分、核对工具摘要和对比结果。完整的抽取与计算输出未入仓，不能从摘要重建全部评分过程。`test_local_v1_snapshots_and_citations` 在原目录核对正文与引用。干净副本不含私有清单和网页，会明确跳过这一项。检测到部分存档时，缺失或冲突会导致测试失败。

| 条目 | 结论与可复查证据 |
| --- | --- |
| 1. 四工具、表格和文本一致性 | `test_exactly_four_tools`、`test_html_table_cells_are_separated`、`test_live_and_replay_give_identical_text`、`test_replay_gives_model_the_same_fetch_result_as_live`、`test_extract_numeric_cannot_truncate_longer_digit_run`、`test_extract_numeric_checks_source_boundaries`、`test_long_checkout_path_preserves_snapshot_hash_and_replay` |
| 2. 冻结集加载与题干检查 | 20 题。见 `test_repo_frozen_v1_matches_pinned_bytes`、`test_leak_in_question`、`test_leak_in_description`、`test_leak_after_nfkc`、`test_numeric_leak_in_formatted_question`、`test_compatibility_characters_do_not_hide_answer_in_description` |
| 3. 模型输入不泄露答案、不按题号分支 | `test_no_gold_value_in_system_prompt_or_user_message`、`test_system_prompt_has_no_item_ids_or_branching`、`test_user_message_has_only_visible_keys` |
| 4. 官方命令和两份报告 | [首次运行 JSON](../runs/20261227T151954Z-1.0.0-b6b7b223/report.json) 与 [Markdown](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md) 均有成功率、七类失败和首次运行对比，状态为 `no_previous_run`。异常退出见 `test_failed_publication_does_not_leave_an_official_result`、`test_backoff_oversleep_exceeds_cap_before_next_request` |
| 5. 离线评分器 | `test_case_matches_hand_result`、`test_cases_cover_pass_all_failure_types_and_detail_codes` 覆盖通过、七类失败及详情码。评分边界见 `test_v1_result_checks_do_not_prove_the_derivation` |
| 6. 基线与可归因回放 | [基线 JSON](../runs/20261227T151954Z-1.0.0-b6b7b223/report.json) 和 [回放 JSON](../runs/20261227T152515Z-1.0.0-98ee9713/report.json) 的套件哈希相同。原始 `runs/20261227T151954Z-1.0.0-b6b7b223/manifest.json` 覆盖所有来源，17 份正文可读。另见 `test_replay_of_baseline_is_attributable`、`test_corrupt_comparison_input_stops_before_paid_work`、`test_conflicting_copy_of_live_manifest_stops_before_model`、`test_explicit_copy_cannot_disagree_with_the_replayed_run` |
| 7. 中文标题和对比句 | [基线](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md)、[回放](../runs/20261227T152515Z-1.0.0-98ee9713/report.md) 与渲染结果一致。见 `test_markdown_layout`、`test_locked_wording_matches_requirements`、`test_comparison_precedence_and_sentence` |
| 8. 证据脱敏 | 三轮入仓证据已检查，无密钥或整页正文，引用各不超过 400 字符。见 `test_reports_hold_no_page_text_or_secrets`、`test_attempt_records_redact_before_cut`、`test_no_page_text_in_outputs`、`test_successful_response_echoing_key_never_reaches_the_agent`、`test_model_credential_stays_on_the_configured_request`、`test_invalid_tool_names_cannot_copy_page_content_into_a_report` |
| 9. 自动评分 | 报告来自运行器和确定性评分器，无访谈、试玩或人工打分。见 `test_signals_follow_section_5_4`、`test_case_matches_hand_result` |
| 10. 命令行独立运行 | 三次官方运行全程使用命令行，无图形界面依赖。见 `test_official_frozen_run_without_history` |

第 6 项的两组对照见 `test_direct_answer_cannot_be_marked_wrong_to_inflate_a_later_gain` 和 `test_replay_keeps_real_failure_when_calculation_output_was_omitted`。
