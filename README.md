# Model Channel Audit

一个可安装的 Agent Skill，用公开题和同条件对照审查模型 API 的可用性、速度与回答质量。可独立使用命令行。支持 HTTPS OpenAI 兼容 Chat Completions。

[Skill 入口](SKILL.md) · [公开数据地址与选题](references/sources.md) · [执行阶段](references/stages.md) · [指标口径](references/metrics.md)

## 安装和离线自检

需要 Python 3.10 或更高版本。按需读取 Kaggle 公开数据时需要 curl。首次安装到 Codex 的个人技能目录后，开启新会话并使用 `$model-channel-audit`。

```sh
S="${CODEX_HOME:-$HOME/.codex}/skills/model-channel-audit"
git clone https://github.com/aptshark-g/model-channel-audit.git "$S"
python3 -B "$S/scripts/verify.py"
python3 -B "$S/scripts/audit.py" plan quick --model example
```

自检使用合成数据。预览不联网，不要求密钥。仅显式执行 `audit.py live` 才会调用付费模型。

## WorkBuddy 和其他 Agent

可直接交给 Agent 的任务描述如下。将地址与型号改为实际值，凭证单独配置。

> 使用 model-channel-audit 对指定 HTTPS Chat Completions 地址和模型做 quick 预览。已有实测授权和运行器安全凭证时按原预算执行，异常按 decision.json 停止并给出排障建议。没有安全凭证时只给预览。不得自行写脚本、存密钥或重试。

[无人值守运行说明](references/stages.md#凭证与无人值守运行)涵盖按目标绑定的秘密注入和管道输入。已有结果可直接用 offline，不必重新消费。遇到 503 先看错误码和响应证据，[分清 New API 无渠道、选渠异常和一般服务故障](references/stages.md#new-api-与兼容网关排障)。本地 diagnostics.csv 和反馈草稿含私有运行标识，外发前请筛选。

## 选择阶段

| 要回答的问题 | 入口 |
| --- | --- |
| 两次短请求能否正常交付 | quick |
| 是首字等待、生成慢还是中间停顿 | speed |
| 与公开对局相比，答案和用量有何不同 | public |
| 协议、角色或历史影响 | protocol、history、roles、dialog |
| 长文档、记忆更新、指定轮次找回 | document、memory、mrcr |
| SVG 生成、行为预测或针对性复核 | svg、survey、recheck |

## 从公开对局构建本地题库

将 MODEL 换为公开对局中的模型标识。下例只访问 Kaggle 并预览计划。若对应型号没有样本，请根据[数据源说明](references/sources.md)核对版本和档位。

```sh
D="$HOME/model-audits"
MODEL="replace-with-public-model-id"
python3 -B "$S/scripts/prepare.py" public --online --game word-art --public-model "$MODEL" --round 1 --count 3 --out "$D/art"
python3 -B "$S/scripts/audit.py" plan public --bank "$D/art" --model "$MODEL"
```

公开原答可能有误。报告分列标准答案、公开原答和实答，单独记录拒绝、超时、截断及空文。模型行为相似不能证明身份。

## 数据边界

仓库仅提供程序、合成自检、空白模板和题源导航。题库、结果、截图、账单和凭证请留在仓库外。实测报告可能含请求 ID 和模型输出，外发前请脱敏。公开数据按各自来源条款使用。

使用 `python3 -B "$S/scripts/release.py" --out "$HOME/model-channel-audit.zip"` 可在仓库之外生成仅含 Skill 运行文件的 ZIP。
