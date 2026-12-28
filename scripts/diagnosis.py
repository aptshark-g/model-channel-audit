"""Evidence-based classification shared by the live runner and local replay."""
import math
import re
from datetime import datetime
from email.utils import parsedate_to_datetime


def retry_seconds(row):
    """Interpret HTTP-date relative to the original response, even during replay."""
    value = str(row.get('Retry-After') or row.get('retry_after') or '').strip()
    if re.fullmatch('[0-9]{1,10}', value):
        return int(value)
    try:
        when = parsedate_to_datetime(value)
        start = datetime.fromisoformat(str(row.get('at')).replace('Z', '+00:00'))
        if not (when.tzinfo and start.tzinfo):
            return None
        delay = (when - start).total_seconds() - float(row.get('headers') or 0)
        return max(0, math.ceil(delay))
    except (ValueError, TypeError, OverflowError):
        return None


def diagnose(row):
    """Do not turn response prose or headers into executable instructions."""
    status = row.get('status')
    state = row.get('verdict')
    code = str(row.get('error_code') or '').lower()
    evidence = ' '.join(str(row.get(k) or '') for k in ('error_code','error_type','error','diagnosis')).lower()
    delay = retry_seconds(row)
    message = str(row.get('error') or '') if state != 'complete' else ''
    group = re.search(r'(?:under group\s+|分组\s*)([\w.-]{1,64})(?=\s|下模型|$)',message,re.I)
    ids = re.findall(r'\brequest[ _-]?id\s*[:：]\s*([a-z0-9_-]{4,128})\b',message,re.I)
    ids = dict.fromkeys(x for x in ids if x != row.get('rid') and not x.lower().startswith('sk-'))

    def result(kind, reason, step, action='stop'):
        return dict(route_group=group[1] if group and not group[1].lower().startswith('sk-') else None,
                    body_request_ids=' | '.join(list(ids)[:4]) or None, category=kind, cause=reason, next_step=step, action=action,
                    retry_after_s=delay if action=='cooldown' else None)

    if state == 'cancelled':
        return result('cancelled','人工中止','保留已收证据，不计入模型错误。')
    if state=='refusal' or row.get('native_finish')=='refusal' and state=='abnormal_finish':
        reason='模型拒答，已返回详情' if row.get('detail_state')=='provided' else '模型拒答，无可核实的原因详情'
        return result('refusal',reason,'单列拒答与报告用量，核对原始结束字段。不得从残留正文猜测原因。','stop' if status!=200 else 'continue_item')
    if state == 'complete':
        if row.get('grade') == 'wrong':
            return result('answer_mismatch','已交付，答案不符','按原题和评分规则核对实答。','continue')
        if row.get('usage_state') in ('invalid','partial','inconsistent'):
            state=row['usage_state']
            cause={'invalid':'用量字段无效','partial':'用量缺少输入或输出分项','inconsistent':'用量数值矛盾'}[state]
            return result('usage_'+state,cause,'检查终帧和数值类型，保留原值，不能据此推算账单。','continue')
        if row.get('usage') is False:
            return result('usage_missing','已交付，缺少用量','核查终帧和用量选项，缺失不能计零。','continue')
        return result('delivered','已完整交付','另行核对答案及用量。','continue')
    if state in ('timeout','dns','tls','disconnect','body_limit'):
        if state=='timeout':
            if row.get('first') is not None:
                return result('timeout_stream','收到正文后超时','检查末帧、停顿和中间代理空闲时限。')
            if row.get('headers') is not None:
                return result('timeout_body','响应头已到，正文未完整交付','核对首字、心跳与代理读超时，不能按答错计。')
            return result('timeout_connect','响应头到达前超时','核对连接阶段、网络和网关等待时间。')
        if state=='dns':
            return result('dns','域名解析失败','检查请求主机与解析服务。')
        if state=='tls':
            return result('tls','TLS 握手或传输失败','核对证书、域名和代理，不关闭证书验证。')
        if state=='disconnect':
            return result('disconnect','连接非正常结束','核对代理与上游断流记录，本机信息无法确定责任方。')
        return result('body_limit','响应超过本地读取保护值','核对响应体大小和类型。')

    failed = (status is not None and status != 200) or state == 'inband_error'
    if failed:
        if status == 401 or code in ('invalid_api_key','authentication_error'):
            return result('authentication','认证失败','核查授权方式和凭证有效期，禁止打印密钥。')
        if status == 402 or re.search(r'insufficient[_ ](?:quota|balance|credits?)|billing_hard_limit|余额不足|欠费',evidence):
            return result('balance','服务方报告额度或余额不足','核对可用额度与计费账户，不自行充值。')
        if status==429 or code in ('rate_limit_exceeded','rate_limit_error','too_many_requests'):
            hint = f'按原响应至少等待 {delay} 秒。' if delay is not None else '没有可核实的恢复时间。'
            limits = [
                ('concurrency',r'concurren|并发','并发','降低并发并核查其他客户端。'),
                ('ip',r'\bip\b.{0,20}(?:limit|requests)|同一\s*ip|ip\s*限流','IP','核查共享出口的总请求量。'),
                ('upstream',r'upstream.{0,24}(?:throttl|rate.limit|429)|上游.{0,20}限流','上游','请供应方核查上游配额。'),
                ('tpm',r'\btpm\b|tokens? per min|每分钟令牌','TPM','按分钟核查输入输出总量。'),
                ('rpm',r'\brpm\b|requests? per min|每分钟请求','RPM','降低请求频率。')]
            for name,pattern,label,step in limits:
                if re.search(pattern,evidence):
                    return result('rate_'+name,'限流信息提及'+label,hint+step,'cooldown')
            return result('rate_limit','请求被限流，范围未知',hint+'核查频率、并发、共享出口与上游配额。','cooldown')
        if re.search(r'ip[_ -](?:not[_ -]allowed|forbidden|restricted)|ip.{0,24}(?:白名单|不允许|限制不匹配|无权访问|not allowed)',evidence):
            return result('ip_denied','来源 IP 被拒绝','核对实际出口与令牌 IP 白名单，不切换出口绕过限制。')
        if re.search(r'无权访问该分组|令牌分组不允许|no permission to access this group|group[_ -](?:mismatch|access_denied)|分组.{0,14}不匹配',evidence):
            return result('group_denied','服务方报告分组权限或匹配问题','核对令牌所属分组、模型授权和渠道覆盖的分组。')
        if re.search(r'token has no access to (?:any )?model|令牌无权访问|model_not_allowed|token_model_forbidden',evidence):
            return result('model_denied','令牌无权访问模型','核对令牌的模型白名单和分组权限。')
        if status == 403:
            return result('permission','访问被拒绝','核对令牌、模型、分组权限和 IP 白名单，原因未确定。')
        if re.search(r'circuit[_ -]?breaker.{0,20}open|熔断器已打开|渠道已熔断',evidence):
            return result('circuit_open','服务方明确报告熔断','等待供应方确认恢复，不绕过熔断。')
        if re.search(r'model[_ -](?:disabled|not_enabled)|model .{0,50}(?:disabled|not enabled)|模型.{0,15}(?:未启用|已禁用)',evidence):
            return result('model_disabled','服务方报告模型未启用','核对型号和后台启用状态。')
        if re.search(r'failed to get available channel|获取分组.{0,200}可用渠道失败|数据库一致性已被破坏',evidence):
            return result('route_lookup_failed','网关选取渠道时出错','请供应方按请求 ID 查分发日志、渠道配置和索引一致性。')
        if re.search(r'no available (?:upstream |model )?channels?\b(?! keys?)|no channels? available|无可用渠道|没有(?:其他)?可用渠道|可用渠道不存在',evidence):
            return result('route_unavailable','网关明确报告无可用渠道',
                          '核对准确模型 ID，请供应方按请求 ID 查后台启用状态、令牌与渠道分组、模型映射及渠道健康。')
        if code in ('model_not_found','unknown_model','invalid_model') or re.search(r'model[ _-](?:not[ _-]found|does not exist)|模型不存在',evidence):
            return result('model_unavailable','所选型号不可用，原因待查','核对模型 ID、后台启用、令牌与渠道分组及可用渠道，不能仅凭错误码认定无路由。')
        if status==413 or re.search(r'context_length_exceeded|maximum context length|上下文超限',evidence):
            return result('context_limit','输入或上下文超过限制','核对请求体和上下文窗口，缩短后应作为单独的对照组。')
        if status in (400,404,405,415,422):
            return result('bad_request','接口路径、参数或格式被拒绝','核对端点、模型、参数支持范围和协议。不要原样重发。')
        if status in (500,502,503,504):
            why={500:'服务内部错误，故障层级未知',502:'网关报告上游响应异常',503:'服务暂不可用，未确认具体原因',504:'网关等待上游超时'}[status]
            if delay is not None:
                return result('upstream_'+str(status),why,f'原响应要求至少等待 {delay} 秒，再核查服务健康。','cooldown')
            return result('upstream_'+str(status),why,'暂停本批，按请求 ID 核对网关和上游日志。')
        return result('inband_error' if state=='inband_error' else 'request_failed',
                      '接口返回错误','保留状态和错误码，核查协议与访问配置。')
    if (state in ('length_partial','length_empty') or row.get('finish')=='length') and row.get('terminal_count',0)<=1:
        return result('length_limit','达到输出上限，未完整交付','核对上限和推理分项，只有获准才能提高预算复验。','continue_item')
    if row.get('terminal_count',0)>1:
        return result('duplicate_terminal','收到重复结束标记','检查代理是否重复追加结束事件。','inspect')
    if state=='missing_terminal':
        return result('stream_incomplete','缺少原生流结束事件','核对 Messages 的 message_stop 或 Responses 的完成事件。','inspect')
    if state in ('missing_done','protocol'):
        return result('stream_incomplete' if state=='missing_done' else 'protocol',
                      '缺少流结束标记' if state=='missing_done' else '响应协议异常',
                      '对照同输入 JSON 和 SSE，核查终帧、代理缓冲和响应类型。','inspect')
    if state=='empty':
        return result('empty','成功状态但无可见正文','核查结束原因、推理用量及文本字段映射。','inspect')
    return result('unclassified','交付异常，现有证据不足','停止并复核原始错误和传输记录。')


def protocol_fallback_evidence(row):
    """Require a definitive protocol rejection before another generation request."""
    status=row.get('status')
    if (row.get('visible') or row.get('visible_text') or row.get('reason_frames')
            or row.get('ct') or row.get('refused') or row.get('failure')):
        return False
    code=str(row.get('error_code') or '').lower()
    error=str(row.get('error') or '').lower()
    if re.search(r'model.not.found|no.available.channel|route_unavailable|无可用渠道|模型不可用|未知模型|quota|rate.limit',code+' '+error):
        return False
    if status in (405,415):return True
    if status==404:
        return bool(re.search(r'invalid url|cannot post|route not found|page not found|endpoint not found|no route|404 not found|^\s*not found\s*$|["\x27]error["\x27]\s*:\s*["\x27]not found',error))
    if status in (400,422,501):
        return bool(re.search(r'unsupported_protocol|protocol_not_supported|unsupported protocol|protocol.*not supported|协议不支持|不支持.*协议|invalid url|endpoint not implemented',code+' '+error))
    return False


def decide(row, upcoming=None, previous_failure=False):
    """One pre-approved, paired protocol control at most. Never queue a new request."""
    decision=diagnose(row)
    if decision['action']=='inspect':
        same=upcoming and row.get('pair') and row.get('payload') and all(
            row.get(k)==upcoming.get(k) for k in ('pair','payload','stage','repeat','effort','cap'))
        paired=same and row.get('stage') in ('protocol','speed') and {row.get('mode'),upcoming.get('mode')}=={'SSE','JSON'}
        decision['action']='paired_control' if paired and not previous_failure else 'stop'
    return decision
