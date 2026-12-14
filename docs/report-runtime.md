# 独立成稿与音画取证实验

独立运行时复用取材、字幕、转写、SQLite、渲染和取消机制。默认仍走 Pi。显式选择 Next 后，成稿不依赖 Pi 可执行文件、模型目录、Node 或工具扩展，由 Codex CLI 使用已登录的 ChatGPT 订阅。使用前确认材料允许传输。每次用新输出目录。

## 从配置到交付

```mermaid
flowchart TD
  URL["URL 任务"] --> Ingest["既有字幕、ASR 与缓存"]
  Ingest --> Text["时间轴转写"]
  Text --> Choice{"选择生成方式"}
  Choice -->|Pi| Pi["原有 Pi 工作流"]
  Choice -->|Next| Select["可选 · 定位疑点"]
  Select --> Verify["可选 · Astra 局部听看"]
  Text -->|精简路径| Writer["单次写作"]
  Verify --> Writer
  Local["CLI 本地视频"] --> Native["Astra 原声与稀疏帧"]
  Native --> Writer
  Writer --> Check["本地结构和引用校验"]
  Check -->|失败且仍有预算| Repair["最多一次修复后重检"]
  Repair --> Output["程序排版"]
  Check -->|通过| Output
  Output --> Store["报告、阶段日志与费用回执"]
  Pi --> Store
```

```sh
uv run python -m video_report_agent.report_runtime --doctor
uv run video-report generate '视频链接' --runtime next --model gpt-6.2-sol --effort high
```

在执行目录加载 .env，已有环境变量优先。Next 检查 codex login status，要求 ChatGPT 登录。子进程仅继承有限环境，不传 API Key。缺少订阅、额度不足或模型不可用时停止，不回退付费接口。--doctor 只检查本地可用性，不能证明 API 权限。通过 VREPORT_RUNTIME=next 开启 URL 生成，或显式传 --runtime next。模型和档位优先使用命令行，其次 VREPORT_MODEL 和 VREPORT_THINKING，缺省为 gpt-6.2-sol 和 high，其他模型缺省 low。PI_MODEL 和 PI_API_KEY 只属于原流程。VREPORT_MAX_CALLS 为每份报告的硬上限。任务只保存选择，执行时再次核对登录方式。旧版 video-report next --generate 也读取 VREPORT_RUNTIME；未配置时仍为 Pi 对照入口。

URL 任务将选择和插件参数冻结到 input.json，工作进程根据它们执行。--term-correction 在 Next 定位可疑片段，--visual-enhancement 增加局部听看。Next 不启用 Pi 绘图、联网搜词、备用模型和外部文风校订，不能同时启用 Pi 检查器。速览采用简写提示，未复刻原版组件或硬性行数检查。托管报告仅保留正文和来源信息；本地阅读器可回看转写。运行记录保存在 next/receipt.json，主任务沿用 run.trace.jsonl 和 SQLite 统计。无用量的请求按未知处理，重新提交属于新的计费任务。音画需要本机 FFmpeg 和 ffprobe。

```sh
uv run python -m video_report_agent.report_runtime --model gpt-6.2-sol --effort high --transcript transcript.md --repair --max-calls 2 --output .local/evals/text
uv run python -m video_report_agent.report_runtime --model gpt-6.3-astra --transcript transcript.md --terms --video source.mp4 --verify --repair --max-calls 4 --output .local/evals/local-av
uv run python -m video_report_agent.report_runtime --model gpt-6.3-astra --native source.mp4 --seconds-per-frame 40 --output .local/evals/direct-av
```

- 纯文本支持 Astra 6.3、Sol 6.2、Terra 6.1、Luna 6。模型负责语义正文，程序校验来源并用 Next 阅读器排版。转写须为 Core 带时间与 unit 的文件。
- `--terms` 增加一次向所选模型发送完整转写的请求，只定位疑点，不搜索外部资料或覆盖转写。模型最多选四段，程序从原编号取时间。相距不足 10 秒的中心只取一处。必须自行核对视频与转写的来源、分段及时间基准。
- `--verify` 用 Astra 一次听看疑点中心前 5 秒到后 8 秒，每段建议三个采样点。观察按片段绑定，不能把每个字或动作精确定位到该段中央。观察仍可能出错。无有效候选、格式无效或预算不足时跳过并记录。网络、文件和解码错误直接报失败，避免静默改变对照条件。
- `--native` 仅开放给 Astra。本地按时间裁剪视频，委托内置视频理解工具读取音画，不传 ASR 或拼图。上限 20 分钟和 100 个计划采样点，实际帧率和续页由工具控制，帧间隔从每段开头重新计。默认整段原声，每段 180 秒。设 `--sample-seconds 20` 则每 120 秒只取开头 20 秒，未覆盖片段不能视为已核实。编号只指音画时间窗。
- `--max-calls` 限制运行时调用 Codex 的轮数（1 到 6，默认 4，视频工具的内部分页另计），给成稿保留一次。各阶段最多一次，无工具回环。`--repair` 优先把段尾的空引用标记移回段落并统一无歧义的编号前导零。结构或引用不合法且预算足够时再请求一次修复，仍非法则失败。模型修复也可能改动内容，保留各轮答案供核对。
- `Session` 接受可替换的后端函数、成稿前按序执行的 `plugins`（参数为 session），以及成稿后、检查前的 `filters`（参数为正文和 Evidence，返回正文）。自定义插件限受信代码。后端只负责一次调用，返回 model、status、text 与 usage，未知费率不计为零。重复插件名被拒绝。
- 本地结果包括 receipt.json、run.trace.jsonl、请求正文、各轮答案、可选 observations.json、draft.txt 和 report.html。回执含耗时、调用次数、订阅用量与 API 等价估价，未返回用量的失败不可推断免费。总耗时含本地取证与等待，不含下载和既有转写。

对照时分别冻结输入、写作规则、模型和档位。Pi Standard 同题比较的是整条工作流。要隔离编排影响，用 Pi 的 write_article 和相同的 Evidence.prompt() 做对照并说明系统提示差异。评审使用[双向盲评与事实探针](report-evaluation.md#双向盲评与事实探针)，不得把评测答案放进插件。同步查看成功率、实际命中与统一无命中假设的成本。

## 缓存与工具边界

Codex 的开发工具和产品请求相互隔离。CLI 使用临时工作目录和只读 Codex 会话，关闭命令、联网搜索及委派。纯文本关闭应用和插件。音画模式需要 video_understanding 工具，核查返回事件，未成功读片不能交稿。工具事件检查不能替代进程隔离。运行前核对工作树的 uv 导入路径、模型、输入可读性与本地解码支持。工具名称与插件不能重复注册。

定位和写作把原始转写放在共同前缀，动态材料后置。订阅缓存由 Codex 管理，不承诺命中，不注入 API 断点。每个阶段只接受一次 turn.completed。当前 CLI 不支持将输出 token 上限或媒体读取次数作为硬约束。会话超时 900 秒，URL 任务另有外层截止时间。

receipt.json 中 billing=subscription 的项目不计入 API 消费。api_equivalent 仅按短上下文单价换算，缺失或不支持的费率留空。API 实验用的 Responses 适配器保留用于历史回放与对照，Next 的入口没有付费降级路径。不要把个人订阅直接用于对外托管。仅在受信的隔离测试环境评估 Public 的选模及额度逻辑。

阅读偏好对照固定同一转写，先核实含义，再看总长、段落、主语及衔接。用 paired.rhythm 定位段落中过密的“我”和连续短句，不能据此判定视角、质量或直接删词。改动写作规则后不要混入先前同提示组。
