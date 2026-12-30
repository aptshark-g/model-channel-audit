"""Low-cost, paced RPM and input-TPM observations for an authorized API."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
import time

import audit
import checkpoint
from connect import Cancelled, CredentialError, SOURCES, model_ids, normalize
from diagnosis import retry_seconds
from report import csvfile
from transport import ROUTES, api_for, redact, request, sha, wire_body

TINY = 'Reply only with the digit 1.'
RATE_HEADERS = ('Retry-After', 'X-RateLimit-Limit-Requests', 'X-RateLimit-Remaining-Requests',
                'X-RateLimit-Reset-Requests', 'X-RateLimit-Limit-Tokens',
                'X-RateLimit-Remaining-Tokens', 'X-RateLimit-Reset-Tokens')
FIELDS = ('i','model','planned_s','begin_s','sent_s','duration_s','status','verdict','admitted','finish',
          'pt','ct','rt','cached','generated_for_guard','rid','failure','error_phase','error_code','error',*RATE_HEADERS)


def prompt(nbytes, unique):
    if not nbytes:
        return TINY
    head = TINY + ' Ignore the following padding.\n'
    remaining = nbytes - len(head)
    return head + ''.join(sha(f'quota-v1/{unique}/{i}') for i in range((remaining + 63) // 64))[:remaining]


def plan(a):
    endpoint = normalize(a.endpoint, a.api)
    models = model_ids(a.model)
    if not 1 <= a.rpm <= 120 or not 1 <= a.requests <= min(a.rpm, 60):
        raise ValueError('RPM 需在 1–120，单次最多发 60 笔且笔数不得超过计划 RPM。')
    if not 1 <= a.output_cap <= 8 or not 1 <= a.timeout <= 90:
        raise ValueError('小额探针要求输出上限 1–8、超时 1–90 秒。')
    source = None
    if a.stage == 'rpm':
        if a.rpm_from or a.known_rpm or a.input_bytes is not None:
            raise ValueError('RPM 阶段固定极短输入。')
        nbytes = 0
    else:
        if bool(a.rpm_from) == bool(a.known_rpm):
            raise ValueError('TPM 需要 --rpm-from 或 --known-rpm，两者选其一。')
        nbytes = a.input_bytes if a.input_bytes is not None else 1024
        if not 128 <= nbytes <= 16384 or a.requests * nbytes > 262144:
            raise ValueError('TPM 探针输入每笔限 128–16384 字节，合计不超过 262144 字节。')
        safe_rpm = a.known_rpm
        if a.rpm_from:
            evidence = json.loads(a.rpm_from.read_text())
            if (evidence.get('stage') != 'rpm' or evidence.get('endpoint') != endpoint
                    or set(evidence.get('models', [])) != set(models)):
                raise ValueError('RPM 证据须来自同一接口和型号集合。')
            if 'confirmed_rpm_floor' in evidence:
                safe_rpm = evidence['confirmed_rpm_floor']
            elif 'clean_rung_floor' in evidence:
                safe_rpm = evidence['clean_rung_floor']
            else:
                safe_rpm = evidence.get('observed_rpm_floor')
            if type(safe_rpm) is not int or safe_rpm <= 0:
                raise ValueError('RPM 批次没有可用的放行下界。')
            cooldown_at = max(evidence.get('completed_at_unix', 0), a.rpm_from.stat().st_mtime)
            retry_delays = [retry_seconds({'Retry-After':value}) or 0
                            for value in evidence.get('rate_headers',{}).get('Retry-After',[])]
            source = {'rpm_batch': evidence['digest'], 'known_safe_rpm': safe_rpm,
                      'earliest_start_unix': round(cooldown_at+max([60,*retry_delays]),3)}
        else:
            source = {'user_known_rpm': safe_rpm}
        if safe_rpm <= 0 or a.rpm > safe_rpm:
            raise ValueError('TPM 请求速率超过提供的已知 RPM 或实测下界。')
    api = api_for(endpoint)
    jobs = []
    for i in range(a.requests):
        model = models[i % len(models)]
        content = prompt(nbytes, f'{a.seed}/{i}')
        body = wire_body(api, model, [dict(role='user', content=content)], a.output_cap, False, 'default', False)
        jobs.append(body)
    info = dict(stage=a.stage, endpoint=endpoint, models=models, rpm=a.rpm, requests=a.requests,
                input_bytes_each=nbytes or len(TINY), input_bytes_total=(nbytes or len(TINY))*a.requests,
                output_cap=a.output_cap, total_output_cap=a.output_cap*a.requests,
                timeout_s=a.timeout, rpm_evidence=source, seed=a.seed, stop_on=['first_rate_limit','unexpected_output_use','delivery_error'],
                body_shas=[sha(json.dumps(body,sort_keys=True,ensure_ascii=False)) for body in jobs])
    return jobs, info, checkpoint.freeze(info)


def timed_window(records):
    window = deque()
    maximum = 0
    weight = 0
    for t, val in sorted(records, key=lambda r: r[0]):
        if val is None:
            continue
        while window and t - window[0][0] >= 60:
            weight -= window.popleft()[1]
        window.append((t, val))
        weight += val
        maximum = max(maximum, weight)
    return maximum


def amount(r, key):
    n = r.get(key)
    return n if type(n) is int and n >= 0 else None


def generated_tokens(r):
    usage = [amount(r,'ct'), amount(r,'rt')]
    total, prompt = amount(r,'total'), amount(r,'pt')
    if total is not None and prompt is not None and total >= prompt:
        usage.append(total-prompt)
    known = [n for n in usage if n is not None]
    return max(known) if known else None


def batch_summary(info, digest, rows, reason):
    sent = [r for r in rows if r.get('sent_s') is not None]
    admitted = [r for r in sent if r['admitted']]
    def counts(rr):
        return timed_window([(r['sent_s'], 1) for r in rr])
    def input_peak(rr):
        if not rr or any(r['pt'] is None for r in rr):
            return None
        return timed_window([(r['sent_s'], r['pt']) for r in rr])
    per_model = {}
    for model in info['models']:
        rows_m = [r for r in rows if r['model']==model]
        allowed_m = [r for r in admitted if r['model']==model]
        per_model[model] = dict(attempted=len(rows_m),admitted=len(allowed_m),
                                observed_rpm_floor=counts(allowed_m),observed_input_tpm_floor=input_peak(allowed_m),
                                prompt_tokens=[r['pt'] for r in allowed_m],cached_tokens=[r['cached'] for r in allowed_m])
    headers = {h: sorted({r[h] for r in rows if r.get(h)}) for h in RATE_HEADERS}
    return dict(stage=info['stage'],endpoint=info['endpoint'],models=info['models'],digest=digest,
                reason=reason,scheduled=len(rows),sent=len(sent),planned=info['requests'],admitted=len(admitted),
                target_rpm=info['rpm'],sent_window_max=counts(sent),observed_rpm_floor=counts(admitted),
                observed_input_tpm_floor=input_peak(admitted),reported_input_tokens_total=sum(r['pt'] or 0 for r in admitted),
                reported_input_tokens_missing=sum(r['pt'] is None for r in admitted),
                reported_generated_total=sum(r['generated_for_guard'] or 0 for r in admitted),
                reported_generated_missing=sum(r['generated_for_guard'] is None for r in admitted),
                completed_at_unix=time.time(),
                scope='combined under this credential; per-model figures are contributions to this run',
                per_model=per_model,rate_headers={k:v for k,v in headers.items() if v})


def execute(jobs, info, digest, directory, secret):
    if secret in json.dumps([jobs, info], ensure_ascii=False):
        raise ValueError('凭证与计划重叠。')
    out = audit.newdir(directory)
    checkpoint.save(out/'plan.json', info | {'digest':digest})
    checkpoint.save(out/'checkpoint.json',dict(completed=0,pending=None))
    rows = []
    reason = 'finished'
    started = time.monotonic()
    next_slot = started
    try:
        with (out/'results.jsonl').open('x', encoding='utf-8') as journal:
            for i,body in enumerate(jobs,1):
                time.sleep(max(0, next_slot-time.monotonic()))
                now = time.monotonic()
                next_slot = now + 60/info['rpm']
                checkpoint.save(out/'checkpoint.json',dict(completed=len(rows),pending=i))
                result = request(info['endpoint'],body,secret,info['timeout_s'])
                sent_at = result.get('sent')
                row = {k:result.get(k) for k in FIELDS if k in result}
                generated = generated_tokens(result)
                admitted = (result.get('status')==200 and result.get('finish') in ('stop','length')
                            and not result.get('failure') and not result.get('invalid')
                            and not result.get('protocol_error') and not result.get('error'))
                row.update(i=i,model=body['model'],planned_s=round((i-1)*60/info['rpm'],4),
                           begin_s=round(now-started,4),sent_s=round(now-started+sent_at,4) if sent_at is not None else None,
                           duration_s=result.get('sec'),admitted=admitted,pt=amount(result,'pt'),ct=amount(result,'ct'),
                           rt=amount(result,'rt'),cached=amount(result,'cached'),generated_for_guard=generated)
                rows.append(row)
                print(json.dumps(row,ensure_ascii=False),file=journal,flush=True)
                os.fsync(journal.fileno())
                checkpoint.save(out/'checkpoint.json',dict(completed=len(rows),pending=None))
                code = str(result.get('error_code') or '').lower()
                if result.get('status')==429 or code in ('429','resource_exhausted','rate_limit_exceeded','rate_limit_error','too_many_requests'):
                    reason='rate_or_quota'
                elif result.get('verdict')=='cancelled':
                    reason='cancelled'
                elif not admitted:
                    reason='delivery_error'
                elif generated is not None and generated>info['output_cap']:
                    reason='output_limit_not_respected'
                elif info['stage']=='tpm' and row['pt'] is None:
                    reason='prompt_usage_missing'
                elif generated is None:
                    reason='output_usage_missing'
                if reason!='finished':
                    break
    except KeyboardInterrupt:
        reason='cancelled'
    finally:
        summary=batch_summary(info,digest,rows,reason)
        checkpoint.save(out/'summary.json',summary)
        csvfile(out/'attempts.csv',rows,FIELDS)
        print(json.dumps(summary,ensure_ascii=False),flush=True)
    return 0 if reason=='finished' else 4


def main():
    os.umask(0o077)
    parser = audit.SafeParser(description='Low-cost RPM and input-TPM observations')
    parser.add_argument('cmd', choices=('plan','live'))
    parser.add_argument('stage', choices=('rpm','tpm'))
    parser.add_argument('--endpoint')
    parser.add_argument('--model')
    parser.add_argument('--api',choices=ROUTES,default=None)
    parser.add_argument('--rpm',type=int,default=12)
    parser.add_argument('--requests',type=int,default=12)
    parser.add_argument('--input-bytes',type=int)
    parser.add_argument('--output-cap',type=int,default=1)
    parser.add_argument('--timeout',type=int,default=25)
    parser.add_argument('--known-rpm',type=int)
    parser.add_argument('--rpm-from',type=Path)
    parser.add_argument('--seed',type=int,default=0)
    parser.add_argument('--credential',choices=SOURCES,default='auto')
    parser.add_argument('--context-stdin',action='store_true')
    parser.add_argument('--send')
    parser.add_argument('--out',type=Path)
    parser.set_defaults(stages=None)
    a = parser.parse_args()
    context_key = audit.task_context(a)
    jobs, info, digest = plan(a)
    if a.cmd=='plan':
        print(json.dumps(info|{'digest':digest},ensure_ascii=False))
        return 0
    if digest!=a.send or a.out is None:
        raise ValueError('预览后用相同参数、摘要和新目录开始测试。')
    if a.out.expanduser().exists():
        raise ValueError('请使用新的输出目录。')
    token = context_key or audit.credential(a.credential,info['endpoint'])
    earliest = (info['rpm_evidence'] or {}).get('earliest_start_unix',0)
    if earliest > time.time():
        wait = earliest-time.time()
        if wait>65:
            raise ValueError('上一轮要求更长的冷却。等待预览所示时间后再运行。')
        print(json.dumps(dict(cooldown_seconds=round(wait,2))),flush=True)
        time.sleep(max(0,wait))
    return execute(jobs,info,digest,a.out,token)


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError, CredentialError, Cancelled) as exc:
        raise SystemExit(redact(str(exc))) from None
