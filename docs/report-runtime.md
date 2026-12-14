# 独立成稿与音画取证实验

这是 Core 独立的付费实验入口。默认产品生成仍走 Pi。CLI 从环境读取 OPENAI_API_KEY，只向官方 Responses 接口发送本次材料，使用前确认材料允许传输。每次用新输出目录。音画需要本机 FFmpeg 和 ffprobe。

```sh
uv run python -m video_report_agent.report_runtime --model gpt-6.2-sol --effort high --transcript transcript.md --repair --max-calls 2 --output .local/evals/text
uv run python -m video_report_agent.report_runtime --model gpt-6.3-astra --transcript transcript.md --terms --video source.mp4 --verify --repair --max-calls 4 --output .local/evals/local-av
uv run python -m video_report_agent.report_runtime --model gpt-6.3-astra --native source.mp4 --seconds-per-frame 40 --output .local/evals/direct-av
```

- 纯文本支持 Astra 6.3、Sol 6.2、Terra 6.1、Luna 6。模型负责语义正文，程序校验来源并用 Next 阅读器排版。转写须为 Core 带时间与 unit 的文件。
- `--terms` 增加一次向所选模型发送完整转写的请求，只定位疑点，不搜索外部资料或覆盖转写。模型最多选四段，程序从原编号取时间。相距不足 10 秒的中心只取一处。必须自行核对视频与转写的来源、分段及时间基准。
- `--verify` 用 Astra 一次听看疑点中心前 5 秒到后 8 秒，每段最多三帧。观察按片段绑定，不能把每个字或动作精确定位到该段中央。观察仍可能出错。无有效候选、格式无效或预算不足时跳过并记录。网络、文件和解码错误直接报失败，避免静默改变对照条件。
- `--native` 仅开放给 Astra。直接发送分段音频和带时间的低清单帧，不传 ASR 或拼图。上限 20 分钟和 100 帧，帧间隔从每段开头重新计。默认整段原声，每段 180 秒。设 `--sample-seconds 20` 则每 120 秒只取开头 20 秒，未覆盖片段不能视为已核实。编号只指音画时间窗。
- `--max-calls` 限制模型请求总数（1 到 6，默认 3），给成稿保留一次。各阶段最多一次，无工具回环。`--repair` 优先把段尾的空引用标记移回段落并统一无歧义的编号前导零。结构或引用不合法且预算足够时再请求一次修复，仍非法则失败。模型修复也可能改动内容，保留各轮答案供核对。
- `Session` 接受可替换的后端函数、成稿前按序执行的 `plugins`（参数为 session），以及成稿后、检查前的 `filters`（参数为正文和 Evidence，返回正文）。自定义插件限受信代码。后端只负责一次调用，返回 model、status、text 与 usage，未知费率不计为零。重复插件名被拒绝。
- 本地结果包括 receipt.json、run.trace.jsonl、请求正文、各轮答案、可选 observations.json、draft.txt 和 report.html。回执含耗时、调用次数、用量和标准美元估价，未返回用量的失败不可推断免费。总耗时含本地取证与等待，不含下载和既有转写。

对照时分别冻结输入、写作规则、模型和档位。Pi Standard 同题比较的是整条工作流。要隔离编排影响，用 Pi 的 write_article 和相同的 Evidence.prompt() 做对照并说明系统提示差异。评审使用[双向盲评与事实探针](report-evaluation.md#双向盲评与事实探针)，不得把评测答案放进插件。同步查看成功率、实际命中与统一无命中假设的成本。

## 缓存与工具边界

Codex 的开发工具和产品请求相互隔离。CLI 直连 Responses，不转发宿主的 MCP、Skill 列表或本机凭据文件，也不依赖 Codex 工具名。媒体由本地 FFmpeg 读取。运行前核对工作树的 uv 导入路径、模型、输入可读性与本地解码支持。工具名称与插件不能重复注册。

启用疑点定位且有多次请求预算时，CLI 将完整原始转写作为固定首块。定位与写作使用相同模型、档位、传输和原文，显式缓存断点仅放在该块末尾。不同的阶段要求、音画观察和修订内容放在后面。局部核查只接收片段，不为命中而重复发送转写。该请求沿用显式模式但不设断点，以免写入只用一次的音画。其他路线保留 API 隐式缓存。命中需以回执为准，短输入、不同模型或配置和过期都可能影响命中。空用量记录为未定价。参见 [OpenAI 缓存指南](https://developers.openai.com/api/docs/guides/prompt-caching)。

阅读偏好对照固定同一转写，先核实含义，再看总长、段落、主语及衔接。用 paired.rhythm 定位段落中过密的“我”和连续短句，不能据此判定视角、质量或直接删词。改动写作规则后不要混入先前同提示组。
