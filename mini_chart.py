#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MiniChart — مینی‌چارت فشرده برای پنل‌های حالت چندچارت.
با محور Y (قیمت) و محور X (تاریخ/زمان) مستقل برای هر پنل.
"""

import time

from PIL import ImageDraw

# نکته: این ماژول عمداً چیزی از chart ایمپورت نمی‌کند (ایمپورت حلقوی)؛
# همهٔ منابع (theme، فونت، ابزار رسم) از renderer پاس‌داده‌شده می‌آیند.


class MiniChart:
    """یک پنل مینی‌چارت داخل مستطیل مشخص از تصویر اصلی."""

    def __init__(self, renderer):
        self.r = renderer  # دسترسی به img/d/theme/fonts

    def draw(self, rect, candles, symbol, interval, chart_type, price, change_pct, stale,
             alert=False, mark_from=0.0, mark_to=0.0, mark_color='', marks_list=None,
             trend_lines=None, pane_ind=None, ind_params=None, fonts=None,
             price_scale=1.0, x_cal='jalali', overlay=None, hl_scale=1.3,
             line_scale=1.0):
        d = self.r.d
        t = self.r.theme
        x0, y0, x1, y1 = rect
        pad = 6
        # ایمپورت تنبل (مانند fmt_price) تا حلقهٔ ایمپورت ایجاد نشود
        from chart import (alert_phase, axis_gap, hex_to_rgb, iran_clock, scale,
                           overlay_trim_main, overlay_points, overlay_valid_points,
                           overlay_last_price, overlay_ohlc, overlay_colors,
                           draw_hl_marks, draw_trend_prices)
        fonts = fonts or {}
        pane_ind = pane_ind or {}

        # قاب پنل — در آلارم به‌صورت چشمکی قرمز ↔ سبز
        blink = getattr(self.r, '_blink', False)
        ph = alert_phase(blink) if alert else None
        if alert:
            fill, edge = ph['panel'], ph['edge']
        else:
            fill, edge = t['panel'], t['sep']
        d.rectangle([x0, y0, x1 - 1, y1 - 1], fill=fill, outline=edge,
                    width=2 if alert else 1)

        if len(candles) < 2:
            self.r._text(((x0 + x1) // 2, (y0 + y1) // 2), '…', 14, t['dim'], anchor='mm')
            self.r._mark(rect)
            return

        # نمودار دوم همین پنل: هم‌ترازی مشترک با چارت اصلی (مثل حالت تکی)
        ov_pts, ov_last, ov_series = [], 0.0, []
        if overlay:
            if overlay_valid_points(overlay):
                candles = overlay_trim_main(candles, overlay)
                ov_pts, ov_last = overlay_points(candles, overlay)
                ov_series = overlay_ohlc(candles, overlay)
        closes = [c['c'] for c in candles]
        lo, hi = min(closes), max(closes)
        if ov_pts:
            ov_vals = [v for _i, v in ov_pts]
            lo = min(lo, min(ov_vals))
            hi = max(hi, max(ov_vals))
        for _i, _oo, oh, ol, _oc in ov_series:
            lo = min(lo, ol)
            hi = max(hi, oh)
        # بازهٔ قیمتی هدف این پنل وارد اسکیل نمی‌شود (عدم اثر روی محور)
        marks = [float(m) for m in (mark_from, mark_to) if m and m > 0]
        pad_v = (hi - lo) * 0.08 or 1e-9
        lo, hi = lo - pad_v, hi + pad_v

        # ---------- محور Y (قیمت) و محور X (تاریخ) هر پنل ----------
        # اندازهٔ فونت برچسب‌های محور از fontScales.pane (٪)
        from chart import fmt_axis as _fa
        pax_size = max(6, int(9 * scale(None, fonts.get('pane', 100))))
        pw_panel = x1 - x0
        cap = max(26, int(pw_panel * 0.34))
        # اگر بلندترین برچسب در نوار محور جا نمی‌شود، فونت کم شود تا سرریز نکند
        while True:
            f_pax = self.r.fonts.get(pax_size)
            wmax = max(d.textlength(_fa(v), font=f_pax) for v in (lo, hi,
                        lo + (hi - lo) / 2))
            if int(wmax) + 8 <= cap or pax_size <= 6:
                break
            pax_size -= 1
        axw = max(26, min(int(wmax) + 8, cap))
        # نوار تاریخ پایین پنل — فقط اگر پنل به‌اندازهٔ کافی بلند باشد
        date_h = max(10, pax_size + 4) if (y1 - y0) >= 92 else 0

        # هدر: نماد + تایم‌فریم (بالا-راست) — فونت مقیاس‌پذیر
        sym_size = max(9, int(12 * scale(None, fonts.get('symbol', 100))))
        tf_size = max(8, int(10 * scale(None, fonts.get('timeframe', 100))))
        # قیمت لحظه‌ای هم مثل حالت تکی با priceFont بزرگ می‌شود؛
        # (!_price_scale روی renderer) ناسازگار → تک‌تک پنل‌ها مستقل از cfg،
        # پس scale از _draw_multi پاس داده می‌شود.
        price_sc = max(0.6, min(3.0, float(price_scale or 1.0)))
        price_size = max(9, int(11 * price_sc))
        chg_size = max(8, int(10 * price_sc))
        from chart import fmt_price as _fp
        ps = _fp(price) if price else ''
        sym_txt = f'{symbol[:10]}'
        iv_txt = interval.upper()
        inner_w = pw_panel - pad * 2
        # در پنل‌های باریک نماد/تایم‌فریم و قیمت روی هم می‌افتادند؛ نماد کوچک
        # می‌شود تا هر دو بلوک جای خود را داشته باشند.
        while sym_size > 8 and (
                d.textlength(sym_txt, font=self.r.fonts.get(sym_size, True))
                + 8 + d.textlength(iv_txt, font=self.r.fonts.get(tf_size))
                + ((int(d.textlength(ps, font=self.r.fonts.get(price_size, True))) + 8)
                   if ps else 0)) > inner_w:
            sym_size -= 1
        # ارتفاع هدر با بزرگ‌شدن فونت قیمت هماهنگ تا قیمت/درصد جای خود را داشته باشند
        head_h = max(22, sym_size + 10, price_size + 8)
        self.r._text((x0 + pad, y0 + head_h // 2), sym_txt, sym_size, t['text'], True, 'lm')
        sw = d.textlength(sym_txt, font=self.r.fonts.get(sym_size, True))
        tfw = d.textlength(iv_txt, font=self.r.fonts.get(tf_size))
        self.r._text((x0 + pad + sw + 8, y0 + head_h // 2), iv_txt, tf_size, t['accent'], anchor='lm')

        # قیمت + درصد (بالا-چپ) — فونت درشت قیمت زنده
        ch_col = t['up'] if change_pct >= 0 else t['down']
        p_size = price_size
        if ps:
            # اگر عدد بزرگ جا نشد، اندازه به‌صورت خودتنظیم کوچک می‌شود
            avail_pw = max(30, inner_w - (pad + sw + 8 + tfw) - 8)
            while p_size > 9 and d.textlength(ps, font=self.r.fonts.get(p_size, True)) > avail_pw:
                p_size -= 1
            pw = d.textlength(ps, font=self.r.fonts.get(p_size, True))
            self.r._text((x1 - pad - pw, y0 + head_h // 2), ps, p_size, ch_col, True, 'lm')
        # قیمت نمودار دوم با نامش — زیر قیمت اصلی، هم‌اندازه و با رنگ متفاوت
        ov_txt = ''
        if overlay and ov_pts:
            ov_name = str((overlay or {}).get('symbol') or '').upper()[:12]
            ov_price = overlay_last_price(overlay, ov_last)
            ov_txt = (ov_name + ' ' + (_fp(ov_price) if ov_price > 0 else '')).strip()
        row_h = max(26, (p_size + 8) if ov_txt else 0, chg_size + 16)
        row_y = y0 + head_h + row_h / 2
        chs = ('+' if change_pct >= 0 else '') + f'{change_pct:.1f}%'
        cw = d.textlength(chs, font=self.r.fonts.get(chg_size, True))
        if ov_txt:
            self.r._text((x0 + pad, row_y), chs, chg_size, ch_col, anchor='lm')
            osz = p_size
            avail_ov = max(20, inner_w - cw - 8)
            while osz > 9 and d.textlength(ov_txt, font=self.r.fonts.get(osz, True)) > avail_ov:
                osz -= 1
            self.r._text((x1 - pad, row_y), ov_txt, osz, (180, 120, 255), True, 'rm')
        else:
            self.r._text((x1 - pad - cw, row_y), chs, chg_size, ch_col, anchor='lm')

        # ناحیهٔ رسم + خط بازهٔ هدف (با فونت بزرگ درصد، پلات کمی پایین‌تر شروع می‌شود)
        gx0, gy0 = x0 + pad, y0 + head_h + row_h
        axx = x1 - pad - axw                 # شروع نوار محور Y (جداکننده همین‌جا)
        # فاصلهٔ کوچک نمودار از محور Y — خطوط و کندل تا خودِ محور نمی‌روند
        gx1, gy1 = axx - axis_gap(x1 - x0), y1 - pad - 4 - date_h
        gw, gh = gx1 - gx0, gy1 - gy0
        if gw < 20 or gh < 14:
            self.r._mark(rect)
            return

        # شبکهٔ افقی + برچسب قیمت سمت راست پنل (محور Y)
        # در پنل‌های کم‌ارتفاع برچسب‌ها روی هم می‌افتادند؛ فقط برچسب‌هایی
        # کشیده می‌شوند که فاصلهٔ عمودی کافی دارند (خطوط شبکه سر جای خود می‌مانند).
        lab_step = 1
        band = gh / 5.0
        while lab_step < 4 and band * lab_step < (pax_size + 4):
            lab_step += 1
        for i in range(1, 5):
            gy = gy0 + gh * i / 5
            self.r._dashed_h(int(gy), gx0, gx1, t['grid'])
            if i % lab_step == 0:
                self.r._text((axx + 4, gy), _fa(hi - (hi - lo) * i / 5),
                             pax_size, t['grid_txt'], anchor='lm')
        self.r.d.line([(axx, gy0), (axx, gy1)], fill=t['sep'])

        fg = None
        if alert:
            # محتوای پنل هم با فاز قرمز/سبز آلارم هماهنگ می‌شود
            fg, fg2 = ph['text'], ph['dim']
            t = dict(t, panel=fill, up=fg, down=fg2, line=fg, bb=fg2,
                     grid=fg2, text=fg, dim=fg2, accent=fg2, sep=fg2)
            ch_col = fg

        n = len(candles)
        slot = gw / n

        def Y(v):
            return gy1 - (v - lo) / (hi - lo) * gh

        def clipY(v):
            return int(max(gy0, min(Y(v), gy1)))

        # خط راهنمای میانی
        mid = (gy0 + gy1) // 2
        self.r._dashed_h(mid, gx0, gx1, t['grid'], 3, 5)

        # نمودار دوم: کندل‌های محو با رنگ متفاوت (بنفش/آبی)، پشت کندل‌های اصلی
        if ov_series:
            ov_up, ov_dn = overlay_colors(t)
            obw = max(1, min(int(slot * 0.34), 10))
            for i, o, h, l, c in ov_series:
                x = int(gx0 + i * slot + slot / 2)
                col = ov_up if c >= o else ov_dn
                d.line([(x, clipY(h)), (x, clipY(l))], fill=col)
                top, bot = clipY(o), clipY(c)
                if top > bot:
                    top, bot = bot, top
                if bot - top < 1:
                    bot = top + 1
                d.rectangle([x - obw // 2, top, x + obw // 2, bot], fill=col)

        if chart_type in ('candles', 'heikin'):
            bw = max(1, min(int(slot * 0.6), 8))
            for i, c in enumerate(candles):
                x = int(gx0 + i * slot + slot / 2)
                col = t['up'] if c['c'] >= c['o'] else t['down']
                # سایه و بدنه به ناحیهٔ رسم بریده می‌شوند تا روی هدر/تاریخ نیفتند
                d.line([(x, clipY(c['h'])), (x, clipY(c['l']))], fill=col)
                # ترتیب مهم است: در تصویر، کندل صعودی (c >= o) بازهٔ y کوچکتری
                # دارد؛ اگر پیش از بررسی «بدنهٔ نازک» min/max نکنیم، bot - top
                # منفی می‌شود و بدنهٔ کندل‌های سبز به یک خط یک‌پیکسلی تا می‌خورد
                # (LCD با ادیتور و حالت تکی یکی نمی‌شد).
                yo, yc = clipY(c['o']), clipY(c['c'])
                top, bot = min(yo, yc), max(yo, yc)
                if bot - top < 1:
                    bot = top + 1
                d.rectangle([x - bw // 2, top, x + bw // 2, bot], fill=col)
        else:
            # line / area با فیل EMA سبک روی دیتای اصلی
            pts = [(int(gx0 + i * slot + slot / 2), clipY(v)) for i, v in enumerate(closes)]
            col = t['line']
            if chart_type == 'area':
                poly = [(gx0, gy1)] + pts + [(gx1, gy1)]
                d.polygon(poly, fill=t['bb'])  # رنگ ملایم بولینگر به‌عنوان فیل
            self.r._polyline(pts, col, 2)

        # اندیکاتورهای پنل — سه Moving Average (ma1/ma2/ma3) با پارامترهای هر پنل.
        # فرمت قدیمی (ma/ema/bbands) نادیده گرفته می‌شود؛ ma قدیمی → ma1.
        try:
            from chart import sma_series
            closes_all = closes
            ip = ind_params or {}
            for mid, dflt, ckey in (('ma1', 20, 'accent'), ('ma2', 50, 'ema'), ('ma3', 200, 'bb')):
                ent = pane_ind.get(mid)
                if not isinstance(ent, dict) and mid == 'ma1':
                    ent = pane_ind.get('ma')
                if not (isinstance(ent, dict) and ent.get('on')):
                    continue
                try:
                    per = max(2, int(ent.get('period') or (ip.get(mid) or {}).get('period') or dflt))
                except (TypeError, ValueError):
                    per = dflt
                pts = [(int(gx0 + i * slot + slot / 2), clipY(v))
                       for i, v in enumerate(sma_series(closes_all, per)) if v is not None]
                self.r._polyline(pts, fg or t[ckey], 1)
        except Exception:
            pass

        # بازه‌های قیمتی چندگانهٔ رنگی + بازهٔ سادهٔ قدیمی (بدون تغییر اسکیل)
        seen = False
        for mrec in (marks_list or []):
            lo_m, hi_m = float(mrec.get('from') or 0), float(mrec.get('to') or 0)
            if not lo_m and not hi_m:
                continue
            mcol = hex_to_rgb(mrec.get('color'), None) or fg or t['accent']
            vals_m = sorted(v for v in (lo_m, hi_m) if v > 0)
            if len(vals_m) == 2 and vals_m[0] != vals_m[1]:
                ya, yb = clipY(vals_m[-1]), clipY(vals_m[0])
                d.rectangle([gx0, ya, gx1, max(yb, ya + 1)], outline=mcol)
            else:
                self.r._dashed_h(clipY(vals_m[0]), gx0, gx1, mcol, 3, 4)
            seen = True
        if not seen and marks:
            mcol = hex_to_rgb(mark_color, None) or fg or t['accent']
            if len(marks) == 2 and marks[0] != marks[1]:
                ya, yb = clipY(max(marks)), clipY(min(marks))
                d.rectangle([gx0, ya, gx1, max(yb, ya + 1)], outline=mcol)
            else:
                self.r._dashed_h(clipY(marks[0]), gx0, gx1, mcol, 3, 4)

        # خطوط رسم‌شدهٔ کاربر — مختصات درصدی ۰..۱۰۰ از «ناحیهٔ رسم» (نه کل پنل).
        # این همان قراردادی است که ادیتور وب می‌نویسد (posOf نسبت به مستطیل پلات)
        # و chart.py در حالت تکی هم همان را می‌خواند. پیش‌تر مختصات روی کل پنل
        # نگاشت می‌شد، پس خطی که در وب کشیده می‌شد روی LCD جای دیگری می‌افتاد.
        # لنگر عمودی قیمت (py) — مثل chart.py: اگر قیمت‌ها معتبر و هم‌طول
        # pts بودند از Y(price) استفاده می‌شود، وگرنه درصد قدیمی
        trend_tags = []
        for ln in (trend_lines or []):
            if not isinstance(ln, dict):
                continue
            lcol = hex_to_rgb(ln.get('color'), None) or fg or t['line']
            is_h = bool(ln.get('horiz'))          # خط افقی سقف/کف (یک قیمت)
            py = ln.get('py') or []
            use_py = isinstance(py, (list, tuple)) and len(py) == len(ln.get('pts') or [])
            pts = []
            for ti, pt in enumerate(ln.get('pts') or []):
                try:
                    fx = max(0.0, min(1.0, float(pt[0]) / 100.0))
                    fy = max(0.0, min(1.0, float(pt[1]) / 100.0))
                except (TypeError, ValueError, IndexError):
                    continue
                xx = int(gx0 + fx * (gx1 - 1 - gx0))
                yy = None
                if use_py:
                    try:
                        pv = float(py[ti])
                    except (TypeError, ValueError):
                        pv = 0.0
                    if pv > 0:
                        yy = clipY(pv)
                if yy is None:
                    yy = int(gy0 + fy * (gy1 - gy0))
                pts.append((xx, yy))
            if len(pts) >= 2:
                self.r._polyline(pts, lcol, 1)
                # قیمت نقاط انتهایی خط (خط افقی: یک تگ در سمت راست)
                if is_h or len(pts) == 2:
                    for ti in ([len(pts) - 1] if is_h else [0, len(pts) - 1]):
                        pr = 0.0
                        if use_py:
                            try:
                                pr = float(py[ti])
                            except (TypeError, ValueError):
                                pr = 0.0
                        if not (pr > 0):
                            pr = lo + (gy1 - pts[ti][1]) / max(1, gy1 - gy0) * (hi - lo)
                        trend_tags.append((pts[ti][0], pts[ti][1], pr, lcol))
        if alert:
            self.r._text((x0 + pad, (gy0 + 9) if ov_txt else (row_y)), 'ALERT', 9,
                         ph['edge'], True, 'lm')

        # قیمت خطوط رسم‌شده روی پنل (مثل بوم ادیتور وب؛ فونت با lineFont)
        tag_boxes = []
        if trend_tags:
            lsz = max(7, int(round(10 * max(0.6, min(3.0, float(line_scale or 1.0))))))
            tag_boxes = draw_trend_prices(self.r, trend_tags, lsz,
                                          gx0 + 1, gx1 - 1, gy0 + 1, gy1 - 1)

        # سقف/کف هر سری روی خود پنل (حتی در حالت چندتایی و نمودار دوم روی‌هم)
        hl_sz = max(7, int(round(pax_size * max(0.6, min(3.0, float(hl_scale or 1.3))))))
        draw_hl_marks(self.r, t, candles, overlay,
                      lambda i: gx0 + i * slot + slot / 2, Y,
                      gx0 + 1, gx1 - 1, gy0 + 1, gy1 - 1, hl_sz,
                      candle_like=chart_type in ('candles', 'heikin'),
                      reserved=tag_boxes)

        # محور X — نوار تاریخ/زمان پایین پنل (شمسی یا میلادی از کانفیگ)
        if date_h:
            from chart import epoch_to_jalali as _e2j
            step = (candles[1]['t'] - candles[0]['t']) if n > 1 else 0
            show_date = step >= 80000            # فقط روزانه به بالا تاریخ؛ درون‌روزی ساعت تهران

            def _xlab(tt):
                if show_date:
                    if x_cal == 'gregorian':
                        g = time.gmtime(tt)
                        return f'{g.tm_year}/{g.tm_mon:02d}/{g.tm_mday:02d}'
                    jy, jm, jd = _e2j(tt)
                    return f'{jy}/{jm:02d}/{jd:02d}'
                return time.strftime('%H:%M', iran_clock(tt))

            # تعداد برچسب‌ها از طول متن و اندازهٔ فونت حساب می‌شود تا روی پنل‌های
            # باریک تاریخ‌ها روی هم نیفتند (قبلاً حداقل ۲ برچسب بود و تداخل داشت).
            # همین قاعده در وب‌اپ هم پیاده شده تا هر دو یکی بمانند.
            lab_len = max(len(_xlab(int(candles[0]['t']))),
                          len(_xlab(int(candles[-1]['t']))))
            n_lab = max(1, min(4, int(gw // (lab_len * pax_size * 0.62 + 4))))
            for k in range(n_lab):
                idx = min(n - 1, int((k + 0.5) / n_lab * n))
                tt = int(candles[idx]['t'])
                lab = _xlab(tt)
                lw = d.textlength(lab, font=self.r.fonts.get(pax_size))
                lx2 = gx0 + gw * (k + 0.5) / n_lab
                lx2 = max(gx0 + lw / 2, min(lx2, gx1 - lw / 2))
                self.r._text((int(lx2), gy1 + date_h / 2), lab, pax_size,
                             t['grid_txt'], anchor='mm')
            self.r.d.line([(gx0, gy1), (gx1, gy1)], fill=t['sep'])

        # نقطهٔ انتهایی
        lx = int(gx0 + (n - 1) * slot + slot / 2)
        ey = clipY(closes[-1])
        d.ellipse([lx - 2, ey - 2, lx + 2, ey + 2], fill=ch_col)

        if stale:
            # بالای نوار تاریخ محور X — تا با برچسب‌های تاریخ تداخل نکند
            self.r._text((x0 + pad, y1 - pad - 6 - date_h), 'CACHE', 8, t['down'], anchor='lm')

        self.r._mark(rect)
