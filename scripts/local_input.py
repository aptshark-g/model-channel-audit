"""One question per loopback listener. The credential travels only in the POST body."""
import html
from http.server import BaseHTTPRequestHandler,HTTPServer
import os
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs

HOST='127.0.0.1'


class LocalUnavailable(Exception):
    pass


class LocalCancelled(Exception):
    pass


def desktop_env():
    keep=('PATH','HOME','USER','LANG','TMPDIR','SYSTEMROOT','WINDIR','DISPLAY','WAYLAND_DISPLAY',
          'XDG_RUNTIME_DIR','XDG_CURRENT_DESKTOP','DBUS_SESSION_BUS_ADDRESS','XAUTHORITY','USERPROFILE')
    return {k:os.environ[k] for k in keep if k in os.environ}


def launcher():
    if sys.platform=='darwin':return '/usr/bin/open' if os.path.isfile('/usr/bin/open') else None
    if os.name=='nt':return 'startfile'
    if (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')) and os.path.isfile('/usr/bin/xdg-open'):
        return '/usr/bin/xdg-open'


def capabilities():
    try:
        with socket.socket() as sock:
            sock.bind((HOST,0))
            sock.listen(1)
        state='available'
    except PermissionError:state='denied'
    except OSError:state='unavailable'
    return dict(loopback=state,browser_launcher=bool(launcher()))


def launch(url):
    app=launcher()
    if not app:raise LocalUnavailable()
    if app=='startfile':
        os.startfile(url)
        return
    result=subprocess.run([app,url],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL,timeout=12,env=desktop_env())
    if result.returncode:raise LocalUnavailable()


def form(kind,label,choices,nonce):
    if kind=='confirm':
        control='<button name="value" value="yes">确认</button>'
    else:
        if choices:
            control='<select name="value" multiple size="10" required>'+''.join(
                '<option>'+html.escape(v)+'</option>' for v in choices)+'</select>'
        else:
            typ='password' if kind=='secret' else 'text'
            control=f'<input type="{typ}" name="value" spellcheck="false" autocomplete="new-password" maxlength="8192" required>'
        control+='<button>继续</button>'
    cancel='<button name="cancel" value="1" formnovalidate>取消</button>'
    buttons=cancel+control if kind=='confirm' else control+cancel
    return ('<!doctype html><html lang="zh"><meta charset="utf-8"><title>Model Channel Audit</title>'
            '<style>body{margin:8vh auto;max-width:640px;font:16px/1.6 system-ui;padding:20px}'
            'p{white-space:pre-wrap;overflow-wrap:anywhere}input,select{display:block;width:95%;padding:10px}'
            'button{font:inherit;margin:18px 16px 0 0;padding:6px 18px}</style>'
            '<h2>模型渠道审查 · 本机输入</h2><p>'+html.escape(label)+'</p>'
            '<small>此窗口仅供本次操作，3 分钟失效。请勿让浏览器保存凭证。</small>'
            '<form method="post" autocomplete="off"><input type="hidden" name="nonce" value="'+nonce+'">'
            +buttons+'</form></html>')


class Listener(HTTPServer):
    allow_reuse_address=False

    def server_bind(self):
        # Do not use HTTPServer.server_bind's reverse DNS lookup.
        self.socket.bind(self.server_address)
        self.server_address=self.socket.getsockname()

    def get_request(self):
        conn,peer=super().get_request()
        conn.settimeout(3)
        return conn,peer

    def handle_error(self,*args):
        pass


class InputHandler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,status,text=''):
        data=text.encode()
        self.send_response(status)
        self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Content-Length',str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def valid_target(self):
        return (self.client_address[0]==HOST and self.headers.get_all('Host')==[self.server.host]
                and self.path==self.server.path and time.monotonic()<self.server.deadline)

    def do_GET(self):
        if not self.valid_target():return self.reply(404)
        self.reply(200,self.server.page)

    def do_POST(self):
        s=self.server
        if (not self.valid_target() or self.headers.get_all('Origin')!=['http://'+s.host]
                or self.headers.get_content_type()!='application/x-www-form-urlencoded'
                or 'Transfer-Encoding' in self.headers or len(self.headers.get_all('Content-Length',[]))!=1):
            return self.reply(403)
        try:
            size=int(self.headers['Content-Length'])
            if not 0<size<=32768:return self.reply(413)
            body=self.rfile.read(size)
            if len(body)!=size or time.monotonic()>=s.deadline:return self.reply(400)
            fields=parse_qs(body.decode('ascii'),strict_parsing=True,errors='strict',max_num_fields=16)
        except (ValueError,UnicodeError):
            return self.reply(400)
        if fields.pop('nonce',[])!=[s.nonce]:return self.reply(403)
        if fields.get('cancel')==['1']:
            s.answer=''
        else:
            values=fields.get('value',[])
            if set(fields)!={'value'} or not values:return self.reply(400)
            if s.choices:
                if len(values)>12 or not set(values)<=set(s.choices):return self.reply(400)
            elif len(values)!=1:return self.reply(400)
            if s.kind=='confirm' and values!=['yes']:return self.reply(400)
            s.answer=','.join(values)
        self.reply(200,'<p>本次输入已结束，可以关闭此页。</p>')


def ask_local(kind,label,choices=(),*,ttl=180):
    try:
        with Listener((HOST,0),InputHandler) as server:
            server.kind=kind
            server.choices=choices
            server.host=HOST+':'+str(server.server_address[1])
            server.path='/'+secrets.token_urlsafe(32)
            server.nonce=secrets.token_urlsafe(32)
            server.page=form(kind,label,choices,server.nonce)
            server.answer=None
            server.deadline=time.monotonic()+min(180,ttl)
            launch('http://'+server.host+server.path)
            while server.answer is None:
                remaining=server.deadline-time.monotonic()
                if remaining<=0:raise LocalCancelled()
                server.timeout=min(remaining,1)
                server.handle_request()
            if not server.answer:raise LocalCancelled()
            return server.answer
    except (OSError,subprocess.SubprocessError):
        raise LocalUnavailable() from None
