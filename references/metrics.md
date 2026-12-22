# 指标与报告核对

每个新目录从 report.html 打开。逐笔明细.csv 可直接用中文列名查看。attempts.csv 包含完整元数据，comparison.csv 含参考答案与实答，pairs.csv 含配对差异，issues.csv 列失败和异常线索。summary.csv 是渠道、型号和凭证组总览，performance.csv 细分阶段协议参数，by-task.csv 细分题型和变体。feedback.md 是示例草稿，不自动发送。实测保存解析后的正文、回执和哈希，不保存隐藏思考或完整请求头。

## 可用性

- n 包含每笔实际请求，重复另计。complete_all_pct 为完整交付占全部请求比例。delivery_pct 分母去除人工取消。HTTP 200、可见正文、正常结束、格式合规、答案正确为不同层次。Chat SSE 要求唯一 DONE 且 stop，JSON 不要求 DONE。无用量单独告警。
- HTTP 状态用 http_codes 查看，交付类型用 outcomes 查看。200 空文、触顶、缺 DONE 等指标可重叠。错误率需明确分母。timeout 是客户端等待上限，不能当成模型实际完成时长。取消、断流、未执行、缺证据分别列出。
- rated 仅含完整且有明确正确或错误判据的样本。scored_pct 为 correct/rated。人工复核、无唯一答案、缺答案均不塞入正确率。需要评价用户最终拿到正确答案的概率时，另列同类客观题的正确交付数/有效发出数。
- 不同请求的日志完整性和题型可能不同。不得把混合汇总当渠道排名。时间来自客户端和历史原表，非服务器内部耗时。

## 速度

- 均按秒。新请求用单调时钟，at 是北京时间。dns、tcp、tls 是各自耗时，sent、headers、first_body、first_data、first、last、sec 均从发起累计。first_body 是客户端读到的首块，不等于精确网络首字节。
- first 是流式首个可见文本片段。角色、空 delta、纯空白、推理字段、心跳、usage 不算。保留正文原始空白及散列。first_reason 只记首个显式推理片段时间，terminal_at 与 terminal_count 标注结束事件时间与次数。sec 是本地读取结束耗时，不代表对端关闭时间。非流式不估首字。headers 到 first 是 after_headers，last 到结束是 drain。max_gap 为连续可见片段之间的最长间隔，单帧不记零。gaps_5s 是新测中间隔不少于 5 秒的次数。统计时区分停顿和首字等待。
- chars_per_s 为可见字符/总秒，stream_chars_per_s 为第一片段之后的字符/首末可见片段间隔。reported_tokens_per_s 为报告输出 token/总秒，可能含隐藏推理，不能叫模型解码速度。检查固定抄写是否正确再比较。未知不记 0。
- 完整交付的耗时和失败耗时分开汇总。给出样本数、P50、P95、最大值、30 秒与 60 秒以上次数。P95 用最近秩，小样本可能就是最大值。比较性能需同地址、协议、档位、问题、输出约束，配对列中 delta_s 为 B 减 A，仅双侧完整计算。旧样本缺时序时不得推算。
- pt、ct、rt、cached 依次为报告输入、输出、推理及缓存读取。判断 total、text_tokens、output_tokens 差异先确认协议语义。usage_missing 与 usage_unknown 分开。未报告推理不能按零处理。报告字段异常不能证明少算或多收。

## 复核答案

- Word Art 按末尾 guess 字段取值。涉及单复数或格式歧义时按对局版本复核。public_exact 只表示公开首答与目标逐字相同，正式判分仍按对局版本。Word Association 提示词看合法性和队友结果，不同合法提示不必判错。
- MRCR 严格比较前缀和正文，不吞掉末尾空白。定位使用去前缀的 SequenceMatcher 和八个候选，最高相似度不能证明逐字相同。AA-LCR 与 LongMemEval-S 打开本地题库 catalog.json，对照题目证据和别名人工评阅。调查题看绝对百分点误差。
- 鹈鹕和火烈鸟任务是文字生成 SVG。实测程序只做保守静态筛查，未覆盖的合法元素交人工核对。新产物以 .svg.txt 保存，在禁止网络和脚本的隔离环境渲染后再判断鸟种、轮数、车架、坐姿、脚踏、错误和完整性。本地视觉复核不能冒充 Tihu 排名。实际图像识别另需标准栅格图、转换完整性和传输证据，ASCII 猜图与 SVG 生成都不能替代识图测试。

diagnostics.csv 汇总异常、建议和冷却秒数。live 的 action 是当时执行的策略，offline 对没有策略的旧记录给出逐条建议，inspect 表示需核对配对条件，不表示已发出对照。可重复传入 --input 合并多个独立日志，每条按一次观测统计，避免重复导入。冷却秒数根据原响应计算，不能从回放时间重新起算。分组和请求 ID 均属私有运行信息，反馈草稿需人工审核。

## 质量与复用

usage_state 区分 missing、invalid、partial、inconsistent、complete。字段缺失、无有效整数、分项不全、数值矛盾都不计入完整有效用量。显式整数零保留，不能用字符串、负数或布尔值充数。有可见输出但报告输出为零需核对。旧记录缺帧时保留旧口径，不凭汇总恢复时序。

同批 quick 和 speed 共用同一请求时，covered_stages 标出覆盖阶段。阶段表可同时引用同笔结果，不能跨阶段相加。实际请求总数以 attempts.csv 或 summary.csv 为准。
