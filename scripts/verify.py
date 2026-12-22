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
from diagnosis import decide
import report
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


def test_snapshot(tmp):
    bank=prepare.bundled()
    require(Counter(v['task'] for v in bank.items.values())=={'Word Art':22,'Word Association':13},'public types')
    allowed={'id','payload','nmsg','input_chars','source_id','stage','mode','task','url','locator',
             'game_version','module_version','reference_sha','public_model','public_s','public_first',
             'public_pt','public_ct','public_rt','public_total','public_finish','public_action','public_answer',
             'target','role','round'}
    for k,v in bank.items.items():
        require(set(v)<=allowed and v['url'].startswith(prepare.WEB) and v['source_id'].isdigit(),'public fields')
        require(v['public_model'] and v['public_answer'] and v['public_s']>=0 and v['public_pt']>0,'benchmark')
        require(('target' in v)==(v['task']=='Word Art'),'open-ended scoring')
    a=Namespace(stage='public',model='claude-fable-5-2',endpoint=None,ids=None,repeat=1,
                timeout=30,interval=0,mode='auto',cap=None,effort='auto',no_usage=False)
    jobs,_,_=audit.plan(a)
    require(len(jobs)==len({v['source_id'] for v,_ in jobs})==3,'default distinct episodes')
    require(all(prepare.model_match(a.model,v['public_model']) and v['round']==1 for v,_ in jobs),'same-model default')
    a.model='unlisted'
    try:audit.plan(a)
    except ValueError:pass
    else:raise AssertionError('silent model switch')
    a.ids=','.join(bank.items)
    jobs,_,_=audit.plan(a)
    require(len(jobs)==35,'explicit subset')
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


def run():
    test_protocol()
    test_decisions()
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp)
        test_runner(tmp)
        with redirect_stdout(StringIO()):test_snapshot(tmp)
        test_zip64()
        a=Namespace(stage='quick',model='demo',endpoint=None,ids=None,repeat=1,timeout=100,interval=1,mode='auto',cap=None,effort='auto',no_usage=False)
        for mode,n in [('quick',2),('speed',6),('svg',4)]:
            a.stage=mode
            jobs,_,sig=audit.plan(a)
            require(len(jobs)==n,mode)
            if mode=='quick':require(all(len(b['messages'])==1 and v['input_chars']<100 for v,b in jobs),'quick scope')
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
        require(len(list(compare.paired([row],[row|dict(cap=7)])))==0,'cap mismatch')
        require(len(list(compare.paired([row],[row|dict(sec=2)])))==1,'matched inputs')
        require(next(compare.enrich([row],b.items))['matched_case']==row['case'],'match by hash')
        report.write(tmp,[row],'offline <test>')
        require('&lt;test&gt;' in (tmp/'report.html').read_text(),'HTML escaping')
        require(report.safe('=1+2')=="'=1+2",'CSV escaping')
    print('PASS · synthetic fixtures + 35 public cases · no network')

if __name__=='__main__':
    with patch.object(socket,'getaddrinfo',side_effect=AssertionError('offline only')),patch.object(socket.socket,'connect',side_effect=AssertionError('offline only')):
        run()

