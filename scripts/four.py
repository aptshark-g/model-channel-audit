"""Offline provenance checks for the frozen Four in a Row cohort. No model or network calls."""
import argparse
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
    return items


def verify_archive(items,path):
    wanted=defaultdict(list)
    for v in items:
        for name,model in [('observed',v['public_model']),('control',v['peer'])]:
            for eid,answer in v[name]:wanted[eid].append((v,model,answer))
    with path.open('rb') as f:
        h=hashlib.sha256()
        for block in iter(lambda:f.read(1024**2),b''):h.update(block)
    check(h.hexdigest()==ARCHIVE)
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
