"""Response-only evidence. No request headers, no credentials, no network replay."""
import hashlib
import json
import os
import stat

from transport import Capture, classify, redact

FIELDS=('text_sha','finish','native_finish','done','terminal_count','invalid','frames','reason_frames',
        'usage_frames','pt','ct','rt','cached','cache_write','uncached_input','total','text_tokens',
        'output_tokens','usage_state','refused','detail_state','detail_type','detail_category',
        'detail_explanation','verdict')


def persist(path,data,secret,row):
    # Check the joined byte stream so a credential split across reads cannot escape.
    text=data.decode('utf-8','replace')
    if secret.encode() in data or redact(text)!=text or any(isinstance(v,str) and secret in v for v in row.values()):
        row['archive']='blocked_sensitive'
        return
    if os.name!='posix':
        row['archive']='unsupported_permissions'
        return
    try:
        with os.fdopen(os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except OSError:
        row['archive']='write_failed'
        return
    row.update(archive='saved',raw_file=path.name)


def replay(folder):
    """Read only generated basenames, confirm integrity before parsing, emit no payloads."""
    if not folder.is_dir() or folder.is_symlink() or (folder/'results.jsonl').is_symlink():
        raise ValueError('需要原始本地批次目录。')
    results=[]
    with (folder/'results.jsonl').open(encoding='utf8') as journal:
        for number,line in enumerate(journal,1):
            r=json.loads(line)
            record=dict(number=number,match=False)
            results.append(record)
            if r.get('archive')!='saved':
                record['state']='not_saved'
                continue
            name=r.get('raw_file')
            if name!=f'response-{number:04d}.bin':raise ValueError('原文索引不匹配。')
            path=folder/name
            s=path.lstat()
            if (not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or s.st_mode&0o077
                    or s.st_size>9*1024**2 or s.st_uid!=os.getuid()):
                raise ValueError('原文文件或权限异常。')
            with os.fdopen(os.open(path,os.O_RDONLY|os.O_NOFOLLOW),'rb') as f:
                if not os.path.samestat(s,os.fstat(f.fileno())):raise ValueError('原文文件发生变化。')
                raw=f.read()
            if len(raw)!=r['bytes'] or hashlib.sha256(raw).hexdigest()!=r['response_sha']:
                record['state']='damaged'
                continue
            parser=Capture(r['response_stream'],r['api'])
            parser.r.update(status=r['status'],mode=r['mode'])
            if r.get('failure'):parser.r['failure']=r['failure']
            if r['response_stream']!=(r['mode']=='SSE') and r['status']==200:parser.r['protocol_error']=True
            parser.consume(0,raw[:r['parsed_bytes']])
            current=parser.finish()
            current['verdict']=classify(current)
            diff=[k for k in FIELDS if current.get(k)!=r.get(k)]
            record.update(match=not diff,state='matched' if not diff else 'different',fields=diff,
                          verdict=current['verdict'],complete=r.get('raw_complete',False),
                          detail_state=current.get('detail_state'),bytes=len(raw))
    if not results:raise ValueError('没有回执。')
    return results
