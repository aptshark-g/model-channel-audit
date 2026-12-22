"""Offline by default. Requires an exact dry-run digest, HTTPS destination and a fresh credential for live mode."""
import argparse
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
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

from report import ROOT,write
from diagnosis import decide
from transport import request,sha,redact

STAGES=('quick','speed','public','svg','history','roles','dialog','protocol','document','memory','mrcr','survey','recheck')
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
    return items

def select(stage,model):
    fixed={'quick':['CALC','ORDER'],'speed':['CALC','ORDER','COPY-64'],'svg':['P1','P2','P3','U1']}
    if stage in fixed:return fixed[stage]
    if stage=='protocol' and any(v['stage']=='public'for v in catalog().values()):return [k for k,v in catalog().items()if v['stage']=='public']
    if stage=='recheck':raise ValueError('复核需指定 --ids')
    items=[key for key,v in catalog().items()if v['stage']==stage or (v.get('stage')=='long' and v.get('task')=={'document':'AA-LCR','memory':'LongMemEval-S','mrcr':'MRCR-8'}.get(stage))]
    if not items:raise ValueError('未找到该阶段题目，先用 prepare.py 创建对应 --bank')
    return items

def plan(a):
    lib=local() if a.stage in ('quick','speed','svg') else catalog()
    if a.stage=='speed':
        text=' '.join(f'{i:03d}-check' for i in range(1,65))
        lib['COPY-64']=dict(task='固定抄写',target=text,mode='SSE',evidence='本地合成输出速度题')
    chosen=a.ids.split(',') if a.ids else select(a.stage,a.model)
    if not BANK and not a.ids and a.stage in ('public','protocol'):
        # Default to a small, same-model sample with distinct episodes.
        eligible=[lib[k] for k in chosen if model_match(a.model,lib[k]['public_model'])]
        eligible.sort(key=lambda v:(v['task']!='Word Art',v.get('round',1),v.get('role')=='guess',-int(v['source_id'])))
        episodes={}
        for v in eligible:episodes.setdefault(v['source_id'],v['id'])
        chosen=list(episodes.values())[:3]
        if not chosen:raise ValueError('没有同型号内置对照。用 find 查题，经确认后指定 --ids 跨型号对比，或提供 --bank。其他阶段可独立执行。')
    if a.cap is not None and not 1<=a.cap<=131072:raise ValueError('输出上限不合法')
    if not 1<=a.repeat<=10 or not 1<=a.timeout<=1800 or not 0<=a.interval<=600:raise ValueError('检查重复次数、间隔和超时')
    if not re.fullmatch('[a-zA-Z0-9._:/@-]{1,150}',a.model) or redact(a.model)!=a.model:raise ValueError('型号无效')
    if a.endpoint:
        u=urlsplit(a.endpoint)
        if u.scheme!='https' or not u.hostname or u.username is not None or u.query or u.fragment or not u.path.endswith('/chat/completions') or redact(a.endpoint)!=a.endpoint:raise ValueError('请传入明确的 HTTPS Chat Completions 地址')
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
        for case in chosen:
            v=lib[case].copy()
            if a.ids and a.stage!='recheck' and case not in select(a.stage,a.model):raise ValueError('题号不属于指定阶段')
            if v.get('mode')=='native':raise ValueError('原生协议旧样本仅供离线参考')
            msgs=[dict(role='user',content='逐字复制以下单行，不要引号和解释。\n'+v['target'])] if case=='COPY-64' else messages(v)
            mode=v.get('mode','SSE') if a.mode=='auto' else a.mode
            if mode not in ('SSE','JSON'):raise ValueError('仅支持 SSE/JSON')
            limit=a.cap or (1024 if a.stage in ('quick','speed') else 16384 if a.stage=='svg' else v.get('cap') or 8192)
            if type(limit)is not int or not 1<=limit<=131072:raise ValueError('输出上限不合法')
            effort=a.effort if a.effort!='auto' else v.get('effort','default')
            if effort not in ('default','high','medium','low'):raise ValueError('无效档位')
            variants=[(mode,msgs,v.get('variant',''))]
            if a.stage in ('speed','protocol') and not v.get('variant','').endswith(('-S','-J')):
                variants=[(x,msgs,x) for x in (['JSON','SSE']if rep%2 else ['SSE','JSON'])]
                v['pair']=case
            if a.stage=='dialog':
                v['pair']=case
                variants=[(mode,[dict(role='user',content='\n'.join(x['role']+' '+x['content'] for x in msgs))],'flat'),(mode,msgs,'roles')]
            for protocol,bodymsgs,variant in variants:
                body=dict(model=a.model,messages=bodymsgs,max_tokens=limit,stream=protocol=='SSE')
                if body['stream'] and not a.no_usage:body['stream_options']={'include_usage':True}
                if effort!='default':body['reasoning_effort']=effort
                packed=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
                meta={k:v[k] for k in ['url','locator','reference_sha','task','public_model','public_s','public_ct','public_rt','public_pt','public_answer','public_action','public_first','public_total','public_finish','game_version','module_version','round','role','target','pair','source_id','rubric','evidence']if k in v}
                if not BANK and 'public_model' in v:
                    meta['reference_scope']='内置同型号公开对局，参数另核' if model_match(a.model,v['public_model']) else '指定题号跨型号参考，不可归因为同型号退化'
                meta.update(case=case,id=f'{len(jobs)+1:03d}-{case}',stage=a.stage,repeat=rep,variant=variant,mode=protocol,
                       cap=limit,effort=effort,include_usage='stream_options'in body,nmsg=len(bodymsgs),input_chars=sum(len(m['content']) for m in bodymsgs),
                       payload=sha(json.dumps(bodymsgs,ensure_ascii=False,separators=(',',':'))),request_sha=sha(packed),
                       historical_pt=v.get('pt',v.get('public_pt')) if v.get('variant') not in ('N','M') else v.get('pt'),bytes_in=len(packed))
                jobs.append((meta,body))
    if not jobs or len(jobs)>100:raise ValueError('单批 1–100 笔，请分批')
    info=dict(endpoint=a.endpoint,model=a.model,stage=a.stage,timeout=a.timeout,interval=a.interval,
              attempts=len(jobs),input_bytes=sum(v['bytes_in'] for v,_ in jobs),output_cap=sum(v['cap']for v,_ in jobs),
              items=[v for v,_ in jobs])
    fingerprint=sha(json.dumps(info,sort_keys=True,ensure_ascii=False))[:20]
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
    if task in ('计算','倒序','固定抄写'):
        r['grade']='correct' if text==target else 'wrong'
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
        query=body['messages'][ix]['content']
        answers=[n['content']for m,n in zip(body['messages'],body['messages'][1:]) if m['role']=='user' and m['content']==query and n['role']=='assistant']
        prefix=gold['prefix']
        sim=lambda a:round(difflib.SequenceMatcher(None,text.removeprefix(prefix),a.removeprefix(prefix)).ratio(),6)
        scores=[sim(prefix+v) for v in answers]
        r.update(grade='correct'if text==target else 'wrong',similarity=sim(target) if text.startswith(prefix) else 0,
                 retrieved_turn=scores.index(max(scores))+1 if scores else None,requested_turn=gold['ask_ordinal'],prefix_ok=text.startswith(prefix))
    elif task in ('SVG','Pelican SVG'):
        svg=passive_svg(text)
        r.update(svg_valid=bool(svg),svg_bytes=len(svg.encode()) if svg else None,grade='review',answer='待看图' if svg else '未通过静态 SVG 检查')
    else:r['grade']='review'

def explain(jobs,info,digest):
    print('目标',info['endpoint']or'未指定（仅预览）',info['model'],'阶段',info['stage'])
    for v,_ in jobs:
        print(v['id'],v.get('public_model',''),v.get('source_id',''),v['mode'],v['effort'],'消息',v['nmsg'],'字符',v['input_chars'],'历史输入 token',v.get('historical_pt')or'未知','输出上限',v['cap'])
    print('最多',len(jobs),'笔，合计输入字节',info['input_bytes'],'输出上限合计',info['output_cap'],'不代表实际费用')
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


class CredentialError(Exception):
    pass


def credential(source, endpoint):
    value=os.environ.pop('MODEL_AUDIT_API_KEY',None)
    bound=os.environ.pop('MODEL_AUDIT_ENDPOINT',None)
    if source=='auto':
        source='env' if value is not None else 'prompt'
    try:
        if source=='env':
            if bound!=endpoint or not value:
                raise CredentialError('需要运行器注入凭证及完全相符的目标地址。')
        elif source=='stdin':
            if not stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode):
                raise CredentialError('只允许受信密钥管理器的管道输入。')
            value=sys.stdin.buffer.readline(4098).rstrip(b'\r\n').decode('ascii')
        elif source=='prompt' and sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter('error',getpass.GetPassWarning)
                value=getpass.getpass('仅用于指定 HTTPS 地址的凭证（不保存） ')
        else:
            raise CredentialError('缺少安全凭证来源，请使用运行器秘密注入或本地隐藏输入。')
    except (OSError,EOFError,UnicodeError,getpass.GetPassWarning,AttributeError,ValueError):
        raise CredentialError('安全凭证输入不可用。') from None
    if not value or not re.fullmatch(r'[!-~]{1,4096}',value):
        raise CredentialError('凭证格式无效。')
    return value


def live(a,jobs,info,digest):
    if not a.endpoint or digest!=a.send:raise ValueError('先用完整地址预览，核对计划摘要')
    try:
        secret=credential(a.credential,a.endpoint)
        if secret in json.dumps(jobs,ensure_ascii=False) or secret in json.dumps(info,ensure_ascii=False):
            raise CredentialError('凭证与计划内容重叠，拒绝发送或写出。')
    except CredentialError as exc:
        print(json.dumps(dict(reason='credential_required',action='stop',exit_code=5,
              attempted=0,skipped=len(jobs),stopped=True,automatic_retry=False,
              next_step=str(exc)+' 禁止生成临时脚本、文件或伪终端。'),ensure_ascii=False))
        return 5
    out=newdir(a.out)
    (out/'plan.json').write_text(json.dumps(info,ensure_ascii=False,indent=2))
    rows=[]
    pending_control=False
    reason='finished'
    code=0
    def deadline(sig,frame):raise TimeoutError()
    try:
        for i,(meta,body) in enumerate(jobs):
            if rows:time.sleep(a.interval)
            before=time.monotonic()
            try:
                if hasattr(signal,'SIGALRM'):
                    signal.signal(signal.SIGALRM,deadline)
                    signal.alarm(a.timeout)
                data=request(a.endpoint,body,secret,a.timeout)
            except (KeyboardInterrupt,TimeoutError) as err:
                data=dict(endpoint=a.endpoint,model=a.model,sec=round(time.monotonic()-before,4),verdict='cancelled'if isinstance(err,KeyboardInterrupt)else 'timeout')
            finally:
                if hasattr(signal,'SIGALRM'):signal.alarm(0)
            r=meta|data
            try:grade(r,body)
            except (KeyError,IndexError,TypeError,StopIteration,ValueError):
                r.update(grade='review',notes='自动判分缺少依据')
            upcoming=jobs[i+1][0] if i+1<len(jobs) else None
            r.update(decide(r,upcoming,pending_control))
            if pending_control and r['action']=='continue':
                r.update(action='stop',next_step='配对对照已完成，检查两笔协议差异后再决定是否继续。')
            if r.get('svg_valid'):
                # Keep model output as inert text. Inspect in an isolated renderer.
                r['art']=r['id']+'.svg.txt'
                (out/r['art']).write_text(passive_svg(r['visible_text']))
            with (out/'results.jsonl').open('a',encoding='utf-8') as f:
                f.write(json.dumps(r,ensure_ascii=False)+'\n')
                f.flush()
                os.fsync(f.fileno())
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
    finally:
        secret=None
        decision=dict(reason=reason,exit_code=code,attempted=len(rows),skipped=len(jobs)-len(rows),
                      stopped=bool(code),automatic_retry=False)
        if rows:
            decision.update({k:rows[-1].get(k) for k in ('cause','action','next_step','retry_after_s')})
        if code==130:
            decision.update(action='stop',next_step='用户中止，无自动重试。')
        (out/'decision.json').write_text(json.dumps(decision,ensure_ascii=False,indent=2))
        if rows:write(out,rows,'模型渠道实测 · '+a.stage)
        print(json.dumps(decision,ensure_ascii=False),flush=True)
    return code

def main():
    global BANK
    os.umask(0o077)
    p=SafeParser(description='模型渠道质量审查，默认离线')
    sub=p.add_subparsers(dest='cmd',required=True)
    c=sub.add_parser('find');c.add_argument('word',nargs='?',default='');c.add_argument('--limit',type=int,default=50)
    h=sub.add_parser('show');h.add_argument('case');h.add_argument('--full',action='store_true')
    r=sub.add_parser('offline');r.add_argument('--out',required=True);r.add_argument('--input',type=Path,required=True,action='append');r.add_argument('--prefix',default='')
    for name in ['plan','live']:
        cp=sub.add_parser(name)
        cp.add_argument('stage',choices=STAGES);cp.add_argument('--model',required=True)
        cp.add_argument('--endpoint');cp.add_argument('--ids');cp.add_argument('--repeat',type=int,default=1)
        cp.add_argument('--cap',type=int);cp.add_argument('--effort',choices=['auto','default','low','medium','high'],default='auto')
        cp.add_argument('--mode',choices=['auto','SSE','JSON'],default='auto')
        cp.add_argument('--no-usage',action='store_true')
        cp.add_argument('--interval',type=float,default=2)
        cp.add_argument('--timeout',type=int,default=210)
        if name=='live':
            cp.add_argument('--send',required=True)
            cp.add_argument('--out',required=True)
            cp.add_argument('--credential',choices=('auto','prompt','env','stdin'),default='auto')
    for name in ['find','show','plan','live']:
        sub.choices[name].add_argument('--bank',type=Path)
    a=p.parse_args()
    BANK=a.bank.expanduser().resolve() if getattr(a,'bank',None) else None
    if a.cmd=='find':
        recs=[v for v in catalog().values() if a.word.casefold()in json.dumps(v,ensure_ascii=False).casefold()]
        for v in recs[:a.limit]:print(v['id'],v.get('public_model') or v.get('model','—'),v['stage'],v['task'],v.get('source_id',''),v.get('url')or'本地自拟')
        print(len(recs),'entries',BANK/'catalog.json' if BANK else '内置 Kaggle 快照')
    elif a.cmd=='show':
        v=catalog()[a.case]
        print(json.dumps(v,ensure_ascii=False,indent=2))
        text=json.dumps(messages(v),ensure_ascii=False,indent=2)
        print(text if a.full else text[:1600])
    elif a.cmd=='offline':
        rows=[r for source in a.input for r in readlog(source)]
        rows=[x for x in rows if x['id'].startswith(a.prefix)]
        if not rows:raise ValueError('未找到样本')
        out=newdir(a.out)
        write(out,rows,'本地数据复核 · 无模型调用')
        print(out/'report.html',len(rows),'笔')
    else:
        jobs,info,digest=plan(a)
        if a.cmd=='live':return live(a,jobs,info,digest)
        explain(jobs,info,digest)
if __name__=='__main__':
    try:sys.exit(main())
    except (KeyError,ValueError,FileExistsError) as exc:sys.exit(redact(str(exc)))

