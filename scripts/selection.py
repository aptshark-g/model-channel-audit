"""Selection uses gold labels and independent observations, never scores the candidate against itself."""
from collections import Counter, defaultdict
import json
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
