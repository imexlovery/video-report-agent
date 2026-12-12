# Report Eval V2

[使用说明与校准口径](../../docs/report-evaluation.md) · [已有报告正反例](benchmark-smoke/manifest.json) · [同文异图对照](diagram-smoke/manifest.json) · [合成视频参考对照](video-smoke/manifest.json)

`uv run report-eval --manifest evals/report-review/benchmark-smoke/manifest.json` runs the browser checks only. Open the printed HTML path. Exit 1 is expected for incomplete or failing reviews. All three suites contain fictional examples. The ferry pair has identical report text and sources, with only the SVG arrow reversed. The video pair includes a simulated transcript-free report.

## Public generation smoke eval

These three fictional, project-authored transcripts exercise numbers, conditions and attribution. They are not real video transcripts, a holdout set, or evidence of model quality.

Offline structure and runner checks (no provider calls):

```sh
uv run pytest -q tests/test_evaluate_report.py
```

Optional live A/B generation from the core root (uses configured model credentials and incurs provider usage):

```sh
uv run python -m video_report_agent.evaluate_report --manifest evals/report-review/manifest.json
```

Review source fidelity manually; successful rendering alone does not validate meaning. Outputs go to ignored `runs/`.
