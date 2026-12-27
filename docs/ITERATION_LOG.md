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
