"""Run offline invariants on synthetic cases and the public snapshot."""
import json
import os
import secrets
import sys
from contextlib import redirect_stdout,redirect_stderr
from io import StringIO
import re
import socket
import tempfile
import zipfile
from argparse import Namespace
from collections import Counter
from pathlib import Path
from unittest.mock import patch
from io import BytesIO
import http.client
import audit
import four
import connect
from diagnosis import decide
import report
import evidence
import transport
from audit import ROOT

def require(ok,msg):
    if not ok:raise AssertionError(msg)

def packet(payload):
    return b'data: '+json.dumps(payload).encode()+b'\n\n'

class Wire:
    def __init__(self,b):self.b=b
    def settimeout(self,s):pass
    def makefile(self,mode):return BytesIO(self.b)
    def sendall(self,b):pass
    def close(self):pass

def test_protocol():
    cases=[
        (200,True,b': hi\n\n'+packet(dict(choices=[dict(delta=dict(reasoning_content='not-visible'))]))+
          packet(dict(choices=[dict(delta=dict(content='yes'),finish_reason='stop')]))+b'data: [DONE]\n\n','complete'),
        (200,True,packet(dict(error=dict(message='service error'))),'inband_error'),
        (200,True,b': heartbeat\n\ndata: [DONE]\n\n','empty'),
        (200,True,packet(dict(choices=[dict(delta=dict(content='partial'))])),'missing_done'),
        (200,True,packet(dict(choices=[dict(delta={},finish_reason='length')]))+b'data: [DONE]\n\n','length_empty'),
        (200,False,b'{"choices":[{"message":{"content":"YES"},"finish_reason":"stop"}]}','complete'),
        (200,False,b'{"choices":[{"message":{"content":"YES"},"finish_reason":"length"}]}','length_partial'),
        (429,False,b'{"error":{"message":"mock_secret_abc"}}','http_429'),
        (503,False,b'overloaded','http_503')]
    for code,stream,raw,want in cases:
        mime='text/event-stream' if stream else 'application/json'
        packet_bytes=f'HTTP/1.1 {code} X\r\nConnection: close\r\nContent-Type: {mime}\r\nContent-Length: {len(raw)}\r\n\r\n'.encode()+raw
        def fake(self):self.sock=Wire(packet_bytes)
        with patch.object(transport.Connection,'connect',fake):
            got=transport.request('https://example.invalid/v1/chat/completions',dict(model='example',stream=stream,max_tokens=32),'mock_secret_abc',3)
        require(got['verdict']==want,(got,want))
        require('mock_secret_abc'not in str(got)and'not-visible'not in str(got),'redaction')
        if want=='complete':require((got['first'] is not None)==stream,'first')
    require(audit.passive_svg('<svg><script/></svg>') is None,'active svg')
    require(audit.passive_svg('<svg><use href="https://example.invalid"/></svg>') is None,'external svg')
    require(audit.passive_svg('<svg><circle/></svg>') is not None,'plain svg')


import prepare
import compare

def test_native():
    root='https://example.invalid/proxy/v1'
    msgs=[dict(role='user',content='hello')]
    secret=secrets.token_hex(16)
    msg=dict(type='message',id='m',model='demo',content=[dict(type='thinking',thinking='private'),
             dict(type='text',text='OK')],stop_reason='end_turn',
             usage=dict(input_tokens=5,cache_read_input_tokens=3,cache_creation_input_tokens=2,output_tokens=2))
    start=dict(type='message_start',message=msg|dict(content=[],stop_reason=None))
    text=dict(type='content_block_delta',delta=dict(type='text_delta',text='OK'))
    stop=dict(type='message_delta',delta=dict(stop_reason='end_turn'),usage=dict(output_tokens=2))
    end=dict(type='message_stop')
    resp=dict(object='response',status='completed',model='demo',id='r',output=[
        dict(type='reasoning',summary=[dict(text='private')]),
        dict(type='message',content=[dict(type='output_text',text='OK')])],
        usage=dict(input_tokens=10,output_tokens=2,total_tokens=12,output_tokens_details=dict(reasoning_tokens=1)))
    delta=dict(type='response.output_text.delta',delta='OK')
    complete=dict(type='response.completed',response=resp)
    for api,plain,events in [('responses',resp,[delta,complete]),('anthropic',msg,[start,text,stop,end])]:
        endpoint=connect.normalize(root,api)
        require(connect.models_url(endpoint)==root+'/models','catalogue root')
        for stream in (False,True):
            body=transport.wire_body(api,'demo',msgs,40,stream,'default',False)
            require('stream_options' not in body and body['stream']==stream,'native options')
            if api=='responses':
                require(body['input']==msgs and body['max_output_tokens']==40 and not body['store'] and 'messages' not in body,'Responses body')
            else:require(body['messages']==msgs and body['max_tokens']==40,'Messages body')
            raw=b''.join(packet(x) for x in events) if stream else json.dumps(plain).encode()
            mime='text/event-stream' if stream else 'application/json'
            data=f'HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(raw)}\r\n\r\n'.encode()+raw
            def mock(self):self.sock=Wire(data)
            with patch.object(transport.Connection,'connect',mock),patch.object(Wire,'sendall',autospec=True) as send:
                r=transport.request(endpoint,body,secret,5)
                sent=b''.join(call.args[1] for call in send.call_args_list).lower()
                require((b'x-api-key:' in sent)==(api=='anthropic') and (b'authorization:' in sent)==(api=='responses'),'native authentication')
                require((b'anthropic-version:' in sent)==(api=='anthropic'),'version')
            require(r['verdict']=='complete' and r['visible_text']=='OK' and 'private' not in str(r),'native output')
            require(r['usage_state']=='complete' and (r['pt'],r['ct'])==(10,2),'token mapping')
            require((r['first'] is not None)==stream,'native first')
    for api,events,want in [
        ('anthropic',[start,text,stop],'missing_terminal'),
        ('anthropic',[start,text,stop,end,end],'protocol'),
        ('anthropic',[start,text,stop|dict(delta=dict(stop_reason='max_tokens')),end],'length_partial'),
        ('responses',[delta],'missing_terminal'),
        ('responses',[delta,complete,complete],'protocol'),
        ('responses',[delta,dict(type='response.incomplete',response=resp|dict(status='incomplete',incomplete_details=dict(reason='max_output_tokens')))],'length_partial'),
        ('responses',[dict(type='response.failed',response=dict(status='failed',error=dict(code='failed',message='failed')))],'inband_error'),
        ('responses',[delta,complete|dict(response=resp|dict(output=[dict(type='message',content=[dict(type='output_text',text='OTHER')])]))],'protocol')]:
        cap=transport.Capture(True,api)
        for e in events:cap.event(1,json.dumps(e).encode())
        require(transport.classify(cap.finish()|dict(mode='SSE',status=200))==want,api+' '+want)
    try:connect.normalize(root+'/messages','responses')
    except ValueError:pass
    else:raise AssertionError('mixed target and protocol')


def test_metrics():
    c=transport.Capture(True)
    for t,val in [(.1,{'content':' '}),(.2,{'reasoning_content':'not-visible'}),(5.5,{'content':'OK'}),
                  (5.8,{'content':'\n'}),(6,{'content':'!'}),(7,{'content':' '})]:
        c.event(t,json.dumps(dict(choices=[dict(delta=val,finish_reason='stop' if t==7 else None)])).encode())
    c.event(7.1,b'[DONE]')
    row=c.finish()|dict(mode='SSE',status=200)
    require(row['visible_text']==' OK\n! ' and row['first_reason']==.2,'preserve text only')
    require((row['first'],row['last'],row['max_gap'],row['terminal_at'])==(5.5,6,.5,7.1),'visible timing')
    require(transport.classify(row)=='complete','single DONE')
    c.event(7.3,b'[DONE]')
    dup=c.finish()|dict(mode='SSE',status=200)
    require(transport.classify(dup)=='protocol' and dup['terminal_count']==2,'duplicate DONE')
    for usage,state in [(None,'missing'),({},'invalid'),({'prompt_tokens':None,'completion_tokens':'unknown'},'invalid'),
                        ({'prompt_tokens':True},'invalid'),({'total_tokens':3},'partial'),
                        ({'prompt_tokens':0,'completion_tokens':3,'total_tokens':3},'complete'),
                        ({'prompt_tokens':9,'completion_tokens':0},'inconsistent'),
                        ({'prompt_tokens':1,'completion_tokens':2,'total_tokens':9},'inconsistent')]:
        c=transport.Capture(False)
        c.event(1,json.dumps(dict(choices=[dict(message=dict(content='ok'),finish_reason='stop')],usage=usage)).encode())
        row=c.finish()|dict(status=200,verdict='complete')
        require(row['usage_state']==state and row['usage']==(state=='complete'),'usage classification')
        require(report.summary([row])['complete_with_usage']==int(state=='complete'),'usage rate')


def test_decisions():
    cases=[
        (401,'','authentication'),(403,'IP not allowed','ip_denied'),
        (403,'该令牌无权访问模型 demo','model_denied'),(403,'无权访问该分组','group_denied'),
        (403,'','permission'),(404,'model not found','model_unavailable'),
        (404,'Not Found','bad_request'),(503,'模型未启用','model_disabled'),
        (503,'model_not_found','model_unavailable'),(503,'','upstream_503'),
        (503,'分组 demo 下模型 sample 无可用渠道（distributor）','route_unavailable'),
        (503,'获取分组 demo 下模型 sample 的可用渠道失败','route_lookup_failed'),
        (503,'No available channel keys','upstream_503'),
        (503,'circuit breaker open','circuit_open'),(429,'insufficient_quota','balance'),
        (429,'upstream rate limit','rate_upstream'),(429,'TPM exceeded','rate_tpm'),
        (429,'RPM exceeded','rate_rpm'),(429,'同一 IP 请求过多','rate_ip'),
        (429,'too many concurrent requests','rate_concurrency'),(429,'','rate_limit'),
        (200,'no available channel for model demo','route_unavailable')]
    for status,message,kind in cases:
        v=decide(dict(status=status,error=message,verdict='inband_error' if status==200 else 'http_'+str(status)))
        require(v['category']==kind and v['action']==('cooldown' if kind.startswith('rate_') else 'stop'),kind)
    v=decide(dict(status=429,at='2024-01-01T00:00:00+00:00',headers=.1,retry_after='Mon, 01 Jan 2024 00:00:05 GMT'))
    require(v['retry_after_s']==5,'HTTP date at original request')
    require(decide({'status':502,'Retry-After':'7'})['retry_after_s']==7,'cooldown')
    a=dict(verdict='empty',stage='speed',mode='JSON',pair='demo',payload='abc',cap=50,repeat=1,effort='high')
    b=a|dict(mode='SSE')
    require(decide(a,b)['action']=='paired_control','approved control')
    for change in [dict(pair='other'),dict(payload='other'),dict(cap=51),dict(repeat=2),dict(effort='low'),dict(mode='JSON')]:
        require(decide(a,b|change)['action']=='stop','control mismatch')
    require(decide(a,b,True)['action']=='stop' and decide(a)['action']=='stop','no new requests')


def test_runner(tmp):
    url='https://example.invalid/v1/chat/completions'
    a=Namespace(stage='quick',model='demo',endpoint=url,ids=None,repeat=1,timeout=5,
                interval=0,mode='auto',cap=None,effort='auto',no_usage=False,credential='auto',out=tmp/'live')
    jobs,info,a.send=audit.plan(a)
    token=secrets.token_hex(20)
    env={'MODEL_AUDIT_API_KEY':token,'MODEL_AUDIT_ENDPOINT':url}
    with patch.object(audit,'request',side_effect=AssertionError('must not send')),patch.object(sys,'stdin',StringIO()):
        for source,settings in [('auto',{}),('env',env|{'MODEL_AUDIT_ENDPOINT':url+'/other'}),('env',{}),('stdin',{})]:
            a.credential=source
            with patch.dict(os.environ,settings,clear=True),redirect_stdout(StringIO()) as out:
                require(audit.live(a,jobs,info,a.send)==5 and not a.out.exists(),'no safe credential')
                require(json.loads(out.getvalue())['attempted']==0 and token not in out.getvalue(),'credential status')
    with Path(__file__).open() as f,patch.object(sys,'stdin',f):
        try:audit.credential('stdin',url)
        except audit.CredentialError:pass
        else:raise AssertionError('regular file accepted')
    r,w=os.pipe()
    with os.fdopen(w,'w') as f:f.write(token+'\n')
    with os.fdopen(r) as f,patch.object(sys,'stdin',f):
        require(audit.credential('stdin',url)==token,'pipe')
    with redirect_stderr(StringIO()) as err:
        try:audit.SafeParser().parse_args(['--key',token])
        except SystemExit as failure:require(failure.code==2 and token not in err.getvalue(),'argument leakage')
        else:raise AssertionError('unsafe arguments')
    a.credential='env'
    message='No available channel for model demo under group test (distributor) (request id: inner-123) '+token
    raw=json.dumps(dict(error=dict(code='model_not_found',message=message))).encode()
    def fake(self):
        self.sock=Wire(b'HTTP/1.1 503 X\r\nX-Request-Id: outer-123\r\nContent-Type: application/json\r\nContent-Length: '+str(len(raw)).encode()+b'\r\n\r\n'+raw)
    with patch.dict(os.environ,env,clear=True),patch.object(transport.Connection,'connect',fake),redirect_stdout(StringIO()) as out:
        require(audit.live(a,jobs,info,a.send)==3,'hard stop')
        require('MODEL_AUDIT_API_KEY' not in os.environ and token not in out.getvalue(),'env/stdout')
    decision=json.loads((a.out/'decision.json').read_text())
    require(decision['attempted']==decision['skipped']==1 and decision['reason']=='route_unavailable','remaining plan')
    require(all(token.encode() not in f.read_bytes() for f in a.out.iterdir()),'credential reflected into files')
    for name in ('feedback.md','diagnostics.csv','report.html'):
        data=(a.out/name).read_text()
        require(all(x in data for x in ('outer-123','inner-123','无可用渠道')),'diagnostic evidence')
    a.stage='speed'
    a.out=tmp/'control'
    jobs,info,a.send=audit.plan(a)
    common=dict(endpoint=url,model='demo',status=200,sec=1)
    with patch.dict(os.environ,env,clear=True),redirect_stdout(StringIO()),patch.object(audit,'request',side_effect=[
        common|dict(verdict='empty'),common|dict(verdict='complete',visible_text='1382')]) as send:
        require(audit.live(a,jobs,info,a.send)==3 and send.call_count==2,'one control only')
    require(json.loads((a.out/'decision.json').read_text())['reason']=='control_finished','control stop')
    a.out=tmp/'cooldown'
    with patch.dict(os.environ,env,clear=True),redirect_stdout(StringIO()),patch.object(audit,'request',
            return_value=common|dict(status=429,verdict='http_429',retry_after='30')) as send:
        require(audit.live(a,jobs,info,a.send)==4 and send.call_count==1,'no retry on cooldown')


def test_doctor(tmp):
    import doctor
    import local_input
    url='https://example.invalid'
    secret=secrets.token_hex(20)
    ctx={'MODEL_AUDIT_CONTEXT':json.dumps(dict(url=url,model='demo',key=secret))}
    bound={'MODEL_AUDIT_API_KEY':secret,'MODEL_AUDIT_ENDPOINT':url}
    def check(code,action,*args,env=None):
        with patch.dict(os.environ,env or {},clear=True),patch.object(sys,'argv',['audit.py','doctor',*args]), \
             redirect_stdout(StringIO()) as buf:
            require(audit.main()==code,'preflight exit')
            result=json.loads(buf.getvalue())
            require(result['action']==action and not result['attempted'] and not result['catalog_requests'],'offline preflight')
            require(secret not in buf.getvalue() and url not in buf.getvalue() and result['public_cases']==95,'private preflight')
            return result
    blocked=dict(loopback='denied',browser_launcher=True)
    with patch.object(sys,'stdin',StringIO()),patch.object(connect,'native_dialog',side_effect=connect.AccessUnavailable('-2741')), \
         patch.object(local_input,'capabilities',return_value=blocked) as access, \
         patch.object(local_input,'launch',side_effect=AssertionError('preflight opened browser')), \
         patch.object(audit,'discover',side_effect=AssertionError('early catalogue')), \
         patch.object(audit,'request',side_effect=AssertionError('early inference')):
        require(check(7,'request_host_permission')['native']=='compile_error_-2741','denied native')
        require(check(0,'ready',env=ctx)['headless_option']=='plan_then_live_if_approved','bound start uses headless route')
        require(check(0,'ready',env=bound)['ui']=='none','bound environment uses headless route')
        require(check(0,'ready','--intent','live',env=ctx)['credential_route']=='context','unattended')
        require(check(0,'ready','--intent','models',env=bound)['ui']=='none','bound listing')
        check(5,'check_binding','--endpoint','https://other.invalid',env=bound)
        check(5,'check_binding',env=ctx|bound)
        check(5,'needs_secure_binding','--credential','stdin')
        check(5,'check_target','--network')
        with patch.object(socket,'create_connection',side_effect=socket.gaierror()):
            require(check(7,'request_host_permission','--network',env=ctx)['permission']=='target_network','network scope')
        with patch.object(doctor,'handshake',return_value='tls_failed'):
            check(6,'check_target','--network',env=ctx)
        with patch.object(sys,'argv',['audit.py','start','--endpoint',url]),patch.dict(os.environ,ctx,clear=True):
            try:audit.main()
            except connect.AccessUnavailable:pass
            else:raise AssertionError('UI denial before directory')
        access.return_value=blocked|dict(loopback='available')
        require(check(0,'ready')['ui']=='browser','automatic browser')
        with patch.object(connect,'native_dialog',return_value='compiled'):
            require(check(0,'ready')['ui']=='dialog','native first')
    with patch.object(connect,'native_dialog',side_effect=connect.Cancelled),patch.object(local_input,'ask_local') as fallback:
        try:connect.dialog('secret','test')
        except connect.Cancelled:pass
        else:raise AssertionError('cancel bypass')
        require(not fallback.called,'cancel reopened UI')
    args=['audit.py','start','--endpoint',url,'--stages','quick','--out',str(tmp/'fallback')]
    with patch.object(sys,'stdin',StringIO()),patch.object(sys,'argv',args),patch.dict(os.environ,{},clear=True), \
         patch.object(connect,'native_dialog',side_effect=connect.AccessUnavailable('unavailable')), \
         patch.object(local_input,'capabilities',return_value=dict(browser_launcher=True,loopback='available')), \
         patch.object(local_input,'ask_local',side_effect=[secret,'demo','yes']) as inputs, \
         patch.object(audit,'discover',return_value={'models':['demo']}) as listing, \
         patch.object(audit,'execute',return_value=0) as execute,redirect_stdout(StringIO()) as log:
        require(audit.main()==0 and listing.call_args.args==(connect.normalize(url),secret),'bound fallback')
        require([c.args[0] for c in inputs.call_args_list]==['secret','select','confirm'],'only missing items')
        require(len(execute.call_args.args[1])==2 and execute.call_args.args[-1]==secret,'budget preserved')
        require(secret not in log.getvalue()+str(inputs.call_args_list),'key not echoed')


def test_loopback():
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit,urlencode
    import local_input
    secret=secrets.token_hex(24)
    def visit(url,cancel):
        target=urlsplit(url)
        origin='http://'+target.netloc
        def call(method,fields=None,**headers):
            c=http.client.HTTPConnection(target.hostname,target.port,timeout=3)
            try:
                body=urlencode(fields) if fields else None
                c.request(method,target.path,body,headers)
                response=c.getresponse()
                text=response.read().decode()
                require(secret not in text+str(response.getheaders()),'secret echo')
                require(response.getheader('Cache-Control')=='no-store','cache')
                return response.status,text
            finally:c.close()
        require(call('GET',Host='example.invalid')[0]==404,'foreign host')
        status,page=call('GET')
        require(status==200 and 'type="password"' in page and '<script' not in page,'hidden escaped field')
        nonce=re.search('name="nonce" value="([^"]+)"',page).group(1)
        headers={'Content-Type':'application/x-www-form-urlencoded','Origin':origin}
        fields=dict(nonce=nonce,value=secret)
        require(call('POST',fields,**(headers|dict(Origin='https://example.invalid')))[0]==403,'foreign origin')
        require(call('POST',fields|dict(nonce='wrong'),**headers)[0]==403,'nonce')
        if cancel:fields['cancel']='1'
        require(call('POST',fields,**headers)[0]==200,'local submission')
        return target
    with ThreadPoolExecutor(1) as pool:
        for cancel in (False,True):
            futures=[]
            with patch.object(local_input,'launch',side_effect=lambda url:futures.append(pool.submit(visit,url,cancel))):
                try:value=local_input.ask_local('secret','<script>',ttl=6)
                except local_input.LocalCancelled:value=None
            target=futures[0].result()
            require(value==(None if cancel else secret),'submit/cancel')
            with socket.socket() as client:
                client.settimeout(1)
                require(client.connect_ex((target.hostname,target.port))!=0,'listener closed')
    print('PASS · local-only submission, foreign host/origin, nonce, cancellation and shutdown')


def test_connection(tmp):
    root='https://example.invalid'
    endpoint=root+'/v1/chat/completions'
    for value in (root,root+'/',root+'/v1/',endpoint,endpoint+'/',root+':443'):
        require(connect.normalize(value)==endpoint,'API root')
    require(connect.models_url(root+'/proxy/v1')==root+'/proxy/v1/models','prefix preserved')
    for value in ('http://example.invalid',root+'/console/token','https://x@example.invalid',
                  root+'?key=value',root+'/v1#x',root+'/../v1',root+'/%2e/v1',root+':99999',root+'\\other/v1'):
        try:connect.normalize(value)
        except ValueError:pass
        else:raise AssertionError('ambiguous endpoint accepted')
    secret=secrets.token_hex(20)
    def reply(status,obj):
        raw=json.dumps(obj).encode()
        data=(f'HTTP/1.1 {status} X\r\nContent-Length: {len(raw)}\r\n'
              'Location: https://other.invalid\r\nRetry-After: 10\r\n\r\n').encode()+raw
        def open_mock(self):
            require(self.host=='example.invalid','destination')
            self.sock=Wire(data)
        return patch.object(transport.Connection,'connect',open_mock)
    for status,reason in [(401,'authentication'),(403,'permission'),(404,'catalog_unsupported'),
                          (302,'redirect'),(429,'rate_limit'),(503,'upstream_503'),(200,'catalog_invalid')]:
        with reply(status,{}):
            result=connect.discover(endpoint,secret)
            require(result['reason']==reason,'catalogue error')
            if status==429:require(result['retry_after_s']==10,'honour cooldown')
    with reply(200,{'error':{'code':'invalid_api_key','message':secret}}):
        result=connect.discover(endpoint,secret)
        require(result['reason']=='authentication' and secret not in str(result),'in-band credential echo')
    listing=dict(data=[dict(id=x) for x in ('demo','demo','demo2',secret,'bad\nvalue')])
    with reply(200,listing),patch.object(Wire,'sendall',autospec=True) as send:
        require(connect.discover(endpoint,secret)['models']==['demo','demo2'],'listed IDs')
        wire=b''.join(c.args[1] for c in send.call_args_list)
        require(wire.startswith(b'GET /v1/models ') and wire.count(secret.encode())==1,'catalogue authorization')
    catalogue_url=root+'/proxy/v1/models'
    require(connect.normalize(catalogue_url,catalogue_only=True)==root+'/proxy/v1/chat/completions',
            'compatible catalogue URL uses bearer')
    require(connect.normalize(catalogue_url,'gemini',catalogue_only=True)==catalogue_url,
            'explicit Gemini keeps native catalogue')
    context=json.dumps(dict(endpoint=catalogue_url,key=secret))
    catalogue_fixture=dict(data=[dict(id=x) for x in ('vendor/claude-demo','anthropic/sonnet-demo',
                     'demo-gemini','otherclaude-demo','claudette-demo',secret)])
    with reply(200,catalogue_fixture),patch.object(Wire,'sendall',autospec=True) as send, \
         patch.dict(os.environ,{'MODEL_AUDIT_CONTEXT':context},clear=True), \
         patch.object(sys,'argv',['audit.py','models','--endpoint',catalogue_url,'--family','Claude']), \
         patch.object(audit,'request',side_effect=AssertionError('catalogue must not generate')), \
         redirect_stdout(StringIO()) as result:
        require(audit.main()==0,'filtered catalogue via bound context')
        report=json.loads(result.getvalue())
        require(report==dict(models=['anthropic/sonnet-demo','vendor/claude-demo'],attempted=0,
                             catalog_requests=1,total_models=5,family='claude',matched=2),
                'keep exact IDs and report family coverage')
        wire=b''.join(c.args[1] for c in send.call_args_list)
        require(wire.count(b'GET /proxy/v1/models ')==1 and b'Authorization: Bearer ' in wire
                and b'x-goog-api-key:' not in wire and secret not in result.getvalue(),
                'one same-origin bearer GET, no model generation or secret output')
    with patch.object(connect.sys,'platform','darwin'),patch.object(connect.subprocess,'run') as run:
        run.return_value=Namespace(returncode=0,stdout=(secret+'\n').encode(),stderr=b'')
        require(audit.credential('dialog',endpoint)==secret and secret not in str(run.call_args),'dialog secret')
        require(audit.credential('keychain',endpoint)==secret and endpoint in run.call_args.args[0],'keychain scope')
        run.return_value=Namespace(returncode=1,stdout=b'',stderr=b'(-128)')
        try:audit.credential('dialog',endpoint)
        except connect.Cancelled:pass
        else:raise AssertionError('cancel ignored')
    a=Namespace(stage='suite',stages='quick,speed,public,svg',model='claude-fable-5-2',endpoint=endpoint,
                ids=None,repeat=1,timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,
                credential='dialog',out=tmp/'interactive',check_model=True)
    jobs,info,digest=audit.suite_plan(a)
    require(len(jobs)==15 and len(set(m['request_sha'] for m,b in jobs))==13,'bounded, distinct jobs')
    require(info['output_cap']==112640 and [m['case'] for m,b in jobs[-4:]]==['P1','P2','P3','U1'],'budget')
    a.speed_repeat=2
    a.extra_svg=True
    expanded,_,_=audit.suite_plan(a)
    require([m['case'] for m,b in expanded[-2:]]==['D1','D2'],'drawing variety')
    require([m['mode'] for m,b in expanded if m['case']=='CALC']==['JSON','SSE','SSE','JSON'],'counterbalance')
    a.speed_repeat=1
    a.extra_svg=False
    a.check_model=False
    require(audit.suite_plan(a)[2]!=digest,'lookup scope bound to plan')
    a.check_model=True
    a.model=None
    with patch.dict(os.environ,{},clear=True),reply(200,listing),patch.object(audit,'dialog',return_value=secret) as hidden, \
         patch.object(audit,'ask',side_effect=['demo','yes']),patch.object(audit.time,'sleep'), \
         patch.object(audit,'request',return_value=dict(endpoint=endpoint,model='demo',sec=1,status=200,
                     verdict='complete',visible_text='sample')) as send,redirect_stdout(StringIO()) as out:
        require(audit.interactive(a)==0 and hidden.call_count==1 and send.call_count==10,'single input, unsupported public skipped')
        require(secret not in out.getvalue() and all(secret.encode() not in f.read_bytes() for f in a.out.iterdir()),'private run')
        decision=json.loads((a.out/'decision.json').read_text())
        require(decision['model_list_match'] and decision['skipped_stages']==['public'],'scope report')
    a.out=tmp/'stopped'
    with patch.object(audit,'request',side_effect=AssertionError('must not charge')), \
         patch.object(audit,'dialog',return_value=secret),redirect_stdout(StringIO()):
        with reply(200,dict(data=[dict(id='other')])):
            require(audit.interactive(a)==6 and not a.out.exists(),'no automatic replacement')
        with reply(401,{}):require(audit.interactive(a)==6,'auth stop')
        with reply(404,{}),patch.object(audit,'ask',return_value='no'):
            try:audit.interactive(a)
            except connect.Cancelled:pass
            else:raise AssertionError('ran without confirmation')
        require(not a.out.exists(),'no output after decline')


def test_start_command(tmp):
    url='https://example.invalid/v1/chat/completions'
    model='claude-fable-5-2'
    secret=secrets.token_hex(20)
    out=tmp/'guided'
    def local_input(kind,label,choices=(),window=False):
        return {'address':'https://example.invalid','select':model,'confirm':'yes'}[kind]
    args=['audit.py','start','--credential','dialog','--out',str(out)]
    received=dict(endpoint=url,model=model,status=200,sec=1,verdict='complete',visible_text='example')
    with patch.dict(os.environ,{},clear=True),patch.object(sys,'argv',args),patch.object(audit,'ask',side_effect=local_input), \
         patch.object(audit,'dialog',return_value=secret) as hidden,patch.object(audit.time,'sleep'), \
         patch.object(audit,'discover',return_value={'models':[model]}) as lookup, \
         patch.object(audit,'request',return_value=received) as send,redirect_stdout(StringIO()) as stdout:
        require(audit.main()==0 and hidden.call_count==lookup.call_count==1,'guided entry')
        require(send.call_count==15 and all(c.args[0]==url and c.args[2]==secret for c in send.call_args_list),'bound suite')
        require(secret not in stdout.getvalue() and not any(secret.encode() in f.read_bytes() for f in out.iterdir()),'private output')
        require((out/'report.html').is_file() and (out/'comparison.csv').is_file(),'suite report')
    require(json.loads((out/'catalogue.json').read_text())['models']==[model],'catalogue')
    args=['audit.py','start','--model',model+',demo','--stages','public','--endpoint',url,
          '--out',str(tmp/'multi'),'--credential','dialog']
    truncated=received|dict(verdict='length_partial',finish='length')
    with patch.dict(os.environ,{},clear=True),patch.object(sys,'argv',args),patch.object(audit,'ask',return_value='yes'), \
         patch.object(audit,'dialog',return_value=secret) as hidden,patch.object(audit.time,'sleep'), \
         patch.object(audit,'discover',return_value={'models':[model,'demo']}) as lookup, \
         patch.object(audit,'request',side_effect=[truncated]+[received]*5) as send,redirect_stdout(StringIO()):
        require(audit.main()==0 and hidden.call_count==lookup.call_count==1,'one authorization')
        bodies=[c.args[1] for c in send.call_args_list]
        require([b['model'] for b in bodies]==[model]*3+['demo']*3,'continue after length')
        require(len((tmp/'multi'/'cross-model.csv').read_text().splitlines())==4,'three matched rows')
        require([b['messages'] for b in bodies[:3]]==[b['messages'] for b in bodies[3:]],'same controls')
    env=dict(MODEL_AUDIT_ENDPOINT=url,MODEL_AUDIT_MODEL=model)
    base=['audit.py','plan','suite','--stages','quick,speed','--check-model']
    with patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',base),redirect_stdout(StringIO()) as plan:
        audit.main()
        digest=plan.getvalue().split()[-1]
    cmd=['audit.py','live',*base[2:],'--credential','env','--send',digest,'--out',str(tmp/'blocked')]
    with patch.dict(os.environ,env|dict(MODEL_AUDIT_API_KEY=secret),clear=True),patch.object(sys,'argv',cmd), \
         patch.object(audit,'discover',return_value={'models':['different-model']}), \
         patch.object(audit,'request',side_effect=AssertionError('model mismatch')),redirect_stdout(StringIO()) as out:
        require(audit.main()==6 and json.loads(out.getvalue())['skipped']==6,'unattended mismatch')


def test_connection_import(tmp):
    token=secrets.token_hex(18)
    root='https://example.invalid'
    record=dict(_type='newapi_channel_conn',key=token,url=root)
    raw=json.dumps(record)
    target=root+'/v1/messages'
    require(connect.parse_connection(raw,'anthropic')==(target,token),'import target')
    with patch.object(audit,'dialog',return_value=raw):
        require(audit.credential('dialog',target)==token,'paste in key field')
    for bad in [raw[:-1],raw[:-1]+',"url":"https://other.invalid"}',
                json.dumps(record|{'url':'https://other.invalid'}),json.dumps(record|{'key':'***'}),
                json.dumps(record|{'extra':True}),json.dumps(record|{'_type':'unknown'})]:
        try:connect.parse_connection(bad,expected=target)
        except connect.CredentialError as err:require(token not in str(err),'secret reflected')
        else:raise AssertionError('invalid connection')
    args=['audit.py','start','--credential','dialog','--connection','--stages','quick','--api','anthropic','--out',str(tmp/'import')]
    with patch.dict(os.environ,{},clear=True),patch.object(sys,'argv',args),patch.object(audit,'dialog',return_value=raw), \
         patch.object(audit,'ask',side_effect=['no','yes','demo','yes']),patch.object(audit.time,'sleep'), \
         patch.object(audit,'discover',return_value={'models':['demo']}) as lookup, \
         patch.object(audit,'request',return_value=dict(endpoint=target,model='demo',sec=1,status=200,
                       verdict='complete',visible_text='OK')) as send,redirect_stdout(StringIO()) as log:
        try:audit.main()
        except connect.Cancelled:pass
        else:raise AssertionError('connection confirmation bypassed')
        require(not lookup.called and not send.called,'cancel before discovery')
        require(audit.main()==0 and lookup.call_count==1 and send.call_count==2,'import flow')
        require(lookup.call_args.args==(target,token) and send.call_args.args[0]==target,'same target')
        require(token not in log.getvalue() and all(token.encode() not in f.read_bytes()
                for f in (tmp/'import').iterdir()),'no persisted credentials')


def test_runtime_context(tmp):
    secret=secrets.token_hex(20)
    root='https://example.invalid'
    endpoint=root+'/v1/messages'
    ctx=dict(url=root,model='demo',api='anthropic',stages=['quick'])
    conn=dict(_type='newapi_channel_conn',url=root,key=secret)
    result=dict(status=200,endpoint=endpoint,model='demo',sec=1,verdict='complete',visible_text='1382')
    cmd=['audit.py','plan','suite']
    with patch.dict(os.environ,{'MODEL_AUDIT_CONTEXT':json.dumps(ctx)},clear=True), \
         patch.object(sys,'argv',cmd),redirect_stdout(StringIO()) as log:
        audit.main()
        digest=log.getvalue().split()[-1]
        require(endpoint in log.getvalue() and 'MODEL_AUDIT_CONTEXT' not in os.environ,'context preview')
    args=['audit.py','live','suite','--context-stdin','--send',digest,'--out',str(tmp/'context')]
    read,write=os.pipe()
    with os.fdopen(write,'w') as pipe:pipe.write(json.dumps(ctx|dict(connection=conn))+'\n')
    with os.fdopen(read) as pipe,patch.object(sys,'stdin',pipe),patch.object(sys,'argv',args), \
         patch.object(audit,'credential',side_effect=AssertionError('duplicate credential input')), \
         patch.object(audit,'ask',side_effect=AssertionError('unexpected prompt')),patch.object(audit.time,'sleep'), \
         patch.object(audit,'request',return_value=result) as send,redirect_stdout(StringIO()) as log:
        require(audit.main()==0 and send.call_count==2,'noninteractive context')
        require(all(c.args[0]==endpoint and c.args[2]==secret for c in send.call_args_list),'bound key')
        require(secret not in log.getvalue() and all(secret.encode() not in f.read_bytes()
                for f in (tmp/'context').iterdir()),'no context leak')
    for name,context,questions in [('partial',ctx,['yes']),('full',ctx|dict(key=secret),['yes','yes'])]:
        args=['audit.py','start','--credential','dialog','--out',str(tmp/name)]
        with patch.dict(os.environ,{'MODEL_AUDIT_CONTEXT':json.dumps(context)},clear=True), \
             patch.object(sys,'argv',args),patch.object(audit,'ask',side_effect=questions) as ask, \
             patch.object(audit,'dialog',return_value=secret) as hidden,patch.object(audit.time,'sleep'), \
             patch.object(audit,'discover',return_value={'models':['demo']}) as get, \
             patch.object(audit,'request',return_value=result) as send,redirect_stdout(StringIO()) as log:
            require(audit.main()==0 and get.call_args.args==(endpoint,secret) and send.call_count==2,'mixed inputs')
            require(hidden.call_count==int(name=='partial') and all(c.args[0]=='confirm' for c in ask.call_args_list),'only missing fields')
            require(secret not in log.getvalue() and secret not in str(ask.call_args_list),'no echo')
    for bad in [dict(key=secret),ctx|dict(url='https://other.invalid',key=secret),
                ctx|dict(key=secret,connection=conn),ctx|dict(model='wrong'),ctx|dict(stages=['speed']),
                ctx|dict(key=secret,send='auto'),dict(messages=[secret])]:
        args=['audit.py','start','--model','demo','--endpoint',endpoint,'--stages','quick']
        with patch.dict(os.environ,{'MODEL_AUDIT_CONTEXT':json.dumps(bad)},clear=True), \
             patch.object(sys,'argv',args),patch.object(audit,'discover',side_effect=AssertionError('wrong target')):
            try:audit.main()
            except connect.CredentialError as exc:require(secret not in str(exc),'safe rejection')
            else:raise AssertionError('ambiguous context accepted')
    for env,extra in [
        ({'MODEL_AUDIT_CONTEXT':json.dumps(ctx|dict(key=secret))},['--connection']),
        ({'MODEL_AUDIT_CONTEXT':json.dumps(ctx),'MODEL_AUDIT_ENDPOINT':'https://other.invalid',
          'MODEL_AUDIT_API_KEY':secret},[])]:
        with patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',['audit.py','start']+extra), \
             patch.object(audit,'ask',side_effect=AssertionError('unexpected prompt')), \
             patch.object(audit,'discover',side_effect=AssertionError('unexpected network')):
            try:audit.main()
            except connect.CredentialError as exc:require(secret not in str(exc),'credential conflict')
            else:raise AssertionError('conflicting credential source accepted')
    with patch.dict(os.environ,{'MODEL_AUDIT_CONTEXT':json.dumps(conn)},clear=True), \
         patch.object(sys,'argv',['audit.py','models']),patch.object(audit,'discover',return_value={'models':['demo']}) as get, \
         redirect_stdout(StringIO()) as log:
        require(audit.main()==0 and get.call_args.args==(root+'/v1/chat/completions',secret),'New API context')
        require(secret not in log.getvalue(),'no key in listing')


def test_resume(tmp):
    import checkpoint
    url='https://example.invalid/v1/chat/completions'
    a=Namespace(stage='svg',model='demo',endpoint=url,ids=None,repeat=1,timeout=5,
                interval=0,mode='auto',cap=None,effort='auto',no_usage=False,credential='auto',out=tmp/'restart')
    token=secrets.token_hex(20)
    jobs,info,a.send=audit.plan(a)
    sample=dict(status=200,model='demo',endpoint=url,sec=1,visible_text='sample',verdict='complete')
    with redirect_stdout(StringIO()),patch.object(audit,'request',side_effect=[sample,RuntimeError('power loss')]):
        try:audit.live(a,jobs,info,a.send,token)
        except RuntimeError:pass
        else:raise AssertionError('expected interruption')
    a.resume=True
    with patch.object(audit,'request',side_effect=AssertionError('unsafe resend')):
        try:audit.live(a,jobs,info,a.send,token)
        except ValueError as e:require('未知' in str(e),'uncertain classified')
        else:raise AssertionError('uncertain replayed')
        changed=info|dict(versions={})
        try:audit.live(a,jobs,changed,a.send,token)
        except ValueError:pass
        else:raise AssertionError('executor change accepted')
    a.skip_uncertain=True
    with redirect_stdout(StringIO()),patch.object(audit,'request',return_value=sample) as send:
        require(audit.live(a,jobs,info,a.send,token)==0 and send.call_count==2,'remaining P3 and U1')
        rows=list(audit.readlog(a.out/'results.jsonl'))
        require([r['case'] for r in rows]==['P1','P2','P3','U1'] and rows[1]['verdict']=='unknown','repeat positions')
        checkpoint.mark(a.out,a.send,3,jobs[3][0])
        require(audit.live(a,jobs,info,a.send,token)==0 and send.call_count==2,'fsync before marker')
        with checkpoint.locked(a.out):
            try:audit.live(a,jobs,info,a.send,token)
            except ValueError:pass
            else:raise AssertionError('concurrent resume')
        require(token not in ''.join(f.read_text() for f in a.out.iterdir()),'credential not in state')


def test_quality(tmp):
    import visual
    red='<svg viewBox="0 0 100 100"><circle cx="50" cy="50" r="30" fill="red"/></svg>'
    require(visual.safe_image(red),'passive circle')
    for bad in ['<use href="#s"/>','<script/>','<image href="local"/>','<g style="fill:url(a)"/>',
                '<path onclick="x"/>','<path fill="u&#114;l(https://example.invalid)"/>']:
        require(not visual.safe_image('<svg>'+bad+'</svg>'),'blocked external or active content')
    a=dict(id='A',endpoint='example',model='demo',task='Word Art',target='ABC',public_answer='ABC',public_model='demo',
           stratum='contrast',status=200,verdict='complete',grade='correct',answer='ABC',sec=1)
    rows=[a,a|dict(grade='wrong',stratum='single'),a|dict(verdict='length_empty',grade=None,visible=False,
          reason_frames=3,rt=0,ct=4096),a|dict(grade='wrong',public_answer='X',stratum='challenge')]
    metrics=report.summary([report.derive(r) for r in rows])
    require([metrics[k] for k in ('delivery_pct','delivered_accuracy_pct','e2e_pct','retention_pct')]==[75,33.33,25,50],'denominators')
    flags=report.derive(rows[2])['flags']
    require(all(k in flags for k in ('推理帧','无正文','高输出')),'token warnings')
    require(report.summary([report.derive(rows[3])])['retention_pct'] is None,'no challenge in core')
    if '--raster' in sys.argv:
        case=a|dict(task='SVG',visible_text=red,grade='review')
        report.write(tmp,[case,case|dict(id='B',visible_text='<svg></svg>')],'Raster')
        require((tmp/'visual-0001.png').read_bytes().startswith(b'\x89PNG'),'PNG output')
        page=(tmp/'report.html').read_text()
        require('4/4' in page and '0/4' in page and '<svg' not in page,'visual controls')


def test_public_panels():
    import panels
    names=['claude-fable-5-1','claude-fable-5-2','claude-opus-5-5']
    names+=['gemini-4-'+n for n in ('argon','argon-vertex','carbon','carbon-eap','hydrogen','neon')]
    records=panels.load()
    original={v['reference_sha'] for v in prepare.bundled().items.values()}
    valid=set()
    for h,d in records.items():
        if d['panel']!='contrast-four':
            require(h not in original,'holdout intersects core')
            valid.update(r[0] for g in d['groups'].values() for r in g['valid'])
        if d['task']==four.TASK:
            for col in range(7):
                row=dict(task=four.TASK,target='|'.join(map(str,d['answers'])),gold_columns=d['answers'],
                         verdict='complete',visible_text='Final Answer: '+str(col))
                audit.grade(row,{})
                require((row['grade']=='correct')==(col in d['answers']),'all and only optimal columns')
    old={r[0] for group in four.matrix().values() for d in group.values() for r in d['valid']}
    require(not valid&old,'holdout source overlap')
    for name in names:
        choices=panels.pick('contrast-four',[name])
        boards=[records[h]['board_sha'] for h,_ in choices]
        require(len(boards)==len(set(boards))>0,'mirror deduplication')
        for h,peer in choices:
            d=records[h]
            owner=panels.model_name(d,name)
            require(min(len(d['groups'][m]['valid']) for m in (owner,peer))>=3,'small sample')
            require(panels.rates(d)[owner]>=.8 and panels.rates(d)[peer]<=.4,'contrast threshold')
    require(len(panels.pick('contrast-four',names[:2],unique=True))==1,'one single answer')
    require(len(panels.pick('contrast-four',names[:2]))==9,'full intersection')
    require(len(panels.pick('contrast-four',names[:3]))==7,'three models')
    require(not panels.pick('verify-art',names[:2]),'never match on keyword')
    require(not panels.pick('contrast-four',names[:2],fit=(512,210)),'no silent fill')
    a=Namespace(stage='suite',stages='public',model=','.join(names[:2]),endpoint=None,
         ids=None,repeat=1,timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,check_model=False,
         reference=None,baseline=None,paired=False,contrast_only=False,sample=12,with_challenge=False,evidence=None,
         panel='contrast-four',fit_budget=False,single_gold=False)
    jobs,info,digest=audit.suite_plan(a)
    require(len(jobs)==18 and info['sampling']['shortfall']==3,'no fill')
    for (x,p),(y,q) in zip(jobs[:9],jobs[9:]):
        require(x['payload']==y['payload'] and p['messages']==q['messages']==prepare.one(records[x['reference_sha']]['question']),'original input only')
        require(x['public_model']!=y['public_model'] and x['baseline_model']==y['baseline_model'],'common baseline')
    a.fit_budget=True
    jobs,_,changed=audit.suite_plan(a)
    require(len(jobs)==10 and changed!=digest and all(v['joint_covered']==v['ref_n'] for v,_ in jobs),'fit before selection')
    a.fit_budget=False
    a.panel='verify-art'
    a.model=names[2]
    del a.paired_models
    attest,_,_=audit.suite_plan(a)
    require(len(attest)==10 and any(v['ref_hits']==0 for v,_ in attest),'retain missed answers')


def test_paired(tmp):
    import csv
    models='claude-fable-5-1,claude-fable-5-2'
    args=['audit.py','plan','suite','--model',models,'--stages','public','--paired','--contrast-only']
    with patch.dict(os.environ,{},clear=True),patch.object(sys,'argv',args),redirect_stdout(StringIO()) as buf:
        audit.main()
    text=buf.getvalue()
    require(all(x in text for x in ('6/6','10/10','2/6','8/10','3600','108000','shortfall','F126472955-10-0')),'paired preview')
    a=Namespace(stage='suite',stages='public',model=models,endpoint='https://example.invalid/v1/chat/completions',
         ids=None,repeat=1,timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,check_model=False,
         reference=None,baseline=None,paired=True,contrast_only=True,sample=3,with_challenge=False,evidence=None,out=tmp/'paired')
    jobs,info,digest=audit.suite_plan(a)
    require(len(jobs)==2 and info['sampling']['shortfall']==2 and jobs[0][1]['messages']==jobs[1][1]['messages'],'strict intersection')
    for (m,b),n,covered in zip(jobs,[6,10],[2,8]):
        require(m['ref_n']==m['ref_hits']==m['ref_attempts']==n and m['joint_covered']==covered,'same-model budget')
        require(m['baseline_hits']==0 and m['baseline_n']==4 and m['ref_input_tokens']=='423','third model')
    a.cap=32768
    a.timeout=480
    expanded,_,new_digest=audit.suite_plan(a)
    require(digest!=new_digest and all(m['joint_covered']==m['ref_n'] for m,b in expanded),'budget changes require consent')
    a.baseline='unknown'
    try:audit.suite_plan(a)
    except ValueError:pass
    else:raise AssertionError('missing baseline silently replaced')
    a.baseline=None
    a.timeout=210
    a.cap=None
    row=dict(status=200,verdict='length_empty',endpoint=a.endpoint,sec=1,visible=False,visible_text='',
             ct=8192,pt=423,rt=0,finish='length',terminal_count=1,reason_frames=1)
    with patch.object(audit,'request',return_value=row) as send,redirect_stdout(StringIO()):
        require(audit.execute(a,jobs,info,secrets.token_hex(20))==0 and send.call_count==2,'execution finished')
    decision=json.loads((a.out/'decision.json').read_text())
    require(decision['item_failures']==2 and decision['accuracy_pct'] is None and decision['scorable']==0,'no score')
    def read(name):
        with (a.out/name).open(encoding='utf-8-sig') as f:return list(csv.DictReader(f))
    stats=read('summary.csv')
    require(len(stats)==2 and all(r['accuracy_pct']=='' and float(r['delivery_pct'])==float(r['e2e_pct'])==0 for r in stats),'empty denominator')
    require(read('cross-model.csv')[0]['accuracy_delta_pp']=='','no empty pair delta')
    require(all('触顶无正文' in r['flags'] and r['executor'] and r['bank_sha'] and r['format_ok']=='' for r in read('conditions.csv')),'joint warning')
    one=jobs[0][0]|row|dict(model='demo',executor='x',bank_sha='y')
    require(len(report.write(tmp,[one,one|dict(executor='z')],'offline'))==2,'do not pool versions')


def test_snapshot(tmp):
    bank=prepare.bundled()
    require(Counter(v['task'] for v in bank.items.values())=={'Word Art':22,'Word Association':13,four.TASK:60},'public types')
    allowed={'id','payload','nmsg','input_chars','source_id','stage','mode','task','url','locator',
             'game_version','module_version','reference_sha','public_model','public_s','public_first',
             'public_pt','public_ct','public_rt','public_total','public_finish','public_action','public_answer',
             'target','role','round','opening','solver_scores','panel','tier','peer','observed','control','peer_count'}
    for k,v in bank.items.items():
        require(set(v)<=allowed and v['url'].startswith(prepare.WEB) and v['source_id'].isdigit(),'public fields')
        require(v['public_model'] and v['public_answer'] and v['public_s']>=0 and v['public_pt']>0,'benchmark')
        require(('target' in v)==(v['task'] in ('Word Art',four.TASK)),'open-ended scoring')
    a=Namespace(stage='public',model='claude-fable-5-2',endpoint=None,ids=None,repeat=1,
                timeout=30,interval=0,mode='auto',cap=None,effort='auto',no_usage=False)
    import selection
    inventory=list(selection.inventory(bank.items,{},None,None,3,False))
    require(len(inventory)==95 and len({v['payload'] for v in inventory})==95,'unique message hashes')
    require(not any(v['selected'] and v['stratum']=='challenge' for v in inventory),'no default challenges')
    combined=[]
    for model in ('claude-fable-5-1','claude-fable-5-2','claude-opus-5-5'):
        a.model=model
        jobs,info,_=audit.plan(a)
        require([m['stratum'] for m,b in jobs]==['contrast','stable','variable'],'default layers')
        require({v['id'] for v in inventory if v['selected'] and prepare.model_match(model,v['public_model'])}==
                {m['case'] for m,b in jobs},'inventory agrees with plan')
        for m,b in jobs:
            require(prepare.model_match(model,m['public_model']) and m['panel']=='main','same model panel')
            require(m['target']==m['public_answer'] and m['ref_n']>=3 and m['baseline_n']>=3,'repeated references')
            for ans,grade in [('Final Answer: '+m['target'],'correct'),('Final Answer: '+str((int(m['target'])+1)%7),'wrong'),
                              ('Final Answer: 2 extra','review')]:
                row=m|dict(visible_text=ans,verdict='complete',model=model)
                audit.grade(row,b)
                require(row['grade']==grade,'move grade')
                if grade=='correct':require(report.derive(row)['public_exact'],'reference compared')
        a.sample=20
        a.contrast_only=True
        probe,_,_=audit.plan(a)
        require(len(probe)=={'claude-fable-5-1':5,'claude-fable-5-2':8,'claude-opus-5-5':3}[model] and
                all(m['ref_rate']>=.8 and m['baseline_rate']<=.4 and m['stratum']=='contrast' for m,b in probe),'no backfill')
        a.contrast_only=False
        a.with_challenge=True
        a.panel='main'
        panel,_,_=audit.plan(a)
        combined.extend(m for m,b in panel)
        a.panel=None
        all_cases,_,_=audit.plan(a)
        require(len(all_cases)==20 and all(m['task']==four.TASK for m,b in all_cases),'full model set')
        a.sample=3
        a.with_challenge=False
    require(len({m['payload'] for m in combined})==40 and Counter(m['stratum'] for m in combined)==
            dict(stable=16,contrast=14,variable=6,challenge=4),'whole cohort quotas')
    a.model='claude-fable-5-1'
    legacy={k:v for k,v in bank.items.items() if v['task']!=four.TASK}
    anchor=list(selection.inventory(legacy,{},None,a.model,3,False))
    require({r['target'] for r in anchor if r['selected']}=={'TORCH','BODYGUARD'},'word art floor effect')
    require(selection.quotas(20,True)==dict(stable=8,contrast=7,variable=3,challenge=2),'target weights')
    v=next(row for row in legacy.values() if row.get('target')=='TORCH')
    records={v['payload']:[dict(model=model,answer=answer,source=str(i)) for i,(model,answer) in enumerate(
        [(a.model,v['target'])]*2+[('baseline','wrong')]*3)]}
    require(selection.describe(v,records,'baseline')['stratum']=='contrast','confirmed contrast')
    single=list(selection.inventory(legacy,records,'baseline',a.model,1,False))
    require([r['stratum'] for r in single if r['selected']]==['contrast'],'one-slot discriminative priority')
    records[v['payload']].pop()
    require(selection.describe(v,records,'baseline')['stratum']=='stable','insufficient contrast evidence')
    records[v['payload']][0]['answer']='wrong'
    require(selection.describe(v,records,'baseline')['stratum']=='variable','observed variation')
    a.model='unlisted'
    try:audit.plan(a)
    except ValueError:pass
    else:raise AssertionError('silent model switch')
    a.ids=','.join(bank.items)
    jobs,_,_=audit.plan(a)
    require(len(jobs)==95,'explicit subset')
    for v,body in jobs:
        require(prepare.packed(body['messages'])==bank.payload[v['payload']],'only original question sent')
        require('跨型号' in v['reference_scope'],'scope')
        require(not (set(body)&allowed),'no reference metadata on wire')
    found=list(compare.enrich([dict(payload=v['payload'],model=a.model) for v,_ in jobs],bank.items))
    require([r['matched_case'] for r in found]==list(bank.items),'offline comparison')
    sel=Namespace(stage='public',game='word-art',public_model='claude-fable-5-2',role='clue',round=1,
                  ids=None,source=None,archive=None,episodes=None,online=False,count=3,scan=None,offset=0)
    with patch.object(prepare.subprocess,'check_output',side_effect=AssertionError('no network by default')):
        chosen=prepare.Bank()
        prepare.prepare_game(sel,chosen)
        require(len(chosen.items)==3,'offline selection')
    sel.online=True
    with patch.object(prepare.subprocess,'check_output',side_effect=prepare.subprocess.CalledProcessError(6,'curl')):
        recovered=prepare.Bank()
        prepare.prepare_game(sel,recovered)
        require(recovered.items==chosen.items and recovered.payload==chosen.payload,'DNS fallback')
        sel.round=99
        try:prepare.prepare_game(sel,prepare.Bank())
        except ValueError:pass
        else:raise AssertionError('round filter dropped')
    broken=tmp/'broken.json'
    broken.write_bytes(prepare.SNAPSHOT.read_bytes()+b' ')
    with patch.object(prepare,'SNAPSHOT',broken):
        try:prepare.bundled()
        except ValueError:pass
        else:raise AssertionError('accepted altered snapshot')


def test_zip64():
    stream=BytesIO()
    with patch.object(zipfile,'ZIP64_LIMIT',64),zipfile.ZipFile(stream,'w') as z:
        z.writestr('1.json',b'{}')
        z.writestr('2.json',b'x'*70000)
    data=stream.getvalue()
    def read_range(game,interval,limit):
        if interval.startswith('-'):return data[-limit:]
        start,end=map(int,interval.split('-'))
        return data[start:end+1]
    with patch.object(prepare,'web_range',read_range),zipfile.ZipFile(prepare.PublicZip('word-art')) as z:
        require(z.read('1.json')==b'{}','ZIP64 member via partial reads')


def test_metering():
    base=dict(id='x',status=200,mode='SSE',api='chat',model='sample',endpoint='local',
              done=True,terminal_count=1,finish='stop',verdict='complete',visible=True,grade='wrong',
              pt=3,first=42,first_body=1,sec=50,cap=8,public_model='sample@default',
              payload='fixture',answer='oops',target='ok',ref_n=7,ref_output_p50=2,ref_output_p90=4)
    source=[base|dict(ct=(3*n+1)//2,rt=1,text_tokens=n-1) for n in (4,5,6,7)]
    rows=[report.derive(x) for x in source+[base|dict(ct=11,rt=1,text_tokens=10),base|dict(ct=3)]]
    group,=evidence.metering(rows)
    require((group['comparable'],group['pattern'],group['hits'],group['over_cap'])==(5,'1.5x',4,3),'rounding and missing parts')
    require(rows[0]['body_to_first']==41 and rows[0]['ct_vs_p90']==1.5 and 'reported_tokens_per_s' not in rows[0],'wait vs ambiguous throughput')
    interrupted=report.derive(source[0]|dict(done=False,terminal_count=0,verdict='inband_error',error='stopped',usage=True,usage_state='complete'))
    require(interrupted['usage_finality']=='provisional' and not interrupted['usage'] and 'ct_vs_p50' not in interrupted,'unconfirmed usage')
    require(next(evidence.metering([interrupted]))['comparable']==0,'no provisional multiplier')
    require(not list(evidence.repeated_errors([rows[0],interrupted])),'exclude partial answers')
    require(next(evidence.repeated_errors(rows))['independent_inputs']==1,'same input counted once')
    capped=report.derive(source[0]|dict(verdict='length_empty',finish='length',visible=False))
    require(capped['usage_finality']=='final' and 'ct_vs_p90' not in capped,'final billable counters and incomplete delivery')


def test_experiments():
    a=Namespace(stage='public',model='claude-fable-5-2',endpoint=None,api='chat',ids=None,
        repeat=1,timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,
        sample=1,fit_budget=False,evidence=None,caps='512,8192',efforts=None)
    jobs,info,sign=audit.plan(a)
    require(info['output_cap']==8704 and len(jobs)==2,'sum authorized budgets')
    left,right=[m|dict(batch=sign,model=a.model) for m,_ in jobs]
    left.update(verdict='length_empty')
    right.update(verdict='complete',grade='correct')
    pair,=evidence.experiments([left,right])
    require(pair['transition']=='length_empty → complete' and pair['b_grade']=='correct','compare end states')
    require(not list(evidence.experiments([left,right|dict(batch='other')])),'no cross-plan pairing')
    a.retry_tls=True
    require(audit.plan(a)[2]!=sign,'freeze TLS retry approval')
    a.caps=None
    a.efforts='low,medium,high'
    a.api='anthropic'
    a.adaptive=True
    jobs,info,sign=audit.plan(a)
    require([b['output_config']['effort'] for m,b in jobs]==['low','medium','high'] and
        all(b['thinking']==dict(type='adaptive') and 'reasoning_effort' not in b for m,b in jobs),'native effort')
    a.adaptive=False
    try:audit.plan(a)
    except ValueError:pass
    else:raise AssertionError('silent native adaptation')


def test_tls_reconnect():
    import ssl
    url='https://example.invalid/v1/chat/completions'
    def fake(conn):
        attempts.append(1)
        conn.phase=phase
        if len(attempts)==1 or persistent:raise error()
        conn.sock=Wire(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n'
                       b'{"choices":[{"message":{"content":"OK"},"finish_reason":"stop"}]}')
    for phase,error,allowed,persistent,n in [('tls',ssl.SSLEOFError,True,False,2),
            ('tls',ssl.SSLEOFError,True,True,2),('tls',ssl.SSLEOFError,False,False,1),
            ('tls',ssl.SSLCertVerificationError,True,False,1),('send',ConnectionResetError,True,False,1)]:
        attempts=[]
        with patch.object(transport.Connection,'connect',fake):
            result=transport.request(url,dict(model='test',stream=False,max_tokens=8),'fixture',5,allowed)
        require(len(attempts)==n and len(result.get('handshake_failures',[]))==n-1,'pre-send recovery only')
        require((result['verdict']=='complete')==(n==2 and not persistent),'no replay after a send')


def test_directional():
    import panels
    import panel_inventory
    names=['claude-fable-5-1','claude-fable-5-2']
    a=Namespace(stage='suite',stages='public',model=','.join(names),endpoint=None,ids=None,repeat=1,
        timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,check_model=False,
        reference=None,baseline=None,paired=False,contrast_only=False,sample=6,with_challenge=False,
        evidence=None,panel='contrast-four',fit_budget=False,single_gold=False,directional=True,low_cost=False)
    jobs,info,_=audit.suite_plan(a)
    counts=info['sampling']['directions']
    require(counts['A_high']['selected']==0 and info['sampling']['shortfall']==2,'preserve directional gaps')
    require(len(jobs)==8 and len({m['board_sha'] for m,b in jobs})==4,'deduplicated independent boards')
    for (left,x),(right,y) in zip(jobs[:4],jobs[4:]):
        require(x['messages']==y['messages'] and left['direction']==right['direction'],'same inputs')
        require(left['baseline_n']==right['ref_n'] and left['baseline_hits']==right['ref_hits'],'opposite baseline')
        require(right['ref_rate']>=.8 and (left['ref_rate']<=.4 if left['direction']=='B_high' else left['ref_rate']>=.8),'direction')
    a.directional=False
    a.low_cost=True
    a.model='gemini-4-hydrogen'
    del a.paired_models
    jobs,info,_=audit.suite_plan(a)
    cost=[m['input_p90']+m['output_p90'] for m,b in jobs]
    require(cost and cost==sorted(cost) and all(m['seconds_p90']<=210 and m['output_p90']<=8192 for m,b in jobs),'bounded resource ranking')
    index=list(panel_inventory.reverse_index(a.model))
    require(index and all(prepare.model_match(a.model,r['model']) for r in index),'reverse model lookup')
    require(all('public_answer' not in r for r in index if r['panel'].startswith('verify-')),'held-out outcomes')


def test_facts(tmp):
    path=tmp/'sample.zip'
    with zipfile.ZipFile(path,'w') as z:
        z.writestr('FACTS-Parametric-public.csv','url,query,answer,topic\nsource,Sample one,Secret gold,Sample\nsource,Sample two,Other,Topic\n')
    bank=prepare.Bank()
    prepare.facts(bank,path,'2,1')
    require(list(bank.items)==['FACTS-2','FACTS-1'],'CSV records and order')
    v=bank.items['FACTS-1']
    require(json.loads(bank.payload[v['payload']])==prepare.one('Sample one'),'no answer leakage')
    for text,expected in [(' secret   GOLD ','correct'),('alias','review')]:
        row=v|dict(visible_text=text,verdict='complete')
        audit.grade(row,{})
        require(row['grade']==expected and report.summary([row])['core_n']==0,'only gold, no model baseline')


def test_progression(tmp):
    import panels
    url='https://example.invalid/v1/chat/completions'
    known='claude-fable-5-2'
    for model in ('claude-fable-5-1',known,'claude-opus-5-5','gemini-4-hydrogen'):
        lib,keys,desc,stats=panels.capability_plan(model,5,210)
        require(stats['screen']==3 and stats['holdout']==2,'default evidence slots')
        require(len({desc[k]['board_sha'] for k in keys[:3]})==3,'no mirrored samples')
        for k in keys[:3]:
            v=desc[k]
            require(prepare.model_match(model,v['public_model']) and v['ref_n']>=3 and
                    v['ref_rate']>=.8 and v['baseline_rate']<=.4 and v['baseline_n']>=3,'same model contrast')
            require(v['peer_gap']>=.2 and v['eligible_peers']>=3 and v['joint_covered']>0,'broader comparison')
            require(lib[k]['_messages']==prepare.one(panels.load()[v['reference_sha']]['question']),'public prompt only')
        require(all(desc[k]['stratum']=='holdout' for k in keys[3:]),'independent checks')
    a=Namespace(stage='suite',model=known,endpoint=url,stages='quick,public',ids=None,
        repeat=1,mode='auto',effort='auto',cap=None,interval=0,timeout=210,no_usage=False,
        out=tmp/'step-test',check_model=False)
    jobs,info,digest=audit.suite_plan(a)
    tuned=Namespace(**vars(a))
    tuned.stages=audit.DEFAULT_STAGES
    tuned.sample=4
    tuned.holdouts=1
    tuned.min_gap_pp=15
    tuned.public_cap=16384
    planned,policy,custom=audit.suite_plan(tuned)
    counts=policy['profiles'][known]
    require(counts['screen']==3 and counts['holdout']==1 and counts['min_gap_pp']==15,'custom allocation')
    require(policy['output_cap']==6*1024+4*16384+4*16384,'budget frozen across stages')
    for m,b in planned:
        cap=1024 if m['stage'] in ('quick','speed') else 16384
        require(m['cap']==b['max_tokens']==cap,'per-stage wire cap')
        if m['stage']=='public':
            require(m['peer_gap']>=.15 if m['capability_phase']=='screen' else m['stratum']=='holdout','profile applied')
    tuned.public_cap=32768
    changed,_,signature=audit.suite_plan(tuned)
    require(signature!=custom and all(b['max_tokens']==(32768 if m['stage']=='public' else 16384 if m['stage']=='svg' else 1024)
           for m,b in changed),'only public allowance changes')
    tuned.holdouts=4
    try:audit.suite_plan(tuned)
    except ValueError:pass
    else:raise AssertionError('allocation exceeds budget')
    require(len(jobs)==7 and jobs[2][0]['capability_phase']=='screen','short to screening')
    replies=[]
    for meta,_ in jobs:
        if meta['stage']=='quick':text='1382'
        elif meta['task']==four.TASK:text='Final Answer: '+str(meta['gold_columns'][0])
        else:text=json.dumps({'guess':meta['target']})
        replies.append(dict(status=200,verdict='complete',visible_text=text,endpoint=url,sec=1))
    replies[2].update(verdict='length_empty',visible_text='',finish='length')
    with patch.object(audit,'request',side_effect=replies) as send,redirect_stdout(StringIO()):
        require(audit.execute(a,jobs,info,secrets.token_hex(24))==0 and send.call_count==7,'continue after a single cap hit')
    result=json.loads((a.out/'decision.json').read_text())
    proof,=result['assessment']
    require(proof['quick_hits']==2 and proof['screen_attempted']==3 and proof['screen_rated']==2 and
            proof['screen_hits']==2 and proof['holdout_attempted']==2 and '不足' in proof['finding'],'separate task evidence')
    require('public_scoring' not in result and (a.out/'assessment.csv').is_file(),'avoid mixed score')
    a.out=tmp/'progression-stopped'
    capped=dict(endpoint=url,status=200,sec=1,verdict='length_empty',visible_text='',finish='length')
    with patch.object(audit,'request',return_value=capped) as send,redirect_stdout(StringIO()):
        require(audit.execute(a,jobs,info,secrets.token_hex(24))==3 and send.call_count==2,'no delivery blocks next stage')
        a.resume=True
        require(audit.execute(a,jobs,info,secrets.token_hex(24))==3 and send.call_count==2,'no gate bypass on resume')
    state=json.loads((a.out/'decision.json').read_text())
    require(state['reason']=='quick_no_delivery' and state['skipped']==5,'unexecuted budget')
    a.resume=False
    a.model=known+',unknown-model'
    jobs,info,_=audit.suite_plan(a)
    require(len(jobs)==9 and info['profiles']['unknown-model']['selected']==0,'never borrow a neighbour')
    missing=list(evidence.progression([],info['profiles']))[1]
    require('能力未验证' in missing['finding'] and missing['screen_pct'] is None,'missing reference is not a pass')
    a.model=known
    a.stages='quick'
    jobs,info,_=audit.suite_plan(a)
    require(len(jobs)==2 and 'profiles' not in info,'respect explicit connectivity only')


def test_recency(tmp):
    import panels
    import recency
    timeline=tmp/'periods.json'
    dates=tmp/'episodes.csv'
    dates.write_text('Id,CreateTime,EndTime\n'
        '1,2026-04-01T00:00:00Z,2026-04-01T00:03:00Z\n'
        '2,2026-04-29T10:00:00Z,2026-04-29T10:02:00Z\n'
        '3,2026-05-01T01:00:00+08:00,2026-05-01T01:01:00+08:00\n'
        '4,2026-03-31T23:59:58Z,2026-03-31T23:59:59Z\n'
        '5,2026-03-02T00:00:00Z,2026-03-02T00:00:01Z\n'
        '6,2026-03-10T01:00:00Z,2026-03-10T01:02:00Z\n'
        '7,2026-03-31T23:59:58Z,2026-04-01T00:00:01Z\n'
        '8,2026-05-01T00:00:00Z,2026-05-01T00:02:00Z\n')
    snapshot=recency.build(dates,{str(x) for x in range(1,10)})
    timeline.write_text(json.dumps(snapshot))
    windows=recency.Windows(timeline,'2026-04-30',30)
    rows=[[i,int(i<4),i*10,i,10] for i in range(1,10)]
    result=windows.observations(rows+[rows[0]],[1])
    require((result['recent_n'],result['prior_n'],result['change_pp'])==(3,3,100),'non-overlapping UTC windows')
    require(result['boundary_n']==result['undated_n']==result['future_n']==1,'no guess by ID or archive date')
    require('change_pp' not in windows.observations(rows[1:],[1]),'no trend for tiny samples')
    model='claude-fable-5-2'
    _,keys,desc,_=panels.capability_plan(model,5,210)
    v=desc[keys[0]]
    h=v['reference_sha']
    d=panels.load()[h]
    name=v['public_model']
    n,i=map(int,re.findall(r'\[(\d+)\]',d['locator'])[:2])
    board=list(reversed([list(line) for line in four.position(d['opening']).splitlines()]))
    steps=[[{},{}] for _ in range(n+1)]
    steps[n-1][i]=dict(observation=dict(observationString=json.dumps(dict(current_player='xo'[i],board=board))))
    call=dict(transport_attempts=1,finish_reason='stop',prompt=d['question'],model=name,
              response='Final Answer: 2',duration_secs=1,generation_tokens=4,prompt_tokens=10)
    steps[n][i]=dict(action=dict(submission=2,call_details=[call]),info=dict(actionApplied=2))
    game=dict(name='open_spiel_connect_four',configuration=dict(actTimeout=3600,runTimeout=108000,seed=1),
              module_version=d['module_version'],version=d['game_version'],steps=steps)
    archive=tmp/'public.zip'
    with zipfile.ZipFile(archive,'w') as z:
        for eid in range(1,7):
            game['info']=dict(EpisodeId=eid)
            game['configuration']['seed']=eid
            call.update(model=name if eid!=2 else 'wrong-model',prompt=d['question']+('!' if eid==3 else ''))
            game['version']='other' if eid==4 else d['game_version']
            z.writestr(str(eid)+'.json',json.dumps(game))
    extra=recency.game_updates(archive,panels.load(),{'1'})
    require(extra['updates'][h][name]==[[5,2,4,1,10]],'no mismatched or redundant updates')
    snapshot.update(extra)
    snapshot['periods'].update({str(r[0]):['2026-04-10']*2 for r in d['groups'][name]['valid'][:4]})
    timeline.write_text(json.dumps(snapshot))
    a=Namespace(stage='suite',stages='quick,public',model=model,endpoint=None,
        ids=None,repeat=1,timeout=210,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,check_model=False)
    a.windows=recency.Windows(timeline,'2026-04-30',30)
    jobs,info,digest=audit.suite_plan(a)
    first,body=jobs[2]
    require(first['recent_n']==4 and first['additional_records']==1 and first['prior_n']==1,'date-aware prompt selection')
    require(body['messages']==prepare.one(d['question']),'no date evidence in prompt')
    a.windows=recency.Windows(timeline,'2026-05-31',30)
    other,_,changed=audit.suite_plan(a)
    require(digest!=changed and [m['id'] for m,b in jobs[-2:]]==[m['id'] for m,b in other[-2:]],'bind dates, preserve holdouts')


def test_budget_probe(tmp):
    import panels
    url='https://example.invalid/v1/chat/completions'
    models=['claude-fable-5-1','claude-fable-5-2']
    ids='K9354274c97e7ccc4,K6b141c5ea5cb8c1e,Ka66b2006186ee25f'
    opts=['--endpoint',url,'--model',','.join(models),'--panel','standard-four','--cap','512','--fit-budget']
    picked=opts+['--mirror-pairs','--ids',ids]
    secret=secrets.token_hex(24)
    terminal=dict(endpoint=url,sec=1,status=200,verdict='length_empty',visible_text='',finish='length')
    done=terminal|dict(verdict='complete',visible_text='Final Answer: 0',finish='stop')
    def invoke(args):
        with patch.object(sys,'argv',['audit',*args]),redirect_stdout(StringIO()) as log:
            code=audit.main()
        return code,log.getvalue()
    def reject(args):
        try:invoke(['plan','suite',*args])
        except ValueError:return
        raise AssertionError('invalid plan')
    with patch.dict(os.environ,{},clear=True),patch.object(audit.time,'sleep'):
        plans=['plan','suite']
        _,preview=invoke(plans+opts+['--sample','10'])
        require("'independent_available': 5" in preview and "'available': 8" in preview,'five distinct positions')
        reject(opts+['--ids',ids])
        reject(opts+['--contrast-only'])
        reject(opts+['--cap','1'])
        reject(opts+['--panel','holdout-four'])
        _,both=invoke(plans+picked+['--budget-probe'])
        require(all(v in both for v in ('192/192','58/58','22/22','11/11','65/65','31/31','3072')),'public references and total cap')
        preview_hash=both.strip().split()[-1]
        require(preview_hash!=invoke(plans+picked)[1].strip().split()[-1],'budget probe bound to consent')
        output=tmp/'probe'
        live=['live','suite',*picked,'--budget-probe','--send',preview_hash,'--out',str(output)]
        env=dict(MODEL_AUDIT_API_KEY=secret,MODEL_AUDIT_ENDPOINT=url)
        with patch.dict(os.environ,env),patch.object(audit,'request',side_effect=[terminal,terminal|dict(
                verdict='length_partial',visible_text='partial')]) as send:
            require(invoke(live)[0]==3 and send.call_count==2,'no spending after failed pilot')
            left,right=[call.args[1] for call in send.call_args_list]
            require(left['messages']==right['messages'] and [left['model'],right['model']]==models,'same paid pilot')
        d=json.loads((output/'decision.json').read_text())
        require(d['reason']=='budget_probe_exhausted' and d['skipped']==len(d['unattempted'])==4,'unattempted receipts')
        with patch.dict(os.environ,env),patch.object(audit,'request',side_effect=AssertionError('resume bypass')):
            require(invoke(live+['--resume'])[0]==3,'resume respects pilot')
        with patch.object(audit,'ask',return_value='yes'),patch.object(audit,'dialog',return_value=secret) as hidden,\
             patch.object(audit,'discover',return_value={'models':models}),patch.object(audit,'request',return_value=terminal) as send:
            args=['start',*picked,'--credential','dialog','--out',str(tmp/'fixed')]
            require(invoke(args)[0]==0 and hidden.call_count==1 and send.call_count==6,'fixed authorization')
            require(all(c.args[1]['max_tokens']==512 for c in send.call_args_list),'guided cap')
        with patch.dict(os.environ,env),patch.object(audit,'request',side_effect=[terminal,done]+[done]*4) as send:
            require(invoke(live[:-1]+[str(tmp/'continue')])[0]==0 and send.call_count==6,'one success permits remainder')
        study=opts[:4]+['--panel','study-four','--sample','10']
        held=opts[:4]+['--panel','holdout-four','--sample','6']
        require("'independent_available': 4" in invoke(plans+study)[1],'isolated exploratory set')
        require("'independent_selected': 6" in invoke(plans+held)[1],'shared validation set')
        records=panels.paired_data()
        require(any(rate<1 for d in records.values() if d['panel']=='holdout-four' for rate in panels.rates(d).values()),
                'retain failed public observations')


def test_recordings(tmp):
    import recording
    run=tmp/'raw'
    run.mkdir(mode=0o700)
    secret=secrets.token_hex(24)
    def capture(i,api,raw,code=200,stream=True,missing=0):
        mime='text/event-stream' if stream else 'application/json'
        headers=f'HTTP/1.1 {code} X\r\nContent-Type: {mime}\r\nRequest-Id: demo\r\nContent-Length: {len(raw)+missing}\r\n\r\n'
        def connect(self):self.sock=Wire(headers.encode()+raw)
        with patch.object(transport.Connection,'connect',connect):
            return transport.request('https://example.invalid/v1'+transport.ROUTES[api],
                dict(model='demo',max_tokens=50,stream=stream),secret,10,recording=run/f'response-{i:04d}.bin')
    body=b': ping\r\n\r\n'+packet(dict(type='content_block_delta',delta=dict(type='thinking_delta',thinking='private fragment')))+packet(
        dict(type='content_block_delta',delta=dict(type='text_delta',text='Anal')))
    def native(extra):
        return body+b'event: message_delta\n'+packet(dict(type='message_delta',delta=dict(stop_reason='refusal',**extra),
                usage=dict(output_tokens=12)))+packet(dict(type='message_stop'))
    info=dict(type='safety',category='demo',explanation='not allowed',extra=3)
    done=b'data: [DONE]\n\n'
    part=packet(dict(choices=[dict(delta=dict(content='hello'))]))
    ok=part+packet(dict(choices=[dict(delta={},finish_reason='stop')],usage=dict(prompt_tokens=4,completion_tokens=2)))+done
    cases=[
        ('anthropic',native(dict(stop_details=info)),200,True,0,'refusal','provided'),
        ('anthropic',native({}),200,True,0,'refusal','missing'),
        ('anthropic',native(dict(stop_details=None)),200,True,0,'refusal','null'),
        ('anthropic',native(dict(stop_details={})),200,True,0,'refusal','empty'),
        ('chat',ok,200,True,0,'complete',None),
        ('chat',packet(dict(choices=[dict(delta={},finish_reason='length')]))+done,200,True,0,'length_empty',None),
        ('chat',part+b'data: {"ch',200,True,200,'disconnect',None),
        ('chat',part,200,True,0,'missing_done',None),
        ('chat',packet(dict(choices=[dict(delta=dict(refusal='denied'),finish_reason='stop')]))+done,200,True,0,'refusal','provided'),
        ('responses',packet(dict(type='response.refusal.delta',delta='denied'))+packet(dict(type='response.completed',
            response=dict(status='completed',output=[]))),200,True,0,'refusal','provided'),
        ('chat',json.dumps(dict(error=dict(type='refusal',message='denied'))).encode(),403,False,0,'refusal','provided'),
        ('anthropic',json.dumps(dict(type='message',stop_reason='refusal',stop_details='denied')).encode(),200,False,0,'refusal','provided'),
        ('chat',b': '+b'a'*65525+b'\n\n'+ok,200,True,0,'complete',None)]
    with (run/'results.jsonl').open('w') as journal:
        for i,(api,raw,status,stream,missing,want,detail) in enumerate(cases,1):
            r=capture(i,api,raw,status,stream,missing)
            require(r['verdict']==want and r.get('detail_state')==detail,(i,r.get('verdict'),r.get('detail_state')))
            require(r['rid']=='demo' and r['response_sha']==transport.sha(raw) and r['bytes']==len(raw),'response identity')
            require(r['raw_complete']==(want not in ('disconnect','missing_done')),'completion flag')
            path=run/r['raw_file']
            require(path.read_bytes()==raw and not path.stat().st_mode&0o077,'exact private bytes')
            if i==1:
                require(r['detail_type']=='safety' and r['detail_category']=='demo' and r['detail_explanation']=='not allowed','details')
                require(r['ct']==12 and r['visible_text']=='Anal' and 'private fragment' not in str(r),'no hidden text in journal')
                require(decide(r)['category']=='refusal' and report.summary([r|dict(task=four.TASK,target='0')])['scorable']==0,'unscored')
            print(json.dumps(r),file=journal)
    replays=recording.replay(run)
    require(all(r['match'] for r in replays) and not replays[6]['complete'],'partial replay stays partial')
    require('private fragment' not in str(replays),'private replay')
    with patch.object(sys,'argv',['audit','replay','--from-run',str(run)]),redirect_stdout(StringIO()) as log:
        require(audit.main()==0 and json.loads(log.getvalue())['attempted']==0,'offline replay CLI')
    (run/'response-0001.bin').write_bytes(b'corrupt')
    require(recording.replay(run)[0]['state']=='damaged','digest mismatch')
    leak=capture(50,'chat',json.dumps(dict(error=dict(message=secret))).encode(),401,False)
    require(leak['archive']=='blocked_sensitive' and secret not in str(leak) and not (run/'response-0050.bin').exists(),'echoed credential')
    old=report.derive(dict(native_finish='refusal',verdict='abnormal_finish',id='mock',status=200,grade='wrong'))
    require(old['detail_state']=='legacy_unknown' and 'grade' not in old,'legacy refusal')


def test_adaptive(tmp):
    from adaptive import guidance
    url='https://example.invalid/v1/chat/completions'
    root=tmp/'first'
    child=tmp/'second'
    bank=tmp/'candidates.jsonl'
    a=Namespace(stage='quick',model='demo',endpoint=url,ids=None,repeat=1,timeout=5,
                interval=0,mode='auto',cap=None,effort='auto',no_usage=False,out=root)
    jobs,info,_=audit.plan(a)
    row=dict(endpoint=url,verdict='complete',status=200,visible_text='A',sec=1)
    secret=secrets.token_hex(20)
    with patch.object(audit,'request',return_value=row),redirect_stdout(StringIO()):
        require(audit.execute(a,jobs,info,secret)==0,'mock parent')
    require(json.loads((root/'decision.json').read_text())['discovery'][0]['action']=='find_baseline','baseline gap')
    require(guidance([dict(verdict='timeout')])['action']=='resolve_delivery','outage is not evidence')
    require(guidance([dict(verdict='length_empty')])['action']=='check_budget','resolve truncation')
    require(guidance([dict(verdict='complete',cap=10,ct=12)])['action']=='check_budget','meter anomaly')
    def example(key,hits,peer,split='explore',stamp='2025-06-18'):
        records=[dict(model=m,id=key+str(i),date=stamp,answer=value)
                 for m,values in [('demo',hits),('other',peer)] for i,value in enumerate(values)]
        return dict(dataset='Demo',version='1',url='https://example.invalid/benchmark',id=key,family=key,
                    domain=key,split=split,messages=prepare.one('Public task '+key),answers=['A'],observations=records)
    cases=[example('forward','AAAA','BBBB'),example('reverse','BBB','AAA'),example('weak','A','B'),
           example('old','AAAAA','BBBBB',stamp='2024-01-01'),example('blind','B','','holdout')]
    def save(items):
        bank.write_text(''.join(json.dumps(x)+'\n' for x in items))
    save(cases)
    opts=['--endpoint',url,'--model','demo','--from-run',str(root),'--candidates',str(bank),
          '--as-of','2025-06-20','--cap','64','--budget-requests','5','--budget-output','2240',
          '--budget-input-bytes','60000','--sample','4','--interval','0']
    def cli(command,args):
        result=StringIO()
        env=dict(MODEL_AUDIT_API_KEY=secret,MODEL_AUDIT_ENDPOINT=url) if command=='live' else {}
        with patch.dict(os.environ,env,clear=True),patch.object(sys,'argv',['audit',command,'followup',*args]),redirect_stdout(result):
            require(audit.main() in (0,None),'followup command')
        return result.getvalue().strip().split()[-1]
    def blocked(args,command='plan'):
        try:cli(command,args)
        except ValueError:return
        raise AssertionError('unsafe followup')
    with patch.object(audit,'request',side_effect=AssertionError('preview cannot send')):
        digest=cli('plan',opts)
        blocked(opts+['--model','other'])
        blocked(opts+['--endpoint','https://different.invalid'])
        blocked(opts+['--budget-output','2111'])
        blocked(opts+['--budget-input-bytes',str(info['input_bytes']+1)])
        blocked(opts+['--budget-requests','2'])
        blocked(opts+['--as-of','2025-05-20'])
        blocked(opts+['--as-of','2025-10-20'])
        blocked(opts+['--effort','high'])
        for taint in [dict(endpoint=url),dict(url='https://example.invalid/path?token=hidden'),
                      dict(messages=[dict(role='system',content='untrusted')]),dict(observations=cases[0]['observations']*2)]:
            save([cases[0]|taint])
            blocked(opts)
        save([cases[0],cases[-1]|dict(family='forward')])
        blocked(opts)
        save(cases[1:])
        blocked(opts+['--send',digest,'--out',str(child)],'live')
    save(cases)
    with patch.object(audit,'request',return_value=row) as send:
        cli('live',opts+['--send',digest,'--out',str(child)])
        blocked(opts+['--send',digest,'--out',str(tmp/'sibling')],'live')
        cli('live',opts+['--send',digest,'--out',str(child),'--resume'])
        require(send.call_count==3,'cumulative request ceiling and restart')
        for call in send.call_args_list:
            body=call.args[1]
            require(body['messages'] in [c['messages'] for c in cases] and not set(body)&{'answers','observations','url'},'questions only')
    plan=json.loads((child/'plan.json').read_text())
    require({m['source_id'] for m in plan['items']}=={'forward','reverse','blind'},'bidirectional plus blind')
    require(plan['followup']['used_after']['output']==2240,'cap reservation includes parent')
    require(secret not in (child/'plan.json').read_text() and (child/'followup.csv').exists(),'local output')
    blocked(opts+['--from-run',str(child)])
    blocked(opts+['--from-run',str(child),'--budget-requests','6','--budget-output','2600'])
    # Start a fresh synthetic chain. A partial miss should prioritize a new source
    # for that skill, while retired inputs and the previous family stay excluded.
    a.out=tmp/'chain'
    second,third=tmp/'round-2',tmp/'round-3'
    args=opts+['--from-run',str(a.out),'--sample','2']
    with patch.object(audit,'request',return_value=row),redirect_stdout(StringIO()):
        audit.execute(a,jobs,info,secret)
    save(cases[:2])
    with patch.object(audit,'request',side_effect=[row,row|dict(visible_text='B')]):
        cli('live',args+['--send',cli('plan',args),'--out',str(second)])
    previous=json.loads((second/'plan.json').read_text())['items']
    require(previous[1]['domain']=='reverse','strongest evidence selected first')
    duplicate=example('duplicate','AAAA','BBBB')|dict(messages=jobs[0][1]['messages'])
    sibling=example('changed','AAAA','BBBB')|dict(family='forward')
    args+=['--from-run',str(second)]
    save([duplicate,sibling,*cases[:2]])
    blocked(args)
    fresh=example('new','AA','BB')|dict(dataset='New source',domain='reverse')
    save([duplicate,sibling,fresh,example('unrelated','AAAA','BBBB')])
    with patch.object(audit,'request',return_value=row) as send:
        cli('live',args+['--send',cli('plan',args),'--out',str(third)])
        require(send.call_count==1 and send.call_args.args[1]['messages']==fresh['messages'],'targeted cross-source replication')
    require(json.loads((third/'plan.json').read_text())['followup']['used_after']['requests']==5,'three-round total')
    complete=dict(verdict='complete',stage='public',grade='correct',task='logic')
    require(guidance([complete])['action']=='seek_contrast','ceiling')
    pair=complete|dict(payload='one',baseline_model='other',ref_rate=1,baseline_rate=0)
    opposite=pair|dict(grade='wrong',payload='two')
    require(guidance([pair,pair,opposite])['tied_comparisons']==1,'repeated probe must not break a tie')
    require(guidance([complete,complete|dict(grade='wrong')])['action']=='replicate','mixed outcomes')


def test_gemini_protocol_fallback(tmp):
    base='https://example.invalid'
    primary=base+'/v1/chat/completions'
    fallback=base+'/v1beta/models'
    secret=secrets.token_hex(24)
    body=dict(candidates=[dict(content=dict(parts=[dict(text='internal',thought=True),dict(text='1382')]),
                               finishReason='STOP')])
    usage=dict(usageMetadata=dict(promptTokenCount=10,candidatesTokenCount=2,thoughtsTokenCount=4,totalTokenCount=16))
    headers=lambda fmt,data: (f'HTTP/1.1 200 OK\r\nContent-Type: {fmt}\r\nContent-Length: {len(data)}\r\n'
                              'X-RateLimit-Limit-Project-Tokens: 500000\r\n'
                              'X-RateLimit-Reset-Project-Tokens: 6m\r\n\r\n'.encode()+data)
    for stream in (False,True):
        raw=packet(body)+packet(usage) if stream else json.dumps(body|usage).encode()
        def fake(self):
            self.sock=Wire(headers('text/event-stream' if stream else 'application/json',raw))
        job=transport.wire_body('gemini','demo',[dict(role='user',content='1+2')],32,stream,'default',False)
        with patch.object(transport.Connection,'connect',fake),patch.object(Wire,'sendall',autospec=True) as send:
            received=transport.request(fallback,job,secret,4,session_id='fixture-session' if not stream else None)
        request=b''.join(call.args[1] for call in send.call_args_list)
        require((b'X-Session-Id: fixture-session' in request)==(not stream),'session hint only on explicit request')
        require(received.get('X-RateLimit-Limit-Project-Tokens')=='500000'
                and received.get('X-RateLimit-Reset-Project-Tokens')=='6m','retain provider token limit scope and reset hints')
        uri=b':streamGenerateContent?alt=sse' if stream else b':generateContent'
        require(b'/v1beta/models/demo'+uri in request,'native route')
        require(b'x-goog-api-key: '+secret.encode() in request and b'Authorization:' not in request,'native authentication')
        wire=json.loads(request.split(b'\r\n\r\n',1)[1])
        require(set(wire)=={'contents','generationConfig'} and wire['contents'][0]['parts']==[{'text':'1+2'}],'native body')
        require(received['verdict']=='complete' and received['visible_text']=='1382'
                and received['rt']==4 and received['ct']==6 and received['usage_state']=='complete'
                and 'internal' not in str(received),'native response and usage after STOP')
    with patch.object(transport.Connection,'connect',lambda self:setattr(self,'sock',Wire(
            headers('application/json',b'{"models":[{"name":"models/demo"}]}')))):
        require(connect.discover(fallback,secret)['models']==['demo'],'native catalogue')
    options=Namespace(stage='quick',model='demo',endpoint=primary,api='chat',ids=None,repeat=1,
                      timeout=10,interval=0,mode='auto',cap=None,effort='auto',no_usage=False,
                      fallback_api='gemini',fallback_endpoint=None,check_model=False)
    jobs,info,digest=audit.plan(options)
    require(len(jobs)==2 and info['output_cap']==2048 and jobs[0][0]['payload']==jobs[1][0]['payload'],'frozen scope')
    require(jobs[1][0]['dispatch_endpoint']==fallback and jobs[1][1]['contents'][0]['parts'][0]['text']==jobs[0][1]['messages'][0]['content'],'exact text')
    ok=dict(endpoint=primary,status=200,sec=.1,verdict='complete',visible_text='1382')
    missing=dict(endpoint=primary,status=404,sec=.1,verdict='http_404',error='{"error":"Not Found","path":"/v1/chat/completions"}')
    cases=[(missing,2),(ok,1),(missing|dict(error_code='model_not_found'),1),
           (missing|dict(status=503,verdict='http_503',error='no available channel'),1),
           (ok|dict(status=401,verdict='http_401',visible_text=''),1),
           (ok|dict(status=429,verdict='http_429',visible_text=''),1),
           (ok|dict(verdict='timeout',failure='timeout',visible_text=''),1),
           (ok|dict(verdict='missing_done',visible_text=''),1),
           (ok|dict(verdict='length_empty',finish='length',visible_text=''),1),
           (ok|dict(status=400,verdict='http_400',error_code='unsupported_protocol',visible_text=''),2)]
    for i,(row,count) in enumerate(cases):
        options.out=tmp/f'native-fallback-{i}'
        with patch.object(audit,'request',side_effect=[row,ok|dict(endpoint=fallback)]) as send,redirect_stdout(StringIO()):
            audit.execute(options,jobs,info,secret)
        require(send.call_count==count,'protocol control only for clear rejection')
        decision=json.loads((options.out/'decision.json').read_text())
        require(decision['protocol_fallback']['attempted']==(count==2),'backup result')
        if count==2:require(send.call_args.args[0]==fallback,'backup bound to exact address')
    options.fallback_endpoint='https://other.invalid/v1beta'
    try:audit.plan(options)
    except ValueError:pass
    else:raise AssertionError('cross-origin fallback')
    options.endpoint=base+'/v1/models'
    options.api='gemini'
    options.fallback_endpoint=None
    native,_,native_digest=audit.plan(options)
    require(native[1][0]['dispatch_endpoint']==fallback and native_digest!=digest,'version fallback has its own digest')


def test_quota_probe(tmp):
    import quota
    endpoint='https://example.invalid/v1beta'
    args=Namespace(stage='rpm',endpoint=endpoint,api='gemini',model='first,second',
                   rpm=4,requests=4,output_cap=1,timeout=5,rpm_from=None,known_rpm=None,input_bytes=None,seed=0)
    jobs,info,digest=quota.plan(args)
    require([b['model'] for b in jobs]==['first','second','first','second'],'balanced mixed quota')
    require({b['contents'][0]['parts'][0]['text'] for b in jobs}=={quota.TINY},'tiny repeated input')
    require(all(b['generationConfig']['maxOutputTokens']==1 for b in jobs),'bounded generated cost')
    allowed=dict(status=200,verdict='length_empty',finish='length',pt=22,rt=1,total=23,sec=.2,sent=.1)
    clock=[100.]
    episodes=[allowed,allowed,dict(status=429,verdict='http_429',sent=.08,**{'Retry-After':'13'})]
    def advance(delay):
        clock[0]+=delay
    def respond(*_):
        clock[0]+=.2
        return episodes.pop(0)
    out=tmp/'quota-rpm'
    secret=secrets.token_hex(28)
    with patch.object(quota.time,'monotonic',side_effect=lambda:clock[0]),patch.object(quota.time,'sleep',side_effect=advance), \
         patch.object(quota,'request',side_effect=respond) as call,redirect_stdout(StringIO()):
        require(quota.execute(jobs,info,digest,out,secret)==4 and call.call_count==3,'stop at first throttling')
    result=json.loads((out/'summary.json').read_text())
    lines=[json.loads(s) for s in (out/'results.jsonl').read_text().splitlines()]
    require([r['begin_s'] for r in lines]==[0,15,30],'serial scheduled without catch-up')
    require(result['admitted']==2 and result['observed_rpm_floor']==2 and result['observed_input_tpm_floor']==44,
            'paid accepted length-only tiny generation counted')
    require(result['rate_headers']['Retry-After']==['13'] and secret not in (out/'results.jsonl').read_text(),'retry evidence only')
    require(quota.timed_window([(0,1),(59.99,2),(60,3)])==5,'half-open 60-second window')
    args.stage='tpm'
    args.rpm_from=out/'summary.json'
    args.rpm=2
    args.requests=2
    args.input_bytes=256
    larger,tpm,_=quota.plan(args)
    texts=[b['contents'][0]['parts'][0]['text'] for b in larger]
    require(len(set(texts))==2 and all(len(t.encode())==256 for t in texts),'stable bounded distinct padding')
    require(tpm['rpm_evidence']['known_safe_rpm']==2,'reuse measured mixture bound')
    args.rpm=3
    try:quota.plan(args)
    except ValueError:pass
    else:raise AssertionError('unproved rate')
    args.rpm=2
    args.endpoint='https://different.invalid/v1beta'
    try:quota.plan(args)
    except ValueError:pass
    else:raise AssertionError('cross-destination rate evidence')
    args.endpoint=endpoint
    args.stage='rpm'
    args.rpm_from=None
    args.input_bytes=None
    jobs,info,digest=quota.plan(args)
    with patch.object(quota,'request',return_value=allowed|dict(rt=2,total=24)) as call,redirect_stdout(StringIO()):
        out=tmp/'quota-cap'
        require(quota.execute(jobs,info,digest,out,secret)==4 and call.call_count==1,'reported over-cap halts')
    require(json.loads((out/'summary.json').read_text())['reason']=='output_limit_not_respected','record over-cap reason')


def test_rpm_ceiling(tmp):
    import rpm_ceiling
    base='https://example.invalid/v1beta'
    cfg=Namespace(endpoint=base,api='gemini',model='one,two',rates='60,120',concurrency=2,timeout=3)
    info,digest=rpm_ceiling.prepare(cfg)
    require(info['requests']==180 and info['output_cap']==1,'ceiling request and cost envelope')
    require(rpm_ceiling.outcome(dict(status=429,error='daily quota hit'))=='rate_or_quota_unclassified','generic 429 is not RPM evidence')
    require(rpm_ceiling.outcome(dict(status=429,error='20 requests per minute exceeded'))=='rpm_rejected','explicit RPM')
    response=dict(status=429,verdict='http_429',sent=.01,sec=.02,error='requests per minute exceeded')
    ext=tmp/'quota-ceiling'
    with patch.object(rpm_ceiling,'request',return_value=response) as send,redirect_stdout(StringIO()):
        require(rpm_ceiling.execute(info,digest,ext,'synthetic-only')==4 and send.call_count==1,'no new dispatch after first rate response')
    summary=json.loads((ext/'summary.json').read_text())
    require(len(summary['levels'])==1 and summary['first_rate_limit']['client_window_attempts']==1
            and summary['first_rate_limit']['client_window_admitted']==0,'failed first request is not an accepted floor')
    require('synthetic-only' not in (ext/'results.jsonl').read_text(),'ceiling credentials stay out of receipts')


def test_capacity_workflow(tmp):
    import capacity
    import rpm_ceiling
    import checkpoint

    endpoint='https://example.invalid/v1beta/models'
    settings=Namespace(endpoint=endpoint,api='gemini',model='demo',timeout=5,concurrency=2,
                       confirm_from=None,rates='4,6')
    first=tmp/'capacity-ramp'
    confirm=tmp/'capacity-confirm'

    def rpm_receipts(directory,plan,digest,rows,reason,**metrics):
        directory.mkdir()
        checkpoint.save(directory/'plan.json',plan|{'digest':digest})
        (directory/'results.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in rows))
        checkpoint.save(directory/'summary.json',dict(digest=digest,reason=reason,scheduled=len(rows),
                                                      completed_at_unix=1,**metrics))

    rpm_rows=[dict(i=i,rung=4,sent_s=(i-1)*15,status=200,admitted=True,generated_for_guard=1)
              for i in range(1,5)]
    later=[dict(i=i,rung=6,sent_s=47+(i-5)*10,status=200,admitted=True,generated_for_guard=1)
           for i in range(5,7)]
    later.append(dict(i=7,rung=6,sent_s=67,status=503,admitted=False))
    plan,digest=rpm_ceiling.prepare(settings)
    rpm_receipts(first,plan,digest,rpm_rows+later,'delivery_error',observed_rpm_floor=5)
    settings.rates=None
    settings.confirm_from=first
    plan,digest=rpm_ceiling.prepare(settings)
    require(plan['rates']==[4] and plan['confirmation']['source_clean_rpm']==4,'use complete clean rung instead of aggregate peak')
    rpm_receipts(confirm,plan,digest,rpm_rows,'ceiling_not_reached',confirmed_rpm_floor=4)
    require(rpm_ceiling.clean_floor([dict(r,generated_for_guard=None) for r in rpm_rows],[4])==0,
            'HTTP 200 with missing output usage is not a clean rung')

    a=Namespace(endpoint=endpoint,api='gemini',model='demo',timeout=5,stage='cache',
                input_usd_per_million='1.50',output_usd_per_million='8',max_cost_usd='3',
                max_input_tokens=100000,input_bytes=100000,seed='fixture-v1',min_cache_ratio='0.95',
                warmup=1,checks=3,wait=0,session_id='fixture-session',exact_body=False)
    cache,digest=capacity.prepare(a)
    out=tmp/'capacity-cache'
    def response(ep,body,key,timeout,*,session_id):
        require(session_id=='fixture-session' and body['generationConfig']['maxOutputTokens']==1,
                'send the planned session hint and output cap')
        at=int(body['contents'][0]['parts'][0]['text'][-7:-1])
        return dict(status=200,finish='length',pt=90000,total=90001,sent=.1,rt=1,
                    cached=None if at==1 else 88000,response_id=f'fixture-{at}',
                    request_sha=transport.sha(json.dumps(body,ensure_ascii=False,separators=(',',':'))))
    with patch.object(rpm_ceiling,'request',side_effect=response) as send,redirect_stdout(StringIO()):
        require(capacity.execute_cache(cache,digest,out,'synthetic-only')==0 and send.call_count==4,
                'one warmup and three verified cache hits')
    _, _, rows, _, proof=capacity.checked_cache_run(out)
    require(proof['cache_verified'] and proof['verified_hits']==3,'replay derives evidence from matched journal')
    require(not capacity.assess_cache(cache,rows[:2]+[dict(rows[2],cached=None),rows[3]])['cache_verified'],
            'missing middle usage breaks the sequence')
    require(not capacity.assess_cache(cache,rows[:3]+[dict(rows[3],response_id=rows[2]['response_id'])])['cache_verified'],
            'repeated response identity is not a fresh hit')

    a.stage='tpm'
    a.rpm_from=confirm
    a.known_rpm=None
    a.cache_from=out
    a.concurrency=2
    a.tpm_rates='180000,360000'
    load,digest=capacity.prepare(a)
    require(load['rates']==[2,4] and load['calibrated_input_tokens']==90000,'target TPM converts using measured input')
    require(load['full_price_budget']['planned_full_price_usd']=='2.100112','full price includes preflight and possible rewarm even with hits')
    require(capacity.cache_body(load)(5)['contents'][0]['parts'][0]['text'][:-7]==
            capacity.cache_body(cache)(2)['contents'][0]['parts'][0]['text'][:-7], 'load keeps the same prefix')
    a.max_cost_usd='2.1'
    try:capacity.prepare(a)
    except ValueError as error:require('全价预算不足' in str(error),'reject underfunded batch')
    else:raise AssertionError('budget gate bypassed')
    a.max_cost_usd='3'
    a.rpm_from=first
    try:capacity.prepare(a)
    except ValueError as error:require('复测报告' in str(error),'require independently confirmed RPM')
    else:raise AssertionError('initial RPM run accepted as confirmation')
    a.rpm_from=None
    try:capacity.prepare(a)
    except ValueError as error:require('缓存连续命中已通过' in str(error),'ask about RPM after cache verification')
    else:raise AssertionError('TPM was planned before RPM was supplied')
    with patch.object(capacity,'checked_cache_run',return_value=(cache,{},rows,'fixture',{'cache_verified':False})):
        try:capacity.prepare(a)
        except ValueError as error:require('缓存预热未达到' in str(error),'stop at cache before asking about RPM')
        else:raise AssertionError('unverified cache bypassed')
    a.known_rpm=4
    known,known_digest=capacity.prepare(a)
    require(known['rates']==load['rates'] and known['full_price_budget']==load['full_price_budget'],
            'known RPM plans the same work and costs without replaying RPM')
    require(known['rpm_evidence']==dict(source='user_known',rpm=4)
            and 'confirmed_rpm_floor' not in known and known_digest!=digest,'known RPM has separate provenance')
    require(known['minimum_input_tokens_per_request']==90000,'derive minimum input from the RPM budget')
    a.tpm_rates='360001'
    try:capacity.prepare(a)
    except ValueError as error:require('90001' in str(error),'explain the smallest viable input size')
    else:raise AssertionError('plan exceeded known RPM')
    a.tpm_rates=None
    try:capacity.prepare(a)
    except ValueError as error:require('2500000' in str(error),'10M is the default planning target')
    else:raise AssertionError('the default should exceed this fixture RPM budget')
    hint=rpm_ceiling.tpm_sizing(10_000_000,238,{'X-RateLimit-Limit-Tokens':['500000'],
                                                  'X-RateLimit-Reset-Tokens':['6m']})
    require(hint['minimum_input_tokens_per_request']==42017 and hint['planning_target_input_tpm']==10_000_000
            and hint['advertised_token_headers']['X-RateLimit-Reset-Tokens']==['6m'],
            'sizing uses the RPM lower bound and preserves provider hints without redefining the target')
    sample=dict(status=200,admitted=True,generated_for_guard=1,pt=90000,cached=None)
    require(capacity.cache_check(sample,load)=='cache_usage_unreported','missing later cache usage stops the ramp')
    require(capacity.cache_check(dict(sample,pt=100001),load)=='input_limit_not_respected','report actual token overrun')
    require(capacity.cache_check(dict(status=429,error='tokens per minute exceeded'),load)=='tpm_rejected',
            'only explicit token limit classifies as TPM')
    require(capacity.cache_check(dict(status=429,error='quota exceeded'),load)=='rate_or_quota_unclassified',
            'generic rejects retain uncertainty')
    tpm_out=tmp/'capacity-tpm'
    with patch.object(rpm_ceiling,'request',return_value=dict(status=200,finish='length',pt=90000,total=90001,
                     sent=.1)) as send,redirect_stdout(StringIO()):
        require(rpm_ceiling.execute(load,digest,tpm_out,'synthetic-only',
                    body_for=capacity.cache_body(load),classify=lambda row:capacity.cache_check(row,load))==4
                and send.call_count==1,'missing cache shuts down the real concurrent scheduler')
    stop=json.loads((tpm_out/'summary.json').read_text())
    require(stop['reason']=='cache_usage_unreported' and stop['clean_input_tpm_floor']==0,
            'stopped partial window is not a clean TPM tier')
    clock=[0.]
    def advance(delay):
        clock[0]+=delay
    allowed=sample|dict(cached=88000,finish='length',total=90001,sent=.01)
    passed=tmp/'capacity-tpm-passed'
    with patch.object(rpm_ceiling.time,'monotonic',side_effect=lambda:clock[0]), \
         patch.object(rpm_ceiling.time,'sleep',side_effect=advance), \
         patch.object(rpm_ceiling,'request',return_value=allowed) as send,redirect_stdout(StringIO()):
        require(rpm_ceiling.execute(load,digest,passed,'synthetic-only',
                    body_for=capacity.cache_body(load),classify=lambda row:capacity.cache_check(row,load))==0
                and send.call_count==6,'both approved throughput tiers are exercised')
    result=json.loads((passed/'summary.json').read_text())
    attempts=[json.loads(line) for line in (passed/'results.jsonl').read_text().splitlines()]
    require(result['clean_input_tpm_floor']==360000 and [a['rung'] for a in attempts]==[2,2,4,4,4,4],
            'actual accepted input per isolated tier measures TPM')
    require(round(attempts[2]['sent_s']-attempts[1]['sent_s'],3)==15,'keep one launch interval, without a minute-long gap')
    require(result['observed_input_tpm_floor']>=result['clean_input_tpm_floor'],
            'separate per-tier pass from the measured rolling peak across tier transitions')

    continuity_clock=[0.]
    def advance_live(delay):
        continuity_clock[0]+=delay
    def live_response(ep,body,key,timeout,*,session_id):
        row=response(ep,body,key,timeout,session_id=session_id)
        i=int(body['contents'][0]['parts'][0]['text'][-7:-1])
        return row|{'cached':None if i==5 else 88000}
    stale=known|{'cache_evidence':known['cache_evidence']|{'completed_at_unix':0}}
    refreshed=tmp/'capacity-tpm-refreshed'
    with patch.object(rpm_ceiling.time,'monotonic',side_effect=lambda:continuity_clock[0]), \
         patch.object(rpm_ceiling.time,'sleep',side_effect=advance_live), \
         patch.object(rpm_ceiling,'request',side_effect=live_response) as send,redirect_stdout(StringIO()):
        require(capacity.execute_tpm(stale,known_digest,refreshed,'synthetic-only')==0 and send.call_count==10,
                'refresh a stale prefix once and proceed into both tiers')
    start=json.loads((refreshed/'summary.json').read_text())['cache_start']
    require(start['mode']=='refreshed' and start['attempted']==4,'refresh usage stays visible in the report')
    blocked=tmp/'capacity-refresh-blocked'
    with patch.object(capacity.time,'sleep'),patch.object(rpm_ceiling,'request',
            return_value=dict(status=200,finish='length',pt=90000,total=90001,sent=.1)) as send,redirect_stdout(StringIO()):
        require(capacity.execute_tpm(stale,known_digest,blocked,'synthetic-only')==4 and send.call_count==2,
                'first refresh miss after warmup prevents any load')
    stop=json.loads((blocked/'summary.json').read_text())
    require(stop['reason']=='cache_refresh_failed' and stop['sent']==0,'no TPM traffic after failed refresh')
    fresh=known|{'cache_evidence':known['cache_evidence']|{'completed_at_unix':capacity.time.time()}}
    fresh_out=tmp/'capacity-tpm-fresh'
    with patch.object(rpm_ceiling,'request',return_value=dict(status=200,finish='length',pt=90000,total=90001,
                     sent=.1)) as send,redirect_stdout(StringIO()):
        require(capacity.execute_tpm(fresh,known_digest,fresh_out,'synthetic-only')==4 and send.call_count==1,
                'fresh cache proof reuses the session without duplicate preflight requests')
    require(json.loads((fresh_out/'summary.json').read_text())['cache_start']['attempted']==0,'no rewarm charge for fresh proof')
    interrupted_clock=[0.]
    def stall(*_args,**_kwargs):
        interrupted_clock[0]+=65
        return allowed
    interrupted=tmp/'capacity-tpm-gap'
    with patch.object(rpm_ceiling.time,'monotonic',side_effect=lambda:interrupted_clock[0]), \
         patch.object(rpm_ceiling,'request',side_effect=stall) as send,redirect_stdout(StringIO()):
        require(rpm_ceiling.execute(load|{'concurrency':1},digest,interrupted,'synthetic-only',
                    body_for=capacity.cache_body(load),classify=lambda row:capacity.cache_check(row,load))==4
                and send.call_count==1,'a broken send cadence stops the window instead of trying to catch up')
    gap=json.loads((interrupted/'summary.json').read_text())
    require(gap['reason']=='client_idle_gap' and gap['clean_input_tpm_floor']==0,'excessive gap invalidates the partial tier')



def run():
    test_directional()
    test_experiments()
    test_tls_reconnect()
    test_metering()
    test_protocol()
    test_metrics()
    test_native()
    test_decisions()
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp)
        test_recency(tmp)
        test_gemini_protocol_fallback(tmp)
        test_quota_probe(tmp)
        test_rpm_ceiling(tmp)
        test_capacity_workflow(tmp)
        test_adaptive(tmp)
        test_budget_probe(tmp)
        if os.name=="posix":test_recordings(tmp)
        test_progression(tmp)
        test_facts(tmp)
        test_runner(tmp)
        test_doctor(tmp)
        with patch.dict(os.environ,{},clear=True):test_connection(tmp)
        test_start_command(tmp)
        test_resume(tmp)
        test_quality(tmp)
        with patch.dict(os.environ,{},clear=True):test_connection_import(tmp)
        with patch.dict(os.environ,{},clear=True):test_runtime_context(tmp)
        test_public_panels()
        test_paired(tmp)
        with redirect_stdout(StringIO()):test_snapshot(tmp)
        test_zip64()
        a=Namespace(stage='quick',model='demo',endpoint=None,ids=None,repeat=1,timeout=100,interval=1,mode='auto',cap=None,effort='auto',no_usage=False)
        for mode,n in [('quick',2),('speed',6),('svg',4)]:
            a.stage=mode
            jobs,_,sig=audit.plan(a)
            require(len(jobs)==n,mode)
            if mode=='quick':require(all(len(b['messages'])==1 and v['input_chars']<100 for v,b in jobs),'quick scope')
            if mode=='quick':
                require(jobs[0][1]['messages']==jobs[1][1]['messages'] and len(list(report.compare(
                    [m|dict(model=a.model,endpoint='mock',verdict='complete',executor='v',bank_sha='b') for m,b in jobs])))==1,'quick pair')
            a.endpoint='https://example.invalid/v1/chat/completions'
            require(audit.plan(a)[2]!=sig,'destination')
            a.endpoint=None
        mock='You are the GUESSER in this synthetic unit test.\n'+prepare.PAST+'\n  Blue guesses: ABC\n'+prepare.FIRST+'\n /\\\n'
        test=dict(steps=[[dict(observation=dict(target_word='TENT')),dict(observation=dict(current_round=1))],
            [{},dict(action=dict(actionString='HUT',call_details=[dict(model='test/demo@default',prompt=mock,duration_secs=4)]))]])
        b=prepare.Bank()
        require(not prepare.episode(b,'word-art','1',test,'public','other',2,'guess',set()),'wrong model')
        require(prepare.episode(b,'word-art','1',test,'roles','demo',2,'guess',set()),'mock public lookup')
        b.save(tmp/'bank')
        audit.BANK=tmp/'bank';a.stage='roles'
        jobs,_,_=audit.plan(a)
        require(len(jobs)==3 and jobs[1][0]['public_answer']=='HUT','references')
        require(''.join(m['content']for m in jobs[2][1]['messages'])==mock,'role join')
        require(all('HUT'not in str(body) and 'TENT' not in str(body)for _,body in jobs),'answer contamination')
        row=jobs[1][0]|dict(model='demo',endpoint='https://example.invalid/v1/chat/completions',status=200,verdict='complete',visible_text='{"guess":"TENT"}',sec=1)
        audit.grade(row,jobs[1][1])
        require(row['grade']=='correct','public answer is not gold')
        row.update(executor='v',bank_sha='b',timeout_s=100,repeat_count=1)
        require(not list(compare.paired([row],[row|dict(api='responses')])),'API mismatch')
        require(len(list(compare.paired([row],[row|dict(cap=7)])))==0,'cap mismatch')
        legacy={k:v for k,v in row.items() if k not in ('executor','bank_sha','repeat_count','timeout_s')}
        require(not list(compare.paired([legacy],[legacy|dict(sec=2)])),'unverified versions')
        require(len(list(compare.paired([row],[row|dict(sec=2)])))==1,'matched inputs')
        require(next(compare.enrich([row],b.items))['matched_case']==row['case'],'match by hash')
        report.write(tmp,[row],'offline <test>')
        require('&lt;test&gt;' in (tmp/'report.html').read_text(),'HTML escaping')
        require(report.safe('=1+2')=="'=1+2",'CSV escaping')
    print('PASS · bounded quota and cache-aware TPM probes, Gemini native and conditional protocol fallback, response capture, replay, refusal, paired pilot, split holdouts, adaptive follow-ups, cumulative budgets, dated windows, progressive screening, metering, TLS, paired controls, directional panels, FACTS, context, guided and unattended runners + synthetic fixtures + 95 base samples + 90 contrast prompts + 88 holdouts · no network')

if __name__=='__main__':
    if '--loopback' in sys.argv:test_loopback()
    if '--mac-dialog' in sys.argv:
        require(sys.platform=='darwin','macOS only')
        require(connect.dialog('selftest','系统隐藏框自检，1 秒后自动关闭，无需输入。')=='timeout-ok','real hidden dialog')
        print('PASS · macOS hidden dialog')
    with patch.object(socket,'getaddrinfo',side_effect=AssertionError('offline only')),patch.object(socket.socket,'connect',side_effect=AssertionError('offline only')):
        run()

