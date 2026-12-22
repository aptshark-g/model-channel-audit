"""Bounded one-shot Chat Completions transport. Offline parser shares the live path."""
import hashlib
import http.client
import json
import re
import socket
import ssl
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import urlsplit

MASK = re.compile(r'(?i)sk-[a-z0-9_-]{14,}|bearer\s+\S+|(?:api[-_]?key|authorization)\s*[:=]\s*\S+')
def redact(text, secret=''):
    return MASK.sub('[redacted]', str(text).replace(secret,'[redacted]') if secret else str(text))

def sha(data):
    return hashlib.sha256(data if isinstance(data,bytes) else data.encode()).hexdigest()

def visible(obj):
    val=obj.get('content')
    if isinstance(val,list):
        return ''.join(e.get('text','') for e in val if isinstance(e,dict) and e.get('type') in ('text','output_text'))
    return val if isinstance(val,str) else ''

class Capture:
    def __init__(self, stream):
        self.stream=stream
        self.r=dict(done=False if stream else None,frames=0,data_frames=0,heartbeats=0,
                    reason_frames=0,invalid=0,usage=False,usage_frames=0,first=None,last=None,
                    first_reason=None,terminal_at=None,terminal_count=0)
        self.parts=[]
        self.times=[]
        self.pending=[]
        self.visible_chars=0
        self.first_size=0

    def feed(self, t, line):
        r=self.r
        if line:r.setdefault('first_body',t)
        if not self.stream:
            self.event(t,line)
            return
        line=line.rstrip(b'\r\n')
        if not line:
            self.flush()
        elif line.startswith(b':'):
            r['heartbeats']+=1
        elif line.startswith(b'data:'):
            self.pending.append((t,line[5:].lstrip()))
        elif line.startswith(b'{'):
            self.event(t,line)
            r['protocol_error']=True
        elif not line.startswith((b'id:',b'event:',b'retry:')):
            r['invalid']+=1

    def flush(self):
        if self.pending:
            self.event(self.pending[-1][0],b'\n'.join(x[1] for x in self.pending))
            self.pending=[]

    def terminal(self,t):
        r=self.r
        r['terminal_count']+=1
        if not self.stream or r['done']:
            r['invalid']+=1
            return
        r.update(done=True,terminal_at=t)

    def usage(self,u):
        if u is None:return
        r=self.r
        r['usage_frames']+=1
        if not isinstance(u,dict):
            r['usage_malformed']=True
            return
        inp=u.get('prompt_tokens_details') or {}
        out=u.get('completion_tokens_details') or {}
        if not isinstance(inp,dict) or not isinstance(out,dict):
            r['usage_malformed']=True
            inp,out={},{}
        fields=dict(pt=u.get('prompt_tokens'),ct=u.get('completion_tokens'),total=u.get('total_tokens'),
                    rt=out.get('reasoning_tokens'),text_tokens=out.get('text_tokens'),
                    output_tokens=u.get('output_tokens'),cached=inp.get('cached_tokens'),cache_write=inp.get('cache_write_tokens'))
        for k,v in fields.items():
            if v is None:continue
            if type(v) is int and v>=0:r[k]=v
            else:r['usage_malformed']=True

    def text(self,t,text):
        if not text:return
        r=self.r
        self.parts.append(text)
        r['frames']+=1
        if not text.strip():return
        if not self.times:
            r['first']=t
            self.first_size=len(text)
        self.visible_chars+=len(text)
        self.times.append(t)
        r['last']=t

    def reason(self,t):
        self.r['reason_frames']+=1
        if self.stream and self.r['first_reason'] is None:self.r['first_reason']=t

    def event(self,t,line):
        r=self.r
        if line.strip()==b'[DONE]':
            self.terminal(t)
            return
        if r['done']:
            r['invalid']+=1
            return
        try:
            o=json.loads(line)
            if not isinstance(o,dict):raise ValueError()
            r.setdefault('first_data',t)
            r['data_frames']+=1
            for k,field in [('returned','model'),('response_id','id')]:
                if isinstance(o.get(field),str):r[k]=o[field]
            if o.get('error'):
                err=o['error']
                r['error']=str(err.get('message') or err) if isinstance(err,dict) else str(err)
                if isinstance(err,dict):
                    r['error_code']=str(err.get('code') or err.get('type') or '')
                    r['error_type']=str(err.get('type') or '')
            self.usage(o.get('usage'))
            c=(o.get('choices') or [{}])[0]
            delta=c.get('delta') or c.get('message') or {}
            if delta.get('reasoning_content') or delta.get('reasoning'):self.reason(t)
            if c.get('finish_reason'):r['finish']=str(c['finish_reason'])
            self.text(t,visible(delta))
        except (ValueError,TypeError,IndexError,KeyError,AttributeError):
            r['invalid']+=1

    def finish(self):
        self.flush()
        r=self.r
        text=''.join(self.parts)
        if not self.stream:r['first']=r['last']=None
        r.update(visible=bool(text.strip()),chars=len(text),text_sha=sha(text),visible_text=text)
        r['usage_state']=usage_state(r)
        r['usage']=r['usage_state']=='complete'
        if len(self.times)>1:
            r['max_gap']=round(max(b-a for a,b in zip(self.times,self.times[1:])),4)
            r['postfirst_chars']=self.visible_chars-self.first_size
            r['gaps_5s']=sum(b-a>=5 for a,b in zip(self.times,self.times[1:]))
        return r

def usage_state(r):
    keys=('pt','ct','total','rt','text_tokens','output_tokens','cached','cache_write')
    if not r.get('usage_frames') and not any(k in r for k in keys):return 'missing'
    if r.get('usage_malformed') or not any(k in r for k in keys):return 'invalid'
    if 'pt' not in r or 'ct' not in r:return 'partial'
    if r.get('total',r['pt']+r['ct'])!=r['pt']+r['ct']:return 'inconsistent'
    if r.get('visible') and r['ct']==0 or r.get('rt',0)>r['ct']:return 'inconsistent'
    return 'complete'


def classify(r):
    st=r.get('status')
    if st and st!=200:return 'http_'+str(st)
    if r.get('failure'):return r['failure']
    if r.get('error'):return 'inband_error'
    if r.get('invalid') or r.get('protocol_error'):return 'protocol'
    if r.get('mode')=='SSE' and not r.get('done'):return 'missing_done'
    if r.get('finish')=='length':return 'length_partial' if r.get('visible')else 'length_empty'
    if not r.get('visible'):return 'empty'
    if r.get('finish')!='stop':return 'abnormal_finish'
    return 'complete'

class Connection(http.client.HTTPSConnection):
    def connect(self):
        self.phase='dns'
        begin=time.monotonic()
        peers=socket.getaddrinfo(self.host,self.port,type=socket.SOCK_STREAM)
        self.metrics['dns']=round(time.monotonic()-begin,4)
        self.phase='tcp'
        start=time.monotonic()
        for family,kind,proto,_,addr in peers:
            s=socket.socket(family,kind,proto)
            try:
                s.settimeout(max(.01,min(self.timeout,self.deadline-time.monotonic())))
                s.connect(addr)
            except OSError:
                s.close()
                if time.monotonic()>=self.deadline:raise TimeoutError()
                continue
            self.metrics['tcp']=round(time.monotonic()-start,4)
            self.phase='tls'
            now=time.monotonic()
            try:self.sock=self._context.wrap_socket(s,server_hostname=self.host)
            except Exception:
                s.close()
                raise
            self.metrics['tls']=round(time.monotonic()-now,4)
            self.phase='send'
            return
        raise ConnectionError('No reachable address')

def request(endpoint, body, token, timeout):
    url=urlsplit(endpoint)
    if url.scheme!='https' or not url.hostname or url.username is not None or url.query or url.fragment or not url.path.endswith('/chat/completions'):
        raise ValueError('必须是完整 HTTPS Chat Completions 地址，不接受查询参数或用户信息')
    if not token or any(ch.isspace() for ch in token):raise ValueError('无效凭证')
    data=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
    sse=body['stream']
    cap=Capture(sse)
    r=cap.r
    r.update(endpoint=endpoint,mode='SSE' if sse else 'JSON',model=body['model'],cap=body['max_tokens'],
             request_sha=sha(data),status=None,bytes=0,at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='milliseconds'))
    conn=Connection(url.hostname,url.port,timeout=min(timeout,60),context=ssl.create_default_context())
    conn.metrics=r
    start=time.monotonic()
    conn.deadline=start+timeout
    def elapsed():return round(time.monotonic()-start,4)
    raw=hashlib.sha256()
    try:
        conn.connect()
        sock=conn.sock
        sock.settimeout(min(timeout,60))
        conn.request('POST',url.path,data,{'Authorization':'Bearer '+token,'Content-Type':'application/json',
            'Accept':'text/event-stream' if sse else 'application/json','Connection':'close','Accept-Encoding':'identity'})
        r['sent']=elapsed()
        conn.phase='headers'
        sock.settimeout(max(.01,timeout-elapsed()))
        response=conn.getresponse()
        conn.phase='body'
        r.update(status=response.status,headers=elapsed())
        for h in ['x-oneapi-request-id','x-request-id','request-id']:
            if response.getheader(h):
                r['rid']=response.getheader(h)
                break
        for h in ['Retry-After','X-RateLimit-Remaining-Requests','X-RateLimit-Remaining-Tokens']:
            if response.getheader(h):r[h]=response.getheader(h)
        stream='text/event-stream' in (response.getheader('Content-Type') or '').lower()
        cap.stream=stream
        if stream!=sse and r['status']==200:r['protocol_error']=True
        limit=8*1024*1024 if response.status==200 else 65536
        buf=bytearray()
        while not response.isclosed():
            left=timeout-elapsed()
            if left<=0:raise TimeoutError()
            sock.settimeout(max(.01,left))
            piece=response.read1(65536)
            if not piece:break
            t=elapsed()
            r.setdefault('first_body',t)
            r['bytes']+=len(piece)
            raw.update(piece)
            if r['bytes']>limit:
                r['failure']='body_limit'
                break
            buf.extend(piece)
            if stream:
                while b'\n' in buf:
                    end=buf.index(b'\n')+1
                    cap.feed(t,bytes(buf[:end]))
                    del buf[:end]
        if buf:cap.feed(elapsed(),bytes(buf))
        if response.length and not r.get('failure'):r['failure']='disconnect'
    except (OSError,http.client.HTTPException) as ex:
        code='timeout' if isinstance(ex,TimeoutError) else 'tls' if isinstance(ex,ssl.SSLError) else 'dns' if isinstance(ex,socket.gaierror) else 'disconnect'
        r.update(failure=code,error=type(ex).__name__,error_phase=conn.phase)
    finally:conn.close()
    r.update(sec=elapsed(),response_sha=raw.hexdigest())
    cap.finish()
    r['verdict']=classify(r)
    clean={k:redact(v,token) if isinstance(v,str) else v for k,v in r.items()}
    for k,size in [('error',600),('error_type',96),('error_code',96),('rid',160),('response_id',150),('returned',150),('finish',80)]:
        if k in clean:clean[k]=clean[k][:size]
    return clean

