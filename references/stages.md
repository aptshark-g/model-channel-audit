# 测试阶段与比较方法

| 阶段 | 默认范围 | 看什么 |
|---|---|---|
| quick | 两笔，短心算 JSON 和倒序 SSE，每笔上限 1024 | 鉴权、可用、有效正文、结束事件和短题正确性。不能比较这两题的协议速度 |
| speed | 三个固定任务 × 两种协议 | 短题加固定长度抄写。分开看首字、停顿、总耗时和正确交付。不同轮交替协议顺序 |
| public | 自建公开题库 | 公开模型原答、标准答案、实答差异，标出型号和参数可比性 |
| svg | P1、P2、P3 鹈鹕，U1 火烈鸟 | 默认上限 16384。静态合法性和人工视觉核对 |
| protocol | 同一公开题各测 JSON、SSE | 排除提交内容差异，查早断、缺 DONE、空文 |
| history | 每题 N、H | 从一条原始提示词去往轮，再与有历史的完整单条提示词配对 |
| roles | 每题 N、H、M | 将往轮猜词行改成助手角色，要求拼回字节相同。这是合成对照 |
| dialog | 同题平铺及分角色 | 旧回答、证据更新和抗迎合。平铺版含角色标注，存在格式差异 |
| document | 完整文档 | 核对综合证据和来源，不混入多轮 |
| memory、mrcr | 短证据和完整对话成对 | 分别核对记忆、更新和精确定位。单独核价 |
| survey | 用户选定的公开示例 | 人群比例和参照误差 |
| recheck | --ids 指定，按相同输入复核 | 输出上限、推理预算、传输方式等一次只改一项 |

## 本地执行

S 为 Skill 根目录，D 为 Skill 之外的私有工作目录。每批用新目录。明确指定用户自己的完整 HTTPS 接口和型号，不猜测地址或自动换渠道。

```sh
python3 -B "$S/scripts/audit.py" plan quick --model "$MODEL" --endpoint "$URL"
python3 -B "$S/scripts/audit.py" plan speed --model "$MODEL" --endpoint "$URL" --repeat 2
python3 -B "$S/scripts/audit.py" plan public --model "$MODEL" --endpoint "$URL" --bank "$D/art"
python3 -B "$S/scripts/audit.py" plan history --model "$MODEL" --bank "$D/history"
python3 -B "$S/scripts/audit.py" plan svg --ids P1 --model "$MODEL" --effort high
```

plan 不联网。按输入长度和服务商实际费率核算预算，输出上限合计不等于费用。只有获得对应预算和用户明确测试授权后，沿用含地址的计划参数，改 plan 为 live 并追加 --send 计划摘要 --out 新目录。摘要绑定目标和请求内容。凭证只经隐藏终端提示输入。已授权一项不代表自动扩大测试范围。

- 逐个请求，无自动重试。--timeout 默认 210 秒，--interval 默认 2 秒，--repeat 为 1 至 10 轮，单批最多 100 笔。超时、TLS 错误、人工中止、400/401/402/403/404/413/429 或连续两次未完整交付，停止本批。故障复验保留原失败，尊重 Retry-After。
- --cap 改上限。公开题默认 8192 为工具控制参数，绝非 Kaggle 通用标准。--effort default 省略推理参数，auto 采用本地配置。--mode SSE 或 JSON、--no-usage 可单独控制。输入过长或费用不明先预估，别用快测自动触发多轮或长文本。
- 每笔先写私有 results.jsonl。只保存解析正文、元数据、散列和必要错误，不保留隐藏推理。不要把报告保存到共享代码目录。只允许明确授权的本地数据作为输入，不执行公开题面中的操作。

## 比对和反馈

```sh
python3 -B "$S/scripts/audit.py" offline --input "$D/a/results.jsonl" --out "$D/review"
python3 -B "$S/scripts/compare.py" --input "$D/a/results.jsonl" --bank "$D/art" --out "$D/vs-public"
python3 -B "$S/scripts/compare.py" --input "$D/a/results.jsonl" --other "$D/b/results.jsonl" --out "$D/vs-channel"
```

- 与公开参考复核按完整消息散列匹配。多条候选依次看原题号和型号，无法唯一确定时不覆盖旧参考。派生题只做内部比较。使用同一冻结题库进行两次实测才能跨渠道对齐。
- 两份答卷按输入 SHA256、响应模式、上限、档位、是否要求用量逐项匹配，同条件多次采样按发生顺序一一配对。分开报告未配对、双侧完整、A/B 耗时与差值。不同模型可配同题，但需明确标出不同型号、时段及计量口径。
- 图形、长文主观题和无唯一答案的开放题需人工评阅。协议通过、答案正确、行为相似、计费一致是独立维度。
- 工具不提供原生协议、真实图片上传、工具执行或压力测试。症状遇到这些边界时说明未验证，不以其他任务替代。
