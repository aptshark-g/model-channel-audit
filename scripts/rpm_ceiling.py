"""Bounded concurrent RPM ramp. Stop scheduling on the first failure or limit."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import re
import sys
import time

import audit
import checkpoint
from pathlib import Path
from email.utils import parsedate_to_datetime
from connect import Cancelled, CredentialError, SOURCES, model_ids, normalize
from diagnosis import retry_seconds
from quota import FIELDS, RATE_HEADERS, TINY, amount, batch_summary, generated_tokens, timed_window
from report import csvfile
from transport import ROUTES, TOKEN_RATE_HEADERS, api_for, redact, request, sha, wire_body


def rates_from(value):
    output = [int(v) for v in value.split(',')]
    if (not 1 <= len(output) <= 5 or sorted(set(output)) != output
            or min(output)<2 or max(output)>600 or sum(output)>1200):
        raise ValueError('提供至多五档递增 RPM，每档 2–600，总请求上限 1200。')
    return output


RATE_FIELDS = ('at','headers','request_sha','response_id',*FIELDS)
DEFAULT_TPM_TARGET = 10_000_000


def tpm_sizing(target, rpm, headers):
    return dict(planning_target_input_tpm=target,rpm_basis=rpm,
                minimum_input_tokens_per_request=(target+rpm-1)//rpm if rpm else None,
                advertised_token_headers={h:headers[h] for h in TOKEN_RATE_HEADERS if h in headers})


def read_run(directory, stage, endpoint=None, models=None):
    plan = json.loads((directory/'plan.json').read_text())
    summary = json.loads((directory/'summary.json').read_text())
    digest = plan.pop('digest')
    if (plan['stage'] != stage or digest != checkpoint.digest(plan) or summary['digest'] != digest
            or (endpoint is not None and (plan['endpoint'] != endpoint or plan['models'] != models))):
        raise ValueError('计划、回执或测试范围不一致。')
    journal = directory/'results.jsonl'
    data = journal.read_bytes()
    rows = [json.loads(line) for line in data.splitlines()]
    if not data.endswith(b'\n') or not rows or summary['scheduled'] != len(rows):
        raise ValueError('回执不全，不能作为下一阶段证据。')
    return plan, summary, rows, sha(data)


def clean_floor(rows, rates):
    floors = []
    for rate in rates:
        rung = [row for row in rows if row.get('rung') == rate]
        observed = peak_60(rung, True)
        if len(rung) == rate and observed >= .9 * rate and all(outcome(row) is None for row in rung):
            floors.append(observed)
    return max(floors, default=0)


def cooldown_until(summary, rows):
    completed = summary['completed_at_unix']
    deadlines = [completed+60]
    for row in rows:
        value = row.get('Retry-After')
        if not value:
            continue
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is not None:
                deadlines.append(when.timestamp())
        except (ValueError, TypeError, OverflowError):
            delay = retry_seconds(row)
            if delay is not None:
                deadlines.append(completed+delay)
    return round(max(deadlines),3)


def wait_for_cooldown(until):
    remaining = until-time.time()
    if remaining > 65:
        raise ValueError('仍在冷却期，请在预览所示时间后重新核对计划。')
    if remaining > 0:
        print(json.dumps(dict(cooldown_seconds=round(remaining,2))),flush=True)
        while remaining > 0:
            time.sleep(min(60,remaining))
            remaining = until-time.time()


def prepare(a):
    endpoint = normalize(a.endpoint,a.api)
    models = model_ids(a.model)
    confirm_from = getattr(a,'confirm_from',None)
    confirm = None
    target_tpm = getattr(a,'target_tpm',DEFAULT_TPM_TARGET)
    if target_tpm<1:
        raise ValueError('目标输入 TPM 需为正整数。')
    if confirm_from is not None:
        if a.rates is not None:
            raise ValueError('复测使用上轮无异常档位，不能同时手填 --rates。')
        old, summary, rows, journal_sha = read_run(confirm_from,'rpm',endpoint,models)
        floor = clean_floor(rows,old['rates'])
        if floor < 2:
            raise ValueError('历史没有可复测的无异常 RPM 档位。')
        rates = [floor]
        confirm = dict(source=summary['digest'],journal_sha=journal_sha,source_clean_rpm=floor,
                       earliest_start_unix=cooldown_until(summary,rows))
    else:
        rates = rates_from(a.rates or '60,120,240,480')
    if not 1 <= a.concurrency <= 64 or not 1 <= a.timeout <= 45:
        raise ValueError('并发限 1–64，超时限 1–45 秒。')
    info = dict(stage='rpm',endpoint=endpoint,models=models,rates=rates,rpm=rates[-1],
                concurrency=a.concurrency,timeout_s=a.timeout,requests=sum(rates),output_cap=1,
                input_bytes_total=sum(rates)*len(TINY),total_output_cap=sum(rates),prompt=TINY,
                tpm_planning=tpm_sizing(target_tpm,rates[-1],{}),
                supported_stop=['first_429','first_non_quota_failure','reported_output_over_one','inadequate_pacing'])
    if confirm is not None:
        info['confirmation'] = confirm
    return info, checkpoint.freeze(info)


def observe(endpoint, body, start, secret, timeout, index, rung, intended, *, session_id=None):
    before=time.monotonic()
    options = {} if session_id is None else {'session_id':session_id}
    reply=request(endpoint,body,secret,timeout,**options)
    sent=reply.get('sent')
    has_terminal=reply.get('finish') in ('length','stop')
    admitted=(reply.get('status')==200 and has_terminal and not any(reply.get(k)
              for k in ('failure','error','invalid','protocol_error')))
    return {k:reply[k] for k in RATE_FIELDS if k in reply} | dict(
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


def first_rate_window(rows, classify=outcome):
    limited=sorted((r for r in rows if classify(r) in ('rpm_rejected','tpm_rejected','rate_or_quota_unclassified')),
                   key=lambda r:r['finished_s'])
    if not limited:
        return None
    reject=limited[0]
    t=reject.get('sent_s')
    window=[r for r in rows if t is not None and r.get('sent_s') is not None and t-60<r['sent_s']<=t]
    return dict(model=reject['model'],rung=reject['rung'],category=classify(reject),status=reject.get('status'),
                error=reject.get('error'),rate_headers={h:reject[h] for h in RATE_HEADERS if reject.get(h)},
                client_window_attempts=len(window),client_window_admitted=sum(r['admitted'] for r in window),
                client_window_admitted_input_tokens=sum(r['pt'] or 0 for r in window if r['admitted']),
                elapsed_s=reject['finished_s'],rid=reject.get('rid'))


def execute(info,digest,out,secret,*,body_for=None,classify=outcome,before_ramp=None):
    if body_for is None:
        bodies = [wire_body(api_for(info['endpoint']),m,[dict(role='user',content=TINY)],
                            1,False,'default',False) for m in info['models']]
        body_for = lambda i: bodies[(i-1)%len(bodies)]
    if secret in json.dumps(info):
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
    last_dispatch=None
    first_failure=None
    cache_start=None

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
                why=classify(item)
                if why and first_failure is None:
                    first_failure=why

        try:
            if before_ramp is not None:
                cache_start=before_ramp(out)
                if not cache_start['cache_verified']:
                    reason='cache_refresh_failed'
                    return 4
            for level in info['rates']:
                interval=60/level
                due=time.monotonic()
                if last_dispatch is not None:
                    due=max(due,last_dispatch+interval)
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
                    now=time.monotonic()
                    if (info['stage']=='tpm' and last_dispatch is not None
                            and now-last_dispatch>max(info.get('cache_max_idle_s',30),2*interval)):
                        first_failure='client_idle_gap'
                        break
                    serial+=1
                    body=body_for(serial)
                    intended=due
                    last_dispatch=time.monotonic()
                    due=max(due,last_dispatch)+interval
                    future=pool.submit(observe,info['endpoint'],body,start,secret,info['timeout_s'],
                                       serial,level,intended,session_id=info.get('session_id'))
                    waiting[future]=serial
                    dispatched+=1
                    last_index=serial
                while waiting:consume(None)
                os.fsync(journal.fileno())
                rung=rows[rung_start:]
                observed=peak_60(rung)
                step=dict(target_rpm=level,dispatched=dispatched,observed_rpm=observed,
                          admitted=sum(r['admitted'] for r in rung),rung_admitted_peak_60=peak_60(rung,True))
                if info['stage']=='tpm':
                    step['planned_input_tpm']=info['tpm_targets'][str(level)]
                    step['rung_admitted_input_peak_60']=timed_window(
                        [(r['sent_s'],r['pt']) for r in rung if r['admitted'] and r['sent_s'] is not None])
                    step['cache_validated_requests']=sum(classify(r) is None for r in rung)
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
            summary.update(levels=levels,first_rate_limit=first_rate_window(rows,classify))
            if info['stage']=='rpm':
                clean=clean_floor(rows,info['rates'])
                summary['clean_rung_floor']=clean
                if 'confirmation' in info:
                    summary['confirmed_rpm_floor']=min(clean,info['confirmation']['source_clean_rpm']) if reason=='ceiling_not_reached' else 0
                summary['tpm_planning']=tpm_sizing(info['tpm_planning']['planning_target_input_tpm'],
                                                  summary.get('confirmed_rpm_floor',clean),summary['rate_headers'])
            else:
                summary['cache_start']=cache_start
                summary['full_price_budget']=info['full_price_budget']
                summary['rpm_evidence']=info['rpm_evidence']
                summary['clean_input_tpm_floor']=max(
                    (v['rung_admitted_input_peak_60'] for v in levels
                     if v['cache_validated_requests']==v['dispatched']==v['target_rpm']
                     and v['observed_rpm']>=.9*v['target_rpm']),default=0)
            checkpoint.save(out/'summary.json',summary)
            csvfile(out/'attempts.csv',rows,('rung','finished_s',*RATE_FIELDS))
            print(json.dumps(summary,ensure_ascii=False),flush=True)
    return 0 if reason=='ceiling_not_reached' else 4


def main():
    os.umask(0o077)
    p=audit.SafeParser(description='Concurrent low-cost RPM ceiling probe')
    p.add_argument('cmd',choices=('plan','live'))
    p.add_argument('--endpoint',required=True)
    p.add_argument('--model',required=True)
    p.add_argument('--api',choices=ROUTES)
    p.add_argument('--rates')
    p.add_argument('--confirm-from',type=Path)
    p.add_argument('--target-tpm',type=int,default=DEFAULT_TPM_TARGET)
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
    if a.out.expanduser().exists():
        raise ValueError('请使用新的输出目录。')
    key = token or audit.credential(a.credential,info['endpoint'])
    if 'confirmation' in info:
        wait_for_cooldown(info['confirmation']['earliest_start_unix'])
    return execute(info,digest,a.out,key)


if __name__=='__main__':
    try:
        sys.exit(main())
    except (OSError,ValueError,KeyError,TypeError,CredentialError,Cancelled) as e:
        sys.exit(redact(str(e)))
