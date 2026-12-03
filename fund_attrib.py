# -*- coding: utf-8 -*-
"""
İstatistikler fonları için yıl başından bugüne getiri ayrıştırması ("Fonun 2026 analizi").

Her ay için, bir önceki ay sonu KAP portföy raporundaki ağırlıklarla:
  • hisse katkısı   = ağırlık × hissenin ay içi getirisi          (TradingView, bölünmeye göre düzeltilmiş kapanış)
  • vadeli katkısı  = ±nominal ÷ fon değeri × dayanak getirisi     (XU030, USDTRY, tek hisse)
  • faiz/nakit      = (1 − hisse ağırlığı) × para piyasası fonlarının medyan aylık getirisi
  • kalan           = gerçek fon getirisi − yukarıdakiler (ay içi alım-satım, halka arz, temettü, masraflar)
Aylık katkılar fonun ay başı birikimli değeriyle çarpılıp toplanır; böylece parçalar yıllık getiriye (puan olarak) eklenir.

Fon NAV[D], BIST'in bir önceki işlem günü kapanışını yansıtır; ay sonu = ayın son BIST gününden sonraki ilk NAV.
2025 Aralık raporu olmadığı için Ocak'ta Ocak sonu portföyü kullanılır (metinde belirtilir).

Kullanım (PA):  python fund_attrib.py            → fiyatları tazeler, tüm fonları hesaplar
               python fund_attrib.py PTO BIH    → yalnız bu fonlar
"""
import bisect
import datetime
import json
import os
import sqlite3
import statistics
import sys
import threading
import time

_ROOT = os.path.dirname(os.path.abspath(__file__))
KAP_DB = os.path.join(_ROOT, 'data', 'kap_fund_holdings.db')
TEFAS_DB = os.path.join(_ROOT, 'data', 'tefas.db')
YEAR = 2026
AYLAR = ['Ocak', 'Şubat', 'Mart', 'Nisan', 'Mayıs', 'Haziran', 'Temmuz', 'Ağustos', 'Eylül', 'Ekim', 'Kasım', 'Aralık']

_SCHEMA = """
CREATE TABLE IF NOT EXISTS px_daily (sym TEXT NOT NULL, d TEXT NOT NULL, c REAL, PRIMARY KEY (sym, d));
CREATE TABLE IF NOT EXISTS px_meta (sym TEXT PRIMARY KEY, checked TEXT, ok INTEGER);
CREATE TABLE IF NOT EXISTS fund_attrib (code TEXT NOT NULL, year INTEGER NOT NULL, data TEXT, updated TEXT,
                                        PRIMARY KEY (code, year));
"""


def connect():
    con = sqlite3.connect(KAP_DB, timeout=60)
    con.row_factory = sqlite3.Row
    con.executescript(_SCHEMA)
    return con


# ── Fiyatlar ──────────────────────────────────────────────────────────────────
def _tv(sym: str, n_bars: int) -> dict:
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from tv_ws import _fetch_tv_ws, resolve_bist_symbol
    exch, s = ('FX_IDC', 'USDTRY') if sym == 'USDTRY' else ('BIST', resolve_bist_symbol(sym))
    box = {}
    t = threading.Thread(target=lambda: box.update(r=_fetch_tv_ws(s, exch, n_bars=n_bars)), daemon=True)
    t.start()
    t.join(20)
    return box.get('r') or {}


def refresh_prices(con, syms, log=print):
    """Önbellekte bugünkü kapanışa kadar olmayan semboller için TradingView'dan günlük kapanış çeker (günde bir deneme)."""
    today = datetime.date.today().isoformat()
    n_new = 0
    for i, s in enumerate(sorted(syms)):
        m = con.execute('SELECT checked FROM px_meta WHERE sym=?', (s,)).fetchone()
        if m and m['checked'] == today:
            continue
        last = con.execute('SELECT MAX(d) FROM px_daily WHERE sym=?', (s,)).fetchone()[0]
        n_bars = 400 if not last else max(10, (datetime.date.today() - datetime.date.fromisoformat(last)).days + 5)
        try:
            data = _tv(s, n_bars)
        except Exception:                                   # noqa: BLE001
            data = {}
        if data:
            con.executemany('INSERT OR REPLACE INTO px_daily VALUES (?,?,?)',
                            [(s, d, c) for d, c in data.items() if d >= f'{YEAR - 1}-12-01' and c])
            n_new += 1
        con.execute('INSERT OR REPLACE INTO px_meta VALUES (?,?,?)', (s, today, 1 if data else 0))
        con.commit()
        if (i + 1) % 50 == 0:
            log(f'  fiyat {i + 1}/{len(syms)}')
    return n_new


class _Series:
    def __init__(self, pts):                                # pts: [(tarih_str, değer)] artan
        self.d = [p[0] for p in pts]
        self.v = [p[1] for p in pts]

    def asof(self, day):                                    # day ve öncesindeki son değer
        i = bisect.bisect_right(self.d, day) - 1
        return self.v[i] if i >= 0 else None

    def after(self, day):                                   # day'den SONRAKİ ilk değer
        i = bisect.bisect_right(self.d, day)
        return self.v[i] if i < len(self.d) else None

    def first_in(self, lo, hi):
        i = bisect.bisect_left(self.d, lo)
        return self.v[i] if i < len(self.d) and self.d[i] <= hi else None


def _px(con, sym):
    return _Series([(r[0], r[1]) for r in con.execute('SELECT d, c FROM px_daily WHERE sym=? ORDER BY d', (sym,))])


def _navs(tcon, codes):
    out = {c: [] for c in codes}
    q = ','.join('?' * len(codes))
    for c, d, p in tcon.execute(f'SELECT code, trade_date, price FROM fund_daily WHERE code IN ({q}) AND price > 0 '
                                f"AND trade_date >= '{YEAR - 1}-12-01' ORDER BY trade_date", list(codes)):
        out[c].append((str(d)[:10], p))
    return {c: _Series(v) for c, v in out.items()}


# ── Hesap ─────────────────────────────────────────────────────────────────────
def _months(bist: _Series, nav_last: str):
    """[(ay, ay başı BIST günü (önceki ayın son günü), ay sonu BIST günü)] — son ay, son NAV'ın yansıttığı güne kadar."""
    end_day = bist.d[bisect.bisect_left(bist.d, nav_last) - 1]        # son NAV'ın yansıttığı BIST günü
    out, prev = [], bist.d[bisect.bisect_right(bist.d, f'{YEAR - 1}-12-31') - 1]
    for m in range(1, 13):
        ym = f'{YEAR}-{m:02d}'
        if ym > end_day[:7]:
            break
        days = [d for d in bist.d if d[:7] == ym and d <= end_day]
        if not days:
            break
        out.append((ym, prev, days[-1]))
        prev = days[-1]
    return out


def _ret(s: _Series, b0, b1):
    """b0 → b1 getirisi; b0'da fiyat yoksa (ay içi halka arz) ay içindeki ilk kapanıştan."""
    p1 = s.asof(b1)
    p0 = s.asof(b0)
    if p0 is None:
        p0 = s.first_in(b0, b1)
    if not p0 or not p1:
        return None
    return p1 / p0 - 1


def compute(con, tcon, codes, names, log=print):
    bist = _px(con, 'XU100')
    if not bist.d:
        raise RuntimeError('XU100 fiyatı yok')
    navs = _navs(tcon, list(codes))
    # para piyasası referansı: kategori fonlarının aylık medyan getirisi
    mm_codes = [r[0] for r in tcon.execute("SELECT code FROM fund_meta WHERE category='Para Piyasası Şemsiye Fonu'")]
    mm_navs = _navs(tcon, mm_codes)
    nav_last = max((s.d[-1] for s in navs.values() if s.d), default=None)
    months = _months(bist, nav_last)

    def nav_at(s: _Series, bday):                      # bday kapanışını yansıtan NAV
        return s.after(bday)

    mm_ret = {}
    for ym, b0, b1 in months:
        rs = []
        for s in mm_navs.values():
            a, b = nav_at(s, b0), nav_at(s, b1)
            if a and b and 0.9 < b / a < 1.2:
                rs.append(b / a - 1)
        mm_ret[ym] = statistics.median(rs) if rs else 0.0

    reps = {}
    for r in con.execute(f"SELECT fund_code, period, fund_value, stock_pct FROM kap_reports WHERE period >= '{YEAR - 1}-12'"):
        reps.setdefault(r['fund_code'], {})[r['period']] = r
    px_cache = {}

    def px(sym):
        if sym not in px_cache:
            px_cache[sym] = _px(con, sym)
        return px_cache[sym]

    done = 0
    for code in sorted(codes):
        try:
            res = _fund(con, code, names.get(code) or code, navs.get(code), reps.get(code, {}), months, mm_ret, bist, px)
        except Exception as e:                              # noqa: BLE001
            log(f'  ! {code}: {e}')
            continue
        if res is None:
            continue
        con.execute('INSERT OR REPLACE INTO fund_attrib VALUES (?,?,?,?)',
                    (code, YEAR, json.dumps(res, ensure_ascii=False), datetime.datetime.now().isoformat(timespec='seconds')))
        done += 1
    con.commit()
    return done


def _fund(con, code, name, nav, reps, months, mm_ret, bist, px):
    if nav is None or not nav.d or not months:
        return None
    periods = sorted(reps)
    v0 = nav.after(months[0][1])
    if not v0:
        return None
    stock_pts, fut_pts = {}, {}
    cash_pts = resid_pts = 0.0
    names = {}
    monthly, notes = [], []
    w_hist, net_hist, missing_w = [], [], 0.0
    for ym, b0, b1 in months:
        va, vb = nav.after(b0), nav.after(b1)
        if not va or not vb:
            continue
        rf = vb / va - 1
        k = va / v0 * 100                                   # puan çarpanı
        prior = [p for p in periods if p < ym]
        per = prior[-1] if prior else (ym if ym in reps else None)
        if per is None:
            monthly.append({'m': ym, 'ret': rf * 100, 'per': None, 'top': None})
            resid_pts += rf * k
            continue
        if not prior:
            notes.append(f'{AYLAR[int(ym[5:]) - 1]} için ay sonu portföyü kullanıldı (önceki rapor yok)')
        hold = con.execute('SELECT stock, name, weight_pct, value FROM kap_holdings WHERE fund_code=? AND period=?',
                           (code, per)).fetchall()
        rep = reps[per]
        fv = rep['fund_value'] or (sum(h['value'] or 0 for h in hold) / (rep['stock_pct'] / 100)
                                   if rep['stock_pct'] and rep['stock_pct'] > 1 else None)
        w_sum, c_sum, top = 0.0, 0.0, None
        for h in hold:
            w = (h['weight_pct'] or 0) / 100
            if w <= 0:
                continue
            w_sum += w
            names.setdefault(h['stock'], h['name'])
            r = _ret(px(h['stock']), b0, b1)
            if r is None:
                missing_w += w
                continue
            c = w * r
            c_sum += c
            stock_pts[h['stock']] = stock_pts.get(h['stock'], 0) + c * k
            if top is None or abs(c) > abs(top[1]):
                top = (h['stock'], c * k)
        fut_net = 0.0
        if fv:
            for d in con.execute('SELECT underlying, contract, side, notional FROM kap_derivs WHERE fund_code=? AND period=?',
                                 (code, per)):
                sg = -1 if d['side'] == 'short' else (1 if d['side'] == 'long' else 0)
                u = d['underlying'] or d['contract']
                f = sg * (d['notional'] or 0) / fv
                if not f:
                    continue
                if u != 'USDTRY':
                    fut_net += f
                r = _ret(px(u), b0, b1)
                if r is None:
                    continue
                c_sum += f * r
                fut_pts[u] = fut_pts.get(u, 0) + f * r * k
        cash_w = 1 - w_sum
        c_cash = cash_w * mm_ret.get(ym, 0)
        cash_pts += c_cash * k
        resid_pts += (rf - c_sum - c_cash) * k
        w_hist.append(w_sum * 100)
        net_hist.append((w_sum + fut_net) * 100)
        monthly.append({'m': ym, 'ret': rf * 100, 'per': per, 'top': top})
    total = (nav.after(months[-1][2]) / v0 - 1) * 100
    b_tot = (bist.asof(months[-1][2]) / bist.asof(months[0][1]) - 1) * 100
    st = sorted(stock_pts.items(), key=lambda x: -x[1])
    res = {
        'code': code, 'name': name, 'start': months[0][1], 'end': months[-1][2],
        'total': total, 'bist': b_tot,
        'stocks': sum(stock_pts.values()), 'futures': sum(fut_pts.values()), 'cash': cash_pts, 'other': resid_pts,
        'fut_by': fut_pts,
        'top': [[s, v, names.get(s)] for s, v in st[:6] if v > 0],
        'worst': [[s, v, names.get(s)] for s, v in st[::-1][:4] if v < 0],
        'avg_stock_w': statistics.mean(w_hist) if w_hist else None,
        'avg_net': statistics.mean(net_hist) if net_hist else None,
        'monthly': [{'m': x['m'], 'ret': x['ret'], 'top': x['top']} for x in monthly],
        'reports': sorted({x['per'] for x in monthly if x['per']}),
        'notes': sorted(set(notes)),
        'missing_w': missing_w,
    }
    res['text'] = _text(res)
    return res


# ── Metin ─────────────────────────────────────────────────────────────────────
def _p(v, d=1):
    return ('+' if v >= 0 else '−') + f'{abs(v):.{d}f}'.replace('.', ',')


def _pct(v, d=1):
    return ('%' if v >= 0 else '−%') + f'{abs(v):.{d}f}'.replace('.', ',')


def _day(s):
    d = datetime.date.fromisoformat(s)
    return f'{d.day} {AYLAR[d.month - 1]}'


def _text(r) -> dict:
    """Başlık + maddeler (düz Türkçe). Puan = yıllık getiriye katkı (yüzde puanı)."""
    tot, bist = r['total'], r['bist']
    head = (f"{r['code']}, {_day(r['start'])} kapanışından {_day(r['end'])} kapanışına {_pct(tot)} getiri sağladı "
            f"(BIST100 aynı dönemde {_pct(bist)}).")
    b = []
    avg_w, avg_net = r['avg_stock_w'], r['avg_net']
    hedged = avg_w is not None and avg_net is not None and avg_w - avg_net > 15
    # duruş
    if avg_w is not None:
        if hedged:
            b.append(f"Fon yıl boyunca ortalama {_pct(avg_w, 0)} hisse taşıdı ama vadeli (VİOP) kısa pozisyonlarla net hisse riskini "
                     f"ortalama {_pct(avg_net, 0)}'e indirdi.")
        elif avg_w < 60:
            b.append(f"Fon yıl boyunca ortalama yalnızca {_pct(avg_w, 0)} hisse taşıdı; kalan kısım faiz/para piyasası ağırlıklıydı.")
        elif avg_w > 100.5:
            b.append(f"Fon yıl boyunca ortalama {_pct(avg_w, 0)} hisse taşıdı — fon değerinin üzerinde, yani borçla (kaldıraçlı) pozisyon.")
        else:
            b.append(f"Fon yıl boyunca ortalama {_pct(avg_w, 0)} hisse ağırlığıyla çalıştı.")
    # hisseler
    s = r['stocks']
    tops = ', '.join(f"{x[0]} {_p(x[1])}" for x in r['top'][:5])
    line = f"Hisselerden gelen katkı {_p(s)} puan."
    if tops:
        line += f" En çok kazandıranlar: {tops} puan."
    if r['worst']:
        line += " En çok kaybettirenler: " + ', '.join(f"{x[0]} {_p(x[1])}" for x in r['worst'][:3]) + " puan."
    if r['top'] and s > 0 and r['top'][0][1] > 0.4 * s:
        line += f" Getirinin belirleyicisi {r['top'][0][0]} oldu."
    b.append(line)
    # vadeli
    if abs(r['futures']) >= 0.3:
        parts = ', '.join(f"{u} {_p(v)}" for u, v in sorted(r['fut_by'].items(), key=lambda x: -abs(x[1]))[:3])
        if r['futures'] < 0:
            b.append(f"Vadeli pozisyonlar {_p(r['futures'])} puan götürdü ({parts}): piyasa yükseldikçe kısa (korunma) "
                     f"pozisyonları zarar yazdı — bu, düşüşe karşı alınan sigortanın maliyeti.")
        else:
            b.append(f"Vadeli pozisyonlar {_p(r['futures'])} puan kazandırdı ({parts}).")
    # faiz
    c = r['cash']
    if c >= 2:
        b.append(f"Hisse dışında tutulan kısım (repo, mevduat, para piyasası) faiz getirisiyle yaklaşık {_p(c)} puan katkı yaptı.")
    elif c <= -2:
        b.append(f"Kaldıraç (borçla hisse alımı) için ödenen faiz yaklaşık {_p(c)} puan maliyet yarattı.")
    # kalan
    o = r['other']
    if abs(o) >= 3:
        why = ('ay içi alım-satımların kazancı' if o > 0 else 'ay içi alım-satımların ve masrafların maliyeti')
        line = (f"Kalan {_p(o)} puan ay sonu raporlarıyla açıklanamıyor: {why}, temettüler ve halka arzlar. "
                "(Raporlar portföyün yalnızca ay sonu fotoğrafı.)")
        if abs(o) > max(10, 0.35 * abs(tot)):
            line += " Fon ay içinde portföyünü yoğun değiştiriyor."
        b.append(line)
    # en iyi / en kötü ay
    ms = [m for m in r['monthly'] if m['ret'] is not None]
    if len(ms) >= 3:
        best, worst = max(ms, key=lambda m: m['ret']), min(ms, key=lambda m: m['ret'])
        t = lambda m: (f" ({m['top'][0]} {_p(m['top'][1])} puan)" if m.get('top') else '')  # noqa: E731
        b.append(f"En iyi ay {AYLAR[int(best['m'][5:]) - 1]} {_pct(best['ret'])}{t(best)}; "
                 f"en zayıf ay {AYLAR[int(worst['m'][5:]) - 1]} {_pct(worst['ret'])}{t(worst)}.")
    return {'head': head, 'bullets': b}


def build(only=None, log=print):
    if _ROOT not in sys.path:
        sys.path.insert(0, _ROOT)
    from sqlmodel import Session
    from tefas_backend.database import engine
    import tefas_api
    with Session(engine) as db:
        codes, names, _ = tefas_api.stats_fund_codes(db)
    if only:
        codes = {c for c in codes if c in only} | set(only)
    con = connect()
    tcon = sqlite3.connect(TEFAS_DB, timeout=60)
    syms = {'XU100'}
    q = ','.join('?' * len(codes))
    syms |= {r[0] for r in con.execute(f"SELECT DISTINCT stock FROM kap_holdings WHERE fund_code IN ({q}) AND period >= '{YEAR - 1}-12'",
                                      list(codes))}
    syms |= {r[0] or r[1] for r in con.execute(f"SELECT DISTINCT underlying, contract FROM kap_derivs WHERE fund_code IN ({q}) "
                                               f"AND period >= '{YEAR - 1}-12'", list(codes))}
    t0 = time.time()
    n = refresh_prices(con, syms, log)
    log(f'fiyat: {len(syms)} sembol, {n} güncellendi ({time.time() - t0:.0f} sn)')
    done = compute(con, tcon, codes, names, log)
    log(f'analiz: {done} fon')
    return done


def get(code: str):
    try:
        con = sqlite3.connect(KAP_DB, timeout=10)
        r = con.execute('SELECT data, updated FROM fund_attrib WHERE code=? AND year=?', (code, YEAR)).fetchone()
        con.close()
    except sqlite3.Error:
        return None
    if not r:
        return None
    d = json.loads(r[0])
    d['updated'] = r[1]
    return d


if __name__ == '__main__':
    build(only=set(a.upper() for a in sys.argv[1:]) or None)
