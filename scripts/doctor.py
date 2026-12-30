"""Local preflight. No catalogue request, credential store access or model call."""
import json
from collections import Counter
import os
import socket
import ssl
import stat
import sys
import threading
from urllib.parse import urlsplit

import checkpoint
import connect
import local_input
import prepare
import panels
from transport import ROUTES

PERMISSION_STEP='请 Agent 通过宿主申请本次桌面窗口权限，再运行 doctor --test-dialog。无桌面则请求受保护的单次绑定。拒绝或取消后停止。'


def register(sub):
    p=sub.add_parser('doctor',help='检查本机接入路径，不调用模型')
    p.add_argument('--intent',choices=('start','models','live'),default='start')
    p.add_argument('--endpoint')
    p.add_argument('--model')
    p.add_argument('--api',choices=tuple(ROUTES))
    p.add_argument('--credential',choices=connect.SOURCES,default='auto')
    p.add_argument('--network',action='store_true',help='仅对已授权的目标检查 DNS、TCP、TLS')
    p.add_argument('--test-dialog',action='store_true',help='macOS 实际打开 1 秒自闭隐藏框')
    p.set_defaults(stage='suite',stages=None,context_stdin=False)


def desktop(test=False):
    try:
        if test and sys.platform=='darwin':
            if connect.native_dialog('selftest','本机窗口自检，1 秒后关闭，无需输入。')!='timeout-ok':
                raise connect.Cancelled()
            return 'tested'
        return 'compiled' if connect.native_dialog('probe','')=='compiled' else 'unavailable'
    except connect.AccessUnavailable as exc:
        return 'compile_error_-2741' if str(exc)=='-2741' else 'unavailable'


def choose_window():
    if desktop() in ('tested','compiled'):return True
    local=local_input.capabilities()
    if local['browser_launcher'] and local['loopback']=='available':return 'browser'
    raise connect.AccessUnavailable(PERMISSION_STEP)


def handshake(endpoint):
    target=urlsplit(endpoint)
    result=['timeout']
    def check():
        try:
            with socket.create_connection((target.hostname,target.port or 443),timeout=4) as sock:
                with ssl.create_default_context().wrap_socket(sock,server_hostname=target.hostname):
                    result[0]='tls_ok'
        except socket.gaierror:result[0]='dns_failed'
        except PermissionError:result[0]='permission_denied'
        except ssl.SSLError:result[0]='tls_failed'
        except TimeoutError:result[0]='timeout'
        except (OSError,ValueError):result[0]='connect_failed'
    worker=threading.Thread(target=check,daemon=True)
    worker.start()
    worker.join(7)
    return result[0]


def run(a,task_context,credential):
    data=dict(intent=a.intent,attempted=0,catalog_requests=0,automatic_retry=False,
              python=sys.version.split()[0],root=str(checkpoint.ROOT),network='not_tested',
              tty=sys.stdin.isatty(),context_present='MODEL_AUDIT_CONTEXT' in os.environ,
              keychain_supported=sys.platform=='darwin' and os.path.isfile('/usr/bin/security'))
    def finish(code,action,step,**extra):
        data.update(exit_code=code,action=action,next_step=step,**extra)
        print(json.dumps(data,ensure_ascii=False))
        return code
    try:
        data['panel_counts']=dict(Counter(v['panel'] for v in panels.load().values()))
        data['paired_counts']=dict(Counter(v['panel'] for v in panels.paired_data().values()))
        data.update(public_cases=len(prepare.bundled().items),executor=checkpoint.versions()['executor'][:16])
    except (OSError,ValueError,KeyError,RuntimeError):
        return finish(8,'reload_skill','安装不完整或题库校验失败，请重新加载并核对实际安装路径。')
    try:
        data['stdin_fifo']=stat.S_ISFIFO(os.fstat(sys.stdin.fileno()).st_mode)
    except (OSError,AttributeError,ValueError):data['stdin_fifo']=False
    try:
        bound=task_context(a)
        binding=os.environ.get('MODEL_AUDIT_ENDPOINT')
        target=a.endpoint or binding
        catalogue_only=a.intent=='models'
        endpoint=connect.normalize(target,a.api,catalogue_only=catalogue_only) if target else None
        if binding and connect.normalize(binding,a.api,catalogue_only=catalogue_only)==endpoint:
            a.model=a.model or os.environ.get('MODEL_AUDIT_MODEL')
        if a.model:
            models=connect.model_ids(a.model)
            if a.intent!='models':
                data['default_profiles']=[panels.capability_plan(model,5,210)[3] for model in models]
        source='context' if bound else a.credential
        if 'MODEL_AUDIT_API_KEY' in os.environ:
            if not endpoint or source not in ('auto','env'):raise ValueError()
            bound=credential('env',endpoint,catalogue_only=catalogue_only)
            source='env'
        if bound and bound in (a.model or ''):raise ValueError()
    except (ValueError,connect.CredentialError):
        return finish(5,'check_binding','请核对本次唯一目标、型号、协议和绑定来源，不要切换站点或重试凭证。')
    data.update(endpoint_known=bool(endpoint),model_known=bool(a.model),credential_bound=bool(bound))
    if a.intent=='start' and bound:
        data['headless_option']='plan_then_live_if_approved' if a.model else 'models_if_approved'
    if a.network:
        if not endpoint:return finish(5,'check_target','仅可检查已授权的 HTTPS 地址。')
        data['network']=handshake(endpoint)
        if data['network'] in ('permission_denied','dns_failed'):
            return finish(7,'request_host_permission','请 Agent 检查网络沙箱并向宿主申请仅访问该目标，获准后复查。',permission='target_network')
        if data['network']!='tls_ok':
            return finish(6,'check_target','核对网络和 TLS 证书。禁止跳过证书校验。')
    if a.intent!='start' and not endpoint:
        return finish(5,'check_target','补齐本次授权的 HTTPS 地址，或使用 start 本机引导。')
    if (source=='env' and not bound) or (source=='stdin' and not data['stdin_fifo']):
        return finish(5,'needs_secure_binding','请宿主为执行进程提供目标绑定或专用匿名管道。')
    if source=='keychain' and not (data['keychain_supported'] and endpoint):
        return finish(5,'needs_secure_binding','不可用的钥匙串入口或缺少准确目标。')
    if source=='prompt' and not data['tty']:
        return finish(5,'change_route','请 Agent 移除强制终端输入，重新运行自动检查。')
    if bound and a.intent=='start' and a.credential in ('auto','env') and not a.test_dialog:
        return finish(0,'ready', '有授权预算时用 plan 和 live，沿用当前绑定，不需要隐藏输入框。',
                      credential_route=source,ui='none',access_args=[])
    needs_ui=a.intent=='start' or source in ('auto','dialog','browser','prompt')
    ui='none'
    if a.test_dialog and sys.platform!='darwin':
        data['dialog_test']='mac_only'
    if needs_ui or a.test_dialog:
        data['native']=desktop(a.test_dialog)
        data.update(local_input.capabilities())
        if needs_ui:
            if data['tty'] and source not in ('dialog','browser'):ui='prompt'
            elif source!='browser' and data['native'] in ('tested','compiled'):ui='dialog'
            elif data['browser_launcher'] and data['loopback']=='available':ui='browser'
            elif data['loopback']=='denied' or sys.platform=='darwin' or data['browser_launcher']:
                return finish(7,'request_host_permission',PERMISSION_STEP,permission='local_input',
                              headless_bound=bool(bound))
            else:
                return finish(5,'needs_secure_binding','无可用桌面。请宿主提供本次受保护的凭证绑定，按已批准预算使用 plan 和 live。')
    if source in ('auto','dialog','browser','prompt'):source=ui
    flags=[] if source in ('context','env') or (a.intent=='start' and a.credential=='auto') else ['--credential',source]
    data.update(credential_route=source,ui=ui,access_args=flags)
    if a.intent=='live' and not a.model:
        return finish(5,'resolve_model','按授权先查目录或确认准确型号。')
    if source in ('stdin','keychain'):
        return finish(0,'verify_source','只确认入口类型，未读取内容。执行时需明确授权并实际提供该来源。')
    return finish(0,'ready','已选入口，执行须遵守授权范围和预算。' if ui in ('none','prompt') or data.get('native')=='tested' and ui=='dialog'
                  else '已选候选入口。编译和端口检查不能证明窗口可见，执行时仍需验证。')
