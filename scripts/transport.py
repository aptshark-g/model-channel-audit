"""Bounded one-shot text transport. Offline parser shares the live path."""
import hashlib
from evidence import usage_evidence
import http.client
import json
import re
import socket
import ssl
import time
from datetime import datetime, timezone, timedelta
from urllib.parse import quote, urlsplit

MASK = re.compile(r'(?i)sk-[a-z0-9_-]{14,}|bearer\s+\S+|(?:api[-_]?key|authorization)\s*[:=]\s*\S+')
def redact(text, secret=''):
    return MASK.sub('[redacted]', str(text).replace(secret,'[redacted]') if secret else str(text))

def sha(data):
    return hashlib.sha256(data if isinstance(data,bytes) else data.encode()).hexdigest()

ROUTES={'chat':'/chat/completions','anthropic':'/messages','responses':'/responses','gemini':'/models'}
TOKEN_RATE_HEADERS = ('X-RateLimit-Limit-Tokens','X-RateLimit-Remaining-Tokens','X-RateLimit-Reset-Tokens',
                      'X-RateLimit-Limit-Project-Tokens','X-RateLimit-Remaining-Project-Tokens',
                      'X-RateLimit-Reset-Project-Tokens')
RATE_HEADERS = ('Retry-After','X-RateLimit-Limit-Requests','X-RateLimit-Remaining-Requests',
                'X-RateLimit-Reset-Requests',*TOKEN_RATE_HEADERS)

def api_for(endpoint):
    path=urlsplit(endpoint).path
    for name,suffix in ROUTES.items():
        if path.endswith(suffix):return name
    raise ValueError('接口路径不匹配')

def auth_headers(endpoint,token):
    if api_for(endpoint)=='gemini':
        return {'x-goog-api-key':token}
    if api_for(endpoint)=='anthropic':
        return {'x-api-key':token,'anthropic-version':'2023-06-01'}
    return {'Authorization':'Bearer '+token}

def wire_body(api,model,msgs,limit,stream,effort,no_usage,adaptive=False):
    if adaptive and (api!='anthropic' or effort not in ('low','medium','high')):
        raise ValueError('显式 adaptive 需要 Messages 接口及 low、medium 或 high。')
    if api=='gemini':
        if effort!='default':raise ValueError('Gemini 原生暂只使用默认推理档位。')
        if any(m['role'] not in ('user','assistant') for m in msgs):
            raise ValueError('Gemini 原生仅支持本工具的用户和助手文本消息。')
        slug=model.removeprefix('models/')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,149}',slug):
            raise ValueError('Gemini 模型 ID 必须是单段名称。')
        return dict(model=model,stream=stream,
                    contents=[dict(role='model' if m['role']=='assistant' else 'user',parts=[dict(text=m['content'])]) for m in msgs],
                    generationConfig=dict(maxOutputTokens=limit))
    if api=='responses':
        body=dict(model=model,input=msgs,max_output_tokens=limit,stream=stream,store=False)
        if effort!='default':body['reasoning']={'effort':effort}
        return body
    body=dict(model=model,messages=msgs,max_tokens=limit,stream=stream)
    if api=='anthropic':
        if adaptive:
            body.update(thinking={'type':'adaptive'},output_config={'effort':effort})
        elif effort!='default':raise ValueError('仅对已确认支持的 Messages 型号显式指定 --adaptive。')
        return body
    if stream and not no_usage:body['stream_options']={'include_usage':True}
    if effort!='default':body['reasoning_effort']=effort
    return body


def visible(obj):
    val=obj.get('content')
    if isinstance(val,list):
        return ''.join(e.get('text','') for e in val if isinstance(e,dict) and e.get('type') in ('text','output_text'))
    return val if isinstance(val,str) else ''

class Capture:
    def __init__(self, stream, api='chat'):
        self.stream=stream
        self.api=api
        self.event_name=None
        self.r=dict(api=api,done=False if stream else None,frames=0,data_frames=0,heartbeats=0,
                    reason_frames=0,invalid=0,usage=False,usage_frames=0,first=None,last=None,
                    first_reason=None,terminal_at=None,terminal_count=0)
        self.buffer=bytearray()
        self.parts=[]
        self.times=[]
        self.pending=[]
        self.visible_chars=0
        self.first_size=0

    def consume(self,t,piece):
        self.buffer.extend(piece)
        self.last_read=t
        if not self.stream:return
        start=0
        while (end:=self.buffer.find(b'\n',start))>=0:
            self.feed(t,bytes(self.buffer[start:end+1]))
            start=end+1
        if start:del self.buffer[:start]

    def refusal(self,obj):
        if not isinstance(obj,dict):return
        r=self.r
        kind=obj.get('type')
        flag=(obj.get('stop_reason')=='refusal' or obj.get('finish_reason')=='refusal'
              or obj.get('code')=='refusal' or kind in ('refusal','response.refusal.delta','response.refusal.done'))
        if flag or obj.get('refusal'):r['refused']=True
        if not flag and not obj.get('refusal') and 'stop_details' not in obj:return
        if 'stop_details' in obj:
            details=obj['stop_details']
        elif obj.get('refusal'):
            details=obj['refusal']
            if self.stream and self.api=='chat' and isinstance(details,str):
                details=r.get('detail_explanation','')+details
        elif kind=='response.refusal.delta':
            details=r.get('detail_explanation','')+str(obj.get('delta') or '')
        elif kind=='refusal' or obj.get('code')=='refusal':
            details=obj
        else:
            r.setdefault('detail_state','missing')
            return
        if details is None:
            r.setdefault('detail_state','null')
            return
        if isinstance(details,str):details={'explanation':details}
        r['detail_state']='empty'
        if isinstance(details,dict):
            for key in ('type','category','explanation'):
                value=details.get(key) or (details.get('message') if key=='explanation' else None)
                if isinstance(value,str) and value.strip():
                    r['detail_'+key]=redact(value)[:600]
                    r['detail_state']='provided'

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
        elif line.startswith(b'event:'):
            self.event_name=line[6:].strip().decode('utf8','replace')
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
        self.event_name=None

    def terminal(self,t):
        r=self.r
        r['terminal_count']+=1
        if not self.stream or r['done']:
            r['invalid']+=1
            return
        r.update(done=True,terminal_at=t)

    def usage(self,u,initial=False):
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
        if self.api!='chat':
            details=u.get('output_tokens_details') or {}
            inputs=u.get('input_tokens_details') or {}
            if not isinstance(details,dict) or not isinstance(inputs,dict):
                r['usage_malformed']=True
                inputs,details={},{}
            fields=dict(pt=u.get('input_tokens'),ct=None if initial else u.get('output_tokens'),
                        total=u.get('total_tokens'),rt=details.get('reasoning_tokens'),text_tokens=details.get('text_tokens'),
                        cached=u.get('cache_read_input_tokens',inputs.get('cached_tokens')),
                        cache_write=u.get('cache_creation_input_tokens'))
        for k,v in fields.items():
            if v is None:continue
            if type(v) is int and v>=0:r[k]=v
            else:r['usage_malformed']=True

    def text(self,t,text):
        if not text:return
        if not isinstance(text,str):raise ValueError()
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

    def fail(self,err):
        self.refusal(err)
        r=self.r
        r['error']=str(err.get('message') or 'API error') if isinstance(err,dict) else str(err)
        if isinstance(err,dict):
            r['error_code']=str(err.get('status') or err.get('code') or err.get('type') or '')
            r['error_type']=str(err.get('type') or '')

    def messages_event(self,t,o):
        r=self.r
        kind=o.get('type')
        if kind=='ping':
            r['heartbeats']+=1
            return
        if not self.stream or kind=='message_start':
            obj=o['message'] if self.stream else o
            if obj.get('type')!='message':raise ValueError()
            for key,field in [('returned','model'),('response_id','id')]:
                if isinstance(obj.get(field),str):r[key]=obj[field]
            self.usage(obj.get('usage'),initial=self.stream)
            for block in obj.get('content',[]):
                if block.get('type')=='text':self.text(t,block.get('text'))
                elif block.get('type')=='thinking':self.reason(t)
            if self.stream:return
            delta=obj
        elif kind in ('content_block_start','content_block_delta'):
            block=o['delta'] if kind=='content_block_delta' else o['content_block']
            self.refusal(block)
            if block.get('type') in ('text','text_delta'):self.text(t,block.get('text'))
            elif block.get('type') in ('thinking','thinking_delta') and block.get('thinking'):self.reason(t)
            return
        elif kind=='message_delta':
            self.usage(o.get('usage'))
            delta=o['delta']
        elif kind=='message_stop':
            self.terminal(t)
            return
        elif kind=='content_block_stop':return
        else:raise ValueError()
        self.refusal(delta)
        stop=delta.get('stop_reason')
        if stop:
            r['native_finish']=str(stop)
            r['finish']={'end_turn':'stop','stop_sequence':'stop','max_tokens':'length'}.get(stop,'refusal' if stop=='refusal' else 'abnormal')

    def responses_event(self,t,o):
        r=self.r
        kind=o.get('type','')
        if self.stream:
            if kind=='response.output_text.delta':
                self.text(t,o['delta'])
                return
            if kind.startswith('response.reasoning') and kind.endswith('.delta'):
                self.reason(t)
                return
            if kind not in ('response.completed','response.incomplete','response.failed'):
                if not kind.startswith('response.'):raise ValueError()
                return
            self.terminal(t)
            obj=o['response']
            if obj.get('status')!=kind.split('.')[1]:raise ValueError()
        else:obj=o
        if obj.get('object','response')!='response':raise ValueError()
        for key,field in [('returned','model'),('response_id','id')]:
            if isinstance(obj.get(field),str):r[key]=obj[field]
        self.usage(obj.get('usage'))
        if obj.get('error') or obj.get('status')=='failed':
            self.fail(obj.get('error') or 'response.failed')
            return
        self.refusal(obj)
        for part in obj.get('output') or []:
            if part.get('type')=='message':
                for item in part.get('content') or []:self.refusal(item)
        text=''.join(visible(v) for v in obj.get('output',[]) if v.get('type')=='message')
        if not self.stream:self.text(t,text)
        elif text and text!=''.join(self.parts):r['protocol_error']=True
        status=obj.get('status')
        reason=(obj.get('incomplete_details') or {}).get('reason')
        r['native_finish']=str(reason or status)
        r['finish']='stop' if status=='completed' else 'length' if status=='incomplete' and reason=='max_output_tokens' else 'abnormal'

    def gemini_event(self,t,obj):
        r=self.r
        if not any(k in obj for k in ('candidates','promptFeedback','usageMetadata')):
            raise ValueError()
        if not isinstance(obj.get('candidates',[]),list):
            raise ValueError()
        if r['done'] and obj.get('candidates'):
            raise ValueError()
        for key,field in [('returned','modelVersion'),('response_id','responseId')]:
            if isinstance(obj.get(field),str):r[key]=obj[field]
        usage=obj.get('usageMetadata')
        if usage is not None:
            if not isinstance(usage,dict):raise ValueError()
            r['usage_frames']+=1
            for key,field in [('pt','promptTokenCount'),('text_tokens','candidatesTokenCount'),
                              ('rt','thoughtsTokenCount'),('total','totalTokenCount'),('cached','cachedContentTokenCount')]:
                if field not in usage:continue
                value=usage[field]
                if type(value) is int and value>=0:r[key]=value
                else:r['usage_malformed']=True
            if 'text_tokens' in r:
                r['ct']=r['text_tokens']+r.get('rt',0)
        reason=(obj.get('promptFeedback') or {}).get('blockReason')
        if reason and reason!='BLOCK_REASON_UNSPECIFIED':
            r.update(refused=True,detail_state='provided',detail_category=str(reason),native_finish=str(reason),finish='refusal')
            if not r.get('done') and self.stream:self.terminal(t)
        for candidate in obj.get('candidates') or []:
            if candidate.get('index',0)!=0:continue
            for part in (candidate.get('content') or {}).get('parts',[]):
                if part.get('thought'):
                    if part.get('text'):self.reason(t)
                else:self.text(t,part.get('text'))
            stop=candidate.get('finishReason')
            if not stop or stop=='FINISH_REASON_UNSPECIFIED':continue
            r.update(native_finish=str(stop),finish={'STOP':'stop','MAX_TOKENS':'length'}.get(stop,'abnormal'))
            if stop in ('SAFETY','RECITATION','BLOCKLIST','PROHIBITED_CONTENT','SPII','IMAGE_SAFETY'):
                r.update(refused=True,detail_state='provided',detail_category=stop,finish='refusal')
            if self.stream:self.terminal(t)

    def event(self,t,line):
        r=self.r
        if line.strip()==b'[DONE]':
            if self.api in ('responses','gemini') and r['done'] and not r.get('done_trailer'):
                r['done_trailer']=True
                return
            if self.api!='chat':r['invalid']+=1
            self.terminal(t)
            return
        if r['done'] and self.api!='gemini':
            r['invalid']+=1
            return
        try:
            o=json.loads(line)
            if not isinstance(o,dict):raise ValueError()
            r.setdefault('first_data',t)
            r['data_frames']+=1
            for k,field in [('returned','model'),('response_id','id')]:
                if isinstance(o.get(field),str):r[k]=o[field]
            self.refusal(o)
            if o.get('error') or o.get('type')=='error':
                self.fail(o.get('error') or o)
                return
            if self.api=='gemini':return self.gemini_event(t,o)
            if self.api!='chat' and self.event_name and self.event_name!=o.get('type'):raise ValueError()
            if self.api=='anthropic':return self.messages_event(t,o)
            if self.api=='responses':return self.responses_event(t,o)
            self.usage(o.get('usage'))
            c=(o.get('choices') or [{}])[0]
            delta=c.get('delta') or c.get('message') or {}
            self.refusal(c)
            self.refusal(delta)
            if isinstance(delta.get('content'),list):
                for block in delta['content']:self.refusal(block)
            if delta.get('reasoning_content') or delta.get('reasoning'):self.reason(t)
            if c.get('finish_reason'):r['finish']=str(c['finish_reason'])
            self.text(t,visible(delta))
        except (ValueError,TypeError,IndexError,KeyError,AttributeError):
            r['invalid']+=1

    def finish(self):
        if self.buffer:
            self.feed(self.last_read,bytes(self.buffer))
            self.buffer.clear()
        self.flush()
        r=self.r
        text=''.join(self.parts)
        if not self.stream:r['first']=r['last']=None
        if self.api=='anthropic' and 'pt' in r:
            r.setdefault('uncached_input',r['pt'])
            r['pt']=r['uncached_input']+r.get('cached',0)+r.get('cache_write',0)
        r.update(visible=bool(text.strip()),chars=len(text),text_sha=sha(text),visible_text=text)
        r.update(usage_evidence(r))
        if len(self.times)>1:
            r['max_gap']=round(max(b-a for a,b in zip(self.times,self.times[1:])),4)
            r['postfirst_chars']=self.visible_chars-self.first_size
            r['gaps_5s']=sum(b-a>=5 for a,b in zip(self.times,self.times[1:]))
        return r

def usage_state(r):
    return usage_evidence(r)['usage_state']

def classify(r):
    st=r.get('status')
    if r.get('refused') and not r.get('failure') and not (r.get('invalid') or r.get('protocol_error')) and (st!=200 or r.get('error') or r.get('mode')!='SSE' or r.get('done')):
        return 'refusal'
    if r.get('failure')=='cancelled':return 'cancelled'
    if st and st!=200:return 'http_'+str(st)
    if r.get('failure'):return r['failure']
    if r.get('error'):return 'inband_error'
    if r.get('invalid') or r.get('protocol_error'):return 'protocol'
    if r.get('mode')=='SSE' and not r.get('done'):return 'missing_done' if r.get('api','chat')=='chat' else 'missing_terminal'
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

def connect_before_send(conn,metrics,retry_tls):
    """Retry an interrupted TLS handshake once, within the existing deadline."""
    metrics['connection_attempts']=1
    try:
        conn.connect()
    except (ssl.SSLEOFError,ssl.SSLZeroReturnError,ConnectionResetError,ConnectionAbortedError) as error:
        if (not retry_tls or conn.phase!='tls' or 'sent' in metrics or metrics.get('status') is not None
                or time.monotonic()>=conn.deadline):
            raise
        conn.close()
        metrics['handshake_failures']=[dict(phase='tls',error=type(error).__name__,
            sec=round(time.monotonic()-conn.started,4),at=metrics['at'])]
        metrics['connection_attempts']=2
        metrics.pop('tcp',None)
        metrics.pop('dns',None)
        conn.connect()


def request(endpoint, body, token, timeout, retry_tls=False, recording=None, *, session_id=None):
    url=urlsplit(endpoint)
    if url.scheme!='https' or not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError('必须是完整 HTTPS 模型接口地址，不接受查询参数或用户信息')
    if not token or any(ch.isspace() for ch in token):raise ValueError('无效凭证')
    headers=auth_headers(endpoint,token)
    if session_id is not None:
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}',session_id):
            raise ValueError('会话标识格式无效。')
        headers['X-Session-Id']=session_id
    data=json.dumps(body,ensure_ascii=False,separators=(',',':')).encode()
    sse=body['stream']
    api=api_for(endpoint)
    cap=Capture(sse,api)
    wire=data
    path=url.path
    max_tokens=body.get('max_tokens',body.get('max_output_tokens'))
    if api=='gemini':
        method='streamGenerateContent?alt=sse' if sse else 'generateContent'
        path+='/'+quote(body['model'].removeprefix('models/'),safe='')+':'+method
        wire=json.dumps({k:v for k,v in body.items() if k not in ('model','stream')},
                        ensure_ascii=False,separators=(',',':')).encode()
        max_tokens=body['generationConfig']['maxOutputTokens']
    r=cap.r
    r.update(endpoint=endpoint,mode='SSE' if sse else 'JSON',model=body['model'],cap=max_tokens,
             request_sha=sha(data),status=None,bytes=0,at=datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='milliseconds'))
    if api=='gemini':r.update(wire_sha=sha(wire),wire_path=path)
    conn=Connection(url.hostname,url.port,timeout=min(timeout,60),context=ssl.create_default_context())
    conn.metrics=r
    start=time.monotonic()
    conn.started=start
    conn.deadline=start+timeout
    def elapsed():return round(time.monotonic()-start,4)
    raw=bytearray()
    r.update(parsed_bytes=0,archive='disabled' if recording is None else 'no_response')
    try:
        connect_before_send(conn,r,retry_tls)
        sock=conn.sock
        left=conn.deadline-time.monotonic()
        if left<=0:raise TimeoutError()
        sock.settimeout(min(left,60))
        conn.request('POST',path,wire,{**headers,'Content-Type':'application/json',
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
        for h in RATE_HEADERS:
            if response.getheader(h):r[h]=response.getheader(h)
        stream='text/event-stream' in (response.getheader('Content-Type') or '').lower()
        cap.stream=stream
        if stream!=sse and r['status']==200:r['protocol_error']=True
        limit=8*1024*1024 if response.status==200 else 65536
        r['response_stream']=stream
        while not response.isclosed():
            left=timeout-elapsed()
            if left<=0:raise TimeoutError()
            sock.settimeout(max(.01,left))
            try:piece=response.read1(65536)
            except http.client.IncompleteRead as error:
                piece=error.partial
                r['failure']='disconnect'
            if not piece:break
            t=elapsed()
            r.setdefault('first_body',t)
            r['bytes']+=len(piece)
            raw.extend(piece)
            if r['bytes']>limit:
                r['failure']='body_limit'
                break
            cap.consume(t,piece)
            r['parsed_bytes']=len(raw)
            if r.get('failure'):break
        if response.length and not r.get('failure'):r['failure']='disconnect'
    except KeyboardInterrupt:
        r['failure']='cancelled'
    except (OSError,http.client.HTTPException) as ex:
        code='timeout' if isinstance(ex,TimeoutError) else 'tls' if isinstance(ex,ssl.SSLError) else 'dns' if isinstance(ex,socket.gaierror) else 'disconnect'
        r.update(failure=code,error=type(ex).__name__,error_phase=conn.phase)
    finally:conn.close()
    r.update(sec=elapsed(),response_sha=hashlib.sha256(raw).hexdigest())
    cap.finish()
    if r.get('status') in (400,404,405,415,422,501) and not r.get('error') and raw:
        r['error']=raw[:900].decode('utf-8','replace')[:300]
    r['verdict']=classify(r)
    if 'response_stream' in r:
        complete=not r.get('failure') and (not stream or bool(r['done']))
        r.update(raw_complete=complete,truncated_at=None if complete else len(raw))
        if recording is not None:
            from recording import persist
            persist(recording,raw,token,r)
    clean={k:redact(v,token) if isinstance(v,str) else v for k,v in r.items()}
    for k,size in [('error',600),('error_type',96),('error_code',96),('rid',160),('response_id',150),('returned',150),('finish',80),('native_finish',80)]:
        if k in clean:clean[k]=clean[k][:size]
    return clean

