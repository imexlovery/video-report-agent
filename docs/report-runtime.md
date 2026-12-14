# Next 运行时与模型接入

Next 是串行报告生成器。调用者决定使用哪个 Provider，程序控制调用预算、输入、来源、修复和排版。默认 `video-report generate` 仍使用 Pi。切换 Next 不要求安装 Pi，只有订阅路径需要 Codex CLI。

## 配置和计费边界

| 参数 | 作用 |
|---|---|
| `VREPORT_RUNTIME` 或 `--runtime` | URL 流程选 pi 或 next。直接运行 report_runtime 已明确选用 Next |
| `VREPORT_PROVIDER` 或 `--provider` | Next 必须显式指定，缺失直接报错，不根据环境中的 Key 或登录状态推断 |
| `VREPORT_MODEL` 或 `--model` | 供应商的模型 ID。通用 Chat 必填，可包含组织名前缀 |
| `VREPORT_THINKING` 或 `--thinking` | 兼容别名 `--effort`。API 的 default 表示不发送思考参数。档位可用性也取决于具体模型 |
| `VREPORT_MAX_CALLS` | 1 到 6，默认 4。独立 CLI 可用 --max-calls 覆盖 |

单次命令参数优先于进程环境，最后读执行目录的 .env。模型与档位独立解析，切换供应商时检查这两个值是否仍适用。用 `--doctor` 检查当前配置和凭据来源，不请求付费模型，不验证远端模型权限。

| Provider | 认证、协议和能力 | 用量处理 |
|---|---|---|
| `openai-codex` | [Codex 的 ChatGPT 登录](https://developers.openai.com/codex/auth/)，仅接受订阅会话。受限临时目录，禁用 shell 和委派，纯文本关闭插件和应用。支持 low、medium、high | 每次 exec 的 turn.completed 只计一次，美元为 API 等价估算，不计入 API 支出 |
| `openai-responses` | `OPENAI_API_KEY`，官方 Responses 流式接口，store=false。支持 default、none、low、medium、high、xhigh | 按实际返回的模型及输入、命中、两类写入和输出估算标准价；推理已包含在输出中 |
| `openai-chat` | `VREPORT_CHAT_BASE_URL` 与 `VREPORT_CHAT_API_KEY`，OpenAI 兼容 Chat Completions，非流式文字和图片。默认只发 model、messages、max_tokens | 识别 prompt_tokens、completion_tokens 和可选缓存明细。即使与 GPT 同名也不借用官方价格 |
| `deepseek` | `DEEPSEEK_API_KEY`，固定官方 [Chat Completions](https://api-docs.deepseek.com/api/create-chat-completion/)，默认 deepseek-flash。none 关闭思考，low、high、max 显式启用，default 由服务端决定 | 识别 prompt_cache_hit_tokens、prompt_cache_miss_tokens 和完成量，按已识别型号估算分时美元费用 |
| `gemini` | `GEMINI_API_KEY`，Google 原生 generateContent。支持目录中列出的图像与原生视频，思考强度默认交给模型 | 识别输入、音频、缓存、生成和推理，计入可确定的费用 |

通用 Chat 填受信任的 HTTPS 基址（如以 /v1 结尾），或填写完整 /chat/completions。回环主机允许 HTTP。不可在地址中放账号、密钥、查询参数。拒绝重定向。兼容服务支持 reasoning_effort 时才明确选择档位。若不接受 max_tokens，设 `VREPORT_CHAT_TOKEN_FIELD=max_completion_tokens` 或 `omit`；后者由服务端控制长度。只接受单个 stop 完成的文本消息，tool_calls、拒答、截断和中断都不会触发换线路重试。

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
- 兼容接口优先按配置的 VREPORT_CHAT_CATALOG 目录名匹配，否则要求基址唯一匹配。仅按相同的模型名不能跨供应商套价。未知网关可用 VREPORT_CHAT_IMAGE_MODELS 指定逗号分隔的图片模型 ID，用 VREPORT_CHAT_RATES 指定 JSON，例如 `{"org/model":[1,0.25,4]}`，分别为每百万普通输入、缓存命中、输出的美元单价。覆盖只按实际回执模型名精确匹配。
- 回执区分 API 估算与订阅等价费用。优先按目录的输入、缓存、输出、音频和上下文分档估算。目录未提供的 12 小时写入等特殊费率仅对已知 OpenAI 型号回退到内置价表，不会更换实际调用渠道。DeepSeek 官方按 UTC 的工作日高峰时段估算，尚未扣除中国节假日，实际以[官方账单](https://api-docs.deepseek.com/quick_start/pricing)为准。用量缺项、缓存未拆清或价格无法确认时不补零，不代表免费。
- 使用 `--transcript transcript.md --image shot.png` 可直接附图，重复指定最多 12 张 JPEG 或 PNG，总计不超过 12 MiB。图像核查只取时间窗静帧，拒绝听觉标签。Gemini 原生视频用 FFmpeg 将所选时间窗转成带原声的 MP4，先以 1 FPS、360p 预处理，再用 videoMetadata.fps 指定抽样。内联请求保守限制为 18 MiB；超限需缩短窗口，不自动上传大文件或换计费渠道。

## 快速使用

以下命令均从 Core 根目录执行，输出目录必须不存在。订阅示例不需要模型 API Key。

```sh
uv run python -m video_report_agent.report_runtime --provider openai-codex --doctor
uv run python -m video_report_agent.report_runtime --provider openai-codex --model gpt-6.2-sol --thinking high --transcript transcript.md --repair --output .local/evals/next-text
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

## 数据流

```mermaid
flowchart TD
  URL[URL] --> Prep[字幕或 ASR 与缓存]
  Prep --> Text[带 unit 编号的转写]
  Text --> Select[可选 · 疑点定位]
  Select --> Verify[可选 · 局部音画取证]
  Text --> Write[写作]
  Select --> Write
  Verify --> Write
  Video[CLI 本地视频] --> Direct[Astra 音画或 Gemini 片段]
  Direct --> Write
  Write --> Check[在本地检查结构和引用]
  Check -->|失败且仍有预算| Repair[修复一次并重检]
  Check -->|通过| Render[程序排版]
  Repair -->|通过| Render
  Repair -->|失败| Fail[停止并保留回执]
  Render --> Artifacts[报告与用量记录]
  Config[固定 Provider / Model / Thinking] --> Adapter[绑定一个适配器贯穿各阶段]
  Adapter -.-> Select
  Adapter -.-> Verify
  Adapter -.-> Write
  Adapter -.-> Repair
```

- `config.py` 解析配置、校验凭据与能力。`providers.py` 只绑定一次。订阅用 `codex.py`，官方 Responses 复用 `api.py`，通用 Chat 与 DeepSeek 用 `chat.py`，Gemini 用 `gemini.py`。API 不启动 Codex 或请求其 OAuth 令牌。不同计费渠道之间没有自动回退。
- `build_session` 创建同一个 Session。成稿前 plugins 按序执行，成稿后 filters 在检查前处理正文。自定义代码限受信插件。只有一次模型写作，选择 `--repair` 时先规范空引用标签和无歧义的前导零，再按需调用同一 Provider 修复一次。预算给写作保留一轮。Codex 的工具分页不属于新的 exec。
- `--terms` 选最多四处影响理解的疑点，不联网搜词。局部核查 `--verify` 只看中心前 5 秒到后 8 秒，需要相同分段和时间基准的原片。证据用 av 编号绑定转写，仍须区分可见事实和推断。URL 任务对应 --term-correction、--visual-enhancement。
- Astra 6.3 的 Codex 和 Responses 路径以及支持音视频的 Gemini 模型可原生直读。其他模型按能力接收文本和图片。原生直读不传 ASR，要求 FFmpeg 和 ffprobe。最长 20 分钟，最多 100 个计划采样点，默认每段 180 秒完整音频；--sample-seconds 20 改为每 120 秒只取开头 20 秒。Responses 上传音频和独立图像块。Codex 读取受限临时片段，工具自行控制实际帧率与续页。事件检查不能代替访问隔离。
- 疑点定位与写作复用不变的转写前缀，动态要求和证据后置。已知 GPT 的 Responses 路径用[显式缓存断点](https://developers.openai.com/api/docs/guides/prompt-caching)，局部核查不写入一次性媒体。Codex 和 Chat 的缓存由各自服务管理，不能保证命中。
- `accounting.py` 规范计数；`bridge.py` 对接 URL 工作进程和统计库。输入总量已含缓存，输出已含推理。缺失用量、未知费率或缓存口径不明不按零费用算。receipt.json 记录 provider、模型、档位、各阶段用量和状态。run.trace.jsonl 保留时间线。原材料、提示、成稿及诊断文件须留在本地。任务入队冻结选择，执行时再从当前环境取该 Provider 专用凭据；兼容端点或长度字段变化时原任务停止。
- Next 沿用阅读器、SQLite 入库与 PNG 导出。Public 不嵌入完整转写。Next 不调用 Pi 绘图、联网搜索或额外的文风会话。速览使用简写提示，没有复刻 Pi 版的组件或行数检查。历史 Pi 任务仍按原有路径处理。

## 评测

采用[双向盲评与事实探针](report-evaluation.md#双向盲评与事实探针)，固定同一转写、模型、档位和写作要求，分开比较编排和供应商。订阅与 API 的系统上下文、缓存和计量不同。程序验证引用不能替代事实核查。测试用 `uv run pytest -q tests/test_next_providers.py tests/test_next_bridge.py`，使用 HTTP Mock 与合成转写。
