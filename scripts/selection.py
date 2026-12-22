"""Selection uses gold labels and independent observations, never scores the candidate against itself."""
from collections import Counter, defaultdict
import json
from math import ceil
from prepare import model_match
import four
from transport import sha
from connect import valid_model

WEIGHTS={'contrast':35,'stable':40,'variable':15,'challenge':10}


def evidence(path):
    observations=defaultdict(list)
    if not path:return observations
    seen=set()
    for line in path.read_text(encoding='utf-8').splitlines():
        if not line.strip():continue
        try:
            v=json.loads(line)
            if set(v)!={'payload','model','source','answer'} or not all(isinstance(x,str) and x.strip() for x in v.values()):
                raise ValueError()
            key=(v['payload'],v['source'].strip())
            if key in seen or len(v['payload'])!=64 or not valid_model(v['model']):raise ValueError()
            seen.add(key)
            observations[v['payload']].append(v)
        except (ValueError,TypeError,AttributeError):
            raise ValueError('对照记录无效或重复，需提供题面哈希、型号、独立来源和实答。') from None
    return observations


def describe(v,records,baseline):
    task=v.get('task')
    if task==four.TASK and 'observed' in v:
        gold=int(v['target'])
        ref=v['observed']
        contrast=not baseline or model_match(baseline,v['peer'])
        other=v['control'] if contrast else []
        if baseline and model_match(baseline,v['public_model']):raise ValueError('对照型号不能与公开原模型相同')
        if records.get(v['payload']):raise ValueError('冻结棋局不混入外部观测，请单独建立对照组。')
        hits=sum(move==gold for _,move in ref)
        other_hits=sum(move==gold for _,move in other)
        acc=hits/len(ref)
        weak=other_hits/len(other) if other else None
        label=four.tier(v)
        if label=='contrast' and not contrast:label='stable'
        return dict(stratum=label,panel=v['panel'],ref_n=len(ref),ref_hits=hits,ref_rate=round(acc,4),
                    baseline_model=v['peer'] if contrast else None,baseline_n=len(other),
                    baseline_hits=other_hits if other else None,baseline_rate=round(weak,4) if other else None,
                    rate_gap=round(acc-weak,4) if weak is not None else None,difficulty_proxy=round(1-acc,4),
                    peer_count=v['peer_count'],reference_rule='唯一可胜或唯一可和列，按题筛选对照')
    if task!='Word Art' or not v.get('target') or not v.get('public_answer'):
        return dict(stratum='review')
    target=v['target'].strip().upper()
    correct=v['public_answer'].strip().upper()==target
    ref=[correct]
    other=[]
    if baseline and model_match(baseline,v['public_model']):
        raise ValueError('对照型号不能与公开原模型相同')
    for r in records.get(v['payload'],[]):
        if r['source'] in (v.get('url'),v.get('locator'),v.get('source_id'),v.get('id')):
            raise ValueError('不得把公开原答重复登记为独立证据')
        hit=r['answer'].strip().upper()==target
        if model_match(r['model'],v['public_model']):ref.append(hit)
        elif baseline and model_match(baseline,r['model']):other.append(hit)
    acc=sum(ref)/len(ref)
    weak=sum(other)/len(other) if other else None
    label='single' if len(ref)==1 else 'limited'
    if not correct:label='challenge'
    elif len(ref)>=3:
        if acc>=.8:
            label='contrast' if len(other)>=3 and weak<=.4 else 'stable'
        elif acc>=.2:label='variable'
        else:label='challenge'
    return dict(stratum=label,ref_n=len(ref),ref_hits=sum(ref),ref_rate=round(acc,4),
                baseline_model=baseline,baseline_n=len(other),baseline_rate=weak,
                rate_gap=round(acc-weak,4) if weak is not None else None,
                difficulty_proxy=round(1-acc,4) if len(ref)>=3 else None)


def quotas(n,challenge):
    weights={k:w for k,w in WEIGHTS.items() if challenge or k!='challenge'}
    total=sum(weights.values())
    count={k:n*w//total for k,w in weights.items()}
    for k in sorted(weights,key=lambda k:-(n*weights[k]%total))[:n-sum(count.values())]:count[k]+=1
    return count


def choose(lib,anchor,n,challenge,description,contrast_only=False):
    if not 1<=n<=50:raise ValueError('公开题数限 1–50')
    quota={"contrast":n} if contrast_only else quotas(n,challenge)
    candidates=[k for k,v in lib.items() if k in description and v['stage']=='public' and model_match(anchor,v.get('public_model',''))
                and description[k]['stratum']!='review' and (not contrast_only or description[k]['stratum']=='contrast')]
    chosen=[]
    seen=set()
    episodes=Counter()
    groups=Counter()
    def take(label,count):
        for _ in range(count):
            pool=[k for k in candidates if lib[k]['payload'] not in seen and description[k]['stratum']==label]
            if not pool:break
            def priority(k):
                v=lib[k]
                d=description[k]
                return (d['ref_n']<3,v.get('panel')=='reserve',episodes[v.get('source_id')],groups[(v['task'],v.get('role'),v.get('round',1)>1)],
                        -min(d['ref_n'],d['baseline_n']),-(d.get('rate_gap') or 0),-d['ref_n'],sha(k))
            key=min(pool,key=priority)
            v=lib[key]
            chosen.append(key)
            seen.add(v['payload'])
            episodes[v.get('source_id')]+=1
            groups[(v['task'],v.get('role'),v.get('round',1)>1)]+=1
    if not contrast_only and n==1 and any(description[k]['stratum']=='contrast' for k in candidates):
        quota.update(stable=0,contrast=1)
    for label,count in quota.items():take(label,count)
    for label in ('contrast','stable','variable','single','limited'):
        take(label,n-len(chosen))
    return chosen,dict(anchor=anchor,requested=n,targets=quota,actual=dict(Counter(
        description[k]['stratum'] for k in chosen)),shortfall=n-len(chosen))


def inventory(lib,records,baseline,anchor,n,challenge,contrast_only=False):
    groups=defaultdict(dict)
    for key,v in lib.items():
        if v.get('stage')!='public' or not v.get('public_model'):continue
        if anchor and not model_match(anchor,v['public_model']):continue
        groups[v['public_model']][key]=v
    reasons={'contrast':'可区分对照','stable':'稳定命中','variable':'波动观察','challenge':'挑战，排除核心',
             'single':'仅一次命中','limited':'重复证据不足','review':'无唯一金标，需另评'}
    for model,items in sorted(groups.items()):
        stats={k:describe(v,records,baseline) for k,v in items.items()}
        chosen,_=choose(items,model,n,challenge,stats,contrast_only)
        for k,v in items.items():
            d=stats[k]
            yield dict(id=k,public_model=model,task=v['task'],role=v.get('role'),round=v.get('round'),
                       target=v.get('target'),public_answer=v.get('public_answer'),**d,reason=reasons[d['stratum']],
                       selected=k in chosen,order=chosen.index(k)+1 if k in chosen else None,
                       source_id=v.get('source_id'),reference_sha=v['reference_sha'],payload=v['payload'],url=v.get('url'),locator=v.get('locator'))


def paired(lib,models,n,baseline,contrast_only):
    if not 1<=n<=50 or len(models)<2:raise ValueError('同题复核需要多个型号和 1–50 道题。')
    if baseline and not valid_model(baseline):raise ValueError('无效的固定对照型号。')
    available=[]
    for k,v in lib.items():
        if v['task']!=four.TASK:continue
        rows=four.matrix()[v['reference_sha']]
        gold=int(v['target'])
        good={name:d['valid'] for name,d in rows.items() if len(d['valid'])>=3}
        rates={name:sum(r[1]==gold for r in obs)/len(obs) for name,obs in good.items()}
        names=[[name for name in good if model_match(m,name)] for m in models]
        if not all(len(group)==1 and rates[group[0]]>=.8 for group in names):continue
        owners=[group[0] for group in names]
        if len(set(owners))!=len(models):raise ValueError('多个型号指向同一公开参考。')
        candidates=[name for name in good if name not in owners and (not baseline or model_match(baseline,name))]
        if baseline and len(candidates)!=1:continue
        peer=min(candidates,key=lambda name:(rates[name],-len(good[name]),name),default=None)
        contrast=peer is not None and rates[peer]<=.4
        if contrast_only and not contrast:continue
        available.append((not contrast,-min(len(good[name]) for name in owners),k,peer))
    if not available:raise ValueError('没有符合条件的同题交集，未放宽筛选或换题。')
    picks=sorted(available)[:n]
    return {k:(peer,'stable' if stable else 'contrast') for stable,_,k,peer in picks},dict(
        paired=models,requested=n,available=len(available),shortfall=n-len(picks),
        actual=dict(Counter('stable' if r[0] else 'contrast' for r in picks)),
        control='fixed' if baseline else 'selected_by_outcome',validation='not_independent')


def conditions(v,model,limit,timeout,peer,control,groups=None,answers=None):
    rows=groups if groups is not None else four.matrix()[v['reference_sha']]
    names=[name for name in rows if model and model_match(model,name)]
    common=dict(public_step_s=3600,public_game_s=108000,control_policy=control,
                unknown_parameters='max_tokens, reasoning budget, temperature, transport, client timeout',
                comparability='仅同题单步诊断，按有效答案筛选，非独立验证或整局胜率',
                matched_parameters='题面哈希、棋盘、执子方',timeout_s=timeout)
    if len(names)!=1 or not rows[names[0]]['valid']:
        return common|dict(reference_scope='跨型号题面，无同型号有效公开回答',budget_warning='不能估计同型号覆盖率',
                           public_model=None,public_answer=None,public_s=None,public_ct=None,public_pt=None,
                           public_rt=None,public_total=None,public_first=None,public_finish=None,public_action=None,
                           ref_hits=None,ref_n=0,ref_rate=None,rate_gap=None,stratum='review',difficulty_proxy=None)
    name=names[0]
    group=rows[name]
    data=group['valid']
    gold=answers or [int(v['target'])]
    hits=sum(row[1] in gold for row in data)
    count=len(data)
    rate=hits/count
    eid,move,ct,secs,pt=next((r for r in data if r[0]==int(v['source_id'])),data[0])
    tokens=[r[2] for r in data]
    times=[r[3] for r in data]
    cap_n=sum(x<=limit for x in tokens)
    time_n=sum(x<=timeout for x in times) if timeout else None
    joint=sum(x<=limit and t<=timeout for x,t in zip(tokens,times)) if timeout else None
    other=[r for key,r in rows.items() if peer and key!=name and model_match(peer,key)]
    base=other[0]['valid'] if len(other)==1 else []
    bh=sum(r[1] in gold for r in base)
    weak=bh/len(base) if base else None
    tier='limited' if count<3 else 'challenge' if rate<.2 else 'variable' if rate<.8 else (
        'contrast' if len(base)>=3 and weak<=.4 else 'stable')
    if eid!=int(v['source_id']):
        common.update(public_rt=None,public_first=None,public_total=None,public_action=None)
    return common|dict(public_model=name,ref_hits=hits,ref_n=count,ref_rate=round(rate,4),stratum=tier,
        public_answer=str(move),public_ct=ct,public_pt=pt,public_s=secs,public_finish='stop',
        source_id=str(eid),url=four.URL+'?select='+str(eid)+'.json',difficulty_proxy=round(1-rate,4),
        reference_scope='同型号按题筛选的有效落子',reference_rule='唯一胜或和列，非整局胜率',
        ref_attempts=count+sum(n if isinstance(n,int) else len(n) for n in group['excluded'].values()),ref_games=','.join(str(r[0]) for r in data),
        ref_exclusions=json.dumps(group['excluded'],sort_keys=True),ref_input_tokens=','.join(map(str,sorted(set(r[4] for r in data)))),
        ref_output_p50=sorted(tokens)[ceil(.5*count)-1],ref_output_p90=sorted(tokens)[ceil(.9*count)-1],
        ref_output_min=min(tokens),ref_output_max=max(tokens),ref_duration_min=min(times),ref_duration_max=max(times),
        cap_covered=cap_n,time_covered=time_n,joint_covered=joint,budget_coverage_pct=round(100*joint/count,2) if timeout else None,
        budget_warning='原运行超时未知，联合覆盖不可计算' if not timeout else '当前预算低于部分公开有效回答的观测用量或耗时' if joint<count else '',
        baseline_model=peer if base else None,baseline_n=len(base),baseline_hits=bh if base else None,
        baseline_games=','.join(str(r[0]) for r in base),
        baseline_rate=round(weak,4) if base else None,rate_gap=round(rate-weak,4) if base else None)



def observation_counts(lib):
    for v in lib.values():
        if v.get('task')!=four.TASK:continue
        for model,d in four.matrix()[v['reference_sha']].items():
            valid=d['valid']
            count=len(valid)
            yield dict(case=v['id'],reference_sha=v['reference_sha'],model=model,locator=v['locator'],
                       raw=count+sum(map(len,d['excluded'].values())),excluded=json.dumps(d['excluded']),
                       valid=count,hits=sum(str(row[1])==v['target'] for row in valid),
                       games=','.join(str(row[0]) for row in valid))
