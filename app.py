from flask import Flask, jsonify, render_template, session, redirect, url_for, request, send_from_directory, abort
import sqlite3, os, secrets, string, smtplib, random, hmac, json
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from werkzeug.security import generate_password_hash, check_password_hash
import requests as _http
from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env'), override=True)

# ── Mail ayarları ─────────────────────────────────────────────
MAIL_USERNAME = os.environ.get('MAIL_USERNAME', '')
MAIL_PASSWORD = os.environ.get('MAIL_PASSWORD', '')

# Görünen gönderen: kendi alan adına geçince MAIL_FROM'u ayarlaman yeterli
# (ör. MAIL_FROM="3N Finans <bulten@3nfinans.com>"). Boşsa Gmail hesabı kullanılır.
MAIL_FROM      = os.environ.get('MAIL_FROM', '')
MAIL_REPLY_TO  = os.environ.get('MAIL_REPLY_TO', '')


def _html_to_text(html: str) -> str:
    """HTML gövdeden kaba düz metin üretir (spam filtreleri düz metin alternatifi bekler)."""
    import re as _re
    t = _re.sub(r'(?is)<(script|style).*?</\1>', ' ', html or '')
    t = _re.sub(r'(?i)<br\s*/?>|</p>|</div>|</tr>', '\n', t)
    t = _re.sub(r'(?s)<[^>]+>', '', t)
    t = (t.replace('&nbsp;', ' ').replace('&amp;', '&')
           .replace('&lt;', '<').replace('&gt;', '>').replace('&#39;', "'"))
    t = _re.sub(r'\n{3,}', '\n\n', t)
    return '\n'.join(line.strip() for line in t.splitlines()).strip()


def send_email(to_addr: str, subject: str, body: str,
               text_body: str = None, unsubscribe_url: str = None) -> bool:
    """Email gönder (SMTP sağlayıcısı mailer.py'den — env ile değiştirilebilir)."""
    try:
        import mailer
        msg = _build_message(to_addr, subject, body, text_body, unsubscribe_url)
        s = mailer.smtp_connect(timeout=20)
        try:
            s.sendmail(mailer.envelope_sender(), to_addr, msg.as_string())
        finally:
            try: s.quit()
            except Exception: pass
        return True
    except Exception as e:
        print(f'Email gönderilemedi: {e}')
        return False


def _build_message(to_addr: str, subject: str, html_body: str,
                   text_body: str = None, unsubscribe_url: str = None):
    """Teslimat dostu mesaj: düz metin + HTML, Reply-To, List-Unsubscribe."""
    from email.utils import formatdate, make_msgid
    import mailer
    msg = MIMEMultipart('alternative')          # 'mixed' değil → doğru yapı
    msg['From']     = mailer.from_header()
    msg['To']       = to_addr
    msg['Subject']  = subject
    msg['Date']     = formatdate(localtime=True)
    msg['Message-ID'] = make_msgid(domain='3nfinans.com')
    msg['Reply-To'] = mailer.reply_to()
    if unsubscribe_url:
        # Gmail/Yahoo toplu gönderim şartı: tek tıkla abonelikten çıkma
        msg['List-Unsubscribe'] = f'<{unsubscribe_url}>'
        msg['List-Unsubscribe-Post'] = 'List-Unsubscribe=One-Click'
    msg.attach(MIMEText(text_body or _html_to_text(html_body), 'plain', 'utf-8'))
    msg.attach(MIMEText(html_body, 'html', 'utf-8'))   # HTML son sırada olmalı
    return msg

# ── Discord OAuth2 ───────────────────────────────────────────
DISCORD_CLIENT_ID     = os.environ.get('DISCORD_CLIENT_ID',     '1505961330732044308')
DISCORD_CLIENT_SECRET = os.environ.get('DISCORD_CLIENT_SECRET', '')
DISCORD_REDIRECT_URI  = os.environ.get('DISCORD_REDIRECT_URI',  'https://www.3nfinans.com/auth/discord/callback')
DISCORD_GUILD_ID      = os.environ.get('DISCORD_GUILD_ID',      '1119373930885546087')
DISCORD_ROLE_ID       = os.environ.get('DISCORD_ROLE_ID',       '1196022785114378380')

app = Flask(__name__)
app.secret_key = os.environ.get('SECRET_KEY') or secrets.token_hex(32)  # .env yoksa geçici rastgele anahtar (sabit yedek yok)

# ── Oturum: kullanıcı "Çıkış"a basmadıkça açık kalsın ─────────────────────
# Flask'ın varsayılanı "tarayıcı oturumu" cookie'sidir: tarayıcı (veya PC)
# kapanınca silinir → kullanıcı atılır. Kalıcı işaretleyip ömrü 1 yıl veriyoruz.
# SESSION_REFRESH_EACH_REQUEST her istekte bitiş tarihini ileri iter; siteye
# ara sıra giren kullanıcının oturumu pratikte hiç düşmez.
app.config.update(
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
    SESSION_REFRESH_EACH_REQUEST=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    # Üretim HTTPS; yerelde http ile denerken .env'e SESSION_COOKIE_SECURE=0 koy
    SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '1') != '0',
)


@app.context_processor
def _inject_admin():
    return {'is_admin': _admin_ok(), 'is_native_app': _is_native_app()}


@app.after_request
def _security_headers(resp):
    """Temel tarayıcı güvenlik başlıkları (Cloudflare bunları eklemiyor)."""
    h = resp.headers
    h.setdefault('X-Content-Type-Options', 'nosniff')
    h.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')   # admin gizli URL'si dış sitelere sızmasın
    h.setdefault('X-Frame-Options', 'SAMEORIGIN')                         # site kendi iframe'lerini kullanıyor
    h.setdefault('Strict-Transport-Security', 'max-age=15552000')
    return resp


@app.after_request
def _persist_session(resp):
    """Girişli oturumu kalıcı işaretle — login isteğinin kendisi de dahil.
    (after_request, Flask oturumu cookie'ye yazmadan önce çalışır.)"""
    if session.get('logged_in') and not session.permanent:
        session.permanent = True
    return resp

# Analytics IDs (isteğe bağlı — .env'e ekle)
if os.environ.get('GA4_ID'):
    app.config['GA4_ID'] = os.environ['GA4_ID']
if os.environ.get('CLARITY_ID'):
    app.config['CLARITY_ID'] = os.environ['CLARITY_ID']

# ── TEFAS Blueprint ─────────────────────────────────────────
from tefas_api import tefas_bp
app.register_blueprint(tefas_bp)

# ── BİST Tracker Blueprint ──────────────────────────────────
from bist_api import bist_bp
app.register_blueprint(bist_bp)
from usa_api import usa_bp
app.register_blueprint(usa_bp)

# ── PWA: service worker + manifest ─────────────────────────
@app.route('/sw.js')
def service_worker():
    """Service worker KÖK kapsamdan sunulmalı — /static/sw.js olsaydı yalnızca
    /static/* isteklerini kontrol edebilirdi. Ayrıca hiç cache'lenmemeli, yoksa
    güncel sürüm kullanıcılara ulaşmaz."""
    resp = send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Content-Type'] = 'application/javascript; charset=utf-8'
    return resp


@app.route('/manifest.json')
def web_manifest():
    resp = send_from_directory(os.path.join(app.root_path, 'static'), 'manifest.json')
    resp.headers['Content-Type'] = 'application/manifest+json; charset=utf-8'
    return resp


# ── Web Push ───────────────────────────────────────────────
@app.route('/api/push/public-key')
def push_public_key():
    """Tarayıcının applicationServerKey olarak kullanacağı VAPID açık anahtarı."""
    import push
    return jsonify({'key': push.VAPID_PUBLIC_KEY})


@app.route('/api/push/subscribe', methods=['POST'])
def push_subscribe():
    import push
    sub = request.get_json(silent=True) or {}
    ok = push.save_subscription(sub,
                                username=session.get('username'),
                                ua=request.headers.get('User-Agent'))
    return (jsonify({'ok': True}), 200) if ok else (jsonify({'ok': False, 'error': 'geçersiz abonelik'}), 400)


@app.route('/api/push/native-register', methods=['POST'])
def push_native_register():
    """iOS/Android uygulamasının cihaz token'ı (APNs/FCM)."""
    import apns
    d = request.get_json(silent=True) or {}
    ok = apns.save_token(d.get('token'), d.get('platform'), username=session.get('username'))
    return (jsonify({'ok': True}), 200) if ok else (jsonify({'ok': False}), 400)


@app.route('/api/push/unsubscribe', methods=['POST'])
def push_unsubscribe():
    import push
    ep = (request.get_json(silent=True) or {}).get('endpoint')
    if ep:
        push.delete_subscription(ep)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/push/send', methods=['POST'])
def admin_push_send(secret):
    """Kendi yazdığın bildirimi tüm abonelere gönder."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    import push
    d = request.get_json(silent=True) or request.form
    title = (d.get('title') or '').strip()
    body = (d.get('body') or '').strip()
    if not title or not body:
        return jsonify({'ok': False, 'error': 'title ve body zorunlu'}), 400
    res = push.send_push(title, body, url=d.get('url') or '/', tag=d.get('tag') or 'custom')
    return jsonify(res)


@app.route('/admin/<secret>/push/count')
def admin_push_count(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    import push
    return jsonify({'subscribers': push.count()})


# ── Çarkıfelek — Hisse Analizi ─────────────────────────────
@app.route('/carkifelek')
def carkifelek():
    """Üyelerin yayında analiz için hisse önerdiği çarkıfelek sayfası."""
    is_admin = bool(session.get('wheel_admin'))
    if not session.get('logged_in') and not is_admin:
        return redirect(url_for('login'))
    return render_template('carkifelek.html',
                           username=session.get('username', ''),
                           user_name=session.get('user_name', 'Yönetici' if is_admin else ''),
                           is_wheel_admin=is_admin)


@app.route('/carkifelek/admin', methods=['GET', 'POST'])
def carkifelek_admin_login():
    """Çarkıfelek yöneticisi girişi — site hesabından bağımsız, kendi ID/şifresiyle."""
    if session.get('wheel_admin'):
        return redirect(url_for('carkifelek'))
    error = None
    if request.method == 'POST':
        uid = (request.form.get('id') or '').strip()
        pw = request.form.get('password') or ''
        if WHEEL_ADMIN_PASS and uid == WHEEL_ADMIN_ID and hmac.compare_digest(pw, WHEEL_ADMIN_PASS):
            session['wheel_admin'] = True
            session.permanent = True
            return redirect(url_for('carkifelek'))
        error = 'Hatalı ID veya şifre.'
    return render_template('carkifelek_admin_login.html', error=error)


@app.route('/carkifelek/admin/logout')
def carkifelek_admin_logout():
    session.pop('wheel_admin', None)
    return redirect(url_for('carkifelek_admin_login'))


@app.route('/api/wheel/suggestions')
def wheel_suggestions():
    import wheel
    me = session.get('username', '')
    sugg = []
    for s in wheel.list_suggestions():
        sugg.append({
            'ticker': s['ticker'],
            'name': s.get('name') or '',
            'mine': (s.get('username') == me),
        })
    mine_n = wheel.user_count(me)
    return jsonify({
        'suggestions': sugg,
        'tickers': wheel.unique_tickers(),
        'weights': wheel.ticker_weights(),
        'mine': mine_n,
        'max': wheel.MAX_PER_USER,
        'remaining': max(0, wheel.MAX_PER_USER - mine_n),
    })


@app.route('/api/wheel/suggest', methods=['POST'])
def wheel_suggest():
    import wheel
    me = session.get('username', '')
    d = request.get_json(silent=True) or {}
    res = wheel.add_suggestion(me, session.get('user_name', ''), d.get('ticker', ''))
    return (jsonify(res), 200) if res.get('ok') else (jsonify(res), 400)


@app.route('/api/wheel/unsuggest', methods=['POST'])
def wheel_unsuggest():
    import wheel
    me = session.get('username', '')
    d = request.get_json(silent=True) or {}
    return jsonify(wheel.remove_suggestion(me, d.get('ticker', '')))


@app.route('/api/wheel/admin-remove', methods=['POST'])
def wheel_admin_remove():
    """Çarkıfelek yöneticisi: çarkta çıkan hisseyi havuzdan tamamen çıkar."""
    if not session.get('wheel_admin'):
        return jsonify({'error': 'forbidden'}), 403
    import wheel
    d = request.get_json(silent=True) or {}
    return jsonify(wheel.remove_ticker_everywhere(d.get('ticker', '')))


@app.route('/admin/<secret>/wheel/count')
def admin_wheel_count(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    import wheel
    return jsonify(wheel.stats())


@app.route('/admin/<secret>/wheel/reset', methods=['POST'])
def admin_wheel_reset(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    import wheel
    return jsonify(wheel.reset_all())


# ── TEFAS React SPA static dosyalar ────────────────────────
_TEFAS_BUILD = os.path.join(os.path.dirname(__file__), 'tefas_build')

@app.route('/tefas/')
@app.route('/tefas')
def tefas_index():
    return send_from_directory(_TEFAS_BUILD, 'index.html')

@app.route('/tefas/<path:path>')
def tefas_static(path):
    # Gerçek static dosya mı? (assets/, favicon vb.)
    full = os.path.join(_TEFAS_BUILD, path)
    if os.path.isfile(full):
        return send_from_directory(_TEFAS_BUILD, path)
    # React Router client-side route → index.html döndür
    return send_from_directory(_TEFAS_BUILD, 'index.html')
# Admin yetkisi site hesabına bağlı: yalnızca bu kullanıcı adlarıyla giriş yapmış oturumlar.
# URL'deki /admin/<x>/ parçası artık gizli değil, sadece yol (ör. /admin/panel).
ADMIN_USERS = {u.strip().lower() for u in os.environ.get('ADMIN_USERS', '').split(',') if u.strip()}


def _admin_ok(secret=None) -> bool:
    return bool(session.get('logged_in')) and (session.get('username') or '').lower() in ADMIN_USERS
WHEEL_ADMIN_ID = os.environ.get('WHEEL_ADMIN_ID', '')
WHEEL_ADMIN_PASS = os.environ.get('WHEEL_ADMIN_PASS', '')

DB_PATH = os.path.join(os.path.dirname(__file__), 'data', 'cache.db')


def _client_ip() -> str:
    return (request.headers.get('CF-Connecting-IP') or request.headers.get('X-Forwarded-For', '').split(',')[0]
            or request.remote_addr or '?').strip()


def _throttled(key: str, limit: int, minutes: int) -> bool:
    """Son `minutes` dakikadaki başarısız deneme sayısı limite ulaştıysa True."""
    since = (datetime.now() - timedelta(minutes=minutes)).strftime('%Y-%m-%d %H:%M:%S')
    with sqlite3.connect(DB_PATH) as conn:
        n = conn.execute('SELECT COUNT(*) FROM auth_fail WHERE k=? AND ts>=?', (key, since)).fetchone()[0]
    return n >= limit


def _record_fail(*keys: str):
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    old = (datetime.now() - timedelta(days=1)).strftime('%Y-%m-%d %H:%M:%S')
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany('INSERT INTO auth_fail (k, ts) VALUES (?, ?)', [(k, now) for k in keys])
        conn.execute('DELETE FROM auth_fail WHERE ts<?', (old,))


def _clear_fails(*keys: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.executemany('DELETE FROM auth_fail WHERE k=?', [(k,) for k in keys])


def generate_code():
    chars = string.ascii_uppercase + string.digits
    return '3N-' + ''.join(secrets.choice(chars) for _ in range(6))


def init_tables():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS invite_codes (
            code       TEXT PRIMARY KEY,
            name       TEXT,
            active     INTEGER DEFAULT 1,
            created_at TEXT,
            used_by    TEXT
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            username      TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            name          TEXT,
            invite_code   TEXT,
            active        INTEGER DEFAULT 1,
            created_at    TEXT,
            last_login    TEXT
        )''')
        # Ek kolonlar yoksa ekle
        for col in ('last_seen TEXT', 'discord_id TEXT', 'email TEXT'):
            try:
                conn.execute(f'ALTER TABLE users ADD COLUMN {col}')
            except Exception:
                pass
        # Başarısız giriş / sıfırlama denemeleri (kaba kuvvet sınırı)
        conn.execute('CREATE TABLE IF NOT EXISTS auth_fail (k TEXT NOT NULL, ts TEXT NOT NULL)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_auth_fail ON auth_fail (k, ts)')
        # Şifre sıfırlama tokenları
        conn.execute('''CREATE TABLE IF NOT EXISTS password_reset (
            token      TEXT PRIMARY KEY,
            email      TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            used       INTEGER DEFAULT 0
        )''')
        # Rapor e-posta aboneleri
        conn.execute('''CREATE TABLE IF NOT EXISTS report_subscribers (
            email      TEXT PRIMARY KEY,
            token      TEXT NOT NULL,
            confirmed  INTEGER DEFAULT 0,
            created_at TEXT NOT NULL
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS messages (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            from_user  TEXT NOT NULL,
            to_user    TEXT NOT NULL,
            content    TEXT NOT NULL,
            created_at TEXT NOT NULL,
            read_at    TEXT
        )''')
        # Sayfa ziyaret/süre takibi (ziyaretçi istatistikleri)
        conn.execute('''CREATE TABLE IF NOT EXISTS page_views (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            page       TEXT NOT NULL,
            seconds    INTEGER DEFAULT 0,
            session_id TEXT,
            username   TEXT,
            created_at TEXT NOT NULL
        )''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_pv_created ON page_views(created_at)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_pv_page    ON page_views(page)')
        # Email bülten gönderim kaydı (açılma oranı paydası)
        conn.execute('''CREATE TABLE IF NOT EXISTS email_sends (
            report_id   TEXT PRIMARY KEY,
            report_type TEXT,
            title       TEXT,
            sent_count  INTEGER DEFAULT 0,
            created_at  TEXT NOT NULL
        )''')
        # Email açılma olayları (tracking pixel)
        conn.execute('''CREATE TABLE IF NOT EXISTS email_opens (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            report_id  TEXT NOT NULL,
            token      TEXT,
            ua         TEXT,
            opened_at  TEXT NOT NULL
        )''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_eo_report ON email_opens(report_id)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_eo_opened ON email_opens(opened_at)')
        conn.execute('''CREATE TABLE IF NOT EXISTS user_layouts (
            username    TEXT NOT NULL,
            page        TEXT NOT NULL,
            layout_json TEXT NOT NULL,
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (username, page)
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS tr_yield_cache (
            ym    TEXT PRIMARY KEY,
            tr2y  REAL,
            tr10y REAL
        )''')
        conn.execute('''CREATE TABLE IF NOT EXISTS ab_surplus (
            tarih   TEXT PRIMARY KEY,
            a02     REAL,
            a10     REAL,
            usd_try REAL,
            deger   REAL
        )''')
init_tables()
import global_portfolio as _gp
from mobile_api import mobile_bp, init_db as _mobile_init
app.register_blueprint(mobile_bp)
_mobile_init()
_gp.init(DB_PATH)


def query(sql):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql).fetchall()


def fmt(s):
    """'2026-04-10' → '10-04-2026'"""
    return f'{s[8:10]}-{s[5:7]}-{s[0:4]}'


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        k_ip, k_user = 'login-ip:' + _client_ip(), 'login-user:' + username.lower()
        if _throttled(k_ip, 10, 15) or _throttled(k_user, 8, 15):
            return render_template('login.html', error=True,
                                   error_msg='Çok fazla hatalı deneme. Lütfen 15 dakika sonra tekrar deneyin.'), 429
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            user = conn.execute(
                'SELECT * FROM users WHERE username = ? AND active = 1', (username,)
            ).fetchone()
        if not (user and check_password_hash(user['password_hash'], password)):
            _record_fail(k_ip, k_user)
            return render_template('login.html', error=True)
        _clear_fails(k_user)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute('UPDATE users SET last_login = ? WHERE id = ?',
                         (datetime.now().strftime('%Y-%m-%d %H:%M'), user['id']))
        session['logged_in'] = True
        session['username']  = user['username']
        session['user_name'] = user['name'] or user['username']
        return redirect(_safe_next(session.pop('next', None)) or url_for('index'))
    if session.get('logged_in'):
        return redirect(url_for('index'))
    if _safe_next(request.args.get('next')):
        session['next'] = request.args.get('next')
    return render_template('login.html', error=False)


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        email     = request.form.get('email', '').strip().lower()
        username  = request.form.get('username', '').strip()
        password  = request.form.get('password', '')
        password2 = request.form.get('password2', '')
        error = None
        if not email or '@' not in email:
            error = 'Geçerli bir email adresi girin.'
        elif not username or len(username) < 3:
            error = 'Kullanıcı adı en az 3 karakter olmalı.'
        elif len(password) < 6:
            error = 'Şifre en az 6 karakter olmalı.'
        elif password != password2:
            error = 'Şifreler uyuşmuyor.'
        else:
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                if conn.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone():
                    error = 'Bu kullanıcı adı alınmış, başka bir isim dene.'
                elif conn.execute('SELECT id FROM users WHERE email=?', (email,)).fetchone():
                    error = 'Bu email adresi zaten kayıtlı.'
                else:
                    now = datetime.now().strftime('%Y-%m-%d %H:%M')
                    conn.execute(
                        'INSERT INTO users (username,password_hash,name,email,created_at) VALUES (?,?,?,?,?)',
                        (username, generate_password_hash(password), username, email, now)
                    )
                    session['logged_in'] = True
                    session['username']  = username
                    session['user_name'] = username
                    return redirect(_safe_next(session.pop('next', None)) or url_for('dashboard'))
        return render_template('register.html', error=error)
    if _safe_next(request.args.get('next')):
        session['next'] = request.args.get('next')
    return render_template('register.html', error=None)


# ── Rapor E-posta Aboneliği ───────────────────────────────────────────────────

@app.route('/api/subscribe', methods=['POST'])
def api_subscribe():
    email = (request.json or {}).get('email', '').strip().lower()
    if not email or '@' not in email:
        return jsonify({'ok': False, 'error': 'Geçerli bir email adresi girin.'})
    token = secrets.token_urlsafe(24)
    now   = datetime.now().strftime('%Y-%m-%d %H:%M')
    with sqlite3.connect(DB_PATH) as conn:
        existing = conn.execute('SELECT confirmed FROM report_subscribers WHERE email=?', (email,)).fetchone()
        if existing and existing[0]:
            return jsonify({'ok': False, 'error': 'Bu email zaten abone.'})
        # Tek tıkla abonelik (çift onay kaldırıldı) → doğrudan confirmed=1
        conn.execute(
            'INSERT OR REPLACE INTO report_subscribers (email, token, confirmed, created_at) VALUES (?,?,1,?)',
            (email, token, now)
        )
    # Hoş geldin maili — abonelik zaten aktif; mail engelleyici değil, sadece bilgilendirme
    unsub_url = f'https://www.3nfinans.com/unsubscribe/{token}'
    body = f'''
    <div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:24px">
      <h2 style="color:#f0b429">3N Finans — Aboneliğiniz Başladı ✅</h2>
      <p>Her sabah <strong>09:30</strong>'da günlük piyasa özetini <strong>{email}</strong> adresinize göndereceğiz.</p>
      <div style="margin:20px 0">
        <a href="https://www.3nfinans.com/dashboard#market-briefs" style="display:inline-block;padding:14px 28px;
           background:#f0b429;color:#050a14;font-weight:700;border-radius:8px;text-decoration:none;">
          Panele Git →
        </a>
      </div>
      <p style="color:#888;font-size:12px">Abonelikten çıkmak için <a href="{unsub_url}" style="color:#888">buraya tıklayın</a>.</p>
    </div>'''
    send_email(email, '3N Finans — Sabah Raporu Aboneliğiniz Başladı', body)
    return jsonify({'ok': True, 'msg': 'Abone oldunuz! Her sabah piyasa özeti gelecek.'})


@app.route('/confirm-subscription/<token>')
def confirm_subscription(token):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute('SELECT email FROM report_subscribers WHERE token=?', (token,)).fetchone()
        if not row:
            return '<h2>Geçersiz veya süresi dolmuş bağlantı.</h2>', 400
        conn.execute('UPDATE report_subscribers SET confirmed=1 WHERE token=?', (token,))
        email = row[0]
    body = f'''
    <div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:24px">
      <h2 style="color:#f0b429">3N Finans</h2>
      <h3>✅ Aboneliğiniz onaylandı!</h3>
      <p>Her sabah günlük piyasa raporunu <strong>{email}</strong> adresinize göndereceğiz.</p>
      <div style="margin:20px 0">
        <a href="https://www.3nfinans.com/dashboard" style="color:#f0b429">Panele Git →</a>
      </div>
    </div>'''
    send_email(email, '3N Finans — Aboneliğiniz Onaylandı', body)
    return render_template('subscription_confirmed.html')


@app.route('/unsubscribe/<token>')
def unsubscribe(token):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('DELETE FROM report_subscribers WHERE token=?', (token,))
    return '<div style="font-family:sans-serif;max-width:400px;margin:60px auto;text-align:center"><h2>Aboneliğiniz iptal edildi.</h2><p><a href="/">Ana Sayfaya Dön</a></p></div>'


@app.route('/api/subscribers/count')
def api_subscribers_count():
    with sqlite3.connect(DB_PATH) as conn:
        n = conn.execute('SELECT COUNT(*) FROM report_subscribers WHERE confirmed=1').fetchone()[0]
    return jsonify({'count': n})


# ── Ziyaretçi Takibi (sayfa görüntüleme + süre) ──────────────────────────────
def _load_track_pages() -> set:
    import re as _re
    try:
        with open(os.path.join(os.path.dirname(__file__), 'templates', 'index.html'), encoding='utf-8') as f:
            pages = set(_re.findall(r'data-page="([\w-]+)"', f.read()))
    except OSError:
        pages = set()
    return pages | {'landing'}


_TRACK_PAGES = _load_track_pages()


@app.route('/api/track', methods=['POST'])
def api_track():
    """Sayfa görüntüleme + kalınan süre kaydı. sendBeacon ile gelir, auth gerektirmez."""
    data = request.get_json(silent=True) or {}
    page = str(data.get('page', '')).strip()[:60]
    if page not in _TRACK_PAGES:           # yalnızca sitedeki gerçek sayfa adları (dışarıdan uydurma kayıt olmasın)
        return jsonify({'ok': False}), 204
    try:
        seconds = int(float(data.get('seconds', 0)))
    except (TypeError, ValueError):
        seconds = 0
    seconds = max(0, min(seconds, 3600))   # 1 saat üst sınır (anormal değerleri kırp)
    sid = str(data.get('sid', ''))[:40]
    user = session.get('username')
    now  = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                'INSERT INTO page_views (page, seconds, session_id, username, created_at) VALUES (?,?,?,?,?)',
                (page, seconds, sid, user, now)
            )
    except Exception:
        pass
    return jsonify({'ok': True})


# 1x1 şeffaf GIF (email açılma pixel'i)
_PIXEL_GIF = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04'
              b'\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;')


@app.route('/e/o/<report_id>/<token>')
@app.route('/e/o/<report_id>/<token>.gif')
def email_open_pixel(report_id, token):
    """Email açılma takibi — bülten içindeki 1x1 pixel buraya istek atar."""
    from flask import Response
    try:
        ua  = request.headers.get('User-Agent', '')[:200]
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                'INSERT INTO email_opens (report_id, token, ua, opened_at) VALUES (?,?,?,?)',
                (report_id[:60], token[:60], ua, now)
            )
    except Exception:
        pass
    resp = Response(_PIXEL_GIF, mimetype='image/gif')
    resp.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, private'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp


@app.route('/admin/<secret>/analytics/email')
def admin_analytics_email(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        sends = conn.execute(
            'SELECT report_id, report_type, title, sent_count, created_at '
            'FROM email_sends ORDER BY created_at DESC LIMIT 60'
        ).fetchall()
        # Rapor başına benzersiz açan (token) + toplam açılma
        opens = conn.execute(
            'SELECT report_id, COUNT(DISTINCT token) AS uniq, COUNT(*) AS total '
            'FROM email_opens GROUP BY report_id'
        ).fetchall()
        omap = {r['report_id']: {'uniq': r['uniq'], 'total': r['total']} for r in opens}
    reports = []
    for s in sends:
        o = omap.get(s['report_id'], {'uniq': 0, 'total': 0})
        sent = s['sent_count'] or 0
        rate = round(o['uniq'] / sent * 100, 1) if sent else 0.0
        reports.append({
            'report_id': s['report_id'],
            'type':      s['report_type'],
            'title':     s['title'] or s['report_id'],
            'date':      (s['created_at'] or '')[:10],
            'sent':      sent,
            'unique_opens': o['uniq'],
            'total_opens':  o['total'],
            'open_rate': rate,
        })
    return jsonify({'reports': reports})


@app.route('/admin/<secret>/analytics/subscribers')
def admin_analytics_subscribers(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        confirmed = conn.execute('SELECT COUNT(*) FROM report_subscribers WHERE confirmed=1').fetchone()[0]
        pending   = conn.execute('SELECT COUNT(*) FROM report_subscribers WHERE confirmed=0').fetchone()[0]
        # Günlük yeni abone (onaylı) — created_at "YYYY-MM-DD HH:MM"
        rows = conn.execute(
            "SELECT substr(created_at,1,10) AS d, COUNT(*) AS c "
            "FROM report_subscribers WHERE confirmed=1 GROUP BY d ORDER BY d"
        ).fetchall()
    daily = [{'date': r['d'], 'count': r['c']} for r in rows if r['d']]
    # Kümülatif seri
    cum, total = [], 0
    for it in daily:
        total += it['count']
        cum.append({'date': it['date'], 'total': total})
    return jsonify({'confirmed': confirmed, 'pending': pending, 'daily': daily, 'cumulative': cum})


@app.route('/admin/<secret>/subscribers/confirm-pending', methods=['POST'])
def admin_confirm_pending_subscribers(secret):
    """Bekleyen (onaysız) tüm aboneleri toplu onayla."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    with sqlite3.connect(DB_PATH) as conn:
        cur = conn.execute('UPDATE report_subscribers SET confirmed=1 WHERE confirmed=0')
        n = cur.rowcount
    return jsonify({'ok': True, 'confirmed': n})


@app.route('/admin/<secret>/analytics/pageviews')
def admin_analytics_pageviews(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    days = max(1, min(int(request.args.get('days', 30)), 365))
    since = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d 00:00:00')
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        per_page = conn.execute(
            "SELECT page, COUNT(*) AS views, "
            "       COALESCE(SUM(seconds),0) AS total_sec, "
            "       COALESCE(AVG(seconds),0) AS avg_sec "
            "FROM page_views WHERE created_at >= ? "
            "GROUP BY page ORDER BY views DESC", (since,)
        ).fetchall()
        daily = conn.execute(
            "SELECT substr(created_at,1,10) AS d, COUNT(*) AS views, "
            "       COUNT(DISTINCT session_id) AS sessions "
            "FROM page_views WHERE created_at >= ? GROUP BY d ORDER BY d", (since,)
        ).fetchall()
        totals = conn.execute(
            "SELECT COUNT(*) AS views, COUNT(DISTINCT session_id) AS sessions, "
            "       COALESCE(SUM(seconds),0) AS total_sec "
            "FROM page_views WHERE created_at >= ?", (since,)
        ).fetchone()
    return jsonify({
        'days': days,
        'totals': {'views': totals['views'], 'sessions': totals['sessions'], 'total_sec': totals['total_sec']},
        'pages': [{'page': r['page'], 'views': r['views'],
                   'total_sec': int(r['total_sec']), 'avg_sec': round(r['avg_sec'], 1)} for r in per_page],
        'daily': [{'date': r['d'], 'views': r['views'], 'sessions': r['sessions']} for r in daily if r['d']],
    })


@app.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    msg = None
    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        with sqlite3.connect(DB_PATH) as conn:
            user = conn.execute('SELECT * FROM users WHERE email=?', (email,)).fetchone()
        if user:
            code = f'{secrets.randbelow(1_000_000):06d}'
            expires = (datetime.now() + timedelta(minutes=30)).strftime('%Y-%m-%d %H:%M')
            with sqlite3.connect(DB_PATH) as conn:
                conn.execute('DELETE FROM password_reset WHERE email=?', (email,))
                conn.execute('INSERT INTO password_reset (token,email,expires_at) VALUES (?,?,?)',
                             (code, email, expires))
            body = f'''
            <div style="font-family:sans-serif;max-width:400px;margin:0 auto;padding:24px">
              <h2 style="color:#f0b429">3N Finans — Şifre Sıfırlama</h2>
              <p>Şifre sıfırlama kodunuz:</p>
              <div style="font-size:36px;font-weight:bold;letter-spacing:8px;text-align:center;
                          padding:20px;background:#f5f5f5;border-radius:8px;margin:16px 0">{code}</div>
              <p style="color:#666;font-size:13px">Bu kod 30 dakika geçerlidir.</p>
            </div>'''
            ok = send_email(email, '3N Finans — Şifre Sıfırlama Kodu', body)
        # Güvenlik: kullanıcı var olsa da olmasa da aynı mesajı göster
        msg = 'Email adresiniz kayıtlıysa sıfırlama kodu gönderildi. Gelen kutunuzu kontrol edin.'
    return render_template('forgot_password.html', msg=msg)


@app.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    error = None
    if request.method == 'POST':
        email     = request.form.get('email', '').strip().lower()
        code      = request.form.get('code', '').strip()
        password  = request.form.get('password', '')
        password2 = request.form.get('password2', '')
        k_reset = 'reset:' + email
        if _throttled(k_reset, 5, 30) or _throttled('reset-ip:' + _client_ip(), 20, 30):
            error = 'Çok fazla hatalı deneme. Yeni bir kod isteyip 30 dakika sonra tekrar deneyin.'
        elif len(password) < 6:
            error = 'Şifre en az 6 karakter olmalı.'
        elif password != password2:
            error = 'Şifreler uyuşmuyor.'
        else:
            now = datetime.now().strftime('%Y-%m-%d %H:%M')
            with sqlite3.connect(DB_PATH) as conn:
                row = conn.execute(
                    'SELECT * FROM password_reset WHERE token=? AND email=? AND used=0 AND expires_at>=?',
                    (code, email, now)
                ).fetchone()
                if not row:
                    error = 'Kod geçersiz veya süresi dolmuş.'
                    _record_fail(k_reset, 'reset-ip:' + _client_ip())
                else:
                    _clear_fails(k_reset)
                    conn.execute('UPDATE users SET password_hash=? WHERE email=?',
                                 (generate_password_hash(password), email))
                    conn.execute('UPDATE password_reset SET used=1 WHERE token=?', (code,))
                    return redirect(url_for('login') + '?reset=1')
    return render_template('reset_password.html', error=error)


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


# ── Discord OAuth2 ────────────────────────────────────────────────────────────

@app.route('/auth/discord')
def discord_login():
    import urllib.parse
    params = {
        'client_id':     DISCORD_CLIENT_ID,
        'redirect_uri':  DISCORD_REDIRECT_URI,
        'response_type': 'code',
        'scope':         'identify guilds.members.read',
    }
    return redirect('https://discord.com/api/oauth2/authorize?' + urllib.parse.urlencode(params))


@app.route('/auth/discord/callback')
def discord_callback():
    code = request.args.get('code')
    if not code:
        return render_template('login.html', error=False,
                               discord_error='Discord girişi iptal edildi.')

    # 1. Kodu access token ile değiştir
    token_res = _http.post('https://discord.com/api/oauth2/token', data={
        'client_id':     DISCORD_CLIENT_ID,
        'client_secret': DISCORD_CLIENT_SECRET,
        'grant_type':    'authorization_code',
        'code':          code,
        'redirect_uri':  DISCORD_REDIRECT_URI,
    }, headers={'Content-Type': 'application/x-www-form-urlencoded'})

    if token_res.status_code != 200:
        return render_template('login.html', error=False,
                               discord_error='Discord bağlantısı başarısız, tekrar dene.')

    access_token = token_res.json().get('access_token')

    # 2. Discord kullanıcı bilgilerini al
    user_res = _http.get('https://discord.com/api/users/@me',
                         headers={'Authorization': f'Bearer {access_token}'})
    if user_res.status_code != 200:
        return render_template('login.html', error=False,
                               discord_error='Kullanıcı bilgisi alınamadı.')
    discord_user = user_res.json()
    discord_id   = discord_user['id']

    # 3. Sunucu üyeliği ve rol kontrolü
    member_res = _http.get(
        f'https://discord.com/api/users/@me/guilds/{DISCORD_GUILD_ID}/member',
        headers={'Authorization': f'Bearer {access_token}'}
    )
    if member_res.status_code != 200:
        return render_template('login.html', error=False,
                               discord_error='Bu Discord sunucusunun üyesi değilsin.')

    member = member_res.json()
    if DISCORD_ROLE_ID not in member.get('roles', []):
        return render_template('login.html', error=False,
                               discord_error='Gerekli role sahip değilsin, erişim reddedildi.')

    # 4. Kullanıcıyı bul ya da ilk kurulum akışına yönlendir
    import re as _re
    display_name = (member.get('nick')
                    or discord_user.get('global_name')
                    or discord_user.get('username', ''))

    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        user = conn.execute('SELECT * FROM users WHERE discord_id=?', (discord_id,)).fetchone()

    if not user:
        # İlk giriş — şifre belirleme sayfasına yönlendir
        raw = _re.sub(r'[^a-z0-9_]', '',
                      display_name.lower().replace(' ', '_'))
        suggested = raw[:28] if raw else 'user'
        # Çakışma kontrolü
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            base, suffix = suggested, 2
            while conn.execute('SELECT id FROM users WHERE username=?', (suggested,)).fetchone():
                suggested = f'{base}_{suffix}'; suffix += 1
        session['discord_pending'] = {
            'discord_id':   discord_id,
            'display_name': display_name,
            'username':     suggested,
        }
        return redirect(url_for('discord_setup'))

    now = datetime.now().strftime('%Y-%m-%d %H:%M')
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('UPDATE users SET last_login=? WHERE id=?', (now, user['id']))

    session['logged_in'] = True
    session['username']  = user['username']
    session['user_name'] = user['name'] or user['username']
    return redirect(url_for('index'))


@app.route('/auth/discord/setup', methods=['GET', 'POST'])
def discord_setup():
    pending = session.get('discord_pending')
    if not pending:
        return redirect(url_for('login'))
    error = None
    if request.method == 'POST':
        username  = request.form.get('username', '').strip()
        password  = request.form.get('password', '')
        password2 = request.form.get('password2', '')
        import re as _re
        if not username or not _re.match(r'^[a-z0-9_]{3,30}$', username):
            error = 'Kullanıcı adı 3-30 karakter, sadece harf/rakam/alt çizgi olmalı.'
        elif len(password) < 6:
            error = 'Şifre en az 6 karakter olmalı.'
        elif password != password2:
            error = 'Şifreler uyuşmuyor.'
        else:
            with sqlite3.connect(DB_PATH) as conn:
                conn.row_factory = sqlite3.Row
                if conn.execute('SELECT id FROM users WHERE username=?', (username,)).fetchone():
                    error = 'Bu kullanıcı adı alınmış, başka bir isim dene.'
                else:
                    now = datetime.now().strftime('%Y-%m-%d %H:%M')
                    conn.execute(
                        'INSERT INTO users (username, password_hash, name, active, created_at, discord_id) '
                        'VALUES (?,?,?,1,?,?)',
                        (username, generate_password_hash(password),
                         pending['display_name'], now, pending['discord_id'])
                    )
                    session.pop('discord_pending', None)
                    session['logged_in'] = True
                    session['username']  = username
                    session['user_name'] = pending['display_name'] or username
                    return redirect(url_for('index'))
    return render_template('discord_setup.html',
                           suggested=pending['username'],
                           display_name=pending['display_name'],
                           error=error)


# ── Admin paneli ──────────────────────────────────────────

TEFAS_DB_PATH = os.path.join(os.path.dirname(__file__), 'data', 'tefas.db')

def _data_status():
    """Her veri kaynağı için son tarih + kayıt sayısını döndür."""
    items = []

    # ── Makro tablolar (cache.db) ──────────────────────────
    macro_tables = [
        ('dth',           'DTH',                 'EVDS — manuel güncelleme',   'tarih'),
        ('menkul',        'Menkul Kıymetler',    'EVDS — manuel güncelleme',   'tarih'),
        ('credit',        'Krediler',            'EVDS — manuel güncelleme',   'tarih'),
        ('credit_detail', 'Kredi Detayı',        'EVDS — manuel güncelleme',   'tarih'),
        ('butce',         'Bütçe Dengesi',       'EVDS — manuel güncelleme',   'tarih'),
        ('dis_ticaret',   'Dış Ticaret',         'EVDS — manuel güncelleme',   'tarih'),
        ('turizm',        'Turizm',              'EVDS — manuel güncelleme',   'tarih'),
        ('odeme_dengesi', 'Ödemeler Dengesi',    'EVDS — manuel güncelleme',   'tarih'),
        ('konut',         'Konut',               'TCMB EVDS / TÜİK',   'tarih'),
        ('enflasyon',     'Enflasyon (TÜFE)',    'EVDS — manuel güncelleme',   'tarih'),
        ('ab_surplus',    'TCMB Rezervleri',     'EVDS — manuel güncelleme',   'tarih'),
        ('makro',         'Makro Tahmin',        'Manuel güncelleme',          'tarih'),
    ]
    try:
        with sqlite3.connect(DB_PATH) as conn:
            for tbl, label, source, date_col in macro_tables:
                try:
                    row = conn.execute(
                        f'SELECT MAX({date_col}) as last_date, COUNT(*) as cnt FROM {tbl}'
                    ).fetchone()
                    items.append({
                        'label':   label,
                        'source':  source,
                        'db':      'cache.db',
                        'last':    row[0] or '—',
                        'count':   row[1] or 0,
                    })
                except Exception:
                    items.append({'label': label, 'source': source, 'db': 'cache.db', 'last': '—', 'count': 0})
    except Exception:
        pass

    # ── TEFAS tabloları (tefas.db) ────────────────────────
    tefas_tables = [
        ('fund_daily',      'trade_date', 'TEFAS Fon Verisi',    'Otomatik — her gün 17:00 UTC (daily_collect.py)'),
        ('fund_flow',       'trade_date', 'TEFAS Net Akış',      'Otomatik — her gün 17:00 UTC (daily_collect.py)'),
    ]
    try:
        with sqlite3.connect(TEFAS_DB_PATH) as conn:
            for tbl, date_col, label, source in tefas_tables:
                try:
                    row = conn.execute(
                        f'SELECT MAX({date_col}) as last_date, COUNT(*) as cnt FROM {tbl}'
                    ).fetchone()
                    items.append({
                        'label':  label,
                        'source': source,
                        'db':     'tefas.db',
                        'last':   row[0] or '—',
                        'count':  row[1] or 0,
                    })
                except Exception:
                    items.append({'label': label, 'source': source, 'db': 'tefas.db', 'last': '—', 'count': 0})

            # Kripto: BTC ve ETH ayrı
            for asset in ('BTC', 'ETH'):
                try:
                    row = conn.execute(
                        "SELECT MAX(trade_date), COUNT(*) FROM crypto_etf_flow WHERE asset = ?", (asset,)
                    ).fetchone()
                    items.append({
                        'label':  f'{asset} ETF Akışları',
                        'source': 'Otomatik — her gün 18:00 UTC (daily_crypto_collect.py)',
                        'db':     'tefas.db',
                        'last':   row[0] or '—',
                        'count':  row[1] or 0,
                    })
                except Exception:
                    items.append({'label': f'{asset} ETF Akışları', 'source': '', 'db': 'tefas.db', 'last': '—', 'count': 0})
    except Exception:
        pass

    return items


@app.route('/admin')
def admin_home():
    return redirect('/admin/panel')


@app.route('/admin/<secret>')
def admin(secret):
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        codes = conn.execute(
            'SELECT code, name, active, created_at, used_by FROM invite_codes ORDER BY created_at DESC'
        ).fetchall()
        users = conn.execute(
            'SELECT id, username, name, email, active, created_at, last_login FROM users ORDER BY created_at DESC'
        ).fetchall()
    data_status = _data_status()
    # Market brief raporları
    try:
        from tefas_backend.market_agent.reports import get_reports
        market_reports = get_reports(limit=50)
    except Exception:
        market_reports = []
    return render_template('admin.html', codes=codes, users=users, secret=secret,
                           data_status=data_status, market_reports=market_reports)


@app.route('/admin/<secret>/portfoy')
def admin_portfolio_page(secret):
    """Portföy Manuel Düzenleme — ana admin panelinden ayrılmış özel sayfa."""
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    return render_template('admin_portfolio.html', secret=secret)


@app.route('/admin/<secret>/bofa')
def admin_bofa_page(secret):
    if not _admin_ok(secret):
        return 'Yetkisiz', 403
    return render_template('admin_bofa.html', secret=secret)


_USDTRY_CACHE = {'data': {}, 'ts': 0.0}


def _usdtry_daily() -> dict:
    """TradingView FX_IDC:USDTRY günlük kapanışları {YYYY-MM-DD: kur}. 1 saat cache."""
    import time
    if _USDTRY_CACHE['data'] and time.time() - _USDTRY_CACHE['ts'] < 3600:
        return _USDTRY_CACHE['data']
    try:
        from tv_ws import _fetch_tv_ws
        from tefas_api import _fetch_with_timeout
        data = _fetch_with_timeout(lambda: _fetch_tv_ws('USDTRY', 'FX_IDC', n_bars=1500)) or {}
    except Exception:
        data = {}
    if data:
        _USDTRY_CACHE.update(data=data, ts=time.time())
    return data or _USDTRY_CACHE['data']


def _add_usd(cum: dict) -> None:
    """Seriye günlük/kümülatif USD ekler: her günün net TL'si o günün USDTRY kapanışına bölünür
    (o gün kur yoksa en yakın önceki gün). Kur alınamazsa seri olduğu gibi kalır."""
    import bisect
    fx = _usdtry_daily()
    if not fx or not cum.get('series'):
        return
    days = sorted(fx)
    run = 0.0
    for p in cum['series']:
        i = bisect.bisect_right(days, p['date']) - 1
        rate = fx[days[i]] if i >= 0 else fx[days[0]]
        p['usdtry'] = rate
        p['net_usd'] = p['net'] / rate
        run += p['net_usd']
        p['cum_usd'] = run
    cum['total_usd'] = run


def _bofa_data_payload():
    """Kümülatif net seri + en çok aldığı/sattığı tablosu (bofa_db.py, SQLite)."""
    import bofa_db
    m = bofa_db.meta()
    if not m['days']:
        return {'meta': m, 'cum': {'series': [], 'total': 0}, 'top': {'bought': [], 'sold': []}}
    start = request.args.get('start') or m['first']
    end = request.args.get('end') or m['last']
    funds = request.args.get('funds', '1') != '0'
    code = request.args.get('code') or None
    try:
        limit = max(1, min(100, int(request.args.get('limit', 20))))
    except ValueError:
        limit = 20
    cum = bofa_db.cumulative(start, end, funds, code)
    if request.args.get('usd') == '1':
        _add_usd(cum)
    return {
        'meta': m, 'start': start, 'end': end,
        'cum': cum,
        'top': bofa_db.top(start, end, funds, limit, 'lot' if request.args.get('by') == 'lot' else 'tl'),
    }


@app.route('/admin/<secret>/bofa/data')
def admin_bofa_data(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'Yetkisiz'}), 403
    return jsonify(_bofa_data_payload())


# ── Kredili İşlem Verisi (TSPB hisse senedi teminatlı kredi) — herkese açık; veri günlük daily_collect'te güncellenir ──
@app.route('/kredili')
def kredili_page():
    import tspb_kredili
    return render_template('kredili.html', data=tspb_kredili.load() or {'rows': []})


# ── Üye sayfası: BOFA Takip (giriş gerekli — _require_login public olmayan yolları korur) ──
@app.route('/bofa')
def bofa_page():
    return render_template('bofa_site.html', api_base='/api/bofa')


@app.route('/api/bofa/data')
def api_bofa_data():
    return jsonify(_bofa_data_payload())


@app.route('/api/bofa/analiz/trend')
def api_bofa_trend():
    import bofa_analysis
    return jsonify(bofa_analysis.trend(request.args.get('funds', '0') == '1'))


# ── Fon İçerikleri (KAP portföy dağılım raporları; giriş gerekli) ──
CONTACT_EMAIL = os.environ.get('CONTACT_EMAIL', 'destek@3nfinans.com')


@app.route('/gizlilik')
def gizlilik_page():
    return render_template('gizlilik.html', page='gizlilik', contact=CONTACT_EMAIL)


@app.route('/destek')
def destek_page():
    return render_template('gizlilik.html', page='destek', contact=CONTACT_EMAIL)


@app.route('/global-portfoy')
def global_portfoy_page():
    return render_template('global_portfoy.html')


# Funding hesapları: kişisel veri, repo PUBLIC olduğu için gitignore'lu JSON'da (PA'da yaşar)
FUNDING_PATH = os.path.join(os.path.dirname(__file__), 'data', 'funding.json')


def _funding_load() -> dict:
    try:
        with open(FUNDING_PATH, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {'accounts': []}


@app.route('/funding')
def funding_page():
    # Yalnızca admin; diğerlerine sayfa yokmuş gibi 404
    if not _admin_ok():
        abort(404)
    return render_template('funding.html', data=_funding_load())


@app.route('/api/funding', methods=['POST'])
def api_funding_save():
    """Tüm funding verisini kaydeder (notlar + JSON düzenleme). Yalnızca admin."""
    if not _admin_ok():
        abort(404)
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('accounts'), list):
        return jsonify({'ok': False, 'error': 'Geçersiz veri: {"accounts": [...]} bekleniyor'}), 400
    tmp = FUNDING_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, FUNDING_PATH)
    return jsonify({'ok': True})


@app.route('/api/global-portfolio')
def api_global_portfolio():
    return jsonify(_gp.payload(DB_PATH))


@app.route('/admin/<secret>/global-portfoy', methods=['GET', 'POST'])
def admin_global_portfolio(secret):
    """Global Hisse Portföyü yönetimi: ekle / kapat / geri aç / sil."""
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    msg = err = None
    if request.method == 'POST':
        f = request.form
        try:
            act = f.get('action')
            num = lambda k: float(f[k].replace(',', '.')) if (f.get(k) or '').strip() else None
            if act == 'add':
                price = num('entry_price')
                if not price or price <= 0:
                    raise ValueError('Giriş fiyatı girin.')
                sym = _gp.add(DB_PATH, f.get('ticker', ''), price,
                              f.get('entry_date') or datetime.now().strftime('%Y-%m-%d'), f.get('note', '').strip())
                msg = f'{sym} eklendi.'
            elif act == 'close':
                _gp.close(DB_PATH, int(f['id']), num('exit_price'), f.get('exit_date') or None)
                msg = 'Pozisyon kapatıldı.'
            elif act == 'reopen':
                _gp.reopen(DB_PATH, int(f['id'])); msg = 'Pozisyon yeniden açıldı.'
            elif act == 'delete':
                _gp.delete(DB_PATH, int(f['id'])); msg = 'Pozisyon silindi.'
        except (ValueError, KeyError) as e:
            err = str(e)
    return render_template('admin_global_portfolio.html', secret=secret, data=_gp.payload(DB_PATH),
                           msg=msg, err=err, today=datetime.now().strftime('%Y-%m-%d'))


@app.route('/fon-icerik')
def fon_icerik_page():
    return render_template('fon_icerik.html')


@app.route('/api/fonicerik/months')
def api_fi_months():
    import fon_icerik
    return jsonify({**fon_icerik.months(), 'coverage': fon_icerik.coverage()})


@app.route('/api/fonicerik/top')
def api_fi_top():
    import fon_icerik
    try:
        limit = max(5, min(100, int(request.args.get('limit', 25))))
    except ValueError:
        limit = 25
    return jsonify(fon_icerik.top_moves(request.args.get('period') or None, limit,
                                        request.args.get('cls') or None, request.args.get('q') or None,
                                        request.args.get('scope', 'monthly')))


@app.route('/api/fonicerik/stocks')
def api_fi_stocks():
    import fon_icerik
    return jsonify(fon_icerik.stock_list(request.args.get('period') or None))


@app.route('/api/fonicerik/stock')
def api_fi_stock():
    import fon_icerik
    return jsonify(fon_icerik.stock_detail(request.args.get('code', ''), request.args.get('period') or None,
                                           request.args.get('scope', 'monthly')))


@app.route('/api/fonicerik/funds')
def api_fi_funds():
    import fon_icerik
    return jsonify(fon_icerik.fund_search(request.args.get('q', ''), 60, request.args.get('cls') or None))


@app.route('/api/fonicerik/class-funds')
def api_fi_class_funds():
    import fon_icerik
    return jsonify(fon_icerik.class_funds(request.args.get('cls', ''), request.args.get('period') or None,
                                          request.args.get('scope', 'monthly')))


@app.route('/api/fonicerik/big-moves')
def api_fi_big_moves():
    import fon_icerik
    try:
        min_pct = max(1.0, min(100.0, float(request.args.get('min_pct', 10))))
        min_tl = max(0.0, float(request.args.get('min_tl', 1e6)))
    except ValueError:
        min_pct, min_tl = 10.0, 1e6
    return jsonify(fon_icerik.big_moves(request.args.get('period') or None, min_pct, min_tl,
                                        request.args.get('cls') or None, request.args.get('q') or None,
                                        scope='asof' if request.args.get('scope') == 'asof' else 'monthly'))


@app.route('/api/fonicerik/fund')
def api_fi_fund():
    import fon_icerik
    return jsonify(fon_icerik.fund_detail(request.args.get('code', ''), request.args.get('period') or None))


@app.route('/admin/<secret>/bofa/import', methods=['POST'])
def admin_bofa_import(secret):
    """Fintables AKD JSON dosyasını (tek gün ya da {tarih: yanıt} paketi) DB'ye aktarır."""
    if not _admin_ok(secret):
        return jsonify({'error': 'Yetkisiz'}), 403
    import tempfile, os as _os
    import bofa_db
    files = request.files.getlist('file')
    if not files:
        return jsonify({'error': 'Dosya seçilmedi.'}), 400
    results = []
    for f in files:
        fd, tmp = tempfile.mkstemp(suffix='.json')
        _os.close(fd)
        try:
            f.save(tmp)
            res = bofa_db.import_file(tmp)
            results.append({'file': f.filename, 'days': len([r for r in res if not r.get('error') and not r.get('skipped')]),
                            'errors': [r for r in res if r.get('error')]})
        except Exception as e:
            results.append({'file': f.filename, 'days': 0, 'errors': [{'error': str(e)}]})
        finally:
            try:
                _os.remove(tmp)
            except OSError:
                pass
    return jsonify({'results': results, 'status': bofa_db.status()})


# ── BOFA otomatik senkron (Fintables sayfasındaki tarayıcı script'i kullanır) ──
# Yetki: 3nfinans'a admin hesabıyla giriş yapmış tarayıcının oturum çerezi.
@app.route('/api/bofa-sync/status')
def api_bofa_sync_status():
    if not _admin_ok():
        return jsonify({'error': 'admin girişi gerekli'}), 403
    import bofa_db
    resp = jsonify(bofa_db.status())
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/bofa-sync/import', methods=['POST'])
def api_bofa_sync_import():
    if not _admin_ok():
        return jsonify({'error': 'admin girişi gerekli'}), 403
    import bofa_db
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data:
        return jsonify({'error': 'boş ya da geçersiz veri'}), 400
    res = bofa_db.import_data(data)
    return jsonify({'imported': [r['date'] for r in res if not r.get('error') and not r.get('skipped')],
                    'errors': [r for r in res if r.get('error')],
                    'status': bofa_db.status()})


@app.route('/admin/<secret>/bofa/site')
def admin_bofa_site_preview(secret):
    """Üyelere açılacak BofA sayfasının önizlemesi (yayınlanmadan, admin anahtarıyla)."""
    if not _admin_ok(secret):
        return 'Yetkisiz', 403
    return render_template('bofa_site.html', api_base=f'/admin/{secret}/bofa')


@app.route('/admin/<secret>/bofa/analiz')
def admin_bofa_analiz_page(secret):
    if not _admin_ok(secret):
        return 'Yetkisiz', 403
    return render_template('admin_bofa_analiz.html', secret=secret)


@app.route('/admin/<secret>/bofa/analiz/data')
def admin_bofa_analiz_data(secret):
    """BofA net akışı ↔ BİST 100 getirisi korelasyon analizi (bofa_analysis.py)."""
    if not _admin_ok(secret):
        return jsonify({'error': 'Yetkisiz'}), 403
    import bofa_analysis
    return jsonify(bofa_analysis.compute(request.args.get('funds', '0') == '1'))


@app.route('/admin/<secret>/bofa/analiz/trend')
def admin_bofa_trend_data(secret):
    """BofA rejim (1 hafta / 2 hafta / 1 ay net alım-satım trendi) analizi."""
    if not _admin_ok(secret):
        return jsonify({'error': 'Yetkisiz'}), 403
    import bofa_analysis
    return jsonify(bofa_analysis.trend(request.args.get('funds', '0') == '1'))


@app.route('/admin/<secret>/market-brief/<report_id>/delete', methods=['POST'])
def admin_delete_market_brief(secret, report_id):
    if not _admin_ok(secret):
        return jsonify({'error': 'unauthorized'}), 403
    try:
        from tefas_backend.market_agent.reports import delete_by_id
        delete_by_id(report_id)
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/admin/<secret>/add', methods=['POST'])
def admin_add(secret):
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    name = request.form.get('name', '').strip()
    if name:
        code = generate_code()
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                'INSERT INTO invite_codes (code, name, active, created_at) VALUES (?, ?, 1, ?)',
                (code, name, datetime.now().strftime('%Y-%m-%d %H:%M'))
            )
    return redirect(url_for('admin', secret=secret))


@app.route('/admin/<secret>/toggle/<code>')
def admin_toggle(secret, code):
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('UPDATE invite_codes SET active = 1 - active WHERE code = ?', (code,))
    return redirect(url_for('admin', secret=secret))


@app.route('/admin/<secret>/delete/<code>')
def admin_delete(secret, code):
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('DELETE FROM invite_codes WHERE code = ?', (code,))
    return redirect(url_for('admin', secret=secret))


@app.route('/admin/<secret>/toggle-user/<int:uid>')
def admin_toggle_user(secret, uid):
    if not _admin_ok(secret):
        return redirect(url_for('login'))
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute('UPDATE users SET active = 1 - active WHERE id = ?', (uid,))
    return redirect(url_for('admin', secret=secret))


@app.before_request
def _www_redirect():
    """3nfinans.com → www.3nfinans.com yönlendir (301)"""
    if request.host == '3nfinans.com':
        return redirect('https://www.3nfinans.com' + request.full_path.rstrip('?'), 301)


@app.before_request
def _update_last_seen():
    # Eski session'larda username yoksa zorla çıkış yap
    if session.get('logged_in') and not session.get('username'):
        if request.path not in ('/login', '/logout', '/register'):
            session.clear()
            return redirect(url_for('login'))
    if session.get('logged_in') and session.get('username'):
        # Sadece API olmayan sayfa isteklerinde güncelle (performans)
        if not request.path.startswith('/static/'):
            try:
                now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                with sqlite3.connect(DB_PATH) as c:
                    c.execute('UPDATE users SET last_seen=? WHERE username=?',
                              (now, session['username']))
            except Exception:
                pass


# ── İzleyici portföyleri: üyeliksiz gönderim + yayında torbadan çekiliş ─────────
@app.route('/portfoy-paylas')
def portfoy_paylas():
    return render_template('portfoy_paylas.html')


@app.route('/api/izleyici/submit', methods=['POST'])
def izleyici_submit():
    import izleyici_portfoy as ip_
    if request.form.get('website'):                     # bot tuzağı (görünmez alan)
        return jsonify({'ok': True})
    img = request.files.get('image')
    res = ip_.submit(request.form.get('nick', ''), request.form.get('text', ''),
                     img.stream if img and img.filename else None, _client_ip())
    return jsonify(res), (200 if res.get('ok') else 400)


@app.route('/torba')
def torba():
    if not _admin_ok():
        return redirect(url_for('login'))
    return render_template('torba.html')


@app.route('/api/torba/state')
def torba_state():
    if not _admin_ok():
        return jsonify({'error': 'Yetkisiz'}), 403
    import izleyici_portfoy as ip_
    return jsonify(ip_.state())


@app.route('/api/torba/<action>', methods=['POST'])
def torba_action(action):
    if not _admin_ok():
        return jsonify({'error': 'Yetkisiz'}), 403
    import izleyici_portfoy as ip_
    if action == 'draw':
        return jsonify(ip_.draw())
    if action == 'reset':
        return jsonify({'ok': True, 'n': ip_.reset_bag()})
    if action == 'delete':
        return jsonify({'ok': ip_.delete(int((request.get_json(silent=True) or {}).get('id', 0)))})
    if action == 'clear':
        return jsonify({'ok': True, 'n': ip_.clear_all()})
    return jsonify({'error': 'bilinmeyen işlem'}), 400


@app.route('/torba/img/<int:item_id>')
def torba_img(item_id):
    if not _admin_ok():
        return ('', 403)
    import izleyici_portfoy as ip_
    from flask import send_file
    p = ip_.image_path(item_id)
    if not p:
        return ('', 404)
    resp = send_file(p)
    resp.headers['Cache-Control'] = 'private, no-store'
    return resp


# ── Giriş kapısı: site geneli açık; yalnızca _MEMBER_PREFIXES / _ACCOUNT_PREFIXES giriş ister (aşağıda) ──
# Admin yolları (/admin/..., /api/bofa-sync/...) ve yazma uçları (_require_auth) kendi kontrolünü yapar.


# iOS/Android uygulaması kendini User-Agent'a eklenen etiketle tanıtır (capacitor.config appendUserAgent).
# App Store 5.1.1(v): hesap gerektirmeyen içerik üyeliksiz açılmalı → uygulamada giriş istenmez.
_NATIVE_UA_TAG = '3NFinansApp'
# Uygulamada misafirken de kapalı kalan, hesaba bağlı yollar
_ACCOUNT_ONLY_PREFIXES = ('/carkifelek', '/api/wheel/', '/profile', '/torba', '/api/torba/')


def _is_native_app() -> bool:
    return _NATIVE_UA_TAG in (request.headers.get('User-Agent') or '')


# ── Üyelik (ücretsiz) isteyen bölümler — 2026-10-23 kararı: site geneli açık, yalnızca bunlar üyeye özel ──
# BOFA Takip · BIST Portföy · Fon İçerikleri · TEFAS fonlarına para girişi (TEFAS Flow: Liderboard/Akış/Fon Ara/İstatistikler)
_MEMBER_PREFIXES = (
    '/bofa', '/api/bofa/',
    '/fon-icerik', '/api/fonicerik/',
    '/api/portfolio',                                   # BIST Portföy verisi
    '/api/leaderboard', '/api/flow/', '/api/funds', '/api/categories', '/api/stats/', '/api/custom-funds',
)
# /tefas/ altında herkese açık kalanlar: Kripto ETF, Global Piyasa ve derlenmiş dosyalar
_TEFAS_OPEN = ('/tefas/crypto', '/tefas/global', '/tefas/assets/')
# Hesaba bağlı / gizli sayfalar (üyelik ister — "gizlenmesi gerekenler")
_ACCOUNT_PREFIXES = ('/profile', '/carkifelek', '/api/wheel/', '/torba', '/api/torba/', '/uygulama-onizleme')


def _needs_member(p: str) -> bool:
    if p.startswith(_MEMBER_PREFIXES) or p.startswith(_ACCOUNT_PREFIXES):
        return True
    if p == '/tefas' or p.startswith('/tefas/'):
        return not p.startswith(_TEFAS_OPEN) and '.' not in p.rsplit('/', 1)[-1]   # favicon vb. dosyalar açık
    return False


def _safe_next(p) -> str | None:
    return p if isinstance(p, str) and p.startswith('/') and not p.startswith('//') and '\\' not in p else None


@app.before_request
def _require_login():
    """Site geneli herkese açık; yalnızca üye bölümleri (ücretsiz üyelik) ve hesap sayfaları giriş ister."""
    if session.get('logged_in'):
        return  # girişli → serbest
    p = request.path
    if _is_native_app() and not p.startswith(_ACCOUNT_ONLY_PREFIXES):
        return  # mağaza uygulaması → misafir erişimi
    if p == '/carkifelek/admin':
        return  # kendi ID/şifre kapısı var, site girişi gerekmez
    if session.get('wheel_admin') and (p.startswith('/carkifelek') or p.startswith('/api/wheel/')):
        return  # çarkıfelek yöneticisi → site hesabı olmadan da serbest
    if not _needs_member(p):
        return  # herkese açık
    if p.startswith('/api/'):
        return jsonify({'error': 'unauthorized', 'message': 'Bu bölüm üyelere özel (üyelik ücretsiz).'}), 401
    # İframe içinden gelen istek (panel) → panelde zaten "Ücretsiz üye ol" kartı var; tam sayfa ise girişe yönlendir
    session['next'] = _safe_next(request.full_path.rstrip('?'))
    return redirect(url_for('login', uye=1))


@app.route('/')
def index():
    # Giriş yapmamış kullanıcılara landing page göster (uygulama doğrudan panele gider)
    if not session.get('logged_in'):
        if _is_native_app():
            return redirect(url_for('dashboard'))
        return render_template('landing.html')
    return render_template('index.html',
                           username=session.get('username', ''),
                           user_name=session.get('user_name', ''),
                           logged_in=session.get('logged_in', False))


@app.route('/uygulama-onizleme')
def app_preview():
    """Mobil uygulamanın arayüzünü (www/index.html) tarayıcıda, yalnızca admin için gösterir —
    yeni derleme almadan telefonda denemek için. API çağrıları aynı kaynaktan, oturumla yapılır."""
    if not _admin_ok():
        return redirect(url_for('login'))
    from flask import Response
    with open(os.path.join(os.path.dirname(__file__), 'app_preview', 'index.html'), encoding='utf-8') as f:
        html = f.read()
    resp = Response(html, mimetype='text/html')
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.context_processor
def _asset_version():
    """Şablonlarda /static dosyalarına ?v=<değişme zamanı> — tarayıcı önbelleği (4 saat) yeni sürümü kaçırmasın."""
    def asset_v(rel: str) -> int:
        try:
            return int(os.path.getmtime(os.path.join(app.root_path, 'static', rel)))
        except OSError:
            return 0
    return {'asset_v': asset_v}


@app.route('/bulten')
@app.route('/bulten/<date>')
def public_brief(date=None):
    """Girişsiz okunabilen bülten sayfası (paylaşım linki). Telefondan girene uygulama bandı gösterir.
    /bulten → en son bülten · /bulten/2026-10-24 → o günün bülteni (?t=weekly → haftalık)."""
    import re as _re
    from tefas_backend.market_agent.reports import get_by_date, get_reports, web_html, app_plain
    t = request.args.get('t') if request.args.get('t') in ('daily', 'weekly') else None
    if date:
        if not _re.fullmatch(r'\d{4}-\d{2}-\d{2}', date):
            return redirect('/bulten')
        rep = get_by_date(date, t)
    else:
        recent = get_reports(limit=2)
        rep = max(recent, key=lambda r: r.get('created_at', '')) if recent else None
    archive = sorted(get_reports(limit=16), key=lambda r: r.get('created_at', ''), reverse=True)
    import json as _j
    stores = {}
    try:
        with open(os.path.join(app.root_path, 'data', 'app_version.json'), encoding='utf-8') as f:
            stores = _j.load(f)
    except Exception:
        pass
    desc = ''
    if rep:
        lines = [l.strip() for l in app_plain(rep.get('content', '')).split('\n')]
        desc = ' '.join(l for l in lines if l and not l.startswith('▍') and not l.startswith('📌'))
        desc = (desc[:197] + '…') if len(desc) > 200 else desc
    return render_template(
        'bulten.html', rep=rep, body=web_html(rep.get('content', '')) if rep else '', desc=desc,
        archive=archive, ios_url=stores.get('ios_url', ''),
        # Android mağazada yayına çıkınca .env'de BULTEN_ANDROID_BANNER=1 yapılır
        android_url=stores.get('android_url', '') if os.environ.get('BULTEN_ANDROID_BANNER') == '1' else '',
        in_app=_is_native_app(), logged_in=bool(session.get('logged_in'))), 200 if rep else 404


@app.route('/sitemap.xml')
def sitemap():
    from flask import Response
    from datetime import date
    today = date.today().isoformat()
    pages = [
        ('/', '1.0', 'daily'),
        ('/register', '0.7', 'monthly'),
        ('/login', '0.6', 'monthly'),
    ]
    try:
        from tefas_backend.market_agent.reports import get_reports
        pages.append(('/bulten', '0.9', 'daily'))
        for r in get_reports(limit=60):
            q = '?t=weekly' if r.get('type') == 'weekly' else ''
            pages.append((f"/bulten/{r['date']}{q}", '0.6', 'never'))
    except Exception:
        pass
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    for loc, pri, freq in pages:
        xml += f'  <url>\n'
        xml += f'    <loc>https://www.3nfinans.com{loc}</loc>\n'
        xml += f'    <lastmod>{today}</lastmod>\n'
        xml += f'    <changefreq>{freq}</changefreq>\n'
        xml += f'    <priority>{pri}</priority>\n'
        xml += f'  </url>\n'
    xml += '</urlset>'
    return Response(xml, mimetype='application/xml')


@app.route('/robots.txt')
def robots():
    from flask import Response
    # Giriş-kapalı (özel) uygulama yolları: Googlebot girişsiz olduğu için bunlar
    # /login'e redirect eder ve GSC'de "Yönlendirmeli sayfa" hatası üretir. Zaten
    # dizine girmelerini istemiyoruz (kişiye özel panel) → taramayı baştan kes.
    txt = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin/\n"
        "Disallow: /api/\n"
        "Disallow: /dashboard\n"
        "Disallow: /bist/\n"
        "Disallow: /usa/\n"
        "Disallow: /tefas/\n"
        "Disallow: /flow\n"
        "Disallow: /funds\n"
        "Disallow: /crypto\n"
        "Sitemap: https://www.3nfinans.com/sitemap.xml\n"
    )
    return Response(txt, mimetype='text/plain')


@app.route('/dashboard')
def dashboard():
    # Panel herkese açık; üye bölümlerinde misafire "Ücretsiz üye ol" kartı gösterilir (index.html)
    return render_template('index.html',
                           username=session.get('username', ''),
                           user_name=session.get('user_name', ''),
                           logged_in=session.get('logged_in', False),
                           guest_gate=not session.get('logged_in') and not _is_native_app())


_PORTFOLIO_JSON      = os.path.join(os.path.dirname(__file__), 'data', 'portfolio.json')
_PORTFOLIO_OVERRIDES = os.path.join(os.path.dirname(__file__), 'data', 'portfolio_overrides.json')
_MAKRO_FORECAST_JSON = os.path.join(os.path.dirname(__file__), 'data', 'makro_forecast.json')

import json as _json


def _load_makro_forecast() -> list:
    try:
        with open(_MAKRO_FORECAST_JSON, encoding='utf-8') as f:
            return _json.load(f)
    except (FileNotFoundError, _json.JSONDecodeError):
        return []


def _save_makro_forecast(rows: list):
    os.makedirs(os.path.dirname(_MAKRO_FORECAST_JSON), exist_ok=True)
    with open(_MAKRO_FORECAST_JSON, 'w', encoding='utf-8') as f:
        _json.dump(rows, f, ensure_ascii=False, indent=2)

def _load_overrides() -> dict:
    try:
        with open(_PORTFOLIO_OVERRIDES, encoding='utf-8') as f:
            ov = _json.load(f)
    except FileNotFoundError:
        ov = {}
    ov.setdefault('open_positions', {})
    return ov

def _save_overrides(ov: dict):
    os.makedirs(os.path.dirname(_PORTFOLIO_OVERRIDES), exist_ok=True)
    with open(_PORTFOLIO_OVERRIDES, 'w', encoding='utf-8') as f:
        _json.dump(ov, f, ensure_ascii=False, indent=2)

def _portfolio_with_overrides() -> dict | None:
    """Load portfolio.json then apply manual overrides (positions, NSP, cash)."""
    try:
        with open(_PORTFOLIO_JSON, encoding='utf-8') as f:
            pf = _json.load(f)
    except FileNotFoundError:
        return None
    ov = _load_overrides()

    # ── Pozisyon override'ları ──────────────────────────────────────────────
    ov_pos = ov.get('open_positions', {})
    if ov_pos:
        base = dict(pf.get('open_positions', {}))
        for ticker, op in ov_pos.items():
            qty = float(op.get('qty', 0))
            if qty > 0:
                avg = float(op.get('avg_cost', 0))
                base[ticker] = {'qty': qty, 'avg_cost': avg, 'cost_basis': round(qty * avg, 2)}
            else:
                base.pop(ticker, None)
        pf['open_positions'] = base

    # ── NSP birim override'ı ────────────────────────────────────────────────
    nsp_units_ov = ov.get('nsp_units_override')
    if nsp_units_ov is not None:
        nsp_units_ov = float(nsp_units_ov)
        pf['nsp_current_units'] = nsp_units_ov
        nsp_dv = pf.get('nsp_daily_value', [])
        last_price = nsp_dv[-1]['price'] if nsp_dv else 1.0
        pf['nsp_current_value'] = round(nsp_units_ov * last_price, 2)

    # ── GOP birim override'ı ────────────────────────────────────────────────
    gop_units_ov = ov.get('gop_units_override')
    if gop_units_ov is not None:
        gop_units_ov = float(gop_units_ov)
        pf['gop_current_units'] = gop_units_ov
        gop_dv = pf.get('gop_daily_value', [])
        last_price = gop_dv[-1]['price'] if gop_dv else 1.0
        pf['gop_current_value'] = round(gop_units_ov * last_price, 2)

    # ── Nakit (cash) override'ı ────────────────────────────────────────────
    cash_ov = ov.get('cash_value_override')
    if cash_ov is not None:
        pdv = pf.get('portfolio_daily_value', [])
        if pdv:
            new_cash = round(float(cash_ov), 2)
            old_cash = pdv[-1].get('cash_value', 0.0)
            # total_value'yu da nakit farkı kadar düzelt (yoksa header ile grafik tutmaz)
            pdv[-1]['total_value'] = round(pdv[-1].get('total_value', 0.0) - old_cash + new_cash, 2)
            pdv[-1]['cash_value']  = new_cash

    # ── Manuel kapatılan pozisyonları pnl_by_ticker'a yansıt ───────────────
    for cp in ov.get('closed_positions', []):
        t         = cp['ticker']
        qty_sold  = float(cp['qty'])
        proceeds  = float(cp['proceeds'])
        avg_cost  = float(cp.get('avg_cost', 0))
        pnl_map   = pf.setdefault('pnl_by_ticker', {})
        if t not in pnl_map:
            pnl_map[t] = {
                'buy_qty': qty_sold, 'buy_amount': round(qty_sold * avg_cost, 2),
                'sell_qty': 0.0, 'sell_amount': 0.0,
                'realized_pnl': 0.0, 'avg_buy': avg_cost,
                'avg_sell': 0.0, 'pnl_pct': 0.0,
            }
        e = pnl_map[t]
        e['sell_qty']    = round(e.get('sell_qty', 0) + qty_sold, 4)
        e['sell_amount'] = round(e.get('sell_amount', 0) + proceeds, 2)
        e['avg_sell']    = round(e['sell_amount'] / e['sell_qty'], 4) if e['sell_qty'] else 0.0
        cost_base        = e['sell_qty'] * e.get('avg_buy', 0)
        e['realized_pnl'] = round(e['sell_amount'] - cost_base, 2)
        e['pnl_pct']      = round(e['realized_pnl'] / cost_base * 100, 2) if cost_base else 0.0

    return pf

@app.route('/api/portfolio')
def api_portfolio():
    pf = _portfolio_with_overrides()
    if pf is None:
        return jsonify({'error': 'portfolio data not found'}), 404
    pf.pop('account_no', None)   # hesap numarası dışarı verilmez
    return jsonify(pf)


# Tickers that require TradingView WebSocket instead of Yahoo Finance
_TV_MAP = {'DMLKTG': 'DMLKT', 'ALTINS': 'ALTIN'}

# In-memory daily cache: { date_str: { ticker: price } }
_LIVE_PRICE_CACHE: dict = {}


@app.route('/api/portfolio/live-prices')
def api_live_prices():
    """Return current BIST prices for open portfolio positions (cached per trading day)."""
    import datetime as _dt
    today = _dt.date.today().isoformat()

    if today in _LIVE_PRICE_CACHE:
        return jsonify(_LIVE_PRICE_CACHE[today])

    # Load open positions (with overrides applied)
    pf = _portfolio_with_overrides()
    if pf is None:
        return jsonify({'error': 'portfolio data not found'}), 404

    open_tickers = list(pf.get('open_positions', {}).keys())
    if not open_tickers:
        return jsonify({})

    prices: dict = {}

    # ── Canlı fiyatlar: TradingView WebSocket ──────────────────────────────
    # (yfinance + pandas kaldırıldı — worker RAM yükünü ciddi azaltır)
    try:
        import sys as _sys
        if os.path.dirname(__file__) not in _sys.path:
            _sys.path.insert(0, os.path.dirname(__file__))
        from tv_ws import _fetch_tv_ws
        for t in open_tickers:
            sym = _TV_MAP.get(t, t)   # sembol farklıysa haritadan, değilse ticker
            try:
                result = _fetch_tv_ws(sym, 'BIST', n_bars=5)
                if result:
                    prices[t] = result[max(result.keys())]
            except Exception:
                pass
    except Exception:
        pass

    # Cache result, purge stale entries
    _LIVE_PRICE_CACHE[today] = prices
    for k in [k for k in _LIVE_PRICE_CACHE if k < today]:
        del _LIVE_PRICE_CACHE[k]

    return jsonify(prices)



@app.route('/admin/<secret>/portfolio-clear-price-cache', methods=['POST'])
def admin_clear_price_cache(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    _LIVE_PRICE_CACHE.clear()
    return jsonify({'ok': True})

# ── Portföy Override Admin Endpoint'leri ────────────────────────────────────

@app.route('/admin/<secret>/portfolio-overrides')
def admin_portfolio_overrides_get(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    # Base (raw PDF) portfolio
    try:
        with open(_PORTFOLIO_JSON, encoding='utf-8') as f:
            pf_base = _json.load(f)
    except Exception:
        pf_base = {}
    # Merged portfolio (overrides applied) — use this for current effective values
    pf = _portfolio_with_overrides() or {}
    ov = _load_overrides()

    # Son NSP/GOP birim fiyatı (UI'de birim↔TL dönüşümü için)
    nsp_dv = pf_base.get('nsp_daily_value', [])
    nsp_last_price = nsp_dv[-1]['price'] if nsp_dv else 1.0
    gop_dv = pf_base.get('gop_daily_value', [])
    gop_last_price = gop_dv[-1]['price'] if gop_dv else 1.0

    # Current effective cash value (after cash override if any)
    pdv = pf.get('portfolio_daily_value', [])
    cash_value = pdv[-1]['cash_value'] if pdv else 0.0

    return jsonify({
        'base_positions':    pf_base.get('open_positions', {}),
        'nsp_current_units': pf.get('nsp_current_units', 0),
        'nsp_current_value': pf.get('nsp_current_value', 0),
        'nsp_last_price':    round(nsp_last_price, 6),
        'gop_current_units': pf.get('gop_current_units', 0),
        'gop_current_value': pf.get('gop_current_value', 0),
        'gop_last_price':    round(gop_last_price, 6),
        'cash_value':        round(cash_value, 2),
        'overrides':         ov,
        'closed_positions':  ov.get('closed_positions', []),
    })


@app.route('/admin/<secret>/portfolio-override', methods=['POST'])
def admin_portfolio_override_set(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    data   = request.get_json(silent=True) or {}
    ticker = data.get('ticker', '').strip().upper()
    qty    = data.get('qty')
    avg    = data.get('avg_cost')
    if not ticker:
        return jsonify({'error': 'ticker required'}), 400
    try:
        qty = float(qty)
        avg = float(avg)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid qty or avg_cost'}), 400

    ov = _load_overrides()

    # ── Pozisyon override ──
    # qty=0 → override'ı silme, qty:0 olarak sakla; _portfolio_with_overrides()
    # bunu görünce base'den de siler. Gerçek reset için /delete endpoint'i var.
    if qty <= 0:
        ov['open_positions'][ticker] = {'qty': 0, 'avg_cost': 0}
    else:
        existing = ov['open_positions'].get(ticker, {})
        entry = {'qty': qty, 'avg_cost': round(avg, 4)}
        # Yeni pozisyon ise bugünü alım tarihi olarak kaydet;
        # mevcut pozisyon güncelleniyorsa tarihi koru.
        if existing.get('purchased_date'):
            entry['purchased_date'] = existing['purchased_date']
        elif float(existing.get('qty', 0)) <= 0:
            import datetime as _dt
            entry['purchased_date'] = _dt.date.today().isoformat()
        ov['open_positions'][ticker] = entry

    # ── NSP birim override (opsiyonel, frontend tarafından hesaplanır) ──
    nsp_ov = data.get('nsp_units_override')
    if nsp_ov is not None:
        try:
            ov['nsp_units_override'] = round(float(nsp_ov), 4)
        except (TypeError, ValueError):
            pass

    # ── Nakit override (opsiyonel) ──
    cash_ov = data.get('cash_value_override')
    if cash_ov is not None:
        try:
            ov['cash_value_override'] = round(float(cash_ov), 2)
        except (TypeError, ValueError):
            pass

    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-override/<ticker>/delete', methods=['POST'])
def admin_portfolio_override_delete(secret, ticker):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    ov = _load_overrides()
    ov['open_positions'].pop(ticker.upper(), None)
    # Tüm pozisyon override'ları kalktıysa NSP/cash override'larını da temizle
    data = request.get_json(silent=True) or {}
    if data.get('clear_funding'):
        ov.pop('nsp_units_override', None)
        ov.pop('gop_units_override', None)
        ov.pop('cash_value_override', None)
    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-reset-funding', methods=['POST'])
def admin_portfolio_reset_funding(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    ov = _load_overrides()
    ov.pop('nsp_units_override', None)
    ov.pop('gop_units_override', None)
    ov.pop('cash_value_override', None)
    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-set-cash', methods=['POST'])
def admin_portfolio_set_cash(secret):
    """Nakit (cash_value_override) değerini doğrudan kaydet."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json(silent=True) or {}
    val  = data.get('cash_value')
    if val is None:
        return jsonify({'error': 'cash_value required'}), 400
    try:
        val = round(float(val), 2)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid cash_value'}), 400
    ov = _load_overrides()
    if val == 0:
        ov.pop('cash_value_override', None)   # 0 → override'ı kaldır
    else:
        ov['cash_value_override'] = val
    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-set-nsp', methods=['POST'])
def admin_portfolio_set_nsp(secret):
    """NSP birim override'ını doğrudan kaydet."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json(silent=True) or {}
    val  = data.get('nsp_units')
    if val is None:
        return jsonify({'error': 'nsp_units required'}), 400
    try:
        val = round(float(val), 4)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid nsp_units'}), 400
    ov = _load_overrides()
    if val <= 0:
        ov.pop('nsp_units_override', None)
    else:
        ov['nsp_units_override'] = val
    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-set-gop', methods=['POST'])
def admin_portfolio_set_gop(secret):
    """GOP birim override'ını doğrudan kaydet."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    data = request.get_json(silent=True) or {}
    val  = data.get('gop_units')
    if val is None:
        return jsonify({'error': 'gop_units required'}), 400
    try:
        val = round(float(val), 4)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid gop_units'}), 400
    ov = _load_overrides()
    if val <= 0:
        ov.pop('gop_units_override', None)
    else:
        ov['gop_units_override'] = val
    _save_overrides(ov)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/portfolio-close-position', methods=['POST'])
def admin_portfolio_close_position(secret):
    """Bir hisse pozisyonunu güncel fiyattan kapat, nakite ekle, geçmişe yaz."""
    if not _admin_ok(secret):
        return jsonify({'error': 'forbidden'}), 403
    import datetime as _dt
    data = request.get_json(silent=True) or {}
    ticker   = data.get('ticker', '').strip().upper()
    price_in = data.get('price')           # opsiyonel; yoksa cache / last_prices
    if not ticker:
        return jsonify({'error': 'ticker required'}), 400

    pf = _portfolio_with_overrides()
    if pf is None:
        return jsonify({'error': 'portfolio data not found'}), 404

    pos = pf.get('open_positions', {}).get(ticker)
    if not pos or float(pos.get('qty', 0)) <= 0:
        return jsonify({'error': f'{ticker} pozisyonu bulunamadi'}), 400

    qty      = float(pos['qty'])
    avg_cost = float(pos.get('avg_cost', 0))

    # ── Fiyat bul ───────────────────────────────────────────────────────────
    if price_in is not None:
        price = round(float(price_in), 4)
    else:
        today = _dt.date.today().isoformat()
        live  = _LIVE_PRICE_CACHE.get(today, {})
        price = live.get(ticker) or pf.get('last_prices', {}).get(ticker)
    if price is None:
        return jsonify({'error': f'{ticker} icin fiyat bulunamadi, fiyati manuel girin'}), 400
    price    = round(float(price), 4)
    proceeds = round(qty * price, 2)
    realized = round(proceeds - qty * avg_cost, 2)

    # ── Override dosyasını güncelle ─────────────────────────────────────────
    ov = _load_overrides()
    # 1) Pozisyonu sıfırla (qty=0 → open_positions'dan kaldırılacak)
    ov.setdefault('open_positions', {})[ticker] = {'qty': 0, 'avg_cost': 0}
    # 2) Nakiti artır
    pdv      = pf.get('portfolio_daily_value', [])
    base_cash = pdv[-1]['cash_value'] if pdv else 0.0
    cur_cash  = ov.get('cash_value_override', base_cash)
    ov['cash_value_override'] = round(float(cur_cash) + proceeds, 2)
    # 3) Kapatılan pozisyonu kaydet
    ov.setdefault('closed_positions', []).append({
        'ticker':       ticker,
        'qty':          qty,
        'price':        price,
        'proceeds':     proceeds,
        'avg_cost':     avg_cost,
        'realized_pnl': realized,
        'date':         _dt.date.today().isoformat(),
    })
    _save_overrides(ov)
    _LIVE_PRICE_CACHE.clear()

    return jsonify({
        'ok':          True,
        'ticker':      ticker,
        'qty':         qty,
        'price':       price,
        'proceeds':    proceeds,
        'realized_pnl': realized,
        'new_cash':    ov['cash_value_override'],
    })


@app.route('/api/dth')
def dth():
    from dth_detail import DETAIL_FIELDS, init_detail
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        init_detail(conn)
        fields = ', '.join(f'x.{field}' for field in DETAIL_FIELDS)
        rows = conn.execute(f'''WITH dates AS (SELECT tarih FROM dth UNION SELECT tarih FROM dth_detail)
            SELECT dates.tarih, d.bireysel, d.tuzel, d.toplam, {fields}
            FROM dates LEFT JOIN dth d USING(tarih) LEFT JOIN dth_detail x USING(tarih)
            ORDER BY dates.tarih''').fetchall()
    return jsonify([{'tarih': fmt(row['tarih']), **{field: round(row[field], 3) if row[field] is not None else None
        for field in ('bireysel', 'tuzel', 'toplam', *DETAIL_FIELDS)}} for row in rows])


@app.route('/api/menkul')
def menkul():
    rows = query('SELECT tarih, yil, hisse, dibs FROM menkul ORDER BY tarih')
    return jsonify([{
        'tarih': fmt(r['tarih']),
        'yil':   r['yil'],
        'hisse': round(r['hisse'], 2) if r['hisse'] is not None else None,
        'dibs':  round(r['dibs'],  2) if r['dibs']  is not None else None,
    } for r in rows])


@app.route('/api/credit-detail')
def credit_detail():
    rows = query('''SELECT tarih, konut, tasit, ihtiyac,
                           kk_taksitli, kk_taksitsiz, kk_toplam, kobi
                    FROM credit_detail ORDER BY tarih''')
    return jsonify([{
        'tarih':        fmt(r['tarih']),
        'konut':        round(r['konut'],        2) if r['konut']        is not None else None,
        'tasit':        round(r['tasit'],        2) if r['tasit']        is not None else None,
        'ihtiyac':      round(r['ihtiyac'],      2) if r['ihtiyac']      is not None else None,
        'kk_taksitli':  round(r['kk_taksitli'],  2) if r['kk_taksitli']  is not None else None,
        'kk_taksitsiz': round(r['kk_taksitsiz'], 2) if r['kk_taksitsiz'] is not None else None,
        'kk_toplam':    round(r['kk_toplam'],    2) if r['kk_toplam']    is not None else None,
        'kobi':         round(r['kobi'],         2) if r['kobi']         is not None else None,
    } for r in rows])


@app.route('/api/credit')
def credit():
    rows = query('SELECT tarih, tuketici, ticari, ticari_usd, usdtry FROM credit ORDER BY tarih')
    return jsonify([{
        'tarih':      fmt(r['tarih']),
        'tuketici':   round(r['tuketici'],   2) if r['tuketici']   is not None else None,
        'ticari':     round(r['ticari'],     2) if r['ticari']     is not None else None,
        'ticari_usd': round(r['ticari_usd'], 2) if r['ticari_usd'] is not None else None,
        'usdtry':     round(r['usdtry'],     4) if r['usdtry']     is not None else None,
    } for r in rows])


@app.route('/api/butce')
def butce():
    rows = query('SELECT tarih, gelir, gider, denge, usdtry, nakit_denge, faiz FROM butce ORDER BY tarih')
    return jsonify([{
        'tarih':       fmt(r['tarih']),
        'gelir':       round(r['gelir'],       0) if r['gelir']       is not None else None,
        'gider':       round(r['gider'],       0) if r['gider']       is not None else None,
        'denge':       round(r['denge'],       0) if r['denge']       is not None else None,
        'usdtry':      round(r['usdtry'],      4) if r['usdtry']      is not None else None,
        'nakit_denge': round(r['nakit_denge'], 0) if r['nakit_denge'] is not None else None,
        'faiz':        round(r['faiz'],        0) if r['faiz']        is not None else None,
    } for r in rows])


@app.route('/api/dis-ticaret')
def dis_ticaret():
    rows = query('SELECT tarih, ihracat, ithalat, acik FROM dis_ticaret ORDER BY tarih')
    return jsonify([{
        'tarih':   fmt(r['tarih']),
        'ihracat': round(r['ihracat'], 1) if r['ihracat'] is not None else None,
        'ithalat': round(r['ithalat'], 1) if r['ithalat'] is not None else None,
        'acik':    round(r['acik'],    1) if r['acik']    is not None else None,
    } for r in rows])


@app.route('/api/turizm')
def turizm():
    rows = query('SELECT tarih, gelir, ziyaretci, kisi_basi FROM turizm ORDER BY tarih')
    return jsonify([{
        'tarih':     fmt(r['tarih']),
        'gelir':     round(r['gelir'],     1) if r['gelir']     is not None else None,
        'ziyaretci': round(r['ziyaretci'], 0) if r['ziyaretci'] is not None else None,
        'kisi_basi': round(r['kisi_basi'], 0) if r['kisi_basi'] is not None else None,
    } for r in rows])


@app.route('/api/odeme-dengesi')
def odeme_dengesi():
    rows = query('''SELECT tarih, cari, dis_tic, hizmet, birincil, ikincil,
                           sermaye, net_hata, finans, rezerv, diger_yat, portfoy, dogrudan,
                           portfoy_varlik, portfoy_yukum, dyd_varlik, dyd_yukum
                    FROM odeme_dengesi ORDER BY tarih''')
    def r0(v): return int(round(v, 0)) if v is not None else None
    return jsonify([{
        'tarih':          fmt(r['tarih']),
        'cari':           r0(r['cari']),
        'dis_tic':        r0(r['dis_tic']),
        'hizmet':         r0(r['hizmet']),
        'birincil':       r0(r['birincil']),
        'ikincil':        r0(r['ikincil']),
        'sermaye':        r0(r['sermaye']),
        'net_hata':       r0(r['net_hata']),
        'finans':         r0(r['finans']),
        'rezerv':         r0(r['rezerv']),
        'diger_yat':      r0(r['diger_yat']),
        'portfoy':        r0(r['portfoy']),
        'dogrudan':       r0(r['dogrudan']),
        'portfoy_varlik': r0(r['portfoy_varlik']),
        'portfoy_yukum':  r0(r['portfoy_yukum']),
        'dyd_varlik':     r0(r['dyd_varlik']),
        'dyd_yukum':      r0(r['dyd_yukum']),
    } for r in rows])


@app.route('/api/konut')
def konut():
    rows = query('''SELECT konut.tarih, kfe_tr, kfe_ist, ykfe, yokfe, ykke_tr, ykke_ist,
                           satis_toplam, satis_ipotekli, satis_ilk, satis_ikinci, satis_yabanci,
                           enflasyon.genel AS tufe
                    FROM konut LEFT JOIN enflasyon ON konut.tarih = enflasyon.tarih
                    ORDER BY konut.tarih''')
    def r2(v): return round(v, 2) if v is not None else None
    def r0(v): return round(v, 0) if v is not None else None
    return jsonify([{
        'tarih':          fmt(r['tarih']),
        'kfe_tr':         r2(r['kfe_tr']),
        'kfe_ist':        r2(r['kfe_ist']),
        'ykfe':           r2(r['ykfe']),
        'yokfe':          r2(r['yokfe']),
        'ykke_tr':        r2(r['ykke_tr']),
        'ykke_ist':       r2(r['ykke_ist']),
        'satis_toplam':   r0(r['satis_toplam']),
        'satis_ipotekli': r0(r['satis_ipotekli']),
        'satis_ilk':      r0(r['satis_ilk']),
        'satis_ikinci':   r0(r['satis_ikinci']),
        'satis_yabanci':  r0(r['satis_yabanci']),
        'tufe':          r['tufe'],
    } for r in rows])


@app.route('/api/konut/iller')
def konut_iller():
    with sqlite3.connect(DB_PATH) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='konut_il'").fetchone():
            return jsonify([])
        rows = conn.execute('SELECT tarih, il, satis FROM konut_il ORDER BY tarih, il').fetchall()
    return jsonify([{'tarih': fmt(tarih), 'il': il, 'satis': satis} for tarih, il, satis in rows])


@app.route('/api/enflasyon')
def enflasyon():
    rows = query('''SELECT tarih, genel, gida, alkol, giyim, konut, mobilya, saglik,
                           ulasim, bilgi, eglence, egitim, lokanta, sigorta, kisisel
                    FROM enflasyon ORDER BY tarih''')
    return jsonify([{
        'tarih':   fmt(r['tarih']),
        'genel':   round(r['genel'],   4) if r['genel']   is not None else None,
        'gida':    round(r['gida'],    4) if r['gida']    is not None else None,
        'alkol':   round(r['alkol'],   4) if r['alkol']   is not None else None,
        'giyim':   round(r['giyim'],   4) if r['giyim']   is not None else None,
        'konut':   round(r['konut'],   4) if r['konut']   is not None else None,
        'mobilya': round(r['mobilya'], 4) if r['mobilya'] is not None else None,
        'saglik':  round(r['saglik'],  4) if r['saglik']  is not None else None,
        'ulasim':  round(r['ulasim'],  4) if r['ulasim']  is not None else None,
        'bilgi':   round(r['bilgi'],   4) if r['bilgi']   is not None else None,
        'eglence': round(r['eglence'], 4) if r['eglence'] is not None else None,
        'egitim':  round(r['egitim'],  4) if r['egitim']  is not None else None,
        'lokanta': round(r['lokanta'], 4) if r['lokanta'] is not None else None,
        'sigorta': round(r['sigorta'], 4) if r['sigorta'] is not None else None,
        'kisisel': round(r['kisisel'], 4) if r['kisisel'] is not None else None,
    } for r in rows])


@app.route('/api/tcmb-ab')
def tcmb_ab():
    rows = query('SELECT tarih, a02, a10, usd_try, deger FROM ab_surplus ORDER BY tarih')
    def r2(v): return round(v, 2) if v is not None else None
    def r4(v): return round(v, 4) if v is not None else None
    return jsonify([{
        'tarih':   fmt(r['tarih']),
        'a02':     r2(r['a02']),
        'a10':     r2(r['a10']),
        'usd_try': r4(r['usd_try']),
        'deger':   r2(r['deger']),
    } for r in rows])


@app.route('/api/makro')
def makro():
    rows = list(query('SELECT tarih, sepet, usdtry, pol_faiz FROM makro ORDER BY tarih'))
    result = []
    for i, r in enumerate(rows):
        prev   = rows[i - 1] if i > 0  else None
        prev12 = rows[i - 12] if i >= 12 else None
        sep = r['sepet']; usd = r['usdtry']; pf = r['pol_faiz']
        mom_enf  = round((sep / prev['sepet']   - 1) * 100, 4) if prev   and prev['sepet']   and sep else None
        yoy_enf  = round((sep / prev12['sepet'] - 1) * 100, 4) if prev12 and prev12['sepet'] and sep else None
        mom_kur  = round((usd / prev['usdtry']  - 1) * 100, 4) if prev   and prev['usdtry']  and usd else None
        reel     = round(pf - yoy_enf, 2)  if pf is not None and yoy_enf  is not None else None
        proxy    = round(sep / usd,    2)  if sep and usd else None
        result.append({
            'tarih':     fmt(r['tarih']),
            'sepet':     round(sep, 2) if sep is not None else None,
            'usdtry':    round(usd, 4) if usd is not None else None,
            'pol_faiz':  round(pf,  2) if pf  is not None else None,
            'mom_enf':   mom_enf,
            'yoy_enf':   yoy_enf,
            'mom_kur':   mom_kur,
            'reel_faiz': reel,
            'proxy_kur': proxy,
        })
    return jsonify(result)


@app.route('/api/makro-forecast')
def api_makro_forecast():
    """3N Finans makro tahminleri — herkese açık."""
    return jsonify(_load_makro_forecast())


@app.route('/admin/<secret>/makro-forecast', methods=['GET', 'POST'])
def admin_makro_forecast(secret):
    if not _admin_ok(secret):
        return jsonify({'error': 'Forbidden'}), 403
    if request.method == 'GET':
        return jsonify({'rows': _load_makro_forecast()})
    data = request.get_json(force=True)
    rows = data.get('rows', [])
    # Normalize: her satır {mom_enf, mom_kur, pol_faiz, tr2y, tr10y, note}
    clean = []
    for r in rows:
        clean.append({
            'mom_enf':  r.get('mom_enf',  ''),
            'mom_kur':  r.get('mom_kur',  ''),
            'pol_faiz': r.get('pol_faiz', ''),
            'tr2y':     r.get('tr2y',     ''),
            'tr10y':    r.get('tr10y',    ''),
            'note':     r.get('note',     ''),
        })
    _save_makro_forecast(clean)
    return jsonify({'ok': True})


@app.route('/admin/<secret>/scrape-categories', methods=['POST'])
def admin_scrape_categories(secret):
    """Şemsiye fon kategorilerini TEFAS'tan çek ve fund_meta tablosuna yaz."""
    if not _admin_ok(secret):
        return jsonify({'error': 'Unauthorized'}), 403
    try:
        from tefas_backend.category_scraper import scrape_categories, category_stats
        force = request.json.get('force', False) if request.is_json else False
        result = scrape_categories(dry_run=False, force=force)
        stats = category_stats()
        return jsonify({'ok': True, 'result': result, 'stats': stats})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/admin/<secret>/scrape-categories/stats', methods=['GET'])
def admin_category_stats(secret):
    """Mevcut kategori istatistiklerini döner."""
    if not _admin_ok(secret):
        return jsonify({'error': 'Unauthorized'}), 403
    try:
        from tefas_backend.category_scraper import category_stats
        return jsonify({'ok': True, 'stats': category_stats()})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/tr-yields')
def tr_yields():
    """TR 2Y ve 10Y tahvil faizleri (cache DB + scanner). ?debug=1 ile logları döner."""
    import datetime as _dt
    result = {}
    log    = []

    # ── 1. DB cache (collect_tr_yields.py tarafından doldurulur) ──
    try:
        with sqlite3.connect(DB_PATH) as conn:
            rows = conn.execute('SELECT ym, tr2y, tr10y FROM tr_yield_cache ORDER BY ym').fetchall()
        for ym, tr2y, tr10y in rows:
            entry = {}
            if tr2y  is not None: entry['tr2y']  = tr2y
            if tr10y is not None: entry['tr10y'] = tr10y
            if entry:
                result[ym] = entry
        log.append(f'db_cache rows={len(rows)}')
    except Exception as e:
        log.append(f'db_cache exc={e}')

    # ── 2. TradingView scanner (güncel ay — cache eksikse doldur) ─
    now_ym = _dt.datetime.utcnow().strftime('%Y-%m')
    cached = result.get(now_ym, {})
    need   = []
    if 'tr2y'  not in cached: need.append('TVC:TR02Y')
    if 'tr10y' not in cached: need.append('TVC:TR10Y')
    if need:
        try:
            r = _http.post(
                'https://scanner.tradingview.com/global/scan',
                json={'symbols': {'tickers': need, 'query': {'types': []}}, 'columns': ['close']},
                headers={
                    'Content-Type': 'application/json',
                    'Origin': 'https://www.tradingview.com',
                    'Referer': 'https://www.tradingview.com/',
                    'User-Agent': 'Mozilla/5.0',
                },
                timeout=8
            )
            log.append(f'tv_scanner status={r.status_code} body={r.text[:200]}')
            scanner_vals = {}
            for item in r.json().get('data', []):
                s = item.get('s', '')
                c = (item.get('d') or [None])[0]
                if c is None:
                    continue
                if 'TR02Y' in s:
                    scanner_vals['tr2y']  = round(c, 2)
                elif 'TR10Y' in s:
                    scanner_vals['tr10y'] = round(c, 2)
            if scanner_vals:
                result.setdefault(now_ym, {}).update(scanner_vals)
                # cache'e de yaz
                try:
                    with sqlite3.connect(DB_PATH) as conn:
                        existing = conn.execute(
                            'SELECT tr2y, tr10y FROM tr_yield_cache WHERE ym=?', (now_ym,)
                        ).fetchone()
                        if existing:
                            new_tr2y  = scanner_vals.get('tr2y',  existing[0])
                            new_tr10y = scanner_vals.get('tr10y', existing[1])
                            conn.execute(
                                'UPDATE tr_yield_cache SET tr2y=?, tr10y=? WHERE ym=?',
                                (new_tr2y, new_tr10y, now_ym)
                            )
                        else:
                            conn.execute(
                                'INSERT INTO tr_yield_cache(ym, tr2y, tr10y) VALUES(?,?,?)',
                                (now_ym,
                                 scanner_vals.get('tr2y'),
                                 scanner_vals.get('tr10y'))
                            )
                except Exception as e:
                    log.append(f'cache_write exc={e}')
        except Exception as e:
            log.append(f'tv_scanner exc={e}')

    out = dict(result)
    if request.args.get('debug'):
        out['_debug'] = log
    return jsonify(out)


# ── Profil ────────────────────────────────────────────────────────────────────

@app.route('/profile', methods=['GET', 'POST'])
def profile():
    if not session.get('logged_in'):
        return redirect(url_for('login'))
    # username her zaman session'da olmalı; yoksa yeniden login zorunlu
    me = session.get('username')
    if not me:
        session.clear()
        return redirect(url_for('login'))
    error = success = None
    if request.method == 'POST':
        old_pw  = request.form.get('old_password', '')
        new_pw  = request.form.get('new_password', '')
        new_pw2 = request.form.get('new_password2', '')
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            user = conn.execute('SELECT * FROM users WHERE username=?', (me,)).fetchone()
            if not user:
                session.clear(); return redirect(url_for('login'))
            if not check_password_hash(user['password_hash'], old_pw):
                error = 'Mevcut şifre yanlış.'
            elif len(new_pw) < 6:
                error = 'Yeni şifre en az 6 karakter olmalı.'
            elif new_pw != new_pw2:
                error = 'Şifreler uyuşmuyor.'
            else:
                conn.execute('UPDATE users SET password_hash=? WHERE username=?',
                             (generate_password_hash(new_pw), me))
                success = 'Şifre güncellendi.'
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        user = conn.execute('SELECT * FROM users WHERE username=?', (me,)).fetchone()
    if not user:
        session.clear(); return redirect(url_for('login'))
    del_err = {'1': 'Onay için kullanıcı adınızı doğru yazın.',
               '2': 'Admin hesabı buradan silinemez.'}.get(request.args.get('del_err'))
    return render_template('profile.html', user=dict(user), error=error, success=success, del_err=del_err)



@app.route('/profile/delete', methods=['POST'])
def profile_delete():
    """Hesabı ve kişisel verileri kalıcı olarak sil (App Store 5.1.1(v) şartı).
    Onay: kullanıcı adını yazmak — Discord ile açılmış şifresiz hesaplar da silebilsin."""
    me = session.get('username')
    if not session.get('logged_in') or not me:
        return redirect(url_for('login'))
    if (request.form.get('confirm') or '').strip().lower() != me.lower():
        return redirect(url_for('profile', del_err=1))
    if me.lower() in ADMIN_USERS:
        return redirect(url_for('profile', del_err=2))
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute('SELECT email FROM users WHERE username=?', (me,)).fetchone()
        email = (row[0] or '').lower() if row else ''
        for sql in ('DELETE FROM user_layouts WHERE username=?',
                    'DELETE FROM push_subscriptions WHERE username=?',
                    'DELETE FROM native_push_tokens WHERE username=?',
                    'DELETE FROM wheel_suggestions WHERE username=?',
                    'UPDATE page_views SET username=NULL WHERE username=?',
                    'DELETE FROM users WHERE username=?'):
            try:
                conn.execute(sql, (me,))
            except sqlite3.OperationalError:
                pass                                   # tablo henüz oluşmamış olabilir
        if email:
            for sql in ('DELETE FROM password_reset WHERE email=?',
                        'DELETE FROM report_subscribers WHERE email=?'):
                conn.execute(sql, (email,))
    session.clear()
    return render_template('login.html', error=True, error_msg='Hesabınız ve verileriniz silindi.')

if __name__ == '__main__':
    app.run(debug=False, port=5000)

