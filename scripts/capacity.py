"""Budgeted cache validation and long-input TPM, using a confirmed single-model RPM."""
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import time

import audit
import checkpoint
from connect import Cancelled, CredentialError, SOURCES, model_ids, normalize
from quota import prompt
from report import csvfile
from rpm_ceiling import (DEFAULT_TPM_TARGET, RATE_FIELDS, clean_floor, cooldown_until, execute,
                         observe, outcome, read_run, tpm_sizing, wait_for_cooldown)
from transport import ROUTES, api_for, redact, sha, wire_body


def full_price(requests, max_input, input_rate, output_rate):
    return requests * (max_input * Decimal(input_rate) + Decimal(output_rate)) / 1_000_000


def price(value):
    if not re.fullmatch(r'\d{1,7}(?:\.\d{1,12})?', value):
        raise ValueError('价格和预算应为非负 USD 十进制数。')
    return format(Decimal(value).normalize(),'f')


def cache_body(info):
    prefix = prompt(info['input_bytes'] - len('\nRequest 000000\n'),info['seed'])
    api = api_for(info['endpoint'])
    model = info['models'][0]

    def body(i):
        number = 0 if info['exact_body'] else i+info.get('body_offset',0)
        return wire_body(api,model,[dict(role='user',content=prefix+f'\nRequest {number:06d}\n')],
                         1,False,'default',False)

    return body


def cache_request_hashes(info):
    body=cache_body(info)
    return [sha(json.dumps(body(i),ensure_ascii=False,separators=(',',':')))
            for i in range(1,info['requests']+1)]


def cache_check(row, info):
    """Missing cache telemetry stays distinct from an explicit zero."""
    basic = outcome(row)
    if basic:
        error = str(row.get('error') or '')
        if basic in ('rate_or_quota_unclassified','rpm_rejected') and re.search(
                r'(?i)\bTPM\b|tokens?\s*(?:per|/)\s*min(?:ute)?|每分钟.{0,8}(?:token|令牌)',error):
            return 'tpm_rejected' if basic=='rate_or_quota_unclassified' else 'rate_or_quota_unclassified'
        return basic
    tokens, cached = row.get('pt'), row.get('cached')
    if type(tokens) is not int or tokens <= 0:
        return 'prompt_usage_missing'
    if tokens > info['max_input_tokens']:
        return 'input_limit_not_respected'
    if cached is None:
        return 'cache_usage_unreported'
    if type(cached) is not int or not 0 <= cached <= tokens:
        return 'invalid_cache_usage'
    if cached == 0 or cached < tokens * Decimal(info['min_cache_ratio']):
        return 'cache_below_goal'
    return None


def assess_cache(info, rows):
    results = []
    seen = set()
    for row in rows:
        issue = cache_check(row,info)
        response_id = row.get('response_id') or row.get('rid')
        if response_id and response_id in seen:
            issue = 'duplicate_response_id'
        if response_id:
            seen.add(response_id)
        if info['exact_body'] and not response_id and issue is None:
            issue = 'response_identity_missing'
        results.append(issue)
    warmup = info['warmup']
    checks = results[warmup:]
    acceptable_warmup = all(issue in (None,'cache_usage_unreported','cache_below_goal')
                            for issue in results[:warmup])
    accepted = (len(results)==info['requests'] and len(checks)==info['checks']>=2
                and acceptable_warmup and all(i is None for i in checks))
    return dict(cache_verified=accepted, warmup_attempts=min(warmup,len(results)), checks=len(checks),
                verified_hits=checks.count(None), check_outcomes=[i or 'hit' for i in checks],
                min_input_tokens=min((r['pt'] for r in rows if type(r.get('pt')) is int),default=None),
                warmup_outcomes=[i or 'hit' for i in results[:warmup]])


def checked_cache_run(directory, endpoint=None, models=None):
    plan, summary, rows, journal = read_run(directory,'cache',endpoint,models)
    expected = plan['request_hashes']
    if len(rows)>len(expected) or any(
            r.get('i')!=i or r.get('request_sha')!=expected[i-1] for i,r in enumerate(rows,1)):
        raise ValueError('缓存回执与原始计划的请求哈希不一致。')
    return plan, summary, rows, journal, assess_cache(plan,rows)


def prepare(a):
    endpoint = normalize(a.endpoint,a.api)
    models = model_ids(a.model)
    if len(models)!=1:
        raise ValueError('每次长请求容量测试只接受一个明确型号。多型号分别验证。')
    if not 1 <= a.timeout <= 90:
        raise ValueError('超时需为 1–90 秒。')
    input_rate = price(a.input_usd_per_million)
    output_rate = price(a.output_usd_per_million)
    ceiling = price(a.max_cost_usd)
    info = dict(stage=a.stage,endpoint=endpoint,models=models,output_cap=1,timeout_s=a.timeout)
    prior_cost = Decimal(0)
    refresh_cost = Decimal(0)
    refresh_requests = 0
    if a.stage=='cache':
        if not 128 <= a.input_bytes <= 2_000_000 or not 1 <= a.max_input_tokens <= 2_000_000:
            raise ValueError('输入字节及 Token 上界超过长请求探针支持范围。')
        ratio = price(a.min_cache_ratio)
        if not 0 < Decimal(ratio) <= 1 or not 1 <= a.warmup <= 5 or not 2 <= a.checks <= 10 or not 0 <= a.wait <= 60:
            raise ValueError('命中比例需为 0–1 内的正数，预热 1–5 笔，连续验证 2–10 笔，间隔 0–60 秒。')
        if not re.fullmatch(r'[A-Za-z0-9._-]{1,128}',a.seed):
            raise ValueError('使用不含凭证的测试种子。')
        if a.session_id is not None and not re.fullmatch(r'[A-Za-z0-9._-]{1,128}',a.session_id):
            raise ValueError('会话标识格式无效。')
        info.update(input_bytes=a.input_bytes,max_input_tokens=a.max_input_tokens,min_cache_ratio=ratio,
                    warmup=a.warmup,checks=a.checks,wait_s=a.wait,seed=a.seed,session_id=a.session_id,
                    exact_body=a.exact_body,requests=a.warmup+a.checks)
        info['request_hashes'] = cache_request_hashes(info)
    else:
        cache, cache_summary, _, cache_hash, verdict = checked_cache_run(a.cache_from,endpoint,models)
        if not verdict['cache_verified'] or cache_summary.get('reason')!='finished':
            raise ValueError('同一请求配方的缓存预热未达到连续命中门槛。')
        earliest = 0
        rate_headers = {}
        known_rpm = a.known_rpm
        if a.rpm_from is not None and known_rpm is not None:
            raise ValueError('已知 RPM 和实测报告只选择一种。')
        if known_rpm is not None:
            if known_rpm<2:
                raise ValueError('已知 RPM 至少为 2，并适用于同一 Key、接口和型号。')
            floor = known_rpm
            rpm_evidence = dict(source='user_known',rpm=floor)
        elif a.rpm_from is not None:
            rpm_plan, rpm, rpm_rows, rpm_hash = read_run(a.rpm_from,'rpm',endpoint,models)
            floor = rpm.get('confirmed_rpm_floor')
            confirmation = rpm_plan.get('confirmation')
            if (not confirmation or rpm['reason']!='ceiling_not_reached' or type(floor) is not int or floor<2
                    or floor!=min(clean_floor(rpm_rows,rpm_plan['rates']),confirmation['source_clean_rpm'])):
                raise ValueError('需要同一接口及单一型号的无异常 RPM 复测报告。初探峰值不能用于长请求。')
            rpm_evidence = dict(source='confirmed_run',rpm=floor,digest=rpm['digest'],journal_sha=rpm_hash)
            earliest = cooldown_until(rpm,rpm_rows)
            rate_headers = rpm.get('rate_headers',{})
        else:
            raise ValueError('缓存连续命中已通过。请核对同一 Key、接口和型号的已知 RPM；未知时先低成本探测并复测。')
        previous_budget=cache['full_price_budget']
        if previous_budget['input_usd_per_million']!=input_rate or previous_budget['output_usd_per_million']!=output_rate:
            raise ValueError('缓存预检和 TPM 必须用同一报价核算。')
        prior_cost=full_price(cache['requests'],cache['max_input_tokens'],input_rate,output_rate)
        target = DEFAULT_TPM_TARGET if getattr(a,'target_tpm',None) is None else a.target_tpm
        targets = [int(v) for v in a.tpm_rates.split(',')] if a.tpm_rates is not None else [target]
        idle = getattr(a,'cache_max_idle',30)
        if (not 1 <= len(targets) <= 5 or targets!=sorted(set(targets)) or min(targets)<1
                or not 1 <= a.concurrency <= 64 or not 1 <= idle <= 300):
            raise ValueError('提供 1–5 档递增输入 TPM，并发限制 1–64，缓存空闲界限需为 1–300 秒。')
        calibrated = verdict['min_input_tokens']
        rates = [(target+calibrated-1)//calibrated for target in targets]
        minimum_input = (targets[-1]+floor-1)//floor
        if rates[-1]>floor:
            raise ValueError(f'目标 TPM 超过可用 RPM。按 {floor} RPM，每笔至少需要 {minimum_input} 个实测输入 Token，请先验证对应长前缀。')
        if len(set(rates))!=len(rates) or min(rates)<2 or sum(rates)>1200:
            raise ValueError('校准后的档位重叠、低于每分钟两笔或超过总请求数限制。')
        for k in ('input_bytes','max_input_tokens','min_cache_ratio','seed','session_id','exact_body'):
            info[k]=cache[k]
        refresh_requests=cache['requests']
        refresh_cost=full_price(refresh_requests,cache['max_input_tokens'],input_rate,output_rate)
        refresh=cache|dict(body_offset=cache['requests'],gate_only=True,timeout_s=a.timeout,
                            wait_s=max(cache['wait_s'],60/floor))
        refresh['request_hashes']=cache_request_hashes(refresh)
        refresh_digest=checkpoint.freeze(refresh)
        info.update(rpm=rates[-1],rates=rates,tpm_targets={str(r):t for r,t in zip(rates,targets)},
                    concurrency=a.concurrency,requests=sum(rates),calibrated_input_tokens=calibrated,
                    cache_max_idle_s=idle,force_cache_refresh=getattr(a,'refresh_cache',False),rpm_budget=floor,rpm_evidence=rpm_evidence,
                    tpm_planning=tpm_sizing(targets[-1],floor,rate_headers),
                    minimum_input_tokens_per_request=minimum_input,
                    cache_evidence=dict(digest=cache_summary['digest'],journal_sha=cache_hash,
                                        completed_at_unix=cache_summary['completed_at_unix']),
                    cache_refresh=dict(plan=refresh,digest=refresh_digest),
                    earliest_start_unix=earliest)
        if rpm_evidence['source']=='confirmed_run':
            info['confirmed_rpm_floor'] = floor
    worst = full_price(info['requests'],info['max_input_tokens'],input_rate,output_rate)
    total = worst+prior_cost+refresh_cost
    if total>Decimal(ceiling):
        raise ValueError(f'全价预算不足。按输入上界及 1 输出 Token，合计至少需预留 USD {total:f}。')
    max_requests = info['requests']+refresh_requests
    info['full_price_budget'] = dict(input_usd_per_million=input_rate,output_usd_per_million=output_rate,
                                     phase_full_price_usd=format(worst,'f'),previous_cache_full_price_usd=format(prior_cost,'f'),
                                     cache_refresh_full_price_usd=format(refresh_cost,'f'),
                                     planned_full_price_usd=format(total,'f'),max_cost_usd=ceiling,
                                     input_tokens_upper=max_requests*info['max_input_tokens'],
                                     output_tokens_upper=max_requests)
    return info,checkpoint.freeze(info)


def execute_cache(info, digest, directory, secret):
    if secret in json.dumps(info):
        raise ValueError('凭证与计划重叠。')
    out=audit.newdir(directory)
    checkpoint.save(out/'plan.json',info|{'digest':digest})
    make_body=cache_body(info)
    rows=[]
    reason='finished'
    start=time.monotonic()
    try:
        with (out/'results.jsonl').open('x',encoding='utf-8') as journal:
            for i in range(1,info['requests']+1):
                if i>(1 if info.get('gate_only') else info['warmup']) and info['wait_s']:
                    time.sleep(info['wait_s'])
                row=observe(info['endpoint'],make_body(i),start,secret,info['timeout_s'],i,0,time.monotonic(),
                            session_id=info['session_id'])
                rows.append(row)
                print(json.dumps(row,ensure_ascii=False),file=journal,flush=True)
                os.fsync(journal.fileno())
                issue=cache_check(row,info)
                if (issue not in (None,'cache_usage_unreported','cache_below_goal')
                        or (info.get('gate_only') and i>info['warmup'] and issue)):
                    reason=issue
                    break
    except KeyboardInterrupt:
        reason='cancelled'
    except Exception:
        reason='interrupted'
        raise
    finally:
        verdict=assess_cache(info,rows)
        summary=dict(stage='cache',endpoint=info['endpoint'],models=info['models'],digest=digest,
                     scheduled=len(rows),planned=info['requests'],reason=reason,completed_at_unix=time.time(),
                     full_price_budget=info['full_price_budget'],**verdict)
        checkpoint.save(out/'summary.json',summary)
        csvfile(out/'attempts.csv',rows,('finished_s',*RATE_FIELDS))
        print(json.dumps(summary,ensure_ascii=False),flush=True)
    return 0 if reason=='finished' and verdict['cache_verified'] else 4


def execute_tpm(info,digest,directory,secret):
    wait_for_cooldown(info['earliest_start_unix'])
    refresh=info['cache_refresh']
    refresh_plan=refresh['plan']
    body=cache_body(info)
    used_suffixes=refresh_plan['body_offset']+refresh_plan['requests']

    def verify_start(out):
        idle=time.time()-info['cache_evidence']['completed_at_unix']
        if not info['force_cache_refresh'] and 0 <= idle <= info['cache_max_idle_s']:
            return dict(cache_verified=True,mode='recent_preflight',attempted=0)
        proof=out/'cache-refresh'
        code=execute_cache(refresh_plan,refresh['digest'],proof,secret)
        summary=json.loads((proof/'summary.json').read_text())
        return dict(cache_verified=code==0,mode='refreshed',attempted=summary['scheduled'],reason=summary['reason'])

    return execute(info,digest,directory,secret,body_for=lambda i:body(i+used_suffixes),
                   classify=lambda row:cache_check(row,info),before_ramp=verify_start)


def main():
    os.umask(0o077)
    parser=audit.SafeParser(description='Price-bounded cache preflight and long-input TPM')
    modes=parser.add_subparsers(dest='cmd',required=True)
    for mode in ('plan','live'):
        command=modes.add_parser(mode)
        stages=command.add_subparsers(dest='stage',required=True)
        for stage in ('cache','tpm'):
            p=stages.add_parser(stage)
            p.add_argument('--endpoint')
            p.add_argument('--model')
            p.add_argument('--api',choices=ROUTES)
            p.add_argument('--timeout',type=int,default=45)
            p.add_argument('--input-usd-per-million',required=True)
            p.add_argument('--output-usd-per-million',required=True)
            p.add_argument('--max-cost-usd',required=True)
            if mode=='live':
                p.add_argument('--send',required=True)
                p.add_argument('--out',type=Path,required=True)
            p.add_argument('--context-stdin',action='store_true')
            p.add_argument('--credential',choices=SOURCES,default='auto')
            if stage=='cache':
                p.add_argument('--input-bytes',type=int,required=True)
                p.add_argument('--max-input-tokens',type=int,required=True)
                p.add_argument('--seed',required=True)
                p.add_argument('--warmup',type=int,default=1)
                p.add_argument('--checks',type=int,default=3)
                p.add_argument('--wait',type=int,default=0)
                p.add_argument('--min-cache-ratio',default='0.70')
                p.add_argument('--session-id')
                p.add_argument('--exact-body',action='store_true')
            else:
                rpm=p.add_mutually_exclusive_group()
                rpm.add_argument('--known-rpm',type=int)
                rpm.add_argument('--rpm-from',type=Path)
                p.add_argument('--cache-from',type=Path,required=True)
                target=p.add_mutually_exclusive_group()
                target.add_argument('--target-tpm',type=int)
                target.add_argument('--tpm-rates')
                p.add_argument('--concurrency',type=int,default=16)
                p.add_argument('--cache-max-idle',type=int,default=30)
                p.add_argument('--refresh-cache',action='store_true')
    replay=modes.add_parser('replay-cache')
    replay.add_argument('--from-run',type=Path,required=True)
    a=parser.parse_args()
    if a.cmd=='replay-cache':
        _, summary, _, _, verdict=checked_cache_run(a.from_run)
        print(json.dumps(dict(digest=summary['digest'],reason=summary['reason'],**verdict),ensure_ascii=False))
        return 0 if verdict['cache_verified'] and summary['reason']=='finished' else 4
    a.stages=None
    bound=audit.task_context(a)
    info,digest=prepare(a)
    if a.cmd=='plan':
        print(json.dumps(info|{'digest':digest},ensure_ascii=False))
        return 0
    if a.send!=digest or a.out.expanduser().exists():
        raise ValueError('请先预览，并使用一致的摘要和新结果目录。')
    secret=bound or audit.credential(a.credential,info['endpoint'])
    if a.stage=='cache':
        return execute_cache(info,digest,a.out,secret)
    return execute_tpm(info,digest,a.out,secret)


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except (OSError,ValueError,TypeError,KeyError,ArithmeticError,CredentialError,Cancelled) as exc:
        raise SystemExit(redact(str(exc))) from None
