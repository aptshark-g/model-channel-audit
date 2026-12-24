"""Ordered, crash-safe checkpoints. Unknown in-flight work is never replayed."""
import hashlib
import json
import os
from pathlib import Path
from contextlib import contextmanager
from transport import sha

ROOT=Path(__file__).resolve().parents[1]


def hash_file(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for part in iter(lambda:f.read(1024*1024),b''):h.update(part)
    return h.hexdigest()


def versions(bank=None,evidence=None):
    from release import FILES
    code={name:hash_file(ROOT/name) for name in FILES if name.startswith('scripts/') or name.endswith(('.html','.md'))}
    files=([bank/'catalog.json',bank/'messages.zip',bank/'long-rubrics.json'] if bank else [ROOT/'assets/kaggle-public.json',ROOT/'assets/kaggle-four.json',ROOT/'assets/kaggle-observations.json',ROOT/'assets/kaggle-panels.json',ROOT/'assets/kaggle-paired.json'])
    return dict(executor=sha(json.dumps(code,sort_keys=True)),bank={p.name:hash_file(p) for p in files if p.exists()},
                observations=hash_file(evidence) if evidence else None)


def freeze(info,bank=None,evidence=None):
    info['versions']=versions(bank,evidence)
    return digest(info)


def digest(info):
    return sha(json.dumps(info,sort_keys=True,ensure_ascii=False))[:20]


def sync_dir(path):
    if os.name!='posix':return
    fd=os.open(path,os.O_RDONLY)
    try:os.fsync(fd)
    finally:os.close(fd)


def save(path,data):
    # A crash may leave a partial staging file. Never follow a staged symlink.
    tmp=path.with_suffix('.tmp-'+os.urandom(8).hex())
    with tmp.open('x',encoding='utf-8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,path)
    sync_dir(path.parent)


@contextmanager
def locked(out):
    if os.name!='posix':
        import msvcrt
    else:
        import fcntl
    with (out/'.batch.lock').open('a+b') as lock:
        try:
            if os.name=='posix':fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            else:
                lock.seek(0)
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:
            raise ValueError('同一批次已有执行器运行，禁止并发续跑。') from None
        yield


def restore(out,info,skip=False):
    plan=out/'plan.json'
    journal=out/'results.jsonl'
    marker=out/'checkpoint.json'
    if not plan.is_file() or not marker.is_file() or json.loads(plan.read_text())!=info:
        raise ValueError('计划、题库或执行器版本不一致，未续跑。')
    state=json.loads(marker.read_text())
    rows=[]
    if journal.exists():
        for line in journal.read_bytes().splitlines(keepends=True):
            if not line.endswith(b'\n'):raise ValueError('末笔回执不完整，停止核查，不重发。')
            row=json.loads(line)
            if len(rows)>=len(info['items']):raise ValueError('回执数超过计划。')
            item=info['items'][len(rows)]
            if any(row.get(k)!=item[k] for k in ('id','request_sha')) or row.get('batch')!=digest(info):
                raise ValueError('请求顺序或哈希不匹配，拒绝续跑。')
            rows.append(row)
    n=state['completed']
    pending=state['pending']
    if state['batch']!=digest(info) or n<0 or len(rows) not in ([n,n+1] if pending else [n]):
        raise ValueError('检查点与回执数不匹配。')
    if pending:
        item=info['items'][n]
        if pending!=[item['id'],item['request_sha']]:raise ValueError('在途请求与计划不匹配。')
        if n==len(rows):
            if not skip:raise ValueError('上次请求结果未知，禁止自动重发。核对后用 --skip-uncertain 标记未知并跳过。')
            row=item|dict(batch=state['batch'],verdict='unknown',action='stop',model=item.get('requested_model',info['model']),
                          endpoint=info['endpoint'],category='unclassified',cause='未取得回执')
            append(out,row,len(rows)+1)
            rows.append(row)
    mark(out,state['batch'],len(rows))
    return rows


def mark(out,batch,completed,meta=None):
    pending=[meta['id'],meta['request_sha']] if meta else None
    save(out/'checkpoint.json',dict(batch=batch,completed=completed,pending=pending))


def append(out,row,count):
    with (out/'results.jsonl').open('ab') as f:
        f.write((json.dumps(row,ensure_ascii=False)+'\n').encode())
        f.flush()
        os.fsync(f.fileno())
    mark(out,row['batch'],count)
