"""Offline by default. Requires an exact dry-run digest, HTTPS destination and a fresh credential for live mode."""
import argparse
import doctor
from evidence import progression
import selection
import panels
import recency
import checkpoint
import adaptive
import four
import difflib
import getpass
import gzip
import json
import os
import re
import signal
import stat
import sys
import time
import warnings
import zipfile
from pathlib import Path
from datetime import datetime
from connect import (model_ids,parse_context,parse_connection,normalize,models_url,discover,valid_model,ask,dialog,keychain,
                     CredentialError,Cancelled,SOURCES,browser_dialog,AccessUnavailable)
import xml.etree.ElementTree as ET

from report import ROOT,write,csvfile,scoring
from diagnosis import decide,protocol_fallback_evidence
from transport import request,sha,redact,api_for,wire_body,ROUTES

STAGES=('facts','quick','speed','public','svg','history','roles','dialog','protocol','document','memory','mrcr','survey','recheck','followup')
from prepare import validated,bundled,model_match
from functools import lru_cache
BANK=None
def readlog(path):
    opener=gzip.open if str(path).endswith('.gz') else open
    with opener(path,'rt',encoding='utf-8') as f:
        for line in f:
            if line.strip():yield json.loads(line)

@lru_cache(maxsize=1)
def builtin_bank():
    return bundled()

def catalog():
    return json.loads((BANK/'catalog.json').read_text()) if BANK else builtin_bank().items

def messages(meta):
    if '_messages'in meta:return meta['_messages']
    if not BANK:return validated(json.loads(builtin_bank().payload[meta['payload']]))
    with zipfile.ZipFile(BANK/'messages.zip') as z:
        name=meta['payload']+'.json'
        if z.getinfo(name).file_size>20*1024**2:raise ValueError('单题过大')
        data=z.read(name)
    if sha(data)!=meta['payload']:raise ValueError('题面校验失败')
    return validated(json.loads(data))

def local():
    items={}
    def add(key,task,prompt,target,mode='SSE',url=''):
        msgs=[dict(role='user',content=prompt)]
        items[key]=dict(task=task,_messages=msgs,target=target,mode=mode,url=url)
    add('CALC','计算','请计算 (83 × 17) − 29，只输出十进制整数。','1382','JSON')
    add('ORDER','倒序','按倒序输出以下三个代号，使用半角斜线分隔，只输出结果。B3、W8、A6','A6/W8/B3')
    for i in range(1,4):
        add('P'+str(i),'SVG','Generate an SVG of a pelican riding a bicycle','','SSE','https://tihu.app/rules/')
    add('U1','SVG','Generate an SVG of a flamingo riding a unicycle. Output only the SVG code.','','SSE','https://habr.com/ru/articles/1102976/')
    add('D1','SVG','Draw a red sailboat reflected in a lake at sunset. Output only SVG.','','SSE')
    add('D2','SVG','Draw an analog clock showing 10:10 with twelve distinct hour marks. Output only SVG.','','SSE')
    return items

def select(stage,model):
    fixed={'quick':['CALC'],'speed':['CALC','ORDER','COPY-64'],'svg':['P1','P2','P3','U1']}
    if stage in fixed:return fixed[stage]
    if stage=='protocol' and any(v['stage']=='public'for v in catalog().values()):return [k for k,v in catalog().items()if v['stage']=='public']
    if stage=='recheck':raise ValueError('复核需指定 --ids')
    items=[key for key,v in catalog().items()if v['stage']==stage or (v.get('stage')=='long' and v.get('task')=={'document':'AA-LCR','memory':'LongMemEval-S','mrcr':'MRCR-8'}.get(stage))]
    if not items:raise ValueError('未找到该阶段题目，先用 prepare.py 创建对应 --bank')
    return items

def selected_catalog(a):
    panel=getattr(a,'panel',None)
    if not panel:return catalog()
    if BANK:raise ValueError('主集与补充集仅适用于内置题库。')
    return {k:v for k,v in catalog().items() if v.get('panel')==panel}


def experiment_plan(a):
    axis='cap' if a.caps is not None else 'effort'
    if a.stage not in ('public','recheck') or a.fit_budget or getattr(a,'low_cost',False):
        raise ValueError('配对实验限定 public 或 recheck，禁止按变化后的预算重新筛题。')
    if axis=='cap' and a.cap is not None or axis=='effort' and a.effort!='auto':
        raise ValueError('请只设置一个实验序列。')
    values=(a.caps if axis=='cap' else a.efforts).split(',')
    if axis=='cap':values=[int(value) for value in values]
    elif not set(values)<={'low','medium','high'}:raise ValueError('实验档位限 low、medium、high。')
    if not 2<=len(values)<=4 or len(set(values))!=len(values):
        raise ValueError('需要 2–4 个不同的取值。')
    batches=[]
    for value in values:
        opts=argparse.Namespace(**vars(a))
        opts.caps=opts.efforts=None
        setattr(opts,axis,value)
        part,info,_=plan(opts)
        batches.append(part)
    if len(batches[0])*len(values)>100:raise ValueError('配对实验总计最多 100 笔。')
    jobs=[]
    for group in zip(*batches,strict=True):
        signatures=set()
        for meta,body in group:
            fixed=body.copy()
            if axis=='cap':fixed.pop('max_output_tokens' if meta['api']=='responses' else 'max_tokens')
            elif meta['api']=='chat':fixed.pop('reasoning_effort')
            elif meta['api']=='responses':fixed.pop('reasoning')
            else:fixed.pop('output_config')
            signature=sha(json.dumps(fixed,sort_keys=True,ensure_ascii=False))
            signatures.add((meta['case'],meta['repeat'],signature))
            meta.update(experiment=axis,control_sha=signature,id=f"{len(jobs)+1:03d}-{meta['case']}-{meta[axis]}")
            jobs.append((meta,body))
        if len(signatures)!=1:raise ValueError('实验组除指定变量外还存在差异。')
    info.update(experiment=axis,values=values,items=[m for m,_ in jobs],attempts=len(jobs),
                input_bytes=sum(m['bytes_in'] for m,_ in jobs),output_cap=sum(m['cap'] for m,_ in jobs))
    return jobs,info,checkpoint.freeze(info,BANK,a.evidence)


def plan(a):
    if a.stage=='followup':return adaptive.plan(a)
    if getattr(a,'fallback_api',None) and (getattr(a,'caps',None) or getattr(a,'efforts',None) or BANK):
        raise ValueError('备用协议只能使用内置短题，不能与档位或预算实验组合。')
    if a.stage=='public' and a.ids and getattr(a,'panel',None) in panels.ALL and a.sample not in (None,len(a.ids.split(','))):
        raise ValueError('题号数与指定样本数不符。')
    if getattr(a,'caps',None) is not None or getattr(a,'efforts',None) is not None:
        return experiment_plan(a)
    lib=local() if a.stage in ('quick','speed','svg') else selected_catalog(a)
    if a.stage=='facts' and not BANK:raise ValueError('请先用 prepare.py facts 从公开 CSV 建立本地题库。')
    if a.stage=='speed':
        text=' '.join(f'{i:03d}-check' for i in range(1,65))
        lib['COPY-64']=dict(task='固定抄写',target=text,mode='SSE',evidence='本地合成输出速度题')
    chosen=a.ids.split(',') if a.ids else select(a.stage,a.model)
    if a.stage=='svg' and getattr(a,'extra_svg',False):
        if a.ids:raise ValueError('额外绘图不可与自选题混用')
        chosen+=['D1','D2']
    sampling=None
    descriptions={}
    pairs={}
    extended=getattr(a,'panel',None) in panels.ALL
    if getattr(a,'capability',None):
        lib,chosen,descriptions,sampling=a.capability
        extended=True
    elif extended:
        lib,chosen,descriptions,sampling=panels.plan(a)
    elif a.stage=='public' and getattr(a,'paired_models',None):
        pairs,sampling=selection.paired(lib,a.paired_models,50 if a.ids else a.sample,a.baseline,a.contrast_only)
        chosen=list(pairs)
        if a.ids:
            requested=a.ids.split(',')
            if len(set(requested))!=len(requested) or not set(requested)<=pairs.keys():raise ValueError('自选题不满足同题条件。')
            chosen=requested
            sampling.update(requested=len(chosen),shortfall=0,actual={k:pairs[k][1] for k in chosen})
    elif a.stage in ('public','protocol') and (not BANK or getattr(a,'stratify',False) or getattr(a,'evidence',None)):
        anchor=getattr(a,'reference',None) or a.model
        baseline=getattr(a,'baseline',None)
        if not valid_model(anchor) or baseline and not valid_model(baseline):raise ValueError('无效参考型号')
        records=selection.evidence(getattr(a,'evidence',None))
        descriptions={k:selection.describe(v,records,baseline) for k,v in lib.items()
                      if v.get('stage')=='public' and (a.ids or model_match(anchor,v.get('public_model','')))}
        if not a.ids:
            chosen,sampling=selection.choose(lib,anchor,getattr(a,'sample',3),getattr(a,'with_challenge',False),descriptions,getattr(a,'contrast_only',False))
            if not chosen:raise ValueError('没有符合筛选条件的公开原答命中题。用 find 查题，挑战题或非唯一答案须显式选取。')
    if a.cap is not None and not 1<=a.cap<=131072:raise ValueError('输出上限不合法')
    if not 1<=a.repeat<=10 or not 1<=a.timeout<=1800 or not 0<=a.interval<=600:raise ValueError('检查重复次数、间隔和超时')
    if not valid_model(a.model):raise ValueError('型号无效')
    if a.endpoint:a.endpoint=normalize(a.endpoint,getattr(a,'api',None))
    api=api_for(a.endpoint) if a.endpoint else getattr(a,'api',None) or 'chat'
    if a.stage=='quick' and (a.repeat!=1 or a.mode!='auto'):raise ValueError('quick 保留两次短题，重复请用 speed 或 recheck')
    if a.stage in ('quick','speed')and a.ids:raise ValueError('快速和测速使用专用短题，自选 ID 请用 recheck')
    if a.repeat*len(chosen)>100:raise ValueError('请先划分小批次')
    if len(chosen)!=len(set(chosen)):raise ValueError('重复题号请用 --repeat')
    if a.stage=='quick' and a.cap and a.cap>4096:raise ValueError('大输出请用 recheck')
    if a.stage in ('speed','protocol') and a.mode!='auto':raise ValueError('协议对照须保留成对模式')
    jobs=[]
    for name in chosen:
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',name):raise ValueError('无效题号')
    for rep in range(1,a.repeat+1):
        for case in (reversed(chosen) if a.stage=='speed' and rep%2==0 else chosen):
            v=lib[case].copy()
            if a.ids and not extended and not pairs and a.stage!='recheck' and case not in (list(lib) if a.stage=='svg' else select(a.stage,a.model)):raise ValueError('题号不属于指定阶段')
            if v.get('mode')=='native':raise ValueError('原生协议旧样本仅供离线参考')
            msgs=[dict(role='user',content='逐字复制以下单行，不要引号和解释。\n'+v['target'])] if case=='COPY-64' else messages(v)
            mode=v.get('mode','SSE') if a.mode=='auto' else a.mode
            if mode not in ('SSE','JSON'):raise ValueError('仅支持 SSE/JSON')
            limit=a.cap or (1024 if a.stage in ('quick','speed') else 16384 if a.stage=='svg' else v.get('cap') or 8192)
            if type(limit)is not int or not 1<=limit<=131072:raise ValueError('输出上限不合法')
            effort=a.effort if a.effort!='auto' else v.get('effort','default')
            if effort not in ('default','high','medium','low'):raise ValueError('无效档位')
            variants=[(mode,msgs,v.get('variant',''))]
            if a.stage in ('quick','speed','protocol') and not v.get('variant','').endswith(('-S','-J')):
                variants=[(x,msgs,x) for x in (['JSON','SSE']if rep%2 else ['SSE','JSON'])]
                v['pair']=case
            if a.stage=='dialog':
                v['pair']=case
                variants=[(mode,[dict(role='user',content='\n'.join(x['role']+' '+x['content'] for x in msgs))],'flat'),(mode,msgs,'roles')]
            for protocol,bodymsgs,variant in variants:
                body=wire_body(api,a.model,bodymsgs,limit,protocol=='SSE',effort,a.no_usage,getattr(a,'adaptive',False))
                packed=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
                meta={k:v[k] for k in ['url','locator','topic','source_sha','reference_sha','task','public_model','public_s','public_ct','public_rt','public_pt','public_answer','public_action','public_first','public_total','public_finish','game_version','module_version','round','role','target','pair','source_id','rubric','evidence']if k in v}
                meta.update(descriptions.get(case,{}))
                if not extended and 'public_model' in v:
                    meta['reference_scope']='内置同型号公开对局，参数另核' if model_match(a.model,v['public_model']) else '指定题号跨型号参考，不可归因为同型号退化'
                meta.update(api=api,case=case,id=f'{len(jobs)+1:03d}-{case}',stage=a.stage,repeat=rep,variant=variant,mode=protocol,
                       cap=limit,effort=effort,include_usage='stream_options'in body,nmsg=len(bodymsgs),input_chars=sum(len(m['content']) for m in bodymsgs),
                       payload=sha(json.dumps(bodymsgs,ensure_ascii=False,separators=(',',':'))),request_sha=sha(packed),
                       historical_pt=v.get('pt',v.get('public_pt')) if v.get('variant') not in ('N','M') else v.get('pt'),bytes_in=len(packed))
                if not extended and not BANK and v.get('task')==four.TASK:
                    peer=pairs[case][0] if pairs else getattr(a,'baseline',None) or v['peer']
                    meta.update(selection.conditions(v,a.model,limit,a.timeout,peer,
                        'fixed' if getattr(a,'baseline',None) else 'selected_by_outcome'))
                    if pairs:meta['panel']=v['panel']
                meta.update(timeout_s=a.timeout,repeat_count=a.repeat)
                if getattr(a,'adaptive',False):meta['thinking_profile']='adaptive'
                if getattr(a,'retry_tls',False):meta['retry_tls']=True
                jobs.append((meta,body))
    if getattr(a,'fallback_api',None):
        if a.stage!='quick' or not a.endpoint or a.check_model or getattr(a,'retry_tls',False) or getattr(a,'adaptive',False):
            raise ValueError('备用协议仅用于已知型号的 quick 短题，不查询目录或同时重试 TLS。')
        primary_root=a.endpoint.removesuffix(ROUTES[api])
        prefix=primary_root.rpartition('/')[0]
        if primary_root.rpartition('/')[2] not in ('v1','v1beta'):
            raise ValueError('备用协议需要版本明确的 API 根路径。')
        version='v1beta' if a.fallback_api=='gemini' and not primary_root.endswith('/v1beta') else 'v1'
        backup=normalize(a.fallback_endpoint or prefix+'/'+version,a.fallback_api)
        backup_root=backup.removesuffix(ROUTES[a.fallback_api])
        if backup==a.endpoint or backup_root.rpartition('/')[0]!=prefix or backup_root.rpartition('/')[2] not in ('v1','v1beta'):
            raise ValueError('备用地址必须是同一站点与服务根路径下的不同接口。')
        primary,body=jobs[0]
        seed=messages(local()[primary['case']])
        alt_body=wire_body(a.fallback_api,a.model,seed,primary['cap'],body['stream'],primary['effort'],a.no_usage)
        alt_wire=json.dumps(alt_body,ensure_ascii=False,separators=(',',':')).encode()
        alternate=primary|dict(id='002-fallback-'+primary['case'],api=a.fallback_api,
                               dispatch_endpoint=backup,conditional_protocol=True,request_sha=sha(alt_wire),
                               bytes_in=len(alt_wire),include_usage='stream_options' in alt_body)
        jobs=[(primary,body),(alternate,alt_body)]
    if not jobs or len(jobs)>100:raise ValueError('单批 1–100 笔，请分批')
    info=dict(endpoint=a.endpoint,model=a.model,stage=a.stage,timeout=a.timeout,interval=a.interval,
              attempts=len(jobs),input_bytes=sum(v['bytes_in'] for v,_ in jobs),output_cap=sum(v['cap']for v,_ in jobs),
              items=[v for v,_ in jobs])
    if sampling:info['sampling']=sampling
    if getattr(a,'check_model',False):
        if not a.endpoint:raise ValueError('核对型号需要目标地址')
        info['catalog']=models_url(a.endpoint)
    fingerprint=checkpoint.freeze(info,BANK,getattr(a,'evidence',None))
    return jobs,info,fingerprint

def passive_svg(text):
    found=re.findall(r'<svg\b.*?</svg\s*>',text,re.I|re.S)
    if len(found)!=1:return None
    src=found[0]
    if len(src)>200000 or re.search(r'(?i)<!doctype|<!entity|<\?|@import|data:|javascript:|url\s*\(\s*[^#\s]|\\',src):return None
    try:root=ET.fromstring(src)
    except ET.ParseError:return None
    allowed=set('svg g rect circle ellipse path polygon polyline line defs clippath mask pattern marker radialgradient lineargradient stop use symbol title desc text tspan filter fegaussianblur feoffset femerge femergenode'.split())
    for node in root.iter():
        if node.tag.split('}')[-1].lower()not in allowed:return None
        for key,val in node.attrib.items():
            name=key.split('}')[-1].lower()
            if name.startswith('on') or '://' in val or (name in ('href','src','base') and not val.startswith('#')):return None
    return src if root.tag.split('}')[-1]=='svg' else None

def grade(r,body):
    if r['verdict']!='complete':return
    text=r['visible_text'].strip()
    task=r.get('task')
    target=r.get('target','')
    r['answer']=text[:160]
    if task=='Public exact':
        r['grade']='correct' if text in r['accepted'] else 'wrong'
    elif task in ('计算','倒序','固定抄写'):
        r['grade']='correct' if text==target else 'wrong'
    elif task=='FACTS Parametric':
        if target and ' '.join(text.casefold().split())==' '.join(target.casefold().split()):
            r['grade']='correct'
        else:r.update(grade='review',notes='非精确命中，需人工核对别名、数值和日期表达')
    elif task==four.TASK:
        found=four.FINAL.search(text)
        if not found:
            r.update(grade='review',notes='未按最后一行 Final Answer 格式交付，需复核')
            return
        allowed=r.get('gold_columns') or [target]
        r.update(answer=found[1],grade='correct' if found[1] in {str(v) for v in allowed} else 'wrong')
    elif task=='Word Art':
        matches=re.findall(r'"guess"\s*:\s*"([A-Za-z -]+)"',text,re.I)
        if not matches or not target:
            r['grade']='review'
            return
        answer=matches[-1].strip().upper()
        r.update(answer=answer,grade='correct' if answer==target.upper() else 'review' if answer.rstrip('S')==target.upper().rstrip('S')else 'wrong')
    elif task=='Human Behavior Bench' and re.fullmatch(r'\d{1,3}',text) and int(text)<=100 and str(target).isdigit():
        r['error_pp']=abs(int(text)-int(target))
    elif task=='Word Association':
        try:
            obj=json.loads(text)
            if 'clue' in obj and 'number' in obj:r['answer']=str(obj['clue'])+' '+str(obj['number'])
            elif 'guess'in obj:r['answer']=str(obj['guess'])
        except ValueError:pass
        r['grade']='review'
    elif task=='MRCR-8':
        gold=catalog()[r['case']].get('gold') or json.loads((BANK/'long-rubrics.json').read_text())[r['pair']]
        target=gold['answer']
        text=r['visible_text']
        # Only count assistant turns following the repeated needle request.
        ix=gold['desired_msg_index'] if r['variant']=='L' else gold['short_keep_indices'].index(gold['desired_msg_index'])
        history=body.get('messages') or body['input']
        query=history[ix]['content']
        answers=[n['content']for m,n in zip(history,history[1:]) if m['role']=='user' and m['content']==query and n['role']=='assistant']
        prefix=gold['prefix']
        sim=lambda a:round(difflib.SequenceMatcher(None,text.removeprefix(prefix),a.removeprefix(prefix)).ratio(),6)
        scores=[sim(prefix+v) for v in answers]
        r.update(grade='correct'if text==target else 'wrong',similarity=sim(target) if text.startswith(prefix) else 0,
                 retrieved_turn=scores.index(max(scores))+1 if scores else None,requested_turn=gold['ask_ordinal'],prefix_ok=text.startswith(prefix))
    elif task in ('SVG','Pelican SVG'):
        svg=passive_svg(text)
        r.update(svg_valid=bool(svg),svg_bytes=len(svg.encode()) if svg else None,grade='review',answer='待看图' if svg else '未通过静态 SVG 检查')
    else:r['grade']='review'

def budget_lines(jobs):
    for m,body in jobs:
        if not m.get('public_step_s'):continue
        name=m['case']+' '+body['model']
        if not m.get('ref_n'):
            yield name+' 无同型号有效公开回答'
            continue
        if m.get('timeline_sha'):
            yield (f"{name} 近期命中 {m['recent_hits']}/{m['recent_n']}，前期 {m['prior_hits']}/{m['prior_n']}，"
                   f"日期缺失 {m['undated_n']}。{m['recency']}")
        n=m['ref_n']
        if 'direction' in m:yield name+' 对照方向 '+m['direction']
        if 'input_p90' in m:
            yield f"{name} 参考各维最大 P90，输入 {m['input_p90']}，输出 {m['output_p90']}，耗时 {m['seconds_p90']} 秒"
        if 'gold_columns' in m:
            yield (f"{name} {m['answer_rule']}，合法列随机命中 {m['random_legal_pct']}%，"
                   f"输出 P50/P90 {m['ref_output_p50']}/{m['ref_output_p90']}，"
                   f"对照 {m.get('baseline_model') or '无'}，命中率差 {m.get('rate_gap') if m.get('rate_gap') is not None else '无'}")
        yield (f"{name} 公开命中 {m['ref_hits']}/{n}，原始 {m['ref_attempts']}，"
               f"输出 {m['ref_output_min']}–{m['ref_output_max']}，上限 {m['cap']} 覆盖 {m['cap_covered']}/{n}，"
               f"耗时 {m['ref_duration_min']}–{m['ref_duration_max']} 秒，超时 {m['timeout_s']} 秒覆盖 {m['time_covered']}/{n}，"
               f"共同覆盖 {m['joint_covered']}/{n}。{m['budget_warning']}")


def response_policy(a,info):
    info['save_responses']=not getattr(a,'no_raw',False)
    return checkpoint.digest(info)


def explain(jobs,info,digest):
    print('响应原文仅本机私有保存，可能包含推理和敏感内容。' if info.get('save_responses',True) else '关闭原文保存，无法逐字重放。')
    print('目标',info['endpoint']or'未指定（仅预览）',info['model'],'接口',jobs[0][0].get('api','chat'),'阶段',info['stage'])
    for v,_ in jobs:
        print(v['id'],v.get('requested_model',info['model']),v.get('public_model',''),v.get('source_id',''),v.get('stratum',''),v.get('panel',''),v['mode'],v['effort'],'消息',v['nmsg'],'字符',v['input_chars'],'历史输入 token',v.get('historical_pt')or'未知','输出上限',v['cap'])
    alternate=next((m for m,_ in jobs if m.get('conditional_protocol')),None)
    if alternate:
        print('备用协议',alternate['api'],alternate['dispatch_endpoint'],'仅在首笔明确拒绝协议或接口路径时发送一次。')
    if info.get('probe_count'):
        print('预算预检包含在总数中。先发同题各一笔，全部触顶且没有最终答案时停止后续请求。')
    if info.get('followup'):
        f=info['followup']
        print(f['advice']['advice'],'入选',f['selected'],'/ 期望',f['requested'])
        print('累计已占用',f['used_before'],'预计累计',f['used_after'],'授权上限',f['limits'])
        for m,_ in jobs:
            print(m['id'],m['domain'],m['direction'],m['source_latest'],'目标',m['ref_hits'],'/',m['ref_n'],
                  '对照',m['baseline_model'],m['baseline_hits'],'/',m['baseline_n'])
    if any(v.get('public_step_s') for v,_ in jobs):
        print('四子棋 v19 单步诊断。公开单步 3600 秒、整局 108000 秒，均非客户端超时。公开输出上限、推理预算、温度与传输方式未知。')
        for line in budget_lines(jobs):print(line)
        print('按有效落子筛选，不能与全请求正确交付率相减。提高预算需重新确认。')
    if info.get('profiles'):
        print('按型号分阶段检查。短题无完整交付则停止，满足条件后继续同型号区分题及留出验证。')
        for model,profile in info['profiles'].items():
            print(profile_line(model,profile))
        for meta,_ in jobs:
            if meta.get('capability_phase')=='screen':
                print(meta['id'],'目标命中',meta['ref_hits'],'/',meta['ref_n'],'低命中对照数',
                      meta['weak_peers'],'/',meta['eligible_peers'],'对照平均命中率',meta['peer_mean'])
    elif info.get('sampling'):print('公开题分层',info['sampling'])
    print('最多',len(jobs),'笔，合计输入字节',info['input_bytes'],'输出上限合计',info['output_cap'],'不代表实际费用')
    if info.get('experiment'):print('控制变量',info['experiment'],info['values'])
    if any(m.get('retry_tls') for m,_ in jobs):print('每笔仅在发送前 TLS 连接意外断开时允许重连一次，共用原超时。')
    if any(m.get('thinking_profile') for m,_ in jobs):print('Messages adaptive + output_config.effort，仅记录请求档位。')
    if info.get('catalog'):print('模型目录 GET × 1',info['catalog'])
    if info.get('skipped_stages'):print('缺少同型号题，已跳过',info['skipped_stages'])
    print('执行器',info['versions']['executor'][:12])
    print('计划摘要',digest)

def newdir(path):
    p=Path(path).expanduser().resolve()
    if ROOT==p or ROOT in p.parents:raise ValueError('请选择 Skill 之外的独立输出目录')
    p.mkdir(mode=0o700,parents=True,exist_ok=False)
    return p

class SafeParser(argparse.ArgumentParser):
    def error(self,message):
        # argparse normally echoes unknown values, including misplaced credentials.
        self.exit(2,'参数无效，请查看 --help。命令行不接受密钥。\n')


def credential(source, endpoint, *, catalogue_only=False):
    value=os.environ.pop('MODEL_AUDIT_API_KEY',None)
    bound=os.environ.pop('MODEL_AUDIT_ENDPOINT',None)
    if source=='auto':
        source='env' if value is not None else 'prompt'
    try:
        if source=='env':
            if not bound or normalize(bound,api_for(endpoint),catalogue_only=catalogue_only)!=endpoint or not value:
                raise CredentialError('需要运行器注入凭证及完全相符的目标地址。')
        elif source in ('dialog','browser'):
            value=(browser_dialog if source=='browser' else dialog)('secret','仅在此输入 API Key，不保存。请核对目标地址。\n'+endpoint)
        elif source=='keychain':
            value=keychain(endpoint)
        elif source=='stdin':
            if not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
                raise CredentialError('只允许受信密钥管理器的管道输入。')
            value=sys.stdin.buffer.readline(4098).rstrip(b'\r\n').decode('ascii')
        elif source=='prompt' and sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter('error',getpass.GetPassWarning)
                value=getpass.getpass('仅用于 '+endpoint+' 的凭证（不保存） ')
        else:
            raise CredentialError('缺少安全凭证来源，请使用运行器秘密注入或本地隐藏输入。')
    except (OSError,EOFError,UnicodeError,getpass.GetPassWarning,AttributeError,ValueError):
        raise CredentialError('安全凭证输入不可用。') from None
    if value and value.lstrip().startswith('{'):
        _,value=parse_connection(value,expected=endpoint,catalogue_only=catalogue_only)
    if not value or '*' in value or not re.fullmatch(r'[!-~]{1,4096}',value) or value in endpoint:
        raise CredentialError('凭证格式无效。')
    return value


def stages_for_suite(value):
    stages=value.split(',')
    if not stages or len(set(stages))!=len(stages) or set(stages)-{'quick','speed','public','svg'}:
        raise ValueError('组合阶段仅接受 quick,speed,public,svg 的无重复子集')
    return stages


def task_context(a):
    raw=os.environ.pop('MODEL_AUDIT_CONTEXT',None)
    if a.context_stdin:
        if raw is not None or getattr(a,'credential',None)=='stdin':
            raise CredentialError('请选择一个上下文输入源，管道不能兼作两次输入。')
        try:
            if not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):raise ValueError()
            raw=sys.stdin.buffer.readline(16386).decode('utf-8').rstrip('\r\n')
        except (ValueError,OSError,AttributeError,UnicodeError):
            raise CredentialError('上下文需要运行器的受保护管道，拒绝普通文件或终端重定向。') from None
    if raw is None:return None
    ctx=parse_context(raw)
    if a.api and ctx.get('api',a.api)!=a.api:raise CredentialError('请求协议与上下文不一致。')
    a.api=a.api or ctx.get('api')
    catalogue_only = a.cmd=='models' or a.cmd=='doctor' and a.intent=='models'
    targets=[normalize(v,a.api,catalogue_only=catalogue_only) for v in (a.endpoint,ctx.get('endpoint')) if v]
    secret=ctx.get('key')
    if 'connection' in ctx:
        endpoint,secret=parse_connection(ctx['connection'],a.api,targets[0] if targets else None,
                                         catalogue_only=catalogue_only)
        targets.append(endpoint)
    if len(set(targets))>1:raise CredentialError('目标地址与上下文不一致，未使用任何凭证。')
    if targets:a.endpoint=targets[0]
    if secret:
        if secret in a.endpoint or secret in (ctx.get('model') or '') or secret in (getattr(a,'model',None) or ''):
            raise CredentialError('凭证与目标信息重叠。')
        if (getattr(a,'connection',False) or 'MODEL_AUDIT_API_KEY' in os.environ
                or getattr(a,'credential','auto') not in ('auto','dialog')):
            raise CredentialError('存在多个凭证来源，请保留一个。')
    if not catalogue_only:
        if a.model and ctx.get('model',a.model)!=a.model:raise CredentialError('指定型号与上下文不一致。')
        a.model=a.model or ctx.get('model')
        if 'stages' in ctx:
            stages=ctx['stages']
            if a.stage=='suite':
                stages_for_suite(stages)
                if a.stages and a.stages!=stages:raise CredentialError('测试范围与上下文不一致。')
                a.stages=stages
            elif a.stage!=stages:raise CredentialError('阶段与上下文不一致。')
    return secret


DEFAULT_STAGES='quick,speed,public,svg'


def profile_line(model,profile):
    result=(f"{model} 区分题 {profile['screen']}/{profile['screen_target']}，"
            f"独立留出 {profile['holdout']}/{profile['holdout_target']}，缺 {profile['shortfall']} 题")
    result+=f"。公开题输出上限 {profile['public_cap']}，平均差距门槛 {profile['min_gap_pp']} 个百分点"
    if profile.get('timeline_sha'):
        result+=f"。近期同题至少三局的题数 {profile['recent_covered']}，截至 {profile['as_of']}，窗口 {profile['window_days']} 天"
    else:result+='。无对局日期，仅历史快照'
    if profile.get('public_reference'):result+=f"。公开对照 {profile['public_reference']}，按显式映射选题"
    if not profile['screen']:result+='。无同型号合格区分题，能力未验证'
    if profile['excluded_no_budget']:result+=f"。另有 {profile['excluded_no_budget']} 题无历史预算覆盖"
    return result


def progressive(a):
    stages=stages_for_suite(a.stages)
    return ('quick' in stages and 'public' in stages and stages.index('quick')<stages.index('public')
            and not any(getattr(a,k,None) for k in ('reference','baseline','panel','paired','paired_models',
                        'contrast_only','with_challenge','evidence','stratify','ids')))


def suite_plan(a):
    models=model_ids(a.model)
    if not a.stages:a.stages=DEFAULT_STAGES
    reference_pairs=getattr(a,'public_reference',None) or []
    public_references={}
    if reference_pairs:
        if not progressive(a):raise ValueError('公开型号映射需要含 quick 和 public 的分阶段组合。')
        for pair in reference_pairs:
            target,sep,reference=pair.partition('=')
            if not sep or target not in models or target in public_references or not valid_model(reference):
                raise ValueError('公开型号映射须用原请求型号=公开型号，每个请求型号只映射一次。')
            public_references[target]=reference
    a.public_references=public_references
    probe=getattr(a,'budget_probe',False)
    if probe and (len(models)<2 or a.stages!='public' or a.repeat!=1 or not
                  (getattr(a,'paired',False) or getattr(a,'contrast_only',False) or getattr(a,'panel',None) in panels.ALL)):
        raise ValueError('预算预检仅用于多型号同题 suite public，每题各测一次。')
    if getattr(a,'panel',None) in panels.ALL:
        if a.stages!='public':raise ValueError('扩展题库只允许 public。')
        if len(models)>1:a.paired_models=models
    elif getattr(a,'paired',False) or len(models)>1 and getattr(a,'contrast_only',False):
        if (len(models)<2 or 'public' not in stages_for_suite(a.stages) or a.reference or a.with_challenge
                or a.evidence or BANK):
            raise ValueError('同题交集需多个型号及内置公开题，不能指定单一参考、挑战集或外部证据。')
        a.paired_models=models
    if len(models)==1:
        a.model=models[0]
        return single_suite(a)
    jobs=[]
    profiles={}
    anchor=None if progressive(a) else getattr(a,'reference',None) or models[0]
    for index,model in enumerate(models,1):
        opts=argparse.Namespace(**vars(a))
        opts.model=model
        opts.reference=anchor
        batch,info,_=single_suite(opts)
        profiles.update(info.get('profiles',{}))
        for meta,body in batch:
            meta['id']=f"m{index}-{meta['id']}"
            jobs.append((meta,body))
    if len(jobs)>100:raise ValueError('多型号合计超过 100 笔，请拆批')
    if probe:
        size=len(models)
        width=len(jobs)//size
        chunks=[jobs[j*width:(j+1)*width] for j in range(size)]
        order=[(m['payload'],m['cap'],m['mode'],m['api'],m['effort']) for m,_ in chunks[0]]
        if not width or len(jobs)!=width*size or any(
                [(m['payload'],m['cap'],m['mode'],m['api'],m['effort']) for m,_ in chunk]!=order for chunk in chunks):
            raise ValueError('不同型号题面或请求参数不一致，无法预检。')
        jobs=[job for group in zip(*chunks,strict=True) for job in group]
        info['probe_count']=size
    if profiles:
        info['profiles']=profiles
        info['skipped_stages']=['public'] if not any(p['selected'] for p in profiles.values()) else []
    info.update(model=','.join(models),models=models,items=[m for m,_ in jobs],attempts=len(jobs),
                input_bytes=sum(m['bytes_in'] for m,b in jobs),output_cap=sum(m['cap'] for m,b in jobs))
    return jobs,info,checkpoint.freeze(info,BANK,getattr(a,'evidence',None))


def single_suite(a):
    stages=stages_for_suite(a.stages)
    if getattr(a,'contrast_only',False) and stages!=['public']:raise ValueError('仅区分题模式请指定 --stages public。')
    extended=getattr(a,'panel',None) in panels.ALL
    paired_only=(extended or getattr(a,'paired_models',None)) and stages==['public']
    if (a.ids is not None or a.cap is not None or a.repeat!=1 or a.mode!='auto') and not paired_only or BANK:
        raise ValueError('自选题号、题库、上限、协议和重复次数请按单阶段运行')
    jobs=[]
    skipped=[]
    short_cases={}
    sampling=None
    profile=None
    if progressive(a):
        settings={k:getattr(a,k) for k in ('public_cap','holdouts','min_gap_pp') if getattr(a,k,None) is not None}
        reference=getattr(a,'public_references',{}).get(a.model,a.model)
        capability=panels.capability_plan(reference,getattr(a,'sample',5),a.timeout,getattr(a,'windows',None),**settings)
        profile=capability[3]
        if reference!=a.model:profile['public_reference']=reference
    for stage in stages:
        if profile and stage=='public' and not profile['selected']:
            skipped.append(stage)
            continue
        if not profile and not extended and stage=='public' and not getattr(a,'paired_models',None) and not any(model_match(getattr(a,'reference',None) or a.model,v['public_model']) and
                v.get('target') and str(v['target']).upper()==v['public_answer'].strip().upper() for v in selected_catalog(a).values()):
            skipped.append(stage)
            continue
        opts=argparse.Namespace(**vars(a))
        opts.stage=stage
        if not paired_only:opts.ids=None
        if stage=='public' and profile:
            opts.capability=capability
            opts.cap=profile['public_cap']
        if stage=='speed':opts.repeat=getattr(a,'speed_repeat',1)
        batch,part,_=plan(opts)
        if stage=="public":sampling=part.get("sampling")
        for meta,body in batch:
            if stage in ('quick','speed'):
                key=(meta['request_sha'],meta['repeat'])
                if key in short_cases:
                    short_cases[key]['covered_stages'].append(stage)
                    continue
                meta['covered_stages']=[stage]
                short_cases[key]=meta
            if profile:
                meta['capability_profile']=profile
                if stage=='public' and profile.get('public_reference'):
                    meta['reference_scope']='显式映射的公开型号对照，渠道别名的实际后端仍待验证'
            meta['requested_model']=a.model
            meta['id']=f"{len(jobs)+1:03d}-{stage}-{meta['case']}"
            jobs.append((meta,body))
    if not jobs:raise ValueError('没有同型号内置对照，未发送测试。请单独选择其他阶段。')
    info=dict(endpoint=a.endpoint,model=a.model,stage='suite',stages=stages,skipped_stages=skipped,
              timeout=a.timeout,interval=a.interval,attempts=len(jobs),items=[m for m,_ in jobs],
              input_bytes=sum(m['bytes_in'] for m,_ in jobs),output_cap=sum(m['cap'] for m,_ in jobs))
    if len(jobs)>100:raise ValueError('单批超过 100 笔，请拆批')
    if profile:info['profiles']={a.model:profile}
    elif sampling:info['sampling']=sampling
    if a.check_model:
        if not a.endpoint:raise ValueError('核对型号需要目标地址')
        info['catalog']=models_url(a.endpoint)
    return jobs,info,checkpoint.freeze(info,BANK,getattr(a,'evidence',None))


def early_stop(reason,step,code=5,count=0,**details):
    data=dict(reason=reason,action='stop',exit_code=code,attempted=0,skipped=count,
              stopped=True,automatic_retry=False,next_step=step)
    data.update(details)
    print(json.dumps(data,ensure_ascii=False),flush=True)
    return code


def catalogue(endpoint,token,model=None,count=0,manual=False):
    data=discover(endpoint,token)
    if 'models' not in data:
        if manual and data['reason']=='catalog_unsupported':return None
        code=4 if data.get('action')=='cooldown' else 6
        return early_stop(data.pop('reason'),data.pop('next_step'),code,count,phase='models',**data)
    if model and not set(model_ids(model))<=set(data['models']):
        return early_stop('model_not_listed','目录未列出指定型号。核对完整 ID、权限与渠道映射，未尝试其他型号。',
                          6,count,phase='models',available=len(data['models']),
                          candidates=difflib.get_close_matches(model,data['models'],n=4,cutoff=.65))
    return data['models']


def live(a,jobs,info,digest,context_key=None):
    if not a.endpoint or digest!=a.send:raise ValueError('先用目标地址预览，核对计划摘要')
    if getattr(a,'resume',False):
        out=Path(a.out).expanduser()
        if not out.is_dir() or out.is_symlink() or any(p.is_symlink() or not p.is_file() or p.stat().st_nlink!=1 for p in out.iterdir()):
            raise ValueError('需要本机原始独立批次目录')
        plan_file=out/'plan.json'
        if not plan_file.is_file() or json.loads(plan_file.read_text())!=info:raise ValueError('续跑计划发生变化，已停止。')
    elif Path(a.out).expanduser().exists():raise ValueError('输出目录已存在，请选择新目录')
    try:secret=context_key or credential(a.credential,a.endpoint)
    except AccessUnavailable:raise
    except CredentialError as exc:return early_stop('credential_required',str(exc),5,len(jobs))
    if info.get('catalog'):
        a.catalog_at=datetime.now().astimezone().isoformat()
        result=catalogue(a.endpoint,secret,a.model,len(jobs))
        a.catalog_result=result
        if isinstance(result,int):return result
    return execute(a,jobs,info,secret)


def import_connection(a,window):
    label='仅在这里粘贴完整的 New API 连接 JSON，不会保存密钥。'
    if a.credential not in ('dialog','auto','prompt','browser'):
        raise CredentialError('引导导入仅支持本机隐藏窗口或交互终端。')
    if window and a.credential=='prompt':raise CredentialError('需要交互终端。')
    if window:raw=(browser_dialog if window=='browser' else dialog)('secret',label)
    else:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error',getpass.GetPassWarning)
                raw=getpass.getpass(label+' ')
        except (OSError,EOFError,getpass.GetPassWarning):
            raise CredentialError('本机隐藏输入不可用。') from None
    target,secret=parse_connection(raw,a.api,a.endpoint)
    if ask('confirm','即将向以下地址发送密钥以获取模型目录，请核对站点。\n'+models_url(target)+
           '\n后续推理目标为 '+target+('。' if window else '。终端请输入 yes。'),window=window)!='yes':
        raise Cancelled()
    return target,secret


def interactive(a,context_key=None):
    window=a.credential=='dialog' or not sys.stdin.isatty()
    if a.credential=='browser':window='browser'
    elif window and a.credential not in ('dialog','prompt'):window=doctor.choose_window()
    importing=getattr(a,'connection',False)
    if not a.endpoint and not importing:
        if os.environ.get('MODEL_AUDIT_API_KEY') or a.credential=='env':
            raise CredentialError('注入凭证必须同时绑定目标地址。')
        a.endpoint=normalize(ask('address','只填写 HTTPS API 地址，请勿在此输入 Key。',window=window),getattr(a,'api',None))
    if a.model:model_ids(a.model)
    stages_for_suite(a.stages)
    if Path(a.out).expanduser().exists():raise ValueError('输出目录已存在，请选择新目录')
    if a.credential=='auto' and window and 'MODEL_AUDIT_API_KEY' not in os.environ:
        a.credential='browser' if window=='browser' else 'dialog'
    if context_key:
        secret=context_key
        if ask('confirm','已收到本次任务绑定的凭证。请确认目录地址及推理目标。\n'+models_url(a.endpoint)+
               '\n'+a.endpoint+('' if window else '\n终端输入 yes。'),window=window)!='yes':raise Cancelled()
    elif importing:
        a.endpoint,secret=import_connection(a,window)
    else:
        secret=credential(a.credential,a.endpoint)
    a.catalog_at=datetime.now().astimezone().isoformat()
    models=catalogue(a.endpoint,secret,a.model,manual=True)
    a.catalog_result=models
    if isinstance(models,int):return models
    if models is None:
        a.check_model=False
        print('该接口不支持模型目录，型号未核验。')
        if not a.model:
            a.model=ask('model','模型目录不可用，仅填写已经确认的完整模型 ID。不确定请取消。',window=window)
            model_ids(a.model)
    elif not a.model:
        a.model=ask('select','从该地址的目录选择测试型号',models,window)
        if not set(model_ids(a.model))<=set(models):return early_stop('model_not_listed','所选型号不在目录中，已停止。',6)
    if secret in a.model or secret in a.endpoint:raise CredentialError('凭证与目标信息重叠。')
    jobs,info,digest=suite_plan(a)
    digest=response_policy(a,info)
    explain(jobs,info,digest)
    label=(f"目标 {a.endpoint}\n型号 {a.model}\n执行 "+', '.join(dict.fromkeys(m['stage'] for m,_ in jobs))+
           f"\n最多 {len(jobs)} 笔，输入 {info['input_bytes']} 字节，合计输出上限 {info['output_cap']} tokens。"
           "\n服务方可能收费。确认运行？")
    label+='\n响应原文仅本机私有保存，可能含敏感内容。' if info['save_responses'] else '\n原文保存已关闭。'
    if info.get('probe_count'):label+='\n首题各测一次，均触顶且无最终答案时暂停余题。'
    if not window:label+="终端请键入 yes。"
    if info.get('profiles'):
        label+='\n短题阶段有完整交付后继续同型号公开题，缺额不补。\n'+'\n'.join(profile_line(m,p) for m,p in info['profiles'].items())
    elif info.get('sampling'):
        dist=info['sampling']
        label+=f"\n公共参考 {dist.get('anchor') or ','.join(dist.get('models') or dist.get('paired') or [])}，每型号选取 {dist['requested']-dist['shortfall']} 题，缺 {dist['shortfall']} 题。"
    budgets=list(budget_lines(jobs))
    if budgets:
        label+='\n公开上限未知，以下仅为历史有效回答覆盖情况。\n'+'\n'.join(budgets[:4])
        if len(budgets)>4:label+=f"\n另有 {len(budgets)-4} 条，完整条件见计划。"
    if models is None:label='模型目录不可用，以下指定型号未经核验。\n'+label
    if info['skipped_stages'] and not info.get('profiles'):label='已跳过缺少同型号题的 public。\n'+label
    if ask('confirm',label,window=window)!='yes':raise Cancelled()
    return execute(a,jobs,info,secret)


def execute(a,jobs,info,secret):
    if secret in json.dumps(jobs,ensure_ascii=False) or secret in json.dumps(info,ensure_ascii=False):
        return early_stop('credential_required','凭证与计划内容重叠，拒绝发送或写出。',5,len(jobs))
    if checkpoint.versions(BANK,getattr(a,'evidence',None))!=info['versions']:
        raise ValueError('执行器或输入已变化，停止发送。')
    resume=getattr(a,'resume',False)
    out=Path(a.out).expanduser().resolve() if resume else newdir(a.out)
    batch=checkpoint.digest(info)
    with checkpoint.locked(out):
        if resume:
            rows=checkpoint.restore(out,info,getattr(a,'skip_uncertain',False))
        else:
            checkpoint.save(out/'plan.json',info)
            checkpoint.mark(out,batch,0)
            rows=[]
        if info.get('followup'):adaptive.reserve(a,info,out)
        if getattr(a,'catalog_result',None):
            names=[name for name in a.catalog_result if valid_model(name) and secret not in name]
            path=out/'catalogue.json'
            snapshots=json.loads(path.read_text()).get('queries',[]) if path.exists() else []
            snapshot=dict(at=a.catalog_at,models=names)
            checkpoint.save(path,snapshot|dict(queries=snapshots+[snapshot]))
        return run_remaining(a,out,jobs,info,secret,rows,batch)


def run_remaining(a,out,jobs,info,secret,rows,batch):
    offset=len(rows)
    pending_control=bool(rows and rows[-1].get('action')=='paired_control')
    reason='finished'
    code=0
    def deadline(sig,frame):raise TimeoutError()
    try:
        for i,(meta,body) in enumerate(jobs[offset:],offset):
            if meta.get('conditional_protocol') and (not rows or rows[-1].get('action')!='protocol_fallback'
                                                    or not protocol_fallback_evidence(rows[-1])):
                break
            if i==info.get('probe_count') and any(r.get('verdict')=='unknown' for r in rows):
                reason='budget_probe_unknown'
                code=3
                break
            if i==info.get('probe_count') and all(
                    r.get('verdict') in ('length_empty','length_partial') and
                    not (r.get('task')==four.TASK and four.FINAL.search(r.get('visible_text',''))) for r in rows):
                reason='budget_probe_exhausted'
                code=3
                break
            if info.get('profiles') and i and jobs[i-1][0]['stage']!=meta['stage']:
                previous=jobs[i-1][0]
                if previous['requested_model']==body['model'] and previous['stage'] in ('quick','speed'):
                    group=[r for r in rows if r['model']==body['model'] and r['stage']==previous['stage']]
                    if not any(r.get('verdict')=='complete' for r in group):
                        reason=previous['stage']+'_no_delivery'
                        code=3
                        break
            if rows:time.sleep(a.interval)
            if sha(json.dumps(body,ensure_ascii=False,separators=(',',':')).encode())!=meta['request_sha']:
                raise ValueError('请求体已变化，拒绝发送。')
            checkpoint.mark(out,batch,i,meta)
            before=time.monotonic()
            try:
                if hasattr(signal,'SIGALRM'):
                    signal.signal(signal.SIGALRM,deadline)
                    signal.alarm(a.timeout)
                options={'retry_tls':True} if meta.get('retry_tls') else {}
                if info.get('save_responses',True):options['recording']=out/f'response-{i+1:04d}.bin'
                data=request(meta.get('dispatch_endpoint',a.endpoint),body,secret,a.timeout,**options)
            except (KeyboardInterrupt,TimeoutError) as err:
                data=dict(endpoint=a.endpoint,model=a.model,sec=round(time.monotonic()-before,4),verdict='cancelled'if isinstance(err,KeyboardInterrupt)else 'timeout')
            finally:
                if hasattr(signal,'SIGALRM'):signal.alarm(0)
            versions=info['versions']
            r=meta|data|dict(batch=batch,executor=versions['executor'],bank_sha=sha(json.dumps(versions['bank'],sort_keys=True)))
            r['model']=body['model']
            try:grade(r,body)
            except (KeyError,IndexError,TypeError,StopIteration,ValueError):
                r.update(grade='review',notes='自动判分缺少依据')
            upcoming=jobs[i+1][0] if i+1<len(jobs) else None
            r.update(decide(r,upcoming,pending_control))
            if upcoming and upcoming.get('conditional_protocol') and protocol_fallback_evidence(r):
                r.update(action='protocol_fallback',next_step='执行计划内的同题备用协议对照。')
            if pending_control and r['action'] in ('continue','continue_item'):
                r.update(action='stop',next_step='配对对照已完成，检查两笔协议差异后再决定是否继续。')
            if r.get('svg_valid'):
                # Keep model output as inert text. Inspect in an isolated renderer.
                r['art']=r['id']+'.svg.txt'
                (out/r['art']).write_text(passive_svg(r['visible_text']))
            checkpoint.append(out,r,i+1)
            rows.append(r)
            print(json.dumps({k:r.get(k) for k in ('id','status','verdict','sec','category','action','cause','next_step','retry_after_s')}, ensure_ascii=False),flush=True)
            pending_control=r['action']=='paired_control'
            if r['action'] in ('stop','cooldown'):
                reason=r['category'] if r['verdict']!='complete' else 'control_finished'
                code=130 if reason=='cancelled' else 4 if r['action']=='cooldown' else 3
                break
    except KeyboardInterrupt:
        reason='cancelled'
        code=130
    except Exception:
        code=3
        reason='interrupted'
        raise
    finally:
        secret=None
        decision=dict(reason=reason,exit_code=code,attempted=len(rows),skipped=len(jobs)-len(rows),
                      output=str(out),model_list_match=bool(info.get('catalog')),skipped_stages=info.get('skipped_stages',[]),
                      stopped=bool(code),automatic_retry=False,
                      tls_reconnects=sum(len(r.get('handshake_failures',[])) for r in rows))
        if rows:
            decision.update({k:rows[-1].get(k) for k in ('cause','action','next_step','retry_after_s')})
        if info.get('profiles'):
            decision['assessment']=list(progression(rows,info['profiles']))
            if reason.endswith('_no_delivery'):
                decision.update(action='stop',cause='上一短题阶段无完整交付',next_step='先核对截断、协议和预算，后续阶段未发出。')
        if reason=='budget_probe_unknown':
            decision.update(action='stop',cause='预检缺少回执',next_step='核实在途请求，禁止自动补发。')
        if reason=='budget_probe_exhausted':
            decision.update(action='stop',cause='首题所有型号均触顶且无最终答案',
                            next_step='暂停余题，不自动重发或扩费。另获授权后按单变量复核输出上限。')
        if reason=='interrupted':decision.update(action='stop',next_step='执行中断，核对检查点后再决定是否续跑。')
        if code==130:
            decision.update(action='stop',next_step='用户中止，无自动重试。')
        decision.update(batch=batch,previous=offset,attempted_now=len(rows)-offset,
                        item_failures=sum(r.get('action')=='continue_item' for r in rows))
        if info.get('profiles'):
            decision['scoring_scope']='见 assessment，短题、区分题、留出棋局和独立首猜分开判定'
            if not code:decision['next_step']='按型号查看 assessment 和 conditions.csv，核对未交付与公开基线。'
        else:
            decision.update(scoring(rows))
            public=[r for r in rows if r.get('task') in (four.TASK,'Word Art')]
            if public:decision['public_scoring']=scoring(public)
        if not code:
            decision['discovery']=[dict(model=model,**adaptive.guidance([r for r in rows if r['model']==model]))
                                   for model in sorted({r['model'] for r in rows})]
        decision['unattempted']=[m['id'] for m,_ in jobs[len(rows):]]
        if any(m.get('conditional_protocol') for m,_ in jobs):
            decision['protocol_fallback']=dict(attempted=any(r.get('conditional_protocol') for r in rows),
                                               primary_status=rows[0].get('status') if rows else None)
        checkpoint.save(out/'decision.json',decision)
        if rows:write(out,rows,'模型渠道实测 · '+a.stage)
        print(json.dumps(decision,ensure_ascii=False),flush=True)
    return code

def main():
    global BANK
    os.umask(0o077)
    p=SafeParser(description='模型渠道质量审查，默认离线')
    sub=p.add_subparsers(dest='cmd',required=True)
    doctor.register(sub)
    replay=sub.add_parser('replay',help='仅本机复核原文完整性和解析一致性')
    replay.add_argument('--from-run',type=Path,required=True)
    inv=sub.add_parser('inventory')
    inv.add_argument('--out',required=True)
    c=sub.add_parser('find');c.add_argument('word',nargs='?',default='');c.add_argument('--limit',type=int,default=50)
    h=sub.add_parser('show');h.add_argument('case');h.add_argument('--full',action='store_true')
    r=sub.add_parser('offline');r.add_argument('--out',required=True);r.add_argument('--input',type=Path,required=True,action='append');r.add_argument('--prefix',default='')
    listing=sub.add_parser('models')
    listing.add_argument('--endpoint')
    listing.add_argument('--family',help='只返回 ID 匹配的模型家族，例如 claude 或 gemini')
    listing.add_argument('--credential',choices=SOURCES,default='auto')
    guided=sub.add_parser('start')
    guided.add_argument('--stages')
    guided.add_argument('--cap',type=int)
    guided.add_argument('--ids')
    guided.add_argument('--timeout',type=int,default=210)
    guided.add_argument('--model')
    guided.add_argument('--endpoint')
    guided.add_argument('--credential',choices=SOURCES,default='auto')
    guided.add_argument('--connection',action='store_true',help='通过本机隐藏输入导入 New API 连接，不接受命令行密钥')
    guided.add_argument('--out')
    guided.set_defaults(stage='suite',ids=None,repeat=1,mode='auto',cap=None,effort='auto',
                        no_usage=False,interval=2,timeout=210,check_model=True)
    for name in ['plan','live']:
        cp=sub.add_parser(name)
        cp.add_argument('stage',choices=STAGES+('suite',));cp.add_argument('--model')
        cp.add_argument('--stages')
        cp.add_argument('--from-run',type=Path,help='上一轮已完成的本地批次')
        cp.add_argument('--candidates',type=Path,help='已核对的公开逐题 JSONL')
        cp.add_argument('--budget-requests',type=int,help='含首轮的累计模型请求上限')
        cp.add_argument('--budget-output',type=int,help='含首轮的累计输出 token 预留')
        cp.add_argument('--budget-input-bytes',type=int,help='含首轮的累计请求体字节上限')
        cp.add_argument('--check-model',action='store_true')
        cp.add_argument('--fallback-api',choices=tuple(ROUTES),help='quick 首笔被明确拒绝时切协议复测一次')
        cp.add_argument('--fallback-endpoint',help='备用地址，默认按同站点和版本推导')
        cp.add_argument('--endpoint');cp.add_argument('--ids');cp.add_argument('--repeat',type=int,default=1)
        cp.add_argument('--cap',type=int);cp.add_argument('--effort',choices=['auto','default','low','medium','high'],default='auto')
        cp.add_argument('--mode',choices=['auto','SSE','JSON'],default='auto')
        axis=cp.add_mutually_exclusive_group()
        axis.add_argument('--caps',help='同题仅变更上限，如 1024,8192')
        axis.add_argument('--efforts',help='同题仅变更推理档位，如 low,medium,high')
        cp.add_argument('--adaptive',action='store_true',help='显式选择已确认兼容的 Messages 自适应思考参数')
        cp.add_argument('--retry-tls',action='store_true',help='仅对发送前意外断开的 TLS 握手重连一次')
        cp.add_argument('--no-usage',action='store_true')
        cp.add_argument('--interval',type=float,default=2)
        cp.add_argument('--timeout',type=int,default=210)
        if name=='live':
            cp.add_argument('--resume',action='store_true',help='只运行相同批次未发出的请求')
            cp.add_argument('--skip-uncertain',action='store_true',help='确认跳过无回执的在途请求')
            cp.add_argument('--send',required=True)
            cp.add_argument('--out',required=True)
            cp.add_argument('--credential',choices=SOURCES,default='auto')
    for name in ['find','show','plan','live','inventory']:
        sub.choices[name].add_argument('--bank',type=Path)
    for command in ('start','models','plan','live'):
        sub.choices[command].add_argument('--api',choices=tuple(ROUTES))
        sub.choices[command].add_argument('--context-stdin',action='store_true',help='接收运行器通过安全管道传入的单条任务 JSON')
    for name in ('start','plan','live','inventory'):
        cmd=sub.choices[name]
        if name!='inventory':
            cmd.add_argument('--public-reference',action='append',help='原请求型号=公开型号，仅用于分阶段选题，可重复指定')
            cmd.add_argument('--budget-probe',action='store_true',help='同题先各一笔，均触顶且无答案时停止')
            cmd.add_argument('--mirror-pairs',action='store_true',help='保留镜像一致性对照，不计为独立局面')
            cmd.add_argument('--no-raw',action='store_true',help='禁用本机私有响应原文，无法重放')
            cmd.add_argument('--speed-repeat',type=int,choices=range(1,11),default=1)
            cmd.add_argument('--extra-svg',action='store_true')
        if name!='inventory':cmd.add_argument('--paired',action='store_true',help='多型号四子棋按完整题面取稳定命中的交集')
        if name!='inventory':
            cmd.add_argument('--public-cap',type=int,help='分阶段审查的单笔公开题输出上限，不改变短题和 SVG')
            cmd.add_argument('--holdouts',type=int,help='在 --sample 公开题总数内指定留出题数')
            cmd.add_argument('--min-gap-pp',type=int,help='目标高于对照平均命中率的最低百分点差，默认 20')
            cmd.add_argument('--timeline',type=Path,help='由 recency.py 生成的公开对局日期索引')
            cmd.add_argument('--as-of',help='核对截至日，UTC YYYY-MM-DD')
            cmd.add_argument('--window-days',type=int,help='相邻窗口各自的长度，默认 30 天')
            cmd.add_argument('--directional',action='store_true',help='按 A 强、B 强和双方稳定三组取同题，不跨组补齐')
            cmd.add_argument('--low-cost',action='store_true',help='按公开输入输出和耗时 P90 取低成本区分题')
        cmd.add_argument('--contrast-only',action='store_true',help='只选参考与对照均有重复观测的区分题，缺额不补')
        cmd.add_argument('--panel',choices=('main','reserve')+panels.ALL)
        cmd.add_argument('--single-gold',action='store_true',help='区分题只取唯一最优列')
        cmd.add_argument('--fit-budget',action='store_true',help='区分题仅选历史有效作答均在当前预算内的局面')
        cmd.add_argument('--reference')
        cmd.add_argument('--baseline')
        cmd.add_argument('--sample',type=int,default=None,help='每型号公开题总数，常规分阶段默认 5，独立公开题默认 3')
        cmd.add_argument('--with-challenge',action='store_true')
        cmd.add_argument('--evidence',type=Path)
        cmd.add_argument('--stratify',action='store_true',help='显式题库也按公开原答分层')
    a=p.parse_args()
    if a.cmd=='replay':
        from recording import replay
        try:records=replay(a.from_run.expanduser())
        except (KeyError,ValueError,OSError,TypeError,AttributeError):
            raise ValueError('原文、回执或权限异常，无法重放。') from None
        print(json.dumps(dict(records=records,attempted=0),ensure_ascii=False))
        return 0 if all(r['match'] for r in records) else 3
    if getattr(a,'public_reference',None) and a.stage!='suite':raise ValueError('公开型号映射仅用于 suite。')
    if a.cmd in ('plan','live'):
        if (a.fallback_api and a.stage!='quick') or (a.fallback_endpoint and not a.fallback_api):
            raise ValueError('备用协议参数仅用于 quick 且需要 --fallback-api。')
        if a.stage=='followup':
            if (a.bank or a.ids or a.check_model or a.repeat!=1 or a.caps or a.efforts or a.timeline or a.retry_tls
                    or a.reference or a.evidence or a.panel or a.stratify or a.with_challenge or a.fit_budget or a.single_gold):
                raise ValueError('追加验证只接受原批次及公开候选，不混用其他题库、实验或重试。')
        elif any(v is not None for v in (a.from_run,a.candidates,a.budget_requests,a.budget_output,a.budget_input_bytes)):
            raise ValueError('追加验证参数只适用于 followup。')
    if a.cmd in ('plan','live') and a.stage=='suite' and (a.caps is not None or a.efforts is not None):
        raise ValueError('上限或档位实验请使用单阶段 public 或 recheck。')
    if a.cmd=='doctor':return doctor.run(a,task_context,credential)
    if a.cmd=='inventory' and a.sample is None:a.sample=3
    if getattr(a,'budget_probe',False) and a.stage!='suite':raise ValueError('预算预检需要多型号 suite。')
    if getattr(a,'mirror_pairs',False) and a.panel not in ('standard-four','study-four'):
        raise ValueError('镜像对照需使用 standard-four 或 study-four。')
    if getattr(a,'directional',False) or getattr(a,'low_cost',False):
        if a.ids:raise ValueError('自动排序不能与自选题混用。')
        if a.panel!='contrast-four':raise ValueError('方向和成本筛选仅适用于 contrast-four。')
        if a.directional and a.stage!='suite':raise ValueError('双向对照请用 suite。')
    if getattr(a,'paired',False) and a.stage!='suite':raise ValueError('多型号同题复核请选择 suite。')
    if getattr(a,'skip_uncertain',False) and not a.resume:raise ValueError('仅续跑可确认跳过未知请求')
    BANK=a.bank.expanduser().resolve() if getattr(a,'bank',None) else None
    if getattr(a,'panel',None) in panels.ALL:
        if a.cmd=='inventory' or a.stage not in ('suite','public') or BANK or a.reference or a.evidence or a.with_challenge or a.stratify:
            raise ValueError('扩展题库仅接受 public 或 suite public。不可替换样本或参考型号。')
        if a.panel in panels.STUDIES and (a.effort not in ('auto','default') or getattr(a,'efforts',None)):
            raise ValueError('本组仅验证默认档位。')
        if a.panel in panels.STUDIES and a.timeline:raise ValueError('本组没有日期索引，不能声明近期结果。')
        if a.panel not in ('contrast-four','standard-four','study-four') and (a.ids or a.baseline or a.contrast_only or a.single_gold or a.fit_budget):
            raise ValueError('留出集不能按结果、预算或对照筛选。')
        if a.baseline and not valid_model(a.baseline):raise ValueError('无效对照型号。')
    elif getattr(a,'fit_budget',False) or getattr(a,'single_gold',False):
        raise ValueError('这两个筛选参数仅适用于 contrast-four。')
    if getattr(a,'contrast_only',False):
        if a.with_challenge or getattr(a,'ids',None) or BANK and not a.stratify:
            raise ValueError('仅区分题不能与挑战、自选题号或未分层的外部库混用。')
        if a.cmd!='inventory' and a.stage not in ('suite','public','protocol'):
            raise ValueError('仅区分题需使用公开题阶段。')
    if a.cmd in ('models','start','plan','live'):
        context_key=task_context(a)
        if getattr(a,'connection',False):
            if 'MODEL_AUDIT_API_KEY' in os.environ:raise CredentialError('导入连接时请勿同时注入另一个凭证。')
            address=a.endpoint
        else:address=a.endpoint or os.environ.get('MODEL_AUDIT_ENDPOINT')
        a.endpoint=normalize(address,a.api,catalogue_only=a.cmd=='models') if address else None
        if a.cmd=='models':
            if not a.endpoint:raise ValueError('请提供模型 API 的 HTTPS 地址')
            family=a.family.lower() if a.family is not None else None
            if family is not None and not re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,47}',family):
                raise ValueError('模型家族应为名称，例如 claude 或 gemini。')
            key=context_key or credential(a.credential,a.endpoint,catalogue_only=True)
            result=catalogue(a.endpoint,key)
            if isinstance(result,int):return result
            total=len(result)
            if family is not None:
                terms=('anthropic','claude') if family in ('anthropic','claude') else (family,)
                pattern=re.compile(r'(?<![a-z0-9])(?:'+'|'.join(map(re.escape,terms))+r')(?![a-z])',re.I)
                result=[name for name in result if pattern.search(name)]
            report=dict(models=result,attempted=0,catalog_requests=1,total_models=total)
            if family is not None:
                report.update(family=family,matched=len(result))
            print(json.dumps(report,ensure_ascii=False))
            return 0
        if not getattr(a,'connection',False) and not a.model and os.environ.get('MODEL_AUDIT_MODEL'):
            binding=os.environ.get('MODEL_AUDIT_ENDPOINT')
            if binding and normalize(binding,a.api)==a.endpoint:a.model=os.environ['MODEL_AUDIT_MODEL']
        if a.stage=='suite' and a.stages is None:a.stages='public' if a.contrast_only or a.panel in panels.ALL else DEFAULT_STAGES
        if any(v is not None for v in (a.public_cap,a.holdouts,a.min_gap_pp)):
            if a.stage!='suite' or not progressive(a):
                raise ValueError('分阶段参数要求 suite 含 quick 后接 public，且不另选面板或对照。')
        if a.stage!='followup' and (a.timeline is not None or a.as_of is not None or a.window_days is not None):
            if not a.timeline or not a.as_of:raise ValueError('日期核对必须同时指定 --timeline 和 --as-of。')
            if not (a.panel in panels.ALL or a.stage=='suite' and progressive(a)):
                raise ValueError('日期核对仅支持分阶段 suite 或扩展面板。')
            a.windows=recency.Windows(a.timeline,a.as_of,a.window_days if a.window_days is not None else 30)
        if a.sample is None:
            a.sample=len(a.ids.split(',')) if a.ids else 5 if a.stage=='suite' and progressive(a) else 3
        if a.stage!='suite' and a.speed_repeat!=1:raise ValueError('单独测速请使用 --repeat')
        if a.extra_svg and a.stage not in ('suite','svg'):raise ValueError('扩展绘图仅适用于 svg')
        if a.cmd=='start':
            if not a.out:a.out=Path.home()/'model-audits'/datetime.now().strftime('run-%Y%m%d-%H%M%S-%f')
            return interactive(a,context_key)
        if not a.model:raise ValueError('需要准确型号，可先用 models 查询或通过 start 选择')
        if (a.stages is not None)!=(a.stage=='suite'):raise ValueError('仅 suite 可指定 --stages')
    if getattr(a,'panel',None) and a.cmd!='inventory' and a.stage not in ('public','protocol','suite'):raise ValueError('分集仅适用于公开题')
    if a.cmd=='inventory':
        rows=list(selection.inventory(selected_catalog(a),selection.evidence(a.evidence),a.baseline,a.reference,a.sample,a.with_challenge,a.contrast_only))
        if not rows:raise ValueError('缺少该参考型号的公开题')
        dest=newdir(a.out)/'inventory.csv'
        columns=list(dict.fromkeys(k for row in rows for k in row))
        csvfile(dest,rows,columns)
        if not BANK:csvfile(dest.with_name('observations.csv'),list(selection.observation_counts(selected_catalog(a))))
        print(dest,len(rows),'题，各参考型号独立筛选，合计入选',sum(v['selected'] for v in rows))
    elif a.cmd=='find':
        recs=[v for v in catalog().values() if a.word.casefold()in json.dumps(v,ensure_ascii=False).casefold()]
        for v in recs[:a.limit]:print(v['id'],v.get('public_model') or v.get('model','—'),v['stage'],v['task'],v.get('source_id',''),v.get('url')or'本地自拟')
        print(len(recs),'entries',BANK/'catalog.json' if BANK else '内置 Kaggle 快照')
    elif a.cmd=='show':
        v=catalog()[a.case]
        print(json.dumps(v,ensure_ascii=False,indent=2))
        text=json.dumps(messages(v),ensure_ascii=False,indent=2)
        print(text if a.full else text[:1600])
    elif a.cmd=='offline':
        rows=[]
        for index,source in enumerate(a.input,1):
            for row in readlog(source):
                row['cohort']=str(row.get('cohort') or '')+' / input-'+str(index)
                rows.append(row)
        rows=[x for x in rows if x['id'].startswith(a.prefix)]
        if not rows:raise ValueError('未找到样本')
        out=newdir(a.out)
        write(out,rows,'本地数据复核 · 无模型调用')
        print(out/'report.html',len(rows),'笔')
    else:
        jobs,info,digest=suite_plan(a) if a.stage=='suite' else plan(a)
        digest=response_policy(a,info)
        if a.cmd=='live':return live(a,jobs,info,digest,context_key)
        explain(jobs,info,digest)
if __name__=='__main__':
    try:sys.exit(main())
    except AccessUnavailable:sys.exit(early_stop('input_unavailable',doctor.PERMISSION_STEP,7,
                                                 action='request_host_permission',permission='local_input'))
    except CredentialError as exc:sys.exit(early_stop('credential_required',str(exc)))
    except (Cancelled,KeyboardInterrupt):sys.exit(early_stop('cancelled','用户已取消，未发送测试请求。',130))
    except (KeyError,ValueError,FileExistsError) as exc:sys.exit(redact(str(exc)))

