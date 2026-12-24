"""Explicit Kaggle panels. Holdouts are never selected or ranked by answers."""
from collections import Counter
from functools import lru_cache
from pathlib import Path
import json
import math
import four
import selection
from prepare import model_match,one,packed,sha

PANELS=('contrast-four','verify-four','verify-art')
ART='https://www.kaggle.com/datasets/kaggle/word-art-gameplay/versions/11'
PATH=Path(__file__).resolve().parents[1]/'assets'/'kaggle-panels.json'
DIGEST='94fbb0bd043ff3bef40a4f524e3a452cd3613f5cdcf82b03f0b2020b9ffce98c'


@lru_cache(maxsize=1)
def load():
    data=PATH.read_bytes()
    four.check(sha(data)==DIGEST)
    records=json.loads(data)
    four.check(Counter(d['panel'] for d in records.values())==dict(zip(PANELS,[90,9,79])))
    positions=set()
    training=set()
    hidden=set()
    for h,d in records.items():
        four.check(h==sha(d['question'].encode()))
        if 'scores' in d:
            board=four.position(d['opening'])
            mirror='\n'.join(x[::-1] for x in board.splitlines())
            four.check(sha(min(board,mirror).encode())==d['board_sha'] and '\n'+board+'\n' in d['question'])
            values=[(s>0)-(s<0) if s!=-1000 else -2 for s in d['scores']]
            four.check(len(values)==7 and max(values)>=0 and d['answers']==[j for j,v in enumerate(values) if v==max(values)])
            if d['panel']==PANELS[0]:positions.add(d['board_sha'])
        for group in d['groups'].values():
            dest=training if d['panel']==PANELS[0] else hidden
            dest.update(r[0] for r in group['valid'])
    four.check(not training&hidden and not positions&{v['board_sha'] for v in records.values() if v['panel']==PANELS[1]})
    return records


def model_name(d,model):
    matches=[m for m in d['groups'] if model_match(model,m)]
    return matches[0] if len(matches)==1 else None


def rates(d):
    return {m:sum(r[1] in d['answers'] for r in g['valid'])/len(g['valid']) for m,g in d['groups'].items()}


STUDIES=('standard-four','study-four','holdout-four')
ALL=PANELS+STUDIES


@lru_cache(maxsize=1)
def paired_data():
    data=PATH.with_name('kaggle-paired.json').read_bytes()
    four.check(sha(data)=='2c9c423f16423d1dbbcef433c6e8426b921fda4f5ebc709404ce6d42a246bf8a')
    records=json.loads(data)
    games=[set(),set()]
    boards=[set(),set()]
    for h,d in records.items():
        board=four.position(d['opening'])
        mirror='\n'.join(line[::-1] for line in board.splitlines())
        four.check(h==sha(d['question'].encode()) and d['board_sha']==sha(min(board,mirror).encode())
                   and '\n'+board+'\n' in d['question'])
        values=[(s>0)-(s<0) if s!=-1000 else -2 for s in d['scores']]
        four.check(len(values)==7 and d['answers']==[i for i,v in enumerate(values) if v==max(values)])
        side=int(d['panel']=='holdout-four')
        boards[side].add(d['board_sha'])
        for group in (d['groups'] if side else d['isolated']).values():
            games[side].update(r[0] for r in group['valid'])
    four.check(not games[0]&games[1] and not boards[0]&boards[1])
    return records


def study_plan(a,models):
    hold=a.panel=='holdout-four'
    requested=a.ids.split(',') if a.ids else []
    if requested and (hold or len(requested)!=len(set(requested))):
        raise ValueError('不允许指定留出题或重复题号。')
    pool=[]
    for h,d in paired_data().items():
        if (d['panel']=='holdout-four')!=hold:continue
        if a.panel=='study-four':d=d|dict(groups=d['isolated'],panel=a.panel)
        owners=[model_name(d,m) for m in models]
        if None in owners:continue
        if len(set(owners))!=len(models):raise ValueError('重复公开型号。')
        peer=None
        gap=0
        if not hold:
            if a.fit_budget and any(r[2]>(a.cap or 8192) or r[3]>a.timeout for m in owners for r in d['groups'][m]['valid']):continue
            stats=rates(d)
            if min(stats[m] for m in owners)<1:continue
            peers=[m for m in stats if m not in owners and (not a.baseline or model_match(a.baseline,m))]
            if a.baseline and len(peers)!=1:continue
            if not peers:continue
            peer=min(peers,key=lambda m:(stats[m],-len(d['groups'][m]['valid']),m))
            if a.contrast_only and stats[peer]>.4:continue
            gap=1-stats[peer]
        pool.append((-gap,h,peer,d))
    if not pool:raise ValueError('符合全部条件的同题交集为 0，未改阈值或换题。')
    candidates={'K'+h[:16]:(h,peer,d) for _,h,peer,d in sorted(pool)}
    count=len({d['board_sha'] for h,peer,d in candidates.values()})
    limit=len(requested) or a.sample
    allow=getattr(a,'mirror_pairs',False)
    chosen={}
    desc={}
    seen={}
    for key in requested or candidates:
        if key not in candidates:raise ValueError('自选题缺少同型号公开证据，或未满足预算和对照条件。')
        h,peer,d=candidates[key]
        board=d['board_sha']
        if board in seen and not allow:
            if requested:raise ValueError('题目含镜像或同一局面，需显式 --mirror-pairs。')
            continue
        k,v=metadata(h,a.model,peer,a.cap or 8192,a.timeout,'fixed' if a.baseline else 'selected_by_outcome',d)
        v.update(position_first=seen.setdefault(board,k),independent_position=seen[board]==k,
                 study_scope='独立于 study-four，可能复用历史对局' if hold else '探索样本，不计为独立验证')
        if not hold and v['baseline_rate']>.4:v['stratum']='stable'
        chosen[k]=v|dict(_messages=one(d['question']))
        desc[k]=v
        if len(chosen)==limit:break
    return chosen,list(chosen),desc,dict(panel=a.panel,models=models,requested=limit,available=len(pool),
        independent_available=count,selected=len(chosen),independent_selected=len(seen),mirror_pairs=allow,
        shortfall=limit-len(chosen),holdout=hold,fit_budget=a.fit_budget,baseline=a.baseline)


def pick(panel,models,baseline=None,unique=False,fit=None):
    explore=panel==PANELS[0]
    if not explore and (baseline or fit):raise ValueError('留出题不按对照表现或预算二次筛选。')
    chosen={}
    for h,d in load().items():
        if d['panel']!=panel or unique and len(d['answers'])!=1:continue
        owners=[model_name(d,m) for m in models]
        if None in owners:continue
        if len(set(owners))!=len(owners):raise ValueError('多个名称对应同一型号。')
        peer=None
        priority=(h,)
        if explore:
            stats=rates(d)
            floor=min(stats[m] for m in owners)
            if floor<.8:continue
            if fit and any(r[2]>fit[0] or r[3]>fit[1] for m in owners for r in d['groups'][m]['valid']):continue
            others=[m for m in stats if m not in owners and stats[m]<=.4 and
                    (not baseline or model_match(baseline,m))]
            if not others:continue
            peer=min(others,key=lambda m:(stats[m],-len(d['groups'][m]['valid']),m))
            priority=(len(d['answers'])>1,-(floor-stats[peer]),len(d['answers'])/sum(s!=-1000 for s in d['scores']),
                      -min(len(d['groups'][m]['valid']) for m in owners+[peer]),h)
        board=d.get('board_sha',h)
        if board not in chosen or priority<chosen[board][0]:chosen[board]=(priority,h,peer)
    return [(h,peer) for _,h,peer in sorted(chosen.values())]


def metadata(h,model,peer,cap,timeout,policy,d=None):
    if d is None:d=load()[h]
    name=model_name(d,model)
    rows=d['groups'][name]['valid']
    eid,move,ct,secs,pt=rows[0]
    key='K'+h[:16]
    v=dict(stage='public',task=d['task'],panel=d['panel'],mode='SSE',reference_sha=h,
           module_version=d['module_version'],game_version=d['game_version'],source_id=str(eid),
           public_model=name,public_answer=str(move),public_ct=ct,public_s=secs,public_pt=pt,locator=d['locator'],
           target='|'.join(map(str,d['answers'])),payload=sha(packed(one(d['question']))))
    if d['task']==four.TASK:
        v.update(selection.conditions(v,model,cap,timeout,peer,policy,groups=d['groups'],answers=d['answers']))
        legal=sum(x!=-1000 for x in d['scores'])
        tokens=sorted(r[2] for r in rows)
        v.update(board_sha=d['board_sha'],gold_columns=d['answers'],random_legal_pct=round(100*len(d['answers'])/legal,2),
                 answer_rule='唯一最优列' if len(d['answers'])==1 else '并列最优，任一合格',
                 ref_output_p50=tokens[math.ceil(.5*len(tokens))-1],ref_output_p90=tokens[math.ceil(.9*len(tokens))-1],
                 reference_rule='先比较胜和负，不按步数排除并列落子')
    else:
        v.update(url=ART+'?select='+str(eid)+'.json',round=d['round'],ref_n=1,ref_hits=int(move in d['answers']),
                 ref_rate=float(move in d['answers']),ref_games=str(eid),art_sha=d['art_sha'])
    if d['panel'] not in (PANELS[0],'standard-four','study-four'):
        v.update(stratum='holdout',reference_scope='独立留出，保留原答错误',control_policy='none',
                 comparability='按冻结顺序验证，不与区分题合并。首猜不同图案不可横向排名。')
    return key,v


def budget_profile(d,models):
    # Per-model P90 estimates, taking the larger estimate for each dimension.
    samples=[d['groups'][model_name(d,m)]['valid'] for m in models]
    def p90(i):
        return max(sorted(r[i] for r in rows)[math.ceil(.9*len(rows))-1] for rows in samples)
    return dict(input_p90=p90(4),output_p90=p90(2),seconds_p90=p90(3))


def budget_rank(d,models,cap,timeout):
    profile=budget_profile(d,models)
    if profile['output_p90']>cap or profile['seconds_p90']>timeout:return None
    return (profile['input_p90']+profile['output_p90'],profile['seconds_p90'])


def directional(a,models,fit):
    # Freeze the same boards in the same order for both participants.
    buckets={'A_high':[],'B_high':[],'both_high':[]}
    for h,d in load().items():
        if d['panel']!=PANELS[0] or a.single_gold and len(d['answers'])!=1:continue
        names=[model_name(d,m) for m in models]
        if None in names:continue
        if names[0]==names[1]:raise ValueError('两个型号指向同一公开参考。')
        samples=[d['groups'][m]['valid'] for m in names]
        smallest=min(map(len,samples))
        if smallest<3:continue
        if fit and any(r[2]>fit[0] or r[3]>fit[1] for group in samples for r in group):continue
        stats=rates(d)
        left,right=[stats[n] for n in names]
        if left>=.8 and right<=.4:label='A_high'
        elif right>=.8 and left<=.4:label='B_high'
        elif min(left,right)>=.8:label='both_high'
        else:continue
        cost=budget_rank(d,models,a.cap or 8192,a.timeout) if a.low_cost else ()
        if cost is None:continue
        separation=min(left,right) if label=='both_high' else abs(left-right)
        buckets[label].append((cost,len(d['answers'])>1,-separation,-smallest,h))
    chosen=[]
    counts={}
    used=set()
    for i,(label,items) in enumerate(buckets.items()):
        quota=a.sample//3+int(i<a.sample%3)
        available=[]
        for *_,h in sorted(items):
            board=load()[h]['board_sha']
            if board in used:continue
            used.add(board)
            available.append(h)
        counts[label]=dict(requested=quota,available=len(available),selected=min(quota,len(available)))
        for h in available[:quota]:
            other=models[1] if a.model==models[0] else models[0]
            chosen.append((h,model_name(load()[h],other),label))
    return chosen,counts


def plan(a):
    models=getattr(a,'paired_models',None) or [a.model]
    if not 1<=a.sample<=50:raise ValueError('样本数限 1–50。')
    if a.panel in STUDIES:return study_plan(a,models)
    fit=(a.cap or 8192,a.timeout) if a.fit_budget else None
    directions={}
    low=getattr(a,'low_cost',False)
    if getattr(a,'directional',False):
        if len(models)!=2 or a.panel!=PANELS[0] or a.sample<3 or a.baseline or a.contrast_only:
            raise ValueError('双向对照需要两个型号、contrast-four、每型号总数至少 3。不能另选对照或仅区分题。')
        picks,directions=directional(a,models,fit)
        available=sum(c['available'] for c in directions.values())
    else:
        candidates=pick(a.panel,models,a.baseline,a.single_gold,fit)
        if getattr(a,'ids',None):
            requested=a.ids.split(',')
            indexed={'K'+h[:16]:(h,m) for h,m in candidates}
            if len(set(requested))!=len(requested) or not set(requested)<=indexed.keys():
                raise ValueError('自选题不满足筛选条件或存在重复。')
            candidates=[indexed[key] for key in requested]
            a.sample=len(requested)
        if low:
            if a.panel!=PANELS[0]:raise ValueError('留出验证禁止按成本重选。')
            ranked=[(budget_rank(load()[h],models,a.cap or 8192,a.timeout),i,h,peer)
                    for i,(h,peer) in enumerate(candidates)]
            candidates=[(h,peer) for _,_,h,peer in sorted(r for r in ranked if r[0] is not None)]
        available=len(candidates)
        picks=[(h,peer,None) for h,peer in candidates[:a.sample]]
    if not picks:raise ValueError('指定型号、预算或对照条件无交集。未切换其他题库。')
    lib={}
    desc={}
    for h,peer,label in picks:
        policy='fixed' if a.baseline or label else 'selected_by_outcome'
        k,v=metadata(h,a.model,peer,a.cap or 8192,a.timeout,policy)
        attach_dates(v,h,getattr(a,'windows',None))
        if label:v['direction']=label
        if low:v.update(budget_profile(load()[h],models))
        lib[k]=v|dict(_messages=one(load()[h]['question']))
        desc[k]=v
    return lib,list(lib),desc,dict(panel=a.panel,models=models,requested=a.sample,available=available,
          selected=len(lib),shortfall=a.sample-len(lib),single_gold=a.single_gold,
          directions=directions,low_cost=low,fit_budget=a.fit_budget,baseline=a.baseline,holdout=a.panel!=PANELS[0])


def capability_plan(model,limit,timeout,windows=None,*,public_cap=8192,holdouts=None,min_gap_pp=20):
    """Screen for replicated same-input gaps, then verify on untouched games."""
    if not 1<=limit<=50:raise ValueError('每型号公开题总数限 1–50。')
    if not 1<=public_cap<=131072:raise ValueError('公开题输出上限应为 1–131072。')
    if not 0<=min_gap_pp<=100:raise ValueError('对照平均差距应为 0–100 个百分点。')
    if holdouts is None:holdouts=2 if limit>=4 else 0
    if not 0<=holdouts<limit:raise ValueError('留出题数须小于公开题总数，单测留出题请用 --panel。')
    target=limit-holdouts
    candidates=[]
    weak_budget=0
    for h,peer in pick('contrast-four',[model]):
        d=load()[h]
        name=model_name(d,model)
        stats=rates(d)
        rows=d['groups'][name]['valid']
        controls={k:rate for k,rate in stats.items() if k!=name and len(d['groups'][k]['valid'])>=3}
        weak=sum(rate<=.4 for rate in controls.values())
        legal=sum(score!=-1000 for score in d['scores'])
        chance=len(d['answers'])/legal
        if len(rows)<3 or not weak or peer not in controls or chance>=.5:continue
        if len(controls)<3:continue
        mean=sum(controls.values())/len(controls)
        gap=stats[name]-mean
        if gap*100<min_gap_pp-1e-8:continue
        coverage=sum(row[2]<=public_cap and row[3]<=timeout for row in rows)/len(rows)
        if not coverage:
            weak_budget+=1
            continue
        # Use date coverage only. Never reward a candidate for winning recent games.
        recent=sum(windows.windows.get(str(r[0]))=='recent' for r in windows.records(h,name,rows)) if windows else 0
        priority=(coverage<.8,recent<3,len(d['answers'])>1,-gap,-weak,-len(rows),-coverage,h)
        evidence=dict(weak_peers=weak,eligible_peers=len(controls),peer_mean=round(mean,4),
                      peer_gap=round(gap,4),screen_budget_limited=coverage<.8)
        candidates.append((priority,h,peer,evidence))
    chosen=[(h,peer,info) for _,h,peer,info in sorted(candidates)[:target]]
    screen=len(chosen)
    validation_pools=[pick(panel,[model]) for panel in PANELS[1:]]
    # Fixed hash order within each holdout, alternated without consulting answers.
    for i in range(max(map(len,validation_pools))):
        for pool in validation_pools:
            if i<len(pool) and len(chosen)<screen+holdouts:
                chosen.append((*pool[i],{}))
    lib={}
    desc={}
    for h,peer,extra in chosen:
        k,v=metadata(h,model,peer,public_cap,timeout,'selected_by_outcome')
        if extra and v.get('ref_hits') and v['public_answer'] not in {str(n) for n in v['gold_columns']}:
            v['reference_scope']='以同题全部有效对局计算命中率，首条公开原答未命中'
        v.update(extra,capability_phase='screen' if peer else 'holdout')
        attach_dates(v,h,windows)
        lib[k]=v|dict(_messages=one(load()[h]['question']))
        desc[k]=v
    stats=dict(anchor=model,requested=limit,selected=len(lib),shortfall=limit-len(lib),
               screen_target=target,screen=screen,available=len(candidates),public_cap=public_cap,min_gap_pp=min_gap_pp,
               excluded_no_budget=weak_budget,holdout=len(lib)-screen,
               holdout_target=limit-target,panels=dict(Counter(v['panel'] for v in desc.values())))
    stats['recent_covered']=sum(v.get('recent_n',0)>=3 for v in desc.values())
    if windows:stats.update(windows.meta)
    return lib,list(lib),desc,stats


def attach_dates(v,h,windows):
    d=load()[h]
    rows=d['groups'][v['public_model']]['valid']
    if not windows:
        v.update(recency='缺少可核验对局日期，仅用历史快照',undated_n=len(rows))
        return
    records=windows.records(h,v['public_model'],rows)
    v['additional_records']=len(records)-len(rows)
    v.update(windows.observations(records,d['answers']))
    peer=v.get('baseline_model')
    if peer and peer in d['groups']:
        comparison=windows.observations(windows.records(h,peer,d['groups'][peer]['valid']),d['answers'])
        for key in ('recent_n','recent_rate','recent_hits','prior_n','prior_rate','prior_hits'):
            v['peer_'+key]=comparison[key]
