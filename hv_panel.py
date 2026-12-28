#!/usr/bin/env python3
"""HV 自动战斗控制面板（AJAX 版：所有读写走 fetch/request，不再整页跳转 + sleep）"""
import hmac
import json
import math
import os
import queue
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
CFG = json.loads((HERE / 'config.json').read_text(encoding='utf-8'))
BASE = 'https://hentaiverse.org'
DROPS_PATH = HERE / 'drops.json'
LOG_PATH = HERE / 'bot.log'
PORT = int(os.environ.get('HV_PORT', '18085'))
MIN_STAMINA = int(CFG.get('min_stamina', 70))
VERSION = '0.3.5'

# 竞技场表：(等级要求, 回合数) —— 来自 EHWiki Arena 页；玩家最多看到 14 个等级最高的可用挑战
ARENA_TABLE = [(1, 2), (10, 4), (20, 6), (30, 8), (40, 10), (50, 12), (60, 15),
               (70, 20), (80, 25), (90, 30), (100, 35), (110, 40), (120, 45),
               (130, 50), (140, 55), (150, 60), (165, 65), (180, 70), (200, 75),
               (225, 80), (300, 90), (400, 95), (500, 100)]


def arena_need(level):
    """按等级算当天竞技场体力：可用场数、回合数、保底体力（只按回合 0.03，无进场费）"""
    lv = int(level or 1)
    rows = [r for r in ARENA_TABLE if r[0] <= lv][-14:]
    rounds = sum(r[1] for r in rows)
    return len(rows), rounds, max(2, int(math.ceil(rounds * 0.03)) + 1)


def _arena_of(level):
    cnt, rnd, need = arena_need(level)
    return {'level': int(level or 1), 'count': cnt, 'rounds': rnd,
            'cost': round(rnd * 0.03, 2), 'need': need,
            'min': MIN_STAMINA, 'floor': MIN_STAMINA + need}


def _grind_floor():
    """压榨界下限：
    - 今天竞技场还没打：min_stamina + 竞技场保底（保证今天能打完）
    - 今天竞技场已打完：min_stamina 起；越接近 08:00 Dawn 越抬高（按 1 点/小时回复倒推），
      保证明天 08:00 开打竞技场时体力 ≥ min_stamina + 保底"""
    lv = (_state.get('stats') or {}).get('level') or 0
    need = _arena_of(lv)['need'] if lv else 0
    today = time.strftime('%Y-%m-%d', time.gmtime())
    if _totals.get('arena_day') != today:
        return MIN_STAMINA + need
    hours = _minutes_to_dawn() / 60.0
    return max(MIN_STAMINA, int(math.ceil(MIN_STAMINA + need - hours)))


DAWN_HOLD_MIN = 120   # 旧固定 hold（0.0.11 起已由动态下限取代，仅保留常量）


def _daily_floor():
    """当天余额控制值：今天至少要净增这么多 CR 才允许花（config.daily_floor，默认 0）"""
    try:
        return max(0, int(CFG.get('daily_floor', 0) or 0))
    except Exception:
        return 0


def _poll_sec():
    """轮询间隔（秒）：等体力 / 空闲刷新都用它，config.poll_sec 默认 300"""
    try:
        v = int(CFG.get('poll_sec', 300) or 300)
        return max(30, min(3600, v))
    except Exception:
        return 300


RARE_ARMOR_TIERS = ('phase', 'shade', 'power')


def _repair_min_q():
    """自动维修的品质下限（config.repair_min_q，1-8，默认 3=中等）"""
    try:
        q = int(CFG.get('repair_min_q', 3))
    except Exception:
        q = 3
    return max(1, min(8, q))


def _repair_rare_only():
    """只修稀有档装备（Phase/Shade/Power），config.repair_rare_only"""
    return bool(CFG.get('repair_rare_only', False))


def _cr_floor():
    """CR 保留线（总余额下限）：余额扣掉要花的钱后低于它就不买（config.cr_floor，默认 200）"""
    try:
        return int(CFG.get('cr_floor', 200) or 0)
    except Exception:
        return 200


def _budget_for(a):
    """某个账号今日可花额度（/api/state 用）"""
    day = time.strftime('%Y-%m-%d')
    t = a.get('totals') or {}
    d = a.get('drops') or {}
    spent = t.get('day_spent', 0) if t.get('day_spent_date') == day else 0
    cr = (a.get('state', {}).get('stats') or {}).get('credits') or 0
    mode = (CFG.get('spend_mode') or 'daily')
    daily = (d.get('credits', 0) or 0) - spent - _daily_floor()
    total = cr - int(CFG.get('cr_floor', 200) or 0)
    if mode == 'total':
        return max(0, total)
    if mode == 'both':
        return max(0, min(daily, total))
    return max(0, daily)


def _spend_budget():
    """今天还能花多少 CR，口径由 config.spend_mode 决定：
    - daily：按当天余额（今天赚的 - 今天已花，保证日净增 >= 0）
    - total：按总余额（余额 - cr_floor）
    - both：两者取小（更严）"""
    day = time.strftime('%Y-%m-%d')
    spent_today = _totals.get('day_spent', 0) if _totals.get('day_spent_date') == day else 0
    earned_today = _drops.get('credits', 0) or 0
    cr = (_state.get('stats') or {}).get('credits') or 0
    mode = (CFG.get('spend_mode') or 'daily')
    daily = earned_today - spent_today - _daily_floor()
    total = cr - _cr_floor()
    if mode == 'total':
        return max(0, total)
    if mode == 'both':
        return max(0, min(daily, total))
    return max(0, daily)


def _minutes_to_dawn():
    """距下一次 00:00 UTC（北京 08:00 Dawn）还有多少分钟"""
    now = time.time()
    nxt = (int(now) // 86400 + 1) * 86400
    return (nxt - now) / 60.0


def _sync_stats(st=None):
    """把最新状态（体力/CR/经验等）写回 /api/state（页面实时显示）并记一笔余额账；顺带推升级/难度变化事件"""
    if not st:
        return
    old = dict(_state.get('stats') or {})
    _state['stats'].update({k: v for k, v in st.items() if v is not None})
    _state['updated'] = int(time.time())
    if st.get('credits') is not None:
        _ledger(st)
    ol, nl = old.get('level'), _state['stats'].get('level')
    if ol and nl and nl > ol:
        send_event('🆙 升级：Lv %s → %s ｜ 可用经验 %s' % (ol, nl, _state['stats'].get('exp')))
    od, nd = old.get('difficulty'), _state['stats'].get('difficulty')
    if od and nd and od != nd:
        send_event('🎚 难度变化：%s → %s' % (od, nd))


def _wait_dawn(world, poll=30):
    """等到 Dawn（08:00）为止，每 30 秒看有没有被叫停"""
    while not _stop.get(world):
        if _minutes_to_dawn() <= 1:
            return True
        time.sleep(poll)
    return False
try:
    ZH_NAMES = json.loads((HERE / 'items_zh.json').read_text(encoding='utf-8'))
except Exception:
    ZH_NAMES = {}
DELAY = 0.35  # 两次请求最小间隔（秒），参考 HV Utils 的 300ms 节流

_lock = threading.Lock()
_state = {
    'worlds': {
        'main': {'running': False, 'status': '已停止', 'round': 0, 'last': ''},
        'isekai': {'running': False, 'status': '已停止', 'round': 0, 'last': ''},
    },
    'options': {'auto_clean': True, 'headless': True, 'tower': False,
                'headless_main': True, 'headless_isekai': False, 'auto_attr': True, 'auto_repair': True},
    'stats': {'stamina': None, 'level': None, 'difficulty': None, 'credits': None,
              'exp': None, 'tokens': None, 'ap': None},
    'updated': 0,
}
_drops = {'day': '', 'items': {}, 'items_isekai': {}, 'credits': 0, 'exp': 0}


TOTALS_PATH = HERE / 'totals.json'
_totals = {'credits': 0, 'exp': 0, 'items': 0, 'wins': 0, 'losses': 0, 'cycles': 0,
           'since': '', 'last_level': 0, 'last_report_day': '', 'last_dawn_day': '',
           'arena_day': ''}
_CYCLE_DEFAULTS = {'cr': 0, 'exp': 0, 'drops': 0, 'wins': 0, 'losses': 0, 'diff': '',
                   'arena_total': 0, 'arena_played': 0, 'arena_left': 0, 'arena_w': 0, 'arena_l': 0,
                   'gf_runs': 0, 'gf_wins': 0, 'gf_losses': 0, 'gf_rounds_sum': 0,
                   'gf_rounds_min': 0, 'gf_rounds_max': 0}
_cycle = dict(_CYCLE_DEFAULTS)

OPTIONS = {'auto_clean': True, 'headless': True, 'tower': False,
           'headless_main': True, 'headless_isekai': False, 'auto_attr': True, 'auto_repair': True}
try:
    for _k, _v in (CFG.get('options') or {}).items():
        if _k in OPTIONS and isinstance(_v, bool):
            OPTIONS[_k] = _v
except Exception:
    pass


def _save_options():
    """把开关状态写回 config.json（以前只在内存，重启会丢）"""
    try:
        cfg = dict(CFG)
        cfg['options'] = dict(OPTIONS)
        tmp = HERE / 'config.json.tmp'
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        try:
            os.chmod(tmp, 0o660)
        except Exception:
            pass
        os.replace(tmp, HERE / 'config.json')
        CFG['options'] = dict(OPTIONS)
    except Exception:
        pass
ACCOUNTS = {}
_cur = None
GP_PATH = HERE / 'gp_rate.json'
_GP = {}
try:
    _GP = json.loads(GP_PATH.read_text(encoding='utf-8'))
except Exception:
    _GP = {}


def _acct_list():
    """从配置里取账号列表；老配置（单个 eh_cookie）自动迁移成 accounts[0]"""
    lst = CFG.get('accounts')
    if not isinstance(lst, list) or not lst:
        lst = [{'id': 'a1', 'name': '主号', 'cookie': CFG.get('eh_cookie', '')}]
    out = []
    for i, a in enumerate(lst):
        if not isinstance(a, dict):
            continue
        out.append({'id': str(a.get('id') or ('a%d' % (i + 1))),
                    'name': (a.get('name') or ('账号%d' % (i + 1))),
                    'cookie': a.get('cookie') or a.get('eh_cookie') or '',
                    'enabled': bool(a.get('enabled', True))})
    return out


def _new_acct_state():
    return {
        'worlds': {'main': {'running': False, 'status': '已停止', 'round': 0, 'last': ''},
                   'isekai': {'running': False, 'status': '已停止', 'round': 0, 'last': ''}},
        'options': OPTIONS,
        'stats': {'stamina': None, 'level': None, 'difficulty': None, 'credits': None,
                  'exp': None, 'tokens': None, 'ap': None},
        'updated': 0,
    }


def _new_acct_runtime(aid, name, cookie, enabled=True):
    dpath = HERE / ('drops_%s.json' % aid)
    tpath = HERE / ('totals_%s.json' % aid)
    drops = {'day': '', 'items': {}, 'items_isekai': {}, 'credits': 0, 'exp': 0}
    totals = {'credits': 0, 'exp': 0, 'items': 0, 'wins': 0, 'losses': 0, 'cycles': 0,
              'since': '', 'last_level': 0, 'last_report_day': '', 'last_dawn_day': ''}
    for path, tgt in ((dpath, drops), (tpath, totals)):
        try:
            d = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(d, dict):
                tgt.update(d)
        except Exception:
            pass
    if not totals.get('since'):
        totals['since'] = time.strftime('%Y-%m-%d')
    return {'id': aid, 'name': name, 'cookie': cookie, 'enabled': enabled, 'state': _new_acct_state(),
            'drops': drops, 'totals': totals,
            'cycle': dict(_CYCLE_DEFAULTS),
            'stop': {'main': False, 'isekai': False},
            'bot': Bot(cookie), 'drops_path': dpath, 'totals_path': tpath}


def _init_accounts():
    """按配置建立/更新/删除账号运行时（旧 drops.json / totals.json 归到第一个号）"""
    lst = _acct_list()
    first_id = lst[0]['id'] if lst else None
    for i, a in enumerate(lst):
        aid = a['id']
        if aid in ACCOUNTS:
            ACCOUNTS[aid]['name'] = a['name']
            ACCOUNTS[aid]['enabled'] = a.get('enabled', True)
            if ACCOUNTS[aid]['cookie'] != a['cookie']:
                ACCOUNTS[aid]['cookie'] = a['cookie']
                ACCOUNTS[aid]['bot'].cookie = a['cookie']
                ACCOUNTS[aid]['bot'].opener = None
            continue
        ACCOUNTS[aid] = _new_acct_runtime(aid, a['name'], a['cookie'], a.get('enabled', True))
        if aid == first_id:
            # 单号时代的旧文件迁移成 drops_<id>.json / totals_<id>.json
            for old, new in ((HERE / 'drops.json', ACCOUNTS[aid]['drops_path']),
                             (HERE / 'totals.json', ACCOUNTS[aid]['totals_path'])):
                if old.exists() and not new.exists():
                    try:
                        new.write_text(old.read_text(encoding='utf-8'), encoding='utf-8')
                        d = json.loads(new.read_text(encoding='utf-8'))
                        tgt = ACCOUNTS[aid]['drops'] if new == ACCOUNTS[aid]['drops_path'] else ACCOUNTS[aid]['totals']
                        if isinstance(d, dict):
                            tgt.update(d)
                    except Exception:
                        pass
    for aid in list(ACCOUNTS):
        if aid not in [a['id'] for a in lst]:
            ACCOUNTS.pop(aid, None)


def _use(aid):
    """切换当前账号上下文（单线程 worker 顺序跑，全局变量指到该账号的运行时）"""
    global _state, _drops, _totals, _cycle, _stop, _bot, _cur, DROPS_PATH, TOTALS_PATH
    a = ACCOUNTS[aid]
    _state = a['state']
    _drops = a['drops']
    _totals = a['totals']
    _cycle = a['cycle']
    _stop = a['stop']
    _bot = a['bot']
    _cur = aid
    DROPS_PATH = a['drops_path']
    TOTALS_PATH = a['totals_path']


def load_totals():
    global _totals
    try:
        d = json.loads(TOTALS_PATH.read_text(encoding='utf-8'))
        if isinstance(d, dict):
            _totals.update(d)
    except Exception:
        pass
    if not _totals.get('since'):
        _totals['since'] = time.strftime('%Y-%m-%d')


def save_totals():
    try:
        TOTALS_PATH.write_text(json.dumps(_totals, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass

_logs = []
_stop = {'main': False, 'isekai': False}
_bot = None
_result = {'defeat': False}
_commands = queue.Queue()
_notify_q = []


def log(msg):
    pre = ''
    if len(ACCOUNTS) > 1 and _cur in ACCOUNTS:
        pre = '[' + ACCOUNTS[_cur]['name'] + '] '
    line = time.strftime('%H:%M:%S') + ' ' + pre + str(msg)
    _logs.append(line)
    del _logs[:-200]
    try:
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass


def save_drops():
    _drops['day'] = time.strftime('%Y-%m-%d')
    DROPS_PATH.write_text(json.dumps(_drops, ensure_ascii=False, indent=2), encoding='utf-8')


def load_drops():
    global _drops
    try:
        d = json.loads(DROPS_PATH.read_text(encoding='utf-8'))
        if d.get('day') == time.strftime('%Y-%m-%d'):
            d.setdefault('items_isekai', {})
            _drops = d
    except Exception:
        pass


def _roll_drops(d=None):
    """跨日清空今日掉落（读取/推送前先调，避免今天还没掉东西时显示昨天的数）"""
    d = _drops if d is None else d
    today = time.strftime('%Y-%m-%d')
    if d.get('day') != today:
        d['day'] = today
        d['items'] = {}
        d['items_isekai'] = {}
        d['credits'] = 0
        d['exp'] = 0


def add_drop(kind, name, count=1):
    _roll_drops()
    today = time.strftime('%Y-%m-%d')
    if _drops.get('day') and _drops['day'] != today:
        _drops['day'] = today
        _drops['items'] = {}
        _drops['items_isekai'] = {}
        _drops['credits'] = 0
        _drops['exp'] = 0
    if kind == 'cr':
        _drops['credits'] += count
        _totals['credits'] += count
        _totals['bal_gain'] = _totals.get('bal_gain', 0) + count
    elif kind == 'exp':
        _drops['exp'] += count
        _totals['exp'] += count
    else:
        it = _drops['items'].setdefault(name, {'type': kind, 'count': 0})
        it['count'] += count
        _totals['items'] += count
        _cycle['drops'] += count
    save_drops()
    save_totals()


def _ledger(st=None):
    """余额差记账：战斗日志之外的收入（Dawn 奖励/卖店等）并入累计获得，花费记 spent；净变化=余额-起始余额"""
    if st is None:
        st = _state.get('stats') or {}
    c = st.get('credits')
    if c is None:
        return
    if not _totals.get('start_credits'):
        _totals['start_credits'] = c
    prev = _totals.get('last_balance')
    if prev is None:
        _totals['last_balance'] = c
        save_totals()
        return
    delta = c - prev
    gained = _totals.get('bal_gain', 0) or 0
    other = delta - gained
    if other > 0:
        _totals['other_credits'] = _totals.get('other_credits', 0) + other
        _totals['credits'] = _totals.get('credits', 0) + other
        _roll_drops()
        _drops['credits'] = _drops.get('credits', 0) + other
    elif other < 0:
        _totals['spent'] = _totals.get('spent', 0) + (-other)
        day = time.strftime('%Y-%m-%d')
        if _totals.get('day_spent_date') != day:
            _totals['day_spent_date'] = day
            _totals['day_spent'] = 0
        _totals['day_spent'] = _totals.get('day_spent', 0) + (-other)
    _totals['last_balance'] = c
    _totals['bal_gain'] = 0
    save_totals()


# ---------- 雪碧图字体解码 ----------
SPECIAL = {'c59': ' ', 'c4a': '.', 'c4m': ':', 'c4b': ',', 'c4c': '/', 'c4d': '-',
           'c4e': '%', 'c4f': '(', 'c4g': ')', 'c4h': '?', 'c4i': '!', 'c49': '9'}


def _sprite(cls):
    if cls in SPECIAL:
        return SPECIAL[cls]
    row, ch = cls[1], cls[2]
    if row in ('2', '3', '5') and ch.isalpha():
        return ch
    if row == '4' and ch.isdigit():
        return ch
    return ''


def text_of(html):
    html = re.sub(r'<div class="(c[2345][0-9a-z])"></div>', lambda m: _sprite(m.group(1)), html or '')
    html = re.sub(r'<script.*?</script>', ' ', html, flags=re.S)
    html = re.sub(r'<style.*?</style>', ' ', html, flags=re.S)
    html = re.sub(r'<input[^>]*type="hidden"[^>]*>', ' ', html)
    t = re.sub(r'<[^>]+>', ' ', html)
    return re.sub(r'\s+', ' ', t).strip()


def strip_tags(h):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', h or '')).strip()


# ---------- RiddleMaster 小马验证 ----------
RIDDLE_CODES = {'ts': 'Twilight Sparkle', 'ra': 'Rarity', 'fs': 'Fluttershy',
                'rd': 'Rainbow Dash', 'pp': 'Pinkie Pie', 'aj': 'Applejack'}


def is_riddle(html):
    return 'id="riddleform"' in (html or '')


def _ask_vlm_riddle(img_bytes):
    """把验证图发到视觉模型（magpie），返回 ['ts', ...]；未启用或失败返回 []"""
    cfg = CFG.get('riddle') or {}
    if not cfg.get('enabled'):
        return []
    import base64
    b64 = base64.b64encode(img_bytes).decode()
    prompt = ("This is a HentaiVerse RiddleMaster puzzle image with 1-3 My Little Pony characters "
              "(blurred / noisy, possibly repeated). Which of these are visible? "
              "ts=Twilight Sparkle (purple), ra=Rarity (white, purple mane), fs=Fluttershy (yellow, pink mane), "
              "rd=Rainbow Dash (blue, rainbow mane), pp=Pinkie Pie (pink), aj=Applejack (orange, blonde mane). "
              "Answer with a JSON array of codes only, e.g. [\"rd\",\"pp\"]. "
              "Only include characters you can actually see.")
    body = {'model': cfg.get('model'), 'temperature': 0, 'max_tokens': 40,
            'messages': [{'role': 'user', 'content': [
                {'type': 'text', 'text': prompt},
                {'type': 'image_url', 'image_url': {'url': 'data:image/jpeg;base64,' + b64}}]}]}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request((cfg.get('base_url') or '').rstrip('/') + '/chat/completions',
                                 data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json',
                                          'Authorization': 'Bearer ' + (cfg.get('api_key') or '')})
    resp = json.loads(opener.open(req, timeout=45).read().decode('utf-8', 'replace'))
    msg = (resp.get('choices') or [{}])[0].get('message', {}).get('content') or ''
    codes = []
    for c in re.findall(r'\b(ts|ra|fs|rd|pp|aj)\b', msg.lower()):
        if c not in codes:
            codes.append(c)
    return codes


def solve_riddle(html, path='/'):
    """取验证图 → 视觉模型识别 → 提交表单，返回提交后的页面（失败返回 None）"""
    try:
        m = re.search(r'<div id="riddleimage">\s*<img src="([^"]+)"', html)
        if not m:
            log('小马验证：找不到图片地址')
            return None
        url = m.group(1)
        if url.startswith('/'):
            url = BASE + url
        img = _bot.req_bytes(url)
        codes = []
        try:
            codes = _ask_vlm_riddle(img)
        except Exception as e:
            log('小马验证：视觉模型失败 %s' % str(e)[:80])
        log('小马验证：作答 %s' % (','.join(codes) if codes else '（空）'))
        form = [('riddleanswer[]', c) for c in codes]
        form.append(('riddlesubmit', 'Submit Answer'))
        return _bot.req(path, method='POST', form=form, _riddle=False)
    except Exception as e:
        log('小马验证处理失败: %s' % str(e)[:80])
        return None


# ---------- 消息推送（通用 webhook：POST JSON {title,text,message}） ----------
def _kfmt(n):
    try:
        return '{:,}'.format(int(n))
    except Exception:
        return str(n)


def _scrub(s):
    """推送前脱敏：去掉 cookie 值、apikey、uid、IP、邮箱、路径等可能是个人信息的内容"""
    if not isinstance(s, str):
        s = str(s)
    s = re.sub(r'(?i)(apikey|api_key|token|key|password|pass|auth)=([^&\s"\']+)', r'\1=***', s)
    s = re.sub(r'(?i)(uid|ipb_member_id|ipb_session_id|ipb_pass_hash|sk|cf_clearance)=([^;\s&"\']+)', r'\1=***', s)
    s = re.sub(r'\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b', '***', s)
    s = re.sub(r'[\w.+-]+@[\w-]+\.[\w.]+', '***', s)
    s = re.sub(r'\bsk-[A-Za-z0-9_-]+', '***', s)
    s = re.sub(r'dckr_pat_[A-Za-z0-9_-]+', '***', s)
    # 配置里的敏感值整段替换
    try:
        cookies = [CFG.get('eh_cookie') or '']
        for _a in (CFG.get('accounts') or []):
            if isinstance(_a, dict):
                cookies.append(_a.get('cookie') or '')
        for c in cookies:
            for part in c.split(';'):
                if '=' in part:
                    v = part.split('=', 1)[1].strip()
                    if len(v) >= 8 and v in s:
                        s = s.replace(v, '***')
        for v in ((CFG.get('riddle') or {}).get('api_key') or '', (CFG.get('notify') or {}).get('webhook_url') or ''):
            if v and len(v) >= 8 and v in s:
                s = s.replace(v, '***')
    except Exception:
        pass
    return s


def notify(title, text):
    cfg = CFG.get('notify') or {}
    url = (cfg.get('webhook_url') or '').strip()
    if not cfg.get('enabled') or not url:
        return False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        title = _scrub(title)
        text = _scrub(text)
        body = json.dumps({'title': title, 'text': text, 'message': text}).encode('utf-8')
        req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'})
        opener.open(req, timeout=20).read()
        log('已推送通知：%s' % title)
        return True
    except Exception as e:
        log('推送失败: %s' % str(e)[:80])
        return False


def send_event(text):
    """事件推送：升级 / 难度变化 / 竞技场清完（走同一个 webhook）"""
    cfg = CFG.get('notify') or {}
    if not cfg.get('enabled'):
        return
    notify((cfg.get('title') or 'HentaiVerse') + ' 事件', text)


def send_report(world='main', error=None, force=False, reason=None):
    cfg = CFG.get('notify') or {}
    if not cfg.get('enabled'):
        return
    today = time.strftime('%Y-%m-%d')
    if not force and not error and not reason and _totals.get('last_report_day') == today:
        log('今日战报已推送过，本轮不再重复推送')
        return
    _roll_drops()
    w = _state['worlds'].get(world) or {}
    try:
        st = fetch_status() or {}
    except Exception:
        st = {}
    if st.get('in_battle'):
        for _k in ('level', 'difficulty', 'stamina', 'credits', 'exp', 'tokens', 'ap'):
            v = _state['stats'].get(_k)
            if v is not None and st.get(_k) is None:
                st[_k] = v
    st = {k: v for k, v in st.items() if v is not None}
    if st.get('credits') is not None:
        _ledger(st)
    lvl = st.get('level') or _state['stats'].get('level')
    diff = st.get('difficulty') or _state['stats'].get('difficulty')
    diff = DIFF_NAMES.get(diff, diff) if isinstance(diff, int) else diff
    stamina = st.get('stamina')
    cr = st.get('credits')
    tokens = st.get('tokens')
    exp = st.get('exp')
    ap = st.get('ap')
    # 今日掉落（按种类）
    items = _drops.get('items') or {}
    top = sorted(items.items(), key=lambda kv: kv[1].get('count', 0), reverse=True)[:8]
    drop_txt = '、'.join('%s×%d' % (k, v.get('count', 0)) for k, v in top) or '无'
    lines = []
    lines.append('等级 %s%s ｜ 难度 %s ｜ 体力 %s ｜ 角色 CR %s' % (
        lvl if lvl is not None else '-',
        '（升级）' if _totals.get('last_level') and lvl and lvl != _totals['last_level'] else '',
        diff if diff else '-', stamina if stamina is not None else '-',
        _kfmt(cr) if cr is not None else '-'))
    lines.append('本轮：胜 %d 负 %d ｜ CR +%s ｜ EXP +%s ｜ 掉落 %d 件' % (
        _cycle['wins'], _cycle['losses'], _kfmt(_cycle['cr']), _kfmt(_cycle['exp']), _cycle['drops']))
    if _cycle.get('arena_total'):
        lines.append('竞技场：可打 %d 场 ｜ 已打 %d ｜ 剩 %d ｜ 胜 %d 负 %d' % (
            _cycle.get('arena_total') or 0, _cycle.get('arena_played') or 0,
            _cycle.get('arena_left') or 0, _cycle.get('arena_w') or 0, _cycle.get('arena_l') or 0))
    else:
        lines.append('竞技场：今日无可打 / 已打完')
    if _cycle.get('gf_runs'):
        _dn = max(1, _cycle.get('gf_losses') or 0)
        _gavg = (_cycle.get('gf_rounds_sum') or 0) / _dn
        lines.append('压榨界：%d 场（胜 %d 负 %d）｜ 平均死亡回合 %.0f（%d~%d）｜ 难度 %s' % (
            _cycle['gf_runs'], _cycle.get('gf_wins') or 0, _cycle.get('gf_losses') or 0,
            _gavg, _cycle.get('gf_rounds_min') or 0, _cycle.get('gf_rounds_max') or 0,
            _state['stats'].get('difficulty') or '-'))
    else:
        lines.append('压榨界：本轮未打')
    lines.append('今日：CR +%s ｜ EXP +%s ｜ 掉落 %s 件' % (
        _kfmt(_drops.get('credits', 0)), _kfmt(_drops.get('exp', 0)),
        _kfmt(sum(v.get('count', 0) for v in items.values()))))
    lines.append('今日掉落：%s' % drop_txt)
    rate = (fetch_gp_rate() or {}).get('avg')
    if rate:
        def _gp(c):
            try:
                v = float(c or 0) * 1000.0 / rate
            except Exception:
                return '-'
            return ('%.1f kGP' % (v / 1000.0)) if v >= 1000 else ('%d GP' % int(v))
        lines.append('GP 估算（1kGP=%s CR）：今日获得可换 %s ｜ 当前余额可换 %s ｜ 累计获得可换 %s' % (
            rate, _gp(_drops.get('credits', 0)), _gp(cr), _gp(_totals.get('credits', 0))))
    lines.append('累计：CR +%s ｜ EXP +%s ｜ 掉落 %s 件 ｜ 胜负 %d/%d ｜ 跑 %d 轮（自 %s）' % (
        _kfmt(_totals.get('credits', 0)), _kfmt(_totals.get('exp', 0)), _kfmt(_totals.get('items', 0)),
        _totals.get('wins', 0), _totals.get('losses', 0), _totals.get('cycles', 0), _totals.get('since') or '-'))
    sc = _totals.get('start_credits')
    if sc is not None and cr is not None:
        net = cr - sc
        lines.append('净变化：%s（起始 %s → 现在 %s ｜ 累计花费 %s ｜ 统计外收入 %s）' % (
            ('+' if net >= 0 else '') + _kfmt(net), _kfmt(sc), _kfmt(cr),
            _kfmt(_totals.get('spent', 0)), _kfmt(_totals.get('other_credits', 0))))
    extra = []
    if tokens is not None:
        extra.append('鲜血令牌 %s' % tokens)
    if exp is not None:
        extra.append('可用经验 %s' % _kfmt(exp))
    if _cycle['diff']:
        extra.append('难度变化 %s' % _cycle['diff'])
    if w.get('status'):
        extra.append('结束状态 %s' % w.get('status'))
    if extra:
        lines.append('｜ '.join([x for x in extra if x]))
    if reason:
        lines.insert(0, '⏹ 停机原因：%s' % reason)
    if error:
        lines.insert(0, '❌ 本轮出错：%s' % error)
    title = (cfg.get('title') or 'HentaiVerse') + (' 出错' if error else (' 停机战报' if reason else ' 每日战报'))
    notify(title, chr(10).join(lines))
    _totals['last_level'] = lvl or _totals.get('last_level', 0)
    _totals['last_report_day'] = today
    save_totals()


# ---------- 机器人 ----------
class Bot:
    """纯 HTTP 客户端（urllib + cookie 头 + 代理），不依赖 Playwright 的 greenlet/线程约束"""

    def __init__(self, cookie=''):
        self.opener = None
        self.ck = ''
        self.cookie = cookie
        self._last = 0.0

    def ensure(self):
        if self.opener is not None:
            return
        jar = {}
        for part in (self.cookie or CFG.get('eh_cookie') or '').split(';'):
            if '=' in part:
                k, v = part.strip().split('=', 1)
                if k:
                    jar[k] = v
        self.ck = '; '.join(f'{k}={v}' for k, v in jar.items())
        handlers = []
        if CFG.get('proxy'):
            handlers.append(urllib.request.ProxyHandler({'http': CFG['proxy'], 'https': CFG['proxy']}))
        self.opener = urllib.request.build_opener(*handlers)

    def req(self, path, method='GET', form=None, json_body=None, timeout=40, _riddle=True):
        self.ensure()
        gap = time.time() - self._last
        if gap < DELAY:
            time.sleep(DELAY - gap)
        self._last = time.time()
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Cookie': self.ck,
            'Accept': 'text/html,application/json;q=0.9,*/*;q=0.8',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        }
        data = None
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers['Content-Type'] = 'application/json'
        elif form is not None:
            data = urllib.parse.urlencode(form, doseq=True).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
        r = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        try:
            html = self.opener.open(r, timeout=timeout).read().decode('utf-8', 'replace')
        except Exception as e:
            return 'ERR:' + str(e)
        if _riddle and 'id="riddleform"' in html:
            sol = solve_riddle(html, path)
            if sol is not None:
                return sol
        return html

    def req_bytes(self, url, timeout=30):
        self.ensure()
        r = urllib.request.Request(url, headers={
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'Cookie': self.ck, 'Referer': BASE + '/'})
        return self.opener.open(r, timeout=timeout).read()

    def close(self):
        self.opener = None


_bot = Bot()


ATTRS = ['str', 'dex', 'agi', 'end', 'int', 'wis']


def extract_num(html, elem_id):
    m = re.search(r'id="%s"[^>]*>(.{0,600})' % elem_id, html or '', re.S)
    if not m:
        return None
    t = text_of(m.group(1))
    mm = re.search(r'([\d,]+)', t)
    return int(mm.group(1).replace(',', '')) if mm else None


def do_attr():
    """有可用经验就加属性点（每次提交 1 点，优先 str/end/dex/agi）"""
    try:
        order = ['str', 'end', 'dex', 'agi', 'wis', 'int']
        added = 0
        for _ in range(40):
            html = _bot.req('/?s=Character&ss=ch')
            rem = extract_num(html, 'remaining_exp')
            costs = {a: extract_num(html, a + '_left') for a in ATTRS}
            costs = {a: c for a, c in costs.items() if c}
            if not rem or not costs:
                break
            pick = next((a for a in order if a in costs and rem >= costs[a]), None)
            if not pick:
                break
            form = {'attr_apply': '1'}
            for a in ATTRS:
                form[a + '_delta'] = '1' if a == pick else '0'
            _bot.req('/?s=Character&ss=ch', method='POST', form=form)
            added += 1
        if added:
            log('加点完成：%d 点' % added)
        else:
            log('加点：经验不足或已到上限')
    except Exception as e:
        log('加点失败: %s' % e)


SCRAP_IDS = {'Leather Armor': 60052, 'Plate Armor': 60053, 'Chain Armor': 60053,
             'Cloth Armor': 60051, 'Wood': 60054}
SCRAP_NAMES = {60051: 'Scrap Cloth', 60052: 'Scrap Leather', 60053: 'Scrap Metal', 60054: 'Scrap Wood'}


def buy_item(item_id, count, flt='ma'):
    """在 Item Shop 买 count 个 item_id（select_mode=shop_pane）"""
    try:
        url = '/?s=Bazaar&ss=is&filter=%s' % flt
        html = _bot.req(url)
        tok = re.search(r'name="storetoken"[^>]*value="([^"]*)"', html)
        if not tok:
            log('购买：没找到 storetoken')
            return False
        form = {'storetoken': tok.group(1), 'select_mode': 'shop_pane',
                'select_item': str(item_id), 'select_count': str(count)}
        _bot.req(url, method='POST', form=form)
        return True
    except Exception as e:
        log('购买失败: %s' % e)
        return False


def do_repair():
    """修理已装备的损坏装备。页面 eqitems 有每件所需 scrap 数、itemdata 有库存：
    只按缺口买（100 CR/个）；余额扣除保留线 cr_floor（默认 200）后不够就只修买得起的件，避免把 CR 花光"""
    try:
        if not _state['options'].get('auto_repair', True):
            return
        url = '/?s=Bazaar&ss=am&screen=repair&filter=equipped'
        html = _bot.req(url)
        tok = re.search(r'name="postoken"[^>]*value="([^"]*)"', html)
        if not tok:
            return
        eqitems = {}
        m_eq = re.search(r'eqitems\s*=\s*(\{.*?\});', html, re.S)
        if m_eq:
            try:
                eqitems = json.loads(m_eq.group(1))
            except Exception:
                eqitems = {}
        itemdata = {}
        m_it = re.search(r'itemdata\s*=\s*(\{.*?\});', html, re.S)
        if m_it:
            try:
                itemdata = json.loads(m_it.group(1))
            except Exception:
                itemdata = {}
        all_ids = sorted(eqitems.keys())
        if not all_ids:
            return
        # 只修品质 >= repair_min_q 的装备；可选只修稀有档（Phase/Shade/Power）
        rq = _repair_min_q()
        ro = _repair_rare_only()
        ids, _skip, _skipr = [], [], []
        for i in all_ids:
            _t = ((eqitems.get(i) or {}).get('t') or '').strip()
            _q = QUALITY.get(_t.split(' ')[0], 0) if _t else 0
            if _q < rq:
                _skip.append(i)
                continue
            if ro and not any(w in RARE_ARMOR_TIERS for w in _t.lower().split()):
                _skipr.append(i)
                continue
            ids.append(i)
        if _skip:
            log('修理：跳过 %d 件品质低于「%s」不修（%s）' % (
                len(_skip), QUALITY_ZH.get(rq, rq),
                '、'.join(((eqitems.get(i) or {}).get('t') or '?') for i in _skip)[:60]))
        if _skipr:
            log('修理：跳过 %d 件非稀有档不修（%s）' % (
                len(_skipr), '、'.join(((eqitems.get(i) or {}).get('t') or '?') for i in _skipr)[:60]))
        if not ids:
            return
        have = {k: int((v or {}).get('c', 0) or 0) for k, v in itemdata.items()}

        def _need_of(sub):
            agg = {}
            for i in sub:
                for k, v in (((eqitems.get(i) or {}).get('m')) or {}).items():
                    agg[k] = agg.get(k, 0) + int(v)
            return agg

        def _cost_of(sub):
            agg = _need_of(sub)
            return sum(max(0, v - have.get(k, 0)) * 100 for k, v in agg.items())

        cr = _state['stats'].get('credits') or 0
        budget = _spend_budget()
        sel = ids
        if _cost_of(sel) > budget:
            keep = []
            for i in sel:
                if _cost_of(keep + [i]) <= budget:
                    keep.append(i)
            if not keep:
                log('修理：缺料且今日可花额度 %d 不够（今日已赚 %d / 已花 %d；余额 %d，保留线 %d），跳过修理' % (
                    budget, _drops.get('credits', 0) or 0,
                    (_totals.get('day_spent', 0) if _totals.get('day_spent_date') == time.strftime('%Y-%m-%d') else 0),
                    cr, _cr_floor()))
                return
            log('修理：今日可花 %d 有限，只修 %d/%d 件' % (budget, len(keep), len(ids)))
            sel = keep
        agg = _need_of(sel)
        deficit = {k: agg[k] - have.get(k, 0) for k in agg if agg[k] > have.get(k, 0)}
        if deficit:
            for k, n in deficit.items():
                buy_item(int(k), n)
            log('修理：按缺口买 %s（%d CR）' % (
                '、'.join('%s×%d' % (SCRAP_NAMES.get(int(k), k), n) for k, n in deficit.items()),
                sum(deficit.values()) * 100))
            time.sleep(0.5)
            html = _bot.req(url)
            tok = re.search(r'name="postoken"[^>]*value="([^"]*)"', html)
            if not tok:
                return
        resp = _bot.req(url, method='POST',
                        form={'postoken': tok.group(1), 'replace_charms': 'on', 'eqids[]': sel})
        if 'enough materials' in text_of(resp).lower():
            log('修理：材料仍不足（购买的 scrap 可能没到）')
        else:
            log('修理：修好 %d 件' % len(sel))
    except Exception as e:
        log('修理失败: %s' % e)

DIFF_NAMES = {1: 'normal', 2: 'hard', 3: 'nightmare', 4: 'hell', 5: 'nintendo', 6: 'iwbth', 7: 'pfudor'}
QUALITY = {'Crude': 1, 'Fair': 2, 'Average': 3, 'Superior': 4, 'Exquisite': 5,
           'Magnificent': 6, 'Legendary': 7, 'Peerless': 8}


def _form_pairs(html):
    """把页面里除 recoverform 外的所有表单控件序列化成 (name,value) 列表"""
    h = re.sub(r'<form id="recoverform".*?</form>', '', html or '', flags=re.S)
    pairs = []
    for m in re.finditer(r'<input([^>]*)>', h):
        a = m.group(1)
        nm = re.search(r'name="([^"]*)"', a)
        if not nm:
            continue
        typ_s = re.search(r'type="([^"]*)"', a)
        typ = typ_s.group(1) if typ_s else 'text'
        if typ in ('submit', 'button', 'image', 'reset'):
            val = re.search(r'value="([^"]*)"', a)
            if typ == 'submit' and val:
                pairs.append((nm.group(1), val.group(1)))
            continue
        if typ in ('checkbox', 'radio') and 'checked' not in a:
            continue
        val = re.search(r'value="([^"]*)"', a)
        if val:
            v = val.group(1)
        else:
            v = 'on' if typ == 'checkbox' else ''
        pairs.append((nm.group(1), v))
    for m in re.finditer(r'<select([^>]*)>(.*?)</select>', h, flags=re.S):
        nm = re.search(r'name="([^"]*)"', m.group(1))
        if not nm:
            continue
        sel = None
        chosen = re.search(r'<option[^>]*selected[^>]*value="([^"]*)"', m.group(2))
        if chosen:
            sel = chosen.group(1)
        else:
            first = re.search(r'<option[^>]*value="([^"]*)"', m.group(2))
            if first:
                sel = first.group(1)
        if sel is not None:
            pairs.append((nm.group(1), sel))
    return pairs


_low_warn = {'level': None}


def _avail_difficulties(html):
    return sorted({int(v) for v in re.findall(r'name="difflevel"\s+value="(\d+)"', html or '')})


def get_difficulty():
    """返回当前难度数字（1..7），从设置页 difflevel 单选读"""
    html = _bot.req('/?s=Character&ss=se')
    m = re.search(r'<input[^>]*name="difflevel"[^>]*value="(\d+)"[^>]*checked', html)
    if m:
        return int(m.group(1))
    t = text_of(html)
    mm = re.search(r'(normal|hard|nightmare|hell|nintendo|iwbth|pfudor)\s+lv\.', t, re.I)
    if mm:
        for k, v in DIFF_NAMES.items():
            if v == mm.group(1).lower():
                return k
    return None


def set_difficulty(n):
    url = '/?s=Character&ss=se'
    html = _bot.req(url)
    pairs = [(k, v) for k, v in _form_pairs(html) if k != 'difflevel']
    pairs.append(('difflevel', str(n)))
    _bot.req(url, method='POST', form=pairs)
    _state['stats']['difficulty'] = DIFF_NAMES.get(n, n)
    log('难度切换到 %s（difflevel=%s）' % (DIFF_NAMES.get(n, n), n))


def maybe_raise_difficulty():
    """打赢一整场战斗就把难度往上一档（封顶为本等级可选的最高档）"""
    try:
        html = _bot.req('/?s=Character&ss=se')
        cur = get_difficulty()
        avail = _avail_difficulties(html)
        if cur is None or not avail:
            return
        if cur >= max(avail):
            log('难度已是本等级上限 %s' % DIFF_NAMES.get(cur, cur))
            return
        nxt = min(a for a in avail if a > cur)
        set_difficulty(nxt)
        _totals['arena_diff'] = nxt
        _cycle['diff'] = '%s→%s' % (DIFF_NAMES.get(cur, cur), DIFF_NAMES.get(nxt, nxt))
    except Exception as e:
        log('升难度失败: %s' % e)


def maybe_lower_difficulty():
    """打输了就降一档，避免一直耗在打不过的难度上；返回是否真的降了"""
    try:
        html = _bot.req('/?s=Character&ss=se')
        cur = get_difficulty()
        avail = _avail_difficulties(html)
        if cur is None or not avail:
            return False
        lower = [a for a in avail if a < cur]
        if not lower:
            if _low_warn['level'] != cur:
                log('难度已是最低 %s' % DIFF_NAMES.get(cur, cur))
                _low_warn['level'] = cur
            return False
        set_difficulty(max(lower))
        _totals['arena_diff'] = max(lower)
        _cycle['diff'] = '%s→%s' % (DIFF_NAMES.get(cur, cur), DIFF_NAMES.get(max(lower), max(lower)))
        _low_warn['level'] = None
        return True
    except Exception as e:
        log('降难度失败: %s' % e)
        return False


DIFF_MULT = {'normal': 1, 'hard': 2, 'nightmare': 3, 'hell': 5, 'nintendo': 10, 'iwbth': 15, 'pfudor': 20}


def _diff_num_of_name(nm):
    nm = (nm or '').lower()
    for k, v in DIFF_NAMES.items():
        if v == nm:
            return k
    return None


def _grind_avg(diff_num):
    st = (_totals.get('gf_stats') or {}).get(DIFF_NAMES.get(diff_num, '')) or {}
    n = st.get('n') or 0
    return (st.get('sum') or 0) / n if n else None


def _record_grind_diff(rounds):
    """记一场压榨界的 (难度, 死亡回合)，用于 回合×EXP倍率 评分"""
    nm = (_state['stats'].get('difficulty') or '').lower()
    if nm not in DIFF_MULT or not rounds:
        return
    gs = _totals.get('gf_stats')
    if not isinstance(gs, dict):
        gs = {}
        _totals['gf_stats'] = gs
    s = gs.get(nm) or {'n': 0, 'sum': 0}
    s['n'] = (s.get('n') or 0) + 1
    s['sum'] = (s.get('sum') or 0) + int(rounds)
    gs[nm] = s


def _ensure_arena_difficulty():
    """竞技场开打前切回「竞技场档」（能打赢的那档，由竞技场胜负维护）"""
    try:
        ad = _totals.get('arena_diff')
        cur = get_difficulty()
        if ad and cur and cur != ad:
            set_difficulty(ad)
    except Exception as e:
        log('切竞技场难度失败: %s' % str(e)[:80])


def _ensure_grind_difficulty():
    """压榨界开打前切到「压榨界最优档」：评分 = 平均死亡回合 × EXP倍率；没测过的档先各试一次"""
    try:
        html = _bot.req('/?s=Character&ss=se')
        avail = _avail_difficulties(html)
        cur = get_difficulty()
        if not avail:
            return
        gs = _totals.get('gf_stats') or {}
        scored = []
        untested = []
        for num in avail:
            nm = DIFF_NAMES.get(num, '')
            st = gs.get(nm) or {}
            if st.get('n'):
                scored.append((num, (st.get('sum') or 0) / st['n'] * DIFF_MULT.get(nm, 1)))
            else:
                untested.append(num)
        target = None
        if scored:
            best_num, best_sc = max(scored, key=lambda x: x[1])
            higher = [u for u in untested if DIFF_MULT.get(DIFF_NAMES.get(u, ''), 1) > DIFF_MULT.get(DIFF_NAMES.get(best_num, ''), 1)]
            if higher:
                target = min(higher)
                log('压榨界难度探索：试 %s（当前最优 %s 评分 %.0f = %.0f回合×%d）' % (
                    DIFF_NAMES.get(target), DIFF_NAMES.get(best_num), best_sc,
                    best_sc / max(1, DIFF_MULT.get(DIFF_NAMES.get(best_num, ''), 1)), DIFF_MULT.get(DIFF_NAMES.get(best_num, ''), 1)))
            else:
                target = best_num
        elif untested:
            target = min(untested)
        if target and cur and target != cur:
            set_difficulty(target)
    except Exception as e:
        log('切压榨界难度失败: %s' % str(e)[:80])


ARMOR_SLOTS = {11: 'body', 12: 'legs', 13: 'helmet', 14: 'hands', 15: 'feet'}
HEAVY_ARMOR = ('plate', 'chain', 'reactive', 'power')
LIGHT_ARMOR = ('leather', 'drakehide', 'kevlar', 'shade')
CLOTH_ARMOR = ('cotton', 'gossamer', 'ironsilk', 'phase')
ONE_HAND = ('shortsword', 'dagger', 'axe', 'wakizashi', 'rapier', 'club')
SHIELD_TYPES = ('buckler', 'kite shield', 'tower shield', 'force shield')


def _slot_pref(slot, type_label):
    """槽位偏好：重甲 3 > 轻甲 2 > 布甲 1；主手单手武器 3、副手盾 3"""
    t = (type_label or '').lower()
    if slot == 1:
        return 3 if any(k in t for k in ONE_HAND) else 1
    if slot == 2:
        return 3 if any(k in t for k in SHIELD_TYPES) else 1
    if any(k in t for k in HEAVY_ARMOR):
        return 3
    if any(k in t for k in LIGHT_ARMOR):
        return 2
    if any(k in t for k in CLOTH_ARMOR):
        return 1
    return 0


def _armor_tier(it):
    """防具档位（按获取难度，朋友「正经人」口径）：
    杀戮-动力甲 > 杀戮-重甲 > 动力甲 > 重甲(板/链/反应) > 轻甲 > 布甲"""
    txt = ((it.get('text') or '') + ' ' + (it.get('type') or '')).lower()
    tp = (it.get('type') or '').lower()
    slaughter = ('slaughter' in txt) or ('杀戮' in txt)
    power = 'power' in tp
    heavy = any(k in tp for k in HEAVY_ARMOR)
    if slaughter and power:
        return 5
    if slaughter and heavy:
        return 4
    if power:
        return 3
    if heavy:
        return 2
    if any(k in tp for k in LIGHT_ARMOR):
        return 1
    return 0


def _equip_key(slot, it):
    """换装排序键：先把「能用」放前面（❌=broken 排最后）→ 品质优先（上等 > 中等，谁好用谁）
    → 同品质才比防具档位 _armor_tier / 槽位偏好"""
    q = it.get('quality') or 0
    p = _slot_pref(slot, it.get('type') or '')
    usable = 0 if it.get('broken') else 1
    if slot in (1, 2):
        return (usable, q, p)
    return (usable, q, _armor_tier(it), p)


def _slot_items(html):
    """解析装备槽页面：返回 (候选项列表, 当前装备id, 当前耐久%)"""
    items = []
    cur_type = ''
    for tr in re.findall(r'<tr[^>]*>.*?</tr>', html, re.S):
        if 'eqtplabel' in tr:
            m = re.search(r'<td>(.*?)</td>', tr, re.S)
            cur_type = strip_tags(m.group(1)) if m else ''
            continue
        m = re.search(r'name="eqids\[\]"[^>]*value="(\d+)"', tr)
        if not m:
            continue
        txt = strip_tags(tr)
        q = 0
        for name, rank in QUALITY.items():
            if name in txt:
                q = rank
        items.append({'id': m.group(1), 'type': cur_type, 'quality': q, 'text': txt[:60],
                      'broken': ('❌' in txt) or ('❌' in tr)})
    mcur = re.search(r'showequipped_eqid\s*=\s*(\d+)', html)
    cur = mcur.group(1) if mcur else None
    mcond = re.search(r'Condition:\s*(\d+)%', html)
    cond = int(mcond.group(1)) if mcond else None
    return items, cur, cond


QUALITY_NAME = {v: k for k, v in QUALITY.items()}
QUALITY_ZH = {1: '粗糙', 2: '普通', 3: '中等', 4: '上等', 5: '精良', 6: '史诗', 7: '传奇', 8: '无双'}


def _zclean(x):
    """去掉 Wiki 词典译名里的装饰符/注释括号（⚔️短剑(单) → 短剑）"""
    x = re.sub(r'[\(（][^\)）]*[\)）]', '', str(x or ''))
    x = re.sub(r'[*✧☆✪☯𖣔]', '', x)
    x = re.sub(r'[^\u4e00-\u9fffA-Za-z0-9+\- ]', '', x)
    return re.sub(r'\s+', ' ', x).strip()
TYPE_ZH = {'plate armor': '板甲', 'chain armor': '锁甲', 'leather armor': '皮甲', 'cloth armor': '布甲',
           'shortsword': '短剑', 'dagger': '匕首', 'axe': '斧', 'club': '棍棒', 'rapier': '细剑',
           'wakizashi': '胁差', 'staff': '法杖', 'shield': '盾牌', 'buckler': '小圆盾',
           'kite shield': '鸢盾', 'tower shield': '塔盾', 'force shield': '力场盾'}


def _type_zh(tp):
    t = (tp or '').lower()
    z = _zclean(ZH_NAMES.get(tp or '')) if (tp or '') in ZH_NAMES else ''
    z = z or TYPE_ZH.get(t)
    if not z and 'armor' in t:
        if any(k in t for k in CLOTH_ARMOR):
            z = '布甲'
        elif any(k in t for k in LIGHT_ARMOR):
            z = '轻甲'
        elif any(k in t for k in HEAVY_ARMOR):
            z = '重甲'
        else:
            z = '护甲'
    return z or ''


def _qname_zh(it):
    q = it.get('quality') or 0
    return QUALITY_ZH.get(q, '')


ITEM_Q_ZH = {'Crude': '劣质', 'Fair': '尚可', 'Average': '普通', 'Superior': '优良', 'Exquisite': '精良',
             'Magnificent': '华丽', 'Legendary': '传说', 'Peerless': '无双', 'Ultimate': '究极'}
ITEM_ARMOR_ZH = {'Plate': '板甲', 'Chain': '锁甲', 'Leather': '皮甲', 'Kevlar': '凯夫拉甲', 'Drakehide': '龙皮甲',
                 'Shade': '暗影甲', 'Power': '力量甲', 'Reactive': '反应甲', 'Phase': '相位甲',
                 'Cotton': '棉布甲', 'Gossamer': '薄纱甲', 'Ironsilk': '铁丝甲'}
ITEM_PIECE_ZH = {'Cuirass': '胸甲', 'Breastplate': '胸甲', 'Robe': '长袍', 'Robes': '长袍', 'Leggings': '护腿',
                 'Greaves': '护胫', 'Helmet': '头盔', 'Gauntlets': '护手', 'Gloves': '手套',
                 'Sabatons': '战靴', 'Boots': '靴子', 'Shield': '盾', 'Buckler': '小圆盾',
                 'Kite': '鸢盾', 'Tower': '塔盾', 'Force': '力场盾'}
ITEM_WEAPON_ZH = {'Shortsword': '短剑', 'Longsword': '长剑', 'Sword': '剑', 'Axe': '战斧', 'Club': '棍棒',
                  'Rapier': '细剑', 'Wakizashi': '胁差', 'Dagger': '匕首', 'Staff': '法杖'}
ITEM_SUFFIX_ZH = {'Focus': '专注', 'Protection': '防护', 'Negation': '抵消', 'Warding': '守护',
                  'Dampening': '抑制', 'Thrice-blessed': '三重祝福', 'Nimble': '灵巧',
                  'Thunder-charged': '蓄雷', 'Storm-charged': '蓄雷', 'Thunder-child': '雷之子', 'Flame-child': '炎之子', 'Frost-child': '冰之子', 'the': '', 'of': '', 'Dexterity': '敏捷',
                  'Slaughter': '屠杀', 'Balance': '均衡', 'Breeze': '微风', 'Frost': '冰霜',
                  'Flame': '烈焰', 'Lightning': '闪电', 'the Thunder': '雷霆', 'the Flame': '烈焰',
                  'the Frost': '冰霜'}


def _item_zh(nm):
    """装备名中文：优先用 items_zh.json（Wiki 口径，和参考脚本同一份词典）——
    品质词直接查词典（Crude 粗糙 / Fair 普通 / Average 中等 / Superior 上等 …），
    底材按词拼（板甲+胸甲），后缀整段查（of Protection → 保护）；
    词典里没有的才退回本地小词表；还是翻不出就返回空（界面只显示英文）"""
    try:
        s0 = nm or ''
        m = re.search(r'[A-Za-z]', s0)
        if not m:
            return ''
        s1 = s0[m.start():].strip()
        suf_raw = ''
        mm = re.search(r'\s+(of\s+.+)$', s1)
        if mm:
            suf_raw = mm.group(1).strip()
            s1 = s1[:mm.start()].strip()
        toks = s1.split()
        if not toks:
            return ''
        qw = toks[0]
        qz = _zclean(ZH_NAMES.get(qw) or QUALITY_ZH.get(QUALITY.get(qw, 0), '') or ITEM_Q_ZH.get(qw, ''))
        rest = toks[1:]
        bz = ''
        if rest and ' '.join(rest) in ZH_NAMES:
            bz = _zclean(ZH_NAMES[' '.join(rest)])
        else:
            for w in rest:
                w = w.strip(',')
                z = ZH_NAMES.get(w) or ITEM_ARMOR_ZH.get(w) or ITEM_PIECE_ZH.get(w) or ITEM_WEAPON_ZH.get(w)
                if not z:
                    bz = ''
                    break
                bz += _zclean(z)
        sz = ''
        if suf_raw:
            v = ZH_NAMES.get(suf_raw) or ZH_NAMES.get('of ' + suf_raw[3:])
            if v:
                sz = _zclean(v)
            else:
                # 逐词拼后缀（本地词表兜底）
                parts = []
                ok = True
                for w in suf_raw.split()[1:]:
                    z = ZH_NAMES.get(w) or ITEM_SUFFIX_ZH.get(w)
                    if not z:
                        ok = False
                        break
                    parts.append(_zclean(z))
                sz = ''.join(parts) if ok else ''
        out = (qz or '') + (bz or '')
        if sz:
            out += '·' + sz
        return out or qz or ''
    except Exception:
        return ''


def _gear_row(slot, it, cond):
    """一件装备一行（建议由 _gear_rows_for_slot 填）；type/qname/name 英文原值，*_zh 中文"""
    tp = it.get('type') or ''
    q = it.get('quality') or 0
    nm = (it.get('text') or '').strip()[:80]
    return {'slot': slot, 'id': it.get('id'), 'name': nm, 'name_zh': _item_zh(nm), 'type': tp,
            'type_zh': _type_zh(tp), 'q': q, 'qname': QUALITY_NAME.get(q, '?'), 'qname_zh': _qname_zh(it),
            'cond': cond, 'advice': '', 'sell_filter': _sell_filter_for(tp)}


def _gear_rows_for_slot(slot, items, cur=None, cond=None):
    """同槽位内比较：保留好的那件；同槽 ≥2 件才把差的列为可清理（只有一件就别卖）"""
    eq_rows, spare_rows = [], []
    if not items:
        return eq_rows, spare_rows

    def _sc(it):
        return _equip_key(slot, it)

    scored = sorted(items, key=_sc, reverse=True)
    best = scored[0]
    curit = next((it for it in items if it['id'] == cur), None)
    if curit:
        r = _gear_row(slot, curit, cond)
        r['advice'] = '保留（同槽最好的一件）' if curit['id'] == best['id'] else '建议换装（同槽有更好的）'
        eq_rows.append(r)
    for it in scored:
        if curit and it['id'] == cur:
            continue
        r = _gear_row(slot, it, None)
        if not curit:
            r['advice'] = '建议装备（槽位空着）' if it['id'] == best['id'] else '备件'
        elif _sc(it) > _sc(curit):
            r['advice'] = '建议换装（比身上的好）'
        elif _sc(it) == _sc(curit):
            r['advice'] = '备件（与身上同级，留着）'
        else:
            r['advice'] = '可清理（同槽有更好的）'
        spare_rows.append(r)
    return eq_rows, spare_rows


def _sell_filter_for(tp):
    """Armory→Sell 的筛选标签（按装备类型）"""
    t = (tp or '').lower()
    if 'shield' in t or any(k in t for k in SHIELD_TYPES):
        return 'shield'
    if any(k in t for k in CLOTH_ARMOR):
        return 'armor_cloth'
    if any(k in t for k in LIGHT_ARMOR):
        return 'armor_light'
    if any(k in t for k in HEAVY_ARMOR):
        return 'armor_heavy'
    if 'staff' in t:
        return 'weapon_staff'
    if 'two' in t:
        return 'weapon_2handed'
    return 'weapon_1handed'


def _sell_prices(bot):
    """卖店（Armory→Sell）当前列表：返回 ({eqid: 售价C}, 参考价) —— 身上装备不在列表里，用参考价估算"""
    html = bot.req('/?s=Bazaar&ss=am&screen=sell&filter=new')
    m = re.search(r'eqitems=(\{.*?\});', html, re.S)
    d = {}
    if m:
        try:
            d = json.loads(m.group(1))
        except Exception:
            d = {}
    pm = {k: int((v or {}).get('c') or 0) for k, v in d.items()}
    vals = sorted(v for v in pm.values() if v > 20)
    ref = vals[len(vals) // 2] if vals else None
    return pm, ref


def _enrich_gear(rows, bot):
    """给装备行补 预计售价 + 卖店链接（点击直达 Armory→Sell 对应分类）"""
    try:
        pm, ref = _sell_prices(bot)
    except Exception:
        pm, ref = {}, None
    for r in rows:
        ex = pm.get(str(r.get('id')))
        r['price'] = ex if ex else ref
        r['exact'] = bool(ex)
        r['url'] = (BASE + '/?s=Bazaar&ss=am&screen=sell&filter=' + (r.get('sell_filter') or 'new'))
    return rows


def gear_snapshot(bot):
    """读全部装备：已装备 + 未装备（背包）两组，各带建议/售价/卖店链接"""
    eqhtml = bot.req('/?s=Character&ss=eq')
    slots = sorted(set(int(x) for x in re.findall(r'equip_slot=(\d+)', eqhtml)))
    eq, spare = [], []
    all_cur = {}
    for slot in slots:
        html = bot.req('/?s=Character&ss=eq&equip_slot=%d' % slot)
        items, cur, cond = _slot_items(html)
        if cur:
            all_cur[cur] = slot
        e, sp = _gear_rows_for_slot(slot, items, cur, cond)
        eq.extend(e)
        spare.extend(sp)
    spare = [r for r in spare if not (r.get('id') in all_cur and all_cur[r['id']] != r['slot'])]
    _enrich_gear(eq + spare, bot)
    return {'equipped': eq, 'spare': spare}


def auto_equip():
    """每槽位选「我有的最好的」（先按流派偏好 _slot_pref，再比品质），跨槽位统一排：
    先列候选 → 主手拿最高分 → 副手拿剩下最高分 → 逐槽 POST 换装（避免把好武器留在副手）
    """
    snap_eq, snap_sp = [], []
    changed = False
    try:
        eqhtml = _bot.req('/?s=Character&ss=eq')
        slots = sorted(set(int(x) for x in re.findall(r'equip_slot=(\d+)', eqhtml)))
        infos = []
        broke = set()
        all_cur = {}
        for slot in slots:
            url = '/?s=Character&ss=eq&equip_slot=%d' % slot
            html = _bot.req(url)
            tok = re.search(r'name="postoken"[^>]*value="([^"]*)"', html)
            if not tok:
                continue
            items, cur, cond = _slot_items(html)
            broke.update(it.get('id') for it in items if it.get('broken'))
            _e, _sp = _gear_rows_for_slot(slot, items, cur, cond)
            snap_eq.extend(_e)
            snap_sp.extend(_sp)
            if cur:
                all_cur[cur] = slot
            infos.append((slot, items, cur, cond, tok.group(1)))
        if all_cur:
            snap_sp = [r for r in snap_sp if not (r.get('id') in all_cur and all_cur[r['id']] != r['slot'])]
        if broke:
            _state['broken_ids'] = sorted(x for x in broke if x)
        taken = {}
        for slot, items, cur, cond, tok in infos:
            cands = [it for it in items if it.get('id') not in taken]
            if not cands:
                continue
            best = max(cands, key=lambda it: _equip_key(slot, it))
            taken[best.get('id')] = slot
            if best.get('id') != cur:
                log('换装：槽位 %d -> %s' % (slot, (best.get('text') or '').strip()[:50]))
                form = {'postoken': tok, 'equip_slot': str(slot),
                        'action': 'equip', 'eqids[]': best['id']}
                _bot.req('/?s=Character&ss=eq', method='POST', form=form)
                changed = True
    except Exception as e:
        log('换装失败: %s' % e)
    if changed:
        _state.pop('gear', None)
        return
    if snap_eq or snap_sp:
        try:
            _enrich_gear(snap_eq + snap_sp, _bot)
        except Exception:
            pass
        _state['gear'] = {'ts': int(time.time()), 'equipped': snap_eq, 'spare': snap_sp}


def _eh_get(url, timeout=30):
    """e-hentai.org 请求（走配置里的 eh_proxy，避免和 HV 共用被封的出口 IP）"""
    _bot.ensure()
    px = CFG.get('eh_proxy') or CFG.get('proxy')
    handlers = []
    if px:
        handlers.append(urllib.request.ProxyHandler({'http': px, 'https': px}))
    op = urllib.request.build_opener(*handlers)
    r = urllib.request.Request(url, headers={
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Cookie': _bot.ck})
    return op.open(r, timeout=timeout).read().decode('utf-8', 'replace')


def fetch_gp_rate(force=False):
    """只读 E-Hentai GP 交易所行情（每天缓存一次）：返回每 1000 GP 的 Credits 均价"""
    today = time.strftime('%Y-%m-%d')
    cached = _GP
    if not force and cached.get('day') == today and cached.get('avg'):
        return cached
    try:
        html = _eh_get('https://e-hentai.org/exchange.php?t=gp')
        m = re.search(r'Last 24 Hours.*?High</strong>:\s*([\d,]+) Credits.*?Low</strong>:\s*([\d,]+) Credits.*?Avg</strong>:\s*([\d,]+) Credits', html, re.S)
        if m:
            cached = {'day': today, 'high': int(m.group(1).replace(',', '')),
                      'low': int(m.group(2).replace(',', '')), 'avg': int(m.group(3).replace(',', ''))}
            _GP.clear()
            _GP.update(cached)
            try:
                GP_PATH.write_text(json.dumps(_GP, ensure_ascii=False), encoding='utf-8')
            except OSError:
                pass
            log('GP 行情：24h 均价 %s / 低 %s / 高 %s CR per kGP' % (cached['avg'], cached['low'], cached['high']))
            return cached
        log('GP 行情解析失败')
    except Exception as e:
        log('GP 行情获取失败: %s' % str(e)[:80])
    return cached or {}


def trigger_dawn():
    """访问 e-hentai 新闻页触发每日 Dawn（竞技场/浴血擂台冷却重置 + 每日奖励），每天只做一次"""
    today = time.strftime('%Y-%m-%d')
    if _totals.get('last_dawn_day') == today:
        return
    try:
        html = _eh_get('https://e-hentai.org/news.php')
        log('已访问 EH 新闻页触发 Dawn（%d 字节）' % len(html))
        _totals['last_dawn_day'] = today
        save_totals()
    except Exception as e:
        log('触发 Dawn 失败: %s' % e)


POTION_HP_ID = 11195   # Item Shop: Health Potion（50 CR）
POTION_MP_ID = 11395   # Item Shop: Spirit/Mana Potion（100 CR）


def check_items():
    """读物品页，检查关键回复药数量；不足就去 Item Shop 补货"""
    try:
        t = text_of(_bot.req('/?s=Character&ss=it'))
        got = {}
        for m in re.finditer(r'(Health Potion|Mana Potion|Spirit Potion|Health Draught|Mana Draught|Spirit Draught)\s+(\d+)', t):
            got[m.group(1)] = int(m.group(2))
        hp = got.get('Health Potion', 0) + got.get('Health Draught', 0)
        mp = (got.get('Mana Potion', 0) + got.get('Spirit Potion', 0)
              + got.get('Mana Draught', 0) + got.get('Spirit Draught', 0))
        log('药品：血药 %d / 蓝药 %d' % (hp, mp))
        cr = _state['stats'].get('credits') or 0
        bought = False
        n = 10 - hp
        if hp < 5 and n > 0 and n * 50 <= _spend_budget():
            if buy_item(POTION_HP_ID, n, 're'):
                log('补货：Health Potion ×%d（%d CR）' % (n, n * 50))
                bought = True
        if bought:
            time.sleep(0.5)
            try:
                _sync_stats(fetch_status())
            except Exception:
                pass
        return got
    except Exception as e:
        log('读药品失败: %s' % e)
        return {}


def ensure_battle_items():
    """把 Health Potion 放进战斗道具栏（Character→Item Inventory 的 Battle Slots 空槽），自动喝药的前提。
    页面机制：selectionform POST slot=<槽号>&item=<物品id>（槽号 1..5/S1=101/N1=201），无 postoken。"""
    try:
        html = _bot.req('/?s=Character&ss=it')
        i = html.find('id="item_slots"')
        if i < 0:
            return False
        seg = html[i:i + 5000]
        if 'item_%d' % POTION_HP_ID in seg:
            return True
        m = re.search(r'commit_slot\((\d+)\)"><div id="item_(\d+)"', seg)
        if not m:
            log('战斗道具栏没有空槽（5 个主槽都用光了），Health Potion 放不进去')
            return False
        slot = m.group(1)
        _bot.req('/?s=Character&ss=it', method='POST', form=[('slot', slot), ('item', str(POTION_HP_ID))])
        log('已把 Health Potion 放进战斗道具栏（槽位 %s），自动喝药生效' % slot)
        return True
    except Exception as e:
        log('设置战斗道具栏失败: %s' % str(e)[:100])
        return False


def _market_sell_scraps():
    """把背包里的废料（Scrap Cloth/Leather/Metal/Wood）按当前最高买单价挂市场卖掉，
    再把 Market Balance 提现回账户；返回净得 CR（参考脚本做法）"""
    total = 0
    try:
        it = _bot.req('/?s=Character&ss=it')
        idmap = {}
        for m in re.finditer(r'id="item_(\d+)"[^>]*>([^<]+)</div></td><td>(\d+)</td>', it):
            idmap[m.group(2).strip()] = (m.group(1), int(m.group(3)))
        for name in ('Scrap Cloth', 'Scrap Leather', 'Scrap Metal', 'Scrap Wood'):
            if name not in idmap:
                continue
            iid, cnt = idmap[name]
            if cnt <= 0:
                continue
            url = '/?s=Bazaar&ss=mk&screen=browseitems&filter=ma&itemid=%s' % iid
            h = _bot.req(url)
            mt = re.search(r'name="marketoken" value="([^"]+)"', h)
            if not mt:
                continue
            # 最高买单价（Listed Buy Orders 第一行）；不要抓 autofill_from_buy_order（那是 Min Overbid 提示）
            mp = re.search(r'Listed Buy Orders.*?Count Price Total\s+[\d,]+\s+([\d,]+)\s*C', text_of(h), re.S)
            if not mp:
                continue
            price = int(mp.group(1).replace(',', ''))
            _bot.req(url, method='POST', form={
                'marketoken': mt.group(1), 'sellorder_batchcount': str(cnt),
                'sellorder_batchprice': str(price), 'sellorder_update': 'Place Sell Order'})
            log('卖废料：%s ×%d @ %d C' % (name, cnt, price))
        # 市场余额提现回账户
        h = _bot.req('/?s=Bazaar&ss=mk')
        t = text_of(h)
        mb = re.search(r'Market Balance ([\d,]+) C', t)
        bal = int(mb.group(1).replace(',', '')) if mb else 0
        mt = re.search(r'name="marketoken" value="([^"]+)"', h)
        btn = re.search(r'<input[^>]*name="account_withdraw"[^>]*>', h)
        if bal > 0 and mt and btn:
            val = re.search(r'value="([^"]*)"', btn.group(0))
            _bot.req('/?s=Bazaar&ss=mk', method='POST', form={
                'marketoken': mt.group(1), 'account_amount': str(bal),
                'account_withdraw': val.group(1) if val else '▲ Withdraw ▲'})
            total = bal
    except Exception as e:
        log('卖废料失败: %s' % str(e)[:80])
    return total


def sell_junk():
    """战后清理（整轮最后只跑一次）：只把「已损坏(❌)」且没穿在身上的装备拆成材料（残骸卖店），
    还能穿的备件留着当替补（坏了才有得换）；废料挂市场按最高买单价卖掉 + 提现。"""
    try:
        url = '/?s=Bazaar&ss=am&screen=salvage'
        html = _bot.req(url)
        tok = re.search(r'name="postoken"[^>]*value="([^"]*)"', html)
        bid = set(_state.get('broken_ids') or [])
        ids, keep = [], 0
        for tr in re.findall(r'<tr[^>]*>.*?</tr>', html, re.S):
            m = re.search(r'name="eqids\[\]"[^>]*value="(\d+)"', tr)
            if not m:
                continue
            rid = m.group(1)
            txt = strip_tags(tr)
            if ('❌' in txt or '❌' in tr) or (rid in bid):
                ids.append(rid)
            else:
                keep += 1
        ids = sorted(set(ids))
        if not tok or not ids:
            log('拆装备：没有损坏的闲置装备可拆（留着 %d 件能用的当备件）' % keep)
        else:
            form = [('postoken', tok.group(1))] + [('eqids[]', i) for i in ids] + [('sell_salvage', 'on')]
            resp = _bot.req(url, method='POST', form=form)
            t = text_of(resp)
            mcr = re.search(r'Sold the salvage remains for ([\d,]+) Credits?', t)
            total = int(mcr.group(1).replace(',', '')) if mcr else 0
            mats = re.findall(r'Acquired (\d+)x ([A-Z][A-Za-z\-]*(?: [A-Z][A-Za-z\-]*)*)', t)
            mat_str = '、'.join('%s×%s' % (n.strip(), c) for c, n in mats)
            if total:
                add_drop('cr', 'Credits', total)
                _cycle['cr'] += total
            log('拆装备：%d 件已损坏的闲置装备 → 残骸卖店 +%s CR%s（%d 件能用的留着当备件）' % (
                len(ids), total, ('，材料：' + mat_str) if mat_str else '', keep))
        scrap_total = _market_sell_scraps()
        if scrap_total:
            add_drop('cr', 'Credits', scrap_total)
            _cycle['cr'] += scrap_total
            log('卖废料到账：+%s CR' % scrap_total)
    except Exception as e:
        log('拆装备失败: %s' % e)


def do_bloodring(world='main'):
    """浴血擂台：只在有鲜血令牌时打"""
    w = _state['worlds'][world]
    html = _bot.req('/?s=Battle&ss=rb')
    cb = re.findall(r'init_battle\(\s*(\d+)\s*(?:,\s*(\d+))?', html)
    if not cb:
        log('浴血擂台：当前等级没有可打挑战')
        return
    aid = cb[0][0]
    w['status'] = '浴血擂台 #%s' % aid
    battle_html = enter_battle('/?s=Battle&ss=rb', html, aid)
    log('进入浴血擂台 #%s' % aid)
    endhtml, logs = fight('/?s=Battle&ss=rb', battle_html, world)
    parse_results(logs)
    for ln in logs[-5:]:
        log('  ' + ln[:90])


# ---------- 页面解析 ----------
def fetch_status(bot=None):
    """读角色状态；可传指定账号的 bot（HTTP 线程里刷新用）"""
    b = bot or _bot
    st = {}
    html = b.req('/?s=Battle&ss=ar')
    if 'battle_token' in (html or '') or 'textlog' in (html or ''):
        st['in_battle'] = True
        m = re.search(r'Round\s*(\d+)\s*/\s*(\d+)', strip_tags(html))
        if m:
            st['battle_round'] = int(m.group(1))
            st['battle_rounds'] = int(m.group(2))
        return st
    st['in_battle'] = False
    t = text_of(html)
    m = re.search(r'stamina:\s*(\d+)', t, re.I)
    if m:
        st['stamina'] = int(m.group(1))
    m = re.search(r'([A-Za-z]+)\s+lv\.\s*(\d+)', t, re.I)
    if m:
        st['difficulty'] = m.group(1)
        st['level'] = int(m.group(2))
    # 血之令牌
    try:
        t2 = text_of(b.req('/?s=Battle&ss=rb'))
        m = re.search(r'(\d[\d,]*)\s+tokens?\s+of\s+blood', t2, re.I)
        st['tokens'] = int(m.group(1).replace(',', '')) if m else 0
    except Exception as e:
        log('读令牌失败: %s' % e)
    # 信用点 + 商店页
    try:
        shop = b.req('/?s=Bazaar&ss=is')
        m = re.search(r'id="networth"[^>]*>(.*?)</div>', shop, re.S)
        if m:
            tt = text_of(m.group(1))
            mm = re.search(r'([\d,]+)', tt)
            if mm:
                st['credits'] = int(mm.group(1).replace(',', ''))
    except Exception as e:
        log('读 CR 失败: %s' % e)
    # 可用经验/属性点
    try:
        ch = b.req('/?s=Character&ss=ch')
        def _num(elem_id):
            mm = re.search(r'id="%s"[^>]*>(.{0,600})' % elem_id, ch, re.S)
            if not mm:
                return None
            t = text_of(mm.group(1))
            m2 = re.search(r'([\d,]+)', t)
            return int(m2.group(1).replace(',', '')) if m2 else None
        st['exp'] = _num('remaining_exp')
        cs = [c for c in (_num(a + '_left') for a in ('str', 'dex', 'agi', 'end', 'int', 'wis')) if c]
        if cs:
            st['ap'] = min(cs)
    except Exception as e:
        log('读属性点失败: %s' % e)
    return st


def parse_monsters(pane_html):
    """从 pane_monster HTML 解析存活目标编号列表"""
    alive, allt = [], []
    for m in re.finditer(r'commit_target\((\d+)\)', pane_html or ''):
        n = int(m.group(1))
        frag = pane_html[m.end():m.end() + 1200]
        dead = ('nbardead' in frag) or ('opacity:0.3' in frag) or ('opacity: 0.3' in frag)
        allt.append(n)
        if not dead:
            alive.append(n)
    seen = []
    for n in (alive or allt):
        if n not in seen:
            seen.append(n)
    return seen


def parse_results(lines):
    cr = ex = 0
    for ln in lines:
        m = re.search(r'gain\s+([\d,]+)\s+Credit', ln)
        if m:
            cr += int(m.group(1).replace(',', ''))
        m = re.search(r'gain\s+([\d,]+)\s+EXP', ln)
        if m:
            ex += int(m.group(1).replace(',', ''))
        if re.search(r'dropped|Bonus!|You got|You obtained|You found', ln, re.I):
            mm = re.search(r'\[(.+?)\]', ln)
            name = mm.group(1) if mm else re.sub(r'\s+', ' ', ln)[:40]
            name = ZH_NAMES.get(name, name)
            kind = '装备' if re.search(r'(Staff|Sword|Shield|Armor|Helmet|Boots|Gloves|Gauntlet|Leg|Shoes|Cap|Pants|Mail|Plate|Robe|Cloth|Leather|Dagger|Axe|Spear|Bow)', name, re.I) else '材料'
            add_drop(kind, name[:40], 1)
    if cr:
        add_drop('cr', 'Credits', cr)
        _cycle['cr'] += cr
    if ex:
        add_drop('exp', 'EXP', ex)
        _cycle['exp'] += ex
    return cr, ex


def enter_battle(list_path, html, init_id):
    """按页面隐藏字段提交开局表单，返回战斗页 HTML"""
    form = {'initid': str(init_id)}
    for name in ('postoken', 'inittoken'):
        m = re.search(r'name="%s"[^>]*value="([^"]*)"' % name, html)
        if m:
            form[name] = m.group(1)
    return _bot.req(list_path, method='POST', form=form)


REPAIR_MIN_Q = 3         # 只修这个品质及以上（3=Average；Crude/Fair 这类垃圾不修）
POTION_ITEM_ID = 11195   # Health Potion（回复 100% 基础 HP）
POTION_HP_LOW = 0.35     # HP 比例低于它自动喝
_POTION_HINTED = [False]


def _potion_skill_in(html, item_id=POTION_ITEM_ID):
    """从战斗页/pane_item 找 Health Potion 的道具槽号（set_friendly_skill('N') + set_infopane_item(11195)）"""
    if not html:
        return None
    for m in re.finditer(r"set_friendly_skill\('(\d+)'\)[^>]*?onmouseover=\"battle\.set_infopane_item\((\d+)\)\"", html):
        if int(m.group(2)) == item_id:
            return int(m.group(1))
    return None


def _hp_pct_from_vitals(vit):
    """从 pane_vitals 的 HP 条宽度算百分比（标准 496px / 紧凑 414px）"""
    if not vit:
        return None
    m = re.search(r'id="(d?)vbh"[^>]*>\s*<div>\s*<img[^>]*style="[^"]*width\s*:\s*([0-9.]+)px', vit)
    if not m:
        return None
    try:
        return min(1.0, float(m.group(2)) / (414.0 if m.group(1) == 'd' else 496.0))
    except Exception:
        return None


def fight(list_path, battle_html, world='main'):
    """AJAX 战斗循环：POST /json 提交攻击，直到结束；返回 (结束页html, 文本日志列表)"""
    w = _state['worlds'][world]
    token = None
    m = re.search(r'var battle_token\s*=\s*"([^"]+)"', battle_html or '')
    if m:
        token = m.group(1)
    if not token:
        log('未找到 battle_token，可能未进入战斗')
        return battle_html, []
    logs = []
    turns = 0
    resp = None
    _result['defeat'] = False
    potion_skill = _potion_skill_in(battle_html)
    hp_pct = _hp_pct_from_vitals(battle_html)
    potions_used = 0
    last_potion_turn = -99
    if potion_skill is None and not _POTION_HINTED[0]:
        _POTION_HINTED[0] = True
        log('战斗道具栏里没找到 Health Potion（需先在 Character → Battle Items 放进去），自动喝药暂不生效')
    while turns < 400:
        if _stop.get(world):
            log('收到停止指令')
            break
        targets = parse_monsters((resp or {}).get('pane_monster', '') or battle_html)
        tgt = targets[0] if targets else 1
        use_potion = bool(potion_skill and hp_pct is not None and hp_pct <= POTION_HP_LOW
                          and (turns - last_potion_turn) >= 3 and potions_used < 8)
        hp_before = hp_pct
        if use_potion:
            body = {'type': 'battle', 'method': 'action', 'token': token,
                    'mode': 'items', 'target': 0, 'skill': potion_skill}
        else:
            body = {'type': 'battle', 'method': 'action', 'token': token,
                    'mode': 'attack', 'target': tgt, 'skill': 0}
        raw = _bot.req('/json', method='POST', json_body=body)
        if raw.strip() == 'state lock limiter in effect':
            log('触发 limiter，等待 5s')
            time.sleep(5)
            continue
        try:
            resp = json.loads(raw)
        except Exception:
            log('非 JSON 响应: %s' % raw[:120])
            break
        _hp = _hp_pct_from_vitals(resp.get('pane_vitals') or '')
        if _hp is not None:
            hp_pct = _hp
        if resp.get('pane_item'):
            potion_skill = _potion_skill_in(resp.get('pane_item'))
        for entry in (resp.get('textlog') or []):
            line = strip_tags(entry.get('t', ''))
            if line:
                logs.append(line)
        turns += 1
        w['round'] = turns
        if use_potion:
            potions_used += 1
            last_potion_turn = turns
            log('HP %.0f%% → 喝 Health Potion（本场第 %d 瓶），喝完 HP %.0f%%' % ((hp_before or 0) * 100, potions_used, (hp_pct or 0) * 100))
        tl = ' '.join(logs[-30:])
        if 'have been defeated' in tl or 'You were defeated' in tl:
            log('战斗失败')
            _result['defeat'] = True
            break
        if 'Você' in tl:
            pass
        if 'You are Victorious' in tl or 'Victorious' in tl:
            comp = resp.get('pane_completion') or ''
            if 'battle_continue' in comp or 'btcp' in comp:
                # 还有下一轮：先把这一回合的 EXP/CR/掉落记账，再重新 GET 战斗页拿新 token
                parse_results(logs)
                nxt = _bot.req('/')
                m2 = re.search(r'var battle_token\s*=\s*"([^"]+)"', nxt)
                if m2:
                    token = m2.group(1)
                    logs = []
                    resp = None
                    continue
            # 战斗结束
            endhtml = _bot.req('/')
            return endhtml, logs
        # 圆桌/谜题中断
        if 'riddlemaster' in (resp.get('pane_monster') or ''):
            log('遇到谜题中断，停止')
            break
        if not (resp.get('pane_monster') or '').strip():
            endhtml = _bot.req('/')
            return endhtml, logs
    endhtml = _bot.req('/')
    return endhtml, logs


def run_arena(world='main'):
    w = _state['worlds'][world]
    html = _bot.req('/?s=Battle&ss=ar')
    ids = []
    for m in re.finditer(r'init_battle\(\s*(\d+)\s*(?:,|\))', html):
        if int(m.group(1)) not in ids:
            ids.append(int(m.group(1)))
    if not ids:
        w['status'] = '无可用竞技场'
        if _totals.get('arena_day') == time.strftime('%Y-%m-%d', time.gmtime()):
            log('竞技场：今日已打完（arena_day=%s），在冷却中' % _totals.get('arena_day'))
        else:
            log('竞技场：当前没有可打的挑战')
        return
    log('竞技场可打: %s' % ids)
    _cycle['arena_total'] = len(ids)
    _ensure_arena_difficulty()
    _aw = _al = _played = 0
    for aid in ids:
        if _stop.get(world):
            break
        st = fetch_status()
        _sync_stats(st)
        if st.get('stamina') is not None and st['stamina'] < MIN_STAMINA:
            log('体力 %s < %s，停止竞技场' % (st['stamina'], MIN_STAMINA))
            break
        w['status'] = '竞技场 #%d' % aid
        do_repair()
        page_html = _bot.req('/?s=Battle&ss=ar')
        battle_html = enter_battle('/?s=Battle&ss=ar', page_html, aid)
        log('进入竞技场 #%d' % aid)
        endhtml, logs = fight('/?s=Battle&ss=ar', battle_html, world)
        parse_results(logs)
        _played += 1
        if _result['defeat']:
            w['arena_defeat'] = True
            _cycle['losses'] += 1
            _cycle['arena_l'] += 1
            _al += 1
            if not w.get('arena_lowered'):
                w['arena_lowered'] = True
                if maybe_lower_difficulty():
                    log('竞技场失败 → 降一档，继续打剩下的挑战')
                else:
                    log('竞技场失败 → 已是最低档，继续打剩下的挑战')
            else:
                log('竞技场失败 → 今日已降过档，继续打剩下的挑战')
        elif any('Victorious' in l for l in logs):
            w['arena_won'] = True
            _cycle['wins'] += 1
            _cycle['arena_w'] += 1
            _aw += 1
        else:
            _cycle['wins'] += 1
            _cycle['arena_w'] += 1
            _aw += 1
        for ln in logs[-6:]:
            log('  ' + ln[:90])
        w['round'] = 0
    # 全部挑战都赢（没输过）→ 明天升一档
    if w.get('arena_won') and not w.get('arena_defeat'):
        maybe_raise_difficulty()
    w['status'] = '竞技场完成'
    _cycle['arena_played'] += _played
    _cycle['arena_left'] = max(0, len(ids) - _played)
    if _aw + _al:
        send_event('🏟 竞技场：今日可打 %d 场，已打 %d（胜 %d 负 %d），剩 %d 场' % (
            len(ids), _played, _aw, _al, _cycle['arena_left']))


def run_grindfest(world='main'):
    w = _state['worlds'][world]
    _ensure_grind_difficulty()
    for _ in range(30):
        if _stop.get(world):
            break
        st = fetch_status()
        _sync_stats(st)
        if st.get('stamina') is not None and st['stamina'] <= _grind_floor():
            log('体力 %s 已到下限 %d（min_stamina/竞技场保底），结束压榨界' % (st['stamina'], _grind_floor()))
            break
        do_repair()
        page_html = _bot.req('/?s=Battle&ss=gr')
        if 'battle_token' in page_html:
            battle_html = page_html
            log('继续压榨界战斗')
        else:
            battle_html = enter_battle('/?s=Battle&ss=gr', page_html, 1)
            log('进入压榨界')
        endhtml, logs = fight('/?s=Battle&ss=gr', battle_html, world)
        parse_results(logs)
        for ln in logs[-6:]:
            log('  ' + ln[:90])
        _cycle['gf_runs'] += 1
        if _result['defeat']:
            w['grind_defeat'] = True
            _cycle['losses'] += 1
            _cycle['gf_losses'] += 1
            rndn = w.get('round') or 0
            _cycle['gf_rounds_sum'] += rndn
            if rndn and (not _cycle['gf_rounds_min'] or rndn < _cycle['gf_rounds_min']):
                _cycle['gf_rounds_min'] = rndn
            if rndn > _cycle['gf_rounds_max']:
                _cycle['gf_rounds_max'] = rndn
            _record_grind_diff(rndn)
            _curd = _diff_num_of_name((_state['stats'].get('difficulty') or ''))
            _avg = _grind_avg(_curd) if _curd else None
            log('压榨界失败（Grindfest 1000 回合、必以倒下收尾，正常；死亡回合 %d，难度 %s 平均 %.0f）' % (
                rndn, (_state['stats'].get('difficulty') or '?'), _avg or 0))
            if rndn and _avg and rndn < _avg * 0.6:
                w['short_deaths'] = (w.get('short_deaths') or 0) + 1
                if w['short_deaths'] >= 2:
                    log('压榨界连续 %d 场明显短于平时：装备偏弱，逐件检查换装/修装' % w['short_deaths'])
                    do_repair()
                    auto_equip()
                    w['short_deaths'] = 0
            else:
                w['short_deaths'] = 0
        else:
            _cycle['wins'] += 1
            _cycle['gf_wins'] += 1
            w['short_deaths'] = 0
    w['status'] = '压榨界完成'


def _cycle_pass(world='main'):
    """跑一整轮：战前检查 → 竞技场 → 浴血擂台 → 压榨界 → 战后清理"""
    w = _state['worlds'][world]
    w['round'] = 0
    w['arena_won'] = False
    w['arena_defeat'] = False
    w['arena_lowered'] = False
    w['grind_defeat'] = False
    for _k, _v in _CYCLE_DEFAULTS.items():
        _cycle[_k] = 0 if isinstance(_v, int) else ''
    for _k in list(_cycle):
        if _k not in _CYCLE_DEFAULTS:
            _cycle.pop(_k, None)
    _bot.ensure()
    trigger_dawn()
    st = fetch_status()
    _sync_stats(st)
    if st.get('in_battle'):
        log('检测到进行中的战斗（第 %s / %s 回合），继续打' % (st.get('battle_round'), st.get('battle_rounds')))
        html = _bot.req('/?s=Battle&ss=ar')
        endhtml, logs = fight('/?s=Battle&ss=ar', html, world)
        parse_results(logs)
        for ln in logs[-6:]:
            log('  ' + ln[:90])
        if _result['defeat']:
            _cycle['losses'] += 1
            maybe_lower_difficulty()
        else:
            _cycle['wins'] += 1
        do_repair()
        auto_equip()
        w['status'] = '已停止'
        return
    log('状态：体力 %s / 等级 %s / 难度 %s / CR %s / 令牌 %s / 可用经验 %s' % (
        st.get('stamina'), st.get('level'), st.get('difficulty'),
        st.get('credits'), st.get('tokens'), st.get('exp')))
    if st.get('stamina') is not None and st['stamina'] <= _grind_floor():
        _today = time.strftime('%Y-%m-%d', time.gmtime())
        if _totals.get('arena_day') != _today and (st.get('stamina') or 0) >= 2:
            log('体力 %s 低于阈值，但今日竞技场未打（每日 08:00 刷新）→ 先打竞技场' % st.get('stamina'))
            run_arena(world)
            do_repair()
            auto_equip()
            _totals['arena_day'] = _today
            save_totals()
        if _totals.get('arena_day') == _today:
            log('体力低于下限 %d（今日竞技场已打完，按 min_stamina %d）' % (_grind_floor(), MIN_STAMINA))
        else:
            log('体力低于下限 %d（min_stamina %d + 竞技场保底 %d）' % (
                _grind_floor(), MIN_STAMINA, _grind_floor() - MIN_STAMINA))
        w['status'] = '体力不足，跳过'
        return
    log('战前检查：加点 / 修装备 / 药品 / 换装')
    check_items()
    ensure_battle_items()
    auto_equip()
    if _state['options'].get('auto_attr'):
        do_attr()
    else:
        try:
            _h = _bot.req('/?s=Character&ss=ch')
            _rem = extract_num(_h, 'remaining_exp')
            _c = min([x for x in (extract_num(_h, a + '_left') for a in ATTRS) if x] or [0])
            if _rem and _c and _rem >= _c:
                log('可加点：可用经验 %s（每点 %s），自动加点已关闭' % (_rem, _c))
        except Exception as e:
            log('加点检查失败: %s' % e)
    do_repair()
    run_arena(world)
    _totals['arena_day'] = time.strftime('%Y-%m-%d', time.gmtime())
    save_totals()
    if not _stop.get(world):
        st = fetch_status()
        _sync_stats(st)
        if (st.get('tokens') or 0) > 0 and (st.get('stamina') or 0) > MIN_STAMINA:
            log('有鲜血令牌 %s，进浴血擂台' % st['tokens'])
            do_bloodring(world)
            do_repair()
        if not _stop.get(world) and (st.get('stamina') or 0) > _grind_floor():
            run_grindfest(world)
        do_repair()
        auto_equip()
        if _state['options'].get('auto_clean'):
            sell_junk()
        else:
            log('自动清理已关闭，跳过卖垃圾')
    w['status'] = '已停止'


def _wait_stamina(world, need, poll=None):
    """等体力回到 need（体力每小时 +1），每 5 秒看一眼有没有被叫停；每 poll_sec（默认 300s）fetch 一次状态"""
    if poll is None:
        poll = _poll_sec()
    while not _stop.get(world):
        waited = 0
        while waited < poll and not _stop.get(world):
            time.sleep(5)
            waited += 5
        if _stop.get(world):
            return False
        try:
            st = fetch_status()
        except Exception as e:
            log('等待体力时读状态失败: %s' % str(e)[:80])
            continue
        _sync_stats(st)
        if st.get('in_battle'):
            return True
        stam = st.get('stamina')
        if stam is None or stam > need:
            log('体力回到 %s，继续连续运行' % stam)
            return True
        log('连续模式：体力 %s < %s，继续等（每小时 +1）' % (stam, need))
    return False


def run_cycle(world='main'):
    w = _state['worlds'][world]
    w['running'] = True
    w['status'] = '运行中'
    _stop[world] = False
    loop_on = bool(CFG.get('auto_loop', True))
    zero = 0
    reported = False
    try:
        while True:
            _cycle_pass(world)
            _totals['cycles'] += 1
            _totals['wins'] += _cycle['wins']
            _totals['losses'] += _cycle['losses']
            save_totals()
            err = _state.pop('_error', None)
            if _stop.get(world):
                send_report(world, error=err, reason='收到停止指令')
                reported = True
                break
            if not loop_on:
                send_report(world, error=err, reason='单轮完成（未开连续模式）')
                reported = True
                break
            if w.get('status') == '等 Dawn':
                log('等 8:00 竞技场刷新（攒体力到 %d）' % _grind_floor())
                if not _wait_dawn(world):
                    break
                continue
            if w.get('status') == '体力不足，跳过' or (_cycle['wins'] + _cycle['losses'] == 0):
                log('连续模式：本轮没打成（体力不足），等回复')
                if not _wait_stamina(world, _grind_floor()):
                    break
                continue
            if _cycle['cr'] + _cycle['exp'] <= 0:
                zero += 1
                log('本轮 CR/EXP 无收益（连续 %d/3 轮）' % zero)
                if zero >= 3:
                    log('连续 3 轮无收益，停止连续运行')
                    send_report(world, error=err, reason='连续 3 轮无收益，停止')
                    reported = True
                    break
            else:
                zero = 0
            try:
                st = fetch_status()
            except Exception as e:
                log('连续模式读状态失败: %s' % str(e)[:80])
                break
            _sync_stats(st)
            if st.get('in_battle'):
                log('连续模式：继续打')
                continue
            stam = st.get('stamina')
            if stam is not None and stam < _grind_floor():
                log('连续模式：体力 %s < 下限 %d，等回复' % (stam, _grind_floor()))
                if not _wait_stamina(world, _grind_floor()):
                    break
            else:
                log('连续模式：体力 %s 充足，继续下一轮' % stam)
    except Exception as e:
        w['status'] = '出错: %s' % str(e)[:60]
        log('异常: %s' % e)
        try:
            send_report(world, error=str(e)[:120], reason='异常')
        except Exception as e2:
            log('异常战报推送失败: %s' % str(e2)[:80])
        reported = True
    finally:
        if not reported:
            try:
                send_report(world, reason='运行结束')
            except Exception:
                pass
        w['running'] = False
        _state['updated'] = int(time.time())


def _worker():
    """单线程跑所有账号（顺序执行），处理启动命令 / 手动推送 / 轮询刷新状态"""
    global _bot
    _init_accounts()
    for aid in list(ACCOUNTS):
        try:
            _use(aid)
            st = fetch_status()
            _sync_stats(st)
            log('已登录，状态已读取')
        except Exception as e:
            log('自动登录失败: %s' % e)
    last = time.time()
    rr = 0
    while True:
        try:
            item = _commands.get_nowait()
        except queue.Empty:
            item = None
        if item:
            aid, world = item
            if aid in ACCOUNTS:
                _use(aid)
                run_cycle(world)
                _state['updated'] = int(time.time())
            last = time.time()
            continue
        if _notify_q:
            aid, world = _notify_q.pop(0)
            if aid in ACCOUNTS:
                try:
                    _use(aid)
                    send_report(world, force=True)
                except Exception as e:
                    log('手动推送失败: %s' % e)
            last = time.time()
            continue
        time.sleep(0.5)
        if time.time() - last > _poll_sec() and ACCOUNTS:
            rr = (rr + 1) % len(ACCOUNTS)
            aid = list(ACCOUNTS)[rr]
            a = ACCOUNTS[aid]
            if not any(x['running'] for x in a['state']['worlds'].values()):
                try:
                    _use(aid)
                    st = fetch_status()
                    _sync_stats(st)
                except Exception as e:
                    pass
            last = time.time()



def _run_at_min():
    """每日自动运行时间（北京时间 HH:MM → 分钟数），config.run_at 默认 08:00"""
    m = re.match(r'^\s*(\d{1,2}):(\d{2})\s*$', str(CFG.get('run_at') or '08:00'))
    if not m:
        return 8 * 60
    return min(23, int(m.group(1))) * 60 + min(59, int(m.group(2)))


def _scheduler():
    """每天北京时间 config.run_at（默认 08:00）自动跑一轮主世界"""
    last_day = ''
    while True:
        try:
            # 容器 TZ=Asia/Shanghai（本地已是北京时间）——不能用 localtime+8h（会双重 +8 变成 00:01）
            # 用 gmtime(now+8h) 显式算北京时间，不依赖容器 TZ
            lt = time.gmtime(time.time() + 8 * 3600)
            day = time.strftime('%Y-%m-%d', lt)
            cur_min = lt.tm_hour * 60 + lt.tm_min
            tgt = _run_at_min()
            if tgt <= cur_min < tgt + 5 and day != last_day:
                last_day = day
                for _aid in list(ACCOUNTS):
                    _a = ACCOUNTS[_aid]
                    if not _a.get('enabled', True):
                        continue
                    if not any(x['running'] for x in _a['state']['worlds'].values()):
                        _a['state']['worlds']['main']['running'] = True
                        _a['state']['worlds']['main']['status'] = '排队中'
                        _commands.put((_aid, 'main'))
                log('定时任务：%s 自动执行（全部账号）' % (CFG.get('run_at') or '08:00'))
            time.sleep(30)
        except Exception:
            time.sleep(60)


_SESSIONS = {}


def _auth_cfg():
    a = CFG.get('auth') or {}
    return (a.get('username') or '').strip(), (a.get('password') or '').strip()


def _check_login(user, pw):
    u, p = _auth_cfg()
    if not p:
        return True
    return hmac.compare_digest(str(user or ''), u) and hmac.compare_digest(str(pw or ''), p)


def _new_session():
    tok = secrets.token_hex(16)
    now = time.time()
    for k, v in list(_SESSIONS.items()):
        if v < now:
            _SESSIONS.pop(k, None)
    _SESSIONS[tok] = now + 86400 * 7
    return tok


PAGE = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>HV 挂机面板</title>
<style>
:root{--bg:#f7f2ec;--card:#fffdf8;--ink:#2b2620;--muted:#8d8378;--line:#ece2d6;
 --accent:#c2703f;--accent-soft:#f9ece2;--green:#2f7d4f;--green-soft:#e7f2ec;--red:#c94a3b;
 --radius:12px;--shadow:0 1px 2px rgba(90,70,45,.05),0 4px 16px rgba(90,70,45,.06)}
*{box-sizing:border-box}html,body{margin:0;padding:0}
body{background:var(--bg);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;font-size:14px;line-height:1.55}
button,input,select,textarea{font:inherit;color:inherit}
button{cursor:pointer}a{color:var(--accent);text-decoration:none}
.topbar{position:sticky;top:0;z-index:30;background:rgba(255,253,248,.95);backdrop-filter:blur(8px);border-bottom:1px solid var(--line);display:flex;align-items:center;gap:16px;padding:10px 16px;flex-wrap:wrap}
.brand{display:flex;align-items:center;gap:10px}
.logo{width:34px;height:34px;border-radius:9px;background:var(--accent);color:#fff;display:grid;place-items:center;font-weight:700;font-size:14px;flex:none}
.title{font-size:16px;font-weight:650}.sub{font-size:11px;color:var(--muted);margin-top:-2px}
.accttabs{display:flex;gap:4px;background:#efe6da;padding:3px;border-radius:10px;margin-left:8px;flex-wrap:wrap}
.accttabs button{border:0;background:transparent;padding:6px 12px;border-radius:8px;color:#4b5563;font-size:13px}
.accttabs button.on{background:#fffdf8;color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.08);font-weight:600}
.accttabs .add{border:1px dashed #c9b9a5;color:var(--muted)}
.userchip{margin-left:auto;display:flex;align-items:center;gap:8px;font-size:12px;color:var(--muted)}
main{max-width:1240px;margin:0 auto;padding:18px 16px 60px}
.grid2{display:grid;grid-template-columns:1.15fr .85fr;gap:14px}
@media(max-width:880px){.grid2{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);padding:16px 18px}
.card h3{margin:0 0 12px;font-size:13px;color:var(--muted);font-weight:600;letter-spacing:.04em}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}
.stat .k{font-size:11px;color:var(--muted)}.stat .v{font-size:20px;font-weight:650}
.stat .v.small{font-size:15px}
.wrow{display:flex;align-items:center;gap:8px}
.wstat{font-size:12px;padding:2px 9px;border-radius:999px;background:#f1e9dd;color:#7a6a55}
.wstat.run{background:var(--green-soft);color:var(--green)}
.btn{border:1px solid var(--line);background:var(--card);border-radius:9px;padding:7px 14px;font-size:13px}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.btn.green{background:var(--green);border-color:var(--green);color:#fff;font-weight:600}
.btn.red{background:var(--red);border-color:var(--red);color:#fff;font-weight:600}
.btn.ghost{padding:5px 10px;font-size:12px}
.btn[disabled]{opacity:.45;cursor:default}
.swrow{display:flex;justify-content:space-between;align-items:center;padding:6px 0;border-top:1px dashed var(--line);margin-top:8px;font-size:13px}
.sw{width:40px;height:22px;border-radius:999px;background:#cfc2b0;position:relative;border:0;padding:0}
.sw i{position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff;transition:left .15s;box-shadow:0 1px 2px rgba(0,0,0,.2)}
.sw.on{background:var(--green)}.sw.on i{left:20px}
.minirow{display:flex;justify-content:space-between;font-size:13px;padding:4px 0;border-bottom:1px dashed var(--line)}
.minirow:last-child{border:0}
.gp{margin-top:6px;font-size:12.5px;color:#5b5245;line-height:1.8}
.tabs{display:flex;gap:4px;background:#efe6da;padding:3px;border-radius:10px;margin:16px 0 12px;width:fit-content}
.tabs button{border:0;background:transparent;padding:6px 14px;border-radius:8px;color:#4b5563;font-size:13px}
.tabs button.on{background:#fffdf8;color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.08);font-weight:600}
.pane{display:none}.pane.on{display:block}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:7px 8px;border-bottom:1px solid var(--line);text-align:left}
th{color:var(--muted);font-weight:600;font-size:12px}
td.qty{text-align:right}
.sumrow{display:flex;gap:18px;font-size:12.5px;color:var(--muted);margin-bottom:8px}
#log{white-space:pre-wrap;font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#3d372f;background:#faf5ee;border:1px solid var(--line);border-radius:9px;padding:10px;max-height:420px;overflow:auto}
.cfg{display:flex;flex-direction:column;gap:8px;max-width:720px}
.cfg label{font-size:12px;color:var(--muted);margin-top:6px}
.cfg input,.cfg select,.cfg textarea{padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-size:13px;width:100%;background:#fffdf8}
.accrow{border:1px solid var(--line);border-radius:10px;padding:10px 12px;margin-bottom:8px;background:#fdf8f0}
.accrow .ah{display:flex;gap:8px;align-items:center;margin-bottom:6px}
.accrow .ah input{flex:1}
.accrow .en{display:flex;align-items:center;gap:4px;font-size:12px;color:var(--muted);white-space:nowrap}
.accrow .en input{width:auto;flex:none}
.accrow input{padding:7px 9px;border:1px solid var(--line);border-radius:8px;background:#fffdf8;font-size:13px}
.accrow textarea{width:100%;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:#fffdf8;font-size:12.5px;font-family:ui-monospace,Consolas,monospace;resize:vertical}
.hint{font-size:12px;color:var(--muted)}
.foot{display:flex;gap:8px;align-items:center;margin-top:10px}
#cfg-msg{font-size:12px;color:var(--green)}
</style></head><body>
<header class="topbar">
  <div class="brand"><span class="logo">HV</span><div><div class="title">HentaiVerse 挂机</div><div class="sub">自动战斗控制面板 · <span id="ver"></span></div></div></div>
  <nav class="accttabs" id="acctTabs"></nav>
  <div class="userchip"><span id="who"></span><button class="btn ghost" id="btnOut">退出</button></div>
</header>
<main>
  <div class="grid2">
    <div class="card">
      <h3>角色状态</h3>
      <div class="stats">
        <div class="stat"><div class="k">Credits</div><div class="v" id="v-cr">-</div></div>
        <div class="stat"><div class="k">等级</div><div class="v" id="v-lv">-</div></div>
        <div class="stat"><div class="k">体力</div><div class="v" id="v-st">-</div></div>
        <div class="stat"><div class="k">难度</div><div class="v small" id="v-diff">-</div></div>
        <div class="stat"><div class="k">可用经验</div><div class="v small" id="v-exp">-</div></div>
        <div class="stat"><div class="k">鲜血令牌</div><div class="v small" id="v-tok">-</div></div>
      </div>
      <div class="hint" id="arena-hint" style="margin-top:10px"></div>
    </div>
    <div class="card">
      <h3>主世界战斗</h3>
      <div class="wrow"><span class="wstat" id="wst">已停止</span><span class="hint" id="wupd"></span></div>
      <div class="foot">
        <button class="btn green" id="btnStart">启动</button>
        <button class="btn red" id="btnStop" disabled>停止</button>
        <button class="btn ghost" id="btnPush" title="立即把当前状态推送到消息">推送战报</button>
        <button class="btn ghost" id="btnRfsh" title="立刻去游戏读一次角色状态（体力/CR/经验）">刷新状态</button>
      </div>
      <div class="swrow"><span>自动清理（拆解已损坏的闲置装备换 scrap，能用的备件留着）</span><button class="sw" id="sw-clean"><i></i></button></div>
      <div class="swrow"><span>自动维修（只修品质 ≥ 设定下限的装备，下限在「设置」页；默认 中等 Average）</span><button class="sw" id="sw-repair"><i></i></button></div>
      <div class="swrow"><span>自动加点</span><button class="sw" id="sw-attr"><i></i></button></div>
    </div>
  </div>

  <div class="grid2" style="margin-top:14px">
    <div class="card">
      <h3>收益</h3>
      <div class="minirow"><span>本轮</span><span id="r-cyc">-</span></div>
      <div class="minirow"><span>今日</span><span id="r-day">-</span></div>
      <div class="minirow"><span>累计获得</span><span id="r-tot">-</span></div>
      <div class="minirow"><span>净变化（相对起始）</span><span id="r-net">-</span></div>
      <div class="gp" id="gpbox">GP 行情加载中…</div>
    </div>
    <div class="card">
      <h3>快捷操作</h3>
      <div class="foot" style="flex-wrap:wrap">
        <button class="btn ghost" id="btnCsv">导出掉落 CSV</button>
        <button class="btn ghost" id="btnGp">刷新 GP 行情</button>
        <a class="btn ghost" href="/api/reload" onclick="return confirm('重启面板进程？')">重启面板</a>
      </div>
      <div class="hint" style="margin-top:10px">账号可以在「设置」里增删，每个账号单独一套 cookie / 统计 / 掉落。</div>
    </div>
  </div>

  <div class="tabs">
    <button data-t="drops" class="on">掉落统计</button>
    <button data-t="log">战斗日志</button>
    <button data-t="gear">装备</button>
    <button data-t="cfg">设置</button>
  </div>

  <section class="pane on" id="p-drops">
    <div class="card">
      <div class="sumrow"><span>主世界 <b id="d-kinds">0</b> 种 / <b id="d-count">0</b> 个</span><span>异世界 <b id="d-ik">0</b> 种 / <b id="d-ic">0</b> 个</span></div>
      <table><thead><tr><th style="width:44px">#</th><th>物品</th><th style="width:110px">类型</th><th class="qty">数量</th></tr></thead>
      <tbody id="d-body"></tbody></table>
      <div class="foot"><button class="btn ghost" id="btnDropClear">清空今日数据</button></div>
    </div>
  </section>

  <section class="pane" id="p-log"><div class="card"><div id="log"></div></div></section>

  <section class="pane" id="p-gear">
    <div class="card">
      <div class="sumrow"><span>已装备 <b id="g-count">0</b> 件</span><span id="g-upd" style="color:var(--muted)"></span></div>
      <table><thead><tr><th style="width:64px;text-align:center">槽位</th><th>装备</th><th style="width:120px;text-align:center">类型</th><th style="width:112px;text-align:center">品质</th><th style="width:56px;text-align:center">耐久</th><th style="width:160px">建议</th><th style="width:84px;text-align:center">预计售价</th><th style="width:56px;text-align:center">出售</th></tr></thead>
      <tbody id="g-body"></tbody></table>
    </div>
    <div class="card" style="margin-top:12px">
      <div class="sumrow"><span>未装备（背包里） <b id="g2-count">0</b> 件</span></div>
      <table><thead><tr><th style="width:64px;text-align:center">槽位</th><th>装备</th><th style="width:120px;text-align:center">类型</th><th style="width:112px;text-align:center">品质</th><th style="width:56px;text-align:center">耐久</th><th style="width:160px">建议</th><th style="width:84px;text-align:center">预计售价</th><th style="width:56px;text-align:center">出售</th></tr></thead>
      <tbody id="g2-body"></tbody></table>
      <div class="foot"><button class="btn ghost" id="btnGear">刷新装备</button><span class="hint" style="margin-left:8px">规则：同槽位 ≥2 件才「留好卖差」；只有 1 件就不卖。售价：背包里的取卖店实价（无≈），身上的不在卖店列表 → 用同批参考价（≈）</span></div>
    </div>
  </section>

  <section class="pane" id="p-cfg">
    <div class="card">
      <h3>账号（每个账号一个 cookie）</h3>
      <div id="accList"></div>
      <button class="btn ghost" id="btnAccAdd">＋ 添加账号</button>
      <h3 style="margin-top:18px">全局设置</h3>
      <div class="cfg">
        <label>HV 请求代理（proxy）</label><input id="cfg-proxy" placeholder="http://127.0.0.1:8080">
        <label>e-hentai 代理（eh_proxy：Dawn 奖励 / GP 行情用）</label><input id="cfg-ehproxy" placeholder="http://127.0.0.1:8081">
        <label>体力阈值（min_stamina）</label><input id="cfg-min" type="number" min="0" max="99">
        <label>自动维修品质下限（repair_min_q：只修 ≥ 该品质的装备）</label><select id="cfg-repairq"><option value="1">1 粗糙（Crude）</option><option value="2">2 普通（Fair）</option><option value="3">3 中等（Average）</option><option value="4">4 上等（Superior）</option><option value="5">5 精良（Exquisite）</option><option value="6">6 史诗（Magnificent）</option><option value="7">7 传奇（Legendary）</option><option value="8">8 无双（Peerless）</option></select>
        <label>只修稀有档装备（repair_rare_only：仅 Phase / Shade / Power 档）</label><select id="cfg-repairrare"><option value="0">否（按上面的品质下限）</option><option value="1">是（只修稀有档）</option></select>
        <label>花钱控制方式（spend_mode）</label><select id="cfg-spendmode" onchange="updSpendUi()"><option value="daily">按当天余额控制（daily：今天赚的 − 今天已花）</option><option value="total">按总余额控制（total：余额 − cr_floor）</option><option value="both">两者都看，取更严（both）</option></select>
        <label id="dailyfloor-label">当天余额保留线（daily_floor）</label><input id="cfg-dailyfloor" type="number" min="0" step="50">
        <label id="crfloor-label">总余额保留线（cr_floor）</label><input id="cfg-crfloor" type="number" min="0" step="50">
        <div class="hint" id="spend-hint" style="margin:-4px 0 8px"></div>
        <label>状态轮询间隔（poll_sec，秒：等体力/空闲时多久抓一次状态）</label><input id="cfg-poll" type="number" min="30" max="3600" step="30">
        <label>每日自动运行时间（run_at，HH:MM，北京时间：到点自动跑一轮；不连续模式就靠它）</label><input id="cfg-runat" type="time">
        <label>连续模式（auto_loop：有收益就继续，体力不足等回复）</label>
        <select id="cfg-loop"><option value="1">开</option><option value="0">关</option></select>
        <label>小马验证（riddle.enabled）</label><select id="cfg-riddle"><option value="1">开</option><option value="0">关</option></select>
        <label>小马验证接口地址（riddle.base_url）</label><input id="cfg-rbase">
        <label>小马验证模型（riddle.model）</label><input id="cfg-rmodel">
        <label>小马验证密钥（riddle.api_key，留空不改）</label><input id="cfg-rkey" type="password">
        <label>消息推送（notify.enabled）</label><select id="cfg-notify"><option value="1">开</option><option value="0">关</option></select>
        <label>推送 Webhook 地址（notify.webhook_url，留空不改）</label><input id="cfg-nurl">
        <label>推送标题（notify.title）</label><input id="cfg-ntitle">
        <label>面板登录账号（auth.username）</label><input id="cfg-user">
        <label>面板登录密码（auth.password，留空不改）</label><input id="cfg-pass" type="password">
        <div class="foot"><button class="btn primary" id="btnSave">保存设置</button><span id="cfg-msg"></span></div>
      </div>
    </div>
  </section>
</main>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let S={accts:[],sel:localStorage.getItem('hv_acct')||'',cfg:null};
function fmt(n){return n==null?'-':Number(n).toLocaleString();}
async function jget(u){const r=await fetch(u);return r.json();}
async function jpost(u,b){const r=await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});return r.json();}

function renderTabs(){
  const el=$('acctTabs');el.innerHTML='';
  for(const a of S.accts){
    const b=document.createElement('button');b.textContent=a.name;b.dataset.id=a.id;
    if(a.id===S.sel)b.className='on';
    b.onclick=()=>{S.sel=a.id;localStorage.setItem('hv_acct',a.id);refresh();loadDrops();loadGp();};
    el.appendChild(b);
  }
}
var SLOT_ZH={1:'主手',2:'副手',11:'身体',12:'腿',13:'头',14:'手',15:'脚'};
var DIFF_ZH={normal:'普通',hard:'困难',nightmare:'噩梦',hell:'地狱',nintendo:'任天堂',iwbth:'IWBTH',pfudor:'彩虹小马'};
var DIFF_MULT={normal:1,hard:2,nightmare:3,hell:5,nintendo:10,iwbth:15,pfudor:20};
function diffLabel(d){if(!d)return '-';var k=String(d).toLowerCase();if(DIFF_ZH[k])return DIFF_ZH[k]+'（'+d+'）×'+DIFF_MULT[k];return d;}
function cur(){return S.accts.find(a=>a.id===S.sel)||S.accts[0]||null;}

async function refresh(){
 try{
  const d=await jget('/api/state');S.accts=d.accounts||[];
  if(d.version)$('ver').textContent='v'+d.version;
  if(!S.accts.find(a=>a.id===S.sel)){S.sel=(S.accts[0]||{}).id||'';if(S.sel)localStorage.setItem('hv_acct',S.sel);}
  renderTabs();
  const a=cur();if(!a)return;
  const st=a.stats||{};const w=a.worlds.main||{};
  $('v-cr').textContent=fmt(st.credits);$('v-lv').textContent=st.level??'-';$('v-st').textContent=st.stamina??'-';
  $('v-diff').textContent=diffLabel(st.difficulty);$('v-exp').textContent=fmt(st.exp);$('v-tok').textContent=st.tokens??'-';
  $('wst').textContent=w.running?'运行中':(w.status||'已停止');$('wst').className='wstat'+(w.running?' run':'');
  $('wupd').textContent=a.updated?('更新于 '+new Date(a.updated*1000).toLocaleTimeString()):'';
  if(a.arena&&$('arena-hint'))$('arena-hint').textContent='竞技场保底（按等级自动）：Lv '+a.arena.level+' 可打 '+a.arena.count+' 场 / '+a.arena.rounds+' 回合 ≈ '+a.arena.cost+' 体力 → 压榨界下限：今天未打竞技场时 = '+a.arena.min+'+'+a.arena.need+'='+a.arena.floor+'；今天打完后回到 '+a.arena.min+'，临近 8:00 自动抬回 '+a.arena.floor+'（按 1 点/小时倒推）';
  if(a.gf&&a.gf.stats&&$('arena-hint')){const M={normal:1,hard:2,nightmare:3,hell:5,nintendo:10,iwbth:15,pfudor:20};const parts=Object.keys(a.gf.stats).map(k=>{const x=a.gf.stats[k];const avg=x.n?x.sum/x.n:0;return k+' 均'+Math.round(avg)+'回合×'+(M[k]||1)+'='+Math.round(avg*(M[k]||1));});if(parts.length)$('arena-hint').textContent+=' ｜ 压榨界难度评分：'+parts.join('；');}
  $('btnStart').disabled=!!w.running;$('btnStop').disabled=!w.running;
  document.querySelectorAll('.sw').forEach(x=>{});
  $('sw-clean').classList.toggle('on',d.options.auto_clean);$('sw-attr').classList.toggle('on',d.options.auto_attr);if($('sw-repair'))$('sw-repair').classList.toggle('on',d.options.auto_repair!==false);
  $('log').textContent=(d.logs||[]).join('\n');
  $('r-cyc').textContent=a.cycle?`胜负 ${a.cycle.wins}/${a.cycle.losses} · CR +${fmt(a.cycle.cr)} · EXP +${fmt(a.cycle.exp)} ｜ 掉落 ${a.cycle.drops||0}`:'-';
  $('r-day').textContent=a.today?`CR +${fmt(a.today.credits)} · EXP +${fmt(a.today.exp)} · 掉落 ${fmt(a.today.items)}`+(a.today.budget!=null?` · 今日可花 ${fmt(a.today.budget)}`:'') : '-';
  $('r-tot').textContent=a.total?`CR +${fmt(a.total.credits)} · 胜负 ${a.total.wins}/${a.total.losses} · 轮 ${a.total.cycles}（自 ${a.total.since||'-'}）`:'-';
  $('r-net').textContent=(a.total&&a.total.start_credits!=null)?`${a.total.net>=0?'+':''}${fmt(a.total.net)}（起始 ${fmt(a.total.start_credits)} · 花费 ${fmt(a.total.spent||0)} · 统计外收入 ${fmt(a.total.other_credits||0)}）`:'-';
 }catch(e){}
}
async function loadDrops(){
 try{const a=cur();if(!a)return;const d=await jget('/api/drops?acct='+encodeURIComponent(a.id));
  let items=Object.entries(d.items||{}).sort((x,y)=>y[1].count-x[1].count);
  $('d-kinds').textContent=items.length;$('d-count').textContent=items.reduce((s,[,v])=>s+v.count,0);
  $('d-ik').textContent=Object.keys(d.items_isekai||{}).length;
  $('d-ic').textContent=Object.values(d.items_isekai||{}).reduce((s,v)=>s+v.count,0);
  let rows=items.map(([n,v],i)=>`<tr><td>${i+1}</td><td>${esc(n)}</td><td>${esc(v.type||'材料')}</td><td class="qty">${v.count}</td></tr>`).join('');
  rows+=`<tr><td>${items.length+1}</td><td>游戏币（Credits）</td><td>CR</td><td class="qty">${fmt(d.credits)}</td></tr>`;
  rows+=`<tr><td>${items.length+2}</td><td>经验（EXP）</td><td>EXP</td><td class="qty">${fmt(d.exp)}</td></tr>`;
  $('d-body').innerHTML=rows||'<tr><td colspan="4" style="color:var(--muted)">暂无</td></tr>';
 }catch(e){}
}
async function loadGp(force){
 try{const a=cur();const q=(a?'acct='+encodeURIComponent(a.id)+'&':'')+(force?'refresh=1':'');
  const d=await jget('/api/gp?'+q);const t=d.rate||{};const avg=t.avg;
  if(!avg){$('gpbox').textContent='GP 行情暂无';return;}
  const f=c=>{const v=Number(c||0)*1000/avg;return v>=1000?(v/1000).toFixed(1)+' kGP':Math.round(v)+' GP';};
  $('gpbox').innerHTML=`<b>GP 行情</b>（24h 均价 ${avg} CR/kGP ｜ 低 ${t.low} ｜ 高 ${t.high}）<br>今日获得可换 <b>${f(d.day_cr)}</b> ｜ 当前余额可换 <b>${f(d.credits)}</b> ｜ 累计获得可换 <b>${f(d.total_cr)}</b><br><span style="color:var(--muted)">手动挂单参考：买单 200 / 卖单 205（1% 手续费）</span>`;
 }catch(e){$('gpbox').textContent='GP 行情加载失败';}
}
async function loadCfg(){
 const c=await jget('/api/config');S.cfg=c;
 $('cfg-proxy').value=c.proxy||'';$('cfg-ehproxy').value=c.eh_proxy||'';
 $('cfg-min').value=c.min_stamina??70;$('cfg-repairq').value=String(c.repair_min_q??3);$('cfg-repairrare').value=c.repair_rare_only?'1':'0';$('cfg-crfloor').value=c.cr_floor??200;$('cfg-dailyfloor').value=c.daily_floor??0;$('cfg-spendmode').value=c.spend_mode||'daily';$('cfg-poll').value=c.poll_sec??300;$('cfg-runat').value=c.run_at||'08:00';updSpendUi();$('cfg-loop').value=(c.auto_loop===false)?'0':'1';
 const rd=c.riddle||{};$('cfg-riddle').value=rd.enabled?'1':'0';$('cfg-rbase').value=rd.base_url||'';$('cfg-rmodel').value=rd.model||'';
 $('cfg-rkey').value='';$('cfg-rkey').placeholder=c.riddle_key_set?'已设置，留空不改':'';
 const nf=c.notify||{};$('cfg-notify').value=nf.enabled?'1':'0';$('cfg-ntitle').value=nf.title||'';
 $('cfg-nurl').value='';$('cfg-nurl').placeholder=c.notify_url_set?'已设置，留空不改':'';
 const au=c.auth||{};$('cfg-user').value=au.username||'';$('cfg-pass').value='';$('cfg-pass').placeholder=au.password_set?'已设置，留空不改':'';
 const el=$('accList');el.innerHTML='';
 for(const a of (c.accounts||[])) el.appendChild(accRow(a));
}
function updSpendUi(){
 const m=$('cfg-spendmode').value, dl=$('dailyfloor-label'), di=$('cfg-dailyfloor'), cl=$('crfloor-label'), ci=$('cfg-crfloor'), h=$('spend-hint');
 const set=(el,dis)=>{el.disabled=dis;el.style.opacity=dis?.45:1;};
 if(m==='daily'){
  dl.textContent='当天余额保留线（daily_floor：今天至少要净增这么多 CR，0=只要不亏就行）'; set(di,false);
  cl.textContent='总余额保留线（cr_floor，当前按当天余额控制 → 不生效）'; set(ci,true);
  h.textContent='当前规则：今日可花 = 今天赚的 CR − 今天已花 − daily_floor。今日可花额度显示在首页「今日」那行。';
 }else if(m==='total'){
  dl.textContent='当天余额保留线（daily_floor，当前按总余额控制 → 不生效）'; set(di,true);
  cl.textContent='总余额保留线（cr_floor：可花 = 余额 − cr_floor）'; set(ci,false);
  h.textContent='当前规则：今日可花 = 总余额 − cr_floor。今日可花额度显示在首页「今日」那行。';
 }else{
  dl.textContent='当天余额保留线（daily_floor：今天至少要净增这么多 CR）'; set(di,false);
  cl.textContent='总余额保留线（cr_floor：余额 − cr_floor）'; set(ci,false);
  h.textContent='当前规则：今日可花 = min(今天赚的 CR − 今天已花 − daily_floor, 总余额 − cr_floor)。今日可花额度显示在首页「今日」那行。';
 }
}
function accRow(a){
 const d=document.createElement('div');d.className='accrow';d.dataset.id=a.id||'';
 const stt=a.level?(`Lv ${a.level} · 体力 ${a.stamina??'-'} · CR ${fmt(a.credits)}`+(a.running?' · 运行中':'')):'';
 d.innerHTML=`<div class="ah"><input class="an" value="${esc(a.name||'')}" placeholder="账号名">
   <span class="hint">${a.cookie_set?('cookie 已设置（尾 '+a.cookie_tail+'）'):'cookie 未设置'}</span>
   <label class="en"><input type="checkbox" class="aen" ${a.enabled!==false?'checked':''}> 启用</label>
   <button class="btn ghost del">删除</button></div>
 <div class="hint" style="margin-bottom:6px">${stt}</div>
 <textarea class="ac" rows="2" placeholder="留空=不改；粘贴整串 cookie"></textarea>`;
 d.querySelector('.del').onclick=()=>{if(confirm('删除这个账号？'))d.remove();};
 return d;
}
$('btnAccAdd').onclick=()=>{$('accList').appendChild(accRow({id:'',name:'',cookie_set:false}));};
async function saveCfg(){
 const accs=[...$('accList').querySelectorAll('.accrow')].map(r=>({id:r.dataset.id,name:r.querySelector('.an').value.trim(),cookie:r.querySelector('.ac').value.trim(),enabled:r.querySelector('.aen').checked}));
 const b={proxy:$('cfg-proxy').value.trim(),eh_proxy:$('cfg-ehproxy').value.trim(),min_stamina:Number($('cfg-min').value||70),repair_min_q:Number($('cfg-repairq').value||3),repair_rare_only:$('cfg-repairrare').value==='1',cr_floor:Number($('cfg-crfloor').value||200),daily_floor:Number($('cfg-dailyfloor').value||0),spend_mode:$('cfg-spendmode').value,poll_sec:Number($('cfg-poll').value||300),run_at:($('cfg-runat').value||'08:00'),
  auto_loop:$('cfg-loop').value==='1',accounts:accs,
  riddle:{enabled:$('cfg-riddle').value==='1',base_url:$('cfg-rbase').value.trim(),model:$('cfg-rmodel').value.trim()},
  notify:{enabled:$('cfg-notify').value==='1',title:$('cfg-ntitle').value.trim()},
  auth:{username:$('cfg-user').value.trim()}};
 const rk=$('cfg-rkey').value.trim();if(rk)b.riddle.api_key=rk;
 const nu=$('cfg-nurl').value.trim();if(nu)b.notify.webhook_url=nu;
 const np=$('cfg-pass').value.trim();if(np)b.auth.password=np;
 const d=await jpost('/api/config',b);
 $('cfg-msg').textContent=d.ok?'已保存（立即生效）':('保存失败：'+(d.error||''));
 if(d.ok){await loadCfg();refresh();}
}
async function loadGear(force){
 const a=cur(); if(!a) return;
 try{
  const d=await jget('/api/gear?acct='+encodeURIComponent(a.id)+'&refresh='+(force?1:0));
  const eq=d.equipped||[], sp=d.spare||[];
  if(!eq.length && !sp.length && !force){return loadGear(true);}
  $('g-count').textContent=eq.length; $('g2-count').textContent=sp.length;
  $('g-upd').textContent=d.ts?('更新于 '+new Date(d.ts*1000).toLocaleTimeString()):'';
  const bi=(zh,en)=>zh?`<div>${esc(zh)}</div><div style="color:var(--muted);font-size:11px;line-height:1.25">${esc(en||'')}</div>`:esc(en||'');
  const row=r=>`<tr><td style="text-align:center">${bi(SLOT_ZH[r.slot]||r.slot,String(r.slot))}</td><td>${bi(r.name_zh,r.name)}</td><td style="text-align:center">${bi(r.type_zh,r.type)}</td><td style="text-align:center">${bi(r.qname_zh,r.qname)}</td><td style="text-align:center">${r.cond==null?'-':r.cond+'%'}</td><td>${esc(r.advice||'')}</td><td style="text-align:center">${r.price?((r.exact?'':'≈')+r.price+' C'):'-'}</td><td style="text-align:center">${r.url?`<a href="${esc(r.url)}" target="_blank" rel="noopener">去卖</a>`:'-'}</td></tr>`;
  $('g-body').innerHTML=eq.map(row).join('')||'<tr><td colspan="8" style="color:var(--muted)">暂无（点刷新装备）</td></tr>';
  $('g2-body').innerHTML=sp.map(row).join('')||'<tr><td colspan="8" style="color:var(--muted)">无</td></tr>';
 }catch(e){$('g-body').innerHTML='<tr><td colspan="8">加载失败</td></tr>';}
}
$('btnGear').onclick=()=>loadGear(true);
$('btnRfsh').onclick=async()=>{const a=cur();if(!a)return;const r=await jget('/api/refresh?acct='+encodeURIComponent(a.id));refresh();if(!r.ok)alert('刷新失败：'+(r.error||''));};
document.querySelectorAll('.tabs button').forEach(t=>t.onclick=()=>{
  document.querySelectorAll('.tabs button').forEach(x=>x.classList.remove('on'));t.classList.add('on');
  document.querySelectorAll('.pane').forEach(p=>p.classList.toggle('on',p.id==='p-'+t.dataset.t));
  if(t.dataset.t==='cfg')loadCfg();
  if(t.dataset.t==='gear')loadGear(false);
});
$('btnStart').onclick=()=>{const a=cur();if(a)jpost('/api/start',{acct:a.id,world:'main'}).then(refresh);};
$('btnStop').onclick=()=>{const a=cur();if(a)jpost('/api/stop',{acct:a.id,world:'main'}).then(refresh);};
$('btnPush').onclick=()=>{const a=cur();if(a){jpost('/api/notify',{acct:a.id,world:'main'});$('btnPush').textContent='已排队';setTimeout(()=>$('btnPush').textContent='推送战报',1500);}};
$('sw-clean').onclick=()=>{const b=$('sw-clean');b.classList.toggle('on');jpost('/api/options',{auto_clean:b.classList.contains('on')});};
$('sw-attr').onclick=()=>{const b=$('sw-attr');b.classList.toggle('on');jpost('/api/options',{auto_attr:b.classList.contains('on')});};
$('sw-repair').onclick=()=>{const b=$('sw-repair');b.classList.toggle('on');jpost('/api/options',{auto_repair:b.classList.contains('on')});};
$('btnCsv').onclick=()=>{const a=cur();location.href='/api/drops/export'+(a?'?acct='+encodeURIComponent(a.id):'');};
$('btnGp').onclick=()=>loadGp(true);
$('btnDropClear').onclick=()=>{const a=cur();if(a&&confirm('清空今日数据？'))jpost('/api/drops/clear',{acct:a.id}).then(loadDrops);};
$('btnSave').onclick=saveCfg;
$('btnOut').onclick=()=>jpost('/api/logout').then(()=>location.href='/');
setInterval(refresh,2000);setInterval(loadDrops,5000);setInterval(()=>loadGp(),60000);
refresh();loadDrops();loadGp();
</script></body></html>'''


LOGIN_PAGE = r'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>登录 · HV 挂机面板</title>
<style>
:root{--bg:#f7f2ec;--card:#fffdf8;--ink:#2b2620;--muted:#8d8378;--line:#ece2d6;--accent:#c2703f}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:var(--bg);color:var(--ink);
 font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif}
.box{width:min(92vw,360px);background:var(--card);border:1px solid var(--line);border-radius:14px;padding:28px 26px 24px;
 box-shadow:0 6px 24px rgba(90,70,45,.10)}
.brand{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.logo{width:36px;height:36px;border-radius:9px;background:var(--accent);color:#fff;display:grid;place-items:center;font-weight:700;font-size:14px}
h1{margin:0;font-size:17px;font-weight:650}
.sub{color:var(--muted);font-size:12px;margin-bottom:18px}
label{display:block;font-size:12px;color:var(--muted);margin:14px 0 6px}
input{width:100%;padding:10px 12px;border-radius:9px;border:1px solid var(--line);background:#fffdf8;font-size:14px;outline:none}
input:focus{border-color:var(--accent)}
button{width:100%;margin-top:20px;padding:10px;border:0;border-radius:9px;background:var(--accent);color:#fff;font-size:14px;font-weight:600;cursor:pointer}
button:disabled{opacity:.6}
.err{margin-top:12px;font-size:12.5px;color:#c94a3b;min-height:16px}
</style></head><body>
<form class="box" onsubmit="return login(event)">
  <div class="brand"><span class="logo">HV</span><h1>HentaiVerse 挂机</h1></div>
  <div class="sub">请登录后使用</div>
  <label>账号</label><input id="u" autocomplete="username" autofocus>
  <label>密码</label><input id="p" type="password" autocomplete="current-password">
  <button id="b">登录</button>
  <div class="err" id="msg"></div>
</form>
<script>
async function login(e){
  e.preventDefault();const b=document.getElementById('b');b.disabled=true;document.getElementById('msg').textContent='';
  try{
    const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({username:document.getElementById('u').value,password:document.getElementById('p').value})});
    if(r.ok){location.href='/';return;}
    document.getElementById('msg').textContent='账号或密码不对';
  }catch(err){document.getElementById('msg').textContent='连接失败';}
  b.disabled=false;return false;
}
</script></body></html>'''


class H(BaseHTTPRequestHandler):
    server_version = 'hv-panel/3.0'

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(b)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(b)

    def _authed(self):
        _, p = _auth_cfg()
        if not p:
            return True
        ck = self.headers.get('Cookie') or ''
        m = re.search(r'(?:^|;\s*)hv_sess=([a-f0-9]+)', ck)
        if not m:
            return False
        return _SESSIONS.get(m.group(1), 0) > time.time()

    def _acct_or_first(self, qs):
        aid = ''
        if isinstance(qs, dict):
            v = qs.get('acct')
            aid = v[0] if isinstance(v, list) and v else (v or '')
        a = ACCOUNTS.get(aid) if aid else None
        if a is None and ACCOUNTS:
            a = next(iter(ACCOUNTS.values()))
        return a

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query or '')
        if not self._authed():
            if u.path in ('/', '/index.html'):
                b = LOGIN_PAGE.encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.send_header('Content-Length', str(len(b)))
                self.end_headers()
                self.wfile.write(b)
            else:
                self._json({'error': 'unauthorized'}, 401)
            return
        if u.path in ('/', '/index.html'):
            b = PAGE.encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == '/api/state':
            accts = []
            for a in ACCOUNTS.values():
                _roll_drops(a['drops'])
                d = a['drops']
                t = a['totals']
                accts.append({'id': a['id'], 'name': a['name'], 'worlds': a['state']['worlds'],
                              'stats': a['state']['stats'], 'updated': a['state']['updated'],
                              'cycle': a['cycle'],
                              'gear': a['state'].get('gear') or {},
                              'gf': {'stats': (t.get('gf_stats') or {}), 'arena_diff': t.get('arena_diff')},
                              'arena': _arena_of(a['state']['stats'].get('level')),
                              'today': {'credits': d.get('credits', 0), 'exp': d.get('exp', 0),
                                        'items': sum(v.get('count', 0) for v in (d.get('items') or {}).values()),
                                        'spent': (t.get('day_spent', 0) if t.get('day_spent_date') == time.strftime('%Y-%m-%d') else 0),
                                        'budget': _budget_for(a)},
                              'total': {'credits': t.get('credits', 0), 'exp': t.get('exp', 0),
                                        'wins': t.get('wins', 0), 'losses': t.get('losses', 0),
                                        'cycles': t.get('cycles', 0), 'since': t.get('since', ''),
                                        'start_credits': t.get('start_credits'),
                                        'spent': t.get('spent', 0),
                                        'other_credits': t.get('other_credits', 0),
                                        'net': ((a['state']['stats'].get('credits') or 0)
                                                - (t.get('start_credits') or 0))}})
            self._json({'accounts': accts, 'options': OPTIONS, 'logs': _logs[-80:], 'version': VERSION})
        elif u.path == '/api/drops':
            a = self._acct_or_first(qs)
            if a:
                _roll_drops(a['drops'])
            self._json(a['drops'] if a else {})
        elif u.path == '/api/config':
            c = CFG
            out = {}
            for k in ('proxy', 'eh_proxy', 'min_stamina', 'auto_loop', 'cr_floor', 'daily_floor', 'spend_mode', 'poll_sec', 'run_at', 'character', 'repair_min_q', 'repair_rare_only'):
                out[k] = c.get(k)
            if not re.match(r'^\d{1,2}:\d{2}$', str(out.get('run_at') or '')):
                out['run_at'] = '08:00'
            out['cr_floor'] = int(c.get('cr_floor', 200) or 0)
            out['daily_floor'] = _daily_floor()
            out['poll_sec'] = _poll_sec()
            out['repair_min_q'] = _repair_min_q()
            out['repair_rare_only'] = _repair_rare_only()
            if out.get('spend_mode') not in ('daily', 'total', 'both'):
                out['spend_mode'] = 'daily'
            out['accounts'] = [{'id': a['id'], 'name': a['name'],
                                'cookie_set': bool(a['cookie']),
                                'cookie_tail': (a['cookie'][-10:] if a['cookie'] else ''),
                                'enabled': bool(a.get('enabled', True)),
                                'level': a['state']['stats'].get('level'),
                                'stamina': a['state']['stats'].get('stamina'),
                                'credits': a['state']['stats'].get('credits'),
                                'running': any(x.get('running') for x in a['state']['worlds'].values())}
                               for a in ACCOUNTS.values()]
            rd = c.get('riddle') or {}
            out['riddle'] = {'enabled': bool(rd.get('enabled')), 'base_url': rd.get('base_url', ''),
                             'model': rd.get('model', '')}
            out['riddle_key_set'] = bool(rd.get('api_key'))
            nf = c.get('notify') or {}
            out['notify'] = {'enabled': bool(nf.get('enabled')), 'title': nf.get('title', '')}
            out['notify_url_set'] = bool(nf.get('webhook_url'))
            au = c.get('auth') or {}
            out['auth'] = {'username': au.get('username', ''), 'password_set': bool(au.get('password'))}
            self._json(out)
        elif u.path == '/api/refresh':
            a = self._acct_or_first(qs)
            if not a:
                self._json({'ok': False})
                return
            try:
                st = fetch_status(a['bot'])
                a['state']['stats'].update({k: v for k, v in st.items() if v is not None})
                a['state']['updated'] = int(time.time())
                self._json({'ok': True, 'stats': a['state']['stats']})
            except Exception as e:
                self._json({'ok': False, 'error': str(e)[:120]})
        elif u.path == '/api/gear':
            a = self._acct_or_first(qs)
            if not a:
                self._json({'items': []})
                return
            g = a['state'].get('gear') or {}
            if qs.get('refresh'):
                try:
                    snap = gear_snapshot(a['bot'])
                    g = {'ts': int(time.time()), 'equipped': snap.get('equipped', []),
                         'spare': snap.get('spare', [])}
                    a['state']['gear'] = g
                except Exception as e:
                    self._json({'error': str(e)[:120], 'equipped': [], 'spare': []})
                    return
            self._json(g)
        elif u.path == '/api/gp':
            a = self._acct_or_first(qs)
            r = fetch_gp_rate(force=bool(qs.get('refresh')))
            st = a['state']['stats'] if a else {}
            dr = a['drops'] if a else {}
            tt = a['totals'] if a else {}
            self._json({'rate': r or {}, 'credits': st.get('credits') or 0,
                        'day_cr': dr.get('credits', 0), 'total_cr': tt.get('credits', 0)})
        elif u.path == '/api/drops/export':
            a = self._acct_or_first(qs)
            d = a['drops'] if a else {'items': {}, 'credits': 0, 'exp': 0}
            lines = ['name,type,count']
            for n, v in d['items'].items():
                lines.append('"%s",%s,%s' % (n, v['type'], v['count']))
            lines.append('"Credits",CR,%s' % d['credits'])
            lines.append('"Experience",EXP,%s' % d['exp'])
            b = ('\n'.join(lines)).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/csv; charset=utf-8')
            self.send_header('Content-Disposition', 'attachment; filename="hv-drops.csv"')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path == '/api/reload':
            self._json({'ok': True})
            os.execv('/usr/local/bin/python3', ['python3', str(Path(__file__))])
        else:
            self._json({'error': 'not found'}, 404)

    def do_POST(self):
        n = int(self.headers.get('Content-Length') or 0)
        try:
            data = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            data = {}
        if self.path == '/api/login':
            if _check_login(data.get('username'), data.get('password')):
                tok = _new_session()
                b = json.dumps({'ok': True}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(b)))
                self.send_header('Set-Cookie', 'hv_sess=%s; Path=/; Max-Age=%d; HttpOnly' % (tok, 86400 * 7))
                self.end_headers()
                self.wfile.write(b)
            else:
                self._json({'error': '账号或密码不对'}, 401)
            return
        if self.path == '/api/logout':
            ck = self.headers.get('Cookie') or ''
            m = re.search(r'(?:^|;\s*)hv_sess=([a-f0-9]+)', ck)
            if m:
                _SESSIONS.pop(m.group(1), None)
            b = json.dumps({'ok': True}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.send_header('Set-Cookie', 'hv_sess=; Path=/; Max-Age=0; HttpOnly')
            self.end_headers()
            self.wfile.write(b)
            return
        if not self._authed():
            self._json({'error': 'unauthorized'}, 401)
            return
        if self.path == '/api/start':
            a = ACCOUNTS.get(data.get('acct') or '')
            world = data.get('world', 'main')
            if not a:
                self._json({'error': 'no such account'}, 400)
                return
            if not a.get('enabled', True):
                self._json({'error': '账号已禁用'}, 400)
                return
            if world not in a['state']['worlds']:
                self._json({'error': 'bad world'}, 400)
                return
            if not a['state']['worlds'][world]['running']:
                a['state']['worlds'][world]['running'] = True
                a['state']['worlds'][world]['status'] = '排队中'
                _commands.put((a['id'], world))
            self._json({'ok': True})
        elif self.path == '/api/stop':
            a = ACCOUNTS.get(data.get('acct') or '')
            w = data.get('world', 'main')
            if a:
                a['stop'][w] = True
                a['state']['worlds'][w]['status'] = '停止中'
            self._json({'ok': True})
        elif self.path == '/api/config':
            try:
                global MIN_STAMINA
                new = dict(CFG)
                for k in ('proxy', 'eh_proxy', 'character'):
                    if k in data and isinstance(data[k], str):
                        new[k] = data[k].strip()
                if 'min_stamina' in data:
                    try:
                        new['min_stamina'] = int(data['min_stamina'])
                    except Exception:
                        pass
                if 'auto_loop' in data:
                    new['auto_loop'] = bool(data['auto_loop'])
                if 'cr_floor' in data:
                    try:
                        new['cr_floor'] = max(0, int(data['cr_floor']))
                    except Exception:
                        pass
                if data.get('spend_mode') in ('daily', 'total', 'both'):
                    new['spend_mode'] = data['spend_mode']
                if 'daily_floor' in data:
                    try:
                        new['daily_floor'] = max(0, int(data['daily_floor']))
                    except Exception:
                        pass
                if 'poll_sec' in data:
                    try:
                        new['poll_sec'] = max(30, min(3600, int(data['poll_sec'])))
                    except Exception:
                        pass
                if 'repair_min_q' in data:
                    try:
                        new['repair_min_q'] = max(1, min(8, int(data['repair_min_q'])))
                    except Exception:
                        pass
                if 'repair_rare_only' in data:
                    new['repair_rare_only'] = bool(data['repair_rare_only'])
                if 'run_at' in data:
                    _ra = str(data.get('run_at') or '').strip()
                    if re.match(r'^\d{1,2}:\d{2}$', _ra):
                        _h, _m = [int(x) for x in _ra.split(':')]
                        if 0 <= _h < 24 and 0 <= _m < 60:
                            new['run_at'] = '%02d:%02d' % (_h, _m)
                accs_in = data.get('accounts')
                if isinstance(accs_in, list):
                    old = {a['id']: a for a in _acct_list()}
                    lst = []
                    for i, a in enumerate(accs_in):
                        if not isinstance(a, dict):
                            continue
                        aid = str(a.get('id') or '').strip() or ('a' + secrets.token_hex(3))
                        ck = (a.get('cookie') or '').strip() or (old.get(aid, {}).get('cookie') or '')
                        nm = (a.get('name') or '').strip() or ('账号%d' % (i + 1))
                        if not ck:
                            continue
                        lst.append({'id': aid, 'name': nm, 'cookie': ck,
                                    'enabled': bool(a.get('enabled', True))})
                    if lst:
                        new['accounts'] = lst
                        new.pop('eh_cookie', None)
                rd = dict(new.get('riddle') or {})
                if isinstance(data.get('riddle'), dict):
                    for k in ('enabled', 'base_url', 'model', 'api_key'):
                        if k in data['riddle'] and data['riddle'][k] not in (None, ''):
                            rd[k] = data['riddle'][k]
                new['riddle'] = rd
                nf = dict(new.get('notify') or {})
                if isinstance(data.get('notify'), dict):
                    for k in ('enabled', 'webhook_url', 'title'):
                        if k in data['notify'] and data['notify'][k] not in (None, ''):
                            nf[k] = data['notify'][k]
                new['notify'] = nf
                au = dict(new.get('auth') or {})
                if isinstance(data.get('auth'), dict):
                    if data['auth'].get('username'):
                        au['username'] = str(data['auth']['username']).strip()
                    if data['auth'].get('password'):
                        au['password'] = str(data['auth']['password'])
                new['auth'] = au
                tmp = HERE / 'config.json.tmp'
                tmp.write_text(json.dumps(new, ensure_ascii=False, indent=2), encoding='utf-8')
                try:
                    os.chmod(tmp, 0o660)
                except Exception:
                    pass
                os.replace(tmp, HERE / 'config.json')
                CFG.clear()
                CFG.update(new)
                MIN_STAMINA = int(CFG.get('min_stamina', 70))
                _init_accounts()
                for _a in ACCOUNTS.values():
                    _a['bot'].cookie = _a['cookie']
                    _a['bot'].opener = None
                log('配置已保存（账号/代理/阈值等已生效）')
                self._json({'ok': True})
            except Exception as e:
                self._json({'error': str(e)[:200]}, 500)
        elif self.path == '/api/options':
            for k, v in data.items():
                if isinstance(v, bool):
                    OPTIONS[k] = v
            _save_options()
            self._json({'ok': True, 'options': dict(OPTIONS)})
        elif self.path == '/api/notify':
            aid = data.get('acct') or (next(iter(ACCOUNTS), ''))
            if aid in ACCOUNTS:
                _notify_q.append((aid, data.get('world', 'main')))
            self._json({'ok': True})
        elif self.path == '/api/drops/clear':
            a = ACCOUNTS.get(data.get('acct') or '')
            if a:
                d = a['drops']
                d['items'] = {}
                d['items_isekai'] = {}
                d['credits'] = 0
                d['exp'] = 0
                try:
                    a['drops_path'].write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding='utf-8')
                except Exception:
                    pass
            self._json({'ok': True})
        else:
            self._json({'error': 'not found'}, 404)


if __name__ == '__main__':
    _init_accounts()
    if ACCOUNTS:
        _use(next(iter(ACCOUNTS)))
    threading.Thread(target=_worker, daemon=True).start()
    threading.Thread(target=_scheduler, daemon=True).start()
    print(f'[hv-panel] listening on 0.0.0.0:{PORT}', flush=True)
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
