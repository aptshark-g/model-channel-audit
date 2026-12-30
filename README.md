# Model Channel Audit

一个可安装的 Agent Skill，用公开题和同条件对照审查模型 API 的可用性、速度与回答质量。可独立使用命令行。支持 Chat Completions、Anthropic Messages、OpenAI Responses 和 Gemini 原生 HTTPS 文本接口。

[Skill 入口](SKILL.md) · [公开数据地址与选题](references/sources.md) · [执行阶段](references/stages.md) · [指标口径](references/metrics.md)

已有结果可离线检查计量终态、输出倍率、首包至正文等待、公开输出 P50/P90 与重复错答。新增[双向型号区分与低成本选题](references/validation.md#双向型号区分和低成本选题)、[FACTS 公开样本导入](references/sources.md#facts-parametric-金标核对)及[单变量复验](references/stages.md#控制变量复验)。默认不自动追加模型请求。

## 结果难以区分时

> 按已授权的总预算测这个型号。若结果仍能由多个型号解释，请主动找近期公开逐题答卷，挑最能区分的任务和反例验证。找不到可靠证据就说明缺口。

Agent 依据 discovery.csv 和实际答卷[主动找题与续测](references/discovery.md)。宿主负责公开检索，执行器离线核对候选、去重、冻结计划，按累计请求数、输出上限和输入字节限制下一轮。金额预算还需核实费率。followup.csv 将探索与独立验证分开，不能用来认证后端身份。

## 原生协议与备用协议

Gemini 原生接口使用 --api gemini。网关可能缺少协议转换时，可在 quick 计划中预先授权 --fallback-api。首笔明确拒绝协议或路径时，按计划补测一次同型号同题。用 --public-reference 指定代理型号对应的公开参考，实际请求沿用原型号。[接口和用法](references/stages.md#gemini-原生接口与备用协议)

## 同题预算和验证

多型号同题预算不确定时，优先预览 suite --budget-probe，首题各测一次，若全部触顶且无最终答案就暂停余题。用户明确授权固定全量时按原计划。用 standard-four 诊断低上限，用 study-four 与 holdout-four 分开探索与留出验证。默认去重镜像，按需显式选镜像对照。见[预算预检及自选题号](references/validation.md#同题预算预检和镜像对照)。

## RPM、缓存和长请求 TPM

先用小样本验证缓存能否连续命中，再确认 RPM。已知同范围 RPM 可直接使用，未知时用短请求探测并复测。先问大致 TPM，未知时以 1000 万输入 TPM 预览。用可用 RPM 估算单笔输入量，核对缓存与全价预算后直接接续加压，必要时在同一批次重新预热。[命令与结果口径](references/stages.md#低成本-rpm-与-tpm-探测)。

## 私有响应取证

在 macOS 和 Linux 默认保留每笔原始响应体，可能含推理片段、错误详情及敏感信息。不要上传批次目录。用 --no-raw 禁用，详见[本地重放与拒答](references/stages.md#原始响应与离线重放)。用 python3 scripts/audit.py replay --from-run 本地批次目录 离线检查，无模型请求。

## 安装和离线自检

需要 Python 3.10 或更高版本。按需读取 Kaggle 公开数据时需要 curl。首次安装到 Codex 的个人技能目录后，开启新会话并使用 `$model-channel-audit`。

```sh
S="${CODEX_HOME:-$HOME/.codex}/skills/model-channel-audit"
git clone https://github.com/aptshark-g/model-channel-audit.git "$S"
python3 -B "$S/scripts/verify.py"
python3 -B "$S/scripts/audit.py" plan suite --model claude-fable-5-2
```

自检覆盖合成用例、95 道基础题和[扩展题集](references/validation.md)。预览不联网，不要求密钥。只有 start 确认后或 live 校验计划后才会调用付费模型。

## 当前消息和会话上下文

> 使用 model-channel-audit，沿用本轮我刚才指定的接口和型号，先展示总预算。批准后从连通和测速继续做同型号 Kaggle 区分题、独立验证和 SVG。最后给出逐题差异和未验证项。

Agent 先从本轮用户消息提取目标和测试范围。只给家族或要查可选模型时，用 `models --family claude` 之类的只读查询报告准确 ID。已给完整型号时可直接预览测试。已知的非敏感参数直接带入，避免重复填写。宿主支持受保护的上下文传递时，可通过 [MODEL_AUDIT_CONTEXT 或 --context-stdin](references/stages.md#运行上下文) 提供一次性凭证和 New API 连接。进程不会扫描历史聊天。若宿主只有普通文本命令入口，用户在本机隐藏框仅补密钥即可。

## 非交互 Agent 接入

> 加载 model-channel-audit，先运行 doctor。请你申请必要的宿主权限、自动选择可用入口。这次只检查接入，不查目录、不调用模型。

Agent 从安装目录执行 `python3 -B "$S/scripts/audit.py" doctor`，核对执行器指纹、基础库题数和 panel_counts。默认无外部请求。macOS 可以加 --test-dialog 实际验证 1 秒自闭窗口。退出 7 时由 Agent 按 [接入决策](references/stages.md#接入决策) 向宿主申请本次权限。退出 8 时先核对安装。窗口不可用且同机桌面允许时，start 自动打开一次性回环表单。取消即停。无界面环境支持按目标绑定的凭证和已批准计划。程序没有权限自行读取聊天记录或替宿主授权。

## 需要桌面引导时

> 使用 model-channel-audit 在本机启动引导测试。让我在本机窗口输入 Key、选择型号，再确认可用性、速度、公开题和四张 SVG 的预算。完成后给我对照报告。

桌面 Agent 使用安装目录中的 start。终端用户直接运行下面的命令，按提示输入地址和凭证。可只给 HTTPS 站点，程序会补全标准路径。默认展示 quick、speed、public、svg 四阶段预算，确认后按计划执行。每型号默认最多 15 笔，含四张 SVG。只做两笔快测须指定 --stages quick。多型号用 --model A,B，默认各选同型号区分和留出题，严格同题对比用 --paired。见[分层与证据](references/sources.md#分层和证据)。可用 --api anthropic 或 --api responses 选择原生接口。

```sh
python3 -B "$S/scripts/audit.py" start
```

start 先向同一地址发一次模型目录请求，用户确认前不会发送推理请求。窗口输入在 macOS 使用系统对话框，其他桌面系统优先使用 Python Tk。系统窗口不可用时可用本机浏览器。请勿把 Key 放入聊天、命令行或脚本。

[无人值守运行说明](references/stages.md#凭证与无人值守运行)涵盖按目标绑定的秘密注入和管道输入。已有结果可直接用 offline，不必重新消费。遇到 503 先看错误码和响应证据，[分清 New API 无渠道、选渠异常和一般服务故障](references/stages.md#new-api-与兼容网关排障)。本地 diagnostics.csv 和反馈草稿含私有运行标识，外发前请筛选。

## 从 New API 导入连接

让 Agent 运行以下入口，用户在本机隐藏窗口中粘贴完整连接 JSON。不要把连接字符串发给 Agent。默认展示四阶段预算。仅测试连通请加 --stages quick。

```sh
python3 -B "$S/scripts/audit.py" start --connection
```

格式仅接受 _type 为 newapi_channel_conn 的 url 和 key 三字段对象。用户先核对目标站点，再获取目录。若显式提供 --endpoint，则导入地址必须与之匹配。

## 选择阶段

组合中的公开题上限、区分度和留出题数量均可[按目标调整](references/validation.md#调整公开题预算与样本)。先看历史覆盖和预览预算，再决定是否实测。短题、区分题、独立验证和绘图可分别报告。

| 要回答的问题 | 入口 |
| --- | --- |
| 默认分阶段，从连通继续测公开能力 | [suite](references/validation.md#默认能力审查) |
| 两次短请求能否正常交付 | quick |
| 是首字等待、生成慢还是中间停顿 | speed |
| 与公开对局相比，答案和用量有何不同 | public |
| 协议、角色或历史影响 | protocol、history、roles、dialog |
| 长文档、记忆更新、指定轮次找回 | document、memory、mrcr |
| SVG 生成、行为预测或针对性复核 | svg、survey、recheck |

## 内置题库

安装后无需连接 Kaggle 或 GitHub。先查题、预览，再决定是否授权实际测试。下面两条命令不会访问模型。

```sh
python3 -B "$S/scripts/audit.py" find claude-fable-5-2
python3 -B "$S/scripts/audit.py" plan public --model claude-fable-5-2
```

内含 Kaggle 的 60 道 Four in a Row、22 道 Word Art 和 13 道 Word Association，附公开提交、模型、对局位置、耗时及用量。按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 节选、去重和整理，详见[署名与题源](references/sources.md)。默认优先同型号公开命中题，缺额保留。报告分开列出完整交付、交付后命中和端到端命中，并提供[像素评分与分层口径](references/metrics.md)。中断后按[原版计划续跑](references/stages.md#断点续跑)，未知回执不自动重发。实测仍需指定可访问的模型接口。

## 近期对照

可用本地 Meta Kaggle 对局时间表及新版公开棋局，按[近期公开结果](references/validation.md#近期公开结果)生成日期索引。默认窗口为最近 30 天和此前 30 天。无对局日期时只展示历史快照。同题差异不能单独证明换模或内部调整。

## 同题能力筛查

[四子棋主集](references/sources.md#四子棋主集和补充集)覆盖 Fable 5.1、Fable 5.2 和 Opus 5.5。40 题中 16 道稳定、14 道区分、6 道波动、4 道挑战，另有 20 道补充。每题附参考与对照型号的逐局落子，可用离线脚本从 Kaggle 原包复验。强弱仅指该题，题集是定向筛选样本。先用 audit.py inventory --out 新目录查看构成，或用 audit.py plan public --model claude-fable-5-1 --panel main 预览。若只要三道高区分度样本，加 --contrast-only。预览不消耗模型额度。

## 可选扩充题库

将 MODEL 换为公开对局中的模型标识。下例只访问 Kaggle 并预览计划。若对应型号没有样本，请根据[数据源说明](references/sources.md)核对版本和档位。

```sh
D="$HOME/model-audits"
MODEL="replace-with-public-model-id"
python3 -B "$S/scripts/prepare.py" public --online --game word-art --public-model "$MODEL" --round 1 --count 3 --out "$D/art"
python3 -B "$S/scripts/audit.py" plan public --bank "$D/art" --model "$MODEL"
```

公开原答可能有误。报告分列标准答案、公开原答和实答，单独记录拒绝、超时、截断及空文。模型行为相似不能证明身份。

## 数据边界

发布包仅收录固定公开样本和运行文件。自建题库、实测结果、截图、账单和凭证请留在仓库外。实测报告可能含请求 ID 和模型输出，外发前请脱敏。公开数据按各自来源条款使用。

使用 `python3 -B "$S/scripts/release.py" --out "$HOME/model-channel-audit.zip"` 可在仓库之外生成仅含 Skill 运行文件的 ZIP。

## 同题公开基线

多型号严格对照用 plan suite --stages public --paired --contrast-only --model A,B。离线预览先打印每款型号能在当前输出上限、客户端超时内覆盖多少公开答卷。缺少有效配对时不放宽筛选。运行完成也可能没有可评分答案。见[公开环境与分母](references/sources.md#复核同题时先核对环境)和[报告口径](references/metrics.md#回答触顶与口径检查)。


## Claude 和 Gemini 的扩展题集

扩展库按需启用。基础库与扩展库合并去重后有 254 个不同的公开题面。区分集包含 90 个四子棋题面，去掉镜像和同局面不同措辞后有 72 个局面。留出验证另有 9 个四子棋局面和 79 道 Word Art 首猜。不同图案的首猜不能做同图配对。

以下命令只生成离线计划。加 --single-gold 可只保留唯一解，加 --fit-budget 可限定两款模型的全部历史有效作答都落在当前预算内。查看[数据来源、分母和使用限制](references/validation.md)。

```sh
python3 -B "$S/scripts/audit.py" plan suite --panel contrast-four --model claude-fable-5-1,claude-fable-5-2 --sample 9
python3 -B "$S/scripts/audit.py" plan public --panel verify-four --model gemini-4-carbon --sample 3
python3 -B "$S/scripts/audit.py" plan public --panel verify-art --model claude-opus-5-5 --sample 10
```
