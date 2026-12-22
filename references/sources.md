# 公开数据地址与选题建议

| 想查什么 | 公开地址 | 推荐起点 | 对照依据 |
|---|---|---|---|
| ASCII 图形推断 | [Kaggle Word Art 对局 ZIP](https://www.kaggle.com/datasets/kaggle/word-art-gameplay) · [评分代码](https://github.com/Kaggle/kaggle-environments/blob/master/kaggle_environments/envs/word_art/harness.py) | 先筛公开原答逐字命中题，优先不同对局和轮次，记录同题重复依据 | 同一步的公开提交、上一状态 target_word 与模型实答分列 |
| 词语联想 | [Kaggle Word Association 对局](https://www.kaggle.com/datasets/kaggle/word-association-gameplay) · [榜单](https://www.kaggle.com/benchmarks/kaggle/word-association) | 3 个不同棋盘的第一轮提示者，再测猜词者 | 比提示合法性、提示覆盖数、己方命中与陷阱。不同合法提示无唯一标准答案 |
| 结构绘图 | [Tihu 鹈鹕规则](https://tihu.app/rules/) · [公开图库](https://tihu.app/) · [火烈鸟变体](https://habr.com/ru/articles/1102976/) | 鹈鹕骑自行车 3 次，火烈鸟骑独轮车 1 次 | 同型号、档位、日期公开样例，检查鸟种、轮数、车架、坐姿、脚踏、错位 |
| 行为预测 | [Human Behavior Bench 公开题](https://www.tryrehearsals.com/human-behavior-bench) · [Kaggle](https://www.kaggle.com/benchmarks/rehearsals/human-behavior-bench/leaderboard) | 车险续保、支付方式、订阅涨价、负债认知 | 比百分比绝对误差。分清人类数据、公开模型预测与新预测 |
| 多文档综合 | [Kaggle AA-LCR](https://www.kaggle.com/benchmarks/artificial-analysis/aa-lcr/versions/1) · [原始文件](https://huggingface.co/datasets/ArtificialAnalysis/AA-LCR/tree/main) | 建议题号 44 跨文档找共同人员、60 百分点变化、69 提取排序并列名单 | 标准答案及原始文档。单次长输入，不能替代长对话 |
| 多会话记忆 | [LongMemEval 仓库](https://github.com/xiaowu0162/LongMemEval) · [清洗版数据](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned/tree/main) | knowledge-update、multi-session、temporal-reasoning、无充分证据各一题 | 比较仅证据会话及完整会话，核对时间和更新 |
| 精确找回某轮 | [OpenAI MRCR](https://huggingface.co/datasets/openai/mrcr/tree/main) | 8 针样本，先第 2 次、再第 4 次，分长度抽取 | 核对指定次序、前缀、全文与最接近的候选轮次 |

## 内置快照与署名

数据由 Kaggle 发布，来源为 [Word Art Gameplay](https://www.kaggle.com/datasets/kaggle/word-art-gameplay) 和 [Word Association Gameplay](https://www.kaggle.com/datasets/kaggle/word-association-gameplay)，两份数据均按 [Creative Commons Attribution 4.0 International](https://creativecommons.org/licenses/by/4.0/) 提供。分发快照时一并保留本说明。原作者未对本工具背书。

assets/kaggle-public.json 从 23 场对局节选 35 个不同提示词。保留 prompt 原文和公开提交 public_action，将提示词包装为单条 user 消息，统一字段名并将提示词与数字拼为可读的 public_answer。猜图目标来自前一步观测。每条含 URL、对局号、步骤、选手、环境版本及原文 SHA256。public_first、public_s、public_pt、public_ct、public_rt、public_total 和 public_finish 来自该次公开调用。首次 token 和客户端可见首字的口径可能不同。对局非随机抽样，不能据此推算排行榜得分。

| 公开模型末段 | 猜图 | 词语联想 |
|---|---:|---:|
| claude-fable-5-2@default | 3 | 0 |
| claude-fable-5-1@default | 7 | 0 |
| claude-opus-5-5@default | 6 | 0 |
| gemini-4-carbon-eap | 6 | 11 |
| gemini-4-hydrogen | 0 | 1 |
| gemini-4-neon | 0 | 1 |

### 无网络选题

```sh
python3 -B "$S/scripts/audit.py" find "Word Art"
python3 -B "$S/scripts/audit.py" show K127740383-2-3
python3 -B "$S/scripts/audit.py" plan public --model claude-fable-5-2
python3 -B "$S/scripts/prepare.py" public --game word-art --public-model claude-fable-5-2 --round 1 --count 3 --out "$D/frozen"
```

内置 public 和 protocol 先按同型号选题，优先猜图和较早轮次，每个对局一题，最多三个对局。单个对局可含多道题，选择指定动作可用 --ids 加逗号分隔的完整题号。跨型号测试需事先确认。compare.py 省略 --bank 和 --other 时按题面散列从内置快照匹配。

prepare.py 的 public、history、roles 不指定来源时使用内置快照，--archive 只使用指定文件。--online 读取失败会放弃未完成的在线批次并按原过滤条件筛选内置对局，offset 和 scan 按该快照的对局顺序解释。若无匹配则报告缺口，其他独立阶段可继续。最近对局、指定新题和大上下文数据仍需相应外部来源。

## 可选在线扩充与本地归档

先确定公开模型标识。默认严格匹配，未写档位只允许无后缀或 @default。允许显式传入包含厂商路径的完整标识。需要其他模型作为对照时显式使用 --any-model，并按跨型号标注。公开版本标识有变化时不要擅自去掉版本后缀。每个对局最多取一个匹配动作。指定轮次可保证不混入后期历史。筛选条件不看公开答对与否。抽样按对局号降序，非随机总体估计。

```sh
python3 -B "$S/scripts/prepare.py" public --game word-art --public-model "$MODEL" --round 1 --count 3 --scan 20 --online --out "$D/art"
python3 -B "$S/scripts/prepare.py" public --game word-association --role clue --public-model "$MODEL" --count 3 --archive "$D/word-association-gameplay.zip" --out "$D/clues"
python3 -B "$S/scripts/prepare.py" history --game word-art --round 4 --public-model "$MODEL" --count 3 --online --out "$D/history"
python3 -B "$S/scripts/prepare.py" roles --game word-art --round 4 --public-model "$MODEL" --count 3 --online --out "$D/roles"
python3 -B "$S/scripts/audit.py" find "Word Art" --bank "$D/art"
python3 -B "$S/scripts/audit.py" show "$CASE_ID" --bank "$D/art"
```

- --online 只无凭证读取 Kaggle 公开目录和所选成员，单次有读取预算。站点需登录、网络不支持 Range、档案格式变化或题目稀少时，用合法取得的原始 ZIP 配 --archive。--offset 跳过指定数量的对局，--episodes 传逗号分隔的对局号。先小批，找不到题就报告扫描范围。
- catalog.json 提供 url、对局 source_id、locator、public_model、reference_sha、公开回答、可用的 token 和耗时。messages.zip 存按 SHA256 去重的角色消息。提问只取消息，绝不能拼入解答字段。--full 会显示完整输入，长题默认只读摘要。
- 对局网址加 ?select=对局号.json 定位文件。查 steps[步骤][选手].action.call_details[0] 和该步提交。公开耗时可能含平台排队、重试，不能直接认定上游推理速度。题面变化后保留旧题库，另建目录。
- Tihu 按榜单进入指定日期和模型档位的详情。页面常用 https://tihu.app/days/{date}/{model}/{effort}/{sample}/ 。只引用实际存在的页面。程序不自动下载或再发布第三方图片。SVG 生成、ASCII 文本猜图和真正传入图片是三种任务。

## 长上下文和调查题

先从上表链接获取所需公开数据。记录数据版本和文件哈希。不能从只有排行榜的网页推断逐题原答。不要将公开数据或用户生成的答卷打进 Skill 包。

```sh
python3 -B "$S/scripts/prepare.py" document --source "$D/raw" --ids 44,60,69 --out "$D/docs"
python3 -B "$S/scripts/prepare.py" memory --source "$D/raw" --ids update,time --out "$D/memory"
python3 -B "$S/scripts/prepare.py" mrcr --source "$D/raw" --ids needle --out "$D/mrcr"
python3 -B "$S/scripts/prepare.py" survey --source "$D/raw" --ids survey1 --out "$D/survey"
```

- document 读取 AA-LCR_Dataset.csv 和 AA-LCR_extracted-text.zip，按文档标识顺序构造完整输入，不把参考答案写入消息。
- 其他来源按 ID 读取单题 JSON，如 update.json。memory 取清洗版原始单条记录，保留 question_id、question_date、question、answer、answer_session_ids、haystack_sessions、haystack_dates 和 haystack_session_ids。
- mrcr 从公开 parquet 选择单行导出为 needle.json，保留 prompt、answer、desired_msg_index、n_needles、random_string_to_prepend。校验指定位次及完整答案后构造 S/L。大文件下载和 parquet 转换独立于推理程序，优先使用已有缓存。
- survey 与 dialog 接受人工核对的文本样本，字段为 url、source_id、messages，可另给 target、public_model、public_answer。survey 的 target 为 0–100 的整数。仅传合法授权的公开样例。改写题标明改写，禁止冒充官方复跑。

## 分层和证据

默认 public 最多 3 题，按公开原模型筛选。可用 --reference 固定公开参考型号。Word Art 的金标与公开答案忽略大小写后逐字比较。多解题、无金标题和近似词需手动复核。一个公开提交只算一次 single，两个观测标为 limited。它们可填补缺额，不能用于稳定题或区分题保留率。原答未命中只进 challenge。显式 --ids 保留用户选择，报告仍分层。外部题库按原选题执行，加 --stratify 启用此规则。

使用 --sample 20 --with-challenge 生成目标配额，稳定 8、区分 7、波动 3、挑战 2。默认不选挑战，前三类按权重重新分配。用最大余数取整。缺额优先补区分、稳定、单次命中、有限证据、波动。不同公开对局和轮次优先，不重复题面，不用错题补空。计划列出实际构成。--ids 不受配额限制。

可用 --evidence 指定已核实的本地 JSONL，每行四个非空字符串 payload、model、source、answer。payload 是同一题面消息的 SHA-256，source 是独立实测来源编号，answer 是按同一规则提取的猜词。先按原题、参数、角色和版本核验独立性，不要复制公开原答或把被测渠道的本批结果当基线。程序拒绝同一题同一型号重复来源，无法证明外部来源真实独立。--baseline 指定经核实的对照型号。

稳定要求含公开命中在内至少 3 次且命中率 ≥80%。区分还要求对照型号同题至少 3 次且命中率 ≤40%。20% 至不足 80% 为波动，低于 20% 或公开原答未命中为挑战。难度代理为 1 减参考命中率，区分度为两组命中率差。阈值用于筛查，不能据此证明模型替换。当前快照没有足够重复观测，不能宣称满足配额。

用 audit.py inventory --out 新目录 导出逐题清单，全程离线。每个公开型号单独预选。--reference 可限制型号。--sample 1 时有区分题就优先选它。可传与计划相同的 --baseline、--evidence、--sample 和 --with-challenge。导出中的 selected 是各型号独立预选，不是多型号实测笔数。多型号同题计划只用一个参考型号。
