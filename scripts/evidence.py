"""Local diagnostics. Report arithmetic patterns without inferring prices or model identity."""
from collections import defaultdict
from math import ceil
from prepare import model_match
import four

# Named hypotheses keep matching deterministic. Multiple formulas may fit small samples.
RATES=((1,1),(5,4),(3,2),(2,1),(3,1))
SCOPE=('endpoint','model','api','mode','executor','bank_sha','effort','timeout_s','include_usage')


def integer(value):
    return type(value) is int and value>=0


def usage_fields(row):
    """Keep observed counters even when an incomplete response makes them provisional."""
    keys=('pt','ct','total','rt','text_tokens','output_tokens','cached','cache_write')
    supplied=[row[k] for k in keys if row.get(k) is not None]
    if not row.get('usage_frames') and not supplied:return 'missing'
    if row.get('usage_malformed') or not supplied or not all(map(integer,supplied)):return 'invalid'
    if row.get('pt') is None or row.get('ct') is None:return 'partial'
    return 'complete'


def usage_evidence(r):
    fields=usage_fields(r)
    stream=r.get('mode')=='SSE' or not r.get('mode') and r.get('done') is not None
    terminal=(r.get('done') is True and r.get('terminal_count')==1) if stream else True
    interrupted=any(r.get(k) for k in ('error','failure','protocol_error','invalid')) or (
        r.get('status',200)!=200 or r.get('verdict') not in
        (None,'complete','empty','length_empty','length_partial','abnormal_finish'))
    finality='absent' if fields=='missing' else 'provisional' if interrupted or not terminal else 'final'
    state=fields
    consistency='unknown'
    if fields=='complete':
        ct=r['ct']
        invalid=(r.get('total') is not None and r['total']!=r['pt']+ct or
                 r.get('visible') and ct==0 or (r.get('rt') or 0)>ct)
        consistency='inconsistent' if invalid else 'balanced' if r.get('total') is not None else 'unverified'
        if invalid:state='inconsistent'
        elif finality!='final':state='provisional'
    return dict(usage_fields=fields,usage_finality=finality,usage_consistency=consistency,
                usage_state=state,usage=state=='complete')


def annotate(r):
    notes=[]
    for field in ('ct_vs_p50','ct_vs_p90','parts_sum','parts_delta','parts_ratio','over_cap','reported_tokens_per_s'):
        r.pop(field,None)
    if any(r.get(k) is not None for k in ('usage_frames','pt','ct','total','rt','text_tokens','usage_state')):
        r.update(usage_evidence(r))
    if r.get('usage_finality')=='provisional':
        notes.append('响应未可靠结束，用量仅供排查')
    if r.get('usage_state')!='complete':return notes
    ct=r['ct']
    if integer(r.get('cap')) and r['cap']>0:
        r['over_cap']=ct>r['cap']
        if r['over_cap']:notes.append('报告输出超过请求上限，核对计量口径')
    if all(integer(r.get(k)) for k in ('rt','text_tokens')):
        parts=r['rt']+r['text_tokens']
        r.update(parts_sum=parts,parts_delta=ct-parts)
        if parts:
            r['parts_ratio']=round(ct/parts,5)
        if parts!=ct:notes.append('报告输出与正文加推理有差异，核对其他分项及倍率')
    if (r.get('verdict')!='complete' or not r.get('model') or not r.get('public_model')
            or not model_match(r['model'],r['public_model'])):return notes
    if r.get('task')==four.TASK and not r.get('ref_output_p50'):
        # Prior executors stored a question digest but no quantiles.
        groups=four.matrix().get(r.get('reference_sha'),{})
        group=groups.get(r['public_model'])
        if group and r.get('ref_n')==len(group['valid']) and r['ref_n']:
            values=sorted(v[2] for v in group['valid'])
            r.update(ref_output_p50=values[ceil(len(values)*.5)-1],
                     ref_output_p90=values[ceil(len(values)*.9)-1],quantile_source='local_snapshot')
    if r.get('ref_n',0) and r['ref_n']>=3:
        for suffix in ('p50','p90'):
            q=r.get('ref_output_'+suffix)
            if integer(q) and q:r['ct_vs_'+suffix]=round(ct/q,3)
        if r.get('ct_vs_p90',0)>1:notes.append('报告输出超过同题公开 P90')
        if r.get('ct_vs_p50') and r.get('effort','default')!='default':
            notes.append('指定推理档位，公开参数需另核')
    return notes


def grouped(rows,keys):
    groups=defaultdict(list)
    for r in rows:groups[tuple(r.get(k) for k in keys)].append(r)
    for key,values in groups.items():yield dict(zip(keys,key)),values


def metering(rows):
    for scope,group in grouped(rows,SCOPE):
        valid=[r for r in group if r.get('usage_state')=='complete']
        parts=[r for r in valid if r.get('parts_sum',0)>0]
        capped=[r for r in valid if 'over_cap' in r]
        counts={}
        for numerator,denominator in RATES:
            hits=sum((r['parts_sum']*numerator+denominator-1)//denominator==r['ct'] for r in parts)
            if hits:counts[f'{numerator/denominator:g}x']=hits
        best=max(counts.values(),default=0)
        leaders=[name for name,hits in counts.items() if hits==best]
        pattern=' / '.join(leaders) if best>=3 and best>=.8*len(parts) else ''
        yield scope|dict(n=len(group),final_valid=len(valid),provisional=sum(r.get('usage_finality')=='provisional' for r in group),
            capped=len(capped),over_cap=sum(r['over_cap'] for r in capped),
            empty_positive=sum(r.get('visible') is False and r['ct']>0 for r in valid),
            comparable=len(parts),reported=sum(r['ct'] for r in parts) if parts else None,
            components=sum(r['parts_sum'] for r in parts) if parts else None,
            delta=sum(r['parts_delta'] for r in parts) if parts else None,
            ceil_matches=' | '.join(f'{k}={v}' for k,v in counts.items()),
            pattern=pattern,hits=best if pattern else None)


def experiments(rows):
    # Only the explicitly frozen experiment can relax one matching dimension.
    active=[r for r in rows if r.get('experiment') in ('cap','effort') and r.get('control_sha') and r.get('batch')]
    for scope,group in grouped(active,('batch','endpoint','model','api','mode','payload','case','repeat','experiment','control_sha')):
        axis=scope['experiment']
        for a,b in zip(group,group[1:]):
            if a[axis]==b[axis]:continue
            result=scope.copy()
            for side,row in [('a',a),('b',b)]:
                for k in ('id','cap','effort','verdict','grade','answer','ct','usage_finality','sec','first','rid'):
                    result[side+'_'+k]=row.get(k)
            result['transition']=a['verdict']+' → '+b['verdict']
            yield result


def repeated_errors(rows):
    candidates=[r for r in rows if r.get('verdict')=='complete' and r.get('grade')=='wrong'
                and r.get('payload') and r.get('target') and r.get('answer')]
    keys=tuple(k for k in SCOPE if k!='effort')+('payload','target','answer','cap')
    for scope,group in grouped(candidates,keys):
        if len(group)<2:continue
        yield scope|dict(observations=len(group),independent_inputs=1,
                         efforts=','.join(sorted({str(r.get('effort')) for r in group})),
                         ids=','.join(str(r['id']) for r in group))


def progression(rows,profiles):
    """Keep reachability, repeated public contrast, and holdout evidence distinct."""
    for model,profile in profiles.items():
        records=[r for r in rows if r.get('model')==model]
        item=dict(model=model)
        for stage in ('quick','speed','screen','holdout','verify-four','verify-art','svg'):
            if stage.startswith('verify-'):
                group=[r for r in records if r.get('panel')==stage]
            elif stage in ('screen','holdout'):
                group=[r for r in records if r.get('capability_phase')==stage]
            else:
                group=[r for r in records if stage in r.get('covered_stages',[r.get('stage')])]
            full=[r for r in group if r.get('verdict')=='complete']
            rated=[r for r in full if r.get('grade') in ('correct','wrong')]
            item.update({stage+'_attempted':len(group),stage+'_delivered':len(full),
                         stage+'_rated':len(rated),stage+'_hits':sum(r['grade']=='correct' for r in rated)})
        dated=[r for r in records if r.get('capability_phase')=='screen' and r.get('recent_n',0)>=3]
        item['recent_screen_n']=len(dated)
        item['recent_below_80']=sum(r['recent_rate']<.8 for r in dated)
        item['recent_status']='有近期同题依据' if dated else '近期同题不足，不能判断当前公开表现' if profile.get('timeline_sha') else '缺少对局日期，仅历史快照'
        item['public_cap']=profile.get('public_cap')
        item['min_gap_pp']=profile.get('min_gap_pp')
        item['screen_planned']=profile['screen']
        item['holdout_planned']=profile['holdout']
        item['screen_missing']=profile['screen_target']-profile['screen']
        item['holdout_missing']=profile['holdout_target']-profile['holdout']
        item['budget_limited']=sum(bool(r.get('screen_budget_limited')) for r in records)
        for phase in ('screen','verify-four','verify-art'):
            total=item[phase+'_rated']
            item[phase+'_pct']=round(100*item[phase+'_hits']/total,2) if total else None
        for phase in ('quick','speed'):
            if not item[phase+'_attempted']:status='未执行'
            elif not item[phase+'_delivered']:status='无完整交付'
            elif item[phase+'_hits']<item[phase+'_attempted']:status='交付或答案有异常'
            else:status='已测短题命中'
            item[phase+'_result']=status
        if not profile['screen']:
            result='无同型号合格区分题，能力未验证'
        elif not item['screen_rated']:
            result='区分题未获得可评分答案，能力未验证'
        elif item['screen_hits']<item['screen_rated']:
            result='同题出现错答，核对判分、预算与独立验证'
        elif item['screen_rated']<profile['screen_target']:
            result='可评分区分题不足，仅报告已测样本'
        else:result='已测区分题均命中，仅适用于这些样本'
        if not profile['holdout_target']:result+='。本计划未含独立验证'
        elif not item['holdout_rated']:result+='。缺独立验证'
        elif item['holdout_hits']<item['holdout_rated']:result+='。留出题有错答'
        elif item['holdout_rated']<profile['holdout_target']:result+='。留出验证不完整'
        if item['budget_limited']:result+='。部分区分题预算覆盖偏低'
        if item['recent_below_80']:result+='。近期公开命中低于筛选门槛，需核对基线变化'
        item['finding']=result
        yield item
