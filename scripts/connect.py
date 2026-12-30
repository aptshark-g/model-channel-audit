"""Local input and a single bounded, same-origin model catalogue request."""
import http.client
import json
import re
import ssl
import socket
import local_input
import subprocess
import sys
import time
from urllib.parse import urlsplit

from diagnosis import diagnose
from transport import Connection,redact,api_for,ROUTES,auth_headers

SOURCES=('auto','env','prompt','stdin','dialog','keychain','browser')
MAX_LIST=2*1024*1024
MODEL=re.compile(r'[a-zA-Z0-9._:/@-]{1,150}')


class CredentialError(Exception):
    pass


class Cancelled(Exception):
    pass


def normalize(address,api=None,*,catalogue_only=False):
    invalid='请输入 HTTPS 站点、以 /v1 结尾的 API 根路径或完整模型接口地址。勿输入令牌或控制台网址。'
    if not address or not re.fullmatch(r'[!-~]{1,1024}',address) or any(ch in address for ch in '\\?#%') or redact(address)!=address:
        raise ValueError(invalid)
    try:
        url=urlsplit(address)
        port=url.port
        host=url.hostname
    except ValueError:
        raise ValueError(invalid) from None
    if (url.scheme!='https' or not host or url.username is not None or port==0 or url.netloc.endswith(':')
            or not re.fullmatch(r'[a-z0-9.:-]+',host) or '..' in host):
        raise ValueError(invalid)
    authority='['+host+']' if ':' in host else host
    if url.netloc.lower()!=authority+(':'+str(port) if port else ''):raise ValueError(invalid)
    if port and port!=443:authority+=':'+str(port)
    path=url.path.removesuffix('/')
    if path and (not re.fullmatch(r'(?:/[A-Za-z0-9._~-]+)+',path) or set(path.split('/'))&{'.','..'}):
        raise ValueError(invalid)
    if catalogue_only and path.endswith('/v1/models') and api!='gemini':
        path=path.removesuffix('/models')
    if not path:path='/v1beta' if api=='gemini' else '/v1'
    if path.endswith('/v1beta') and api not in (None,'gemini'):
        raise ValueError('v1beta 使用 Gemini 原生协议。')
    if path.endswith(('/v1','/v1beta')):
        path+=ROUTES[api or ('gemini' if path.endswith('/v1beta') else 'chat')]
    if not path.endswith(tuple(ROUTES.values())):raise ValueError(invalid)
    if api and not path.endswith(ROUTES[api]):raise ValueError('指定协议与完整地址不匹配')
    if path.endswith(ROUTES['gemini']) and not path.endswith(('/v1/models','/v1beta/models')):
        raise ValueError('Gemini 地址须以 /v1 或 /v1beta 为 API 版本。')
    return 'https://'+authority+path


def unique_fields(pairs):
    if len(dict(pairs))!=len(pairs):raise ValueError()
    return dict(pairs)


def parse_connection(raw,api=None,expected=None,*,catalogue_only=False):
    """Only the three New API export fields. Never echo malformed input."""
    try:
        if not isinstance(raw,str) or len(raw)>8192:raise ValueError()
        obj=json.loads(raw,object_pairs_hook=unique_fields)
        if not isinstance(obj,dict) or set(obj)!={'_type','url','key'} or obj['_type']!='newapi_channel_conn':
            raise ValueError()
        secret=obj['key']
        if not isinstance(secret,str) or not re.fullmatch(r'[!-~]{1,4096}',secret) or '*' in secret:raise ValueError()
        if not isinstance(obj['url'],str):raise ValueError()
        target=normalize(obj['url'],api or (api_for(expected) if expected else None),catalogue_only=catalogue_only)
        if secret in target or (expected and target!=expected):raise ValueError()
    except (ValueError,TypeError,RecursionError):
        raise CredentialError('连接信息格式无效、密钥已掩码或目标地址不匹配，未发送请求。') from None
    return target,secret


def parse_context(raw):
    """Parse a runner-selected, single-task object, never an entire transcript."""
    try:
        if not raw or len(raw)>16384:raise ValueError()
        obj=json.loads(raw,object_pairs_hook=unique_fields)
        if not isinstance(obj,dict) or not obj:raise ValueError()
        if '_type' in obj:obj={'connection':obj}
        allowed={'url','endpoint','model','api','stages','key','connection'}
        if set(obj)-allowed or {'url','endpoint'}<=set(obj):raise ValueError()
        if 'connection' in obj and 'key' in obj:raise ValueError()
        if 'url' in obj:obj['endpoint']=obj.pop('url')
        if isinstance(obj.get('model'),list):obj['model']=','.join(obj['model'])
        if isinstance(obj.get('stages'),list):obj['stages']=','.join(obj['stages'])
        if isinstance(obj.get('connection'),dict):obj['connection']=json.dumps(obj['connection'])
        if any(not isinstance(v,str) or not v for v in obj.values()):raise ValueError()
        if 'api' in obj and obj['api'] not in ROUTES:raise ValueError()
        if 'model' in obj:model_ids(obj['model'])
        if 'key' in obj:
            if 'endpoint' not in obj or '*' in obj['key'] or not re.fullmatch(r'[!-~]{1,4096}',obj['key']):
                raise ValueError()
        return obj
    except (ValueError,TypeError,RecursionError):
        raise CredentialError('运行上下文无效。只接收单一目标的结构化字段，密钥必须绑定地址。') from None


def models_url(endpoint):
    target=normalize(endpoint)
    if api_for(target)=='gemini':return target
    return target.removesuffix(ROUTES[api_for(target)])+'/models'


def model_ids(value):
    models=[v.strip() for v in value.split(',')] if isinstance(value,str) else []
    if not 1<=len(models)<=12 or len(set(models))!=len(models) or not all(valid_model(v) for v in models):
        raise ValueError('需要 1–12 个互不重复的完整型号 ID，用英文逗号隔开。')
    return models


def valid_model(value):
    return isinstance(value,str) and MODEL.fullmatch(value) and redact(value)==value and not value.lower().startswith('sk-')


def discover(endpoint,token):
    """GET only. No redirects, cookies, local proxy configuration or raw catalogue persistence."""
    url=urlsplit(models_url(endpoint))
    conn=Connection(url.hostname,url.port,timeout=15,context=ssl.create_default_context())
    conn.metrics={}
    conn.deadline=time.monotonic()+15
    def stop(reason,step,status=None,action='stop',wait=None):
        return dict(reason=reason,next_step=step,status=status,action=action,retry_after_s=wait)
    try:
        conn.connect()
        sock=conn.sock
        conn.request('GET',url.path,headers={**auth_headers(endpoint,token),'Accept':'application/json',
                                            'Accept-Encoding':'identity','Connection':'close'})
        response=conn.getresponse()
        status=response.status
        if 300<=status<400:return stop('redirect','模型目录发生重定向，未转发凭证。请核对服务地址。',status)
        if status in (404,405,501):
            return stop('catalog_unsupported','该路径不提供模型目录。请核对路径，或给出已确认的完整型号进行单独预览。',status)
        data=bytearray()
        while not response.isclosed():
            left=conn.deadline-time.monotonic()
            if left<=0:raise TimeoutError()
            sock.settimeout(left)
            piece=response.read1(65536)
            if not piece:break
            data.extend(piece)
            if len(data)>MAX_LIST:return stop('catalog_oversized','模型目录超过安全读取上限。',status)
        if response.length:return stop('catalog_incomplete','模型目录传输中断。',status)
        try:obj=json.loads(data)
        except (ValueError,RecursionError):obj=None
        err=obj.get('error') if isinstance(obj,dict) else None
        if status!=200 or err:
            fields=err if isinstance(err,dict) else {}
            d=diagnose(dict(status=status,verdict='inband_error',error_code=fields.get('code') or fields.get('type'),
                            error=fields.get('message'),retry_after=response.getheader('Retry-After')))
            return stop(d['category'],d['next_step'],status,d['action'],d['retry_after_s'])
        native=api_for(endpoint)=='gemini' and isinstance(obj,dict) and 'models' in obj
        entries=obj.get('models' if native else 'data') if isinstance(obj,dict) else None
        if not isinstance(entries,list):return stop('catalog_invalid','返回内容不是兼容的模型清单。',status)
        names=set()
        for item in entries:
            name=item.get('name' if native else 'id') if isinstance(item,dict) else None
            if native and isinstance(name,str):name=name.removeprefix('models/')
            if valid_model(name) and not name.startswith('-') and token not in name:names.add(name)
        if not names:return stop('catalog_empty','未列出可安全使用的型号，请核对令牌权限和分组。',status)
        return dict(status=status,models=sorted(names))
    except (OSError,http.client.HTTPException) as exc:
        failure=('tls' if isinstance(exc,ssl.SSLError) else 'dns' if isinstance(exc,socket.gaierror)
                 else 'timeout' if isinstance(exc,TimeoutError) else 'disconnect')
        d=diagnose(dict(verdict=failure))
        return stop(d['category'],d['next_step'])
    finally:conn.close()


# Static AppleScript only. Non-secret labels and choices are separate arguments.
DIALOG='''on run argv
    set auditMode to item 1 of argv
    if auditMode is "probe" then return "compiled"
    set labelText to item 2 of argv
    set titleText to "Model Channel Audit"
    if auditMode is "select" then
        set selectedItems to choose from list (items 3 thru -1 of argv) with title titleText with prompt labelText with multiple selections allowed
        if selectedItems is false then return ""
        set AppleScript's text item delimiters to ","
        return selectedItems as text
    end if
    if auditMode is "confirm" then
        display dialog labelText with title titleText buttons {"Cancel", "Run"} default button "Cancel" cancel button "Cancel"
        return "yes"
    end if
    if auditMode is "selftest" then
        set testReply to display dialog labelText with title titleText default answer "" with hidden answer giving up after 1
        if gave up of testReply then return "timeout-ok"
        return "closed"
    end if
    if auditMode is "secret" then
        return text returned of (display dialog labelText with title titleText default answer "" with hidden answer)
    end if
    return text returned of (display dialog labelText with title titleText default answer "")
end run'''


class AccessUnavailable(CredentialError):
    pass


def browser_dialog(kind,label,choices=()):
    try:return local_input.ask_local(kind,label,choices)
    except local_input.LocalCancelled:raise Cancelled() from None
    except local_input.LocalUnavailable:
        raise AccessUnavailable('本机入口不可用。Agent 请检查桌面与回环权限，运行 doctor。') from None


def dialog(kind,label,choices=()):
    try:return native_dialog(kind,label,choices)
    except AccessUnavailable:
        if kind in ('probe','selftest'):raise
        return browser_dialog(kind,label,choices)


def native_dialog(kind,label,choices=()):
    try:
        if sys.platform=='darwin':
            p=subprocess.run(['/usr/bin/osascript','-e',DIALOG,'--',kind,label,*choices],
                             stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=8 if kind in ("probe","selftest") else 180,env=local_input.desktop_env())
            if p.returncode and any(code in p.stderr for code in (b'-128',b'-1743')):raise Cancelled()
            if p.returncode:
                code='-2741' if b'-2741' in p.stderr else 'unavailable'
                raise AccessUnavailable(code)
            value=p.stdout.decode().rstrip('\r\n')
        else:
            import tkinter as tk
            from tkinter import messagebox,simpledialog
            root=tk.Tk()
            root.withdraw()
            try:
                if kind=='probe':return 'compiled'
                if kind=='confirm':
                    value='yes' if messagebox.askyesno('Model Channel Audit',label,parent=root,default='no') else ''
                else:
                    if choices:label+='\n'+'\n'.join(choices[:12])+'\n输入完整型号 ID，多项用英文逗号隔开'
                    value=simpledialog.askstring('Model Channel Audit',label,parent=root,
                                                 show='*' if kind=='secret' else '',initialvalue='')
            finally:root.destroy()
    except (Cancelled,CredentialError):raise
    except subprocess.TimeoutExpired:
        if kind in ('probe','selftest'):raise AccessUnavailable('timeout') from None
        raise Cancelled() from None
    except Exception:
        raise AccessUnavailable('unavailable') from None
    if not value:raise Cancelled()
    return value


def keychain(endpoint):
    if sys.platform!='darwin':raise CredentialError('钥匙串入口仅支持 macOS。')
    try:
        p=subprocess.run(['/usr/bin/security','find-generic-password','-s','model-channel-audit',
                          '-a',endpoint,'-w'],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,timeout=45,env=local_input.desktop_env())
        if p.returncode:raise CredentialError('未取得该完整接口对应的钥匙串条目。')
        return p.stdout.decode('ascii').rstrip('\r\n')
    except (OSError,UnicodeError,subprocess.TimeoutExpired):
        raise CredentialError('无法安全读取指定的钥匙串条目。') from None


def ask(kind,label,choices=(),window=False):
    if window=='browser':return browser_dialog(kind,label,choices)
    if window or not sys.stdin.isatty():
        return dialog(kind,label,choices)
    if choices:
        for i,name in enumerate(choices,1):print(i,name)
        label+='\n选择序号或输入完整 ID'
    try:value=input(label+' ').strip()
    except EOFError:raise Cancelled() from None
    if not value:raise Cancelled()
    if choices and value not in choices and value.isdecimal() and len(value)<=6 and 1<=int(value)<=len(choices):
        return choices[int(value)-1]
    return value
