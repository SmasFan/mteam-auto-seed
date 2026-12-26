#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每 5 分钟巡检（cron: */5 * * * *）

1) 上传低迷 -> 找新种子:
   - 上传速度 < 1 MiB/s 连续 2 次(≈10 分钟)  -> 触发 auto_seed.py
   - 或 15 分钟没有任何上传增长             -> 触发 auto_seed.py
   - 触发冷却 20 分钟
2) 过气种子清理（只看配置的纯上传目录）:
   - 常规: 已完成/卡死 + upspeed==0 + num_leechs==0，连续 3 次(≈15分钟) -> 删
   - 磁盘不足(free < 50 GiB): 立即删「num_leechs<=1 且 upspeed==0」的，直到 free >= 80 GiB
"""
import json, os, subprocess, sys, time, datetime

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import auto_seed as A

MSTATE = os.path.join(BASE, 'monitor_state.json')
MLOG = os.path.join(BASE, 'monitor.log')
TDIR = A.TDIR

LOW_SPEED = 1 * 1024 * 1024   # 1 MiB/s
LOW_SPEED_COUNT = 2           # 连续 2 次 (5min*2 = 10min)
TRIGGER_COOLDOWN = 20 * 60
IDLE_TRIGGER = 15 * 60
STALE_LIMIT = 3
UP_EPS = 1 * 1024 * 1024

LOW_DISK_GB = 50.0            # 剩余低于此 => 硬盘不够
FREE_TARGET_GB = 80.0         # 紧急清理目标

def log(msg):
    line = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S') + ' ' + msg
    print(line, flush=True)
    with open(MLOG, 'a', encoding='utf-8') as f:
        f.write(line + '\n')

def load():
    if os.path.exists(MSTATE):
        return json.load(open(MSTATE))
    return {}

def save(s):
    json.dump(s, open(MSTATE, 'w'), ensure_ascii=False, indent=1)

def delete_one(cookie, ast, x, reason):
    h = x['hash']
    log('删除[%s] %s | %s' % (reason, (x.get('name') or '')[:56], h[:12]))
    subprocess.run(['curl', '-s', '-b', cookie, '-H', 'Referer: %s/' % A.QBT,
        '-X', 'POST', '-d', 'hashes=%s&deleteFiles=true' % h,
        '%s/api/v2/torrents/delete' % A.QBT], capture_output=True)
    it = (ast.get('items') or {}).get(h) or {}
    tid = it.get('id')
    if tid:
        tp = os.path.join(TDIR, str(tid) + '.torrent')
        if os.path.exists(tp):
            os.remove(tp)
    if h in (ast.get('items') or {}):
        del ast['items'][h]

def main():
    dry = '--dry' in sys.argv
    s = load()
    now = time.time()
    cookie = A.qbt_login()

    xf = A.qbt_get(cookie, '/api/v2/transfer/info') or {}
    upspeed = int(xf.get('up_info_speed', 0) or 0)
    updata = int(xf.get('up_info_data', 0) or 0)

    # --- 低速计数 ---
    if upspeed < LOW_SPEED:
        s['low_speed_count'] = s.get('low_speed_count', 0) + 1
    else:
        s['low_speed_count'] = 0

    # --- 无上传增长 ---
    if 'last_up_data' not in s:
        s['last_up_data'] = updata
        s.setdefault('last_upload_time', now)
    elif updata > s['last_up_data'] + UP_EPS:
        s['last_upload_time'] = now
    s['last_up_data'] = updata
    idle = now - s.get('last_upload_time', now)

    log('up=%.0fKB/s up_data=%.1fGB idle=%.1fmin low_count=%d' % (
        upspeed / 1024, updata / 1e9, idle / 60, s.get('low_speed_count', 0)))

    # --- 触发条件 ---
    trigger, why = False, ''
    if s.get('low_speed_count', 0) >= LOW_SPEED_COUNT:
        trigger, why = True, '上传<1MB/s 连续%d次(≈%d分钟)' % (
            s['low_speed_count'], s['low_speed_count'] * 5)
    elif idle >= IDLE_TRIGGER:
        trigger, why = True, '无上传增长 %.0f 分钟' % (idle / 60)
    if trigger and A.in_night():
        log('(%s，但夜间静音时段 %02d:00-%02d:00 不触发补种)' % (
            why, A.NIGHT_START, A.NIGHT_END))
    elif trigger and now - s.get('last_trigger_time', 0) >= TRIGGER_COOLDOWN:
        log('!! %s → 触发 auto_seed 找新种子' % why)
        if not dry:
            subprocess.run([sys.executable, os.path.join(BASE, 'auto_seed.py')], timeout=300)
        s['last_trigger_time'] = now
    elif trigger:
        log('(低速/停滞，但 20 分钟冷却中，不重复触发)')

    # --- 清理 ---
    free_gb = A.data_free_gb()
    log('W 盘剩余 %.1f GiB' % free_gb)

    t = A.qbt_get(cookie, '/api/v2/torrents/info') or []
    mt = [x for x in t if A.in_seed_directory(x.get('save_path'))]
    ast = A.load_state()
    counts = s.setdefault('stale_counts', {})
    deleted = set()

    # --- 折扣检查工具: 查 m-team 实时 discount/discountEndTime，失败则回退本地记录 ---
    disc_cache = {}
    def get_discount(h):
        if h in disc_cache:
            return disc_cache[h]
        it = (ast.get('items') or {}).get(h) or {}
        tid = it.get('id')
        res = (None, it.get('discount_end'), 'local')
        if tid:
            try:
                d = A.mt_detail(tid)
                if str(d.get('code')) == '0':
                    stt = (d.get('data') or {}).get('status') or {}
                    res = (stt.get('discount'), stt.get('discountEndTime'), 'api')
            except Exception as e:
                log('折扣查询失败 id=%s: %r' % (tid, e))
        disc_cache[h] = res
        return res

    def parse_dt(txt):
        if not txt:
            return None
        try:
            return datetime.datetime.strptime(txt[:19], '%Y-%m-%d %H:%M:%S')
        except Exception:
            return None

    def download_safe(x, disc, end_txt):
        """True=当前 FREE 且剩余折扣时间够下载完；False 则返回原因"""
        now_dt = datetime.datetime.now()
        if disc is None:
            ed = parse_dt(end_txt)
            if not ed or ed <= now_dt:
                return False, '无法确认FREE(本地折扣已到期)'
        elif disc != 'FREE':
            return False, '当前折扣=%s' % disc
        ed = parse_dt(end_txt)
        if ed:
            remain = (ed - now_dt).total_seconds()
            rem_bytes = (x.get('size') or 0) * (1 - (x.get('progress') or 0))
            spd = max(x.get('dlspeed') or 0, 200 * 1024)  # 至少按 200KB/s 保守估
            est = rem_bytes / spd
            if remain < est * 2 + 1800:
                return False, '折扣剩余 %.1fh 不够(预计还需 %.1fh)' % (remain / 3600, est / 3600)
        return True, ''

    # --- 拦截非 FREE 下载：未完成任务若已不是 FREE 或折扣时间不够 → 立即删除 ---
    ACTIVE_DL = ('downloading', 'stalledDL', 'metaDL', 'forcedDL', 'queuedDL', 'checkingDL', 'allocating')
    for x in list(mt):
        if (x.get('progress') or 0) >= 0.999:
            continue
        if x.get('state') not in ACTIVE_DL:
            continue
        h = x['hash']
        disc, end_txt, _src = get_discount(h)
        ok, why = download_safe(x, disc, end_txt)
        if not ok:
            log('!! 停止下载[%s]: %s | %s' % (why, (x.get('name') or '')[:56], h[:12]))
            if not dry:
                delete_one(cookie, ast, x, '非FREE/折扣不足:' + why)
            deleted.add(h); counts.pop(h, None)

    # --- 夜间静音: 23:00-08:00 暂停未完成下载，仅做种 ---
    night = A.in_night()
    np = s.setdefault('night_paused', {})
    if night and not s.get('night_active'):
        s['night_active'] = True
        log('进入夜间静音时段 (%02d:00-%02d:00): 暂停未完成下载，仅做种'
            % (A.NIGHT_START, A.NIGHT_END))
    elif not night and s.get('night_active'):
        s['night_active'] = False
        log('夜间静音时段结束: 检查折扣后恢复被暂停的下载任务')
    if night and not dry:
        pending = [x for x in mt if (x.get('progress') or 0) < 0.999
                   and x.get('state') not in ('pausedDL', 'pausedUP', 'stoppedDL', 'stoppedUP')]
        if pending:
            A.qbt_post(cookie, '/api/v2/torrents/stop',
                       'hashes=' + '|'.join(x['hash'] for x in pending))
            for x in pending:
                np[x['hash']] = time.time()
            log('夜间静音: 暂停 %d 个未完成下载' % len(pending))
    if not night and np and not dry:
        byhash = {x['hash']: x for x in mt if x['hash'] not in deleted}
        resume = []
        for h in list(np):
            if h not in byhash:
                continue
            x = byhash[h]
            if x.get('state') not in ('pausedDL', 'stoppedDL'):
                continue
            disc, end_txt, _src = get_discount(h)
            ok, why = download_safe(x, disc, end_txt)
            if ok:
                resume.append(h)
            else:
                log('!! 恢复前检查失败[%s] → 不恢复并删除: %s | %s' % (why, (x.get('name') or '')[:56], h[:12]))
                delete_one(cookie, ast, x, '恢复前非FREE/折扣不足:' + why)
                deleted.add(h); counts.pop(h, None)
        if resume:
            A.qbt_post(cookie, '/api/v2/torrents/start',
                       'hashes=' + '|'.join(resume))
            log('夜间静音: 恢复 %d 个未完成下载(已确认仍 FREE 且折扣时间足够)' % len(resume))
        np.clear()

    # 1) 磁盘不足 -> 立即清「没人下载的」
    if free_gb < LOW_DISK_GB:
        log('!! 磁盘不足: %.1f < %.0f GiB → 立刻清理没什么人下载的纯上传种子'
            % (free_gb, LOW_DISK_GB))
        cands = [x for x in mt if (x.get('num_leechs') or 0) <= 1
                 and (x.get('upspeed') or 0) == 0]
        cands.sort(key=lambda x: ((x.get('num_leechs') or 0), -(x.get('size') or 0)))
        for x in cands:
            if free_gb >= FREE_TARGET_GB:
                break
            if not dry:
                delete_one(cookie, ast, x, '磁盘不足')
            else:
                log('[dry] 会删 %s (L=%s)' % (x.get('name', '')[:50], x.get('num_leechs')))
            deleted.add(x['hash'])
            counts.pop(x['hash'], None)
            free_gb += (x.get('size') or 0) / 2**30
        log('清理后 W 盘剩余 %.1f GiB' % free_gb)

    # 2) 常规过气清理
    for x in mt:
        h = x['hash']
        if h in deleted:
            continue
        L = x.get('num_leechs') or 0
        up = x.get('upspeed') or 0
        done_or_stalled = (x.get('progress') or 0) >= 0.999 or x.get('state') in ('stalledDL',)
        if up == 0 and L == 0 and done_or_stalled:
            counts[h] = counts.get(h, 0) + 1
        else:
            counts.pop(h, None)
        if counts.get(h, 0) >= STALE_LIMIT:
            if not dry:
                delete_one(cookie, ast, x, '过气:连续%dx 0leech 0up' % counts[h])
            else:
                log('[dry] 会删(过气) %s' % (x.get('name', '')[:56]))
            deleted.add(h)
            counts.pop(h, None)

    live = {x['hash'] for x in mt} - deleted
    for h in list(counts):
        if h not in live:
            counts.pop(h, None)

    if dry:
        log('--- dry end (未写 state) ---')
        return
    A.save_state(ast)
    A.update_csv(ast, cookie)
    save(s)
    log('--- monitor end (mteam-free %d 个, 本次删 %d) ---' % (len(mt) - len(deleted), len(deleted)))

if __name__ == '__main__':
    main()
