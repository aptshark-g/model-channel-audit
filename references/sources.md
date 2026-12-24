# 公开数据地址与选题建议

| 想查什么 | 公开地址 | 推荐起点 | 对照依据 |
|---|---|---|---|
| 棋局决策 | [Kaggle Four in a Row](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay) | 三个 Claude 参考型号优先做同题重复验证，参见下方主集 | 用完全求解的唯一胜和列判分 |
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

内置 public 和 protocol 先按同型号筛选，优先重复对照证据。若只测猜图，指定 Word Art 题号。单个对局可含多道题，选择指定动作可用 --ids 加逗号分隔的完整题号。跨型号测试需事先确认。compare.py 省略 --bank 和 --other 时按题面散列从内置快照匹配。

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

使用 --sample 20 --with-challenge 生成目标配额，稳定 8、区分 7、波动 3、挑战 2。默认不选挑战，前三类按权重重新分配。用最大余数取整。缺额优先补区分、稳定、波动、单次命中、有限证据。不同公开对局和轮次优先，不重复题面，不用错题补空。计划列出实际构成。--ids 不受配额限制。

可用 --evidence 指定已核实的本地 JSONL，每行四个非空字符串 payload、model、source、answer。payload 是同一题面消息的 SHA-256，source 是独立实测来源编号，answer 是按同一规则提取的猜词。先按原题、参数、角色和版本核验独立性，不要复制公开原答或把被测渠道的本批结果当基线。程序拒绝同一题同一型号重复来源，无法证明外部来源真实独立。--baseline 指定经核实的对照型号。

稳定要求含公开命中在内至少 3 次且命中率 ≥80%。区分还要求对照型号同题至少 3 次且命中率 ≤40%。20% 至不足 80% 为波动，低于 20% 或公开原答未命中为挑战。难度代理为 1 减参考命中率，区分度为两组命中率差。阈值用于筛查，不能据此证明模型替换。原有文字游戏快照没有足够重复观测。下列棋局主集按全体 40 题配额分层。

用 audit.py inventory --out 新目录 导出逐题清单，全程离线。每个公开型号单独预选。--reference 可限制型号。--sample 1 时有区分题就优先选它。可传与计划相同的 --baseline、--evidence、--sample 和 --with-challenge。导出中的 selected 是各型号独立预选，不是多型号实测笔数。多型号同题计划只用一个参考型号。

## 四子棋主集和补充集

依据 Kaggle 发布的 [Four in a Row Gameplay](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay) 第 19 版，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 保留原题和提交位置，抽取落子、重排数据、合并统计并标注本地求解金标。来源方未对本项目背书。完整 ZIP 的 SHA-256 见 scripts/four.py。assets/kaggle-four.json 存原文、参考和对照记录，不含回答推理文本。

| 参考型号 | 稳定 | 区分 | 波动 | 挑战 | 主集合计 | 另加补充 |
|---|---:|---:|---:|---:|---:|---:|
| claude-fable-5-1 | 6 | 5 | 2 | 1 | 14 | 6 |
| claude-fable-5-2 | 4 | 6 | 2 | 1 | 13 | 7 |
| claude-opus-5-5 | 6 | 3 | 2 | 2 | 13 | 7 |
| 合计 | 16 | 14 | 6 | 4 | 40 | 20 |

在 19,912 场对局中按完整 prompt 的 UTF-8 SHA-256 分组，要求执子方、题面、棋盘及模块版本 1.32.7 一致。同一题同一型号按对局号、种子和完整回复哈希去重。仅纳入单次传输、正常结束、末行答案与实际落子相同的样本。不同局未必统计独立，观察到的命中率只代表这些有效回答，不能反推出服务可用性。60 题排除了左右镜像重复和同棋盘不同措辞。共 3,437 条作答，来自 2,457 场对局。

用 [Pascal Pons 求解器](https://github.com/PascalPons/connect4/tree/d6ba50d8aaf2308c769d9bf2abd42d90f34baf41) 和 [7x6_small.book](https://github.com/PascalPons/connect4/releases/tag/book) 对所有合法列评分。opening 为从 1 起算的落子序列，输出答案从 0 起算。按胜、和、负比较，不比较胜负所需步数。只收唯一胜列或无法获胜时唯一和列。按原题末行 Final Answer 加冒号和数字 0–6 判定，格式不符单列复核。每行 observed、control 分别为参考与对照的 [对局号, 落子] 列表，定位到该对局与 locator 相同的步骤和选手下标。public_answer 取本层代表记录，非挑战取命中例、挑战取未命中例。比对时必须同时展示 ref_hits / ref_n 与 baseline_hits / baseline_n。

各题筛选对照型号，只表示该题观察到的表现。先看至少三份有效作答的其他型号，参考命中率 ≥80% 且存在 ≤40% 的对照时列入区分候选，选符合条件且记录最多的对照，其他层按观测数选择对照。按两侧较小样本量、参考样本量、题面哈希择优，波动层优先接近 50%。分配时优先给区分候选较少的型号保留独立局面。存在按结果筛题的偏差，不能解释为总体模型强弱、显著性或身份鉴定。挑战默认不发。核心保留率只计同型号稳定和区分层。不要将同一份题目同时用于选题和宣称独立验证。

主集比例只对三个型号汇总成立。按每个参考型号分别运行 plan public --model 型号 --panel main --sample 20 --with-challenge 可预览全部该型号主集。sample 是上限，若计划显示缺额，核对上表。省略 --panel 可取每型号 20 题，含补充集时稳定、区分、波动、挑战依次为 29、16、9、6。--panel reserve 只看补充集。只要区分题可用 --contrast-only --sample 3，样本不足不补其他类别。它对组合入口仅允许 public 阶段，inventory 按 selected 标出拟选题。原始猜图请用 --ids。--baseline 明确指定其他对照时不复用不匹配的对照成绩，冻结棋局不混入外部观测。

离线复核用 python3 -B scripts/four.py。带 --archive 指向第 19 版完整 ZIP 可逐条核实。带 --openings 输出全部开局。将开局逐行传给上述独立求解器的 -a 模式，用 --scores 指向其标准输出进行比对。求解器和开局库无需打包或在线执行。题面不得携带答案、走法历史、对局号、评分或对照信息。

## 复核同题时先核对环境

同一目标词可能有不同画手、不同图案或上一轮猜测。Word Art 要核对完整输入、角色、题面和目标，不能按词合并，更不能把 ASCII 猜词当成 PNG 视觉能力。四子棋只比较原样题面、棋盘、执子方和同一版本。镜像局面可以用于去重，不能将另一侧的答卷算进本题。

四子棋固定为 [Kaggle v19](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay/versions/19)，模块 1.32.7，游戏 0.1.0。原来 3,437 份为入选的代表型号和对照记录。扩展表 assets/kaggle-observations.json 从相同公开 ZIP 提取，按完整题面 SHA-256 和公开型号（含档位）分组。共 60 题、48 个型号标识、1,469 组，33,610 条有题面和型号的候选中 33,207 条通过校验。valid 各行依次为对局号、从零起算的落子、输出 token、耗时秒、输入 token。excluded 按首次不合格原因保留对局号。原因包括传输次数、结束原因、格式、实际落子、环境、棋盘及对局、种子或回复重复。没有可识别题面的失败不在这个分母里。使用 four.py --archive 可重新提取，逐字节核对整张表。数据遵循原包 CC BY 4.0 许可，仅保留公开统计及出处，不含模型推理正文。

多型号严格复核使用下面的离线预览。常规套件按各型号选题。仅指定 public 的组合会按首型号选题，仅表示输入相同。--paired 要求全部目标各有至少三份有效答卷且命中率至少 80%。--contrast-only 另要求同一个第三型号至少三份有效答卷且命中率不超过 40%，多型号时自动启用交集。缺额不补。--baseline 可提前固定完整对照型号。省略时从满足条件的其他型号中选命中率最低者，同率时先选样本多者。必须标注按结果选取。固定对照也不能消除题库已筛过的偏差。补充集也参与过筛选，尚无独立验证集，不得用它证明总体退化。

```sh
python3 -B "$S/scripts/audit.py" plan suite --stages public --paired --contrast-only --model claude-fable-5-1,claude-fable-5-2
```

例题 [F126472955-10-0](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay/versions/19?select=126472955.json) 位于 steps[10][0]，开局 44444355，唯一保和列 2。两款 Fable 的公开有效回答分别命中 6/6 和 10/10。第三型号 GPT-5.5 为 0/4。代表题号的来源型号不决定其他型号的分母。此题只用于单步诊断，整局复现还需相同对手、开局、规则和胜负口径。

| 条件 | 公开对局 | 本地计划如何解释 |
| --- | --- | --- |
| 时间 | actTimeout 为每步 3600 秒，runTimeout 为整局 108000 秒 | 客户端超时属于另一个计时范围，不可把整局或单步时限直接设为 API 超时 |
| 生成参数 | 例题两款模型均标有 @default，输入为 423 token。逐请求输出上限、推理预算、温度和传输协议未披露 | 逐笔列出实际协议、上限、档位、超时和输入量。观测到的输出量无法反推官方上限 |
| 历史覆盖 | 对同一份有效回答同时检查 generation_tokens 和 duration_secs | 展示分别覆盖数与交集。历史覆盖不足时先告警，增加输出或超时后须重新审阅计划与预算 |
| 分母 | 按有效回答筛过 | 只能对照有效落子的表现。不得用公开命中率减渠道全请求正确交付率。无可评分答案时准确率和差值留空 |

### FACTS Parametric 金标核对

从 [Kaggle 公开样本](https://www.kaggle.com/datasets/kaggle/facts-parametric-public-examples) 取得 CSV 或原始 ZIP。使用原始列 url、query、answer、topic。数据行从 1 开始计数，不包含表头。只发送 query，冻结文件散列和行号。仅忽略大小写和多余空白后完全匹配才自动判命中。日期、别名及其他不一致留待复核。缺逐题原模型答卷，不填原模型成绩，不计核心保留率，不复现[官方榜单](https://www.kaggle.com/benchmarks/google/facts-parametric/leaderboard)评分。

```sh
python3 -B "$S/scripts/prepare.py" facts --source "$CSV_OR_ZIP" --ids 1,2,3 --out "$BANK"
python3 -B "$S/scripts/audit.py" plan facts --bank "$BANK" --model "$MODEL"
```

## 成对复核补充集

基于 Kaggle 发布的 [Four in a Row Gameplay v19](https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay/versions/19)，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 再分发节选及派生统计。保留原题，按前述本地求解器标记胜和负最优列。未收录推理文本。Kaggle 未对本工具背书。原包摘要见 four.ARCHIVE，补充数据摘要在 panels.paired_data 中校验。用 panel_inventory.py 导出 paired-inventory.csv 查看题号、原始对局号、定位和棋盘散列。

- standard-four 是历史低上限诊断集。Fable 5.1、5.2 默认档各至少三份合格答卷，均命中唯一胜列或和列，每份历史输出至多 512。8 个完整题面对应 5 个去重局面，含两个空盘变体。按目标中较低的命中率与第三方命中率之差排序。即使最强差距也只有约 57.14 个百分点，未达到低命中对照不超过 40% 的要求。严格模式应返回空集。
- holdout-four 先排除旧主集和扩展集出现过的棋盘及其镜像。按最优列数量、固定哈希顺序选 6 个新局面，每题最多 3 个并列最优列。只按资格和固定哈希取双方各 3 份有效答案，不按任何一方命中与否选题。共 36 份，保留公开错答。每份保留对局号、落子、输出、耗时与输入，答案分母已筛选，不能估计服务可靠性。
- study-four 单独剔除上述留出对局和相同种子后，再按相同的标准档条件筛选。两型号共有 7 道题、4 个独立局面。留出与此探索集没有共同对局、种子或等价棋盘。旧题库和 standard-four 可能使用过相同对局的其他回合，因此隔离只对这次重新划分的两组成立。不能宣称对所有历史测试独立。相同目标词但图案不同的猜图仍不视为同题。
