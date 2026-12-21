"""Run invariant tests without endpoints, secrets, subprocesses or network access."""
import json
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


def run():
    test_protocol()
    test_decisions()
    with tempfile.TemporaryDirectory() as tmp:
        tmp=Path(tmp)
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
    print('PASS · synthetic fixtures · no network')

if __name__=='__main__':
    with patch.object(socket,'getaddrinfo',side_effect=AssertionError('offline only')),patch.object(socket.socket,'connect',side_effect=AssertionError('offline only')):
        run()

