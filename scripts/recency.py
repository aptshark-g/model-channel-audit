"""Compare disjoint windows of dated public episodes. Never infer time from a file."""
import argparse
import csv
import hashlib
import json
from datetime import date,datetime,timedelta,timezone
from pathlib import Path
from statistics import median

SOURCE='https://www.kaggle.com/datasets/kaggle/meta-kaggle'
SCHEMA='kaggle-episode-periods-v1'


def utc_day(value,assume_utc):
    text=value.strip()
    try:
        value=datetime.fromisoformat(text.removesuffix('Z')+('+00:00' if text.endswith('Z') else ''))
        if len(text)<16:raise ValueError()
    except ValueError:
        value=datetime.strptime(text,'%m/%d/%Y %H:%M:%S')
    if value.tzinfo is None:
        if not assume_utc:raise ValueError('源时间缺少时区。仅确认原值为 UTC 后可加 --assume-utc。')
        value=value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build(source,wanted,assume_utc=False):
    # Stream large Episodes.csv files without loading the full archive into memory.
    digest=hashlib.sha256()
    periods={}
    missing=0
    with source.open('rb') as data:
        def lines():
            for line in data:
                digest.update(line)
                yield line.decode('utf-8-sig')
        rows=csv.DictReader(lines())
        if not {'Id','CreateTime','EndTime'}<=set(rows.fieldnames or []):
            raise ValueError('需要 Episodes.csv 的 Id、CreateTime 和 EndTime。')
        for row in rows:
            eid=row['Id']
            if eid not in wanted:continue
            if not row['CreateTime'] or not row['EndTime']:
                missing+=1
                continue
            start,end=(utc_day(row[k],assume_utc) for k in ('CreateTime','EndTime'))
            if start>end:raise ValueError('对局结束早于创建。')
            pair=[start.date().isoformat(),end.date().isoformat()]
            if periods.setdefault(eid,pair)!=pair:raise ValueError('同一对局日期冲突。')
    if not periods:raise ValueError('没有可与内置题集匹配的完整对局日期。')
    return dict(schema=SCHEMA,source=SOURCE,source_sha=digest.hexdigest(),assume_utc=assume_utc,
                missing_rows=missing,periods=periods)


def game_updates(path,panels,known):
    """Index compatible new public games only. Never import prompts or executable data."""
    import four
    import zipfile
    import math
    from collections import defaultdict
    from checkpoint import hash_file
    seen=defaultdict(set)
    updates=defaultdict(dict)
    with zipfile.ZipFile(path) as z:
        for f in sorted(z.infolist(),key=lambda f:f.filename):
            if not f.filename.endswith('.json') or not f.filename[:-5].isdecimal():continue
            eid=f.filename[:-5]
            if eid in known:continue
            if f.file_size>32*1024*1024:raise ValueError('单局文件过大')
            ep=json.loads(z.read(f))
            if str(ep['info']['EpisodeId'])!=eid:raise ValueError('对局编号不一致')
            conf=ep['configuration']
            if ep.get('name')!='open_spiel_connect_four' or (conf['actTimeout'],conf['runTimeout'])!=(3600,108000):continue
            if type(conf.get('seed')) is not int:continue
            for n,steps in enumerate(ep['steps'][2:],2):
                i=n%2
                step=steps[i]
                action=step.get('action') or {}
                calls=action.get('call_details') or []
                if len(calls)!=1:continue
                c=calls[0]
                if c.get('transport_attempts')!=1 or c.get('finish_reason')!='stop':continue
                h=hashlib.sha256((c.get('prompt') or '').encode()).hexdigest()
                d=panels.get(h)
                model=c.get('model')
                if not d or d['panel']!='contrast-four' or model not in d['groups']:continue
                if (ep['module_version'],ep['version'])!=(d['module_version'],d['game_version']):continue
                if d['locator']!=f'steps[{n}][{i}].action.call_details[0]':continue
                obs=json.loads(ep['steps'][n-1][i]['observation']['observationString'])
                board='\n'.join(''.join(line) for line in reversed(obs['board']))
                if obs['current_player']!='xo'[i] or board!=four.position(d['opening']):continue
                reply=c.get('response') or ''
                match=four.FINAL.search(reply)
                move=action.get('submission')
                if not match or type(move)!=int or move!=int(match[1]) or move!=step['info'].get('actionApplied'):continue
                ct,sec,pt=c.get('generation_tokens'),c.get('duration_secs'),c.get('prompt_tokens')
                if not all(type(t) is int and t>=0 for t in (ct,pt)):continue
                if type(sec) not in (int,float) or not math.isfinite(sec) or sec<0:continue
                tags={('id',eid),('seed',conf['seed']),('answer',hashlib.sha256(reply.encode()).digest())}
                if tags&seen[h,model]:continue
                seen[h,model].update(tags)
                updates[h].setdefault(model,[]).append([int(eid),move,ct,sec,pt])
    return dict(updates=updates,games_sha=hash_file(path))


class Windows:
    def __init__(self,path,as_of,days):
        if not 1<=days<=365:raise ValueError('窗口长度应为 1–365 天。')
        if path.stat().st_size>8*1024*1024:raise ValueError('请先用 recency.py 提取相关对局。')
        data=path.read_bytes()
        item=json.loads(data)
        if item['schema']!=SCHEMA or item['source']!=SOURCE:raise ValueError('对局时间索引来源异常。')
        self.end=date.fromisoformat(as_of)
        self.start=self.end-timedelta(days=days-1)
        self.previous=self.start-timedelta(days=days)
        self.meta=dict(as_of=as_of,window_days=days,recent_since=str(self.start),
                       prior_since=str(self.previous),timeline_source=SOURCE,
                       timeline_sha=hashlib.sha256(data).hexdigest(),episodes_sha=item['source_sha'])
        self.extra=item.get('updates',{})
        self.meta['games_sha']=item.get('games_sha')
        self.windows={}
        for eid,(left,right) in item['periods'].items():
            start,end=map(date.fromisoformat,(left,right))
            if start>end:raise ValueError('对局日期顺序错误。')
            if self.start<=start<=end<=self.end:group='recent'
            elif self.previous<=start<=end<self.start:group='prior'
            elif start>self.end:group='future'
            elif end<self.previous:group='old'
            else:group='boundary'
            self.windows[eid]=group

    def records(self,h,model,rows):
        return rows+self.extra.get(h,{}).get(model,[])

    def observations(self,rows,answers):
        groups={k:[] for k in ('recent','prior','future','old','boundary','undated')}
        seen=set()
        for row in rows:
            eid=str(row[0])
            if eid in seen:continue
            seen.add(eid)
            groups[self.windows.get(eid,'undated')].append(row)
        result=self.meta.copy()
        for k,subset in groups.items():
            n=len(subset)
            result[k+'_n']=n
            if k not in ('recent','prior'):continue
            hits=sum(row[1] in answers for row in subset)
            result[k+'_hits']=hits
            result[k+'_rate']=round(hits/n,4) if n else None
            result[k+'_output_p50']=median(row[2] for row in subset) if n else None
            result[k+'_seconds_p50']=median(row[3] for row in subset) if n else None
            result[k+'_episodes']=','.join(str(row[0]) for row in subset)
        if result['recent_n']<3:
            result['recency']='近期同题不足三局，仅展示观测'
        elif result['prior_n']<3:
            result['recency']='近期有同题参考，前期不足三局'
        else:
            delta=100*(result['recent_hits']/result['recent_n']-result['prior_hits']/result['prior_n'])
            result['change_pp']=round(delta,2)
            result['recency']='两个窗口可对照，变化原因未核实'
        return result


def main():
    import panels
    from prepare import outside
    p=argparse.ArgumentParser(description='提取内置扩展题涉及的公开对局起止日期，不联网。')
    p.add_argument('--source',type=Path,required=True)
    p.add_argument('--games',type=Path,help='可选的新版 Kaggle 四子棋 ZIP')
    p.add_argument('--out',type=Path,required=True)
    p.add_argument('--assume-utc',action='store_true')
    a=p.parse_args()
    wanted={str(row[0]) for d in panels.load().values() for group in d['groups'].values() for row in group['valid']}
    newer=game_updates(a.games,panels.load(),wanted) if a.games else {}
    added={str(r[0]) for groups in newer.get('updates',{}).values() for rows in groups.values() for r in rows}
    data=build(a.source,wanted|added,a.assume_utc)
    data.update(newer)
    if a.games:print('新增兼容对局',len(added),'其中日期可核',len(added&data['periods'].keys()))
    with outside(a.out).open('x',encoding='utf-8') as f:
        json.dump(data,f,sort_keys=True,separators=(',',':'))
    print('已关联对局',len(data['periods']),'涉及对局',len(wanted),'来源 SHA256',data['source_sha'])


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError,csv.Error) as error:raise SystemExit(str(error))
