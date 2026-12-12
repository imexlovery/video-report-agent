# Report Eval / Benchmark V2

在 Core 根目录运行 `uv sync`，确保本机装有 Playwright 对应的 Chromium。评审与产品生成相互独立。默认只在本机读取原稿并渲染，结果写入新建的 `.local/evals/v2-时间/`。直接打开命令打印的 `index.html`。

```sh
uv run report-eval --run /path/to/run
uv run report-eval --run /path/to/report.html
uv run report-eval --results A=/path/to/experiment-a --results B=/path/to/experiment-b
uv run report-eval --export .local/evals/my-suite
```

目录中读取 `report.html` 和相对路径 `assets/`，以 `input.json.report_mode` 判别模式，缺省 Standard。优先读 `transcript.corrected.md`，其次读 `transcript.md`。画面识别可用 `visual/observations.jsonl` 或旧版 `visual-observations.jsonl`，OCR 可用含唯一 id 和 text 的 `ocr.jsonl`。只放实际交给生成模型的文件，避免把未使用的旁证算成实际输入。原始简介独立于转写。无文字输入时保留版面、表达和有依据的视频对照，忠实度等无法评的项不补通过。

`--results` 接受原 [evaluate_report](../src/video_report_agent/evaluate_report.py) 输出目录或其 JSON 数组。按案例、生成轮次、实验名和方案定位，保留生成失败。原入口仍可做固定转写的检查开关 A/B。V2 不依赖 Promptfoo。历史矩阵的导入成功、旧 0–3 分和新的逐处判断不可混算。

## 核对方式

| 证据 | 处理 |
|---|---|
| 事实忠实度 | 对照实际输入，逐项查数字、单位、精度、条件、不等号、顺序、归属、判断强度与新增结论。分开看口述结果和复算结果 |
| 覆盖和解释 | 核对核心答案、决定性前提、因果链和术语解释。Standard 看主要机制、推导与依据，Brief 容许省略支线。反直觉结果需要具体解释 |
| 可读性与表达 | 读最近标题、相邻段落、指代与重复。AI 味和旁观转述独立，关键词仅用于定位。保护真实对照、必要条件、多方观点和个人经历。折叠简介、来源说明、导航、作者元数据不作文风依据 |
| 图文关联和图示语义 | 每幅图分开看前后文是否接得上、有无额外信息，再核对方向、单位、先后和对象归属。以真实截图核对箭头和文字。无图时不要求补图 |
| 实际视觉 | Chromium 桌面 920px、手机设备 390px，尊重 width=900 的布局和缩放，逐屏重叠取图。记录页面越界、坏图、字体加载后的 SVG 标签边界、容器裁切、同文图题。几何疑点留给看图复核。正常局部滚动、切片边缘、模板整体缩放不自动判错 |
| 引用与视频 | 来源 ID 是否存在独立报告。实际输入与视频参考分开命名，不能以相同 ID 推断两次转写的语义相同。对来源冲突保留未决，需要时回查原音视频 |

[全文评审标准](../src/video_report_agent/report_eval/rubric.md)和[证据校验](../src/video_report_agent/report_eval/judge.py)共同定义判定。报告引用必须位于指定正文块，来源引文必须来自相应单元，只忽略排版空白。核心遗漏允许缺少报告引文。图示和视觉检查需要真实截图。截图文件名有效不能证明模型仔细看过图。严重表示核心结论改变，重要表示局部理解受损，局部表示阅读摩擦。一个问题可能涉及多个检查，页面显示检查记录，不以总分、问题总数或通过比例推断模型排名。

### 六维评分与文风抽查

新跑的全文评审在同一条无工具请求中返回逐处判断、九项质量评价和正文段落抽查。请求不带方案名、校订状态或预期分。输出更长，费用以模型实际用量为准。打开报告默认进入六维评分，可切到报告评审、同源对照和校准。仅浏览器、定向评审和历史数据仍可查看原有证据，离线导出不会为它们补分。

- 先按[分档标准](../src/video_report_agent/report_eval/rubric.md)评实际表现。0 表示失效，3 表示普通合格，4 表示清楚可靠，5 表示成熟，6 表示示范。每项要给理由和可定位的正文块，5–6 分至少给两个不同块。校验位置存在不代表理由正确。缺依据记为未评。
- 事实忠实、核心覆盖、解释深度、阅读连贯、视觉呈现各有自己的质量分。文风自然对具体与直接、搭配与句法、视角与归属、节奏与精练四项等权平均。文风还按文档顺序等距抽查最多 16 个正文块，包含首尾。可直接用、局部修订、重写、难理解分别计 6、3、1、0 分，抽查均值作为文风上限。检查段落的评语可展开对照原文。不同分段方式可能影响抽样位置。
- 每维再按已确认问题设置上限。局部每处计 1，重要计 3，加权次数除以有明确判断的不同检查键数，用 6 减去该值，最低 0。严重问题使该维上限为 0。同维同块同引文只算最重一次，其余仍可能有语义重复。视频检查点补充核心覆盖，只有实际输入支持时才评内容；图示、浏览器规则、来源绑定仍单列。待核本身不扣分。最终取质量分和对应上限中的最低值，避免同一问题再从质量分扣一次。
- 选中维度后可逐轮查看评分依据。分数保存在每轮的 `quality.axes`，缺失时页面显示“—”。若来源或报告引文校验失败，相关维度不出分，错误仍保留，命令退出码为 2。未受影响的维度可以单独查看。
- 有相同方案和生成轮次的完整案例组可看多例均值。先平均同稿各次独立评审，再按案例等权平均。任一轮缺分，该汇总格留空。单次范围包含题材差异和评审波动，可切到单个案例看重复性。旧校准页仍按逐处判断计算一致性，不把质量分混入正确率。

这些锚点和上限是编辑验收约定，尚未按大量人工偏好拟合。两次结果的范围重叠时，先核实同一句是否出现不同判断，再查看修改位置。不要仅靠小数差异选方案，也不为特定分布强行拉开名次。

### 全文与定向评审

```sh
uv run report-eval --manifest evals/report-review/benchmark-smoke/manifest.json \
  --judge openai/gpt-6.1-sol --effort medium --rounds 2 \
  --expected evals/report-review/benchmark-smoke/expected.json \
  --output .local/evals/my-suite
uv run report-eval --manifest .local/evals/my-set/manifest.json \
  --judge ollama/qwen3.5:9b --rounds 2 --case example
```

- 不带 `--judge` 不调用评审模型。第一条命令会将所选材料、完整输入、报告正文、截图和参考检查点发给指定的图文模型，会消耗额度。只使用已授权材料和目的地。使用已安装 Pi 的 ModelRuntime、已有认证及图像模型配置（可用 `PI_CODING_AGENT_DIR` 选择目录），每轮一次无工具请求，要求支持 Responses 结构化 JSON。模型或提供方不匹配、非 stop、证据不合规均记录错误。无自动换模型或重试。
- 第二条命令只对清单中显式指定的 `probes` 做局部核对，直连回环地址 11434，需本机已加载可用的 Ollama 模型。没有定向项的样本仅渲染。带图的定向题会附相关截图。结果只说明指定片段的判断，不能衡量无提示的全文发现能力。
- `--rounds` 对同一报告和同一批截图独立重评，不生成新报告。定向推理按轮改变种子。生成重复轮用方案的 `repeat`。默认串行，`--workers` 按案例并行，做耗时对照建议串行。

## 固定回归和横向实验

路径相对清单。真实视频、转写、历史报告、预标注和评审输出均留在 Core 忽略目录。保留原文件和历史裁决，按新版本另存清单和输出。每次增补同时留一个相近的正确例，独立记录来源核对、用户认可、未知和争议。

```json
{
  "cases": [{
    "id": "example",
    "axis": "fixed",
    "vary": ["model"],
    "variants": [
      {"name":"A", "run":"baseline", "settings":{"model":"model-a","thinking":"low"},
       "probes":[{"check":"fidelity.numbers","anchor":"连续使用","units":["unit-000001"],
         "criterion":"月价、月数与总价是否一致？","severity":"major"}]},
      {"name":"B", "run":"candidate", "settings":{"model":"model-b","thinking":"low"}}
    ]
  }]
}
```

固定输入 `fixed` 核对实际转写、画面与 OCR 依据、简介及模式。已有 input.json 的 video_id 须与案例一致，包含分集信息。已记录的工具开关与 evaluation.json 模型设置也参与核对。可选 `vary` 列出允许变化的设置，其他声明字段必须相同。模型、推理档、Skill 版本、工具配置应按真实情况记入 `settings`。缺少历史记录时不补猜。多个变量一起变化只能比较成稿。可继续导入旧单份案例 `{ "id":"example", "run":"path", "variant":"A" }`。

生成端只在显式传 `--generate` 后运行。固定转写方案用 `"generate":{"type":"pi","material":"inputs/example","skill_dir":"snapshot"}` 替换 `run`，并声明 `settings.provider/model/thinking`。可选 review，默认关闭。素材含 input.json、transcript.md，Skill 目录可省略。已有校正版时冻结为本次转写，仅在生成副本中关闭二次术语校正。复用现有 PiRunner 交付逻辑，不运行 ASR 和网站后处理，不替换产品 Skill。各次分别落盘。调用真实模型前先确认配置及授权。

### 统一视频参考

见[跨输入合成例](../evals/report-review/video-smoke/manifest.json)。`axis: video` 以同一 video_id、冻结的 reference 和带来源引文的 checkpoints 比较不同转写、预处理或原生音视频。给检查点记录时间、原始依据和认可状态。参考转写只是基准材料，争议处需回到原视频。模型不能用参考文本代替实际输入。video.* 的 pass/fail 只判报告是否保留该参考事实，input_status 另记输入是否含有正确证据（present / missing / uncertain / unknown）。原生模型没有转写也能做端到端核对，不能据此自动判定错误发生在哪个内部阶段。

已有原生结果用 `"native":true`。要从视频直接生成，在案例上提供 `"video":"media/source.mp4"`，方案改为 `"generate":{"type":"native"}` 或 `"generate":{"type":"pipeline"}`，命令加 `--generate --adapter /absolute/path/to/trusted-executable`。由操作者显式指定本地可执行文件，适配具体供应商。过程如下。

1. 工作目录为全新生成目录。适配器从 stdin 读一个 JSON 对象，含同一个绝对路径 video、输出目录 output、type 和 settings。参考答案、检查点与预期不进入请求。无 shell 拼接。适配器是受信代码，访问模型和费用由该程序自行管理。
2. native 将原始视频交给模型，不强求中间文本。pipeline 使用同一文件执行下载后的预处理及生成，必须保存实际 transcript.md，按需保存抽帧描述和 OCR。两者都写 report.html 及可选 assets/、input.json。
3. 以退出码 0 和 `generation.json` 中的 `{"status":"complete","generation_seconds":8,"usage":{"tokens":1200}}` 确认交付。可另填 preprocess_seconds、actual_settings。端到端耗时由入口实测。缺失、失败、超时均保留失败样本。合成例和测试适配器不证明具体原生模型可用。

## 校准与人工验收

[预期例](../evals/report-review/benchmark-smoke/expected.json)与输入清单分离。按 case、variant、repeat、检查键和可选唯一 anchor 比较。可另约束 block、reading 或 input_status。指定 anchor 时报告引文本身须覆盖该短语，重复位置需指定 block。相同类别在别处报错不算命中。全文扫描未在该处报告问题记为 clear，表示未报该处；定向评审未覆盖预期位置则是缺项。分开统计误报、漏报、未决、缺失或含糊、读数不符、过度断言。重复对比按第一轮逐检查核对状态、严重性、问题位置、引文、输入归因和结构化读数，排除浏览器和固定表达重放。结论稳定仍可能反复判断错误。

用[渡船图示对照](../evals/report-review/diagram-smoke/manifest.json)可单独验证图文关系。两版的来源、正文、图注、可访问名称和 SVG 标签相同，只翻转可见箭头。将全文命令中的目录改为 `diagram-smoke`，同时加载同目录下的 expected.json。只靠 DOM 文字无法区分两版。

定向检查可加 `"extract":{"question":"每月收费多少？","choices":["20 元","60 元"],"value":"20 元"}`。模型只读目标、题目与选项，参考取值在返回后对照，无法判断保留未决。`sentence:true` 将读数限制到唯一命中句。若具体关系可由有限表达无歧义核验，可显式添加 `"literals":{"20 元":["每月收费20元"],"60 元":["每月收费60元"]}`，匹配不到或同时命中多个选项记待核，不调用模型。这类定位题只适合冻结样本，勿将候选词扩成通用文风定罪规则。

页面可看同源两份成稿、隐藏配置、切换视口和评审轮次，按位置核对证据。逐项选择认可、误报、漏报或证据不足，整稿单独验收，可补记漏报位置和理由。关闭前导出 JSON，原批次页面可重新导入，机器结果原样保留。人工确认后再将可复核的样本加入下一版 expected。抽查通过项，保留未参与调参的不同题材。关注具体错误和退步，不能只靠贴合一组标签选择模型。

输出保留清单、评审配置、规则、请求、渲染几何与截图、逐轮收据、原始答案、results.json 和 summary.json。生成与评审的时间及用量分列，缺少账单时费用未知。离线 `--export` 只刷新展示和预期比较，不重判原文。退出码 2 表示执行或证据校验错误，1 表示有问题或评审不完整，0 表示已执行的完整检查通过。使用 expected 时 0/1 改为是否与预设一致，执行错误仍为 2。
