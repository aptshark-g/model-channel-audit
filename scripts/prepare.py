"""Build a local comparison bank from public data. Never calls an inference endpoint."""
import argparse
import four
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import struct
import zipfile
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
WEB='https://www.kaggle.com/datasets/kaggle/'
API='https://www.kaggle.com/api/v1/datasets/download/kaggle/'
HF='https://huggingface.co/datasets/'
FIRST='This is attempt 1 of 3 in the current round.'
PAST='Past rounds in this game so far:'
MAX_EP=32*1024*1024

def packed(obj):return json.dumps(obj,ensure_ascii=False,separators=(',',':')).encode()
def sha(data):return hashlib.sha256(data).hexdigest()
def require(ok,msg):
    if not ok:raise ValueError(msg)
def one(p):return [dict(role='user',content=p)]
def outside(dir):
    path=Path(dir).expanduser().resolve()
    require(path!=ROOT and ROOT not in path.parents,'请使用 Skill 外的本地目录')
    return path
def validated(msgs):
    require(isinstance(msgs,list) and 0<len(msgs)<=30000,'消息数不合法')
    for m in msgs:
        require(isinstance(m,dict) and set(m)=={'role','content'} and m['role'] in ('user','assistant') and isinstance(m['content'],str),'只接受用户和助手文本')
        require(not re.search(r'(?i)sk-[a-z0-9_-]{18,}|bearer\s+\S{18,}|-----BEGIN .{0,30}PRIVATE KEY',m['content']),'题面疑含敏感字段')
    require(msgs[-1]['role']=='user' and len(packed(msgs))<=20*1024*1024,'消息结尾或长度异常')
    return msgs

class Bank:
    def __init__(self):
        self.items={}
        self.payload={}
    def add(self,key,msgs,**fields):
        require(re.fullmatch('[A-Za-z0-9_-]{1,100}',key)and key not in self.items,'题号重复或无效')
        raw=packed(validated(msgs));digest=sha(raw)
        self.payload[digest]=raw
        self.items[key]=dict(id=key,payload=digest,nmsg=len(msgs),input_chars=sum(len(m['content'])for m in msgs),**fields)
    def save(self,out):
        require(self.items,'没有符合条件的题，核对公开型号、角色、轮次或快照。不会降级到其他模型。')
        p=outside(out);p.mkdir(parents=True,mode=0o700,exist_ok=False)
        with zipfile.ZipFile(p/'messages.zip','w',zipfile.ZIP_DEFLATED)as z:
            for key,val in self.payload.items():z.writestr(key+'.json',val)
        (p/'catalog.json').write_text(json.dumps(self.items,ensure_ascii=False,indent=2),encoding='utf8')
        print(p,len(self.items),'项',len(self.payload),'份独立题面')

class RangeUnavailable(ValueError):
    pass


def web_range(game,interval,limit):
    # Unsigned public Kaggle archive only. Ignore local curl settings and never send a user credential.
    require(game in ('word-art','word-association'),'题库未知')
    url=API+game+'-gameplay'
    cmd=['curl','-q','--fail','--silent','--show-error','--location','--proto','=https','--proto-redir','=https',
         '--max-time','75','--connect-timeout','12','--range',interval,'--max-filesize',str(limit),'--write-out','%{http_code}',url]
    blob=subprocess.check_output(cmd)
    if blob[-3:]!=b'206' or len(blob)-3>limit:raise RangeUnavailable('公开站未支持局部读取')
    return blob[:-3]

class PublicZip(io.RawIOBase):
    """Seekable bounded range reader for the ZIP central directory and selected members."""
    def __init__(self,game):
        self.game=game
        self.pos=0
        self.spent=0
        self.chunks=[]
        tail=web_range(game,'-65557',65557)
        i=tail.rfind(b'PK\x05\x06')
        require(i>=0 and len(tail)-i>=22,'ZIP 目录缺失')
        _,disk,first,_,_,size,offset,comments=struct.unpack_from('<4sHHHHIIH',tail,i)
        require(not disk and not first and i+22+comments==len(tail),'目录格式无效或分卷 ZIP')
        if i>=76 and tail[i-20:i-16]==b'PK\x06\x07':
            _,vol,address,vols=struct.unpack_from('<4sIQI',tail,i-20)
            sig,length,_,_,disk,first,count,total,size,offset=struct.unpack_from('<4sQHHIIQQQQ',tail,i-76)
            require(sig==b'PK\x06\x06' and length==44 and not (vol or disk or first)
                    and vols==1 and count==total and address==offset+size,'不支持该 ZIP64 目录')
            self.size=address+76+22+comments
        else:
            require(offset!=0xffffffff,'缺少 ZIP64 目录')
            self.size=offset+size+22+comments
        require(size<=12*1024**2 and len(tail)<=self.size<2**63,'公开 ZIP 目录超过预算或大小异常')
        self.chunks.append((self.size-len(tail),tail))
    def seekable(self):return True
    def tell(self):return self.pos
    def seek(self,offset,whence=0):
        self.pos=[0,self.pos,self.size][whence]+offset
        if self.pos<0:raise OSError('negative offset')
        return self.pos
    def read(self,n=-1):
        start=self.pos
        end=self.size if n<0 else min(start+n,self.size)
        if end<=start:return b''
        require(end-start<=16*1024**2,'ZIP 分片过大')
        for at,buf in reversed(self.chunks):
            if at<=start and end<=at+len(buf):
                self.pos=end
                return buf[start-at:end-at]
        stop=min(self.size,max(end,start+65536))
        self.spent+=stop-start
        require(self.spent<=96*1024**2,'读取预算耗尽，改用本地 ZIP')
        data=web_range(self.game,f'{start}-{stop-1}',stop-start)
        require(len(data)==stop-start,'分片长度异常')
        self.chunks.append((start,data))
        self.chunks=self.chunks[-5:]
        self.pos=end
        return data[:end-start]

def split_history(p):
    start=p.index(PAST);stop=p.index(FIRST)
    require(start<stop,'未知历史格式')
    shortened=p[:start]+p[stop:]
    turns=[];at=0
    for match in re.finditer(r'(?m)^  (?:Blue|Yellow) guesses: [^\n]+',p[start:stop]):
        a,b=start+match.start(),start+match.end()
        turns.extend((dict(role='user',content=p[at:a]),dict(role='assistant',content=p[a:b])))
        at=b
    turns.append(dict(role='user',content=p[at:]))
    require(''.join(x['content']for x in turns)==p,'历史角色重组不一致')
    return shortened,turns

def model_match(want,actual):
    if not want:return True
    kind,_,effort=actual.partition('@')
    return actual==want or ('/' not in want and (kind.split('/')[-1]==want and effort in ('','default') or actual.split('/')[-1]==want))

def episode(bank,game,eid,ep,stage,want,round_no,role,seen):
    rows=ep['steps']
    for n,line in enumerate(rows[1:],1):
        for idx,part in enumerate(line):
            action=part.get('action') or {}
            if not isinstance(action,dict) or not action.get('call_details'):continue
            call=action['call_details'][0];model=call.get('model','')
            if not model_match(want,model):continue
            text=call.get('prompt','')
            if not isinstance(text,str) or not 10<len(text)<=100000:continue
            digest=sha(text.encode())
            if digest in seen:continue
            answer=action.get('actionString')
            if answer is None:continue
            v=dict(public_model=model,source_id=eid,url=WEB+game+'-gameplay?select='+eid+'.json',
                   locator=f'steps[{n}][{idx}].action.call_details[0]',reference_sha=digest,
                   public_answer=str(answer),public_s=call.get('duration_secs'),public_pt=call.get('prompt_tokens'),
                   public_ct=call.get('generation_tokens'),public_rt=call.get('reasoning_tokens'),
                   game_version=ep.get('version'),module_version=ep.get('module_version'),stage=stage,mode='SSE')
            key=f'K{eid}-{n}-{idx}'
            if game=='word-art':
                if not text.startswith('You are the GUESSER') or FIRST not in text:continue
                prev=rows[n-1]
                rnd=(prev[idx].get('observation')or{}).get('current_round')
                if rnd is None or (round_no and rnd+1!=round_no):continue
                labels={str((a.get('observation')or{}).get('target_word')or'').upper().strip() for a in prev}-{''}
                if len(labels)!=1:continue
                label=labels.pop()
                if not re.fullmatch('[A-Z]{2,40}',label)or re.search(r'\b'+label+r'\b',text,re.I):continue
                v.update(task='Word Art',target=label,round=rnd+1)
            else:
                if stage!='public' or 'Word Association' not in text[:120]:continue
                if role=='clue' and ('Cluemaster' not in text.splitlines()[0] or n!=1):continue
                if role=='guess' and 'Guesser' not in text.splitlines()[0]:continue
                v.update(task='Word Association',role=role)
                sub=action.get('submission')
                if role=='clue' and isinstance(sub,dict) and 'clue' in sub and 'number'in sub:
                    v['public_answer']=str(sub['clue'])+' '+str(sub['number'])
            if not add_case(bank,key,text,v):continue
            seen.add(digest)
            return True
    return False

def add_case(bank,key,text,fields):
    stage=fields['stage']
    if stage not in ('roles','history'):
        bank.add(key,one(text),**fields)
        return True
    if PAST not in text:return False
    shortened,turns=split_history(text)
    if stage=='roles' and len(turns)<3:return False
    variants={'N':one(shortened),'H':one(text)}
    if stage=='roles':variants['M']=turns
    for var,msgs in variants.items():bank.add(key+'-'+var,msgs,pair=key,variant=var,**fields)
    return True


SNAPSHOT=ROOT/'assets'/'kaggle-public.json'
SNAPSHOT_SHA='0e2c5fb195ba2686d4e92c973f47641a5e26c6b454acf09350559513d7c4f332'

def bundled():
    data=SNAPSHOT.read_bytes()
    require(sha(data)==SNAPSHOT_SHA,'内置题库校验失败，请重新安装已核验版本')
    bank=Bank()
    for row in json.loads(data):
        prompt=row.pop('prompt')
        require(sha(prompt.encode())==row['reference_sha'],'公开题面摘要不匹配')
        bank.add(row.pop('id'),one(prompt),**row)
    require(len(bank.items)==len(bank.payload)==35,'原始快照缺失或重复')
    for row in four.load():
        bank.add(row.pop('id'),one(row.pop('prompt')),**row)
    require(len(bank.items)==len(bank.payload)==95,'内置样本缺失或重复')
    return bank


def from_snapshot(a,bank):
    stock=bundled()
    task={'word-art':'Word Art','word-association':'Word Association'}[a.game]
    candidates=[v for v in stock.items.values() if v['task']==task]
    ids=sorted({v['source_id'] for v in candidates},key=int,reverse=True)
    if a.episodes:
        ids=a.episodes.split(',')
        require(len(ids)==len(set(ids)) and all(x in {v['source_id'] for v in candidates} for x in ids),
                '指定对局不在内置快照或有重复，未替换为其他题目')
    else:ids=ids[a.offset:]
    selected=0
    for eid in ids[:a.scan]:
        for v in candidates:
            if v['source_id']!=eid or not model_match(a.public_model,v['public_model']):continue
            if a.game=='word-art' and a.round and a.round!=v['round']:continue
            if a.game=='word-association' and v['role']!=a.role:continue
            fields={k:value for k,value in v.items() if k not in ('id','payload','nmsg','input_chars')}
            fields['stage']=a.stage
            text=json.loads(stock.payload[v['payload']])[0]['content']
            if not add_case(bank,v['id'],text,fields):continue
            selected+=1
            break
        if selected==a.count:break
    print('使用内置 Kaggle 快照',SNAPSHOT_SHA[:12],'匹配对局',selected,'请求数',a.count)
    require(selected,'内置题库没有对应样本，未放宽筛选。可继续 quick、speed、svg 或使用其他已授权题库。')


def prepare_game(a,bank):
    require(not a.source and not a.ids,'公开对局请使用 --episodes 或 --archive')
    require(a.stage=='public' or a.game=='word-art','历史拆分只适用于 Word Art')
    require(a.game=='word-art' or not a.round,'词语联想仅支持 --role，不支持 --round')
    if a.archive:
        kaggle(a,bank)
        return
    if a.online:
        online=Bank()
        try:
            kaggle(a,online)
        except (subprocess.CalledProcessError,OSError,zipfile.BadZipFile,RangeUnavailable) as exc:
            print('Kaggle 读取失败',type(exc).__name__,'放弃未完整读取的在线批次，按原筛选条件查内置快照')
        else:
            bank.items,bank.payload=online.items,online.payload
            return
    from_snapshot(a,bank)


def kaggle(a,bank):
    source=PublicZip(a.game) if a.online else a.archive
    seen=set()
    with zipfile.ZipFile(source) as z:
        names=[n for n in z.namelist() if re.fullmatch(r'\d+\.json',n)]
        if a.episodes:
            ids=a.episodes.split(',')
            require(len(ids)==len(set(ids)) and all(x+'.json'in names for x in ids),'对局号重复或快照中不存在')
            names=[x+'.json' for x in ids]
        else:names=sorted(names,key=lambda x:int(x[:-5]),reverse=True)[a.offset:]
        for name in names[:a.scan or 12]:
            info=z.getinfo(name)
            if info.file_size>MAX_EP or info.compress_size>12*1024**2:continue
            ep=json.loads(z.read(info))
            require(str(ep.get('info',{}).get('EpisodeId',name[:-5]))==name[:-5],'对局号不匹配')
            episode(bank,a.game,name[:-5],ep,a.stage,a.public_model,a.round,a.role,seen)
            if len(seen)>=a.count:break
    if len(seen)<a.count:print('符合条件的对局',len(seen),'少于请求数',a.count,'仅保留已核对样本')

def external(bank,stage,directory,ids):
    root=Path(directory)
    if stage=='document':
        with (root/'AA-LCR_Dataset.csv').open(encoding='utf-8-sig') as f:rows={x['question_id']:x for x in csv.DictReader(f)}
        with zipfile.ZipFile(root/'AA-LCR_extracted-text.zip')as z:
            for key in ids:
                r=rows[key];docs=[]
                for i,filename in enumerate(r['data_source_filenames'].split(';'),1):
                    name='/'.join(['lcr',r['document_category'],r['document_set_id'],filename.strip()])
                    require(z.getinfo(name).file_size<12*1024**2,'文档过大')
                    with io.TextIOWrapper(z.open(name),encoding='utf8') as f:docs.append(f'BEGIN DOCUMENT {i}:\n{f.read()}\nEND DOCUMENT {i}')
                t='BEGIN INPUT DOCUMENTS\n\n'+'\n\n'.join(docs)+'\n\nEND INPUT DOCUMENTS\n\nAnswer the following question using the input documents provided above.\n\nSTART QUESTION\n\n'+r['question']+'\n\nEND QUESTION\n'
                bank.add('AA'+key,one(t),task='AA-LCR',target=r['answer'],source_id=key,stage=stage,variant='L',url=HF+'ArtificialAnalysis/AA-LCR',reference_sha=sha(t.encode()))
        return
    for key in ids:
        require(re.fullmatch(r'[A-Za-z0-9_-]{1,68}',key),'题号须为安全的本地文件名')
        path=root/(key+'.json')
        require(path.stat().st_size<32*1024**2,'单题过大')
        q=json.loads(path.read_bytes())
        if stage=='memory':
            row=q.get('data',q)
            unit=row['haystack_sessions'];dates=row['haystack_dates'];names=row['haystack_session_ids']
            use={i for i,x in enumerate(names)if x in row['answer_session_ids']}
            require(len(unit)==len(names)==len(dates)and use and set(row['answer_session_ids'])<=set(names),'会话证据缺失')
            for var,indices in [('S',sorted(use)),('L',range(len(names)))]:
                msgs=[]
                for i in indices:
                    for j,m in enumerate(unit[i]):
                        p=f'[Session date: {dates[i]}]\n'if j==0 else ''
                        msgs.append(dict(role=m['role'],content=p+m['content']))
                msgs+=one('[Question date: '+row['question_date']+']\nUse the conversation history to answer the following question concisely. Use the most recent relevant information. If the record is insufficient, say so.\n'+row['question'])
                bank.add(key+'-'+var,msgs,task='LongMemEval-S',variant=var,pair=key,stage=stage,source_id=row['question_id'],target=str(row['answer']),url=HF+'xiaowu0162/longmemeval-cleaned',reference_sha=sha(packed(row)))
        elif stage=='mrcr':
            msgs=json.loads(q['prompt'])if isinstance(q['prompt'],str)else q['prompt']
            ix=q['desired_msg_index'];prefix=q['random_string_to_prepend']
            asks=[i for i,x in enumerate(msgs) if x['role']=='user'and x['content']==msgs[ix]['content']]
            require(len(asks)==q['n_needles']and prefix+msgs[ix+1]['content']==q['answer'],'MRCR 题面或答案不匹配')
            keep=sorted({0,len(msgs)-1,*asks,*(i+1 for i in asks)})
            ref=dict(prefix=prefix,answer=q['answer'],ask_ordinal=asks.index(ix)+1,desired_msg_index=ix,short_keep_indices=keep)
            for var,part in [('L',msgs),('S',[msgs[i]for i in keep])]:
                bank.add(key+'-'+var,part,task='MRCR-8',variant=var,pair=key,stage=stage,source_id=key,url=HF+'openai/mrcr',gold=ref,target='第 '+str(ref['ask_ordinal'])+' 次',reference_sha=sha(packed(q)))
        else:
            require(q['url'].startswith('https://')and q.get('source_id'),'提供公开地址与来源编号')
            bank.add(key,q['messages'],stage=stage,task='Human Behavior Bench'if stage=='survey'else '对话',url=q['url'],source_id=q['source_id'],target=str(q.get('target','')),public_answer=str(q.get('public_answer','')),public_model=q.get('public_model'),reference_sha=sha(packed(q)))

FACTS_URL=WEB+'facts-parametric-public-examples'


def facts(bank,path,ids):
    """Import a bounded selection of 1-based CSV data records, never inference results."""
    require(path.is_file() and path.stat().st_size<=MAX_EP,'请提供本地 FACTS CSV 或 ZIP，最大 32 MiB')
    chosen=[int(n) for n in ids.split(',')]
    require(1<=len(chosen)<=100 and min(chosen)>0 and len(set(chosen))==len(chosen),'请选择 1–100 个不重复的正整数数据行号')
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            members=[m for m in z.infolist() if Path(m.filename).name=='FACTS-Parametric-public.csv']
            require(len(members)==1 and members[0].file_size<=MAX_EP,'FACTS 压缩包内容不符合预期')
            raw=z.read(members[0])
    else:raw=path.read_bytes()
    digest=sha(raw)
    reader=csv.DictReader(io.StringIO(raw.decode('utf-8-sig'),newline=''))
    require(reader.fieldnames==['url','query','answer','topic'],'FACTS 字段不匹配')
    wanted=set(chosen)
    selected={}
    for n,row in enumerate(reader,1):
        if n in wanted:selected[n]=row
        if len(selected)==len(chosen):break
    require(len(selected)==len(chosen),'FACTS 行号越界')
    for n in chosen:
        row=selected[n]
        require(None not in row and all(row[k] and row[k].strip() for k in ('query','answer','topic')),'缺题面、金标或分类')
        validated(one(row['answer']+' '+row['topic']))
        bank.add('FACTS-'+str(n),one(row['query']),stage='facts',task='FACTS Parametric',
                 mode='SSE',target=row['answer'],topic=row['topic'],url=FACTS_URL,
                 locator=f'CSV data record {n}',source_id=str(n),reference_sha=sha(row['query'].encode()),
                 source_sha=digest,evidence='公开参考答案，缺逐题原模型响应')


def main():
    os.umask(0o077)
    p=argparse.ArgumentParser(description='由公共对局或本地公开样本构建题库。仅 --online 读取 Kaggle')
    p.add_argument('stage',choices=['facts','public','history','roles','document','memory','mrcr','dialog','survey'])
    p.add_argument('--game',choices=['word-art','word-association'],default='word-art')
    p.add_argument('--role',choices=['clue','guess'],default='clue')
    choice=p.add_mutually_exclusive_group()
    choice.add_argument('--public-model');choice.add_argument('--any-model',action='store_true')
    p.add_argument('--episodes');p.add_argument('--round',type=int)
    p.add_argument('--count',type=int,default=3);p.add_argument('--offset',type=int,default=0);p.add_argument('--scan',type=int)
    inp=p.add_mutually_exclusive_group()
    inp.add_argument('--archive',type=Path);inp.add_argument('--online',action='store_true');inp.add_argument('--source',type=Path)
    p.add_argument('--ids');p.add_argument('--out',required=True)
    a=p.parse_args()
    require(not outside(a.out).exists(),'目标目录已存在，请新建')
    scan=a.scan if a.scan is not None else (12 if a.online or a.archive else 100)
    require(1<=a.count<=scan<=100 and a.offset>=0,'检查 count、scan 和 offset')
    bank=Bank()
    if a.stage=='facts':
        require(a.source and a.ids,'FACTS 需要 --source 和 --ids')
        facts(bank,a.source,a.ids)
    elif a.stage in ('public','history','roles'):
        require(a.public_model or a.any_model,'需要 --public-model；允许跨型号时显式选择 --any-model')
        prepare_game(a,bank)
    else:
        require(a.source and a.ids,'此阶段使用 --source 和 --ids')
        external(bank,a.stage,a.source,a.ids.split(','))
    bank.save(a.out)
if __name__=='__main__':
    try:main()
    except (KeyError,ValueError,zipfile.BadZipFile)as exc:raise SystemExit(str(exc))

