"""Offline aggregation. Missing time, token and grade fields never become zero."""
import csv
import visual
import adaptive
import evidence
from prepare import model_match
import four
import html
import json
import math
import statistics
from collections import Counter,defaultdict
from pathlib import Path
from string import Template
from diagnosis import diagnose
ROOT=Path(__file__).resolve().parents[1]

def valid(n):return type(n) in (int,float) and math.isfinite(n)
def percentile(seq,q):
    if not seq:return None
    x=sorted(seq)
    return round(x[max(0,math.ceil(q*len(x))-1)],4)

def scoring(rows):
    rated=[r for r in rows if r.get('verdict')=='complete' and r.get('grade') in ('correct','wrong')]
    correct=sum(r['grade']=='correct' for r in rated)
    return dict(scoring_status='可评分' if rated else '无可评分答案',scorable=len(rated),hits=correct,
                accuracy_pct=round(100*correct/len(rated),2) if rated else None)


def derive(x):
    r=x.copy()
    if r.get('native_finish')=='refusal' and r.get('verdict') in ('abnormal_finish','empty'):
        r.update(verdict='refusal',detail_state='legacy_unknown')
    if r.get('verdict')=='refusal':r.pop('grade',None)
    notes=evidence.annotate(r)
    if r.get('archive') in ('blocked_sensitive','write_failed','unsupported_permissions'):
        notes.append('未保存原文，核查敏感字段或本地权限，不重发')
    finding=diagnose(r)
    if x.get('action') in ('paired_control','stop') and x.get('category')==finding['category']:
        finding.update(action=x['action'])
    r.update(finding)
    def diff(a,b):
        if valid(r.get(a)) and valid(r.get(b)) and r[a]>=r[b]:return round(r[a]-r[b],4)
    r['after_headers']=diff('first','headers')
    r['body_to_first']=diff('first','first_body')
    if r.get('body_to_first') is not None and r['body_to_first']>=30:
        notes.append('收到响应体后等待正文至少30秒，原因待核')
    r['visible_span']=diff('last','first')
    r['drain']=diff('sec','last')
    if r.get('sec') and r.get('verdict')=='complete':
        if valid(r.get('chars')):r['chars_per_s']=round(r['chars']/r['sec'],3)
        if valid(r.get('ct')) and r.get('usage_state')=='complete' and not r.get('over_cap') and not r.get('parts_delta'):r['reported_tokens_per_s']=round(r['ct']/r['sec'],3)
        if r['visible_span'] and r.get('postfirst_chars'):r['stream_chars_per_s']=round(r['postfirst_chars']/r['visible_span'],3)
        if r.get('public_s'):r['time_ratio']=round(r['sec']/r['public_s'],3)
    if r.get('task')=='Human Behavior Bench' and str(r.get('answer','')).isdigit() and str(r.get('target','')).isdigit():
        r['error_pp']=abs(int(r['answer'])-int(r['target']))
    if r.get('task') in ('Word Art',four.TASK) and r.get('target') and r.get('public_answer'):
        t=r['target'].upper()
        ans=r['public_answer'].strip().upper()
        r['public_exact']=ans in {str(n) for n in (r.get('gold_columns') or [t])}
        r['same_answer']=r.get('answer','').strip().upper()==ans if r['verdict']=='complete' and r.get('answer') else None
        r['difference']='未完整交付' if r['verdict']!='complete' else '待核分' if r.get('grade') not in ('correct','wrong') else ('公开命中' if r['public_exact'] else '公开未逐字命中')+' / '+('实测命中' if r['grade']=='correct' else '实测未命中')
    if r.get('task')=='FACTS Parametric':
        r['reference_scope']='仅有金标，不用于原模型保留率'
    if r.get('stage') in ('history','roles') and r.get('variant') in ('N','M'):r['reference_scope']='输入格式有变化，仅作内部配对'
    if r.get('public_model') and r.get('model') and r['model'] not in r['public_model']:
        r['reference_scope']=r.get('reference_scope') or '模型标识不同或不可比'
    if '-eap' in str(r.get('public_model','')) and '-eap' not in r.get('model',''):r['reference_scope']='公开 EAP 与接口不同，不能归因为同型号退化'
    r.update(delivered=r.get('verdict')=='complete',
             scorable=r.get('verdict')=='complete' and r.get('grade') in ('correct','wrong'))
    if r.get('task')==four.TASK:
        r['format_ok']=r['scorable'] if r['delivered'] else None
        if r.get('budget_warning'):notes.append(r['budget_warning'])
        if r.get('public_step_s'):
            r['conflicts']=r.get('budget_warning') or '未观察到预算缺口，公开设置仍未知'
            if valid(r.get('pt')) and str(r['pt']) not in r.get('ref_input_tokens','').split(','):
                r['conflicts']+=' / 输入 token 未对齐'
    if r.get('verdict')=='length_empty' and r.get('reason_frames') and r.get('rt')==0:
        notes.append('触顶无正文且有推理事件、推理计量为零，需核对字段映射，不能据此判定错扣')
    if r.get('ct') and r.get('output_tokens')==0:notes.append('兼容输出为零')
    if r.get('visible') and r.get('text_tokens')==0:notes.append('正文计数为零')
    if r.get('reason_frames'):
        if r.get('rt')==0:notes.append('推理帧存在但计数为零')
        elif r.get('rt') is None:notes.append('有推理事件，缺推理分项')
    if valid(r.get('ct')):
        if valid(r.get('rt')) and r['rt']>r['ct']:notes.append('推理计数超过输出计数')
        if r.get('visible') and r['ct']==0:notes.append('存在正文但输出为零')
        if r.get('status')==200 and r.get('visible') is False and r['ct']>0:notes.append('无正文但报告输出消耗')
        if r['ct']>=4096 or valid(r.get('cap')) and r['cap']>0 and r['ct']>=.9*r['cap']:
            notes.append('高输出消耗，需核对')
    if r.get('status')==200 and r.get('visible') is False:notes.append('成功状态无正文')
    if all(valid(r.get(k))for k in ('total','pt','ct')) and r['pt']+r['ct']!=r['total']:notes.append('总量口径需核对')
    if r.get('usage') and (r.get('ct') is None or r.get('pt') is None):notes.append('缺分项')
    if r.get('usage_state') in ('invalid','partial','inconsistent'):
        notes.append({'invalid':'用量无效','partial':'用量不完整','inconsistent':'用量数值矛盾'}[r['usage_state']])
    elif r.get('usage_state')=='missing' and r.get('status')==200:notes.append('缺用量')
    if r.get('terminal_count',0)>1:notes.append('重复结束标记')
    if r.get('model') and r.get('returned')and r['returned']!=r['model']:notes.append('返回别名有差异')
    if r.get('verdict')!='complete':notes.append(r['verdict'])
    if r.get('grade')=='wrong':notes.append('判错')
    r['flags']=' / '.join(notes)
    return r

def summary(rr):
    codes=Counter(r.get('status')for r in rr)
    v=Counter(r['verdict']for r in rr)
    ok=[r for r in rr if r['verdict']=='complete']
    eligible=[r for r in rr if r['verdict']!='cancelled']
    grades=Counter(r.get('grade')for r in ok)
    total=len(eligible)
    rated=grades['correct']+grades['wrong']
    objective=[r for r in eligible if r.get('task') in ('计算','倒序','固定抄写','MRCR-8','FACTS Parametric','Public exact')
               or r.get('task') in ('Word Art',four.TASK) and r.get('target') or r.get('grade') in ('correct','wrong')]
    delivered=[r for r in objective if r['verdict']=='complete']
    hits=sum(r.get('grade')=='correct' for r in delivered)
    core=[r for r in objective if r.get('stratum') in ('contrast','stable') and (r.get('public_exact') or r.get('capability_phase')=='screen' and r.get('ref_rate',0)>=.8)
          and r.get('public_model') and r.get('model') and model_match(r['model'],r['public_model'])]
    core=[r for r in core if r.get('independent_position',True)]
    retained=sum(r.get('verdict')=='complete' and r.get('grade')=='correct' for r in core)
    a=dict(n=len(rr),cancelled=v['cancelled'],eligible=total,http200=codes[200],complete=len(ok),
           delivery_pct=round(100*len(ok)/total,2) if total else None,correct=grades['correct'],rated=rated,
           scored_pct=round(100*grades['correct']/rated,2) if rated else None,
           empty200=sum(r.get('status')==200 and r.get('visible')is False and r['verdict']!='cancelled' for r in rr),
           truncated=sum(r.get('finish')=='length' for r in rr),missing_done=v['missing_done'],missing_terminal=v['missing_terminal'],
           http429=codes[429],http502=codes[502],http503=codes[503],timeout=v['timeout'],
           disconnected=v['disconnect']+v['tls'],usage_missing=sum(r.get('usage')is False and r.get('usage_state','missing')=='missing' for r in ok),
           usage_unknown=sum(r.get('usage')is None for r in ok),outcomes=json.dumps(v,ensure_ascii=False),http_codes=json.dumps(dict(codes)))
    a.update(scoring(rr))
    a['refusals']=v['refusal']
    positions=[r for r in rr if r.get('independent_position')]
    a.update(independent_positions=len(positions),mirror_checks=sum(r.get('independent_position') is False for r in rr),
             position_accuracy_pct=scoring(positions)['accuracy_pct'])
    a.update(objective=len(objective),objective_delivered=len(delivered),objective_hits=hits,
             delivered_accuracy_pct=round(100*hits/len(delivered),2) if delivered else None,
             e2e_pct=round(100*hits/len(objective),2) if objective else None,
             core_n=len(core),retained=retained,retention_pct=round(100*retained/len(core),2) if core else None,
             pending_review=len(delivered)-rated,unknown=v['unknown'])
    for label in ('partial','invalid','inconsistent'):
        a['usage_'+label]=sum(r.get('usage_state')==label for r in ok)
    a['duplicate_terminal']=sum(r.get('terminal_count',0)>1 for r in rr)
    for k in ['sec','first','first_reason','last','terminal_at','headers','first_body','first_data','body_to_first','after_headers','dns','tcp','tls','sent','visible_span','drain','max_gap','chars_per_s','stream_chars_per_s','reported_tokens_per_s','error_s']:
        if k=='error_s':arr=[r['sec']for r in eligible if r['verdict']!='complete' and valid(r.get('sec'))]
        else:arr=[r[k]for r in ok if valid(r.get(k))]
        a[k+'_n']=len(arr)
        if not arr:continue
        a[k+'_p50']=round(statistics.median(arr),4)
        a[k+'_p95']=percentile(arr,.95)
        a[k+'_max']=round(max(arr),4)
        a[k+'_mean']=round(statistics.mean(arr),4)
    a['complete_with_usage']=sum(r.get('usage') is True for r in ok)
    a['http200_pct']=round(100*codes[200]/len(rr),2)
    a['complete_all_pct']=round(100*len(ok)/len(rr),2)
    a['slow30']=sum(r.get('sec',0)>=30 for r in ok if valid(r.get('sec')))
    a['slow60']=sum(r.get('sec',0)>=60 for r in ok if valid(r.get('sec')))
    a['stall5']=sum(r['max_gap']>=5 for r in ok if valid(r.get('max_gap')))
    return a

def safe(v):
    return "'"+v if isinstance(v,str) and v.lstrip().startswith(('=','+','-','@')) else v
def csvfile(path,rows,cols=None):
    with path.open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.DictWriter(f,cols or list(dict.fromkeys(k for r in rows for k in r)),extrasaction='ignore')
        w.writeheader()
        for r in rows:w.writerow({k:safe(v) for k,v in r.items()})
def table(rows,head):
    esc=lambda a:html.escape('—'if a is None or a=='' else str(a))
    return '<div class="tbl"><table><thead><tr>'+''.join('<th>'+esc(v)+'</th>' for v in head.values())+'</tr></thead><tbody>'+''.join('<tr>'+''.join('<td>'+esc(r.get(k))+'</td>' for k in head)+'</tr>' for r in rows)+'</tbody></table></div>'

def group(rows,keys):
    result=defaultdict(list)
    for r in rows:result[tuple(r.get(k) for k in keys)].append(r)
    return [dict(zip(keys,k))|summary(v) for k,v in result.items()]

def compare(rows):
    pairs=defaultdict(dict)
    for r in rows:
        if r.get('stage') not in ('roles','history','long','protocol','dialog','speed','quick') or not r.get('pair'):continue
        if any(r.get(k) is None for k in ('executor','bank_sha','repeat_count','timeout_s','api','effort','cap')):continue
        key=(r['model'],r['endpoint'],r['stage'],r['pair'],r.get('repeat',1),r.get('cohort'),
             r['executor'],r['bank_sha'],r['timeout_s'],r['repeat_count'],r['api'],r['effort'],r['cap'],r.get('batch'))
        pairs[key][r['variant']]=r
    for key,g in pairs.items():
        for left,right in [('N','H'),('H','M'),('S','L'),('H-S','H-J'),('N-S','N-J'),('JSON','SSE'),('flat','roles')]:
            if left not in g or right not in g:continue
            a,c=g[left],g[right]
            both=all(r['verdict']=='complete'for r in (a,c))
            row=dict(covered_stages=a.get('covered_stages'),model=key[0],endpoint=key[1],stage=key[2],pair=key[3],contrast=left+' → '+right,both_complete=both)
            for label,r in [('a',a),('b',c)]:
                for field in ['id','variant','rid','verdict','grade','answer','sec','first','pt','ct','rt','cap','effort','mode','payload']:
                    row[label+'_'+field]=r.get(field)
            if key[2]=='protocol' and a.get('payload')!=c.get('payload'):row['warning']='协议输入不一致'
            if both and all(valid(r.get('sec')) for r in (a,c)):row['delta_s']=round(c['sec']-a['sec'],4)
            yield row

def write(out,rows,title):
    out=Path(out)
    rows=[derive(q) for q in rows]
    suggestions=[scope|adaptive.guidance(group) for scope,group in evidence.grouped(rows,('batch','model','cohort'))]
    csvfile(out/'discovery.csv',suggestions)
    extra=[r for r in rows if r.get('stage')=='followup']
    csvfile(out/'followup.csv',extra,('batch','model','dataset','dataset_version','url','source_id','domain','payload',
        'stratum','direction','as_of','window_days','source_latest','public_model','ref_hits','ref_n','baseline_model','baseline_hits',
        'baseline_n','rate_gap','control_policy','selection_score','verdict','answer','target','grade','cap','effort'))
    visual.render(out,rows)
    art=[r for r in rows if r.get('render')]
    csvfile(out/'visual.csv',art,'id model case render png visual_score coverage contrast edge_ratio'.split())
    cards=[]
    for r in art:
        label=html.escape(' · '.join(str(r.get(k,'')) for k in ('model','case','id')))
        body=(f'<img src="{r["png"]}" width="260" alt="PNG"><p>像素检查 {r["visual_score"]}/4</p>'
              if r.get('png') else html.escape(r['render']))
        cards.append(f'<figure>{body}<figcaption>{label}</figcaption></figure>')
    gallery='<div class="gallery">'+''.join(cards)+'</div>' if cards else '无绘图任务。'
    keys=['endpoint','model','cohort','panel','answer_rule','executor','bank_sha','api','mode','cap','timeout_s','effort','repeat_count']
    for r in rows:
        if not r.get('executor') or not r.get('bank_sha'):
            r['cohort']=str(r.get('cohort') or '')+' / '+str(r.get('batch') or '版本未核验')
    overview=group(rows,keys)
    assessment=[]
    for scope,observations in evidence.grouped(rows,('batch','endpoint','cohort')):
        profiles={r['model']:r['capability_profile'] for r in observations if r.get('capability_profile')}
        assessment.extend(scope|item for item in evidence.progression(observations,profiles))
    csvfile(out/'assessment.csv',assessment,None if assessment else ['model','finding'])
    dated=[r for r in rows if r.get('recency')]
    csvfile(out/'recency.csv',dated,('id endpoint model public_model panel case reference_sha module_version game_version '
        'ref_hits ref_n ref_rate recent_since as_of window_days recent_hits recent_n recent_rate recent_output_p50 recent_seconds_p50 '
        'prior_since prior_hits prior_n prior_rate prior_output_p50 prior_seconds_p50 change_pp baseline_model peer_recent_hits '
        'peer_recent_n peer_recent_rate peer_prior_hits peer_prior_n peer_prior_rate additional_records undated_n old_n boundary_n future_n '
        'recency verdict grade recent_episodes prior_episodes timeline_source timeline_sha episodes_sha games_sha').split())
    usage=list(evidence.metering(rows))
    controls_report=list(evidence.experiments(rows))
    repeated=list(evidence.repeated_errors(rows))
    csvfile(out/'metering.csv',usage)
    csvfile(out/'experiments.csv',controls_report,None if controls_report else ['experiment','transition'])
    csvfile(out/'repeated-errors.csv',repeated,None if repeated else ['payload','answer','observations'])
    csvfile(out/'connections.csv',[dict(id=r['id'],model=r['model'],**item) for r in rows for item in r.get('handshake_failures',[])],
            ['id','model','phase','error','sec','at'])
    directions=group([r for r in rows if r.get('direction')],keys+['direction'])
    csvfile(out/'directions.csv',directions,None if directions else keys+['direction','n'])
    strata=group([r for r in rows if r.get('stratum')],keys+['stratum'])
    csvfile(out/'strata.csv',strata,None if strata else keys+['stratum','n'])
    comparisons=[]
    controls={}
    for r in rows:
        if any(r.get(k) is None for k in ('batch','payload','executor','bank_sha','timeout_s','repeat_count','api','effort','cap','mode')):continue
        key=tuple(r.get(k) for k in ('executor','bank_sha','timeout_s','repeat_count','batch','endpoint','stage','case','payload','api','mode','cap','effort','repeat','variant'))
        first=controls.setdefault(key,r)
        if first['model']==r['model']:continue
        entry={k:r.get(k) for k in ('payload','case','stratum','board_sha','position_first','independent_position','executor','bank_sha','cap','timeout_s','repeat_count','api','mode','effort')}
        for prefix,attempt in [('a',first),('b',r)]:
            for k in ('model','id','sec','verdict','grade','answer','rid'):entry[prefix+'_'+k]=attempt.get(k)
        entry['both_scorable']=first['scorable'] and r['scorable']
        entry['accuracy_delta_pp']=None
        entry['comparison_note']='逐笔仅看交付和答案，单题不推断能力差距' if entry['both_scorable'] else '缺少可评分配对，差值留空'
        comparisons.append(entry)
    csvfile(out/'cross-model.csv',comparisons,None if comparisons else ['payload','case','a_model','b_model'])
    stage_rows=[]
    for row in rows:
        covered=row.get('covered_stages')
        if isinstance(covered,list) and sorted(str(x) for x in covered)==['quick','speed']:
            stage_rows.extend(row|dict(stage=stage) for stage in covered)
        else:stage_rows.append(row)
    groups=group(stage_rows,keys+['stage','task','variant'])
    csvfile(out/'performance.csv',group(stage_rows,keys+['stage']))
    metrics={'id':'编号','endpoint':'接口地址','at':'北京时间','model':'请求型号','returned':'响应型号','task':'任务','stage':'阶段','case':'来源案例','source_id':'原题或对局号','url':'公开题源','locator':'定位','mode':'传输模式','api':'API 协议','native_finish':'原始结束原因','uncached_input':'未缓存输入','effort':'推理档位','cap':'输出上限','nmsg':'消息数','status':'HTTP','verdict':'交付状态','grade':'答案判定','answer':'实答或摘要','public_answer':'公开实答','target':'标准或参考','dns':'DNS秒','tcp':'TCP秒','tls':'TLS秒','sent':'发完累计秒','headers':'收到响应头累计秒','first_body':'首个响应体块累计秒','first_data':'首个数据事件累计秒','first_reason':'首推理片段秒','first':'首个非空白片段累计秒','terminal_at':'结束标记秒','terminal_count':'结束标记数','usage_state':'用量状态','covered_stages':'复用阶段','last':'最后可见片段累计秒','after_headers':'头到正文秒','visible_span':'正文持续秒','max_gap':'最长正文停顿秒','drain':'末正文到结束秒','sec':'总秒','chars':'可见字符','chars_per_s':'端到端字符每秒','stream_chars_per_s':'流式首段后字符每秒','reported_tokens_per_s':'报告输出token每秒含等待','pt':'输入token','ct':'输出token','rt':'推理token','cached':'缓存读取','total':'总token','finish':'结束原因','done':'有DONE','usage':'有用量','flags':'核查项','rid':'请求ID','body_request_ids':'错误体请求ID','route_group':'回报分组','response_id':'响应ID','error_code':'服务端错误码','category':'分类','cause':'证据说明','action':'决策','next_step':'处理建议','retry_after_s':'原响应冷却秒数','error':'错误','request_sha':'请求体哈希'}
    metrics.update(usage_fields='计量字段',usage_consistency='用量算术核对',usage_finality='用量终态',
                   text_tokens='正文token',parts_sum='正文加推理',parts_delta='报告减分项',parts_ratio='报告除以分项',
                   over_cap='报告超限',body_to_first='首包至正文秒',ct_vs_p50='报告输出相对公开P50倍数',ct_vs_p90='报告输出相对公开P90倍数',
                   ref_output_p50='同题输出P50',ref_output_p90='同题输出P90',direction='对照方向',experiment='实验变量',connection_attempts='连接尝试次数')
    metrics.update(recency='近期证据',as_of='截至UTC',recent_n='近期对局数',recent_hits='近期命中',
                   prior_n='前期对局数',prior_hits='前期命中',change_pp='两期变化百分点')
    metrics.update(capability_phase='能力阶段',weak_peers='低命中对照数',eligible_peers='可比对照数',
                   peer_mean='对照平均命中率',peer_gap='高于对照均值',screen_budget_limited='历史预算覆盖不足八成')
    metrics.update(panel='题集',stratum='证据层',baseline_model='对照型号',ref_hits='参考命中数',baseline_hits='对照命中数',ref_n='参考观测数',ref_rate='参考命中率',baseline_n='对照观测数',
                   baseline_rate='对照命中率',rate_gap='命中率差',difficulty_proxy='难度代理',visual_score='像素检查分',png='预览图')
    csvfile(out/'逐笔明细.csv',[{label:r.get(k) for k,label in metrics.items()} for r in rows])
    decisions=[r for r in rows if r['category']!='delivered' or r['flags']]
    csvfile(out/'responses.csv',rows,('id rid api mode status verdict native_finish finish refused detail_state '
        'detail_type detail_category detail_explanation pt ct archive raw_file bytes response_sha raw_complete truncated_at').split())
    csvfile(out/'diagnostics.csv',decisions,'id at endpoint model status error_code flags category cause action next_step retry_after_s rid body_request_ids route_group'.split())
    pairs=list(compare(rows))
    timecols='id at endpoint model stage task mode status verdict sec first headers first_data max_gap chars_per_s pt ct rt grade answer target public_answer rid url'.split()
    cols=timecols+[k for k in dict.fromkeys(k for r in rows for k in r) if k not in timecols and k not in ('visible_text','public_text')]
    csvfile(out/'attempts.csv',rows,cols)
    csvfile(out/'summary.csv',overview)
    csvfile(out/'by-task.csv',groups)
    csvfile(out/'pairs.csv',pairs,None if pairs else ['pair','contrast','both_complete'])
    csvfile(out/'issues.csv',[r for r in rows if r['flags'] or r.get('grade')=='review'],cols)
    csvfile(out/'conditions.csv',[r for r in rows if r.get('public_step_s') or r.get('panel')=='verify-art'],
            'id model case panel capability_phase weak_peers eligible_peers peer_mean peer_gap input_p90 output_p90 seconds_p90 answer_rule board_sha position_first independent_position study_scope gold_columns random_legal_pct ref_output_p50 ref_output_p90 ct_vs_p50 ct_vs_p90 direction reference_sha payload request_sha executor bank_sha module_version game_version api mode effort cap timeout_s repeat repeat_count public_step_s public_game_s matched_parameters unknown_parameters conflicts comparability control_policy public_model ref_attempts ref_exclusions ref_games ref_hits ref_n ref_input_tokens ref_output_min ref_output_max ref_duration_min ref_duration_max cap_covered time_covered joint_covered budget_coverage_pct budget_warning baseline_model baseline_games baseline_hits baseline_n verdict delivered format_ok scorable grade reason_frames rt ct flags rid url locator'.split())
    csvfile(out/'comparison.csv',rows,'id model task source_id panel stratum ref_hits ref_n ref_rate baseline_model baseline_hits baseline_n baseline_rate peer_count reference_rule rate_gap difficulty_proxy target public_model public_answer public_action public_first public_total public_finish game_version module_version role round public_exact answer same_answer difference grade error_pp verdict sec public_s time_ratio pt public_pt ct public_ct rt public_rt input_chars nmsg api mode cap effort notes reference_scope rid url locator payload reference_sha matched_case public_text visible_text'.split())
    source_rows=[dict(id=r['id'],model=r['model'],endpoint=r.get('endpoint'),url=r.get('url') or '本地自拟或参考目录',locator=r.get('locator') or r.get('source_id')) for r in rows]
    report=Template((ROOT/'assets'/'report.html').read_text())
    diagnosis=table(decisions,dict(id='编号',model='型号',status='HTTP',error_code='错误码',cause='证据说明',flags='核查项',action='策略',next_step='建议',rid='请求 ID',body_request_ids='错误体 ID',route_group='回报分组')) if decisions else '未发现交付或核对异常。'
    quality=dict(direction='方向',model='型号',panel='题集',answer_rule='判分',api='接口',mode='传输',cap='上限',timeout_s='超时秒',scoring_status='客观题判分',scorable='可评分',accuracy_pct='有效答案正确率 %',stratum='分层',n='记录',delivery_pct='完整交付 %',objective='客观题',objective_delivered='完整客观题',
                 objective_hits='命中',pending_review='待核',delivered_accuracy_pct='交付后命中 %',e2e_pct='端到端命中 %',
                 refusals='拒答',independent_positions='独立局面',mirror_checks='重复局面',
                 position_accuracy_pct='独立局面有效命中 %',core_n='核心观测',retention_pct='核心保留 %',unknown='回执未知')
    catalogue=''
    if (out/'catalogue.json').is_file():
        data=json.loads((out/'catalogue.json').read_text())
        catalogue='<details><summary>目录查询 '+html.escape(data['at'])+'</summary>'+html.escape(' · '.join(data['models']))+'</details>'
    assessment_table=table(assessment,dict(model='型号',quick_result='连通短题',speed_result='测速短题',
        public_cap='公开题上限',min_gap_pp='最低差距百分点',screen_planned='区分题计划',screen_missing='区分题缺额',screen_delivered='区分题交付',screen_rated='可评分',screen_hits='命中',
        **{'verify-four_rated':'留出棋局判分','verify-four_hits':'棋局命中','verify-art_rated':'首猜判分','verify-art_hits':'首猜命中'},
        recent_status='日期证据',recent_screen_n='有近期依据的区分题',finding='样本结论')) if assessment else '本批未执行默认分阶段审查，短题连通不能验证模型能力。'
    recent_table=table(dated,dict(id='题号',model='型号',ref_rate='冻结命中率',as_of='截至日 UTC',window_days='天数',
        recent_hits='近期命中',recent_n='近期对局',prior_hits='前期命中',prior_n='前期对局',change_pp='变化百分点',
        recent_output_p50='近期输出中位数',prior_output_p50='前期输出中位数',recency='可比性')) if dated else '本批没有附带对局日期的面板。'
    content=report.substitute(gallery=gallery,assessment=assessment_table,recency=recent_table,
        metering=table(usage,dict(model='型号',api='协议',mode='传输',effort='档位',n='记录',final_valid='终态且基本校验通过',provisional='未确认',over_cap='超上限',capped='有上限',empty_positive='空文有消耗',comparable='分项可比',reported='可比输出',components='正文加推理',delta='差额',pattern='候选倍率',hits='符合笔数')),
        experiments=table(controls_report,dict(model='型号',case='题号',experiment='变量',a_cap='上限 A',b_cap='上限 B',a_effort='档位 A',b_effort='档位 B',transition='交付变化',a_grade='判定 A',b_grade='判定 B')) if controls_report else '无预先冻结的配对实验。',
        clusters=table(repeated,dict(model='型号',answer='相同错误答案',observations='次数',efforts='档位',ids='本地编号')) if repeated else '未发现同输入重复错答。',catalogue=catalogue,quality=table(overview+strata+directions,quality),diagnosis=diagnosis,title=html.escape(title),count=len(rows),sources=table(source_rows,dict(id='编号',model='型号',endpoint='实际接口',url='公开网址',locator='原题位置')),summary=table(overview,dict(endpoint='请求地址',model='模型',cohort='组别',n='记录',cancelled='人工停止',http200='HTTP 200',complete='完整',delivery_pct='交付 %',empty200='200 无正文',truncated='触顶',missing_done='缺 DONE',missing_terminal='缺原生结束事件',duplicate_terminal='重复结束标记',complete_with_usage='完整且用量有效',http429='429',http502='502',http503='503',timeout='超时',disconnected='断连含 TLS')),
        speed=table(overview,dict(model='模型',cohort='组别',sec_n='完整计时数',sec_p50='总耗时 P50',sec_p95='P95',sec_max='最慢',first_n='首字样本',first_p50='首字 P50',first_p95='P95',max_gap_n='可测停顿数',max_gap_max='最长停顿',slow30='≥30s',slow60='≥60s',chars_per_s_p50='字符/秒 P50',error_s_n='失败计时数',error_s_p50='失败耗时 P50')),
        pairs=table(pairs,dict(pair='配对',contrast='对照',a_id='A',b_id='B',a_verdict='A 交付',b_verdict='B 交付',a_grade='A 判定',b_grade='B 判定',delta_s='B−A 秒')) if pairs else '该批没有完整配对。',
        details=table(rows,dict(id='案例',model='型号',task='题型',stratum='分层',ref_rate='公开有效命中率',ref_n='有效分母',ref_attempts='原始数',budget_coverage_pct='预算覆盖 %',comparability='可比性',baseline_model='本题对照',baseline_rate='对照命中率',mode='协议',status='HTTP',verdict='交付',sec='总秒',first='首字秒',usage_state='用量状态',usage_finality='计量终态',ct_vs_p50='输出/P50',ct_vs_p90='输出/P90',body_to_first='首包至正文秒',terminal_count='结束标记数',ct='输出',rt='推理',grade='判定',target='目标',public_answer='公开实答',answer='实答或摘要',flags='核查项',rid='请求 ID')))
    (out/'report.html').write_text(content)
    missing=[r for r in rows if r['verdict']!='complete']
    notes=Counter((x['cause'],x['next_step']) for x in decisions)
    advice='\n'.join(f'- {cause} × {n}。{step}' for (cause,step),n in notes.items())
    for item in usage:
        if item['pattern'] and item['pattern']!='1x':
            advice+=f"\n- 有 {item['hits']}/{item['comparable']} 笔符合正文加推理乘 {item['pattern']} 后向上取整，请核对计量定义及实际账单。"
        if item['provisional']:advice+=f"\n- {item['provisional']} 笔用量未确认最终值，需核对终帧。"
    if not scoring(rows)['scorable']:advice='- 本批无可评分答案，准确率与准确率差均留空。\n'+advice
    def clean(v):
        return str(v or '—').replace('\\','').replace('\n',' ').replace('\r',' ').replace('`','').replace('<','').replace('>','')[:180]
    def example(x):
        parts=['id','at','model','status','error_code','verdict','rid','body_request_ids','route_group']
        return '- '+' · '.join('`'+clean(x.get(k))+'`'for k in parts)

    (out/'feedback.md').write_text(Template((ROOT/'assets/feedback.md').read_text()).substitute(
        title=title,advice=advice or '没有需核查的异常。',counts='，'.join(f"{k} × {v}"for k,v in Counter(x['verdict']for x in rows).items()),
        examples='\n'.join(example(x) for x in missing[:12])or'无未交付案例。'))
    return overview
