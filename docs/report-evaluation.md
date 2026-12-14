# Report Eval / Benchmark V3

## 离线实验总表

`summarize` 仅读本地文件，不启动生成、浏览器或评委。可单独汇总实验目录或用一个或多个 `--history` 复算历史六维结果。每个历史文件独立计算。使用仓库内环境，无需新依赖。

```sh
uv sync --offline --frozen
uv run --offline --frozen report-eval summarize .local/evals/experiment \
  --guide .local/evals/labels.json --history .local/evals/prior/results.json \
  --output .local/evals/overview
```

输入目录与输出目录分离。首次导出使用新目录。加 `--refresh` 可刷新原 V3 目录中的汇总文件。快照包含读取当时已发现的任务，外部仍在写入时有可能读到半行日志、运行中或缺失记录。成功导出返回 0，表示形成快照，具体失败和有效样本数看表内状态。文件或参数错误返回 2。

| 本地文件 | 用途 |
|---|---|
| `index.html` | 单文件离线页，默认看全方案共同案例，点方案筛选运行，点编号展开尝试和媒体。可切换各自全部样本或任意两方案配对 |
| `summary.json` | 完整统计及追溯。R、J、A 分别定位本次快照内的运行、匿名判读和抽查。各级 `trace` 保存本地映射。历史数组和日志行号从 1 起算 |
| `schemes.csv`、`samples.csv`、`pairs.csv` | 按方案、案例与方案、两方案和指标汇总。方案表 `common_*` 对应首页，`*_mean` 为各自有效案例均值，`*_sum` 为可比较运行的已知量之和，另列案例数和运行数 |
| `runs.csv`、`attempts.csv`、`judges.csv` | 逐次记录及相对目录、各尝试日志与回执行、逐稿阅读和保真判读。运行表的媒体列取末次尝试，其他尝试详见尝试表 |

分享前检查人工选录。只有 HTML 面向分享。它默认用匿名编号，不嵌入原始文件名、报告、提示、日志、便笺和评委原文。公开别名、摘要及便笺摘录只取自操作者提供的 `--guide`。原始材料、说明、CSV 和 JSON 留在本地忽略目录。

### 模型费用与单次调用基线

用 `uv run python -m video_report_agent.report_eval.costs receipts.json` 离线折算美元。输入为单条回执或回执数组，每项含唯一的 `id`、`model` 和 `usage`，或按运行编号保存且每项有 `meta` 的生成账本。只放互不重叠的回执，重试单列。输入总数 `input_tokens` 减去 `cached_input_tokens` 后按未命中价算，输出 `output_tokens` 已含推理。扁平回执无法区分缓存写入时长，非零写入会报错。OpenAI Responses 原始 usage 含 input_tokens_details 时，按内置 Astra、Sol、Terra、Luna 标准价拆分 30 分钟和 12 小时写入，扣除命中及两类写入后计算普通输入。单次原始回执超过 272,000 输入时，Astra 全单切换[长上下文价](https://developers.openai.com/api/docs/models/gpt-6.3-astra)，其他模型暂拒算。扁平统计只能按指定费率估算。原始回执不支持三项自定义价。默认采用 2026-12-14 [Astra 标准短上下文价](https://developers.openai.com/api/docs/pricing)，可用 `--rates rates.json` 整体替换，如 `{"example":[8,0.4,40]}` 依次表示每百万未命中、命中、输出美元价。不同计价时段或服务档位分开算。结果不含转写、工具调用附加费及折扣，不能充当订阅或 API 账单。

显式执行 `uv run python -m video_report_agent.report_eval.direct transcript.md 新目录 [--image grid.jpg]` 会从环境读取 `DEEPSEEK_API_KEY`，向 DeepSeek 官方付费接口发送转写和可选的 JPEG 拼图。仅使用获准提交的材料。固定非思考模式、一次请求、最多 6000 输出 token，复用 Next 规则、来源检查和阅读器。对照时固定转写和规则，只切换拼图。用量保存在 `receipt.json`，有回执仍须检查成稿是否通过渲染。图片未绑定独立证据编号，转写定位不能证明图中事实。此入口仅用于实验，默认生成仍由 Pi 负责。

### 双向盲评与事实探针

`report_eval.paired` 提供离线协议。对同一对匿名正文用 `preference(a,b)` 和相反顺序各独立请求一次，交换位置后还原为原选项。把人工选择与两次原始选项组成三元组交给 `calibration`。保留平局、双弃和位置分歧。报告全部选择的精确一致数、双向稳定数、双方都明确选择的分母及其命中数。偏好一致性低时不据此自动替人选稿。相同文章的多次对比并非独立样本。

评测前单独冻结每题的事实清单，只传给评价侧。`probe_prompt` 和 `check_probes` 将命中、遗漏、错误与评委看过核验点后的可读印象分开；命中和错误须逐字定位，定位失败视为无效评审。引文存在不能证明判读正确，需要复核争议项。独立检查渲染、引用合法性与费用，失败稿不算低成本胜出。

### 输入约定

每次生成一个 `jobs/<id>/`，追加批次也可放在 `plus/runs/<id>/`。同目录 `task.txt` 只计字符，`report.html` 只解析结构和文本量。读取 `result.json`，缺结果时保留 `running.json`。以下是最小示例。

```json
{
  "case":"demo", "route":"draft", "model":"model-a", "effort":"medium",
  "inputs":{"transcript":"frozen-1"}, "status":"complete", "elapsed":23.4, "attempt":1,
  "usage":{"input_tokens":200,"cached_input_tokens":150,"output_tokens":40,
           "reasoning_output_tokens":10}
}
```

用 `case` 表示同一原始案例，`inputs` 的 `video`、`transcript` 记录实际材料的标识，同时出现表示混合输入。比较前由实验方确认同名案例确为同源。已知视频标识冲突时排除该案例的配对。方案按路线、提供方、模型、推理档与输入类型区分。相同案例和方案的多份成稿按重复生成处理，可给出唯一的 `repeat`。重复编号冲突或同组材料、写作规则标识变化时暂停该组比较。不要把不同提示词或工具配置放在同一路线下。

可选说明文件示例如下。仅在核实实验设置相同后用 `repeat_of` 合并别名，数字后缀不自动推断。未列出的方案仍可导入。

```json
{
  "title":"视频报告对比", "cases":{"demo":"样本甲"},
  "models":{"model-a":"模型甲"}, "routes":{"draft":"转写成稿","native":"直接看视频"},
  "repeat_of":{"draft-again":"draft"}, "focus":["draft","native"],
  "history":{"1":{"title":"同稿复评","variants":{"a":"初稿","b":"校订"}}},
  "audit":{"demo":{"title":"条件核对","text":"抽查显示两稿均保留适用条件。"}}
}
```

- `logs/<id>-0.jsonl` 对应尝试 1，追加批次用 `plus/logs/`。每次尝试累加 `turn.completed.usage`，末次优先取结果回执，避免重复相加。日志和回执冲突时标记并排除。输入已含缓存，输出已含推理。上例净新输入 50、总量 240。子项越界留空。缺少某次尝试的用量时，对应运行合计留空。耗时取任务的 `elapsed` 秒，比较前须核实计时起止点。订阅 token 不能推出 API 账单。
- 媒体只数 `item.completed` 的 `video_view`，保留失败和带 `cursor` 的续页。分音频、画面和总体合并成功请求的时间区间，分页与重叠不重复计时。仅有结果的 `reads` 摘要时不猜续页数。这些是请求范围，无法证明实际返回了整段或模型看懂了内容。
- 案例内先平均有效重复生成，再对案例等权平均。按指标列有效数量，缺数不补零。重复运行给出范围和样本标准差。两方案的差值与比值按该指标双方都有数值的共同案例计算，不从各自整体均值相减。多个条件一同变化时只能解释整套方案的差别。
- `checks/index.json` 按任务目录名导入截图数、异常与疑点。浏览器返回 1 可表示未做全文评审。只渲染过的成稿没有六维分。`audit/<样本>/notes.txt` 仅保留本地位置、行数及人工选录。可在说明的相应条目添加 `controls` 数组，单题形如 `{"title":"同文","axis":"文风","candidates":["甲","乙"],"expected":"平局","rounds":[[1,"甲","乙","tie"],[2,"乙","甲","tie"]]}`。每轮依次为便笺行号、左稿、右稿与 L、R 或 tie。原文位置与判读由录入者核实。
- `plus/judge/<轮次>/result.json` 用 `case` 和 `mapping` 把匿名位映射回具体路线。例为 `{"A":"draft","B":"native"}`。读取 `answer.pick` 的匿名位数组，空数组为均未选，多选为并列。逐位核对 `answer.reports` 的 `read`、`facts`、`quote` 和 `source`，要求引文在 `blind/A.txt` 等文件中逐字出现，单元在 `blind/source.txt` 中有对应编号。匿名全文须与映射成稿一致。比对时忽略空白，去掉页面头部信息、样式、脚本、导航、页脚、折叠说明、对话框、SVG 和标为 meta 的元信息，保留正文标题。映射冲突、成稿不唯一、校验失败或未完成的轮次不参与偏好比较。只在案例、候选集、评委提供方、模型和推理档相同的组内比较，分别标出换位、首选分歧与阅读或保真分歧。引文可定位不保证语义判断正确。

### 同稿复评校准

历史结果只接受可识别的 V2 六维尺度。全文评审须有通过校验的回执，样本、评审或证据报错，停止异常、重复轮号、评分版本不符时整轮退出配对。某维无有效分只影响该维。历史总表按案例、生成轮号和评审轮号取所有方案的交集，先在同一稿内平均，再对生成轮次和案例逐层等权。各维单独列出共同轮数和排除数。

同一成稿、同一评委设置的有效分两两取绝对差，先在稿内平均，再跨稿等权。仅一轮时没有误差估计。这个经验尺度描述评审波动，不能当作显著性阈值、准确率或真人偏好。生成离散、同稿复评和候选换位是三种不同的观察，均不改变六维权重。

## V2 单稿和清单入口

在 Core 根目录运行 `uv sync`，确保本机装有 Playwright 对应的 Chromium。评审与产品生成相互独立。默认只在本机读取原稿并渲染，结果写入新建的 `.local/evals/v2-时间/`。直接打开命令打印的 `index.html`。

```sh
uv run report-eval --run /path/to/run
uv run report-eval --run /path/to/report.html
uv run report-eval --results A=/path/to/experiment-a --results B=/path/to/experiment-b
uv run report-eval --export .local/evals/my-suite
```

目录中读取 `report.html` 和相对路径 `assets/`，以 `input.json.report_mode` 判别模式。独立 [Next](cli.md#next) 目录以 `draft.txt` 和 `result.json` 中的 `report_mode` 识别。两者均未标明时按 Standard 处理。Next 重排稿须由操作者确认转写确为写作输入。只有 Next 生成回执记载的音画记录才从 `observations.json` 读作模型输入，重排时附带的旁证不参加固定输入比较。生成稿按保存的写作输入核对材料。音画引用与转写引用分别定位，逐字引文只在观察文本中核实，状态与冲突指向单列。V3 汇总仍需保留实验原始回执，不能用重排耗时代替生成耗时。

优先读 `transcript.corrected.md`，其次读 `transcript.md`。画面识别可用 `visual/observations.jsonl` 或旧版 `visual-observations.jsonl`，OCR 可用含唯一 id 和 text 的 `ocr.jsonl`。只放实际交给生成模型的文件，避免把未使用的旁证算成实际输入。原始简介独立于转写。无文字输入时保留版面、表达和有依据的视频对照，忠实度等无法评的项不补通过。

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

### 六维评分与初读复述

新版全文评审将「能否复述」和「是否忠实」分开。一次图文请求对照来源和截图，另一次独立文本请求只读成稿，模拟没看过视频的普通成年读者。两个请求都不带方案名、校订状态、人工标签或预期分。这是模型模拟，不能当作真人理解率。仅浏览器、定向评审、离线导出不追加请求，不给历史结果补分。

| 维度 | 独立观察项 |
|---|---|
| 事实忠实 | 事实与数量、关系与顺序、归属与判断强度 |
| 核心覆盖 | 核心答案、条件与例外、关键依据。视频检查点补充核对 |
| 解释深度 | 为什么成立、推导与过程、实例与迁移。不能要求来源未提到的知识 |
| 内容可读性 | 上下文衔接占 1/3，初读复述占 2/3。顺口的文字也可能需要自行补前提 |
| 文风自然 | 具体与直接、搭配与句法、视角与归属、节奏与精练 |
| 视觉呈现 | 层级与定位、桌面阅读、手机阅读。图示语义和浏览器规则另列 |

[全文标准](../src/video_report_agent/report_eval/rubric.md)把表现分成 0–6 档。0 失效、3 普通合格、4 清楚可靠、5 成熟、6 示范。除可读性外，同维分项等权平均。每项都要说明理由、定位正文，5–6 分至少定位两个不同块。引用位置有效不代表判断正确。

[独立初读](../src/video_report_agent/report_eval/reader.md)只接收按顺序排列的正文块及抽样编号，排除转写、来源标记、画面与评审意见。初读和文风用同一组按位置等距抽取的正文块，最多 16 段，包含首尾。每段给出白话复述和读懂或卡住的具体原因。一遍读懂、需回读、需补前提、无法确定分别计 6、4、2、0 分。缺段、重复或无复述理由会使该维无效。文风另按可直接用、局部修订、重写、难理解计 6、3、1、0 分，以段落均值限制文风得分。正文分段会影响抽样，不能把段数当作质量分。

每维从 6 减去加权问题数除以已判定的不同检查键数，得到问题上限。局部每处计 1，重要计 3，非严重问题的上限最低为 1。取质量分和适用上限的较低值。可读性只把此上限用于衔接分再加权。任何维度发现改变核心结论的严重问题，该维计 0。同块同引文取最重一次。遗漏允许只标出应出现的段落，但来源仍必须逐字可核。未决不扣分，只有未决或没有足够证据就留空。有引文校验错误的维度不出分，其他维度保持独立。

**如何比较**　六维页默认按同一方案、同一生成轮次先平均可展示的各次评审，再等权平均各案例。单轮范围同时受题材与复评波动影响。缺分的汇总格默认留空。勾选“仅比共同有效轮次”后，先排除出错或无有效回执的整轮，每个维度只用同案例所有方案都有有效分数的轮次，任一案例没有共同轮次则留空。隐藏曲线不改变共同轮次的选择。下方证据保留全部轮次。校准页同时展示同稿复评误差。分差按未舍入值计算。雷达图自动选择包住当前各维均值的统一刻度，标明中心、外圈和步长，可随时切回 0–6。放大不改变评分，不用面积排名。历史评分与新版分项尺度不同，不混算。

文风校订通常不改变事实和结构。检查评分是否有辨别力时，应分别改变一个因素，并保留清楚但错误、忠实但晦涩的反例。各维同时提高并非验收条件。当前权重为编辑假设，尚未按真人偏好校准。小于重复波动的差距不能证明方案更好。

### 全文与定向评审

```sh
uv run report-eval --manifest evals/report-review/benchmark-smoke/manifest.json \
  --judge openai/gpt-6.1-sol --effort medium --rounds 2 \
  --expected evals/report-review/benchmark-smoke/expected.json \
  --output .local/evals/my-suite
uv run report-eval --manifest .local/evals/my-set/manifest.json \
  --judge ollama/qwen3.5:9b --rounds 2 --case example
```

- 不带 `--judge` 不调用评审模型。第一条命令会将所选材料、完整输入、报告正文、截图和参考检查点发给指定的图文模型，会消耗额度。只使用已授权材料和目的地。使用已安装 Pi 的 ModelRuntime、已有认证及图像模型配置（可用 `PI_CODING_AGENT_DIR` 选择目录），全文每轮一次无工具图文请求，有可抽查正文且衔接项校验正常时增加一次同模型的独立初读请求，分别记录用量和回执，合计时间见主回执，要求支持 Responses 结构化 JSON。模型或提供方不匹配、非 stop、证据不合规均记录错误。无自动换模型或重试。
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
