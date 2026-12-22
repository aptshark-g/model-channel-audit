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


def metadata(h,model,peer,cap,timeout,policy):
    d=load()[h]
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
    if d['panel']!=PANELS[0]:
        v.update(stratum='holdout',reference_scope='独立留出，保留原答错误',control_policy='none',
                 comparability='按冻结顺序验证，不与区分题合并。首猜不同图案不可横向排名。')
    return key,v


def plan(a):
    models=getattr(a,'paired_models',None) or [a.model]
    if not 1<=a.sample<=50:raise ValueError('样本数限 1–50。')
    fit=(a.cap or 8192,a.timeout) if a.fit_budget else None
    picks=pick(a.panel,models,a.baseline,a.single_gold,fit)
    if not picks:raise ValueError('指定型号、预算或对照条件无交集。未切换其他题库。')
    lib={}
    desc={}
    for h,peer in picks[:a.sample]:
        k,v=metadata(h,a.model,peer,a.cap or 8192,a.timeout,'fixed' if a.baseline else 'selected_by_outcome')
        lib[k]=v|dict(_messages=one(load()[h]['question']))
        desc[k]=v
    return lib,list(lib),desc,dict(panel=a.panel,models=models,requested=a.sample,available=len(picks),
          selected=len(lib),shortfall=max(0,a.sample-len(lib)),single_gold=a.single_gold,
          fit_budget=a.fit_budget,baseline=a.baseline,holdout=a.panel!=PANELS[0])
