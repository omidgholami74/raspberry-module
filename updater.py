#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
به‌روزرسانی آنلاین ماژول — فرمان از وب‌اپ می‌آید (backend/index.php?api=update).

check    → مقایسهٔ نسخهٔ نصب‌شده با مخزن راه‌دور؛ بدون هیچ تغییری
install  → آپدیت + نصب/به‌روزرسانی سرویس systemd + ری‌استارت خود سرویس
report   → نتیجه به سرور گزارش می‌شود (UpdateReporter)

دو حالت نصب پشتیبانی می‌شود و هر دو از «Check for updates» کار می‌کنند:
  1) نصب git (مخزنی در پوشهٔ ماژول یا بالاتر):  git pull --ff-only
  2) نصب کپی‌شده (install.sh فایل‌ها را در /opt/cryptochart کپی می‌کند و
     .git ندارد): آرشیو همان commit از مخزن راه‌دور دانلود و فایل‌های pi/
     کپی می‌شوند. این مسیر به هیچ ابزار بیرونی نیاز ندارد (urllib + tarfile
     از کتابخانهٔ استاندارد پایتون)، پس روی Pi Zero هم کار می‌کند.

آدرس مخزن: از git (حالت ۱)، وگرنه فایل REPO_URL که install.sh می‌نویسد،
وگرنه DEFAULT_REPO.
"""

import json
import os
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

PI_DIR = os.path.dirname(os.path.abspath(__file__))
SERVICE_NAME = 'cryptochart'
SERVICE_FILE = f'/etc/systemd/system/{SERVICE_NAME}.service'
DEFAULT_REPO = 'https://github.com/omidgholami74/rasberypicrypto.git'
DEFAULT_BRANCH = 'main'

# فایل‌هایی که ماژول از آن‌ها ساخته می‌شود — آپدیت فقط همین‌ها را عوض می‌کند
MODULE_FILES = ('chart.py', 'main.py', 'mini_chart.py', 'wifi.py',
                'market.py', 'tgju.py', 'tether.py',
                'updater.py', 'install.sh', 'netfix.sh')

UA = 'CryptoChart-Pi/1.0'
HTTP_TIMEOUT = 15
_REMOTE_CACHE = {'sha': '', 'ts': 0.0}     # check → install بدون درخواست تکراری به گیت‌هاب
ARCHIVE_HOST = 'https://codeload.github.com'
API_HOST = 'https://api.github.com'
# مودول با کاربر سرویس (dietpi/pi) اجرا می‌شود، پس برای بازنویسی یونیت systemd
# به sudo نیاز دارد؛ install.sh یک قاعدهٔ NOPASSWD برای همین یک فرمان می‌نویسد.
# (ری‌استارت سرویس نیازی به root ندارد: پروسه با systemd Restart=always خودش
#  بالا می‌آید — main.py بعد از install از حلقه خارج می‌شود.)
SUDO_CMD = '/usr/bin/sudo'
RECOMMENDED_ACTION = ('اگر مجوز نوشتن نبود، یک بار install.sh جدید را با sudo '
                      'اجرا کنید (chown پوشهٔ ماژول + قاعدهٔ sudo را تنظیم می‌کند)')


def _run(cmd, timeout=60, cwd=None, env=None):
    try:
        p = subprocess.run(cmd, cwd=cwd or PI_DIR, timeout=timeout, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return p.returncode, (p.stdout or b'').decode('utf-8', 'replace')
    except FileNotFoundError:
        return 127, f'{cmd[0]}: not found'
    except subprocess.TimeoutExpired:
        return 124, f'{cmd[0]}: timeout'
    except OSError as e:
        return 1, str(e)


def _read(path, limit=400):
    try:
        with open(path, encoding='utf-8') as f:
            return f.read().strip()[:limit]
    except OSError:
        return ''


def _write(path, text):
    try:
        with open(path, 'w', encoding='utf-8') as f:
            f.write(text)
        return True
    except OSError:
        return False


def _git(args, timeout=60, cwd=None):
    """اجرای git بدون پرسش تعاملی (رمز/یوزرنیم) تا هیچ‌وقت روی ترمینال گیر نکند."""
    env = dict(os.environ)
    env['GIT_TERMINAL_PROMPT'] = '0'
    env.setdefault('GIT_ASKPASS', 'true')
    return _run(['git'] + list(args), timeout=timeout, cwd=cwd, env=env)


# ------------------------- حالت فرمان آپدیت -------------------------
# هر فرمان فقط یک بار اجرا شود، حتی اگر ماژول وسط کار ری‌استارت شد.
# نتیجه‌ای که گزارشش قطع شد در فایل می‌ماند و بعد از بالا آمدن دوباره فرستاده می‌شود.
def _state_file(name):
    return os.path.join(PI_DIR, name)


def last_cmd_ts():
    try:
        with open(_state_file('.update_last_cmd'), encoding='utf-8') as f:
            return float(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def set_last_cmd_ts(ts):
    return _write(_state_file('.update_last_cmd'), '%.6f\n' % float(ts or 0))


def _save_pending(res, cmd_ts):
    try:
        _write(_state_file('.update_pending.json'), json.dumps({
            'cmdTs': float(cmd_ts or 0),
            'status': str((res or {}).get('status') or '')[:20],
            'message': str((res or {}).get('message') or '')[:300],
            'rev': str((res or {}).get('rev') or '')[:16],
            'from': str((res or {}).get('from_rev') or '')[:16],
        }, ensure_ascii=False))
    except Exception:
        pass


def _clear_pending():
    try:
        os.remove(_state_file('.update_pending.json'))
    except OSError:
        pass


def has_pending():
    """نتیجهٔ گزارش‌نشده‌ای روی دیسک مانده؟ (main دوره‌ای دوباره می‌فرستد)"""
    try:
        return os.path.exists(_state_file('.update_pending.json'))
    except OSError:
        return False


def flush_pending(reporter):
    """ارسال دوبارهٔ نتیجه‌ای که گزارشش (مثلاً به‌خاطر ری‌استارت) نرسیده بود."""
    try:
        with open(_state_file('.update_pending.json'), encoding='utf-8') as f:
            j = json.loads(f.read())
    except (OSError, ValueError):
        return None
    if not isinstance(j, dict):
        return None
    try:
        rep = reporter.report(status=str(j.get('status') or ''),
                              message=str(j.get('message') or ''),
                              rev=str(j.get('rev') or ''),
                              from_rev=str(j.get('from') or ''),
                              cmd_ts=float(j.get('cmdTs') or 0))
    except Exception:
        return None
    if rep is not None:
        _clear_pending()
    return rep


# ------------------------- محل مخزن git -------------------------
def repo_root():
    """پوشهٔ مخزن git که ماژول داخل آن است ('' اگر نصب کپی‌شده باشد).
    هم نصب‌های /opt/cryptochart/pi (کلون کامل) و هم مخزن‌های بالاتر پوشش
    داده می‌شوند."""
    d = PI_DIR
    for _ in range(4):
        if os.path.isdir(os.path.join(d, '.git')):
            return d
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return ''


def git_rev(short=True):
    """هش نسخهٔ نصب‌شده — از git اگر مخزن باشد، وگرنه فایل VERSION که
    install.sh می‌نویسد. خالی یعنی نسخه نامعلوم است."""
    root = repo_root()
    if root:
        code, out = _git(['rev-parse', '--short', 'HEAD'] if short
                         else ['rev-parse', 'HEAD'], timeout=10, cwd=root)
        if code == 0 and out.strip():
            return out.strip()
    return _read(os.path.join(PI_DIR, 'VERSION'), 64)


def repo_url():
    """آدرس مخزن برای حالت کپی‌شده: REPO_URL → تنظیمات git → پیش‌فرض پروژه."""
    root = repo_root()
    if root:
        code, out = _git(['remote', 'get-url', 'origin'], timeout=10, cwd=root)
        if code == 0 and out.strip():
            return out.strip()
    return _read(os.path.join(PI_DIR, 'REPO_URL')) or DEFAULT_REPO


def _parse_repo(url):
    """'https://github.com/o/r.git' یا 'git@github.com:o/r.git' → (owner, repo)."""
    u = (url or '').strip()
    if u.endswith('.git'):
        u = u[:-4]
    if u.startswith('git@'):
        rest = u.split('@', 1)[1]
        if ':' not in rest:
            return '', ''
        host, path = rest.split(':', 1)
    else:
        p = urllib.parse.urlparse(u)
        host, path = p.netloc, p.path
    if not host.endswith('github.com'):
        return '', ''
    parts = [x for x in path.split('/') if x]
    if len(parts) < 2:
        return '', ''
    return parts[0], parts[1]


def branch_name():
    """شاخهٔ ردیابی‌شده در حالت git، وگرنه main."""
    root = repo_root()
    if root:
        code, out = _git(['rev-parse', '--abbrev-ref', '--symbolic-full-name', '@{u}'],
                         timeout=10, cwd=root)
        if code == 0 and '/' in out.strip():
            return out.strip().split('/', 1)[1]
        code, out = _git(['rev-parse', '--abbrev-ref', 'HEAD'], timeout=10, cwd=root)
        if code == 0 and out.strip() and out.strip() != 'HEAD':
            return out.strip().splitlines()[-1].strip()
    return DEFAULT_BRANCH


# ------------------------- شبکه -------------------------
def _http_get(url, timeout=HTTP_TIMEOUT, token=''):
    headers = {
        'User-Agent': UA,
        'Accept': 'application/vnd.github+json, application/octet-stream',
        'Connection': 'close',
    }
    if token:                       # مخزن خصوصی → با توکن، وگرنه 404 می‌دهد
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def remote_sha(fresh=False):
    """هش کامل commit شاخه در مخزن راه‌دور — GitHub API، با fallback به
    git ls-remote (اگر git نصب باشد). خالی یعنی نشد.
    نتیجه ۹۰ ثانیه کش می‌شود تا check و install دو بار گیت‌هاب را نزنند."""
    now = time.time()
    if (not fresh and _REMOTE_CACHE['sha']
            and (now - _REMOTE_CACHE['ts']) < 90):
        return _REMOTE_CACHE['sha']
    owner, name = _parse_repo(repo_url())
    branch = branch_name()
    sha = ''
    if owner and name:
        url = f'{API_HOST}/repos/{owner}/{name}/commits/{urllib.parse.quote(branch)}'
        try:
            j = json.loads(_http_get(url, token=_repo_token()).decode('utf-8', 'replace'))
            sha = str((j or {}).get('sha') or '')
        except Exception:
            sha = ''
    if len(sha) < 7:
        sha = ''
        code, out = _git(['ls-remote', repo_url(), f'refs/heads/{branch}'], timeout=45)
        if code == 0:
            for line in out.splitlines():
                parts = line.split()
                if parts and len(parts[0]) >= 7 and parts[0].isalnum():
                    sha = parts[0]
                    break
    if sha:
        _REMOTE_CACHE['sha'] = sha
        _REMOTE_CACHE['ts'] = now
    return sha


def resolve_ref(ref):
    """هش کوتاه/کامل/نام شاخه → هش کامل commit (برای برگشت نسخه)."""
    ref = str(ref or '').strip()
    if not ref:
        return ''
    owner, name = _parse_repo(repo_url())
    if owner and name:
        url = f'{API_HOST}/repos/{owner}/{name}/commits/{urllib.parse.quote(ref)}'
        try:
            j = json.loads(_http_get(url, timeout=HTTP_TIMEOUT, token=_repo_token()).decode('utf-8', 'replace'))
            sha = str((j or {}).get('sha') or '')
            if re.match(r'^[0-9a-fA-F]{40}$', sha):
                return sha
        except Exception:
            pass
    if repo_root():
        code, out = _git(['rev-parse', ref + '^{commit}'], timeout=10, cwd=repo_root())
        if code == 0 and re.match(r'^[0-9a-fA-F]{40}$', out.strip()):
            return out.strip()
    return ref if re.match(r'^[0-9a-fA-F]{7,40}$', ref) else ''


def _git_remote_sha(cwd=None, timeout=120):
    """هش commit شاخهٔ ردیابی‌شده (حالت git) — با fetch تازه. خروجی: (sha کامل، خطا)."""
    root = cwd or repo_root()
    code, out = _git(['fetch', 'origin', '--tags'], timeout=timeout, cwd=root)
    if code != 0:
        return '', 'git fetch failed: ' + out.strip()[:140]
    branch = branch_name()
    for cand in ('@{u}', 'refs/remotes/origin/' + branch, 'refs/remotes/origin/main',
                 'refs/remotes/origin/master'):
        code, out = _git(['rev-parse', '--verify', cand], timeout=10, cwd=root)
        if code == 0 and out.strip():
            return out.strip().splitlines()[-1].strip(), ''
    return '', 'شاخهٔ ردیابی‌شده (upstream) تنظیم نیست — یکی از origin/main یا origin/master هم نبود'


def _remote_rev_git():
    """هش کوتاه HEAD شاخهٔ ردیابی‌شده (حالت git).
    اول GitHub API (سریع، تایم‌اوت ۱۵ ثانیه) و فقط اگر آن نشد git fetch؛
    «Check for updates» نباید پشت fetch کند/گیرکرده معطل بماند."""
    api = remote_sha(fresh=True)
    if api:
        return api[:7], ''
    sha, err = _git_remote_sha(timeout=45)
    if sha:
        return sha[:7], ''
    return '', err


def _ready():
    """(آماده‌بودن آپدیت آنلاین، پیام خطا)."""
    if repo_root():
        return True, ''
    owner, name = _parse_repo(repo_url())
    if not owner or not name:
        return False, ('آدرس مخزن نامعتبر است — فایل REPO_URL را با آدرس مخزن '
                       'گیت‌هاب پر کنید یا یک بار با git clone نصب کنید')
    return True, ''


def _installed_rev_is_known():
    rev = git_rev()
    return bool(rev) and rev.isalnum()


def _file_ok(path):
    """فایل پایتون سالم است؟ فقط کامپایل می‌شود (اجرا نمی‌شود)."""
    if not path.endswith('.py'):
        return True, ''
    try:
        with open(path, 'rb') as f:
            compile(f.read(), path, 'exec')
        return True, ''
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'


def _copy_module_files(src_dir):
    """فایل‌های ماژول را از پوشهٔ منبع (آرشیو بازشده) روی نصب می‌ریزد.

    دو محافظ مهم (علت «بعد از آپدیت ماژول بالا نمی‌آید»):
      1) همهٔ فایل‌های دانلودی قبل از دست‌زدن به نصب کامپایل می‌شوند؛ نسخهٔ
         ناقص/خراب اصلاً نصب نمی‌شود.
      2) نسخهٔ قبلی نگه داشته می‌شود و اگر کپی یا کامپایل فایل نصب‌شده خطا
         داد، همان نسخهٔ سالم برمی‌گردد (نصب نیمه‌کاره نه).
    خروجی: (موفق، پیام خطا)."""
    missing = [f for f in MODULE_FILES if not os.path.isfile(os.path.join(src_dir, f))]
    if missing:
        return False, 'فایل‌های لازم در آرشیو نیستند: ' + ','.join(missing[:4])
    for f in MODULE_FILES:
        ok, err = _file_ok(os.path.join(src_dir, f))
        if not ok:
            return False, f'نسخهٔ دانلودی سالم نیست ({f}: {err}) — نصب انجام نشد'

    old = {}
    for f in MODULE_FILES:
        try:
            with open(os.path.join(PI_DIR, f), 'rb') as fh:
                old[f] = fh.read()
        except OSError:
            old[f] = None

    def restore():
        for name, data in old.items():
            if data is None:
                continue
            try:
                with open(os.path.join(PI_DIR, name), 'wb') as fh:
                    fh.write(data)
            except OSError:
                pass

    for f in MODULE_FILES:
        try:
            shutil.copyfile(os.path.join(src_dir, f), os.path.join(PI_DIR, f))
        except OSError as e:
            restore()
            return False, (f'کپی {f} نشد ({e.strerror or e}) — ' + RECOMMENDED_ACTION)
        ok, err = _file_ok(os.path.join(PI_DIR, f))
        if not ok:
            restore()
            return False, (f'فایل نصب‌شده سالم نیست ({f}: {err}) — نسخهٔ قبلی '
                           'برگردانده شد')
    return True, ''


# ------------------------- بررسی و نصب -------------------------
def check():
    """بررسی وجود نسخهٔ جدید — بدون هیچ تغییری."""
    ok, err = _ready()
    if not ok:
        return dict(status='error', message=err, rev=git_rev())
    local = git_rev()
    if repo_root():
        remote, err = _remote_rev_git()
    else:
        sha = remote_sha(fresh=True)
        remote, err = (sha[:7], '') if sha else ('', 'دریافت نسخهٔ مخزن راه‌دور ناموفق بود')
    if not remote:
        return dict(status='error', message=err or 'نسخهٔ راه‌دور مشخص نشد', rev=local)
    if local == remote:
        miss = missing_files()
        if miss:
            return dict(status='available',
                        message=f'فایل‌های ماژول ناقص‌اند ({",".join(miss[:4])}) — نصب مجدد لازم است',
                        rev=local)
        return dict(status='uptodate', message=f'ماژول به‌روز است ({local})', rev=local)
    return dict(status='available', message=f'نسخهٔ جدید موجود است: {local} → {remote}',
                rev=local)


def _is_root():
    """root هستیم؟ (روی سیستم‌هایی که geteuid ندارند، مسیر بدون sudo)."""
    try:
        return os.geteuid() == 0
    except AttributeError:
        return True


def _refresh_service(env=None, timeout=45):
    """install.sh --update را اجرا می‌کند تا یونیت/نسخه تازه شود (apt نمی‌زند).
    این مرحله «بهترین تلاش» است: اگر دسترسی root نبود، کد تازه همین حالا در
    پوشهٔ ماژول است و پروسه با خروج خودش توسط systemd بالا می‌آید.

    CRYPTOCHART_NO_RESTART=1: install.sh خودش systemctl restart نکند.
    (قبلاً همان restart سرویس، پروسهٔ ماژول را وسط install می‌کشت تا نتیجه
    هرگز به سرور گزارش نشود؛ حالا خود main.py بعد از گزارش خارج می‌شود و
    systemd با تازه‌ترین فایل‌ها بالا می‌آورد.)
    خروجی: (موفق، خروجی/پیام)."""
    script = os.path.join(PI_DIR, 'install.sh')
    if not os.path.isfile(script):
        return False, 'install.sh در پوشهٔ ماژول نیست'
    cmd = ['bash', 'install.sh', '--update']
    if not _is_root() and SUDO_CMD and os.path.isfile(SUDO_CMD):
        cmd = [SUDO_CMD, '-n', '/usr/bin/bash', script, '--update']
    run_env = dict(os.environ if env is None else env)
    run_env['CRYPTOCHART_NO_RESTART'] = '1'
    try:
        p = subprocess.Popen(cmd, cwd=PI_DIR, env=run_env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as e:
        return False, str(e)
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, getattr(signal, 'SIGKILL', signal.SIGTERM))
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            out, _ = p.communicate(timeout=5)
        except Exception:
            out = b''
        return False, 'install.sh timeout'
    return p.returncode == 0, (out or b'').decode('utf-8', 'replace')


def _repo_token():
    """توکن اختیاری مخزن خصوصی: فایل REPO_TOKEN کنار ماژول یا متغیر GITHUB_TOKEN.
    بدون توکن همه‌چیز مثل قبل کار می‌کند (مخزن عمومی)."""
    tok = _read(os.path.join(PI_DIR, 'REPO_TOKEN'), 200) or os.environ.get('GITHUB_TOKEN', '')
    return tok.strip()


def _archive_urls(sha):
    """آدرس‌های آرشیو همان commit — codeload اول (سبک)، API به‌عنوان پشتیبان."""
    owner, name = _parse_repo(repo_url())
    if not owner or not name:
        return []
    return [f'{ARCHIVE_HOST}/{owner}/{name}/tar.gz/{sha}',
            f'{API_HOST}/repos/{owner}/{name}/tarball/{sha}']


def _extract_tar(raw, tmp):
    """آرشیو را در tmp باز می‌کند؛ خروجی: (تعداد فایل، پیام خطا).
    فقط فایل‌های معمولی و مسیرهای سالم استخراج می‌شوند."""
    tarpath = os.path.join(tmp, 'src.tar.gz')
    with open(tarpath, 'wb') as f:
        f.write(raw)
    with tarfile.open(tarpath, 'r:gz') as tf:
        members = []
        for m in tf.getmembers():
            if not m.isfile():
                continue
            name_m = m.name.replace('\\', '/')
            if name_m.startswith('/') or '..' in name_m.split('/'):
                continue
            members.append(m)
        if not members:
            return 0, 'آرشیو هیچ فایلی نداشت'
        tf.extractall(tmp, members=members)
    return len(members), ''


def _has_module_files(d):
    return all(os.path.isfile(os.path.join(d, f)) for f in MODULE_FILES)


def missing_files():
    """فایل‌های ماژول که در پوشهٔ نصب نیستند (مثلاً فایل جدیدی که آپدیت
    قبلی به‌خاطر لیست قدیمی کپی نکرده: tether.py)."""
    return [f for f in MODULE_FILES if not os.path.isfile(os.path.join(PI_DIR, f))]


def repair_missing():
    """فقط فایل‌های ناقص را از همان نسخه (git یا آرشیو) برمی‌گرداند.
    برای خودترمیمی هنگام شروع main.py — بدون نیاز به فرمان وب‌اپ."""
    ok, err = _ready()
    if not ok:
        return dict(status='error', message=err, rev=git_rev())
    miss = missing_files()
    if not miss:
        return dict(status='uptodate', message='همهٔ فایل‌های ماژول موجودند', rev=git_rev())
    root = repo_root()
    if root:
        _git(['fetch', 'origin'], timeout=120, cwd=root)
        rels = [os.path.relpath(os.path.join(PI_DIR, f), root) for f in miss]
        code, out = _git(['checkout', '--'] + rels, timeout=30, cwd=root)
        if code == 0 and not missing_files():
            return dict(status='repaired', rev=git_rev(),
                        message='فایل‌های ناقص از مخزن git برگشتند: ' + ', '.join(miss))
    sha = remote_sha(fresh=True)
    if not sha:
        ver = _read(os.path.join(PI_DIR, 'VERSION'), 64)
        sha = resolve_ref(ver) if ver else ''
    if not sha:
        return dict(status='error', rev=git_rev(),
                    message='دریافت نسخهٔ مخزن راه‌دور ناموفق بود — اینترنت را بررسی کنید')
    tmp, src = _download_tree(sha)
    if not tmp:
        return dict(status='error', rev=git_rev(), message='دانلود آرشیو ناموفق: ' + src)
    try:
        ok, err = _copy_module_files(src)
        if not ok:
            return dict(status='error', rev=git_rev(), message=err[:300])
        short = sha[:7]
        _write(os.path.join(PI_DIR, 'VERSION'), short)
        return dict(status='repaired', rev=short,
                    message='فایل‌های ناقص اصلاح شدند: ' + ', '.join(miss))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _describe_tree(tmp, limit=6):
    """خلاصهٔ ساختار آرشیو برای پیام خطا (چه چیزی واقعاً دانلود شده؟)"""
    try:
        items = sorted(os.listdir(tmp))
    except OSError:
        return 'ساختار آرشیو خوانده نشد'
    items = [x for x in items if x != 'src.tar.gz']
    shown = [x + '/' if os.path.isdir(os.path.join(tmp, x)) else x for x in items[:limit]]
    return ', '.join(shown) + ('…' if len(items) > limit else '')


def _find_module_dir(tmp):
    """پوشهٔ ماژول داخل آرشیو بازشده — مستقل از ساختار آرشیو.
    ترتیب: <ریشه>/pi (استاندارد گیت‌هاب) → هر پوشه‌ای تا عمق ۲ که همهٔ فایل‌های
    ماژول را دارد (مونوریپو/پوشهٔ تودرتو) → خود ریشه (آرشیو تخت یا ./‌محور).
    خروجی: (مسیر یا ''، توضیح ساختار برای پیام خطا)."""
    tops = sorted(x for x in os.listdir(tmp)
                  if os.path.isdir(os.path.join(tmp, x)))
    for r in tops:
        base = os.path.join(tmp, r)
        cand = os.path.join(base, 'pi')
        if os.path.isdir(cand) and _has_module_files(cand):
            return cand, ''                       # <repo>-<sha>/pi
        if _has_module_files(base):
            return base, ''                       # module files at repo root
                                                  # (e.g. raspberry-module)
    for r in tops:                       # هر عمقی تا ۲ سطح زیر ریشه
        base = os.path.join(tmp, r)
        for cur, dirs, _files in os.walk(base):
            depth = os.path.relpath(cur, base).count(os.sep)
            if depth >= 2:
                dirs[:] = []
                continue
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            if cur != base and _has_module_files(cur):
                return cur, ''
    for cand in (tmp, os.path.join(tmp, 'pi')):    # آرشیو تخت (بدون پوشهٔ بالا)
        if _has_module_files(cand):
            return cand, ''
    return '', _describe_tree(tmp)


def _download_tree(sha):
    """آرشیو همان commit را دانلود و باز می‌کند؛ خروجی: (پوشهٔ موقت، پوشهٔ ماژول)
    یا (None، پیام خطا). ساختار آرشیو مهم نیست: پوشهٔ حاوی فایل‌های ماژول پیدا
    می‌شود (استاندارد <repo>-<sha>/pi یا تودرتو یا تخت)."""
    urls = _archive_urls(sha)
    if not urls:
        return None, ('آدرس مخزن نامعتبر است — فایل REPO_URL را با آدرس مخزن '
                      'گیت‌هاب پر کنید یا یک بار با git clone نصب کنید')
    token = _repo_token()
    tmp = tempfile.mkdtemp(prefix='cryptochart-upd-')
    errs = []
    try:
        for url in urls:
            try:
                raw = _http_get(url, timeout=120, token=token)
            except urllib.error.HTTPError as e:
                errs.append('%s → HTTP %s' % (url, e.code))
                if e.code == 404 and not token:
                    errs.append('(مخزن خصوصی است یا آدرسش اشتباه — برای مخزن '
                                'خصوصی توکن را در فایل REPO_TOKEN بگذارید)')
                continue
            except Exception as e:
                errs.append('%s → %s: %s' % (url, type(e).__name__, e))
                continue
            if len(raw) < 200:
                errs.append('%s → پاسخ خالی (%d بایت)' % (url, len(raw)))
                continue
            try:
                nfiles, err = _extract_tar(raw, tmp)
            except Exception as e:
                errs.append('%s → آرشیو باز نشد (%s)' % (url, type(e).__name__))
                continue
            if err:
                errs.append('%s → %s' % (url, err))
                continue
            src, desc = _find_module_dir(tmp)
            if src:
                return tmp, src
            errs.append('%s → پوشهٔ ماژول پیدا نشد؛ داخل آرشیو: %s (%d فایل)'
                        % (url, desc or 'خالی', nfiles))
            for x in os.listdir(tmp):        # پاک‌سازی برای تلاش بعدی
                p = os.path.join(tmp, x)
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        msg = ' | '.join(errs)[:280] or 'آرشیو در دسترس نبود'
    except Exception as e:
        msg = '%s: %s' % (type(e).__name__, e)
    shutil.rmtree(tmp, ignore_errors=True)
    return None, msg


def install(ref=''):
    """نصب آخرین نسخهٔ شاخه (یا ref مشخص: هش کامیت/تگ/شاخه).
    هر دو حالت git و نصب کپی‌شده پشتیبانی می‌شوند؛ فایل‌های ناقص/خراب هرگز
    نصب نمی‌شوند. ری‌استارت را systemd با خروج main.py انجام می‌دهد."""
    ok, err = _ready()
    if not ok:
        return dict(status='error', message=err, rev=git_rev())
    ref = str(ref or '').strip()

    # ---------- حالت git ----------
    if repo_root():
        root = repo_root()
        local0 = git_rev()
        target = ''
        if ref:
            target = resolve_ref(ref)
            if target:
                code, _out = _git(['cat-file', '-e', target + '^{commit}'], timeout=10, cwd=root)
                if code != 0:
                    target = ''
            if not target:
                _git(['fetch', 'origin', ref], timeout=90, cwd=root)
                code, out = _git(['rev-parse', ref + '^{commit}'], timeout=10, cwd=root)
                if code == 0 and out.strip():
                    target = out.strip().splitlines()[-1].strip()
            if not target:
                return dict(status='error', rev=local0,
                            message='نسخه پیدا نشد: ' + ref[:40])
        else:
            target, terr = _git_remote_sha(root)
            if not target:
                return dict(status='error', rev=local0,
                            message='شاخهٔ راه‌دور مشخص نشد: ' + terr[:140])
        # reset --hard به‌جای pull --ff-only: بعد از یک برگشت نسخه هم آپدیت بعدی
        # باز کار می‌کند (pull --ff-only بعد از برگشت با خطای diverge می‌شکست).
        code, out = _git(['reset', '--hard', target], timeout=60, cwd=root)
        if code != 0:
            return dict(status='error', rev=local0,
                        message='git reset failed: ' + out.strip()[:120])
        local1 = git_rev()
        if local1 == local0:
            return dict(status='uptodate', message=f'همین حالا به‌روز بود ({local1})', rev=local1)
        env = dict(os.environ)
        env['CRYPTOCHART_REV'] = local1
        _refresh_service(env=env)          # بهترین تلاش (یونیت/نسخه)
        return dict(status='installed', rev=local1, from_rev=local0,
                    message=f'نصب شد ({local1}) — ماژول ری‌استارت می‌شود')

    # ---------- حالت نصب کپی‌شده (بدون git) ----------
    local0 = git_rev()
    if ref:
        sha = resolve_ref(ref)
        if not sha:
            return dict(status='error', rev=local0,
                        message='نسخه پیدا نشد (اینترنت/آدرس مخزن را بررسی کنید): ' + ref[:40])
    else:
        sha = remote_sha(fresh=True)
        if not sha:
            return dict(status='error', rev=local0,
                        message='دریافت نسخهٔ مخزن راه‌دور ناموفق بود '
                                f'({repo_url()}) — اینترنت/آدرس مخزن را بررسی کنید')
    short = sha[:7]
    miss = missing_files()
    if local0 == short and not miss and not ref:
        return dict(status='uptodate', message=f'همین حالا به‌روز بود ({short})', rev=short)
    # اگر نسخه یکی است ولی فایل جدیدی کم است (مثل tether.py) باز هم آرشیو را
    # بگیر و کپی کن — نه اینکه «به‌روز» برگردانیم و فایل هیچ‌وقت نصب نشود.
    tmp, src = _download_tree(sha)
    if not tmp:
        return dict(status='error', message='دانلود آرشیو ناموفق: ' + src, rev=local0)
    try:
        ok, err = _copy_module_files(src)
        if not ok:
            return dict(status='error', message=err[:300], rev=local0)
        _write(os.path.join(PI_DIR, 'VERSION'), short)
        env = dict(os.environ)
        env['CRYPTOCHART_REV'] = short
        _refresh_service(env=env)
        return dict(status='installed', from_rev=local0,
                    message=f'نصب شد ({short}) — ماژول ری‌استارت می‌شود', rev=short)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def rollback(ref):
    """نصب/برگشت به هر نسخه — هش کوتاه/کامل، نام شاخه یا تگ.
    فایل‌های دانلودی قبل از نصب کامپایل می‌شوند؛ نسخهٔ خراب هرگز نصب نمی‌شود."""
    ref = str(ref or '').strip()
    if not ref:
        return dict(status='error', message='نسخهٔ مقصد مشخص نیست', rev=git_rev())
    res = dict(install(ref) or {})
    if res.get('status') == 'installed':
        res['status'] = 'rolled_back'
        res['message'] = (f'نصب/برگشت به {res.get("rev", ref[:7])} '
                          f'(از {res.get("from_rev", "") or "?"}) — ماژول ری‌استارت می‌شود')
    elif res.get('status') == 'uptodate':
        res['status'] = 'rolled_back'
        res['message'] = f'نسخهٔ نصب‌شده همین بود ({res.get("rev", "")}) — تغییری لازم نبود'
    return res


class UpdateReporter:
    """گزارش نتیجهٔ آپدیت به سرور — مشابه WifiReporter."""

    def __init__(self, base_url):
        self.base = base_url.rstrip('/')

    def report(self, status='', message='', rev='', from_rev='', cmd_ts=0, tries=3):
        body = json.dumps({
            'action': 'report',
            'status': status[:20],
            'message': message[:300],
            'rev': rev[:16],
            'from': from_rev[:16],
            'cmdTs': float(cmd_ts or 0),
        }).encode('utf-8')
        for i in range(max(1, int(tries))):
            req = urllib.request.Request(
                f'{self.base}/index.php?api=update', data=body, method='POST',
                headers={'User-Agent': 'CryptoChart-Pi/1.0',
                         'Content-Type': 'application/json'})
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.loads(r.read().decode('utf-8'))
            except Exception:
                if i + 1 < tries:
                    time.sleep(1.0 + i)
        return None


def run_cmd(cmd, reporter, age_s=300, now=None):
    """اجرای فرمان آپدیت دریافتی از poll سرور:
    poll → {'updateCmd': {'cmd': 'check'|'install'|'rollback', 'ts': ..., 'ref': ...}}
    هر فرمان فقط یک بار اجرا می‌شود (ts قبل از اجرا در فایل ذخیره می‌شود تا
    ری‌استارت وسط کار باعث اجرای دوباره نشود) و نتیجه بلافاصله با
    UpdateReporter به سرور گزارش می‌شود (همراه با cmdTs تا وب‌اپ نتیجه را به
    همان فرمان نسبت دهد). اگر گزارش نرسد، نتیجه در فایل می‌ماند و
    flush_pending بعد از بالا آمدن دوباره می‌فرستد.
    now = ساعت سرور (serverTime پاسخ poll)؛ ساعت ماژول بدون RTC ممکن است
    غلط باشد و نباید مبنای سنجش سن فرمان باشد. None یعنی سن را سرور بررسی کند.
    خروجی: (cmd_that_ran_or_None, result_dict)
    """
    action = str((cmd or {}).get('cmd') or '').strip()
    ts = float((cmd or {}).get('ts') or 0)
    if not action or action not in ('check', 'install', 'rollback') or not ts:
        return None, None
    if now is not None and ts < (float(now) - age_s):
        return None, None   # فرمان قدیمی — نادیده بگیر
    set_last_cmd_ts(ts)
    try:
        if action == 'check':
            res = check()
        elif action == 'rollback':
            res = rollback(cmd.get('ref'))
        else:
            res = install(cmd.get('ref') or '')
    except Exception as e:
        res = dict(status='error', message=f'{type(e).__name__}: {e}'[:300], rev=git_rev())
    _save_pending(res, ts)
    try:
        rep = reporter.report(status=res.get('status', ''), message=res.get('message', ''),
                              rev=res.get('rev', ''), from_rev=res.get('from_rev', ''),
                              cmd_ts=ts)
        if rep is not None:
            _clear_pending()
    except Exception:
        pass
    return action, res


def _selftest():
    """خودآزمایی: check() بدون هیچ تغییری باید اجرا و dict بدهد."""
    import pprint
    print('install dir :', PI_DIR)
    print('repo root   :', repo_root() or '(copy install — archive mode)')
    print('repo url    :', repo_url())
    print('branch      :', branch_name())
    pprint.pprint(check())


if __name__ == '__main__':
    _selftest()  # اگر به‌روزرسانی آنلاین فرق کرد، اینجا می‌بینی
