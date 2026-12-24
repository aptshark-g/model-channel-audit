"""Offline pairing with a frozen bank or a second set of channel observations."""
import argparse
import selection
import four
from collections import Counter,defaultdict
import json
import os
from pathlib import Path
from audit import readlog,newdir,builtin_bank
from report import csvfile,valid,write

def comparable(model):
    raw=(model or '').split('/')[-1]
    return raw.removesuffix('@default')

def signature(x):
    return tuple(x.get(k) for k in ('payload','mode','cap','effort','include_usage'))+(x.get('api','chat'),)+tuple(x.get(k) for k in ('executor','bank_sha','timeout_s','repeat_count'))

def paired(left,right):
    def groups(rows):
        g=defaultdict(list)
        for r in rows:
            if not r.get('payload') or not r.get('mode') or not r.get('cap'):continue
            if any(r.get(k) in (None,'') for k in ('executor','bank_sha','repeat_count','timeout_s','api','effort','include_usage')):continue
            g[signature(r)].append(r)
        return g
    a,b=groups(left),groups(right)
    for key in sorted(set(a)&set(b),key=str):
        for n,(x,y) in enumerate(zip(a[key],b[key]),1):
            both=x.get('verdict')==y.get('verdict')=='complete'
            row=dict(payload=key[0],mode=key[1],cap=key[2],effort=key[3],include_usage=key[4],api=key[5],
                     executor=key[6],bank_sha=key[7],timeout_s=key[8],repeat_count=key[9],occurrence=n,both_complete=both,same_model=x.get('model')==y.get('model'))
            for prefix,r in [('a',x),('b',y)]:
                for k in ['id','endpoint','model','rid','at','status','grade','verdict','first','sec','pt','ct','rt','answer']:
                    row[prefix+'_'+k]=r.get(k)
            if both:
                for k in ('first','sec','ct','rt'):
                    if valid(x.get(k)) and valid(y.get(k)):row['delta_'+k]=round(y[k]-x[k],4)
                if x.get('text_sha')and y.get('text_sha'):row['exact_text']=x['text_sha']==y['text_sha']
            yield row

def enrich(rows,catalog):
    by=defaultdict(list)
    for v in catalog.values():by[v['payload']].append(v)
    for x in rows:
        r=x.copy()
        options=by.get(r.get('payload'),[])
        original=r.get('case',r.get('id'))
        matches=[v for v in options if v['id']==original]
        if len(matches)!=1:matches=[v for v in options if comparable(v.get('public_model'))==r.get('model')]
        if len(matches)!=1:matches=options
        if len(matches)==1:
            v=matches[0]
            for k in ('public_answer','public_model','target','public_s','public_pt','public_ct','public_rt','public_action','public_first','public_total','public_finish','game_version','module_version','role','round','url','locator','source_id','reference_sha'):
                if k in v:r[k]=v[k]
            if v.get('task')==four.TASK and 'observed' in v and not x.get('stratum'):
                r.update(selection.describe(v,{},None))
            r['matched_case']=v['id']
            r['reference_scope']='输入散列匹配，参数另核'
            if v.get('public_model')and comparable(v['public_model'])!=r.get('model'):r['reference_scope']='题面一致，公开型号标识不同'
            if (v.get('task')==four.TASK and v.get('reference_sha') in four.matrix()
                    and valid(r.get('cap'))):
                r.update(selection.conditions(v,r.get('model'),r['cap'],r.get('timeout_s'),
                         x.get('baseline_model') or v.get('peer'),x.get('control_policy','selected_by_outcome')))
            if v.get('variant') in ('N','M','S'):r['reference_scope']='派生输入，只作内部对照'
        else:r['reference_scope']='无唯一输入匹配，未覆盖原参考'
        yield r

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser()
    p.add_argument('--input',required=True,type=Path)
    dst=p.add_mutually_exclusive_group()
    dst.add_argument('--other',type=Path);dst.add_argument('--bank',type=Path)
    p.add_argument('--out',required=True)
    a=p.parse_args()
    left=list(readlog(a.input))
    if not left:raise SystemExit('输入文件为空')
    if not a.other:
        catalog=json.loads((a.bank/'catalog.json').read_text()) if a.bank else builtin_bank().items
        data=list(enrich(left,catalog))
        dest=newdir(a.out)
        write(dest,data,'本地答卷与公开参考复核')
        print('输入匹配',sum(bool(x.get('matched_case')) for x in data),'/',len(left))
    else:
        right=list(readlog(a.other));matches=list(paired(left,right))
        if not matches:raise SystemExit('没有版本、重复数、超时、输入及请求参数均已知且匹配的样本，未放宽配对')
        dest=newdir(a.out)
        csvfile(dest/'matched.csv',matches)
        print('同条件配对',len(matches),'双侧完整',sum(x['both_complete'] for x in matches),'未配对 A/B',len(left)-len(matches),len(right)-len(matches))
    print(dest)
if __name__=='__main__':main()

