"""Bounded concurrent RPM ramp. Stop scheduling on the first failure or limit."""
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import re
import sys
import time

import audit
import checkpoint
from connect import Cancelled, CredentialError, SOURCES, model_ids, normalize
from pathlib import Path
from quota import FIELDS, RATE_HEADERS, TINY, amount, batch_summary, generated_tokens, timed_window
from report import csvfile
from transport import ROUTES, api_for, redact, request, wire_body


def rates_from(value):
    output = [int(v) for v in value.split(',')]
    if (not 1 <= len(output) <= 5 or sorted(set(output)) != output
            or min(output)<2 or max(output)>600 or sum(output)>1200):
        raise ValueError('提供至多五档递增 RPM，每档 2–600，总请求上限 1200。')
    return output


def prepare(a):
    rates = rates_from(a.rates)
    if not 1 <= a.concurrency <= 64 or not 1 <= a.timeout <= 45:
        raise ValueError('并发限 1–64，超时限 1–45 秒。')
    endpoint = normalize(a.endpoint,a.api)
    models = model_ids(a.model)
    info = dict(stage='rpm',endpoint=endpoint,models=models,rates=rates,rpm=rates[-1],
                concurrency=a.concurrency,timeout_s=a.timeout,requests=sum(rates),output_cap=1,
                input_bytes_total=sum(rates)*len(TINY),total_output_cap=sum(rates),prompt=TINY,
                supported_stop=['first_429','first_non_quota_failure','reported_output_over_one','inadequate_pacing'])
    return info, checkpoint.freeze(info)


def observe(endpoint, body, start, secret, timeout, index, rung, intended):
    before=time.monotonic()
    reply=request(endpoint,body,secret,timeout)
    sent=reply.get('sent')
    has_terminal=reply.get('finish') in ('length','stop')
    admitted=(reply.get('status')==200 and has_terminal and not any(reply.get(k)
              for k in ('failure','error','invalid','protocol_error')))
    return {k:reply[k] for k in FIELDS if k in reply} | dict(
        i=index, model=body['model'], rung=rung, planned_s=round(intended-start,6), begin_s=round(before-start,6),
        sent_s=round(before-start+sent,6) if sent is not None else None, finished_s=round(time.monotonic()-start,6),
        duration_s=reply.get('sec'), admitted=admitted, pt=amount(reply,'pt'), ct=amount(reply,'ct'),
        rt=amount(reply,'rt'), cached=amount(reply,'cached'), generated_for_guard=generated_tokens(reply))


def outcome(row):
    code=str(row.get('error_code') or '').lower()
    if row.get('status')==429 or code in ('429','resource_exhausted','rate_limit_exceeded','rate_limit_error','too_many_requests'):
        error=str(row.get('error') or '')
        rpm_specific=bool(re.search(r'(?i)\bRPM\b|requests?\s*(?:per|/)\s*min(?:ute)?|每分钟.{0,8}请求|请求.{0,8}每分钟',error))
        return 'rpm_rejected' if rpm_specific else 'rate_or_quota_unclassified'
    if not row.get('admitted'):
        return 'delivery_error'
    gen=row.get('generated_for_guard')
    if gen is None:
        return 'output_usage_missing'
    return 'output_limit_not_respected' if gen>1 else None


def peak_60(rows, admit=False):
    return timed_window([(r['sent_s'],1) for r in rows if r.get('sent_s') is not None and (not admit or r['admitted'])])


def first_rate_window(rows):
    limited=sorted((r for r in rows if outcome(r) in ('rpm_rejected','rate_or_quota_unclassified')),
                   key=lambda r:r['finished_s'])
    if not limited:
        return None
    reject=limited[0]
    t=reject.get('sent_s')
    window=[r for r in rows if t is not None and r.get('sent_s') is not None and t-60<r['sent_s']<=t]
    return dict(model=reject['model'],rung=reject['rung'],category=outcome(reject),status=reject.get('status'),
                error=reject.get('error'),rate_headers={h:reject[h] for h in RATE_HEADERS if reject.get(h)},
                client_window_attempts=len(window),client_window_admitted=sum(r['admitted'] for r in window),
                elapsed_s=reject['finished_s'],rid=reject.get('rid'))


def execute(info,digest,out,secret):
    api=api_for(info['endpoint'])
    bodies=[wire_body(api,m,[dict(role='user',content=TINY)],1,False,'default',False) for m in info['models']]
    if secret in json.dumps([info,bodies]):
        raise ValueError('凭证与计划重叠。')
    out=audit.newdir(out)
    checkpoint.save(out/'plan.json',info|{'digest':digest})
    start=time.monotonic()
    rows=[]
    levels=[]
    serial=0
    reason='ceiling_not_reached'
    waiting={}
    last_index=0
    first_failure=None

    with (out/'results.jsonl').open('x',encoding='utf-8') as journal, ThreadPoolExecutor(max_workers=info['concurrency']) as pool:
        def consume(timeout):
            nonlocal first_failure
            if not waiting:return
            done,_=wait(tuple(waiting),timeout=timeout,return_when=FIRST_COMPLETED)
            for f in sorted(done,key=lambda future:waiting[future]):
                waiting.pop(f)
                item=f.result()
                rows.append(item)
                print(json.dumps(item,ensure_ascii=False),file=journal,flush=True)
                why=outcome(item)
                if why and first_failure is None:
                    first_failure=why

        try:
            for level in info['rates']:
                due=time.monotonic()
                rung_start=len(rows)
                dispatched=0
                print(json.dumps({'stage_rpm':level,'running_upper_bound':level},ensure_ascii=False),flush=True)
                for _ in range(level):
                    # Respond to the first rejection even when it arrives between slots.
                    while waiting and (time.monotonic()<due or len(waiting)>=info['concurrency']):
                        left=max(0,due-time.monotonic())
                        consume(left if left else None)
                        if first_failure:break
                    consume(0)
                    if first_failure:break
                    if time.monotonic()<due:time.sleep(due-time.monotonic())
                    consume(0)
                    if first_failure:break
                    body=bodies[serial%len(bodies)]
                    serial+=1
                    intended=due
                    due=max(due,time.monotonic())+60/level
                    waiting[pool.submit(observe,info['endpoint'],body,start,secret,info['timeout_s'],serial,level,intended)]=serial
                    dispatched+=1
                    last_index=serial
                while waiting:consume(None)
                os.fsync(journal.fileno())
                rung=rows[rung_start:]
                observed=peak_60(rung)
                step=dict(target_rpm=level,dispatched=dispatched,observed_rpm=observed,
                          admitted=sum(r['admitted'] for r in rung),rung_admitted_peak_60=peak_60(rung,True))
                levels.append(step)
                checkpoint.save(out/'progress.json',dict(digest=digest,completed=len(rows),highest_index=last_index,levels=levels))
                print(json.dumps(step,ensure_ascii=False),flush=True)
                if first_failure:
                    reason=first_failure
                    break
                if observed<.9*level:
                    reason='client_pacing_under_target'
                    break
        except KeyboardInterrupt:
            reason='cancelled'
            while waiting:consume(None)
        except Exception:
            reason='interrupted'
            raise
        finally:
            rows.sort(key=lambda r:r['i'])
            summary=batch_summary(info,digest,rows,reason)
            summary.update(levels=levels,first_rate_limit=first_rate_window(rows),
                           clean_rung_floor=max((v['rung_admitted_peak_60'] for v in levels if v['admitted']==v['dispatched']),default=0))
            checkpoint.save(out/'summary.json',summary)
            csvfile(out/'attempts.csv',rows,('rung','finished_s',*FIELDS))
            print(json.dumps(summary,ensure_ascii=False),flush=True)
    return 0 if reason=='ceiling_not_reached' else 4


def main():
    os.umask(0o077)
    p=audit.SafeParser(description='Concurrent low-cost RPM ceiling probe')
    p.add_argument('cmd',choices=('plan','live'))
    p.add_argument('--endpoint',required=True)
    p.add_argument('--model',required=True)
    p.add_argument('--api',choices=ROUTES)
    p.add_argument('--rates',default='60,120,240,480')
    p.add_argument('--concurrency',type=int,default=36)
    p.add_argument('--timeout',type=int,default=25)
    p.add_argument('--context-stdin',action='store_true')
    p.add_argument('--credential',choices=SOURCES,default='auto')
    p.add_argument('--send')
    p.add_argument('--out',type=Path)
    p.set_defaults(stage='rpm',stages=None)
    a=p.parse_args()
    token=audit.task_context(a)
    info,digest=prepare(a)
    if a.cmd=='plan':
        print(json.dumps(info|{'digest':digest},ensure_ascii=False))
        return 0
    if a.send!=digest or a.out is None:
        raise ValueError('先预览，用同一计划摘要和新结果目录执行。')
    return execute(info,digest,a.out,token or audit.credential(a.credential,info['endpoint']))


if __name__=='__main__':
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError,TypeError,CredentialError,Cancelled) as e:
        sys.exit(redact(str(e)))
