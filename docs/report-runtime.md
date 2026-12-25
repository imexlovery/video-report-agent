# Next 运行时与模型接入

Next 使用一个写作 Agent。用户先选择输入模式，模型决定如何取证、写作、审阅、修改和交稿。程序管理工具权限、预算、校验和排版。`video-report generate` 默认仍使用 Pi。Next 独立运行，只有订阅路径需要 Codex CLI。

## 配置和计费边界

| 参数 | 作用 |
|---|---|
| `VREPORT_RUNTIME` 或 `--runtime` | URL 流程选 pi 或 next。直接运行 report_runtime 已明确选用 Next |
| `VREPORT_NEXT_STRATEGY` 或独立 CLI 的 `--strategy` | Next 默认为 `agent`，`workflow` 可复现原有固定流程 |
| `VREPORT_PROVIDER` 或 `--provider` | Next 必须显式指定，缺失直接报错，不根据环境中的 Key 或登录状态推断 |
| `VREPORT_MODEL` 或 `--model` | 供应商的模型 ID。通用 Chat 必填，可包含组织名前缀 |
| `VREPORT_THINKING` 或 `--thinking` | 兼容别名 `--effort`。API 的 default 表示不发送思考参数。档位可用性也取决于具体模型 |
| `VREPORT_MAX_CALLS` | 1 到 6，默认 6。独立 CLI 可用 --max-calls 覆盖。客户端读片另计工具往返 |
| `VREPORT_VIDEO_TRANSPORT` | 仅客户端读片，默认 websocket，显式 http 可使用无状态 HTTP。任务受理时冻结，旧客户端任务保持 HTTP |
| `VREPORT_VIDEO_EXECUTION` | Astra Responses 原片默认 server，选 client 使用本地播放器。独立 CLI 的 --video-execution 优先 |

单次命令参数优先于进程环境，最后读执行目录的 .env。模型与档位独立解析，切换供应商时检查这两个值是否仍适用。用 `--doctor` 检查当前配置和凭据来源，不请求付费模型，不验证远端模型权限。

| Provider | 认证、协议和能力 | 用量处理 |
|---|---|---|
| `openai-codex` | [Codex 的 ChatGPT 登录](https://developers.openai.com/codex/auth/)，仅接受订阅会话。受限临时目录，禁用 shell 和委派，纯文本关闭插件和应用。按本机模型目录选择思考档位 | 每次 exec 的 turn.completed 只计一次，美元为 API 等价估算，不计入 API 支出 |
| `openai-responses` | `OPENAI_API_KEY`，官方 Responses 接口，store=false。按模型目录选择思考档位 | 按实际返回的模型及输入、命中、两类写入和输出估算标准价；推理已包含在输出中 |
| `openai-chat` | `VREPORT_CHAT_BASE_URL` 与 `VREPORT_CHAT_API_KEY`，OpenAI 兼容 Chat Completions，文字和图片请求默认带 model、messages、max_tokens、stream 和 stream_options.include_usage | 识别 prompt_tokens、completion_tokens 和可选缓存明细。即使与 GPT 同名也不借用官方价格 |
| `deepseek` | `DEEPSEEK_API_KEY`，默认官方 [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)，默认 deepseek-flash。none 关闭思考，low、high、max 显式启用，default 由服务端决定 | 识别 prompt_cache_hit_tokens、prompt_cache_miss_tokens 和完成量，按已识别型号估算分时美元费用 |
| `gemini` | `GEMINI_API_KEY`，Google 原生 generateContent。支持目录中列出的图像与原生视频，思考强度默认交给模型 | 识别输入、音频、缓存、生成和推理，计入可确定的费用 |

Next 的 `--list-models`、`--describe`、`--doctor` 和提交校验共用模型档位。Codex 先读 `CODEX_HOME`（默认 `~/.codex`）中的 `models_cache.json`，缺失时回退到内置或已更新的模型目录。其他接口按供应商和模型读取目录，DeepSeek 另支持关闭思考。目录未提供档位时沿用各协议的兼容选项。目录不代表账号权限。显式指定不支持的档位会报错，不自动改档。

`openai-chat` 请求 SSE，按顺序拼接正文，等到 stop 和 `[DONE]` 才接受结果。网关若忽略流式参数并返回 application/json，仍解析同一次响应。若拒绝参数，不自动补发请求。用量缺失时保留未知。首个有效响应从发起请求计至首个非空推理或正文片段，忽略心跳和角色事件。追踪只保存时间、片段类别、响应头是否到达和事件数等摘要，不保存推理内容或原始错误。协议异常、读取超时与连接超时分别标记为 `remote_protocol_error`、`read_timeout` 和 `connect_timeout`。

接入第三方 Chat Completions 服务时，使用 VREPORT_CHAT_BASE_URL 配置基址（如以 /v1 结尾）或完整的 /chat/completions 地址，按供应商要求填写 VREPORT_CHAT_API_KEY。客户端按原值发送 Bearer 凭据。默认使用 HTTPS，回环主机允许 HTTP。远程 HTTP 需用 VREPORT_CHAT_HTTP_BASE_URL 明确允许同一地址，凭据、转写和提示词都会明文传输，仅用于受信网络。不可在地址中放账号、密钥、查询参数。拒绝重定向。兼容服务支持 reasoning_effort 时才明确选择档位。若不接受 max_tokens，设 `VREPORT_CHAT_TOKEN_FIELD=max_completion_tokens` 或 `omit`；后者由服务端控制长度。只接受单个 stop 完成的文本消息，tool_calls、拒答、截断和中断都不会触发换线路重试。

### 按模型配置参数

在执行目录的 `.env` 中可按渠道和完整模型 ID 设置参数。命令行参数或环境变量显式选择的思考档位优先于模型默认值。用 `uv run video-report-next --provider openai-chat --model org/model --describe` 查看最终预算、输入能力、思考档位和价格，不发生成请求。

```dotenv
VREPORT_MODEL_CONFIG='{"openai-chat":{"org/model":{"context":128000,"max_input":96000,"max_output":48000,"thinking":"high","efforts":["low","high"],"inputs":["text","image"],"budgets":{"brief":8000},"stage_efforts":{"check":"low"}}}}'
```

- 信任边界按渠道划分。API 连接使用上表的独立凭据。可用 `VREPORT_RESPONSES_BASE_URL`、`VREPORT_DEEPSEEK_BASE_URL` 和 `VREPORT_GEMINI_BASE_URL` 指定相应协议的基址。仅填写可信地址并配套替换密钥。自定义基址不沿用官方价格，Responses 的文件、读片和联网查词共用该基址。Codex 使用本地登录。
- 配置按精确 ID 匹配，优先于网关快照、离线目录与[内置默认值](../src/video_report_agent/report_runtime/model-defaults.json)。`inputs` 必含 text，可加 image。支持音视频的协议可同时加入 audio 和 video，或单独用 `native_video` 声明能力。整片工具仅限 Responses 和 Codex，仍需原有授权。`explicit_cache` 控制 Responses 显式缓存。不要给不支持该协议的模型声明这些能力。
- `max_output` 或兼容网关快照中的最大输出直接作为标准精读和 workflow 的写稿预算。阶段设置 `budgets` 优先，最终值受模型输出上限和上下文上限约束。速览默认 6000，标准写稿未配置时沿用旧版预设。回执中 `output_budget` 是计划值，`requested_output_limit` 是实际请求值。Codex CLI 和 `token_field=omit` 无法强制输出上限，后者记录为 null。`max_input` 记录供应商的输入限制供核对，本地不估算分词或裁掉原文，实际输入及输入输出合计由接口校验。
- `budgets` 和 `stage_efforts` 可分别覆盖 standard、brief、workflow、bookmark、select、verify、diagram、check、style、term-search。`efforts` 列出允许的非默认档位，`reasoning=false` 关闭强度参数。Chat 协议可指定 `token_field`（max_tokens、max_completion_tokens、omit）、`thinking_format`（reasoning_effort、thinking、omit）和布尔值 `stream`。thinking 格式在 none 时发关闭开关，其余显式强度同时发送开关和档位。手动 `rates` 与下文兼容渠道的四项单价格式一致，按实际回执型号匹配。Responses 可设置每次查词的美元价格 `search_usd`，自定义端点缺少查词价或手动价格缺项时标记未知。
- 同渠道备用使用自己的完整 ID。跨渠道备用的参数、输出字段与思考档位可分别设 `VREPORT_STANDBY_MODEL_CONFIG`（仍以 openai-chat 为顶层键）、`VREPORT_STANDBY_TOKEN_FIELD` 和 `VREPORT_STANDBY_THINKING`，不继承主渠道的密钥或模型参数。

### 并发调用

嵌入式调用方可以在 `report_runtime.scope.bind(values, reference)` 内解析配置、校验模型和创建任务。只传受信的接口环境参数和不含明文凭据的版本标识。不同上下文独立，退出后恢复原值。独立工作进程需显式传入 `scope.worker_env()`，恢复时核对同一版本，缺少对应配置时停止。不要把环境字典写入任务记录或日志。

### URL 任务的调用摘要和恢复

每次模型请求只在 `model-attempts.jsonl` 追加结构化摘要，包括阶段、模型、时间、用量和错误类别。调用回执用于费用核算。托管任务不写逐轮 request 和 answer 文本副本，独立评测仍保留。普通任务默认不切换。调用方可为托管文字任务显式冻结同渠道备用模型。Responses 还可在明确授权后使用独立 Chat 备用渠道。设置 VREPORT_STANDBY_ENABLED=1 并配置 VREPORT_STANDBY_BASE_URL、VREPORT_STANDBY_API_KEY、VREPORT_STANDBY_MODEL，调用方传入 standby_route() 的结果才生效。任务只保存非敏感模型参数和端点指纹，恢复时核对配置。备用单价可通过 VREPORT_STANDBY_RATES 配置，仅匹配回执中的完整模型 ID，与普通 Chat 价格分开。主写作请求遇到临时连接中断或服务繁忙，先尝试同渠道备用，再尝试独立渠道，各最多一次，共用原调用预算。取消、剩余时间不足 120 秒、认证或内容拒绝不切换。原片、订阅跨渠道及绘图、查证、独立文风校订失败均不触发外部备用。每次尝试按实际渠道记账。

## 开源模型目录、自动识别与估价

内置 [models.dev](https://github.com/anomalyco/models.dev) 的精简离线快照，随包附 MIT 许可。只保留可输出文本的模型元数据。目录用于识别输入能力、上下文、思考选项和美元单价，不能改写请求目标或替你切换供应商。模型目录有记录不表示账号有权限，也不意味着当前接口支持全部模态。生效能力取决于适配器和模型两者。

```sh
uv run python -m video_report_agent.report_runtime --provider deepseek --describe
uv run python -m video_report_agent.report_runtime --provider gemini --list-models
uv run python -m video_report_agent.report_runtime --refresh-catalog
uv run python -m video_report_agent.report_runtime --provider openai-chat --discover
```

- describe 和 list-models 离线读取目录，不需要 Key。doctor 检查本机配置。discover 是显式只读请求，携带该 Provider 的凭据访问模型列表，不发报告材料或调用生成；Codex 不提供此查询。供应商可能不提供列表接口，部分返回的模型也可能不适合写作。
- refresh-catalog 匿名读取 [公开模型数据](https://models.dev/api.json)，成功后原子更新 ~/.cache/vreport/models-dev.json.gz。可通过 VREPORT_CATALOG_PATH 指定缓存文件。VREPORT_CATALOG_TTL_HOURS 默认 0，设成 24 后，启动 Service 或执行生成 CLI 时按过期时间检查一次；失败沿用现有版本。没有守护进程，常驻服务的进程外更新可由显式刷新命令完成。
- 兼容接口优先按配置的 VREPORT_CHAT_CATALOG 目录名匹配，否则要求基址唯一匹配。仅按相同的模型名不能跨供应商套价。未知网关可用 VREPORT_CHAT_IMAGE_MODELS 指定逗号分隔的图片模型 ID，用 VREPORT_CHAT_RATES 指定 JSON，例如 `{"org/model":[1,0.25,4]}`，分别为每百万普通输入、缓存命中、输出的美元单价。可追加第四项缓存写入价。覆盖只按实际回执模型名精确匹配。
- 兼容网关可用 `catalog.discover("openai-chat", details_for=model)` 读取唯一匹配项的上下文、最大输出、图像、推理能力及四项报价。只读取这些字段；基本列表仍返回模型 ID。调用方可在任务作用域内设置 `VREPORT_CHAT_METADATA`，内容为模型 ID 到 GatewayMetadata 的 JSON 映射。兼容请求按[模型配置](#按模型配置参数)计算输出预算。未指定输出参数时仍由网关决定，输入与输出合计是否可用取决于网关分词和媒体开销。
- 手动价格优先于已识别报价。网关单价须明确为 USD/1M 或 USD 与 per_million_tokens，四项明确全零时按零报价估算，不能据此断定实际免费。非零报价单位不明、缺少所需分项或计数不完整时保留未计价。四项全零且总输入和输出有效时，缓存命中数缺失不影响零估值。
- 回执区分 API 估算与订阅等价费用。优先按目录的输入、缓存、输出、音频和上下文分档估算。目录未提供的 12 小时写入等特殊费率仅对已知 OpenAI 型号回退到内置价表，不会更换实际调用渠道。DeepSeek 官方按 UTC 的工作日高峰时段估算，尚未扣除中国节假日，实际以[官方账单](https://api-docs.deepseek.com/quick_start/pricing)为准。用量缺项、缓存未拆清或价格无法确认时不补零，不代表免费。
- 使用 `--transcript transcript.md --image shot.png` 可直接附图，重复指定最多 12 张 JPEG 或 PNG，总计不超过 12 MiB。图像核查只取时间窗静帧，拒绝听觉标签。Gemini 原生视频用 FFmpeg 将所选时间窗转成带原声的 MP4，先以 1 FPS、360p 预处理，再用 videoMetadata.fps 指定抽样。内联请求保守限制为 18 MiB；超限需缩短窗口，不自动上传大文件或换计费渠道。

## 快速使用

以下命令均从 Core 根目录执行，输出目录必须不存在。订阅示例不需要模型 API Key。`video-report-next` 与 `python -m video_report_agent.report_runtime` 使用同一个命令入口和参数。

```sh
uv run python -m video_report_agent.report_runtime --provider openai-codex --doctor
uv run python -m video_report_agent.report_runtime --provider openai-codex --model gpt-6.2-sol --thinking medium --transcript transcript.md --repair --output .local/evals/next-text
uv run python -m video_report_agent.report_runtime --provider openai-codex --model gpt-6.3-astra --thinking low --transcript transcript.md --verify --video source.mp4 --output .local/evals/next-check
uv run python -m video_report_agent.report_runtime --provider openai-codex --model gpt-6.3-astra --thinking low --native source.mp4 --seconds-per-frame 40 --output .local/evals/next-av
```

配置真实 Key 后运行下列生成命令会发送材料并产生 API 费用。URL 自动选源在没有可用字幕时还可能调用云 ASR，独立于模型 Provider。

```sh
uv run video-report generate '视频链接' --runtime next --provider openai-responses --model gpt-6.2-sol --thinking high
uv run python -m video_report_agent.report_runtime --provider openai-responses --model gpt-6.3-astra --thinking low --transcript transcript.md --terms --video source.mp4 --verify --repair --output .local/evals/next-verify
uv run python -m video_report_agent.report_runtime --provider openai-chat --model org/model --thinking default --transcript transcript.md --repair --output .local/evals/chat
uv run python -m video_report_agent.report_runtime --provider deepseek --model deepseek-flash --thinking none --transcript transcript.md --image page.png --output .local/evals/deepseek
uv run python -m video_report_agent.report_runtime --provider gemini --model gemini-3.8-flash --native source.mp4 --output .local/evals/gemini
```

## 纯文字模型核对画面文字

启用可选依赖后，转写 agent 可以调用 `ocr`。它只在有疑问的原句范围内按需抽帧，最多四个位置，每处一到三帧。RapidOCR 在本机识别，丢弃低置信结果，合并同一位置重复读数，画面文字密集时优先保留大字，再按识别顺序返回完整片段，每帧最多 360 字符。模型只收到文字和对应的时间、原句编号。它仍可能读错，不能证明动作或声音。识别失败会向作者说明并保留转写。获取视频仍是使用此模式的前提。

```sh
uv run --extra enhancement video-report-next --provider openai-codex --model gpt-6.2-sol --thinking low --transcript transcript.md --screen-ocr --video source.mp4 --output .local/evals/ocr-example
```

URL 入口通过 `create_run(..., runtime_name="next", screen_ocr=True)` 启用，仅限 B 站转写任务。此功能与原片、发送音画和图像附件互斥。它不会改写转写，也不调用外部 OCR 服务。旧的字幕融合 OCR 仍由转写流程管理。

## 让 Astra 自主读一个 MP4

本地 URL 集成可显式调用 `create_run(..., runtime_name="next", original_video=True, transcript_mode="auto", model_selection=...)`。模型须有原片能力（内置为 Astra），渠道为 Codex 或 Responses，策略为 agent。任务保存 `next_runtime.original`，独立下载带声画的 MP4，跳过转写和 ASR，不使用字幕或音频缓存。精读允许作者选帧，速览不插帧。无法取得合格原片时返回错误，不自动改用转写。托管任务还须由调用方明确授权 original_consent，Codex 和客户端 Responses 为 playback，服务端 Responses 为 upload，任务保存访问方式并在执行前校验。新托管原片精读在入队时记录 stills 授权，允许作者选用本次已返回且可精确解码的画面。无授权的旧任务、精简版和默认公开重排仅保留图注。未找到匹配帧时不替换为邻帧。托管 HTML 使用内嵌图片和静态定位链接，放大控件由站内阅读器绑定，不包含报告脚本、整段视频或本地复核工具。原片不能混用备用模型、辅助取证、原文查词、手动选源或导入字幕。

在独立命令中使用 `--mp4`，或以 `build_session(..., native=True, strategy="agent")` 构建会话后调用 `session.run(None, video=Path("source.mp4"), original=True)`。只读本次文件，不读取旁边的文字稿、字幕、简介或其他视频。无需 Pi。支持精读与 `--brief` 速览。输入须为含原声、起止对齐的 MP4（最长 100 分钟）。插帧、原片核对页、版面复核与独立文风校订只用于精读。需安装 FFmpeg 和 FFprobe。传入 `--attribution` 的单行来源信息及 `--description-file` 中的简介只用于排版。只处理获准发送给所选模型的素材。

```sh
uv run video-report-next --provider openai-codex --model gpt-6.3-astra --thinking low --mp4 source.mp4 --output .local/evals/my-original
```

| 通道 | 文件与权限 | 核验依据 |
|---|---|---|
| Codex 订阅 | 由一次性本地播放器持有整份 MP4。Astra 调用 `movie.watch` 决定起止时间、声音、播放倍速、画面间隔、指定帧和分辨率。仅按请求解码，不预跑 ASR 或生成画面表。关闭其他应用、插件、命令和委派 | 配对本次播放器发出记录、CLI 工具完成事件和参数。大附件在 CLI 事件中可能被缩略。记录输出音轨区间、倍速、实际帧时间和复听时间，不能证明模型逐字听懂 |
| Responses 客户端 | 选择 `--video-execution client`，保留完整 MP4，使用 API 凭据按需发送音画 | 仅当后续请求成功完成时记录已送达的帧时间和音频区间 |
| OpenAI Responses 服务端 | 选择 `--provider openai-responses` 会上传视频、使用 API 凭据并产生费用。每个文件只上传一次，传 `input_video_reference`，由原生 `video_read` 在服务端取材。各文件使用结束后尝试删除，另请求一小时过期 | 读取请求必须标明本次上传的文件编号，并按调用标识核对返回的画面时间及音频起点。服务端不提供已解码时长，故音轨覆盖秒数为空。带声音返回的请求范围仅用于粗定位。若清理未确认，检查本地回执里的 `playback.upload` |

URL 原片下载在 yt-dlp 解析出格式后、传输媒体前选档。选择 MP4 视频轨与 AAC 音轨或自带声音的 MP4，允许 H.264、HEVC 和 AV1，同一画质优先 H.264。按文件大小、估计大小或码率与时长估算音视频合计，并留 1.5% 封装余量。在 480 MB 预算内优先 1080p，再选 720p。标题明确属于口播、访谈或动作实拍且没有技术图文提示时，允许继续降到 480p。类型不明按保留细节处理。分类仅根据标题，不能识别片中所有内容。没有匹配格式时沿用下载器原有兼容选择。下载和重试仍受同一下载预算限制。

Responses 服务端模式上传前同时检查时长、文件大小和调用预算。超过 12 分钟且至少允许两次调用时，即使文件小于 480 MB，也按约 10 分钟一段规划，按总时长均分并就近取关键帧，段间重叠约两秒。预算为 2–4 次时最多分两段，5 次最多三段，默认 6 次最多四段。因而更长的视频每段也会更长。只有一次调用时不按时长切分。分段会增加请求次数和可能的费用，仍受任务总时限和调用上限约束。

优先无重编码切分，逐段复核 480 MB 预算、时长和声画对齐。按时长切分失败时逐段转码。未触发时长切分的超预算文件，技术图文和未知类型优先按字节位置切分，切分不可行时转码，口播实拍和低分辨率素材直接转码。转码使用 H.264 15 fps、单声道 AAC，按前述类型分别最多 720p 或 480p。复核失败时不上传。Files 单文件硬上限 512 MB。

每次请求只绑定一段，前段保留同一作者的带时间笔记，末段统一交稿。各段都须提供声画证据，按段偏移恢复原片秒数，仍只输出一份报告。超过 600 秒的段提示模型优先选择代表性原声，单轮合计以 600 秒为目标。文件边界由程序限制，段内取样和返回量由托管工具决定。取图从实际送读的文件解码。临时副本限于本次输出目录，用完清理。Astra 原生 URL 任务完成、失败或取消后立即清理下载的源媒体和下载残片，不参与七天留存。已生成的报告和内嵌截图保留。独立命令传入的本地 MP4 由调用者管理，不会被删除。Codex 本地播放器无需上传，不为满足 Files 限制额外切片或压缩。

在各条原片路径中，300 秒及以上的文件建议先均匀看 8–12 帧，再在图表处取高清帧、在快速动作处短时提高帧率。服务端读片只提供 video_read 工具并设置 tool_choice=required，提示分开读取画面与原声。按文件核对实际返回的音画，长片至少要有三个间隔不小于 30 秒的画面整数秒，避免只有片头或同一镜头的连续帧就算完成。它是取样下限，不能证明覆盖全片。分段时还会在完整时间轴核对。精读图注必须引用确实看过的那个整数秒，音频区间不能单独证明画面。此检查不判断任意自然语言中的视觉陈述是否属实。

Astra 6.3 原片精读在 Codex 订阅、Responses 客户端与服务端共用[时序写作提示](../src/video_report_agent/next_report/chronological.txt)。取材可以跳看和回听，成稿按视频实际讲述和展示的顺序展开，包括倒叙和交替叙事。提示要求保留原有分组、独立条目的名称与定位，后续修正写在出现处。分轮时按时间记笔记。开启插帧后，优先选取对应片段中有助于辨认对象或变化的画面。程序核对引用和帧来源，无法保证逐项覆盖或严格有序。速览与转写不使用这套时序提示。

首轮保留原片顺序、分项、标题、事实和排版要求。可用轮次充足时，作者还会看到[选读目录](../src/video_report_agent/next_report/guides)。需要细则时，在已有的 `bookmark` 或 `review` 动作中选一至两份，例如 `{"action":"bookmark","guides":["逐项","推导"]}`，下一行仍须提交时间笔记。分段上传时可在前段笔记首行使用同一格式。程序把所选细则放进后续写作提示，首次有效选择后不再列出目录。选项无效或重复请求不影响已经通过检查的笔记或稿件。回执 `stages[].guides` 记录实际选取的名称，忽略请求时记录 `guides_ignored`。

材料齐全时可直接交稿。选读不增加分类调用，不改变读片和交稿预算。单轮交稿无需选读，最后一轮不再提供新选择。多轮时仍会发送已选细则和相关笔记，实际总输入还取决于音画取材和重读。

各通道均由同一位作者决定如何取证、组织文章、保存、审稿、局部修订与提交。原片引用填写整数秒数，内部转为按秒索引。使用已返回的声音或画面定位，不给作者伪造转写。不接受只打开元数据、只看到画面或只听到声音的原片报告。材料不足时失败，不切换模型、输入模式或计费渠道。长片可用 `bookmark` 记下原片秒数、证据和待核问题，带着笔记在新一轮继续，旧附件不重发。场景发生变化时原作者自行选择是否回听。编辑阶段不自动再发视频，有需要可用 `reopen` 主动重开。作者仍能选择精读组件。此模式不另派没有原始材料的绘图模型。

Codex 订阅的本地播放器仅响应受控取材参数。取图默认宽度参数为 1600 像素（按长边等比缩放），模型可显式调低。默认按选定区间返回连续原声。作者也可以在一次请求中指定多个时间点或等距看画面，并用 `excerpt` 选择从每个时刻起听几秒。不等长的听辨片段可用 `ranges` 批量请求，例如 `[[6,12],[48,80]]`，不必逐个来回。重叠区间先合并，间隙不能用作证据。由播放器记录真实返回位置，文末说明列出不重复的原声秒数，不据此断言理解程度。相同读法不会反复返回，已听过的区间可明确选择局部复听。一次至多 48 帧，编码后单次材料不超过 15 MiB，每个播放器编码后累计不超过 64 MiB。按 [64 MiB 解码容量](https://developers.openai.com/api/docs/guides/audio-understanding)为 24 kHz 单声道 16 位音频预留编码余量，每轮最多 1320 秒实际播放量，按请求区间除以倍速累计。订阅客户端可能省略单次过大的音频结果，因此一次最多播放 960 秒。同一轮可以继续调用。按原片时间定位，声音按单声道 16 kHz、32 kbps MP3 传输。过大的请求返回提示供作者调整。限制保护传输和内存，不表示会读满。模型选取的音画可能稀疏，快听、口音、遮挡和远离镜头的文字仍可能造成误判。订阅与托管 API 的内部工具、时间及实际账单需要分别验收。

成稿在 `report.html`，用量和时间线在 `receipt.json`。外层 `calls` 包含失败和返工，`playback.reads` 是内部取材，两个计数不可相加当作账单。订阅只作等价估算。出现订阅重连提示时，只接受其后新产生的回答和完整的结束回执。超时不交稿，尽可能保留已完成的取材记录，缺失用量仍为未知。含多次取材的汇总输入跨计价档时，单次上下文大小未知，`api_equivalent_range` 分列短、长上下文情景，命令行保守报上界。来源目录、点击过的时间和结构校验都不能替代事实审阅。参见 [视频工具协议](https://developers.openai.com/api/docs/guides/tools-video-understanding)、[文件生命周期](https://developers.openai.com/api/reference/resources/files/methods/create)和 [Astra 价格](https://developers.openai.com/api/docs/models/gpt-6.3-astra)。

Codex 订阅取材时，如果原片一次能按原速听完，建议作者先听原速，把操作要求和语气听准。长片可自行合并相邻取材区间，精读按讲述顺序保留时间笔记。倍速和复听位置始终由作者选择。Responses 两种执行方式均不套用订阅的容量和倍速参数。

### 原片图例

选图时分开记录画面细节与同期解说、字幕。图注只描述该帧可见内容，背景和推断留给正文。跨轮引用对照同秒画面笔记，无法确认时补看或放弃配图。程序校验帧来源与时间，不能自动判定图注语义是否准确。

`--mp4` 可另加 `--stills` 允许原片画面随本地 HTML 保存。默认不带图，分享前确认画面可授权且不含敏感资料。作者按内容选用通栏 `p.still`、居中 `p.still-compact` 或与前文并排的 `p.still-side`。连续两个顶层 `p.still-pair` 可用不同秒数对照同一对象的两种状态。每节最多一次双帧或图文并排，连续画面不接连缩小。两者冲突时优先保留显式双帧对照，单图居中，窄屏按原顺序堆叠。未成对的画面独立显示，缺图仍保留图注。图文并排没有合适短段或上一张已并排时，改为居中显示。程序只接受一个实际取过画面的整数秒编号，用同一帧的显示时间戳从原片重取长边不超过 960 像素的 JPEG。只有音轨的时刻须补取画面或删去没有依据的图注。已看到画面但图片重复、同一秒有不同帧（含局部裁剪）、只看过局部、重取帧不匹配或累计超过 6 MiB 时只留可独立阅读的说明。已嵌入和降级情况见 `playback.stills`。读者可点击放大、用左右箭头切换、按 Esc 返回。`render_standard(public=True)` 保留图注文字，默认移除原片图和交互脚本。原片精读显式传入 `allow_stills=True` 可保留图片，交互由外层阅读器提供。

### 在本地对照原片

给 `--mp4` 加 `--review-player` 会在 `report.html` 旁另存 `review.html`。也可以传入 `session.run(..., original=True, review_player=True)`。这一步只增加本地排版，不追加模型请求。

```sh
uv run video-report-next --provider openai-codex --model gpt-6.3-astra --thinking low --mp4 source.mp4 --review-player --output .local/evals/watch-and-check
```

打开 `review.html`，选择生成时的同一份 MP4。点击段落、表格项或图注，按作者标注的原片秒数定位。多处依据可切换时间，也能向前回退五秒听上下文。用「上一处」「下一处」依次检查。画面识别和时间标注均可能有误。

核对页只使用浏览器本地文件，不保存文件名、原片路径或视频内容。它按文件大小和时长提示明显不匹配，无法判断两个相同大小和时长的文件是否为同一份。如果浏览器只能解码声音，仍可按段回听。要看画面，需使用支持原片编码的浏览器。若同时开启 `--stills`，两份 HTML 都会保留获准嵌入的画面。分享时只交付经过检查的阅读稿。公开渲染不包含核对界面。

### 客户端读片

使用 `VREPORT_VIDEO_EXECUTION=client` 或独立命令的 `--video-execution client`。嵌入式调用在 `build_session` 设置 `client_video=True`。仅适用于启用原片能力的 Responses agent，任务在创建时记录 `next_runtime.video_execution`，无此字段的既有 Responses 任务保持 server。两种方式都使用 API Key，客户端不会调用 Files 或切换为上传、订阅或转写。

按 [OpenAI 客户端读片协议](https://developers.openai.com/api/docs/guides/tools-video-understanding)提供单一视频引用。Astra 选择音画和时段，本机或隔离任务容器中的 FFmpeg 只执行通过校验的请求。可查询元数据，先裁剪再缩放 JPEG，按实际时间戳交付，原声为单段 M4A。若指定秒数只有局部裁剪画面，报告仅保留图注，避免展示未查看的区域。区间含起点、不含终点。每批工具结果合计最多 240 秒音频及 2.5 MiB 编码媒体，单次最多 48 帧，帧边长至多 1920，总计至多 3200 万像素，沿用播放器单次 15 MiB 编码数据限制。无效选窗返回简短原因，供模型缩小范围。文件标识错误、调用编号重复或单批超过八个工具请求时停止。

- 使用 `store=false`。默认通过 [Responses WebSocket](https://developers.openai.com/api/docs/guides/websocket-mode) 在同一轮复用连接。每 15 秒发送心跳，等待心跳响应最多 30 秒，心跳不延长单次请求时限。连接仍有效时用上一响应编号只送新增结果，减少重复传输，不保证减少计费。重连时按顺序重放本轮前文、加密推理项、工具调用和结果。HTTP 模式每次均重放本轮历史。2.5 MiB 限制针对一批新增媒体，不涵盖重放、协议及文本开销。每轮最多 1080 秒音频、64 帧、16 MiB 编码媒体。最多六批工具请求，连续两批读不到有效音画也会关闭本轮工具，让作者交稿或用 bookmark 写时间笔记。下一轮保留笔记与已核验时间，不重新发送历史音画。整片可回看，仍需满足声画证据要求。
- 设 `VREPORT_MAX_CALLS=N` 时，写作、校订等共 N 轮，另有全任务共享的 3N 次工具往返和断流接续，最多 4N 次 Responses 请求，默认 24 次。每次请求独立记录用量与计价，重放也可能产生输入费用。回执的 `video_budget` 可核对预算。仍受任务总期限限制。
- 托管任务在同一进程内断流或连接上下文失效时，全任务最多补发一次当前请求，复用已解码的结果，不重复执行已完成的工具。超时、拒绝、取消、余额不足和进程退出均不自动重试。未收到后续成功响应的结果不进入 `playback.reads`。独立 CLI 不补发。
- `run.trace.jsonl` 记录 video_read 时间与安全摘要，`calls[].client_video` 和 `model-attempts.jsonl` 记录所属轮、工具步、历史媒体大小、调用结果和拒绝原因。`response_stream` 标明传输方式、客户端关联编号、发送阶段、请求字节数和本地发送完成时间。WebSocket 另记是否增量、可见的关闭码和心跳延迟。同一连接的请求共用握手关联编号。HTTP 的本地写完不能证明对端收到全部内容。不会把媒体、原始推理项或文件路径写入这些诊断。音频区间只能证明材料已提供，不能证明模型理解了全部内容。

## 两种输入，共用一个作者

用户在开始前选好材料与可用权限。程序固定渠道、模型和思考档位，不允许模型切换输入模式、替换原片、启动其他 Agent 或执行 shell。

| 入口 | 初始材料 | 可选取证 |
|---|---|---|
| `--transcript transcript.md` | 带时间和 unit 编号的完整转写 | `--terms` 开放原文查找和简写编号精读的[按需查证](#按需查证与局改)。只有 `--verify --video source.mp4` 才允许按编号采样原片。单独提供 `--image` 会把指定图片附在首轮，后续可用 `images` 再读 |
| `--mp4 source.mp4` | 整片读取权限，无 ASR | Astra 使用上文的原片工具自主选取声音和画面 |
| `--native source.mp4` | 原片的可选时间段目录，无 ASR | Astra 或原生音视频 Gemini 可选一段或多段，之后还能在允许范围内定点复查。仅有一轮预算时直接附上所选采样方案的全部材料 |

兼容模式 `--native` 在 Codex 订阅下需要上传所选音画窗口，视频工具会分页。运行前请预留读取时间。每个窗口按临时文件核对来源、时间范围、音轨、画面及续页链，缺页或只读元数据时不接收为完整窗口。`media_reads` 为工具读取次数，`verified_windows` 为通过校验的窗口数。它们不能证明模型已理解全部事实。Codex CLI 单次执行超时为 900 秒，不含之前的转码，超时不会自动换为转写或付费渠道。

URL 的 `generate --runtime next` 走转写入口，`--term-correction` 和 `--visual-enhancement` 分别开放原文查找和局部媒体核查。公开任务禁止媒体核查。原生模式从本地文件启动。只有明确开启联网工具的 Responses 转写任务允许查词。

```mermaid
flowchart TD
  Text[转写及授权范围] --> Session
  Native[原生音画时间段] --> Session
  Session[固定 Provider、模型与预算] --> Author[作者选择下一步]
  Author -->|请求材料或操作稿件| Gate{权限、参数和剩余预算}
  Gate -->|允许| Tool[取材、保存、审阅或编辑]
  Tool --> State[更新证据、草稿和反馈]
  State --> Author
  Author -->|提交或修改后提交| Check{检查结构和引用}
  Check -->|通过| Render[程序排版并交付]
  Check -->|未通过| Limit{还有预算}
  Gate -->|拒绝| Limit
  Limit -->|有| State
  Limit -->|无| Fail[保留回执，不发布草稿]
```

[Writer](../src/video_report_agent/report_runtime/agent.py) 每轮只接受一个动作。第一行是 JSON，需要正文时另起一行写语义 HTML。直接输出 HTML 等同于提交。所有 Provider 都可以只返回文本，无须支持原生函数调用。工具表按任务权限和模型能力构建，未注册的动作、额外参数、未知编号和越界时间均被拒绝。

| 动作 | 作用 |
|---|---|
| `abort` | 材料无法支撑主旨或只有标题简介可懂时，返回 `{"action":"abort","reason":"TRANSCRIPT_UNINTELLIGIBLE"}`。任务以输入失败结束，不切换模型。可理解的外语材料正常写成简体中文报告 |
| `find` | 按字面查询转写，返回匹配处与相邻原句 |
| `frames` / `clip` | 取静帧或带原声的片段。模型指定 unit，可加单元内的绝对秒数 `at`。只有图片能力时不能取原声 |
| `save` | 校验并保存全稿，供后续修订。原稿仍在本次目录 |
| `review` | 可附新稿，保存后返回结构计数与跨全文抽样的出处。由同一作者判断错漏 |
| `edit` | 替换草稿指定行，允许设置 `submit=true` 当轮提交。无效修改不覆盖有效稿 |
| `revise` | 精读可对已保存草稿或尚未通过的初稿，按原始行号一次替换多处，整稿校验成功才生效。可用 `submit=true` 当轮提交 |
| `submit` | 交付所附正文或已保存的稿件。通过校验才生成最终 HTML |

例如，原文只有一个清楚的结论时可以当轮交稿。遇到读数分歧时，作者可以先查两处画面，保存草稿后对照原句，再回听其中一句，最后只改一行并提交。程序没有为不同视频指定不同的步骤。

### 转写中的编号和秒数

Next agent 的纯转写精读默认让作者看到逐句编号和原文，例如 `[12] 风扇停了。`。所有语句、顺序和归属保留。起止秒数留在本地，避免作者把秒数写成单元编号。程序核验简写编号、恢复原始标识，并用原始时间排版。编号重名或无法无歧义转换时保留完整格式，不按时间猜测引用。仅开启原文查词时，查找结果也使用一致的编号。启用画面核查、附图、旧 workflow 或速览时保留完整原文格式。

独立命令用 `--keep-timecodes` 保留逐句时间。嵌入调用使用 `build_session(..., indexed=True)` 明确选择，URL 新任务把选择冻结在 `next_runtime.indexed`，旧任务缺字段时沿用原格式。查看 `receipt.json` 的 `indexed` 可确认是否实际生效。即使作者没看到时间码，同一会话也不能调换绑定的来源。缓存仅使用固定的作者输入，不掺入草稿和取材记录。

### 任务权限与交付检查

URL 任务的 Next agent 只有同时开启术语纠正和 `VREPORT_TERM_SEARCH=1`，且选择 OpenAI Responses 才提供 `lookup`。作者只能提供本次原句中的连续短词和编号，程序拒绝无来源或疑似网址、长数字的请求。至多一次搜索，只把词语交给当前渠道，取回有引用的来源标题辨名。标题和网址留在本次回执中。未取得来源就保留原表述或省略疑点。外部材料不能替代原句支撑判断。查词占一轮，至少留一轮交稿，搜索工具费和模型用量分别记录。原片、订阅和跨渠道备用不提供这项搜索。

`report_inspection` 可检查实际交付的 920 和 390 像素页面，记录页面溢出、缺图与可疑布局到 `next/inspection.json`。页面整体溢出、资源加载失败或缺图阻止交付。可滚动表格中的宽单元格只作复核提示。速览交稿检查 2400 字正文上限。默认情况下，高思考档 Responses 独立校订的输出预算为 6000，其他路径为 2000，失败保留原稿。

`VREPORT_TASK_ISOLATION=docker` 复用任务监督和清理机制。仅将本次作者材料、日志及必要媒体挂入隔离目录。模型路由凭据由标准输入传递。禁止在此模式挂入个人订阅登录态。原片上传得到文件编号后立即保存待清理回执，中断后仅在原渠道凭据核验通过时补删。无回执或服务不可用时无法证明远端即时清除。恢复时需要先确认任务容器及网络已经释放。

### 按需查证与局改

使用简写编号的转写精读，在 `--terms`（URL 为 `--term-correction`）开启时，作者可以随 `submit` 提交 `check` 原句编号数组。优先选择跨段合并、同数异义、方向或推导可疑的地方。没有疑点可省略。此前的 `find` 仍能在起草前按字面查词，`review` 可回读全稿。二者会把完整来源带回下一轮，适合需要更多上下文的情况。

新动作在有效成稿和必要的版面复核之后执行。按作者选点顺序取对应稿件行、绑定的原话与前后邻文，控制在约 6000 字符的材料预算中。不把全文或原片再发一次。只让同一作者对有问题的行返回局部替换和依据。程序核对行号、原文字段唯一性、来源范围与 HTML 结构；数字、归属和因果是否正确仍需要语义复核。标题、图注、代码和无法单独定位的行不改。带数字的指代在原话中仍不明确时，保守拦截将其具体化的候选改动。保留已有绑定，补入新依据。明显冲突可纠正，有两个成立的口径可并列说明。摘录未提及，不足以证明原稿错误。

局部查证 `check` 默认单独请求最多 4096 个输出 token。模型支持 `low` 时，查证将 `medium`、`high`、`xhigh`、`max` 和 `ultra` 降到 `low`，其余档位沿用原配置。主稿、图示和文风校订的档位不变。兼容 Chat 仍遵守渠道上限和省略参数的配置，Codex CLI 不强制执行这个 token 上限。

一次查证最多增加一个请求，仍在原调用上限内。优先保留作者已申请的图示及显式校订所需预算。Codex 订阅可同时处理互不依赖的局部查证和图示，两项使用独立请求和回执编号。其他渠道串行。耗时按整篇实际经过时间统计，费用按全部请求求和。查证前稿见 `before-check.txt`，查证后稿见 `draft.txt`，选点、取回范围和改动行见 `receipt.json` 的 `check` 阶段。

排查时先看 `run.trace.jsonl` 的 `check` 阶段结束事件。`kept` 表示检查完成且无需改动，`revised` 表示已修改，`skip:*` 表示跳过，`fallback:original` 表示检查失败或建议未通过校验，保留原稿继续交付。回退时查看 `failure_reason`，例如 `invalid_check_json`、`invalid_check_format`、`no_valid_edits`。托管任务可按调用序号在 `model-attempts.jsonl` 核对 `thinking`、`requested_output_limit` 和请求失败原因。仅当供应商明确报告输出受限时才记作 `output_token_limit`，对应 Responses 的 `max_output_tokens`、Chat 的 `length` 或 Gemini 的 `MAX_TOKENS`。未说明原因的未完成响应记为 `incomplete_response`，不根据用量猜测。诊断字段不保存供应商返回的任意错误文本。

### 独立文风校订

独立 CLI 和 `generate --runtime next` 使用 `--style-edit` 开启，默认关闭。仅限 agent 精读。Python 用 `build_session(..., style_edit=True)`，URL 用 `create_run(..., next_style_edit=True)`。任务保存 `next_runtime.style_edit`，旧任务和 Pi 的顶层同名设置均不会授权 Next 校订。

先成稿并完成作者申请的绘图，再用剩余预算发一次独立请求。沿用本次模型、思考档和计费渠道，只提供正文文字片段，不发原片、转写和作者对话。校订只提局部替换，复用文风合并检查，保护数字、公式、来源、图注与结构，另核对部分人称和限定词。程序不能保证语义等价。首次稿在 `draft.txt`，开启后的实际交付正文在 `final.txt`，`receipt.json` 中的 `style` 阶段记录采用、未变、预算不足或失败回退。验收时按[编辑偏好](report-editorial-preferences.md)复核实际改动。

### Standard 写作与排版

独立模块及 URL 入口在选用 Next、agent、精读时自动使用 Standard。转写和原生音画共用事实边界与结构校验。速览、旧 workflow、离线导入与默认 Pi 生成保持原有入口。排版本身无需模型调用。

Astra 自主读原片（`--mp4` 或 URL 的 `original_video=True`）的精读与速览均使用[独立渲染器](../src/video_report_agent/next_report/light.py)和[轻量模板](../src/video_report_agent/next_report/light.html)。按原片取证路径选择，页面不读取常规精读或速览模板。来源、截图、时间链接沿用已有校验。单人自述从亲历者视角直接讲动作和结果，导语和正文省去重复的“我”，有歧义时保留。两种模式的页脚均将简介、视频来源和取材说明合并到默认收起的“更多详情”，旁边显示 `vreport.tri4t.xyz` 主页链接。精读共用[轻量正文格式](../src/video_report_agent/next_report/light.txt)，按[原片时序](../src/video_report_agent/next_report/chronological.txt)组织。需要逐项对照时保留原有分组、编号和版本，导语只交代范围。各项先写对象、条件和目标，再展开过程与结果，必要时在该项开头配原帧。原片精读正文用 `strong` 加粗名称或关键词，`em` 为关键条件或转折加黄线，两者互斥。材料齐全时可首轮提交。按约三分之一片长读完取舍，图注不计入正文建议篇幅。作者自主决定哪些已读帧值得配图，保留章节和截图时间。速览保留无图、浅色和原有正文上限，以更短的篇幅直接交代结论和例外。速览沿用普通表格、短标签对照和编号列表。写作篇幅建议不截断正文。页面按每分钟约 350 字估算阅读时间，视频来源及简介放在文末。

原片精读先看读者需要在哪一处比较、逐项查找或追踪变化。作者在带稿动作的 `visual` 字段简记具体关系与选型，也可以保留连贯叙述。这个字段不展示给读者，不触发绘图或增加调用。组件替代相应列举，保留条件、归属、原有分组与逐项秒数，不设使用次数。多字段比较仍用表格。

| 读者的问题 | 表达方式 |
|---|---|
| 同一问题有哪些不同答案 | `dl.comparison` 双栏对照 |
| 几个同口径数字相差多少 | `dl.metrics` 对齐读数和单位 |
| 各项条件、对象或线索对应什么结果 | `dl.mapping` 按行对齐标签和说明 |
| 事情经过了哪些关键转折 | `ol.route` 用细线连接各阶段，不额外暗示因果 |
| 要按什么顺序做 | `ol.steps` 编号标出相互依赖的操作或推导 |
| 画面中的对象发生了什么变化 | 两个相邻的 `p.still-pair`，须开启[原片图例](#原片图例) |

Astra 读转写、实验性 `--native` 分段取材及其他模型继续使用原模板。下文的完整组件库和目录适用于常规 Standard。

独立命令的 `--check-layout` 让作者在有效交稿时收到一次针对性版面提示。`--mp4` 和使用简写编号的转写精读默认开启，可用 `--no-check-layout` 关闭。超过单次原声读取时长（16 分钟）的原片和使用简写编号的转写，只把有行号的草稿和局部提示发回作者。只允许在拥挤段落之间插入简短的三级标题，原有正文、组件和绑定须原样保留。其他输入需显式开启，Python 接口用 `session.run(..., check_layout=True)`。新 URL 任务按编号模式保存 `next_runtime.check_layout`，缺字段的旧任务保持关闭。

程序按 Standard 正文栏宽和字号估算行数。相邻普通段落各至少约三行，连续三段以上合计达到十二行时，在回执中记下疑似拥挤的位置数。估算不代替浏览器检查。还有调用余量、尚未主动审稿，并能为作者要求的图示留出一轮时，才让原作者看这些段首。作者可保留现稿或用 `edit`、`revise` 局部调整。这会消耗一次同模型调用，不重发视频。

程序比较修改前后解析出的正文块。正常返回的修改若无效、越过提示区域、增加章节或媒体、整篇重新提交或丢掉已有来源编号，保留本次已经通过结构校验的交稿并记录 `kept_submission`。可选排版复核前原子保存已验稿，原片模式先释放远端上传，再复查剩余时间。请求失败、回答无效或复核阶段要求终止时保留已验稿，记录 kept_submission，不启用备用渠道。用户取消、进程被终止或交付检查失败仍不会发布。出处数量和行数不能证明改稿质量。

- 每轮都发送[共用编辑要求](../src/video_report_agent/next_report/writing.txt)的内容部分与[精读组件说明](../src/video_report_agent/next_report/standard.txt)。作者决定主线、论据、例子、分歧和章节。优先在起草时集中核对，发现具体疑点可用 `review` 回读。程序提示较长的未引区间、收尾原文、连续正文的起点和可能拥挤的组件项。是否漏了前提、分歧或回话要对照原意，不能根据引用密度判断。程序不设审稿关卡，作者仍可直接提交。
- 沿用 Standard 的最小充分展开。不连续堆积三段及以上的大段文字。短流程可用 `ol.route`，程序复用模板的 `steps-route`，窄屏纵排。对照、映射、步骤直接承载关系，删去相邻重复解说，保留决定性的例证、条件与推理。组件和全篇都不设数量或篇幅目标。允许绘图且预算够时，作者可用带稿动作的 `visual` 短字符串标记表达选择，原始动作留在本地回答中。这个字段不触发绘图，也不进入正文。
- 多处修订用 `{"action":"revise","submit":true}`，其后每段以单独一行 `@@ 3-4` 这样的原稿起止行号开头，下一行起写完整替换内容。行号从 1 起，两端包含，按序且互不交叠，每段可换成多行。保留其余行。未通过时保留上次有效稿。单处可继续用 `edit`。
- 程序从通过校验的语义 HTML 重建正文。分类、依据、观点、对比、同口径数字与百分比均用 `dl` 表达，每个 `div` 包含一对 `dt` 与 `dd`，定位在正文项上。组件不限制同组项数。长定义改用整组通栏详解。百分比横条共用 0–100% 刻度和等宽轨道，数字单独对齐。任一项缺少单个有效百分数时整组回到文字。列表、表格、解释框和归纳框同样按内容选用。模型不能传入 CSS、脚本和任意页面属性。
- 在步骤、分支或对照项中，作者可用 `dl.pairs` 就地列出短条件和结果。句中或单元格内的 `strong.diff` 只强调有意义的差异。见[组合示例与适用范围](standard-components.md#在读者需要比较的地方呈现差异)。原有 `dl.metrics` 在窄栏里有三项及以上时按行对齐名称和数值。
- [程序渲染器](../src/video_report_agent/next_report/standard.py)直接复用 Pi 的 Standard 母版，补齐题头、归属、章节链接和深浅主题。章节时间取本章所引原文的最早起点和最晚终点。报告保留内部来源标识、章节时间、导航和图示缩放。公开导出不带脚本。
- 标签和引用出错时反馈正文行号。表格可在行或具体单元格标注依据，逐个校验。初稿未通过时，作者可以根据行号执行 `edit` 或 `revise` 后直接提交。连续修正不丢失前一步，已有有效稿只有在新稿通过后才会更新。启用 `--repair` 时本地还可去除紧贴强调标签开头的零宽空格。Next 精读写稿的每轮输出预算包含推理，按[模型配置](#按模型配置参数)计算。

### 可选图示与来源说明

- Next 的 agent 精读默认允许按需画一幅图。若还有可用轮次，作者可以在需要图的位置写带真实 `data-source-units` 的顶层 `p.diagram`，句子本身能独立说明关系。正文通过后才请求绘图，不重发全文。只传图注、绑定原文和所引的已确认局部观察。绘图以图注中的关系为主题，在简化节点时保留重要分流、回路与成立条件。原生模式缺少可用观察时保留文字。图示沿用已绑定的 Provider、模型和思考档，不继承 Pi 的凭据或绘图模型。
- 图示占用同一总请求预算。只剩两轮时，作者在当轮提交含图稿和继续回读或取材之间选择。没有可用音画观察且没有待处理素材时，原生模式不提示选图。绘图调用单独在 `receipt.json` 记录 `diagram`。无余量、不合规或绘图请求失败均保留文字。生成的静态 SVG 经过校验才作为内嵌图片显示。程序不能验证图中的事实或所有遮挡。模型可以不画。可在独立命令和 `generate` 使用 `--no-diagrams` 关闭。URL 队列在 `next_runtime.diagrams` 固定许可，缺字段的旧任务保持关闭。顶层 `diagrams` 专用于 Pi。
- Next 的精读和轻量阅读页均不含链环、转写查看面板、全文搜索或原始记录。核验仍使用运行目录内的材料和 HTML 的来源编号。已有静态文件不会自动改变。
- 转写精读题头保留作者、标题与原链接，简介紧随题头。速览在正文后使用单个“更多详情”折叠区，合并简介、视频来源和取材说明。文字稿来源以中文放在精读的“来源说明”或速览的“取材说明”里。URL 链路在渲染前从任务或下载元数据读取简介，独立 agent 两种模式均可传 `--description-file video-description.txt`，只用于排版，不发送给作者或绘图模型。缺少简介时不编造，不显示空的简介区。
- 章节时间打开原站详情页。B 站截图时间在新标签页打开[官方外链播放器](https://player.bilibili.com/)，保留分 P、按秒定位并请求暂停。YouTube 截图使用原站定位。预览容器的 iframe 和报告响应的 CSP 沙箱都必须允许新标签页独立打开原站。

### 证据、预算与失败

- 原文与媒体分开保存，转写不被改写。正文用 `data-source-units` 绑定单元。引用 `data-source-evidence` 的 av 编号须在同处引用对应 unit。原生模式禁止引用未提供过的片段。程序能确认发送范围，不能保证模型读懂了材料。
- 取材附件默认仅传给下一轮。若附件返回后的动作无法解析或观察无效，保留取材记录，可用 `replay` 在预算内重读一次。模型可在该轮的动作里附 `observations`，每个窗口一条，可标存疑。程序绑定真实的编号和时间。没有文字观察时，`media` 只记录提供过的材料，不代表模型看到了某个事实。静帧不接受声音观察。
- 原片交稿缺少画面或原声时，下一轮自动重新开放同一原片，提示补读缺失通道，允许核对后用空正文的 `submit` 重新校验原稿。分段读取为后续每段各保留一次请求。声画已齐且仅有已关闭的前段图注缺少帧时，作者依据已核验画面修改或删除图注，不再请求末段视频，仍须通过原校验。补读计入总预算，不跳过音画和正文校验。同一缺口连续两次补读无进展时提前停止。分段分别计算进展，前段缺失时间笔记可在余量内重取一次。回执分开记录请求通道、可用的帧率与尺寸、实际帧时间、音轨起点、缺失通道和停滞次数。请求参数没返回时保持未知。
- 音画不全时保留首次非空稿 evidence-first.txt、可继续修订的 evidence-draft.txt 和最近一次候选 evidence-revision.txt。补读中整篇替换不能缩减已解析的章节、正文段落和引用绑定数量，确需删减可用 edit 或 revise 明确范围。save 暂存为 saved.txt，正式通过校验后写入 draft.txt。均在任务内部 next 目录（独立运行在输出目录），不会直接发布。生成完成后清除未提交与待核验副本。中断恢复只归档，不自动重新调用模型。
- URL 任务每次请求前检查总截止时间。原片请求、可选排版及辅助调用不足 120 秒时不再发起，普通文字请求不足 15 秒时停止。传输超时按剩余时间收紧，原片预留 45 秒、文字预留 10 秒用于收尾。下载、转码、供应商调用与本地交付仍共用任务总时限，进程外监督保留硬截止。
- OpenAI Responses 的单次流式请求从发起到收到终止事件共用一个总时限，原片 900 秒，其他 240 秒。Files 上传每个文件另限 240 秒，删除最多 30 秒，均按任务余量收紧。连接静默、心跳或持续传输不完整的行都不会延长时限。原片上传或读片超时按 `execution_timeout` 结束该次调用，记录 `timeout_phase`（`upload` 或 `responses`），不重试、不切换渠道、不降级转写。缺失用量按未知处理，客户端中止无法证明上游停止计费。
- 服务端上传的托管原片任务在同一写作进程内最多自动补发一次中断的读片请求。仅限已确认上传、还未收到终止事件的 Responses 请求，包括响应头前断开、读连接重置和流提前结束。原模型复用同一文件、已确认的声画证据、笔记和草稿，根据剩余次数重新生成提示，不拼接半截输出。补发是新的上游请求，可能再次计费，两次都占用原有调用预算，任务截止时间不变。为后续每个文件保留一次调用，补发和每个后续文件在决策时至少各需 120 秒。已取消、超时、收到错误状态或明确拒绝、上传失败、可选复核及独立 CLI 均不补发。不切换模型或改走转写。进程退出后不能据此续跑。
- 补发的 `request_started` 标记 `recovery_action=retry_model`，与回执一样以 `retry_of` 指向中断的调用编号。原调用保留失败记录和未知费用。`stream_interrupted` 只记异常类名，`response_stream.bytes_received` 与 `events_received` 分别统计响应体字节和已解析的 JSON 事件。
- `receipt.json` 的 `playback.upload`（分段时看各段的 `upload`）每 5 秒更新本地已读取的文件字节数及进度时间，字节数不代表服务端已接收量。收到有效编号后登记清理凭据，未收到编号只能依赖请求的过期策略。`calls[].response_stream` 和 `model-attempts.jsonl` 的 `request_finished` 记录本地发起时间，以及实际观察到的响应头时间、HTTP 状态、请求编号、响应体首末字节时间、最后一个 JSON 事件的类型与时间。分段请求另记 `video_part` 的全片偏移与段长。
- 原片的 `response_stream.event_types` 统计各类事件数及解析前的 JSON 字节数，不包含 SSE 前缀、心跳和未解析的片段，不能与网络字节直接等同。`completed_items` 保留首项和最近 31 项的完成时间、事件大小及类型，按可用字段记录段内请求区间、通道、采样参数、返回的帧数及是否含音频。超时也保留这些诊断，不保存完整响应头或事件正文。没有终止事件时不把中间项算作已核验取证。
- 除客户端工具往返外，每次模型响应占一轮，动作或稿件被拒也计入。最后一轮只能交稿或修改后提交。未成功提交时保留回执，不自动选用历史草稿。写作请求失败且无可用的补发或模型切换机会时停止。成稿后按预算执行查证和图示，再执行已启用的独立校订。图示失败保留图注，校订失败保留未校订正文。调用次数不包含 Codex 内部视频分页，也不等价于费用上限。
- 旧窗口模式和转写辅助取证全程最多四个局部窗口。这些采样设置不适用于 `--mp4`。默认取单元中点前 5 秒至后 8 秒，静帧取附近三个时刻。相同位置和工具不重复取材。原生整段阅读另按时间段目录限制，总计划采样上限 100 帧。默认每段 180 秒，`--seconds-per-frame` 默认 40。Codex 订阅的 Astra agent 在完整音轨模式可接受最长 100 分钟的时间轴，超过 20 分钟按 300 秒分窗，超过 50 分钟按 600 秒分窗，超过 60 分钟默认帧间隔调整为 60 秒。超过 120 秒的临时视频以 2 FPS、360p 预处理，再由视频工具采样。其他路线和片段抽样仍限 20 分钟。时长是本地取材上限，模型上下文、视频工具分页和超时会影响实际完成范围。可用 `--sample-seconds 20` 限制到每 120 秒的前 20 秒，局部复查也不能越界。不同传输后端的实际采样可能不同。
- `--repair` 在 agent 中开启确定性的本地引用规范化。可将 `data-source-units="12 15"` 还原为来源中唯一对应的完整单元编号。缺失、歧义或区间表达不会自动猜测。校验反馈可由作者在剩余预算内自行处理。每轮的动作、用量和状态见 `receipt.json`，阶段见 `run.trace.jsonl`。模型回答、草稿、原片和诊断留在本地，公开任务导出时移除完整转写。

### 兼容和对照

`--strategy workflow` 保留旧流程。它按开关依次定位疑点、核查一次、成稿，启用修复后可再请求一次。旧流程的局部核查要求同时开启 `--terms`。对照时固定输入、模型、档位、权限与调用上限，只改变策略。

新建 URL 任务入队时冻结策略。没有策略字段的旧任务继续走 workflow。直接嵌入 Python 的 `build_session` 与 `Session` 为兼容旧插件保留 workflow 默认值，显式传 `strategy="agent"` 可启用自主循环。直接运行模块或通过 URL 选择 Next 时默认 agent。固定前后处理插件仅用于 workflow。

`config.py` 解析配置并校验能力，`providers.py` 在开始时绑定一次。订阅、Responses、Chat 与 DeepSeek、Gemini 各自负责一次传输和用量回执。已知 GPT 型号的 Responses 复用不变的转写前缀，动态证据和草稿不写入该前缀。命中量以实际回执为准。URL 任务由 `bridge.py` 对接 SQLite、统计和 PNG 导出。Next 的绘图与文风校订都不调用 Pi。

## 评测

采用[双向盲评与事实探针](report-evaluation.md#双向盲评与事实探针)，固定同一转写、模型、档位和写作要求，分开比较编排和供应商。订阅与 API 的系统上下文、缓存和计量不同。程序验证引用不能替代事实核查。测试用 `uv run pytest -q tests/test_next_standard.py tests/test_next_agent.py tests/test_next_providers.py tests/test_next_bridge.py`，使用 HTTP Mock 与合成转写。
