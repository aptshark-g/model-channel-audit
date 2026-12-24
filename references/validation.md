# Kaggle 同题区分与留出验证

基础库有 95 题。常规审查优先用下列三个题集，也可通过 --panel 单独选择。预览不使用凭证、不访问网络。任何计划都需要另行授权才能实测。

| 参数 | 数据 | 用途 |
| --- | --- | --- |
| contrast-four | 90 个完整题面，72 个去镜像局面 | 检查原模型稳定命中而对照经常出错的局面，按结果选择 |
| verify-four | 9 个留出局面，10 组型号和题面 | 独立于本轮区分选题，保留公开未命中 |
| verify-art | 79 个不同对局的 ASCII 首猜 | 跨任务验证。按原题逐道复核，不能当作同图配对或 PNG 视觉测试 |

有 19 个区分题面与旧库重合，全部数据共有 254 个不同原始题面。90 个题面包含方向镜像和同棋盘不同措辞。去重后，从基础库的 60 个棋盘增加到 122 个独立棋盘，其中 53 个新增区分局面和 9 个留出局面。各型号及组合的选题会重叠。

## 默认能力审查

普通 start 或 plan/live suite 按 quick、speed、public、svg 依次执行。若只关心连通后的能力，用 --stages quick,public。组合包含 quick 在 public 之前、且未指定自定义选题条件时，程序会分别为每个型号选题。每型号默认分配 3 道区分题、2 道留出题。--sample 是每型号公开题总上限。1–3 题只分配区分题，4 题起保留 2 个验证名额。缺额不补。单独 public 保留旧的分层和指定题号方式。

- 同题同型号与对照各至少 3 次有效回答。目标命中率至少 80%，至少一个对照不超过 40%。为减少只挑最弱对手造成的误差，另要求至少 3 个其他参考标识，目标比这些标识等权平均命中率高至少 20 个百分点。标识可能包含同系列不同档位。区分度不证明模型身份。
- 去镜像，剔除随机合法落子命中率 ≥50% 的局面。默认 8192 输出与指定超时无任何历史联合覆盖时剔除。优先覆盖 ≥80%、唯一解、平均差距大、多个低命中对照和有效分母较大的题。分母为公开有效落子，并非所有请求。
- 留出棋局和首猜按题面散列顺序交替，保持公开错误和预算不匹配项。每题核对公开消耗与当前预算。阶段缺题不能拿别的型号补。区分题、独立棋局和 ASCII 首猜分别计分。
- 短题阶段至少有一笔完整交付才能继续。鉴权、限流、传输异常仍优先按停止规则处理。答案错、触顶和断流分开。报告优先看 assessment.csv，每型号显示实际命中和可评分分母。切勿将总览的简单题混合成绩当作能力结论。

## 离线操作

S 为该版本的安装目录，OUT 选新的本地目录。目录导出只需运行一次。

```sh
python3 -B "$S/scripts/verify.py"
python3 -B "$S/scripts/panel_inventory.py" --out "$OUT"
python3 -B "$S/scripts/audit.py" plan suite --panel contrast-four --model claude-fable-5-1,claude-fable-5-2 --sample 9
python3 -B "$S/scripts/audit.py" plan public --panel contrast-four --model gemini-4-argon --single-gold --sample 5
python3 -B "$S/scripts/audit.py" plan public --panel verify-four --model claude-fable-5-2 --sample 4
python3 -B "$S/scripts/audit.py" plan public --panel verify-art --model claude-opus-5-5 --sample 10
```

models.csv 列出各型号题数。pairs.csv 列出两两交集和三款 Claude 交集。evidence.csv 分别列出单型号、两款 Fable 同题、三款 Claude 同题的证据。同题出现在不同查询中会重复列出。比较时按目标组合、题集、当前型号和题面哈希定位。

- --single-gold 只接受唯一胜或唯一保和。--fit-budget 要求目标的历史有效回答全部同时落在计划输出上限和超时内。--baseline 指定事先选定的对照型号。筛选无交集时停止，不擅自改预算、型号、协议或题集。
- 常规四子棋审查默认仍用旧库。扩展区分题按完整题面和同一个第三型号对照，目标各至少 3 份有效答卷且命中率至少 80%，第三型号至少 3 份且不超过 40%。同型号同题按对局号、种子、完整响应哈希去重。排除重复传输、未正常结束、格式错误、提交与执行不一致的记录。探索模式选择命中率最低的合格对照，同率优先样本多者。存在筛选偏差，第三型号在某题得分低，不代表其整体能力弱。不同题可能使用不同对照。
- 按求解器胜、和、负三级评价，不比较距离胜负的步数。多解局面接受所有同等最优列。保留每个合法列的求解分数、合法列随机命中率与唯一解标志。随机命中高的题诊断力有限。必须分别报告唯一解、多解和留出结果。参考命中率以有效落子为分母，不等于正确交付率。
- 对两款 Fable，9 个共同局面中只有 1 个唯一解。若要求历史有效答卷在 8192 输出、210 秒以内，仅剩 5 个，要求 512 输出时没有符合条件的共同区分题。历史预算覆盖不能保证新调用不会触顶。输出上限未知，公开时限和接口超时不同。无完整答案时准确率差留空。
- Gemini 4 必须使用公开记录里的确切标识。Carbon、Carbon EAP、Argon、Argon Vertex、Hydrogen、Neon 分开统计。不能根据简称自动替换。留出题集不按答案或消耗二次筛选，缺额如实报告。若使用 --sample 取子集，先固定摘要与顺序，实测后不得替换失败题。

## 来源和独立性审计

原数据由 Kaggle 发布。使用 [Four in a Row Gameplay v19](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay/versions/19) 和 [Word Art Gameplay v11](https://www.kaggle.com/datasets/kaggle/word-art-gameplay/versions/11) 的公开记录，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 摘录原题、整理元数据并附本地求解标签，不含原始推理文本。来源方未对本项目背书。源对局号、步骤、版本、输入哈希、答案、用量、时长和剔除计数保存在 assets/kaggle-panels.json 中。每个 valid 数组按对局号、落子或首猜、输出 token、秒数、输入 token 排列。求解器与原包核验见 [sources.md](sources.md#四子棋主集和补充集)。

四子棋在模块 1.32.7 下按完整题面、棋盘和执子方匹配。先移除旧库棋盘与镜像，再排除旧库完整观测矩阵涉及的游戏及其种子。仅按数据是否合规、同型号可用份数至少三次和唯一可求解性冻结留出题号，然后从区分池排除留出局面、镜像与种子。原始留出清单 SHA-256 为 114b2d5325d20f8eec109255d26c7fd870191ffb373f1cd78bc22caec1a3e0d7。9 个局面涉及 32 局，同一局可能贡献多步。公开历史回顾性划分，无法保证未曾出现在其他研究、训练或历史探索中。不能视为前瞻性盲测。

Word Art 从 v11 的部分公开 ZIP 分段读取并校验完整成员。排除已用来源局、原题与旧目标词，再按首猜、无历史猜测、可核对队友画作和唯一目标词筛选。优先首轮，按固定哈希顺序取样，同一来源局、种子、图案、题面或目标词只保留一次，每型号至多 12 题。按覆盖缺口补齐后在计分前冻结名单。原始清单 SHA-256 为 5cb3ee3506b35eeb77f40c21536400739871875ef6bcf79ef12242b5d0456f44。78 题为首轮首猜，1 题为第三轮首猜。此集是独立任务，每题只有一次同型号原答。保留错误与正确，不能用同词不同图构造区分题，不能把此集当成四子棋能力的独立复验。旧任务与新任务的公开基线不可混算。

### 双向型号区分和低成本选题

```sh
python3 -B "$S/scripts/audit.py" plan suite --panel contrast-four --model "$A,$B" --directional --sample 6
python3 -B "$S/scripts/audit.py" plan public --panel contrast-four --model "$MODEL" --low-cost --sample 3
python3 -B "$S/scripts/panel_inventory.py" --out "$INDEX" --index-model "$MODEL"
```

A 和 B 按参数顺序确定。每型号的总题数由 sample 指定，至少 3，按 A 高 B 低、B 高 A 低、双方稳定三组均分，余数依序分配。每组要求双方各有至少三次有效观测，高为 ≥80%，低为 ≤40%。先按镜像局面去重。缺额保留，不从其他组补题。两型号发送完全相同的题面，参考答案按各自公开观测核对。报告查看 directions.csv、cross-model.csv 和计划中的 directions。低命中侧不纳入稳定能力保留。单向缺题时不能声称双向识别成功。

low-cost 要求各型号历史输出和耗时的 P90 均在上限和超时内。先按各型号输入 P90 最大值与输出 P90 最大值之和升序，再按耗时 P90 最大值排序，同成本沿用区分题排序。这个排序只估计资源，未使用渠道价格。fit-budget 要求所有有效历史样本均有覆盖。两种筛选都禁用于留出集。

episodes.csv 提供从公开型号到原题、题面散列、对局号、位置和链接的反查。可选 index-model 只过滤这张表。留出集隐藏原答和资源消耗。型号缺失请报告缺口。
