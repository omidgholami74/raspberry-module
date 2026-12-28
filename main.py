#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
CryptoChart Client — ماژول رزبری پای زیرو
------------------------------------------
چرخهٔ کار:
  1) long-poll به سرور → پاسخ شامل کانفیگ + کندل‌ها + قیمت است
  2) اگر کانفیگ تغییر کرده باشد، بلافاصله رندر با تنظیمات جدید
  3) در خطای شبکه → صفحهٔ OFFLINE و تلاش مجدد با backoff

اجرا:  sudo python3 main.py --url https://YOUR-SERVER/path/backend
"""

import argparse
import json
import os
import random
import signal
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

from chart import ChartRenderer, Screen
from wifi import scan as wifi_scan, current as wifi_current, connect as wifi_connect, WifiReporter

# فایل بازار/آپدیت نیمه‌آپدیت یا خراب نباید کل ماژول را از کار بیندازد
# (قبلاً اگر tgju.py یا market.py سر جایش نبود، سرویس بالا نمی‌آمد و صفحه سیاه
# می‌ماند). حالا بدونه آن‌ها هم چارت با دادهٔ سرور بالا می‌آید.
try:
    from market import MarketFeed
except Exception as _e:
    MarketFeed = None
    MARKET_IMPORT_ERROR = f'{type(_e).__name__}: {_e}'
else:
    MARKET_IMPORT_ERROR = ''

try:
    import updater
    from updater import UpdateReporter
except Exception as _e:
    updater = None
    UpdateReporter = None
    UPDATER_IMPORT_ERROR = f'{type(_e).__name__}: {_e}'
else:
    UPDATER_IMPORT_ERROR = ''

# نمونه‌گیری قیمت تتر (ارزدیجیتال) هر ۳۰ ثانیه — حتی وقتی تتر انتخاب نشده،
# تا وقتی کاربر نمودار تتر/دلار را باز کرد تاریخچه آماده باشد.
try:
    import tether as tether_mod
except Exception as _e:
    tether_mod = None
    TETHER_IMPORT_ERROR = f'{type(_e).__name__}: {_e}'
else:
    TETHER_IMPORT_ERROR = ''

USER_AGENT = 'CryptoChart-Pi/1.0'
# سرور در مسیر سبک حداکثر ~۱ ثانیه نگه می‌دارد؛ تایم‌اوت کوتاه یعنی اتصال
# گیرکرده (وای‌فای ضعیف) حلقه را ۴۵ ثانیه قفل نمی‌کند و بازیابی سریع است.
POLL_WAIT = 12
RETRY_BASE = 2          # خطاهای کوتاه سریع جبران شوند (چارت روی صفحه می‌ماند)
RETRY_MAX = 15
PANE_BUDGET = 12        # سقف زمان فچ پنل‌های چندچارت در هر سیکل (ثانیه)
HEARTBEAT_EVERY = 8     # ثانیه — ضربان مستقل از poll/چارت؛ وب‌اپ همیشه «آنلاین» ببیند
HEARTBEAT_MAX_INFLIGHT = 2   # ضربه‌های گیرکرده (DNS/وای‌فای) انبار نشوند
HEARTBEAT_WIFI_EVERY = 30
UPDATE_CMD_AGE_S = 300       # سقف عمر فرمان آپدیت (ثانیه) — مثل backend/index.php
OFFLINE_GRACE_FAILS = 2      # یک خطای گذرا نباید فوراً نشانگر قرمز بدهد
IRAN_TZ_OFFSET = 3 * 3600 + 1800   # Asia/Tehran = UTC+03:30 (بدونdst)

# حلقهٔ خطاهای ماژول — در هر ضربان به سرور می‌رود تا در پنل باگ‌ها دیده شود
_ERRORS = deque(maxlen=12)
_ERRORS_LOCK = threading.Lock()


def record_error(source, msg, level='error'):
    """خطای ماژول را نگه می‌دارد؛ تکراری‌های ۴۵ ثانیه‌ای یکی می‌شوند."""
    msg = ' '.join(str(msg).split())[:200]
    if not msg:
        return
    now = time.time()
    with _ERRORS_LOCK:
        for e in reversed(_ERRORS):
            if e['source'] == source and e['msg'] == msg and now - e['ts'] < 45:
                e['ts'] = now
                e['count'] = int(e.get('count') or 1) + 1
                return
        _ERRORS.append({'ts': now, 'source': str(source), 'level': str(level),
                        'msg': msg, 'count': 1})


def errors_snapshot():
    with _ERRORS_LOCK:
        return [dict(e) for e in _ERRORS]


def log(msg):
    clock = time.strftime('%H:%M:%S', time.gmtime(time.time() + IRAN_TZ_OFFSET))
    print(f'[{clock}] {msg}', flush=True)


# قطعی گذرای TLS/اتصال (در وای‌فای ضعیف زیاد است) — یک بار دیگر امتحان شود
_TRANSIENT_HINTS = ('eof occurred', 'unexpected_eof', 'remotedisconnected',
                    'remote end closed', 'connection reset', 'connectionreset',
                    'connection aborted', 'broken pipe')


def is_transient_net_error(e):
    txt = ('%s: %s' % (type(e).__name__, e)).lower()
    return any(h in txt for h in _TRANSIENT_HINTS)


class ApiClient:
    """کلاینت HTTP سبک روی urllib — بدون وابستگی خارجی."""

    def __init__(self, base_url, timeout=30):
        self.base = base_url.rstrip('/')
        self.timeout = timeout

    @staticmethod
    def _retryable(e):
        """خطای شبکهٔ گذرا؟ (HTTPError پاسخ سرور است نه قطعی → تکرار نشود)"""
        if isinstance(e, urllib.error.HTTPError):
            return False
        return is_transient_net_error(e) or isinstance(e, NET_ERRORS)

    def _fetch(self, url, timeout):
        req = urllib.request.Request(url, headers={
            'User-Agent': USER_AGENT,
            'Accept': 'application/json',
            'Connection': 'close',
        })
        for attempt in (0, 1):
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read().decode('utf-8', 'replace')
                break
            except Exception as e:
                # قطعی گذرای TLS/شبکه (وای‌فای ضعیف) یک بار سریع دوباره زده می‌شود
                if attempt == 0 and self._retryable(e):
                    time.sleep(0.4)
                    continue
                raise
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            # سرور جواب داد ولی JSON نبود → احتمالاً آدرس API اشتباه است
            head = ' '.join(raw.split())[:60]
            raise ValueError(
                f'پاسخ سرور JSON نیست — آدرس API اشتباه است؟ ({self.base}): {head}') from e

    def health(self):
        return self._fetch(f'{self.base}/index.php?api=health', timeout=10)

    def poll(self, version):
        # light=1: سرور فقط کانفیگ/فرمان می‌دهد — بدون فچ سنگین بازار
        url = f'{self.base}/index.php?api=poll&v={version}&light=1'
        data = self._fetch(url, timeout=POLL_WAIT)
        if not isinstance(data, dict) or 'config' not in data:
            # سرور جواب داد ولی این API ما نیست (مثلاً صفحهٔ پارکینگ یا ریدایرکت)
            raise ValueError(f'پاسخ نامعتبر از {url} — آدرس API اشتباه است؟')
        return data

    def ping(self, payload=None):
        """ضربان سبک — فقط چند صد بایت؛ در ترد جداگانه صدا زده می‌شود."""
        body = json.dumps(payload or {}, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(
            f'{self.base}/index.php?api=ping', data=body, method='POST',
            headers={'User-Agent': USER_AGENT, 'Accept': 'application/json',
                     'Content-Type': 'application/json', 'Connection': 'close'})
        for attempt in (0, 1):
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    raw = r.read().decode('utf-8', 'replace') or '{}'
                break
            except Exception as e:
                # یک قطعی گذرای وای‌فای نباید یک ضربان کامل را از دست بدهد
                if attempt == 0 and self._retryable(e):
                    time.sleep(0.4)
                    continue
                raise
        j = json.loads(raw)
        return j if isinstance(j, dict) else {}

    def snapshot(self, symbol, interval, limit=90, r_from=0, r_to=0):
        """پشتیبان: وقتی منبع محلی جواب نداد، کندل از خود سرور."""
        q = urllib.parse.urlencode({'api': 'snapshot', 'symbol': symbol,
                                    'interval': interval})
        data = self._fetch(f'{self.base}/index.php?{q}', timeout=20)
        return data if isinstance(data, dict) else {}

    def feed(self):
        url = f'{self.base}/index.php?api=feed'
        return self._fetch(url, timeout=15)


def wait_for_network(deadline_s=120, hosts=()):
    """صبر تا بالا آمدن لینک شبکه (وای‌فای یا اترنت) بعد از بوت.
    هدف‌ها: هاست خود سرور (اگر داده شود) + چند DNS عمومی؛ برخی شبکه‌ها
    1.1.1.1 را می‌بندند ولی سرور در دسترس است."""
    log('waiting for network...')
    targets = [(str(h), 443) for h in hosts if h]
    targets += [('1.1.1.1', 53), ('8.8.8.8', 53), ('9.9.9.9', 53)]
    start = time.time()
    while time.time() - start < deadline_s:
        for host, port in targets:
            try:
                socket.create_connection((host, port), timeout=2).close()
                log('network is up')
                return True
            except OSError:
                continue
        time.sleep(2)
    log('network timeout — continuing anyway')
    return False


def build_heartbeat(info):
    """بستهٔ ضربان: نسخه، وای‌فای و آخرین خطاهای ماژول."""
    mod = info.get('module') or {}
    started = float(info.get('started') or time.time())
    return {
        'module': {
            'rev': str(info.get('rev') or ''),
            'version': str(mod.get('version') or info.get('version') or ''),
            'uptime': int(max(0, time.time() - started)),
        },
        'wifi': info.get('wifi') or {},
        'errors': errors_snapshot()[-6:],
    }


def _heartbeat_loop(api, stop_evt, info):
    """ضربان مستقل از حلقهٔ چارت: هر باگ/کندی فید یا رندر، اتصال را قطع نمی‌کند.

    هر ضربه در ترد جداگانه فرستاده می‌شود تا یک DNS/اتصال گیرکرده (که
    تایم‌اوت سوکت شاملش نمی‌شود) نتواند همهٔ ضربان‌های بعدی را بخواباند؛
    حداکثر دو ضربهٔ هم‌زمان تا تردها انبار نشوند.
    """
    if not hasattr(api, 'ping'):
        return
    lock = threading.Lock()
    active = [0]

    def beat():
        try:
            api.ping(build_heartbeat(info))
        except Exception:
            pass
        finally:
            with lock:
                active[0] -= 1

    while not stop_evt.is_set():
        with lock:
            can = active[0] < HEARTBEAT_MAX_INFLIGHT
            if can:
                active[0] += 1
        if can:
            try:
                threading.Thread(target=beat, name='heartbeat-ping',
                                 daemon=True).start()
            except Exception:
                with lock:
                    active[0] -= 1
        stop_evt.wait(HEARTBEAT_EVERY)


def validate_config(cfg):
    """دفاع در برابر کانفیگ خراب از سرور."""
    if not isinstance(cfg, dict):
        return False
    for k in ('symbol', 'interval', 'chartType', 'theme'):
        if not isinstance(cfg.get(k), str) or not cfg.get(k):
            return False
    return True


def module_ip_now():
    """IP فعلی ماژول برای نمایش روی LCD (وای‌فای خانه)."""
    try:
        _s, ip = wifi_current()
        return ip or ''
    except Exception:
        return ''


def handle_wifi_cmd(cmd, reporter):
    """اجرای فرمان وای‌فای دریافتی از سرور و گزارش نتیجه."""
    action = cmd.get('cmd')
    log(f'wifi command: {action}')
    if action == 'scan':
        nets = wifi_scan()
        ssid, ip = wifi_current()
        reporter.report(scan=nets, status='scanned', connected=ssid, ip=ip)
        log(f'wifi scan: {len(nets)} networks')
    elif action == 'connect':
        ssid = str(cmd.get('ssid', ''))
        ok, info = wifi_connect(ssid, str(cmd.get('pass', '')))
        log(f'wifi connect {ssid}: {"ok" if ok else info}')
        if not ok:
            record_error('wifi', f'connect {ssid}: {info}')
        reporter.report(status='connected' if ok else 'error',
                        connected=ssid if ok else '', ip=info if ok else '',
                        error='' if ok else info)


NET_ERRORS = (urllib.error.URLError, OSError, TimeoutError, ConnectionError)


def unpack_feed(res, default_source='module'):
    """
    market.feed() در نسخهٔ فعلی (candles, source) برمی‌گرداند؛ برای سازگاری با
    نسخهٔ قدیمی که فقط لیست کندل برمی‌گرداند، شکل‌های مختلف را می‌پذیرد.
    خروجی: (candles|None, source)
    """
    if isinstance(res, tuple):
        return res[0], (res[1] or default_source)
    return res, default_source


class _NoMarket:
    """جانشین MarketFeed وقتی market.py لود نمی‌شود — دادهٔ سرور استفاده شود."""

    def set_key(self, *_a, **_k):
        pass

    def set_sources(self, *_a, **_k):
        pass

    def feed(self, *_a, **_k):
        return None, ''

    def quote(self, *_a, **_k):
        return None


class _NullReporter:
    def report(self, *_a, **_k):
        return None


def _candles_daily(candles):
    """کندل‌های چارت واقعاً روزانه‌اند؟ (مثلاً دلار در تایم‌فریم ریز که به
    تاریخچهٔ روزانهٔ tgju برمی‌گردد) — برای هم‌ترازی نمودار دوم."""
    try:
        ts = sorted(int(c.get('t') or 0) for c in (candles or [])[-6:])
    except Exception:
        return False
    diffs = sorted(b - a for a, b in zip(ts, ts[1:]) if b > a)
    if not diffs:
        return False
    return diffs[len(diffs) // 2] >= 80000


def build_price(market, symbol, server_price, iran_info):
    """
    قیمت لحظه‌ای را از ماژول می‌گیرد (نوبیتکس برای کریپتو، tgju/BrsApi برای ایران)
    و با دادهٔ سرور تکمیل می‌کند؛ اگر ماژول جواب نداد، قیمت سرور استفاده می‌شود.
    خروجی: (price_info, source)
    """
    q = market.quote(symbol) or {}
    sp = server_price or {}
    price = {'price': float(q.get('price') or 0.0),
             'changePct': float(q.get('changePct') or 0.0)}
    if not price['price']:
        price = {'price': float(sp.get('price') or 0.0),
                 'changePct': float(sp.get('changePct') or 0.0)}
    # نام و واحد: اول از ماژول، بعد از سرور
    for k in ('unit', 'name', 'change_value'):
        if q.get(k):
            price[k] = q[k]
        elif (iran_info or {}).get(k) is not None:
            price[k] = iran_info[k]
    if not price.get('name'):
        price['name'] = sp.get('name') or ''
    return price, (q.get('source') or 'server')


def main():
    ap = argparse.ArgumentParser(description='CryptoChart Pi client')
    ap.add_argument('--url', required=True, help='آدرس بک‌اند، مثل https://example.com/cc')
    ap.add_argument('--fb', default='/dev/fb0', help='مسیر فریم‌بافر')
    ap.add_argument('--rotate', action='store_true', help='چرخش ۹۰ درجهٔ صفحه (LCD عمودی)')
    args = ap.parse_args()

    api = ApiClient(args.url)
    # خودترمیمی: اگر فایل جدید ماژول (مثل tether.py) در آپدیت قبلی کپی نشده،
    # همان نسخهٔ نصب‌شده/راه‌دور را دوباره بگیر و بعد ری‌استارت کن.
    if updater is not None and hasattr(updater, 'missing_files'):
        try:
            missing = updater.missing_files()
            if missing:
                log(f'missing module files: {", ".join(missing)} — repairing')
                res = updater.repair_missing()
                log(f'repair: {res.get("status")} — {res.get("message", "")[:140]}')
                if res.get('status') == 'repaired' and not updater.missing_files():
                    log('module files repaired — restarting')
                    os.execv(sys.executable, [sys.executable] + sys.argv)
                record_error('updater', f'repair failed: {res.get("message", "")[:160]}')
        except Exception as e:
            record_error('updater', f'repair: {type(e).__name__}: {e}')
    # همهٔ فچ‌های بازار هم‌زمان؛ کندترین منبع تعیین‌کنندهٔ سرعت چرخه است
    pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix='market')
    wifi_reporter = WifiReporter(args.url)
    api_host = urllib.parse.urlparse(args.url).hostname or ''
    if MARKET_IMPORT_ERROR:
        log(f'market.py load failed — server data only: {MARKET_IMPORT_ERROR}')
    if UPDATER_IMPORT_ERROR:
        log(f'updater.py load failed — online update off: {UPDATER_IMPORT_ERROR}')
    update_reporter = UpdateReporter(args.url) if UpdateReporter else _NullReporter()
    if updater is not None and hasattr(updater, 'flush_pending'):
        try:
            updater.flush_pending(update_reporter)   # نتیجه‌ای که گزارشش قطع شده بود
        except Exception:
            pass
    # همهٔ دادهٔ بازار مستقیم از ماژول (نوبیتکس/tgju)
    market = MarketFeed() if MarketFeed else _NoMarket()
    last_source = ''
    # آخرین ts فرمان آپدیت — در فایل ذخیره می‌شود تا بعد از ری‌استارت هم
    # همان فرمان دوباره اجرا نشود (قبلاً بعد از هر install تا ۱۲۰ ثانیه
    # حلقهٔ نصب/ری‌استارت تکرار می‌شد)
    _last_update_ts = (updater.last_cmd_ts()
                       if updater is not None and hasattr(updater, 'last_cmd_ts') else 0.0)
    _upd_lock = threading.Lock()    # فقط یک فرمان آپدیت در هر لحظه
    _last_upd_flush = 0.0           # آخرین تلاش برای فرستادن نتیجهٔ گزارش‌نشده

    # ---------- راه‌اندازی صفحه ----------
    try:
        screen = Screen(args.fb)
    except (OSError, RuntimeError) as e:
        print(f'fatal: cannot open framebuffer ({e})', file=sys.stderr)
        print('hint: run as root, or add user to "video" group:  sudo usermod -aG video $USER',
              file=sys.stderr)
        sys.exit(1)

    renderer = ChartRenderer(screen, rotate=args.rotate)
    renderer.module_ip = module_ip_now()
    renderer.boot_splash()
    log(f'screen {screen.W}x{screen.H} @ {screen.bpp}bpp (logical {renderer.W}x{renderer.H})')

    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    # ---------- حلقهٔ اصلی ----------
    version = 0
    retry = 0
    fail_streak = 0         # خطاهای پشت‌سرهمِ poll — یک خطای گذرا نشانگر را قرمز نکند
    last_ok = 0.0           # زمان آخرین فریم سالم (مبنای نشانگر وضعیت)
    have_frame = False      # آیا چارتی روی صفحه هست؟
    was_offline = False
    last_key = None         # کلید فریم سالم: (نماد، تایم‌فریم، بازه)
    last_candles = None
    last_price = None
    last_prices = {}        # آخرین قیمت سالم هر نماد (هرگز با صفر جایگزین نشود)
    last_panes = {}         # کندل‌های سالم هر پنل: 'ETH:15m' → candles
    last_pane_prices = {}   # آخرین قیمت سالم هر پنل: 'ETH:15m' → {price, changePct}
    last_pane_overlays = {} # آخرین نمودار دوم سالم هر پنل: 'ETH:15m' → {symbol, candles, price}
    last_overlay = None     # آخرین کندل سالم نمودار دوم (مقایسه‌ای)

    def next_wait():
        """تأخیر تلاش مجدد با jitter — خطاهای کوتاه سریع جبران می‌شوند."""
        w = min(RETRY_MAX, RETRY_BASE * (2 ** min(retry, 4)))
        return w + random.uniform(0, 0.9)

    def offline_notice(note=''):
        """قطعی موقت: چارت قبلی روی صفحه می‌ماند؛ فقط نشانگر قرمز می‌شود.
        یک خطای گذرا (وای‌فای) که با تلاش مجدد جبران می‌شود، نشانگر را
        فوراً OFFLINE نمی‌کند؛ بعد از OFFLINE_GRACE_FAILS خطای پشت‌سرهم قرمز شود.
        """
        nonlocal was_offline, fail_streak
        was_offline = True
        fail_streak += 1
        if have_frame and fail_streak < OFFLINE_GRACE_FAILS:
            return
        try:
            if have_frame:
                renderer.status(False, note)
            else:
                renderer.offline(retry_in=int(next_wait()))
        except Exception:
            pass

    def pause(seconds, show_offline=True):
        """خواب بین تلاش‌ها با به‌روزرسانی نشانگر — چارت دست‌نخورده می‌ماند."""
        end = time.time() + seconds
        while running and time.time() < end:
            time.sleep(0.5)
            if have_frame and show_offline:
                try:
                    renderer.status(False, f'{int(time.time() - last_ok)}s')
                except Exception:
                    pass

    renderer.module_ip = module_ip_now()   # IP وای‌فای خانه روی LCD دیده شود
    hb_info = {
        'rev': updater.git_rev() if updater else '',
        'version': '',
        'started': time.time(),
        'wifi': {},
        'module': {},
    }
    try:
        _ssid0, _ip0 = wifi_current()
        hb_info['wifi'] = {'connected': _ssid0 or '', 'ip': _ip0 or ''}
    except Exception:
        pass
    hb_stop = threading.Event()
    try:
        threading.Thread(target=_heartbeat_loop, args=(api, hb_stop, hb_info),
                         name='heartbeat', daemon=True).start()
    except Exception as e:
        log(f'heartbeat off: {e}')
    _last_wifi_hb = time.time()

    wait_for_network(hosts=[api_host])

    # سلام اولیه — نمایش وضعیت سرور روی اسپلش
    try:
        h = api.health()
        version = int(h.get('version', 0))
        log(f'server ok — config v{version}')
    except Exception as e:
        log(f'health check failed: {e}')
        record_error('server', f'health: {e}')
        offline_notice()

    while running:
        try:
            data = api.poll(version)
            retry = 0
            fail_streak = 0
            if was_offline:
                log('connection restored')
                was_offline = False

            cfg = data.get('config') or {}
            if not validate_config(cfg):
                log('bad config from server — skipping frame')
                record_error('server', 'bad config from server')
                time.sleep(5)
                continue

            if data.get('changed'):
                log(f"config changed → v{cfg.get('version')} "
                    f"({cfg.get('symbol')} {cfg.get('interval')} {cfg.get('chartType')})")
            cv = int(cfg.get('version') or 0)
            if cv and cv != version:
                version = cv

            # ---- فرمان آپدیت (check/install/rollback از وب‌اپ) ----
            # اول از همه و قبل از فچ بازار اجرا می‌شود تا «Check for updates»
            # پشت کندی فید/رندر معطل نماند. «check» در نخ پس‌زمینه اجرا
            # می‌شود تا شبکهٔ کند گیت‌هاب صفحه و poll را قفل نکند؛
            # install/rollback هم‌زمان‌اند چون بعدش پروسه خارج می‌شود.
            # سرور فرمان را تا گزارش نتیجه نگه می‌دارد و بعد از
            # UPDATE_CMD_AGE_S منقضی می‌کند؛ سن فرمان با ساعت سرور سنجیده
            # می‌شود نه ساعت ماژول (ماژول RTC ندارد).
            ucmd = data.get('updateCmd') or {}
            uts = float(ucmd.get('ts') or 0)
            srv_ts = data.get('serverTime')
            now_s = float(srv_ts) if srv_ts else None
            if ucmd.get('cmd') and uts > _last_update_ts and (
                    now_s is None or (now_s - uts) < UPDATE_CMD_AGE_S):
                act = str(ucmd.get('cmd'))
                if updater is None or not hasattr(updater, 'run_cmd'):
                    _last_update_ts = uts
                    log(f'update command: {act}')
                    log('update ignored — updater.py نصب/سالم نیست')
                elif not _upd_lock.acquire(blocking=False):
                    pass   # یک فرمان دیگر در حال اجراست — poll بعدی
                else:
                    _last_update_ts = uts
                    log(f'update command: {act}')

                    def _run_upd(uc=ucmd, ts_=uts, ns=now_s, a=act):
                        res = {}
                        try:
                            _ran, res = updater.run_cmd(uc, update_reporter, now=ns)
                            res = res or {}
                            log(f'update {a}: {res.get("status")} — {res.get("message", "")[:120]}')
                        except Exception as e:
                            log(f'update error: {e}')
                            record_error('updater', f'{a}: {type(e).__name__}: {e}')
                            try:
                                update_reporter.report(status='error', message=f'{type(e).__name__}: {e}'[:300],
                                                       rev=updater.git_rev(), cmd_ts=ts_)
                            except Exception:
                                pass
                        if res.get('status') == 'error':
                            record_error('updater', f'{a}: {str(res.get("message", ""))[:160]}')
                        return res

                    if act == 'check':
                        def _bg_check():
                            try:
                                _run_upd()
                            finally:
                                _upd_lock.release()
                        try:
                            threading.Thread(target=_bg_check, name='update-check',
                                             daemon=True).start()
                        except Exception:
                            try:
                                _bg_check()
                            except Exception:
                                pass
                    else:
                        try:
                            res = _run_upd()
                        finally:
                            _upd_lock.release()
                        # فقط وقتی فایل‌ها واقعاً عوض شدند خارج شو تا systemd با کد
                        # تازه بالا بیاید؛ «به‌روز بود» یا خطا نباید ری‌استارت حلقه بسازد.
                        if act in ('install', 'rollback') and (res or {}).get('status') in (
                                'installed', 'rolled_back', 'repaired'):
                            log(f'update {act} done — exiting for service restart')
                            break

            # نتیجهٔ آپدیتی که گزارشش قطع شده بود (وای‌فای لرزان) دوره‌ای دوباره فرستاده شود
            if (updater is not None and hasattr(updater, 'has_pending')
                    and hasattr(updater, 'flush_pending')
                    and time.time() - _last_upd_flush >= 10):
                try:
                    if updater.has_pending():
                        _last_upd_flush = time.time()
                        updater.flush_pending(update_reporter)
                except Exception:
                    pass

            # ---- کلید BrsApi از کانفیگ سرور (خواندن API کاملاً روی ماژول) ----
            bkey = (data.get('apiKeys') or {}).get('brs') or ''
            if bkey:
                market.set_key(bkey)

            # ---- منبع هر بخش از کانفیگ سرور ----
            # {'crypto': 'nobitex', 'iran': 'tgju'} — تا PWA بتواند عوضش کند.
            market.set_sources(data.get('sources') or {})

            hb_info['version'] = str(cfg.get('version') or '')
            hb_info['module'] = {'version': str(cfg.get('version') or '')}
            if time.time() - _last_wifi_hb >= HEARTBEAT_WIFI_EVERY:
                _last_wifi_hb = time.time()
                try:
                    _hs, _hip = wifi_current()
                    hb_info['wifi'] = {'connected': _hs or '', 'ip': _hip or ''}
                    renderer.module_ip = (_hip or module_ip_now())
                except Exception:
                    pass

            # ---- دادهٔ بازار: کاملاً مستقیم از ماژول ----
            # کریپتو → نوبیتکس | بازار ایران → tgju (یا BrsApi اگر انتخاب شده)؛
            # سرور فقط کنترل/تنظیمات است.
            # اگر هیچ منبعی جواب نداد، کندل/قیمت سرور به‌عنوان fallback می‌آید.
            limit = int(cfg.get('limit') or 90)
            r_from = int(cfg.get('rangeFrom') or 0)
            r_to = int(cfg.get('rangeTo') or 0)
            frame_key = (str(cfg.get('symbol')), str(cfg.get('interval')), r_from, r_to)
            layout = cfg.get('layout', 'single')
            panes = data.get('panes') or {}
            if layout != 'single' and not panes:
                # پاسخ سبک سرور: پنل‌ها را از کانفیگ بساز تا ماژول خودش فچ کند
                count = 4 if layout == 'quad' else 2
                for p in (cfg.get('panes') or [])[:count]:
                    if isinstance(p, dict) and p.get('symbol'):
                        k = str(p['symbol']) + ':' + str(p.get('interval') or '15m')
                        panes[k] = {'candles': [],
                                    'price': dict(last_pane_prices.get(k)
                                                  or {'price': 0.0, 'changePct': 0.0})}

            # همهٔ فچ‌ها هم‌زمان شروع می‌شوند (قبلاً پشت‌سرهم بود و چهار پنل +
            # قیمت‌ها چند ثانیه چرخه را عقب می‌انداخت).
            futs = {}

            def submit(name, fn):
                try:
                    futs[name] = pool.submit(fn)
                except Exception:
                    pass

            submit('feed', lambda: unpack_feed(
                market.feed(cfg.get('symbol'), cfg.get('interval', '15m'),
                            limit, r_from, r_to)))
            submit('price', lambda: build_price(
                market, cfg.get('symbol'), data.get('price'), data.get('iranInfo')))
            if tether_mod is not None:
                # نمونهٔ ۳۰ثانیه‌ای تتر در پس‌زمینه (نتیجه‌اش لازم نیست)
                submit('tether_bg', lambda: tether_mod.sample_tether())

            pane_tasks = {}
            pane_limits = {}
            pane_overlay_cfg = {}
            if panes and layout != 'single':
                key_cfg = {}
                for pc in (cfg.get('panes') or [])[:4]:
                    if isinstance(pc, dict) and pc.get('symbol'):
                        key_cfg[str(pc['symbol']) + ':' + str(pc.get('interval') or '15m')] = pc
                for key, pf in panes.items():
                    if not isinstance(pf, dict) or ':' not in key:
                        continue
                    psym, piv = key.split(':', 1)
                    # بازهٔ تاریخی و بازهٔ قیمتی هر پنل مستقل است
                    pf_from = int(pf.get('rangeFrom') or 0)
                    pf_to = int(pf.get('rangeTo') or 0)
                    pane_tasks[key] = psym
                    pcfg = key_cfg.get(key) or {}
                    # تعداد کندل هر پنل مستقل است (limit همان پنل؛ پیش‌فرض سراسری)
                    try:
                        plim = int(pcfg.get('limit') or limit)
                    except (TypeError, ValueError):
                        plim = limit
                    plim = max(20, min(2000, plim))
                    pane_limits[key] = plim
                    submit(('pfeed', key), lambda s=psym, iv=piv, f=pf_from, t=pf_to, l=plim:
                           unpack_feed(market.feed(s, iv, l, f, t)))
                    submit(('pquote', key), lambda s=psym: market.quote(s))
                    # نمودار دوم مستقل همین پنل (هر پنل کلید overlay خودش را دارد)
                    pov = pcfg.get('overlay') or {}
                    posym = str(pov.get('symbol') or '').strip() if isinstance(pov, dict) else ''
                    if (isinstance(pov, dict) and pov.get('enabled') and posym
                            and posym.upper() != psym.upper()):
                        pane_overlay_cfg[key] = posym
                        submit(('poverlay', key), lambda s=posym, iv=piv, l=plim:
                               unpack_feed(market.feed(s, iv, l, 0, 0)))
                        submit(('poquote', key), lambda s=posym: market.quote(s))

            overlay = None
            ov = cfg.get('overlay') or {}
            overlay_on = (layout == 'single' and isinstance(ov, dict) and ov.get('enabled')
                          and ov.get('symbol')
                          and str(ov.get('symbol')).upper() != str(cfg.get('symbol') or '').upper())
            osym = ''
            if overlay_on:
                osym = str(ov.get('symbol'))
                # تایم‌فریم نمودار دوم همیشه برابر تایم‌فریم چارت اصلی است
                oiv = str(cfg.get('interval') or '15m')
                submit('overlay', lambda: unpack_feed(
                    market.feed(osym, oiv, limit, 0, 0)))
                # قیمت لحظه‌ای نماد دوم را هم بگیر (برای نمونه‌گیری ۳۰ثانیه‌ای دلار)
                submit('oquote', lambda: market.quote(osym))

            stale_frame = bool(data.get('stale'))
            try:
                candles, source = (futs['feed'].result(timeout=20) if 'feed' in futs
                                   else (None, ''))
            except Exception as e:
                candles, source = None, ''
                log(f'market feed error: {type(e).__name__}: {e}')
                record_error('market', f'feed: {type(e).__name__}: {e}')
            if overlay_on:
                # اگر کندل‌های چارت اصلی واقعاً روزانه‌اند (دلار در تایم‌فریم ریز
                # که به تاریخچهٔ روزانهٔ tgju برمی‌گردد)، نمودار دوم را هم روزانه
                # بگیر تا از همان ابتدا روی هم بیفتند.
                ov_iv_use = oiv
                if oiv not in ('1d', '3d', '1w') and _candles_daily(candles):
                    ov_iv_use = '1d'
                if ov_iv_use != oiv:
                    submit('overlay', lambda: unpack_feed(
                        market.feed(osym, ov_iv_use, limit, 0, 0)))
            if candles is None:
                candles = data.get('candles') or []
                source = 'server'
                # پاسخ سبک سرور کندل ندارد؛ اگر منبع محلی جواب نداد از snapshot سرور بگیر
                if not candles and hasattr(api, 'snapshot'):
                    try:
                        sj = api.snapshot(cfg.get('symbol'), cfg.get('interval', '15m'),
                                          limit, r_from, r_to)
                        candles = sj.get('candles') or []
                        if candles:
                            source = 'server'
                    except Exception as e:
                        record_error('server', f'snapshot fallback: {e}')
            if not candles and last_candles and frame_key == last_key:
                # منبع لحظه‌ای قطع شد ولی آخرین کندل‌های سالم را داریم →
                # چارت روی صفحه می‌ماند (فقط نشانگر قرمز می‌شود)
                candles = last_candles
                source = 'cache'
                stale_frame = True
            if source != last_source:
                log(f'data source: {source or "none"} ({len(candles)} candles, '
                    f'{cfg.get("symbol")} {cfg.get("interval")})')
                last_source = source

            try:
                price, _src = (futs['price'].result(timeout=15) if 'price' in futs
                               else build_price(market, cfg.get('symbol'),
                                                data.get('price'), data.get('iranInfo')))
            except Exception as e:
                log(f'price error: {type(e).__name__}: {e}')
                record_error('market', f'price: {type(e).__name__}: {e}')
                price = dict(last_price or {'price': 0.0, 'changePct': 0.0})
            sym_key = str(cfg.get('symbol') or '').upper()
            if float(price.get('price') or 0) > 0:
                last_prices[sym_key] = dict(price)
                last_price = dict(price)
            else:
                prev = last_prices.get(sym_key) or last_price
                if prev:
                    price = dict(prev)    # قیمت صفر هرگز جای قیمت سالم را نگیرد
                    stale_frame = True

            if panes and layout != 'single':
                # بودجهٔ زمانی پنل‌ها: هرچه نرسید، کندل‌های سالم قبلی‌اش می‌ماند.
                pane_deadline = time.time() + PANE_BUDGET
                for key, pf in panes.items():
                    if not isinstance(pf, dict) or key not in pane_tasks:
                        continue
                    psym = pane_tasks[key]
                    nc = None
                    if time.time() > pane_deadline:
                        if last_panes.get(key):
                            pf['candles'] = last_panes[key]
                            pf['stale'] = True
                        continue
                    try:
                        nc, _src = futs[('pfeed', key)].result(
                            timeout=max(0.2, pane_deadline - time.time()))
                    except FuturesTimeout:
                        nc = None
                        record_error('market', f'pane {psym}: timeout')
                    except Exception as e:
                        nc = None
                        record_error('market', f'pane {psym}: {type(e).__name__}: {e}')
                    if nc is not None:
                        pf['candles'] = nc
                        if nc:
                            pf['stale'] = False
                    elif last_panes.get(key):
                        pf['candles'] = last_panes[key]   # پنل خالی نپرد
                        pf['stale'] = True
                    pq = None
                    if ('pquote', key) in futs:
                        try:
                            pq = futs[('pquote', key)].result(
                                timeout=max(0.2, pane_deadline - time.time()))
                        except Exception:
                            pq = None
                    if pq and float(pq.get('price') or 0) > 0:
                        pf['price'] = {'price': pq['price'],
                                       'changePct': pq['changePct']}
                    else:
                        prevp = last_pane_prices.get(key)
                        if prevp:
                            pf['price'] = dict(prevp)
                            pf['stale'] = True
                        elif not float((pf.get('price') or {}).get('price') or 0):
                            # هنوز قیمت سالمی نداشتیم → از آخرین بستن کندل
                            pc = (pf.get('candles') or [{}])[-1].get('c')
                            if pc and float(pc) > 0:
                                pf['price'] = {'price': float(pc), 'changePct': 0.0}
                    # نمودار دوم این پنل: هم‌تایم‌فریم با پنل (و روزانه اگر پنل
                    # واقعاً روزانه برگشته)، همراه قیمت لحظه‌ای
                    po_sym = pane_overlay_cfg.get(key)
                    if po_sym:
                        po_iv = key.split(':', 1)[1]
                        plim = pane_limits.get(key, limit)
                        if (po_iv not in ('1d', '3d', '1w')
                                and _candles_daily(pf.get('candles') or [])):
                            try:
                                futs[('poverlay', key)] = pool.submit(
                                    lambda s=po_sym, l=plim: unpack_feed(
                                        market.feed(s, '1d', l, 0, 0)))
                            except Exception:
                                pass
                        oc, oq = None, None
                        if ('poverlay', key) in futs:
                            try:
                                oc, _osrc = futs[('poverlay', key)].result(
                                    timeout=max(0.2, pane_deadline - time.time()))
                            except Exception as e:
                                record_error('market', f'pane overlay {po_sym}: {type(e).__name__}: {e}')
                        if ('poquote', key) in futs:
                            try:
                                oq = futs[('poquote', key)].result(
                                    timeout=max(0.2, pane_deadline - time.time()))
                            except Exception:
                                oq = None
                        prev_ov = last_pane_overlays.get(key)
                        if (not oc and prev_ov
                                and str(prev_ov.get('symbol') or '').upper() == po_sym.upper()):
                            oc = prev_ov.get('candles') or None
                            if not oq:
                                oq = prev_ov.get('price')
                        if oc:
                            ovobj = {'symbol': po_sym, 'candles': oc}
                            if oq and float(oq.get('price') or 0) > 0:
                                ovobj['price'] = {'price': float(oq['price']),
                                                  'changePct': float(oq.get('changePct') or 0)}
                            last_pane_overlays[key] = dict(ovobj)
                            pf['overlay'] = ovobj
                        elif prev_ov:
                            pf['overlay'] = dict(prev_ov)

            # ---- نمودار دوم روی همان چارت (مقایسه‌ای؛ مثل تتر و دلار) ----
            if overlay_on:
                oc = None
                oq = None
                try:
                    oc, _osrc = futs['overlay'].result(timeout=15)
                except Exception as e:
                    record_error('market', f'overlay {osym}: {type(e).__name__}: {e}')
                if 'oquote' in futs:
                    try:
                        oq = futs['oquote'].result(timeout=3)
                    except Exception:
                        oq = None
                prev_ov = last_overlay if isinstance(last_overlay, dict) else None
                if oc is None and prev_ov and prev_ov.get('symbol') == osym:
                    oc = prev_ov.get('candles')
                    if not oq:
                        oq = prev_ov.get('price')
                if oc:
                    ovobj = {'symbol': osym, 'candles': oc}
                    if oq and float(oq.get('price') or 0) > 0:
                        ovobj['price'] = {'price': float(oq['price']),
                                          'changePct': float(oq.get('changePct') or 0)}
                    elif (prev_ov and prev_ov.get('symbol') == osym
                          and prev_ov.get('price')):
                        ovobj['price'] = prev_ov.get('price')
                    last_overlay = dict(ovobj)
                    overlay = ovobj

            render_ok = True
            try:
                renderer.render(candles, cfg, price, server_ok=not stale_frame,
                                ts=int(data.get('serverTime') or time.time()),
                                panes=panes, overlay=overlay)
            except Exception as e:
                render_ok = False
                log(f'render error: {type(e).__name__}: {e}')
                record_error('render', f'{type(e).__name__}: {e}')
                try:
                    if have_frame:
                        renderer.status(False, 'render')
                    else:
                        renderer.error(f'{type(e).__name__}: {e}'[:80])
                except Exception:
                    pass
            if render_ok:
                have_frame = True
                last_ok = time.time()
                last_key = frame_key
                if candles:
                    last_candles = candles
                if float(price.get('price') or 0):
                    last_price = price
                    last_prices[str(cfg.get('symbol') or '').upper()] = dict(price)
                for key, pf in panes.items():
                    if pf.get('candles'):
                        last_panes[key] = pf['candles']
                    pp = pf.get('price') or {}
                    if float(pp.get('price') or 0) > 0:
                        last_pane_prices[key] = {
                            'price': float(pp.get('price') or 0),
                            'changePct': float(pp.get('changePct') or 0),
                        }

            # فرمان وای‌فای در انتظار؟
            cmd = data.get('wifiCmd') or {}
            if cmd.get('cmd') and (time.time() - float(cmd.get('ts') or 0)) < 120:
                try:
                    handle_wifi_cmd(cmd, wifi_reporter)
                    # بعد از اتصال جدید، poll بعدی با شبکهٔ تازه ادامه می‌یابد
                except Exception as e:
                    log(f'wifi error: {e}')
                    record_error('wifi', f'{type(e).__name__}: {e}')
                    try:
                        wifi_reporter.report(status='error', error=str(e)[:200])
                    except Exception:
                        pass

            # فاصلهٔ خیلی کوتاه بین دو poll — به‌روزرسانی سریع و مصرف CPU کم
            if running:
                time.sleep(0.2)

        except KeyboardInterrupt:
            break
        except urllib.error.HTTPError as e:
            # 401/403/404 = آدرس/دسترسی غلط (تا اصلاح نشود چارت معنی ندارد)
            # 5xx/502/504 = خطای گذاری هاست اشتراکی → چارت بماند، نشانگر قرمز
            code = e.code
            wait_s = next_wait()
            retry += 1
            if code in (401, 403, 404):
                hint = 'آدرس API اشتباه است یا سرور اجازهٔ دسترسی نمی‌دهد'
                log(f'HTTP {code} from {api.base} — {hint} — retry in {int(wait_s)}s')
                record_error('server', f'HTTP {code} from {api.base} — {hint}')
                have_frame = False
                try:
                    renderer.config_error(code, hint, url=api.base,
                                          retry_in=int(wait_s))
                except Exception:
                    pass
            else:
                log(f'HTTP {code} from {api.base} — خطای سمت سرور — retry in {int(wait_s)}s')
                record_error('server', f'HTTP {code} from {api.base}')
                offline_notice(f'HTTP {code}')
            pause(wait_s, show_offline=fail_streak >= OFFLINE_GRACE_FAILS)
        except Exception as e:
            wait_s = next_wait()
            retry += 1
            if isinstance(e, NET_ERRORS):
                log(f'network error: {e} — retry in {int(wait_s)}s')
                record_error('network', f'{type(e).__name__}: {e}')
                offline_notice()
            else:
                # خطای منطقی/رندر است نه شبکه — نباید صفحه را «آفلاین» نشان دهد
                traceback.print_exc()
                log(f'ERROR (not network): {type(e).__name__}: {e} — retry in {int(wait_s)}s')
                record_error('module', f'{type(e).__name__}: {e}')
                try:
                    if have_frame:
                        renderer.status(False, 'bug')
                    else:
                        renderer.error(f'{type(e).__name__}: {e}'[:80], retry_in=int(wait_s))
                        have_frame = False
                except Exception:
                    pass
            pause(wait_s, show_offline=(fail_streak >= OFFLINE_GRACE_FAILS
                                         and isinstance(e, NET_ERRORS)))

    try:
        hb_stop.set()
    except Exception:
        pass
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        pool.shutdown(wait=False)
    renderer.sc.close()
    log('bye')


if __name__ == '__main__':
    main()
