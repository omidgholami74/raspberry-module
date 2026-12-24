#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
تتر (USDT) — قیمت لحظه‌ای تومانی از ارزدیجیتال + نمونه‌گیری هر ۳۰ ثانیه
--------------------------------------------------------------------------
اکثر APIها برای تتر جواب نمی‌دهند؛ ارزدیجیتال قیمت لحظه‌ای تتر را دارد.
این ماژول بدون هیچ کتابخانهٔ بیرونی (فقط کتابخانهٔ استاندارد پایتون):

  1) هر ۳۰ ثانیه قیمت تتر را می‌گیرد (اول API سبک lake.arzdigital.com،
     اگر نشد صفحهٔ arzdigital.com/coins/ را مثل کد کاربر پارس می‌کند)
  2) نمونه‌ها را در فایل CSV کوچک append می‌کند:
         t,usdt_toman,usdt_usd,usdt_chg24,usd_toman,usd_chg24
     (ستون‌های خالی = آن لحظه داده نبود)
  3) از همین نمونه‌ها کندل OHLC برای هر تایم‌فریم می‌سازد (دلار و تتر با
     هم‌ترین باکت و هم‌ترین بازهٔ زمانی ⇒ روی یک چارت کاملاً منطبق)

فایل داده: pi/data/tether_samples.csv (با env TETHER_SAMPLES_FILE قابل تغییر)
"""

import csv
import json
import os
import re
import threading
import time
import urllib.request
import urllib.parse

PI_DIR = os.path.dirname(os.path.abspath(__file__))
API_URL = 'https://lake.arzdigital.com/web/api/v1/pub/coins/tether'
PAGE_URL = 'https://arzdigital.com/coins/'
UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 CryptoChart-Pi/1.0'

SAMPLE_EVERY = 30       # فاصلهٔ نمونه‌گیری (ثانیه)
RETRY_EVERY = 20        # بعد از خطا زودتر از این دوباره تلاش نکن
SAMPLE_TTL = 3          # کش کندل‌های ساخته‌شده از نمونه‌ها
RANGE_MAX = 3000        # سقف کندل خروجی (مثل بقیهٔ منابع)
LIMIT_MAX = 2000
MAX_BYTES = 1600000     # سقف حجم فایل نمونه‌ها (~۴۵ هزار ردیف)
KEEP_ROWS = 30000       # بعد از هرس، این تعداد ردیف آخر می‌ماند
FA_DIGITS = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')

DATA_FILE = os.environ.get('TETHER_SAMPLES_FILE') or os.path.join(
    PI_DIR, 'data', 'tether_samples.csv')

LOCK = threading.RLock()
_MEM = {'sig': None, 'rows': []}
_try_t = 0.0
_fetching = False
_last_error = ''

# تاریخچهٔ تتر از ویجت بیتایکل (همان داده‌ای که ارزدیجیتال در صفحهٔ نمودار تتر
# استفاده می‌کند) تا چارت تتر و نمودار دوم از همان ابتدا تاریخچه داشته باشند.
BITY_URL = 'https://widget-data.bitycle.com/c1/api/exchange/widget_data'
BITY_TIMEOUT = 6
_BITY = {}          # tf → (expires_at, rows)
_BITY_TF = ((86400, '1d'), (14400, '4h'), (3600, '1h'),
            (1800, '30m'), (900, '15m'), (300, '5m'), (60, '1m'))


def clear_memory():
    """کش حافظه (تست‌ها)."""
    global _try_t, _fetching, _last_error, _MEM
    with LOCK:
        _MEM = {'sig': None, 'rows': []}
        _BITY.clear()
        _try_t = 0.0
        _fetching = False
        _last_error = ''


# ------------------------- HTTP -------------------------
def _http_get(url, timeout, accept):
    req = urllib.request.Request(url, headers={
        'User-Agent': UA,
        'Accept': accept,
        'Connection': 'close',
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode('utf-8', 'replace')


def _http_json(url, timeout=8):
    return json.loads(_http_get(url, timeout, 'application/json'))


def _http_text(url, timeout=20):
    return _http_get(url, timeout, 'text/html,application/xhtml+xml')


# ------------------------- پارس قیمت -------------------------
def _num(text):
    """'۲۹۰,۸۴۸ تومان' یا '$0.9988' → عدد (۰ اگر عدد نبود)."""
    s = str(text or '').translate(FA_DIGITS)
    m = re.search(r'[\d,]+(?:\.\d+)?', s)
    if not m:
        return 0.0
    try:
        return float(m.group(0).replace(',', ''))
    except ValueError:
        return 0.0


def _strip_tags(html):
    return ' '.join(re.sub(r'<[^>]+>', ' ', html or '').split())


def parse_tether_html(html):
    """پارس ردیف تتر از صفحهٔ فهرست ارزدیجیتال (همان روش کد کاربر).

    ساختار واقعی ردیف:
      <tr data-slug='tether' data-name='Tether USDt' data-faname='تتر'
          data-symbol='USDT' ...>
        <td>...</td> ×۳  (ستاره/رتبه/نام)
        <td sortname='pricedollar' sortval='0.9988...'>
          <div class='pricetoman'><span>۲۹۰,۸۴۸</span>... تومان</div>
          <div class='pricedollar'>$0.9988</div>
        </td> ...
    خروجی: {'toman': float, 'usd': float, 'chg': float} یا None
    """
    s = str(html or '')
    row = ''
    m = re.search(r'<tr\b[^>]*data-symbol=[\'"]USDT[\'"][^>]*>.*?</tr>', s, re.S | re.I)
    if not m:
        m = re.search(r'<tr\b[^>]*data-slug=[\'"]tether[\'"][^>]*>.*?</tr>', s, re.S | re.I)
    if m:
        row = m.group(0)
    if not row:
        return None

    toman = 0.0
    usd = 0.0

    mt = re.search(r'class=[\'"]pricetoman[^>]*>(.*?)</div>', row, re.S | re.I)
    if mt:
        toman = _num(_strip_tags(mt.group(1)))
    mu = re.search(r'class=[\'"]pricedollar[^>]*>(.*?)</div>', row, re.S | re.I)
    if mu:
        ut = _strip_tags(mu.group(1)).translate(FA_DIGITS)
        um = re.search(r'\$\s*([\d,]+(?:\.\d+)?)', ut)
        if um:
            usd = _num(um.group(1))

    if toman <= 0 and usd <= 0:
        # روش کد کاربر: ستون چهارم جدول (cells[3]) — اگر نام کلاس‌ها عوض شد
        cells = re.findall(r'<td\b[^>]*>(.*?)</td>', row, re.S | re.I)
        if len(cells) > 3:
            text = _strip_tags(cells[3]).translate(FA_DIGITS)
            um = re.search(r'\$\s*([\d,]+(?:\.\d+)?)', text)
            if um:
                usd = _num(um.group(1))
            rest = re.sub(r'\$[\d,.]+', ' ', text)
            tm = re.search(r'[\d,]+(?:\.\d+)?', rest)
            if tm:
                toman = _num(tm.group(0))

    if toman <= 0:
        return None

    chg = 0.0
    mc = re.search(r'class=[\'"]swingvalue[^>]*>([^<]+)<', row, re.S | re.I)
    if mc:
        ct = _strip_tags(mc.group(1)).translate(FA_DIGITS)
        cm = re.search(r'(-?[\d.]+)\s*%', ct)
        if cm:
            chg = float(cm.group(1))
            mm = re.search(r'change1d[^>]*>\s*<[^>]+>\s*<i[^>]*arrow-down', row, re.I)
            if mm and chg > 0:
                chg = -chg
    return {'toman': toman, 'usd': usd, 'chg': chg}


def fetch_tether(timeout_api=8, timeout_html=20):
    """قیمت لحظه‌ای تتر: اول API سبک ارزدیجیتال، بعد اسکرپ صفحه."""
    global _last_error
    try:
        j = _http_json(API_URL, timeout_api)
        d = (j or {}).get('data') if isinstance(j, dict) else None
        if isinstance(d, dict):
            toman = float(d.get('toman') or 0)
            usd = float(d.get('usd') or 0)
            chg = float(d.get('price_change_percent_irt_24h') or 0)
            if toman > 0:
                return {'toman': toman, 'usd': usd, 'chg': chg}
    except Exception as e:
        _last_error = f'api {type(e).__name__}: {e}'
    if timeout_html and timeout_html > 0:
        try:
            html = _http_text(PAGE_URL, timeout_html)
            got = parse_tether_html(html)
            if got:
                return got
            _last_error = 'scrape: tether row not found'
        except Exception as e:
            _last_error = f'scrape {type(e).__name__}: {e}'
    return None


# ------------------------- فایل نمونه‌ها -------------------------
def _data_file():
    return DATA_FILE


def _read_rows_locked():
    """خواندن CSV با کش بر اساس mtime/size → لیست [t,usdt,usdt_usd,usdt_chg,usd,usd_chg]"""
    f = _data_file()
    try:
        st = os.stat(f)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        _MEM['sig'] = None
        _MEM['rows'] = []
        return []
    if _MEM['sig'] == sig:
        return _MEM['rows']
    rows = []
    try:
        with open(f, encoding='utf-8') as fh:
            for rec in csv.reader(fh):
                if len(rec) < 6:
                    continue
                try:
                    t = int(float(rec[0]))
                    vals = [float(x) if str(x).strip() != '' else 0.0 for x in rec[1:6]]
                except (TypeError, ValueError):
                    continue
                if t > 0:
                    rows.append([t] + vals)
    except OSError:
        rows = []
    rows.sort(key=lambda r: r[0])
    _MEM['sig'] = sig
    _MEM['rows'] = rows
    return rows


def _fmt(v):
    if v is None or v == '' or v == 0 or v == 0.0:
        return ''
    return ('%.6f' % float(v)).rstrip('0').rstrip('.')


def _append_locked(row):
    """row = [t, usdt, usdt_usd, usdt_chg, usd, usd_chg]"""
    f = _data_file()
    try:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        line = ','.join([str(int(row[0]))] + [_fmt(x) for x in row[1:6]]) + '\n'
        with open(f, 'a', encoding='utf-8') as fh:
            fh.write(line)
        _MEM['sig'] = None
        if os.path.getsize(f) > MAX_BYTES:
            _trim_locked(f)
    except OSError as e:
        global _last_error
        _last_error = f'store {type(e).__name__}: {e}'


def _trim_locked(f):
    try:
        with open(f, encoding='utf-8') as fh:
            lines = fh.readlines()
        if len(lines) > KEEP_ROWS:
            tmp = f + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                fh.writelines(lines[-KEEP_ROWS:])
            os.replace(tmp, f)
        _MEM['sig'] = None
    except OSError:
        pass


def _latest_row(rows, col):
    """آخرین ردیفی که ستون موردنظر مقدار دارد (col: 1=usdt, 4=usd)."""
    for r in reversed(rows):
        if float(r[col]) > 0:
            return r
    return None


def _row_dict(r):
    if not r:
        return None
    return {'t': int(r[0]), 'toman': float(r[1]), 'usd': float(r[2]),
            'chg': float(r[3])}


# ------------------------- نمونه‌گیری -------------------------
def sample_tether(force=False, timeout_api=8, timeout_html=20):
    """اگر از آخرین نمونه ۳۰ ثانیه گذشته، قیمت تازه را بگیر و ذخیره کن.
    خروجی: dict نمونهٔ تازه/آخر یا None."""
    global _try_t, _fetching
    now = time.time()
    with LOCK:
        rows = _read_rows_locked()
        last = _latest_row(rows, 1)
        if not force and last and now - last[0] < SAMPLE_EVERY:
            return _row_dict(last)
        if _fetching:
            return _row_dict(last) if last else None
        if not force and now - _try_t < RETRY_EVERY:
            return _row_dict(last) if last else None
        _try_t = now
        _fetching = True
    snap = None
    try:
        snap = fetch_tether(timeout_api, timeout_html)
    except Exception:
        snap = None
    with LOCK:
        _fetching = False
        if snap and float(snap.get('toman') or 0) > 0:
            t = int(time.time())
            rows = _read_rows_locked()
            last = _latest_row(rows, 1)
            if not last or t > last[0]:
                _append_locked([t, snap['toman'], snap.get('usd') or 0,
                                snap.get('chg') or 0, 0, 0])
            return {'t': t, 'toman': float(snap['toman']),
                    'usd': float(snap.get('usd') or 0),
                    'chg': float(snap.get('chg') or 0)}
        rows = _read_rows_locked()
        last = _latest_row(rows, 1)
        return _row_dict(last) if last else None


def sample_usd(price, chg=0.0):
    """نمونهٔ دلار (از همان قیمت لحظه‌ای tgju که چارت می‌گیرد) هر ۳۰ ثانیه."""
    try:
        price = float(price or 0)
    except (TypeError, ValueError):
        return
    if price <= 0:
        return
    now = time.time()
    with LOCK:
        rows = _read_rows_locked()
        last = _latest_row(rows, 4)
        if last and now - last[0] < SAMPLE_EVERY:
            return
        _append_locked([int(now), 0, 0, 0, price, float(chg or 0)])


# ------------------------- تاریخچهٔ بیتایکل -------------------------
def _bity_tf(bucket):
    for sec, tf in _BITY_TF:
        if bucket >= sec:
            return tf
    return '1m'


def _bity_raw(tf):
    """کندل‌های خام بیتایکل برای یک تایم‌فریم (با کش کوتاه؛ خطا → کش کهنه/خالی)."""
    if os.environ.get('TETHER_HISTORY', '1') == '0':
        return []
    ttl = 1800 if tf == '1d' else 120
    now = time.time()
    with LOCK:
        hit = _BITY.get(tf)
    if hit and hit[0] > now:
        return hit[1]
    rows = []
    try:
        q = urllib.parse.urlencode({'symbol': 'USDTIRT', 'source': 'ramzinex_spot',
                                    'time_frame': tf})
        req = urllib.request.Request(BITY_URL + '?' + q, headers={
            'User-Agent': UA, 'Accept': 'application/json',
            'Origin': 'https://widget.bitycle.com',
            'Referer': 'https://widget.bitycle.com/', 'Connection': 'close',
        })
        with urllib.request.urlopen(req, timeout=BITY_TIMEOUT) as r:
            j = json.loads(r.read().decode('utf-8', 'replace'))
        data = (j or {}).get('data') if isinstance(j, dict) else None
        for c in (data or []):
            try:
                t = int(c.get('t') or 0)
                cl = float(c.get('c') or 0)
                op = float(c.get('o') or cl)
                hi = float(c.get('h') or cl)
                lo = float(c.get('l') or cl)
            except (TypeError, ValueError, AttributeError):
                continue
            if t <= 0 or cl <= 0:
                continue
            hi = max(hi, op, cl)
            lo = min(lo, op, cl)
            rows.append({'t': t, 'o': op, 'h': hi, 'l': lo, 'c': cl, 'v': 0.0})
        rows.sort(key=lambda x: x['t'])
    except Exception as e:
        global _last_error
        _last_error = f'bitycle {type(e).__name__}: {e}'
        rows = hit[1] if hit else []
    with LOCK:
        _BITY[tf] = (now + (ttl if rows else 30), rows)
    return rows


def _bity_history(bucket):
    """کندل‌های تاریخی تتر هم‌باکت با نمونه‌ها/دلار (روزانه = ظهر UTC)."""
    raw = _bity_raw(_bity_tf(bucket))
    if not raw:
        return []
    out, cur = [], None
    for c in raw:
        t = int(c['t'])
        bt = ((t // 86400) * 86400 + 43200) if bucket >= 86400 else (t // bucket) * bucket
        if cur is None or cur['t'] != bt:
            if cur is not None:
                out.append(cur)
            cur = {'t': bt, 'o': c['o'], 'h': c['h'], 'l': c['l'], 'c': c['c'], 'v': 0.0}
        else:
            if c['h'] > cur['h']:
                cur['h'] = c['h']
            if c['l'] < cur['l']:
                cur['l'] = c['l']
            cur['c'] = c['c']
    if cur is not None:
        out.append(cur)
    if bucket > 86400:
        out = _aggregate(out, bucket)
    return out


def _merge_history(base, extra):
    """ادغام تاریخچه + نمونه‌ها؛ نمونهٔ تازه بستن را به‌روز می‌کند."""
    m = {int(c['t']): dict(c) for c in (base or [])}
    for c in (extra or []):
        k = int(c['t'])
        b = m.get(k)
        if b is None:
            m[k] = dict(c)
        else:
            b['h'] = max(b['h'], c['h'])
            b['l'] = min(b['l'], c['l'])
            b['c'] = c['c']
            if not b.get('o'):
                b['o'] = c['o']
            m[k] = b
    return [m[k] for k in sorted(m)]


# ------------------------- کندل و قیمت -------------------------
def _aggregate(candles, bucket):
    out, b = [], None
    for c in candles:
        bt = int(c['t']) // bucket * bucket
        if b is None or bt != b['t']:
            if b is not None:
                out.append(b)
            b = dict(c, t=bt)
        else:
            b['h'] = max(b['h'], c['h'])
            b['l'] = min(b['l'], c['l'])
            b['c'] = c['c']
    if b is not None:
        out.append(b)
    return out


def candles(kind, bucket, limit=90, from_ts=0, to_ts=0):
    """کندل OHLC از نمونه‌ها. kind: 'usdt' یا 'usd'.

    باکت روزانه/بزرگ‌تر مثل tgju با نیمه‌شب UTC + ۱۲ ساعت (ظهر UTC) علامت
    می‌خورد تا با کندل‌های روزانهٔ دلار (tgju) هم‌تاریخ باشد."""
    col = 4 if str(kind).lower() == 'usd' else 1
    bucket = max(60, int(bucket or 900))
    limit = max(1, min(int(limit or 90), LIMIT_MAX))
    with LOCK:
        rows = _read_rows_locked()
    out, cur = [], None
    for r in rows:
        v = float(r[col])
        if v <= 0:
            continue
        t = int(r[0])
        if bucket >= 86400:
            bt = (t // 86400) * 86400 + 43200
        else:
            bt = (t // bucket) * bucket
        if cur is None or cur['t'] != bt:
            if cur is not None:
                out.append(cur)
            cur = {'t': bt, 'o': v, 'h': v, 'l': v, 'c': v, 'v': 0.0}
        else:
            if v > cur['h']:
                cur['h'] = v
            if v < cur['l']:
                cur['l'] = v
            cur['c'] = v
    if cur is not None:
        out.append(cur)
    if bucket > 86400:
        out = _aggregate(out, bucket)
    if col == 1:                      # تتر: تاریخچهٔ بیتایکل زیر نمونه‌های ۳۰ثانیه‌ای
        hist = _bity_history(bucket)
        if hist:
            out = _merge_history(hist, out)
    if from_ts or to_ts:
        out = [c for c in out
               if (not from_ts or c['t'] >= int(from_ts))
               and (not to_ts or c['t'] <= int(to_ts))]
        if len(out) > RANGE_MAX:
            out = out[-RANGE_MAX:]
    elif len(out) > limit:
        out = out[-limit:]
    return out


def quote_tether(symbol='USDT_IRT'):
    """قیمت لحظه‌ای تتر (تومان) از آخرین نمونه — None اگر هیچ نمونه‌ای نیست."""
    s = sample_tether()
    with LOCK:
        rows = _read_rows_locked()
    last = _latest_row(rows, 1)
    if not s and not last:
        # هنوز نمونه‌ای ثبت نشده (اولین اجرا/قطعی ارزدیجیتال) → آخرین بستن تاریخچه
        h = _bity_history(86400)
        if not h:
            return None
        price = float(h[-1]['c'])
        prev = float(h[-2]['c']) if len(h) >= 2 else price
        pct = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
        return {
            'symbol': str(symbol or 'USDT_IRT'), 'price': price,
            'changePct': pct, 'change_value': round(price * pct / (100.0 + pct), 4) if pct != -100 else 0.0,
            'unit': 'Toman', 'name': 'تتر', 'source': 'arzdigital',
        }
    if s and s.get('toman', 0) > 0:
        price = float(s['toman'])
        pct = float(s.get('chg') or 0)
    else:
        price = float(last[1])
        pct = float(last[3])
    t_last = int(s['t']) if s else int(last[0])
    if not pct:
        base = 0.0
        target = t_last - 86400
        for r in rows:
            if float(r[1]) > 0 and r[0] >= target:
                base = float(r[1])
                break
        if base <= 0:
            base = float(last[1]) if last else 0.0
        if base > 0:
            pct = (price - base) / base * 100.0
    chg = price * pct / (100.0 + pct) if pct != -100 else 0.0
    return {
        'symbol': str(symbol or 'USDT_IRT'), 'price': price,
        'changePct': pct, 'change_value': round(chg, 4),
        'unit': 'Toman', 'name': 'تتر', 'source': 'arzdigital',
    }


def is_tether(symbol):
    """نمادهای تتر که از ارزدیجیتال خوانده می‌شوند."""
    return str(symbol or '').strip().upper() in (
        'USDT_IRT', 'USDTIRT', 'TETHER', 'USDT')
