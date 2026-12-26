#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
m-team 自动挑「最适合做上传」的 FREE 种子并加入 qBittorrent。
每 3 小时由 cron 调用（也可以手动 --dry-run 看候选）。

规则（考核期安全第一）:
  - 只要 discount == FREE（下载不计流量，不会拉低分享率）
  - 折扣有效期必须在「预估下载耗时 * 2 + 30 分钟」以上（避免下到一半变正常计费）
  - leechers 多、seeders 少、体积小 → 评分最高
  - 每个种子 hash 只在首次加入，清理后不会重复添加（state.json 记录）
  - 磁盘剩余空间 < 50 GiB 时停止添加
"""
import json, os, re, subprocess, sys, time, urllib.request, urllib.parse, urllib.error, datetime, hashlib, http.client, ssl, socket
import ntpath

BASE = os.path.dirname(os.path.abspath(__file__))

# Local secrets live in .env; do not commit credentials.
def _load_env():
    path = os.path.join(BASE, '.env')
    if not os.path.exists(path):
        return
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, value = line.split('=', 1)
                os.environ.setdefault(key.strip(), value.strip())

_load_env()
KEY = os.environ.get('MTEAM_API_KEY')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0')
TDIR = os.environ.get('MTEAM_TORRENT_DIR', os.path.join(BASE, 'torrents'))
CSV = os.environ.get('MTEAM_CSV', os.path.join(BASE, 'm-team-free-picks.csv'))
STATE = os.path.join(BASE, 'state.json')
LOG = os.path.join(BASE, 'run.log')
QBT = os.environ.get('QBT_URL', 'http://127.0.0.1:9876')
QBT_USER = os.environ.get('QBT_USER')
QBT_PASS = os.environ.get('QBT_PASS')
SAVEPATH = os.environ.get('MTEAM_SAVEPATH', 'W:/mteam-free')
WSL_SSH_HOST = os.environ.get('MTEAM_WSL_SSH_HOST', '127.0.0.1')
WSL_SSH_PORT = int(os.environ.get('MTEAM_WSL_SSH_PORT', '9877'))
WSL_SSH_HOSTKEY_ALIAS = os.environ.get('MTEAM_WSL_HOSTKEY_ALIAS', 'wsl')
WSL_SSH_KEY = os.environ.get('MTEAM_SSH_KEY', os.path.expanduser('~/.ssh/id_ed25519'))
WSL_W_PATH = os.environ.get('MTEAM_W_PATH', '/mnt/w')

# 每次最多加几个
MAX_PER_RUN = 3
# 单个种子最大体积 (GiB)
MAX_SIZE_GB = 8.0
# 最少 leechers
MIN_LEECHERS = 10
# 最优门槛: leechers/(seeders+1) 至少 1.0（否则是在跟几百做种者抢几个下载者，不值得加）
MIN_COMP = 1.0
# 最少 seeders（0/1 常常下不动，至少 2 更好；1 允许但扣分）
MIN_SEEDERS = 1
# 预估单种子下载速度 MB/s（保守）
EST_SPEED_MBPS = 3.0
# 保留磁盘空间 GiB
MIN_FREE_GB = 50.0

def log(msg):
    line = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S') + ' ' + msg
    print(line, flush=True)
    with open(LOG, 'a', encoding='utf-8') as f:
        f.write(line + '\n')

def now():
    return datetime.datetime.now()

# 夜间静音时段: 23:00 - 08:00 不下载新资源，只做种
NIGHT_START = 23
NIGHT_END = 8

def in_night(dt=None):
    h = (dt or now()).hour
    return h >= NIGHT_START or h < NIGHT_END

def parse_time(s):
    if not s:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return datetime.datetime.strptime(s[:len(fmt) + 2], fmt)
        except Exception:
            continue
    return None

# ---------- 网络: 绕过死掉的本地代理/DNS，HTTP DNS 直连 ----------
# 背景: sing-box 等代理退出后 singbox_tun 的 DNS(172.18.0.2) 仍留在系统里，
#       导致 WSL/Windows 上所有域名解析失败；m-team API 实测可直接直连。
DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
HTTP_DNS = ('223.5.5.5', '119.29.29.29')
_DNS_CACHE = {}   # host -> (ips, expire_ts)

def _http_dns_resolve(host):
    """用公共 HTTP DNS(按 IP 直连) 取 A 记录，完全不依赖系统 DNS。"""
    ts = time.time()
    c = _DNS_CACHE.get(host)
    if c and c[1] > ts:
        return c[0]
    for dns in HTTP_DNS:
        try:
            u = 'http://%s/resolve?name=%s&type=A' % (dns, urllib.parse.quote(host))
            j = json.loads(DIRECT_OPENER.open(u, timeout=5).read())
            ips = [a['data'] for a in (j.get('Answer') or []) if a.get('type') == 1]
            if ips:
                _DNS_CACHE[host] = (ips, ts + 300)
                return ips
        except Exception:
            continue
    return []

class _SNIHTTPSConnection(http.client.HTTPSConnection):
    """按 IP 连接、按原域名做 TLS SNI（兼容 Python 3.10）。"""
    def __init__(self, ip, port, sni_host, **kw):
        self.sni_host = sni_host
        super().__init__(ip, port, **kw)
    def connect(self):
        sock = self._create_connection((self.host, self.port), self.timeout, self.source_address)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.sni_host)

class _SimpleResp:
    def __init__(self, body):
        self._body = body
    def read(self):
        return self._body

def mt_urlopen(req, timeout=30):
    """HTTP DNS 取 IP + SNI 直连，自动跟随 30x 重定向（.torrent 下载会跳 halomt.com）。"""
    cur = req
    for _hop in range(6):
        p = urllib.parse.urlparse(cur.full_url)
        host, port = p.hostname, p.port or (443 if p.scheme == 'https' else 80)
        ips = _http_dns_resolve(host)
        if not ips:
            return DIRECT_OPENER.open(cur, timeout=timeout)
        headers = dict(cur.header_items())
        default_port = 443 if p.scheme == 'https' else 80
        headers['Host'] = host if port == default_port else '%s:%d' % (host, port)
        path = p.path or '/'
        if p.query:
            path += '?' + p.query
        last = None
        body, status, loc = b'', 0, None
        for ip in ips:
            conn = None
            try:
                if p.scheme == 'https':
                    conn = _SNIHTTPSConnection(ip, port, host, timeout=timeout,
                        context=ssl.create_default_context())
                else:
                    conn = http.client.HTTPConnection(ip, port, timeout=timeout)
                conn.request(cur.get_method(), path, body=cur.data, headers=headers)
                r = conn.getresponse()
                body, status, loc = r.read(), r.status, r.getheader('Location')
                conn.close()
                if status >= 400:
                    raise RuntimeError('HTTP %s from %s' % (status, ip))
                break
            except Exception as ex:
                last = ex
                if conn:
                    try:
                        conn.close()
                    except Exception:
                        pass
        else:
            raise last
        if status in (301, 302, 303, 307, 308) and loc:
            nxt = urllib.parse.urljoin(cur.full_url, loc)
            method = 'GET' if status in (301, 302, 303) else cur.get_method()
            cur = urllib.request.Request(nxt,
                data=None if method == 'GET' else cur.data,
                headers={'User-Agent': UA}, method=method)
            continue
        return _SimpleResp(body)
    raise RuntimeError('重定向次数过多: ' + req.full_url)

# ---------- m-team API ----------
def mt_search(page, size=100):
    body = json.dumps({'pageNumber': page, 'pageSize': size}).encode()
    req = urllib.request.Request('https://api.m-team.cc/api/torrent/search', data=body,
        headers={'x-api-key': KEY, 'Content-Type': 'application/json',
                 'Accept': 'application/json', 'User-Agent': UA}, method='POST')
    return json.loads(mt_urlopen(req, timeout=30).read())

def mt_detail(tid):
    """查询单个种子的当前状态（含 discount / discountEndTime）；失败抛异常。"""
    data = urllib.parse.urlencode({'id': tid}).encode()
    req = urllib.request.Request('https://api.m-team.cc/api/torrent/detail', data=data,
        headers={'x-api-key': KEY, 'Content-Type': 'application/x-www-form-urlencoded',
                 'Accept': 'application/json', 'User-Agent': UA}, method='POST')
    return json.loads(mt_urlopen(req, timeout=30).read())

def mt_token(tid):
    data = urllib.parse.urlencode({'id': tid}).encode()
    req = urllib.request.Request('https://api.m-team.cc/api/torrent/genDlToken', data=data,
        headers={'x-api-key': KEY, 'Content-Type': 'application/x-www-form-urlencoded',
                 'Accept': 'application/json', 'User-Agent': UA}, method='POST')
    return json.loads(mt_urlopen(req, timeout=30).read())

# ---------- qBittorrent WebUI ----------
def qbt_login():
    if not QBT_USER or not QBT_PASS:
        raise RuntimeError('qBittorrent login requires QBT_USER and QBT_PASS')
    form = urllib.parse.urlencode({'username': QBT_USER, 'password': QBT_PASS})
    result = subprocess.run(['curl', '--disable', '--silent', '--fail', '--dump-header', '-',
        '--output', os.devnull, '--data-binary', '@-',
        '-H', f'Referer: {QBT}/', f'{QBT}/api/v2/auth/login'],
        input=form, capture_output=True, text=True)
    m = re.search(r'^set-cookie:[ \t]*((?:SID|QBT_SID_\d+)=[^;\s]+)',
                  result.stdout, re.I | re.M)
    if result.returncode or not m:
        raise RuntimeError('qBittorrent login failed')
    return m.group(1)


def in_seed_directory(save_path):
    if not save_path or not SAVEPATH:
        return False
    directory = ntpath.normcase(ntpath.normpath(SAVEPATH))
    drive, tail = ntpath.splitdrive(directory)
    if not drive or not tail.startswith('\\') or ntpath.basename(tail) != 'mteam-free':
        return False
    path = ntpath.normcase(ntpath.normpath(save_path))
    return path == directory

def qbt_get(cookie, path):
    out = subprocess.run(['curl', '-s', '-b', cookie, '-H', f'Referer: {QBT}/', QBT + path],
                         capture_output=True, text=True).stdout
    return json.loads(out) if out.strip() else None

def qbt_post(cookie, path, data):
    out = subprocess.run(['curl', '-s', '-b', cookie, '-H', f'Referer: {QBT}/',
        '-X', 'POST', '-d', data, QBT + path], capture_output=True, text=True).stdout
    return out

def qbt_add(cookie, torrent_path):
    if not in_seed_directory(SAVEPATH):
        raise RuntimeError('MTEAM_SAVEPATH must be an absolute Windows path ending in mteam-free')
    out = subprocess.run(['curl', '-s', '-b', cookie, '-H', f'Referer: {QBT}/',
        '-F', f'torrents=@{torrent_path};type=application/x-bittorrent',
        '-F', f'savepath={SAVEPATH}', '-F', 'autoTMM=false', '-F', 'root_folder=false',
        f'{QBT}/api/v2/torrents/add'], capture_output=True, text=True).stdout
    try:
        return json.loads(out)
    except Exception:
        return {'raw': out}

# ---------- Windows 数据盘 ----------
def data_free_gb():
    cmd = ['ssh', '-p', str(WSL_SSH_PORT), '-i', WSL_SSH_KEY,
           '-o', 'IdentitiesOnly=yes', '-o', 'BatchMode=yes',
           '-o', 'HostKeyAlias=%s' % WSL_SSH_HOSTKEY_ALIAS,
           '-o', 'ConnectTimeout=8', WSL_SSH_HOST, 'df -Pk %s | tail -1' % WSL_W_PATH]
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if out.returncode != 0:
        raise RuntimeError('查询 W 盘剩余空间失败: ' + (out.stderr or out.stdout).strip()[:200])
    parts = out.stdout.split()
    if len(parts) < 4:
        raise RuntimeError('无法解析 df 输出: ' + out.stdout.strip()[:200])
    return int(parts[3]) / (1024 ** 2)

# ---------- helpers ----------
def info_hash(path):
    b = open(path, 'rb').read()
    def skip(i):
        c = b[i:i+1]
        if c == b'i': return b.index(b'e', i) + 1
        if c == b'l':
            i += 1
            while b[i:i+1] != b'e': i = skip(i)
            return i + 1
        if c == b'd':
            i += 1
            while b[i:i+1] != b'e': i = skip(i); i = skip(i)
            return i + 1
        j = b.index(b':', i); n = int(b[i:j]); return j + 1 + n
    i = 1
    while b[i:i+1] != b'e':
        j = b.index(b':', i); kl = int(b[i:j]); key = b[j+1:j+1+kl]
        vs = j + 1 + kl; ve = skip(vs)
        if key == b'info': return hashlib.sha1(b[vs:ve]).hexdigest()
        i = ve
    return None

def load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {'items': {}, 'attempted_ids': []}

def save_state(st):
    json.dump(st, open(STATE, 'w'), ensure_ascii=False, indent=1)

def update_csv(st, cookie):
    try:
        t = qbt_get(cookie, '/api/v2/torrents/info') or []
    except Exception:
        t = []
    mt = [x for x in t if in_seed_directory(x.get('save_path'))]
    import csv
    with open(CSV, 'w', newline='', encoding='utf-8-sig') as f:
        w = csv.writer(f)
        w.writerow(['mteam_id', 'info_hash', 'name', 'size_GiB', 'save_path', 'discount_end',
                    'leechers', 'seeders', 'state_now', 'downloaded_GiB', 'uploaded_GiB', 'added_on'])
        for x in sorted(mt, key=lambda x: -x.get('size', 0)):
            it = st['items'].get(x['hash']) or {}
            w.writerow([it.get('id', ''), x['hash'], x['name'], round(x['size'] / 2**30, 2),
                        x['save_path'], it.get('discount_end', ''), it.get('leechers', ''),
                        it.get('seeders', ''), x['state'],
                        round(x.get('downloaded', 0) / 2**30, 2),
                        round(x.get('uploaded', 0) / 2**30, 2),
                        datetime.datetime.fromtimestamp(x.get('added_on', 0)).strftime('%Y-%m-%d %H:%M')])

def score(e):
    st = e.get('status') or {}
    L = int(st.get('leechers') or 0); S = int(st.get('seeders') or 0)
    sz = int(e.get('size') or 0) / 2**30
    # 期望等价「每个做种者分到的下载者数」
    comp = L / (S + 1)
    # 体积惩罚（越大下载越久、占盘）
    s = comp / (max(sz, 0.05) ** 0.5)
    # seeders 太少（<=1）下载常卡死，降权
    if S <= 1:
        s *= 0.35
    return s

def main():
    dry = '--dry-run' in sys.argv
    os.makedirs(BASE, exist_ok=True)
    os.makedirs(TDIR, exist_ok=True)
    st = load_state()
    log('=== RUN start%s ===' % (' (dry-run)' if dry else ''))
    if in_night() and '--force' not in sys.argv:
        log('=== 夜间静音时段 %02d:00-%02d:00，不下载新资源，仅做种，跳过本次 ===' % (NIGHT_START, NIGHT_END))
        return

    cookie = None
    if not dry:
        cookie = qbt_login()
    qbt_hashes = set()
    if cookie:
        t = qbt_get(cookie, '/api/v2/torrents/info') or []
        qbt_hashes = {x['hash'] for x in t}

    # 拉最新 300 个
    cands = []
    for page in (1, 2, 3):
        try:
            d = mt_search(page, 100)
        except Exception as ex:
            log('search page %d err: %r' % (page, ex)); break
        if str(d.get('code')) != '0':
            log('search code=%s msg=%s' % (d.get('code'), d.get('message'))); break
        dd = d.get('data') or {}
        cands += dd.get('data') or []
        if len(dd.get('data') or []) < 100:
            break
        time.sleep(0.3)
    log('search 拿到 %d 条' % len(cands))

    tnow = now()
    pool = []
    for e in cands:
        stt = e.get('status') or {}
        if stt.get('discount') != 'FREE':
            continue
        if stt.get('banned'):
            continue
        eid = str(e.get('id'))
        if eid in st.get('attempted_ids', []):
            continue
        L = int(stt.get('leechers') or 0); S = int(stt.get('seeders') or 0)
        if L < MIN_LEECHERS or S < MIN_SEEDERS:
            continue
        if L / (S + 1) < MIN_COMP:
            continue
        sz = int(e.get('size') or 0) / 2**30
        if sz > MAX_SIZE_GB or sz <= 0:
            continue
        # 折扣剩余时间检查
        end = parse_time(stt.get('discountEndTime'))
        if end is None:
            remain_h = 48.0
        else:
            remain_h = (end - tnow).total_seconds() / 3600.0
        est_dl_h = sz / (EST_SPEED_MBPS * 3.6)  # GB/(MB/s) -> h (1 MB/s = 3.6 GB/h)
        # 折扣剩余时间必须留足：至少 预估下载*2+0.5h，且不低于 4 小时
        if remain_h < max(est_dl_h * 2 + 0.5, 4.0):
            continue
        pool.append(dict(e=e, id=eid, L=L, S=S, sz=sz, remain_h=remain_h, est_dl_h=est_dl_h,
                         score=score(e), end=str(end) if end else None))

    pool.sort(key=lambda x: -x['score'])
    log('候选池 %d 个，top:' % len(pool))
    for p in pool[:15]:
        log('   score=%.1f L=%d S=%d %.2fG dl~%.2fh remain=%.1fh id=%s %s' % (
            p['score'], p['L'], p['S'], p['sz'], p['est_dl_h'], p['remain_h'],
            p['id'], (p['e'].get('name') or '')[:52]))

    free_gb = data_free_gb()
    log('W 盘剩余 %.1f GiB' % free_gb)
    added = 0
    for p in pool:
        if added >= MAX_PER_RUN:
            break
        if free_gb - p['sz'] < MIN_FREE_GB:
            log('跳过 %s: 磁盘余量不足' % p['id']); continue
        if dry:
            log('[dry] 会加: id=%s %s' % (p['id'], (p['e'].get('name') or '')[:60])); added += 1; continue
        # hash 检查（防止同种子已存在）
        tp = os.path.join(TDIR, p['id'] + '.torrent')
        try:
            t = mt_token(p['id'])
            if str(t.get('code')) != '0':
                log('  genDlToken err id=%s %s' % (p['id'], t.get('message'))); continue
            data = mt_urlopen(urllib.request.Request(t['data'],
                     headers={'User-Agent': UA}), timeout=60).read()
            open(tp, 'wb').write(data)
            h = info_hash(tp)
        except Exception as ex:
            log('  下载 .torrent 失败 id=%s: %r' % (p['id'], ex)); continue
        if h in qbt_hashes:
            log('  已存在 qbt 中，跳过 %s' % p['id'])
            st.setdefault('attempted_ids', []).append(p['id']); save_state(st); continue
        res = qbt_add(cookie, tp)
        log('  add id=%s -> %s' % (p['id'], json.dumps(res, ensure_ascii=False)[:120]))
        st['items'][h] = dict(id=p['id'], name=p['e'].get('name'), size=p['e'].get('size'),
                              discount_end=p.get('end') or '', leechers=p['L'], seeders=p['S'],
                              added_at=now().strftime('%Y-%m-%d %H:%M'))
        st.setdefault('attempted_ids', []).append(p['id'])
        qbt_hashes.add(h)
        free_gb -= p['sz']
        added += 1
        save_state(st)
        time.sleep(0.5)

    if cookie:
        update_csv(st, cookie)
    log('=== RUN end: added %d ===' % added)

if __name__ == '__main__':
    main()
