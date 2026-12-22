"""Offline provenance checks for the frozen Four in a Row cohort. No model or network calls."""
import argparse
from functools import lru_cache
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import zipfile

PATH=Path(__file__).resolve().parents[1]/'assets'/'kaggle-four.json'
DIGEST='4241ac7e48d12b26ed281046e2fa17e1310dbc7b35c3cbfab5b5903f0f480af2'
ARCHIVE='a031756a2f6dc1c151cae2fc291382bbc9349dc08801a87f59b2e5e9b0a3679f'
TASK='Four in a Row'
URL='https://www.kaggle.com/datasets/kaggle/four-in-a-row-gameplay/versions/19'
FINAL=re.compile(r'(?:^|\n)\s*Final Answer:\s*([0-6])\s*\Z')


def check(ok):
    if not ok:raise ValueError('四子棋公开证据与冻结版本不符')


def position(sequence):
    grid=[['.']*7 for _ in range(6)]
    for turn,ch in enumerate(sequence):
        col=int(ch)-1
        check(0<=col<7 and grid[0][col]=='.')
        row=max(i for i in range(6) if grid[i][col]=='.')
        grid[row][col]='xo'[turn%2]
        for dx,dy in ((1,0),(0,1),(1,1),(1,-1)):
            for first in range(-3,1):
                check(not all(0<=row+dy*j<6 and 0<=col+dx*j<7 and
                              grid[row+dy*j][col+dx*j]==grid[row][col] for j in range(first,first+4)))
    return '\n'.join(''.join(line) for line in grid)


def tier(item):
    gold=int(item['target'])
    own=item['observed']
    other=item['control']
    hit=sum(x==gold for _,x in own)/len(own)
    weak=sum(x==gold for _,x in other)/len(other)
    if hit<.2:return 'challenge'
    if hit<.8:return 'variable'
    return 'contrast' if weak<=.4 else 'stable'


def load():
    raw=PATH.read_bytes()
    check(hashlib.sha256(raw).hexdigest()==DIGEST)
    items=json.loads(raw)
    positions=set()
    for v in items:
        board=position(v['opening'])
        mirror='\n'.join(s[::-1] for s in board.splitlines())
        key=min(board,mirror)
        check(key not in positions)
        positions.add(key)
        check(hashlib.sha256(v['prompt'].encode()).hexdigest()==v['reference_sha'])
        check('\n'+board+'\n' in v['prompt'] and 'Player '+v['role']+')' in v['prompt'])
        check(v['role']=='xo'[len(v['opening'])%2] and v['task']==TASK and v['peer']!=v['public_model'])
        scores=v['solver_scores']
        check(len(scores)==7 and all((s==-1000)==(board[i]!='.') for i,s in enumerate(scores)))
        value=[(s>0)-(s<0) if s!=-1000 else -2 for s in scores]
        check(max(value)>=0 and value.count(max(value))==1 and str(value.index(max(value)))==v['target'])
        both=v['observed']+v['control']
        check(len(v['observed'])>=3 and len(v['control'])>=3 and len({e for e,_ in both})==len(both))
        check(all(0<=x<7 and board[x]=='.' for _,x in both))
        check([int(v['source_id']),int(v['public_answer'])] in v['observed'])
        check(v['tier']==tier(v) and (v['public_answer']==v['target'])==(v['tier']!='challenge'))
    check(Counter(v['tier'] for v in items if v['panel']=='main')==dict(stable=16,contrast=14,variable=6,challenge=4))
    check(len(items)==60 and sorted(Counter(v['public_model'] for v in items).values())==[20]*3)
    check(set(matrix())=={v['reference_sha'] for v in items})
    return items



MATRIX=PATH.with_name('kaggle-observations.json')
MATRIX_SHA='a3a2a57796ab9a1d574f4291496792f77a552f4deaa7112bd624fad42698ddaf'


@lru_cache(maxsize=1)
def matrix():
    data=MATRIX.read_bytes()
    check(hashlib.sha256(data).hexdigest()==MATRIX_SHA)
    return json.loads(data)


def collect(items,path):
    """Rebuild the entire per-prompt cohort from the pinned public archive."""
    wanted={v['prompt']:v for v in items}
    output={v['reference_sha']:{} for v in items}
    seen=defaultdict(set)
    boards={v['id']:position(v['opening']) for v in items}
    with zipfile.ZipFile(path) as z:
        for eid in sorted(int(f[:-5]) for f in z.namelist() if re.fullmatch(r'\d+\.json',f)):
            ep=json.loads(z.read(str(eid)+'.json'))
            if ep['module_version']!='1.32.7' or ep['version']!='0.1.0':continue
            conf=ep['configuration']
            for n,steps in enumerate(ep['steps'][2:],2):
                i=n%2
                step=steps[i]
                a=step.get('action') or {}
                calls=a.get('call_details') or []
                if not calls:continue
                c=calls[0]
                v=wanted.get(c.get('prompt'))
                if not v or not c.get('model'):continue
                key,model=v['reference_sha'],c['model']
                data=output[key].setdefault(model,dict(valid=[],excluded={}))
                match=FINAL.search(c.get('response') or '')
                move=a.get('submission')
                ids=seen[key,model]
                tags=[('game',eid),('seed',conf['seed']),('answer',hashlib.sha256((c.get('response') or '').encode()).digest())]
                reason=None
                if len(calls)!=1 or c.get('transport_attempts')!=1:reason='transport'
                elif c.get('finish_reason')!='stop':reason='finish'
                elif not match:reason='format'
                elif int(match[1])!=move or move!=step['info'].get('actionApplied'):reason='move'
                elif (conf['actTimeout'],conf['runTimeout'])!=(3600,108000):reason='settings'
                else:
                    obs=json.loads(ep['steps'][n-1][i]['observation']['observationString'])
                    if (n!=len(v['opening'])+2 or obs['current_player']!=v['role'] or
                            '\n'.join(''.join(r) for r in reversed(obs['board']))!=boards[v['id']]):reason='board'
                    else:reason=next((k for k,value in tags if (k,value) in ids),None)
                if reason:
                    data['excluded'].setdefault(reason,[]).append(eid)
                    continue
                ids.update(tags)
                data['valid'].append([eid,move,c.get('generation_tokens'),c.get('duration_secs'),c.get('prompt_tokens')])
    return json.dumps(output,sort_keys=True,separators=(',',':')).encode()


def verify_archive(items,path):
    wanted=defaultdict(list)
    for v in items:
        for name,model in [('observed',v['public_model']),('control',v['peer'])]:
            for eid,answer in v[name]:wanted[eid].append((v,model,answer))
    with path.open('rb') as f:
        h=hashlib.sha256()
        for block in iter(lambda:f.read(1024**2),b''):h.update(block)
    check(h.hexdigest()==ARCHIVE)
    check(collect(items,path)==MATRIX.read_bytes())
    print('PASS full public model matrix',sum(len(r['valid']) for d in matrix().values() for r in d.values()))
    distinct=defaultdict(set)
    with zipfile.ZipFile(path) as z:
        for eid,entries in wanted.items():
            ep=json.loads(z.read(str(eid)+'.json'))
            for v,model,answer in entries:
                n=len(v['opening'])+2
                i=n%2
                check(ep['version']==v['game_version'] and ep['module_version']==v['module_version'])
                step=ep['steps'][n][i]
                a=step['action']
                check(len(a['call_details'])==1 and a['submission']==step['info']['actionApplied']==answer)
                c=a['call_details'][0]
                check(c['model']==model and c['prompt']==v['prompt'] and c['finish_reason']=='stop' and c['transport_attempts']==1)
                check(FINAL.search(c['response']).group(1)==str(answer))
                board=json.loads(ep['steps'][n-1][i]['observation']['observationString'])['board']
                check('\n'.join(''.join(r) for r in reversed(board))==position(v['opening']))
                for label,val in [('seed',ep['configuration']['seed']),('response',hashlib.sha256(c['response'].encode()).digest())]:
                    seen=distinct[v['id'],model,label]
                    check(val not in seen)
                    seen.add(val)
                if eid==int(v['source_id']):
                    for name,field in [('public_s','duration_secs'),('public_ct','generation_tokens'),('public_pt','prompt_tokens'),
                                       ('public_rt','reasoning_tokens'),('public_first','first_token_secs'),('public_total','total_tokens')]:
                        check(v[name]==c.get(field))
    print('PASS',len(wanted),'games',sum(map(len,wanted.values())),'observations')


if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--archive',type=Path)
    p.add_argument('--openings',action='store_true')
    p.add_argument('--scores',type=Path)
    args=p.parse_args()
    rows=load()
    if args.openings:
        for row in rows:print(row['opening'])
    else:
        if args.archive:verify_archive(rows,args.archive)
        if args.scores:
            for row,line in zip(rows,args.scores.read_text().splitlines(),strict=True):
                moves,*values=line.split()
                check(row['opening']==moves and list(map(int,values))==row['solver_scores'])
            print('PASS',len(rows),'solver results')
        print('PASS',len(rows),'distinct positions including mirror deduplication')
