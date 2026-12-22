"""Bounded passive SVG subset to PNG. Never open model markup in a browser."""
import base64
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

SIZE=384
SAMPLE=48
NS='http://www.w3.org/2000/svg'
ET.register_namespace('',NS)
APPLE=r'''
ObjC.import("AppKit")
var data=$.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile
var image=$.NSImage.alloc.initWithData(data)
var b=$.NSBitmapImageRep.imageRepWithData(image.TIFFRepresentation)
if(Number(b.pixelsWide)!=384 || Number(b.pixelsHigh)!=384)throw Error("size")
var png=b.representationUsingTypeProperties($.NSBitmapImageFileTypePNG,$({}))
var samples=[]
for(var y=4;y<384;y+=8){
    for(var x=4;x<384;x+=8){
        var c=b.colorAtXY(x,y)
        var a=c.alphaComponent
        samples.push([c.redComponent,c.greenComponent,c.blueComponent].map(v=>Math.round(255*(1-a+a*v))))
    }
}
JSON.stringify([ObjC.unwrap(png.base64EncodedStringWithOptions(0)),samples])
'''


def safe_image(text):
    if not isinstance(text,str) or len(text)>250000:return
    matches=re.findall(r'<svg\b.*?</svg\s*>',text,re.S)
    if len(matches)!=1 or len(matches[0])>200000:return
    raw=matches[0]
    if re.search(r'(?i)<!|<\?|\\|@|javascript:|data:|/\*',raw):return
    try:root=ET.fromstring(raw)
    except ET.ParseError:return
    if root.tag not in ('svg','{'+NS+'}svg'):return
    allowed=set('svg g rect circle ellipse path polygon polyline line defs linearGradient radialGradient stop title desc text tspan'.split())
    stack=[(root,0)]
    count=0
    gradients=set()
    targets=set()
    while stack:
        node,depth=stack.pop()
        count+=1
        name=node.tag.removeprefix('{'+NS+'}')
        if name not in allowed or depth>32 or count>1500 or (depth and name=='svg'):return
        stack.extend((child,depth+1) for child in node)
        for key,val in node.attrib.items():
            attr=key.lower()
            if not re.fullmatch('[a-z][a-z0-9-]*',attr) or attr.startswith('on') or attr in ('href','src','base','filter','mask','clip-path'):return
            if re.search(r'(?i)\\|@|://|javascript:|data:|/\*|[<>]',val):return
            if 'url' in val.lower():
                match=re.fullmatch(r'url\(#([a-zA-Z0-9_-]+)\)',val)
                if not match or attr not in ('fill','stroke'):return
                targets.add(match[1])
            if attr=='style' and re.search(r'(?i)width|height|[{}]|image|src|filter|font|behavior|expression|\(',val):return
        if name in ('linearGradient','radialGradient'):gradients.add(node.get('id'))
    if not targets<=gradients:return
    if 'viewBox' not in root.attrib:
        dims=[root.get(k,'384').removesuffix('px') for k in ('width','height')]
        if not all(re.fullmatch(r'[0-9]{1,5}(?:\.[0-9]+)?',v) for v in dims):return
        root.set('viewBox','0 0 '+' '.join(dims))
    values=root.get('viewBox').replace(',',' ').split()
    if len(values)!=4 or not all(re.fullmatch(r'-?[0-9]{1,6}(?:\.[0-9]+)?',v) for v in values):return
    if min(map(float,values[2:]))<=0:return
    root.set('width',str(SIZE))
    root.set('height',str(SIZE))
    if root.tag=='svg':root.set('xmlns',NS)
    return ET.tostring(root,encoding='utf-8')


def raster(svg):
    env={k:os.environ[k] for k in ('SYSTEMROOT','WINDIR','LANG','TMPDIR') if k in os.environ}
    if sys.platform=='darwin':
        cmd=['/usr/bin/sandbox-exec','-p','(version 1)(allow default)(deny network*)',
             '/usr/bin/osascript','-l','JavaScript','-e',APPLE]
    else:
        cmd=[sys.executable,'-I','-B',str(Path(__file__).resolve()),'--worker']
    p=subprocess.run(cmd,input=svg,capture_output=True,env=env,timeout=8)
    if p.returncode:raise ValueError('renderer unavailable')
    encoded,samples=json.loads(p.stdout)
    png=base64.b64decode(encoded,validate=True)
    if not png.startswith(b'\x89PNG\r\n\x1a\n') or len(png)>2**20 or len(samples)!=SAMPLE*SAMPLE:raise ValueError()
    return png,samples


def score(samples):
    # Readability and framing only. Do not infer what the objects depict.
    edge=[i for i in range(len(samples)) if i%SAMPLE in (0,SAMPLE-1) or i//SAMPLE in (0,SAMPLE-1)]
    bg=Counter(tuple(samples[i]) for i in edge).most_common(1)[0][0]
    distances=[max(abs(a-b) for a,b in zip(bg,p)) for p in samples]
    foreground=[i for i,d in enumerate(distances) if d>=32]
    coverage=len(foreground)/len(samples)
    border=sum(distances[i]>=32 for i in edge)/len(edge)
    xs=[i%SAMPLE for i in foreground]
    ys=[i//SAMPLE for i in foreground]
    span=(max(xs)-min(xs)+1)*(max(ys)-min(ys)+1)/len(samples) if foreground else 0
    points=sum([.01<=coverage<=.88,max(distances)>=96,span>=.15,bool(foreground) and border<.10])
    return dict(visual_score=points,coverage=round(coverage,4),edge_ratio=round(border,4),contrast=max(distances))


def render(out,rows):
    for index,r in enumerate(rows,1):
        if r.get('task') not in ('SVG','Pelican SVG'):continue
        for k in ('png','visual_score','coverage','contrast','edge_ratio'):r.pop(k,None)
        r['render']='未完整交付'
        if r.get('verdict')!='complete':continue
        svg=safe_image(r.get('visible_text'))
        if not svg:
            r['render']='超出安全子集，待复核'
            continue
        try:
            png,samples=raster(svg)
            name=f'visual-{index:04d}.png'
            (out/name).write_bytes(png)
            r.update(score(samples),png=name,render='PNG')
        except (OSError,ValueError,subprocess.SubprocessError):
            r['render']='渲染器不可用或超时，待复核'


if __name__=='__main__' and sys.argv[1:]==['--worker']:
    import io
    from PIL import Image
    import resvg_py
    source=safe_image(sys.stdin.buffer.read(250001).decode())
    if not source:sys.exit(1)
    png=bytes(resvg_py.svg_to_bytes(svg_string=source.decode(),width=SIZE,height=SIZE))
    im=Image.open(io.BytesIO(png)).convert('RGBA')
    bg=Image.new('RGB',(SIZE,SIZE),'white')
    bg.paste(im,mask=im.getchannel('A'))
    print(json.dumps([base64.b64encode(png).decode(),[bg.getpixel((x,y)) for y in range(4,SIZE,8) for x in range(4,SIZE,8)]]))
