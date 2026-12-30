"""Package only reviewed implementation files, plus the pinned public subset, never local runs."""
import argparse
import hashlib
import re
import zipfile
from prepare import bundled
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
FILES=['SKILL.md','agents/openai.yaml','assets/report.html','assets/feedback.md','assets/kaggle-public.json','assets/kaggle-four.json','assets/kaggle-observations.json','assets/kaggle-panels.json','assets/kaggle-paired.json',
       'references/sources.md','references/validation.md','references/stages.md','references/metrics.md','references/discovery.md',
       *['scripts/'+s+'.py'for s in ('audit','quota','rpm_ceiling','capacity','adaptive','recency','evidence','panels','panel_inventory','doctor','local_input','four','visual','checkpoint','selection','prepare','compare','report','transport','recording','connect','diagnosis','verify','release')]]
def bundle(target):
    out=Path(target).expanduser().resolve()
    if out==ROOT or ROOT in out.parents or out.suffix.lower()!='.zip':raise ValueError('选择安装目录外的新 ZIP')
    tokens=re.compile(rb'(?i)sk-[a-z0-9_-]{18,}|bearer\s+[a-zA-Z0-9._=-]{18,}|AKIA[0-9A-Z]{16}|/(?:Users|home)/[a-z0-9._-]+/|-----BEGIN [A-Z ]*PRIVATE KEY|https?://\d+\.\d+\.\d+\.\d+')
    import panels
    panels.load()
    panels.paired_data()
    bundled()
    files={}
    for name in FILES:
        p=ROOT/name
        if p.resolve()!=p or not p.is_file() or p.stat().st_size>(2100000 if name in ('assets/kaggle-panels.json','assets/kaggle-paired.json') else 1200000 if name=='assets/kaggle-observations.json' else 512000 if name.startswith('assets/kaggle-') else 200000):raise ValueError(name)
        data=p.read_bytes()
        if tokens.search(data):raise ValueError('疑似私有信息 '+name)
        files[name]=data
    with zipfile.ZipFile(out,'x') as z:
        for name,data in files.items():
            entry=zipfile.ZipInfo('model-channel-audit/'+name)
            entry.external_attr=0o100644<<16
            z.writestr(entry,data,compress_type=zipfile.ZIP_DEFLATED)
    print(len(files),'files',hashlib.sha256(out.read_bytes()).hexdigest(),out)
if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--out',required=True)
    bundle(p.parse_args().out)

