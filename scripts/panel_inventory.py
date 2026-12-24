"""Export the exact offline panels with public metadata only."""
from pathlib import Path
import argparse
from itertools import combinations
from panels import PANELS,load,metadata,pick,paired_data
from report import csvfile

MODELS=['claude-fable-5-1','claude-fable-5-2','claude-opus-5-5']
MODELS+=['gemini-4-'+n for n in ('argon','argon-vertex','carbon','carbon-eap','hydrogen','neon')]


def reverse_index(model):
    """One row per source observation, without emitting questions or validation answers."""
    from prepare import bundled,model_match
    from panels import ART
    import four
    for v in bundled().items.values():
        if v['task']==four.TASK:
            groups=four.matrix()[v['reference_sha']]
            for name,g in groups.items():
                if model and not model_match(model,name):continue
                for eid,answer,ct,seconds,pt in g['valid']:
                    yield dict(model=name,panel=v['panel'],case=v['id'],reference_sha=v['reference_sha'],
                               episode=eid,locator=v['locator'],url=four.URL+'?select='+str(eid)+'.json',
                               public_answer=answer,pt=pt,ct=ct,seconds=seconds)
        elif not model or model_match(model,v['public_model']):
            yield dict(model=v['public_model'],panel='base',case=v['id'],reference_sha=v.get('reference_sha'),
                       episode=v['source_id'],locator=v['locator'],url=v['url'],public_answer=v.get('public_answer'),
                       pt=v.get('public_pt'),ct=v.get('public_ct'),seconds=v.get('public_s'))
    for h,d in load().items():
        for name,g in d['groups'].items():
            if model and not model_match(model,name):continue
            for eid,answer,ct,seconds,pt in g['valid']:
                url=four.URL if d['task']==four.TASK else ART
                entry=dict(model=name,panel=d['panel'],case='K'+h[:16],reference_sha=h,
                           episode=eid,locator=d['locator'],url=url+'?select='+str(eid)+'.json')
                if d['panel']==PANELS[0]:entry.update(public_answer=answer,pt=pt,ct=ct,seconds=seconds)
                yield entry


def export(out,model=None):
    from report import ROOT
    from prepare import model_match
    if ROOT==out.resolve() or ROOT in out.resolve().parents:raise ValueError('请使用 Skill 外的新目录。')
    out.mkdir(parents=True,exist_ok=False)
    details=[]
    summary=[]
    pairs=[]
    data=load()
    for names in [[m]for m in MODELS]+[list(t)for t in combinations(MODELS,2)]+[MODELS[:3]]:
        ids=','.join(names)
        chosen=pick(PANELS[0],names)
        single=pick(PANELS[0],names,unique=True)
        fit=pick(PANELS[0],names,fit=(8192,210))
        counts={'目标型号':ids,'唯一区分题':len(single),'多解区分题':len(chosen)-len(single),
                '区分局面合计':len(chosen),'历史均在8192及210秒内的局面':len(fit)}
        if len(names)==1:
            counts['四子棋留出题']=len(pick(PANELS[1],names))
            counts['首猜留出题']=len(pick(PANELS[2],names))
            summary.append(counts)
        else:pairs.append(counts)
        if len(names)>1 and names not in (MODELS[:2],MODELS[:3]):continue
        for panel in PANELS if len(names)==1 else PANELS[:1]:
            for idx,(h,peer) in enumerate(pick(panel,names),1):
                d=data[h]
                for model in names:
                    case,v=metadata(h,model,peer,8192,210,'selected_by_outcome')
                    details.append({'目标组合':ids,'题集':panel,'顺序':idx,'题号':case,'当前型号':model,
                        '实际参考标识':v['public_model'],'题面SHA256':h,'原消息SHA256':v['payload'],
                        '镜像去重SHA256':d.get('board_sha'),'图案SHA256':d.get('art_sha'),'轮次':d.get('round'),
                        '开局序列_从1起':'序列 '+d['opening'] if 'opening' in d else None,
                        '解型':v.get('answer_rule','单次猜词'),'可接受答案_棋列从0起':v['target'],
                        '合法列随机命中%':v.get('random_legal_pct'),'参考命中':v['ref_hits'],'参考有效数':v['ref_n'],
                        '参考原始数':v.get('ref_attempts',1),'剔除原因计数':v.get('ref_exclusions','{}'),
                        '参考命中率%':round(100*v['ref_hits']/v['ref_n'],2),'首条公开回答':v['public_answer'],
                        '按结果筛选的对照型号':peer,'对照命中':v.get('baseline_hits') if peer else None,
                        '对照有效数':v.get('baseline_n') if peer else None,'命中率差_百分点':round(100*v['rate_gap'],2) if peer else None,
                        '参考输出P50':v.get('ref_output_p50',v['public_ct']),'参考输出P90':v.get('ref_output_p90',v['public_ct']),
                        '参考输出最大值':v.get('ref_output_max',v['public_ct']),'参考耗时最大秒':v.get('ref_duration_max',v['public_s']),
                        '历史同时覆盖8192及210秒的份数':v.get('joint_covered',int(v['public_ct']<=8192 and v['public_s']<=210)),
                        '参考对局号':v['ref_games'],'对照对局号':v.get('baseline_games'),'定位':v['locator'],'原题链接':v['url']})
    paired=[]
    for h,d in paired_data().items():
        for panel,g in [(d['panel'],d['groups']),('study-four',d['isolated'])]:
            for name,group in g.items():
                if model and not model_match(model,name):continue
                paired.append(dict(panel=panel,case='K'+h[:16],model=name,reference_sha=h,board_sha=d['board_sha'],
                    locator=d['locator'],valid=len(group['valid']),episodes=','.join(str(r[0]) for r in group['valid'])))
    csvfile(out/'paired-inventory.csv',paired,'panel case model reference_sha board_sha locator valid episodes'.split())
    for name,rows in [('models',summary),('pairs',pairs),('evidence',details)]:
        csvfile(out/(name+'.csv'),rows)
    csvfile(out/'episodes.csv',reverse_index(model),
            'model panel case reference_sha episode locator url public_answer pt ct seconds'.split())
    print('Offline panel inventory',len(summary),len(pairs),len(details))


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--out',required=True,type=Path)
    p.add_argument('--index-model',help='仅限定 episodes.csv 的公开参考型号')
    args=p.parse_args()
    export(args.out,args.index_model)
