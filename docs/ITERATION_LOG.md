# V1 迭代记录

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

## 验收

2026-12-27（GMT+8）按《需求》第 10 节核验。开发集 live 运行 `20261227T151913Z-0.1.0-ba141e8c` 的 3 题均返回结构合法的 `final`，仅用于 M2。正式成绩只取下列两次官方运行。改动前后各运行一次 `python -m pytest`，各 865 项通过。

| 条目 | 结论与可复查证据 |
| --- | --- |
| 1. 四工具、表格和文本一致性 | `test_exactly_four_tools`、`test_html_table_cells_are_separated`、`test_live_and_replay_give_identical_text`、`test_replay_gives_model_the_same_fetch_result_as_live` |
| 2. 冻结集加载与题干检查 | 20 题。见 `test_repo_frozen_v1_matches_pinned_bytes`、`test_leak_in_question`、`test_leak_in_description`、`test_leak_after_nfkc` |
| 3. 模型输入不泄露答案、不按题号分支 | `test_no_gold_value_in_system_prompt_or_user_message`、`test_system_prompt_has_no_item_ids_or_branching`、`test_user_message_has_only_visible_keys` |
| 4. 官方命令和两份报告 | [首次运行 JSON](../runs/20261227T151954Z-1.0.0-b6b7b223/report.json) 与 [Markdown](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md) 均有成功率、七类失败和首次运行对比，状态为 `no_previous_run` |
| 5. 离线评分器 | `test_case_matches_hand_result`、`test_cases_cover_pass_all_failure_types_and_detail_codes` 覆盖通过、七类失败及详情码 |
| 6. 基线与可归因回放 | [基线 JSON](../runs/20261227T151954Z-1.0.0-b6b7b223/report.json) 和 [回放 JSON](../runs/20261227T152515Z-1.0.0-98ee9713/report.json) 的套件哈希相同。原始 `runs/20261227T151954Z-1.0.0-b6b7b223/manifest.json` 覆盖所有来源，17 份正文可读。另见 `test_replay_of_baseline_is_attributable` |
| 7. 中文标题和对比句 | [基线](../runs/20261227T151954Z-1.0.0-b6b7b223/report.md)、[回放](../runs/20261227T152515Z-1.0.0-98ee9713/report.md) 与渲染结果一致。见 `test_markdown_layout`、`test_locked_wording_matches_requirements`、`test_comparison_precedence_and_sentence` |
| 8. 证据脱敏 | 两轮入仓证据已检查，无密钥或整页正文，引用各不超过 400 字符。见 `test_reports_hold_no_page_text_or_secrets`、`test_attempt_records_redact_before_cut`、`test_no_page_text_in_outputs` |
| 9. 自动评分 | 报告来自运行器和确定性评分器，无访谈、试玩或人工打分。见 `test_signals_follow_section_5_4`、`test_case_matches_hand_result` |
| 10. 命令行独立运行 | 两次官方运行全程使用命令行，无图形界面依赖。见 `test_official_frozen_run_without_history` |
