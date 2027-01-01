#!/usr/bin/env python3
"""
AV 在线播放服务器
支持多数据源：MissAV、Jable
"""

from flask import Flask, request, Response, jsonify, send_from_directory
from curl_cffi import requests as cffi_requests
from urllib.parse import urlparse
import ipaddress
import socket
import threading
import re
import os

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# 播放页与 API 同源（127.0.0.1:5000），无需 CORS；
# 若开启全局 CORS，任何网页都能借本机代理探测内网，属安全漏洞
app = Flask(__name__, static_folder=SCRIPT_DIR, template_folder=SCRIPT_DIR)

PROXY = None

# ==================== 代理目标白名单 ====================
# 静态白名单：已知数据源与视频 CDN
ALLOWED_HOST_SUFFIXES = (
    'surrit.com', 'missav.ai', 'missav.ws', 'missav.com', 'jable.tv',
)
_SOURCE_DOMAINS = {
    'missav': {'missav.ai', 'missav.ws', 'missav.com'},
    'jable': {'jable.tv'},
}
_HOSTNAME_RE = re.compile(
    r'^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$'
)
_AVID_RE = re.compile(r'^[A-Za-z0-9_-]{2,40}$')

# 动态白名单：提取器解析页面时发现的视频 CDN 域名（如 jable 的第三方 CDN）。
# 只有服务端提取流程注册过的域名才可被代理，浏览器无法自行扩充。
_dynamic_hosts = set()
_dynamic_hosts_lock = threading.Lock()


def _is_public_hostname(host: str) -> bool:
    """校验纯合法公网域名：禁止 URL 特殊字符、IP 直连、本机/内网域名及解析到私有/回环 IP。"""
    if not host or not isinstance(host, str):
        return False
    host = host.lower().rstrip('.')
    if not _HOSTNAME_RE.match(host):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host == 'localhost' or host.endswith('.local') or host.endswith('.internal'):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            addr = info[4][0]
            ip_obj = ipaddress.ip_address(addr.split('%', 1)[0])
            if not ip_obj.is_global:
                return False
    except OSError:
        # 代理环境下本机 DNS 可能无法直连解析被墙域名，仅拒绝明确解析为非公网 IP 的域名
        pass
    return True


def _register_proxy_host(url: str):
    """将提取器发现的合法公网流媒体 URL 域名加入动态白名单"""
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https'):
        return
    host = (parsed.hostname or '').lower().rstrip('.')
    if _is_public_hostname(host):
        with _dynamic_hosts_lock:
            _dynamic_hosts.add(host)


def _host_allowed(host: str) -> bool:
    """代理目标校验：拒绝非法字符/IP直连/内网，只允许白名单域名"""
    if not _is_public_hostname(host):
        return False
    host = host.lower().rstrip('.')
    if any(host == s or host.endswith('.' + s) for s in ALLOWED_HOST_SUFFIXES):
        return True
    with _dynamic_hosts_lock:
        return host in _dynamic_hosts

HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
}

def _parse_m3u8_streams(m3u8_text: str) -> list:
    """
    解析主清单里的变体流。逐行取 #EXT-X-STREAM-INF 再分别提取属性——
    HLS 规范不保证 BANDWIDTH/RESOLUTION 的先后顺序，整行正则会漏匹配。
    """
    streams = []
    lines = m3u8_text.split('\n')
    for i, line in enumerate(lines):
        if not line.startswith('#EXT-X-STREAM-INF:'):
            continue
        bw_match = re.search(r'BANDWIDTH=(\d+)', line)
        res_match = re.search(r'RESOLUTION=(\d+x\d+)', line)
        # 下一非空行即该变体的 URI
        uri = ''
        for next_line in lines[i + 1:]:
            stripped = next_line.strip()
            if stripped and not stripped.startswith('#'):
                uri = stripped
                break
        if uri:
            streams.append({
                'bandwidth': int(bw_match.group(1)) if bw_match else 0,
                'resolution': res_match.group(1) if res_match else 'unknown',
                'url': uri,
            })
    return streams


def extract_from_missav(avid: str, domain: str = 'missav.ai'):
    """从 MissAV 提取 m3u8"""
    headers = {**HEADERS, 'Referer': f'https://{domain}/'}
    
    urls = [
        f'https://{domain}/cn/{avid}-chinese-subtitle'.lower(),
        f'https://{domain}/cn/{avid}-uncensored-leak'.lower(),
        f'https://{domain}/cn/{avid}'.lower(),
    ]
    
    html = None
    page_url = None
    for url in urls:
        try:
            resp = cffi_requests.get(url, headers=headers, timeout=15, impersonate="chrome120")
            if resp.status_code == 200:
                html = resp.text
                page_url = url
                break
        except:
            continue
    
    if not html:
        return None, "无法获取页面"
    
    uuid = None
    if match := re.search(r"m3u8\|([a-f0-9\|]+)\|com\|surrit\|https\|video", html):
        uuid = "-".join(match.group(1).split("|")[::-1])
    elif match := re.search(r"surrit\.com/([a-f0-9-]+)", html):
        uuid = match.group(1)
    
    if not uuid:
        return None, "未找到视频源"
    
    playlist_url = f"https://surrit.com/{uuid}/playlist.m3u8"
    
    try:
        surrit_headers = {
            **HEADERS,
            'Origin': 'https://missav.ai',
            'Referer': 'https://missav.ai/',
        }
        pl_resp = cffi_requests.get(playlist_url, headers=surrit_headers, timeout=10, impersonate="chrome120")
        if pl_resp.status_code != 200:
            return None, "无法获取播放列表"
        
        streams = _parse_m3u8_streams(pl_resp.text)
        
        if not streams:
            return None, "未找到视频流"
        
        streams.sort(key=lambda x: x['bandwidth'], reverse=True)
        
        from urllib.parse import urlparse
        for s in streams:
            if not s['url'].startswith('http'):
                s['url'] = f"https://surrit.com/{uuid}/{s['url']}"
            s['proxy_url'] = f"/proxy/surrit.com{urlparse(s['url']).path}"
        
        return {
            'avid': avid,
            'uuid': uuid,
            'streams': streams,
            'playlist_url': playlist_url,
            'page_url': page_url,
            'source': 'MissAV'
        }, None
        
    except Exception as e:
        return None, str(e)


def extract_from_jable(avid: str, domain: str = 'jable.tv'):
    """从 Jable 提取 m3u8"""
    headers = {**HEADERS, 'Referer': f'https://{domain}/'}
    
    url = f'https://{domain}/videos/{avid}/'.lower()
    
    try:
        resp = cffi_requests.get(url, headers=headers, timeout=15, impersonate="chrome120")
        if resp.status_code != 200:
            return None, f"页面返回 {resp.status_code}"
        
        html = resp.text
    except Exception as e:
        return None, f"请求失败: {str(e)}"
    
    pattern = r"var hlsUrl = '(https?://[^']+)'"
    match = re.search(pattern, html)
    
    if not match:
        return None, "未找到 m3u8 链接"
    
    m3u8_url = match.group(1)
    
    try:
        from urllib.parse import urlparse
        import base64
        parsed = urlparse(m3u8_url)
        if parsed.scheme not in ('http', 'https') or not _is_public_hostname(parsed.hostname or ''):
            return None, "非法视频流地址"

        m3u8_resp = cffi_requests.get(
            m3u8_url, headers=headers, timeout=10,
            impersonate="chrome120", allow_redirects=False
        )
        if m3u8_resp.status_code != 200:
            return None, "无法获取 m3u8 内容"
        
        streams = _parse_m3u8_streams(m3u8_resp.text)
        
        # jable 的流可能落在任意第三方 CDN，域名由服务端提取流程注册进白名单
        _register_proxy_host(m3u8_url)

        if streams:
            streams.sort(key=lambda x: x['bandwidth'], reverse=True)

            base_url = m3u8_url.rsplit('/', 1)[0]
            for s in streams:
                if not s['url'].startswith('http'):
                    s['url'] = f"{base_url}/{s['url']}"
                _register_proxy_host(s['url'])
                encoded_url = base64.b64encode(s['url'].encode('utf-8')).decode('utf-8')
                s['proxy_url'] = f"/proxy2?url={encoded_url}"
        else:
            encoded_url = base64.b64encode(m3u8_url.encode('utf-8')).decode('utf-8')
            streams = [{
                'bandwidth': 0,
                'resolution': 'unknown',
                'url': m3u8_url,
                'proxy_url': f"/proxy2?url={encoded_url}"
            }]
        
        return {
            'avid': avid,
            'streams': streams,
            'm3u8_url': m3u8_url,
            'page_url': url,
            'source': 'Jable'
        }, None
        
    except Exception as e:
        return None, str(e)


@app.route('/')
def index():
    return send_from_directory(SCRIPT_DIR, 'index.html')


@app.route('/api/extract/<avid>')
def extract_m3u8(avid):
    """提取 m3u8 链接"""
    avid = (avid or '').strip().upper()
    if not _AVID_RE.match(avid):
        return jsonify({'error': '非法的番号格式'}), 400
    source = (request.args.get('source', 'missav') or 'missav').strip().lower()
    if source not in _SOURCE_DOMAINS:
        return jsonify({'error': '不支持的数据源'}), 400

    default_domain = 'jable.tv' if source == 'jable' else 'missav.ai'
    domain = (request.args.get('domain', default_domain) or default_domain).strip().lower()
    if domain not in _SOURCE_DOMAINS[source]:
        return jsonify({'error': '不支持的数据源域名'}), 400

    if source == 'jable':
        result, error = extract_from_jable(avid, domain)
    else:
        result, error = extract_from_missav(avid, domain)
    
    if error:
        return jsonify({'error': error}), 404
    
    return jsonify(result)


@app.route('/api/sources')
def get_sources():
    """获取可用的数据源列表"""
    return jsonify({
        'sources': [
            {'id': 'missav', 'name': 'MissAV', 'domains': ['missav.ai', 'missav.ws', 'missav.com']},
            {'id': 'jable', 'name': 'Jable', 'domains': ['jable.tv']}
        ]
    })


@app.route('/proxy/<domain>/<path:path>')
def proxy_request(domain, path):
    """代理请求"""
    from urllib.parse import urlparse, unquote
    import base64
    from flask import make_response
    
    if not _host_allowed(domain):
        return Response('Domain not allowed', status=403)

    query_string = request.query_string.decode()
    target_url = f"https://{domain}/{path}"
    if query_string:
        target_url += f"?{query_string}"
    parsed_target = urlparse(target_url)
    if parsed_target.scheme != 'https' or (parsed_target.hostname or '').lower() != domain.lower().rstrip('.'):
        return Response('Domain not allowed', status=403)

    referer = request.headers.get('Referer', '')
    origin = None
    if 'jable' in domain:
        referer = f'https://{domain}/'
    elif 'missav' in domain or 'surrit' in domain:
        referer = 'https://missav.ai/'
        origin = 'https://missav.ai'
    
    headers = {**HEADERS, 'Referer': referer}
    if origin:
        headers['Origin'] = origin
    
    try:
        resp = cffi_requests.get(
            target_url,
            headers=headers,
            proxies={'http': PROXY, 'https': PROXY} if PROXY else None,
            timeout=30,
            impersonate="chrome120",
            allow_redirects=False
        )
        
        content = resp.content
        content_type = resp.headers.get('Content-Type', '').lower()
        
        if 'mpegurl' in content_type or 'm3u8' in content_type or path.endswith('.m3u8'):
            content_text = content.decode('utf-8')
            base_url = target_url.rsplit('/', 1)[0]
            
            lines = content_text.split('\n')
            new_lines = []
            for line in lines:
                stripped = line.strip()
                if stripped and not stripped.startswith('#'):
                    if not stripped.startswith('http://') and not stripped.startswith('https://'):
                        if stripped.startswith('/'):
                            # host 绝对路径段：直接拼域名，不能再叠加 base_path
                            new_lines.append(f"/proxy/{domain}{stripped}")
                        else:
                            new_lines.append(f"/proxy/{domain}{urlparse(base_url).path}/{stripped}")
                    else:
                        parsed = urlparse(stripped)
                        encoded_url = base64.b64encode(stripped.encode('utf-8')).decode('utf-8')
                        new_lines.append(f"/proxy2?url={encoded_url}")
                else:
                    new_lines.append(line)
            
            content = '\n'.join(new_lines).encode('utf-8')
        
        response = make_response(content)
        response.status_code = resp.status_code
        
        # 只透传播放必需的响应头，避免上游 Set-Cookie / Access-Control-* 泄漏到本机
        allowed_headers = ['content-type', 'cache-control', 'expires', 'accept-ranges', 'content-range']
        for n, v in resp.headers.items():
            if n.lower() in allowed_headers:
                response.headers[n] = v
        
        return response
        
    except Exception:
        return Response('Proxy error', status=500)


@app.route('/proxy2', methods=['GET', 'POST'])
def proxy_request2():
    """代理请求（完整URL方式）"""
    from urllib.parse import urlparse, unquote, urljoin
    import base64
    import re
    from flask import make_response
    
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        url = data.get('url', '')
    else:
        query_string = request.query_string.decode()
        url = None
        for param in query_string.split('&'):
            if param.startswith('url='):
                url = param[4:]
                break
        
        if url:
            try:
                url = base64.b64decode(url).decode('utf-8')
            except:
                url = unquote(url)
    
    if not url:
        return Response('Missing url parameter', status=400)
    
    if not url.startswith('http://') and not url.startswith('https://'):
        url = f'https://{url}'

    parsed = urlparse(url)

    if not _host_allowed(parsed.hostname):
        return Response('Domain not allowed', status=403)

    referer = request.headers.get('Referer', '')
    origin = None
    if 'jable' in parsed.netloc:
        referer = f'https://{parsed.netloc}/'
    elif 'missav' in parsed.netloc or 'surrit' in parsed.netloc or 'mushroom' in parsed.netloc:
        referer = 'https://missav.ai/'
        origin = 'https://missav.ai'
    
    headers = {**HEADERS, 'Referer': referer}
    if origin:
        headers['Origin'] = origin
    
    try:
        resp = cffi_requests.get(
            url,
            headers=headers,
            proxies={'http': PROXY, 'https': PROXY} if PROXY else None,
            timeout=30,
            impersonate="chrome120",
            allow_redirects=False
        )
        
        content = resp.content
        content_type = resp.headers.get('Content-Type', '').lower()
        
        if 'mpegurl' in content_type or 'm3u8' in content_type or url.endswith('.m3u8'):
            content_text = content.decode('utf-8')
            base_url = url.rsplit('/', 1)[0]
            
            def replace_key_uri(m):
                full_match = m.group(0)
                method = m.group(1)
                key_uri = m.group(2)
                
                if not key_uri.startswith('http://') and not key_uri.startswith('https://'):
                    # urljoin 正确处理相对路径与 host 绝对路径（以 / 开头）两种情况
                    full_key_url = urljoin(url, key_uri)
                    encoded_key_url = base64.b64encode(full_key_url.encode('utf-8')).decode('utf-8')
                    proxy_key_url = f"/proxy2?url={encoded_key_url}"
                    return full_match.replace(key_uri, proxy_key_url)
                
                return full_match
            
            def replace_ts_uri(uri):
                if not uri.startswith('http://') and not uri.startswith('https://'):
                    full_ts_url = urljoin(url, uri)
                    encoded_ts_url = base64.b64encode(full_ts_url.encode('utf-8')).decode('utf-8')
                    return f"/proxy2?url={encoded_ts_url}"
                return uri
            
            content_text = re.sub(r'#EXT-X-KEY:METHOD=([^,]+),URI="([^"]+)"', replace_key_uri, content_text)
            
            lines = content_text.split('\n')
            new_lines = []
            for line in lines:
                if line.strip() and not line.startswith('#'):
                    new_lines.append(replace_ts_uri(line.strip()))
                else:
                    new_lines.append(line)
            
            content_text = '\n'.join(new_lines)
            content = content_text.encode('utf-8')
        
        response = make_response(content)
        response.status_code = resp.status_code
        
        # 只透传播放必需的响应头，避免上游 Set-Cookie / Access-Control-* 泄漏到本机
        allowed_headers = ['content-type', 'cache-control', 'expires', 'accept-ranges', 'content-range']
        for n, v in resp.headers.items():
            if n.lower() in allowed_headers:
                response.headers[n] = v
        
        return response
        
    except Exception:
        return Response('Proxy error', status=500)


if __name__ == '__main__':
    print("="*60)
    print("AV 在线播放服务器 (多源版)")
    print("="*60)
    print("访问地址: http://localhost:5000")
    print("="*60)
    print("\n支持的数据源:")
    print("  - MissAV (missav.ai)")
    print("  - Jable (jable.tv)")
    print("\n使用方法:")
    print("1. 打开浏览器访问 http://localhost:5000")
    print("2. 选择数据源")
    print("3. 输入番号，点击播放")
    print("\n按 Ctrl+C 停止服务器\n")
    
    app.run(host='127.0.0.1', port=5000, debug=False, threaded=True)
