"""Local decision support for agent-led discovery. Never contacts a search service."""
import json
from collections import Counter, defaultdict
from datetime import date
from math import sqrt
from urllib.parse import urlsplit

import checkpoint
from connect import valid_model
from prepare import model_match, packed, require, validated
from transport import api_for, redact, sha, wire_body


def guidance(rows):
    """Return fixed hints, never copy private input, endpoints or model output to searches."""
    public=[r for r in rows if r.get('stage') in ('public','followup','facts')]
    scored=[r for r in public if r.get('verdict')=='complete' and r.get('grade') in ('correct','wrong')]
    issues=Counter(r.get('domain') or r.get('task') for r in scored if r['grade']=='wrong')
    dated=any(isinstance(r.get('recent_n'),int) and r['recent_n']>0 for r in public)
    comparisons={}
    for r in scored:
        target,peer=r.get('ref_rate'),r.get('baseline_rate')
        if (r.get('payload') and r.get('baseline_model') and isinstance(target,(int,float))
                and isinstance(peer,(int,float)) and target!=peer):
            comparisons.setdefault(r['baseline_model'],{}).setdefault(r['payload'],set()).add(
                (r['grade']=='correct')==(target>peer))
    # One vote per input and comparator, regardless of repeated runs. A tie is
    # a reason to look for more evidence, never a model classifier.
    ties=0
    for inputs in comparisons.values():
        votes=sum(1 if v=={True} else -1 if v=={False} else 0 for v in inputs.values())
        ties+=int(votes==0)
    if any(isinstance(r.get('ct'),(int,float)) and isinstance(r.get('cap'),int) and r['ct']>r['cap'] for r in rows):
        action='check_budget'
        hint='报告用量超出上限，核清计费口径前暂停追加。'
    elif any(r.get('verdict') not in ('complete','length_partial','length_empty') for r in rows):
        action='resolve_delivery'
        hint='先核对鉴权、限流、未知回执或传输故障。暂停付费扩测。'
    elif not scored and any(r.get('finish')=='length' or str(r.get('verdict')).startswith('length_') for r in public or rows):
        action='check_budget'
        hint='先查输出预算、推理消耗和可交付性。优先寻找历史能在该预算完成的对照题。'
    elif not scored:
        action='find_baseline'
        hint='寻找准确型号及档位的逐题公开记录，区分金标、模型实答与排行榜。'
    elif ties:
        action='seek_contrast'
        hint='同一对照下的不同题支持相反解释或重复结果冲突。查近期独立题源，补双向对照和未参与选题的留出题。'
    elif not issues or all(r['grade']=='wrong' for r in scored):
        action='seek_contrast'
        hint='检查天花板或地板效应。换独立题源，找候选型号双向表现差异与共同稳定的控制题。'
    else:
        action='replicate'
        hint='复核错题评分及预算。用不同来源的同能力任务验证，再找能反驳当前判断的题。'
    return dict(action=action,advice=hint,tied_comparisons=ties,scored=len(scored),wrong=sum(issues.values()),
                needs_dates=not dated,distinct_inputs=len({r['payload'] for r in scored if r.get('payload')}),
                interpretation='仅提议下一步。未授权时只做公开资料检索与离线计划，不能据此认定型号。')


def parent(a):
    folder=a.from_run
    require(folder.is_dir() and not folder.is_symlink(),'需要已完成的本地原批次。')
    paths=[folder/name for name in ('plan.json','decision.json','results.jsonl','checkpoint.json')]
    require(all(p.is_file() and not p.is_symlink() for p in paths),'缺少原批次的完整回执或检查点。')
    plan,decision,log,state=paths
    info=json.loads(plan.read_bytes())
    batch=checkpoint.digest(info)
    end=json.loads(decision.read_bytes())
    mark=json.loads(state.read_bytes())
    require(batch==end['batch']==mark['batch'] and end['reason']=='finished' and not end['stopped']
            and not mark['pending'] and mark['completed']==len(info['items'])==end['attempted'],
            '原批次尚未完整结束，请先处理在途或失败请求。')
    rows=[json.loads(line) for line in log.read_bytes().splitlines()]
    require(len(rows)==len(info['items']) and rows,'原批次记录缺失。')
    for row,item in zip(rows,info['items']):
        require(all(row.get(k)==item.get(k) for k in ('payload','family_sha','board_sha','art_sha','cap','bytes_in')),
                '原批次题面或预算与回执不符。')
        require(row['batch']==batch and row['id']==item['id'] and row['request_sha']==item['request_sha']
                and row['model']==item.get('requested_model',info['model']) and row['endpoint']==info['endpoint'],
                '原批次请求与计划不符。')
    same=[r for r in rows if r['model']==a.model]
    require(same and info['endpoint']==a.endpoint,'追加验证仅限原接口、原型号。')
    require(all(r.get('verdict') in ('complete','length_partial','length_empty') for r in rows)
            and not any(isinstance(r.get('ct'),(int,float)) and r['ct']>r['cap'] for r in rows),
            '原批次存在未核实的交付或计量异常，先排障。')
    advice=guidance(same)
    require(advice['action'] not in ('resolve_delivery','check_budget'),advice['advice'])
    last=info.get('followup',{})
    limits=dict(requests=a.budget_requests,output=a.budget_output,input_bytes=a.budget_input_bytes)
    require(all(type(n) is int and n>0 for n in limits.values()),'需要累计授权的请求数、输出上限和输入字节上限。')
    if last:require(limits==last['limits'],'不能在续测时改变累计授权。')
    used=last.get('used_after',dict(requests=len(rows),output=sum(r['cap'] for r in info['items']),
                                   input_bytes=sum(r['bytes_in'] for r in info['items'])))
    require(all(used[k]<limits[k] for k in limits),'累计预算已用尽。')
    seen=set(last.get('seen',[]))
    tasks=set(last.get('tasks',[]))
    misses=set()
    for r in rows:
        if r['model']==a.model:
            if r.get('grade')=='wrong':misses.add(r.get('domain') or r['task'])
            seen.update(r[k] for k in ('payload','family_sha','board_sha','art_sha') if r.get(k))
            tasks.add(r.get('domain') or r['task'])
    return dict(parent_batch=batch,parent_log=checkpoint.hash_file(log),limits=limits,used_before=used,
                seen=sorted(seen),tasks=sorted(tasks),misses=sorted(misses),advice=advice)


def reserve(a,info,out):
    """Prevent parallel agents or a restart spending a completed round twice."""
    lock=a.from_run/'.batch.lock'
    require(not lock.is_symlink() and (not lock.exists() or lock.is_file() and lock.stat().st_nlink==1),'原批次锁文件异常。')
    with checkpoint.locked(a.from_run):
        require(parent(a)=={k:info['followup'][k] for k in ('parent_batch','parent_log','limits','used_before','seen','tasks','misses','advice')},
                '原回执或预算已变化，停止。')
        path=a.from_run/'followup.json'
        record=dict(batch=checkpoint.digest(info),output_sha=sha(str(out.resolve())))
        if path.exists() or path.is_symlink():
            require(a.resume and not path.is_symlink() and json.loads(path.read_bytes())==record,
                    '原批次已分配后续预算。仅可续跑已冻结的下一轮，或从最新完成轮继续。')
        else:
            require(not a.resume,'缺少原续测登记，禁止重发。')
            checkpoint.save(path,record)


def safe_label(value):
    return isinstance(value,str) and 0<len(value)<=180 and value.isprintable() and value==redact(value)


def candidate(item,a,cutoff):
    """Only a vetted public text task can become a request. Never accept wire parameters."""
    required={'dataset','version','url','id','domain','messages','answers','observations','family','split'}
    require(isinstance(item,dict) and set(item)==required,'候选题字段不符合约定。禁止目标、凭证或其他参数。')
    require(all(safe_label(item[k]) for k in ('dataset','version','id','domain','family')),'无效公开题标识。')
    require(safe_label(item['url']),'公开网址无效。')
    url=urlsplit(item['url'])
    require(url.scheme=='https' and url.hostname and not url.username and not url.password and not url.query
            and not url.fragment and '@' not in url.netloc,'请使用不带凭证和查询串的公开来源链接。')
    require(item['split'] in ('explore','holdout'),'候选题需预先区分探索和独立验证。')
    messages=validated(item['messages'])
    require(len(messages)==1 and messages[0]['content'].strip(),'多轮任务请使用单独授权的流程。')
    require(all(redact(m['content'])==m['content'] for m in messages),'题面疑含凭证。')
    payload=sha(packed(messages))
    answers=item['answers']
    require(isinstance(answers,list) and answers and all(safe_label(s) and s.strip()==s for s in answers),'需要短文本精确金标。')
    require(isinstance(item['observations'],list),'需要公开观测列表。')
    records=defaultdict(dict)
    ids=set()
    for r in item['observations']:
        require(isinstance(r,dict) and set(r)=={'model','id','date','answer'} and valid_model(r['model']) and safe_label(r['id'])
                and safe_label(r['answer']),'公开答卷必须有型号、来源、日期和规范答案。')
        require(isinstance(r['date'],str) and len(r['date'])==10,'需要 UTC 答题日期。')
        when=date.fromisoformat(r['date'])
        require(when<=cutoff,'公开答卷日期晚于截至日。')
        key=(r['model'],r['id'])
        require(key not in ids,'同一型号的公开答卷编号重复。')
        ids.add(key)
        if (cutoff-when).days<a.window_days:
            records[r['model']][r['id']]=(r['answer'].strip() in answers,when)
    wanted=a.model if a.effort in ('auto','default') else a.model+'@'+a.effort
    names=[m for m in records if model_match(wanted,m)]
    if len(names)!=1:return None
    name=names[0]
    hits={m:sum(x for x,_ in g.values()) for m,g in records.items()}
    counts={m:len(g) for m,g in records.items()}
    peers=[m for m in records if m!=name and not model_match(wanted,m)
           and (not a.baseline or model_match(a.baseline,m))]
    if a.baseline and len(peers)!=1:return None
    n=counts[name]
    rate=hits[name]/n
    holdout=item['split']=='holdout'
    if not holdout and not peers:return None
    # Penalize spectacular gaps supported by few observations, without hard-coding a model list.
    def contrast(m):
        return abs(rate-hits[m]/counts[m])/(1+sqrt(1/n+1/counts[m]))
    peer=(peers[0] if a.baseline else None) if holdout else max(sorted(peers),key=contrast)
    other=hits[peer]/counts[peer] if peer else None
    gap=rate-other if peer else None
    direction='holdout' if holdout else 'target_higher' if gap>0 else 'peer_higher' if gap<0 else 'control'
    if direction=='control' and rate<.5:return None
    score=0 if holdout else contrast(peer)
    stamp=max(t for _,t in records[name].values())
    meta=dict(case='X'+payload[:16],stage='followup',task='Public exact',domain=item['domain'],
              panel='public-'+item['split'],answer_rule='exact',as_of=a.as_of,window_days=a.window_days,
              dataset=item['dataset'],dataset_version=item['version'],source_id=item['id'],url=item['url'],
              locator=item['id'],payload=payload,family_sha=sha(item['family']),target=' | '.join(answers),
              accepted=answers,public_model=name,ref_hits=hits[name],ref_n=n,ref_rate=round(rate,4),
              baseline_model=peer,baseline_rate=other,baseline_n=counts.get(peer),baseline_hits=hits.get(peer),
              evidence_ids=sorted(records[name]),peer_ids=sorted(records[peer]) if peer else [],
              rate_gap=round(gap,4) if peer else None,direction=direction,source_latest=str(stamp),recent_n=n,
              stratum='holdout' if holdout else 'exploratory',selection_score=round(score,6),
              control_policy='fixed' if a.baseline else 'unselected' if holdout else 'selected_by_outcome',
              reference_scope='公开精确答案，同题探索和留出分开，不推断型号身份')
    return meta,messages


def plan(a):
    require(a.model and valid_model(a.model) and a.endpoint and a.from_run and a.candidates and a.as_of,
            '需要原批次、公开候选文件、截至日、原型号及 HTTPS 接口。')
    require(1<=a.sample<=100 and a.cap and 1<=a.cap<=131072 and 1<=a.timeout<=1800 and 0<=a.interval<=600,
            '核对样本数、单题上限、超时和间隔。')
    require(not a.baseline or valid_model(a.baseline) and a.baseline!=a.model,'无效公开对照型号。')
    require(a.window_days is None or 1<=a.window_days<=3650,'日期窗口无效。')
    a.window_days=a.window_days or 30
    require(a.candidates.is_file() and a.candidates.stat().st_size<=16*1024**2,'候选 JSONL 文件过大或不存在。')
    if a.cmd=='live' and not a.resume:
        require(not (a.from_run/'followup.json').exists(),'原批次已分配后续预算，请从最新完成轮继续。')
    budget=parent(a)
    used=budget['used_before'].copy()
    seen=set(budget['seen'])
    tasks=set(budget['tasks'])
    api=api_for(a.endpoint)
    effort='default' if a.effort=='auto' else a.effort
    raw=a.candidates.read_bytes()
    cutoff=date.fromisoformat(a.as_of)
    families={}
    inputs=set()
    pool=[]
    for line in raw.splitlines():
        if not line.strip():continue
        try:
            entry=candidate(json.loads(line),a,cutoff)
        except (TypeError,AttributeError,KeyError,ValueError,RecursionError):
            raise ValueError('公开候选校验失败，请核对格式、日期、题面、答卷和来源。') from None
        if entry is None:continue
        meta,msgs=entry
        if meta['payload'] in seen or meta['family_sha'] in seen:continue
        require(meta['payload'] not in inputs,'同一题面需合并公开记录，不可重复或跨组使用。')
        inputs.add(meta['payload'])
        split=families.setdefault(meta['family_sha'],meta['stratum'])
        require(split==meta['stratum'],'同源题不能跨探索和留出组。')
        body=wire_body(api,a.model,msgs,a.cap,a.mode!='JSON',effort,a.no_usage,a.adaptive)
        wire=packed(body)
        meta.update(api=api,mode='SSE' if body['stream'] else 'JSON',cap=a.cap,effort=effort,
                    request_sha=sha(wire),bytes_in=len(wire),input_chars=sum(len(m['content']) for m in msgs),
                    nmsg=len(msgs),repeat=1,repeat_count=1,timeout_s=a.timeout,variant='',requested_model=a.model)
        pool.append((meta,body))
    require(pool,'缺少同型号近期独立候选。换来源或核对日期，未自动换型号。')
    jobs=[]
    directions=set()
    sources=set()
    while pool and len(jobs)<a.sample:
        def priority(pair):
            m=pair[0]
            replicate=budget['advice']['action']=='replicate' and m['domain'] in budget['misses']
            return (m['direction'] in directions,m['dataset'] in sources,not replicate,m['domain'] in tasks,
                    -m['selection_score'],m['payload'])
        meta,body=min(pool,key=priority)
        pool.remove((meta,body))
        if meta['payload'] in seen or meta['family_sha'] in seen:continue
        proposed=dict(requests=used['requests']+1,output=used['output']+meta['cap'],
                      input_bytes=used['input_bytes']+meta['bytes_in'])
        if any(proposed[k]>budget['limits'][k] for k in proposed):continue
        used=proposed
        seen.update((meta['payload'],meta['family_sha']))
        tasks.add(meta['domain'])
        directions.add(meta['direction'])
        sources.add(meta['dataset'])
        meta['id']=f"{len(jobs)+1:03d}-{meta['case']}"
        jobs.append((meta,body))
    require(jobs,'剩余预算无法容纳候选，未追加请求。')
    budget.update(used_after=used,as_of=a.as_of,window_days=a.window_days,candidates_sha=sha(raw),
                  selected=len(jobs),requested=a.sample,baseline=a.baseline)
    info=dict(endpoint=a.endpoint,model=a.model,stage='followup',timeout=a.timeout,interval=a.interval,
              attempts=len(jobs),items=[m for m,_ in jobs],followup=budget,
              input_bytes=sum(m['bytes_in'] for m,_ in jobs),output_cap=len(jobs)*a.cap)
    return jobs,info,checkpoint.freeze(info)
