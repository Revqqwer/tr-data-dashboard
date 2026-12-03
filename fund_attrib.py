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
    adj = 'splits'
    if sym.endswith('#D'):                                  # temettü + bölünme düzeltmeli (toplam getiri)
        sym, adj = sym[:-2], 'dividends'
    exch, s = ('FX_IDC', 'USDTRY') if sym == 'USDTRY' else ('BIST', resolve_bist_symbol(sym))
    box = {}
    t = threading.Thread(target=lambda: box.update(r=_fetch_tv_ws(s, exch, n_bars=n_bars, adjustment=adj)), daemon=True)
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

    def mean_in(self, lo, hi):                              # (lo, hi] aralığındaki kapanışların ortalaması
        i, j = bisect.bisect_right(self.d, lo), bisect.bisect_right(self.d, hi)
        return statistics.mean(self.v[i:j]) if j > i else None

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


def _fut_ret(spot: _Series, settle, expiry, b0, b1):
    """
    Vadeli kontratın ay içi getirisi: ay başı uzlaşma fiyatından, ay sonunda vadeye kalan prim kadar yukarıda kabul edilen fiyata.
    Prim (uzlaşma ÷ spot − 1) vadeye kadar doğrusal erir; vadesi bu ay dolan kontratta ay sonu fiyat = spot.
    Fiyat birimi spotla uyuşmuyorsa (endeks/döviz çarpanı) spot getirisine düşer.
    """
    p0, p1 = spot.asof(b0), spot.asof(b1)
    if not p0 or not p1:
        return 0.0
    r_spot = p1 / p0 - 1
    if not settle or not (0.85 < settle / p0 < 1.2) or not expiry:
        return r_spot
    basis = settle / p0 - 1
    try:
        y, m = int(expiry[:4]), int(expiry[5:7])
        exp = datetime.date(y + (m == 12), m % 12 + 1, 1) - datetime.timedelta(days=1)
        d0, d1 = datetime.date.fromisoformat(b0), datetime.date.fromisoformat(b1)
        left = max(0.0, (exp - d1).days / max(1, (exp - d0).days))
    except (ValueError, TypeError):
        return r_spot
    return p1 * (1 + basis * left) / settle - 1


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

    # ay içi brüt giriş / çıkış (TEFAS günlük pay sayısı değişimi × fiyat) ve ortalama büyüklük
    flows = {}
    q = ','.join('?' * len(codes))
    last = {}
    for c, d, p, sh in tcon.execute(f'SELECT code, trade_date, price, shares FROM fund_daily WHERE code IN ({q}) AND price > 0 '
                                    f"AND shares > 0 AND trade_date >= '{YEAR}-01-01' ORDER BY code, trade_date", list(codes)):
        ym = str(d)[:7]
        f = flows.setdefault(c, {}).setdefault(ym, {'in': 0.0, 'out': 0.0, 'aum': []})
        if c in last:
            dsh = sh - last[c]
            if dsh > 0:
                f['in'] += dsh * p
            else:
                f['out'] -= dsh * p
        f['aum'].append(sh * p)
        last[c] = sh
    done = 0
    for code in sorted(codes):
        try:
            res = _fund(con, code, names.get(code) or code, navs.get(code), reps.get(code, {}), months, mm_ret, bist, px,
                        flows.get(code, {}))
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


def _fund(con, code, name, nav, reps, months, mm_ret, bist, px, flows=None):
    flows = flows or {}

    def fl(ym):
        f = flows.get(ym)
        if not f or not f['aum']:
            return None
        return {'in': f['in'], 'out': f['out'], 'aum': statistics.mean(f['aum'])}
    if nav is None or not nav.d or not months:
        return None
    periods = sorted(reps)
    while months and not any(p <= months[0][0] for p in periods):      # yıl içinde açılan fon: fiyatı yatay, raporu yok
        va, vb = nav.after(months[0][1]), nav.after(months[0][2])
        if va and vb and abs(vb / va - 1) > 0.001:
            break
        months = months[1:]
    if not months:
        return None
    v0 = nav.after(months[0][1])
    if not v0:
        return None
    stock_pts, fut_pts = {}, {}
    cash_pts = resid_pts = carry_pts = 0.0
    names = {}
    monthly, notes, no_rep = [], [], []
    w_hist, net_hist, missing_w = [], [], 0.0
    for ym, b0, b1 in months:
        va, vb = nav.after(b0), nav.after(b1)
        if not va or not vb:
            continue
        rf = vb / va - 1
        k = va / v0 * 100                                   # puan çarpanı
        prior = [p for p in periods if p < ym]
        per = prior[-1] if prior else (ym if ym in reps else None)
        y_, m_ = int(ym[:4]), int(ym[5:])
        prev_ym = f'{y_ - 1}-12' if m_ == 1 else f'{y_}-{m_ - 1:02d}'
        stale = per if (prior and per < prev_ym) else None        # önceki ay sonu raporu henüz yok → eski portföy
        if per is None:
            monthly.append({'m': ym, 'ret': rf * 100, 'per': None, 'top': None, 'resid': rf * k, 'flow': fl(ym), 'to': b1,
                            'bist': (bist.asof(b1) / bist.asof(b0) - 1) * 100})
            no_rep.append(ym)
            resid_pts += rf * k
            continue
        if not prior:
            notes.append(f'{AYLAR[int(ym[5:]) - 1]} için ay sonu portföyü kullanıldı (önceki rapor yok)')
        hold = con.execute('SELECT stock, name, weight_pct, value, lots, avg_cost FROM kap_holdings WHERE fund_code=? AND period=?',
                           (code, per)).fetchall()
        rep = reps[per]
        fv = rep['fund_value'] or (sum(h['value'] or 0 for h in hold) / (rep['stock_pct'] / 100)
                                   if rep['stock_pct'] and rep['stock_pct'] > 1 else None)
        w_sum, c_sum, top = 0.0, 0.0, None
        contrib = []
        for h in hold:
            w = (h['weight_pct'] or 0) / 100
            if w <= 0:
                continue
            w_sum += w
            names.setdefault(h['stock'], h['name'])
            r = _ret(px(h['stock'] + '#D'), b0, b1)
            if r is None:
                r = _ret(px(h['stock']), b0, b1)
            if r is None:
                missing_w += w
                continue
            c = w * r
            c_sum += c
            stock_pts[h['stock']] = stock_pts.get(h['stock'], 0) + c * k
            contrib.append((h['stock'], c * 100, r * 100))
        c_st = c_sum
        fut_net = m_carry = 0.0
        hedge = {}                                              # dayanak -> [fon %'si (işaretli), puan]
        if fv:
            for d in con.execute('SELECT underlying, contract, side, notional, settle, expiry FROM kap_derivs '
                                 'WHERE fund_code=? AND period=?', (code, per)):
                sg = -1 if d['side'] == 'short' else (1 if d['side'] == 'long' else 0)
                u = d['underlying'] or d['contract']
                f = sg * (d['notional'] or 0) / fv
                if not f:
                    continue
                if u != 'USDTRY':
                    fut_net += f
                hd = hedge.setdefault(u, [0.0, 0.0])
                hd[0] += f * 100
                ser = px(u)
                r = _ret(ser, b0, b1)
                if r is None:
                    continue
                hd[1] += f * r * 100
                rf_ = _fut_ret(ser, d['settle'], d['expiry'], b0, b1)
                c_sum += f * rf_
                fut_pts[u] = fut_pts.get(u, 0) + f * r * k
                carry_pts += f * (rf_ - r) * k
                m_carry += f * (rf_ - r)
        cash_w = 1 - w_sum
        c_cash = cash_w * mm_ret.get(ym, 0)
        cash_pts += c_cash * k
        resid_pts += (rf - c_sum - c_cash) * k
        w_hist.append(w_sum * 100)
        net_hist.append((w_sum + fut_net) * 100)
        contrib.sort(key=lambda x: -x[1])
        top = contrib[0][:2] if contrib else None
        monthly.append({'m': ym, 'ret': rf * 100, 'per': per, 'top': top, 'resid': (rf - c_sum - c_cash) * k, 'carry': m_carry * k,
                        'w': w_sum * 100, 'net': (w_sum + fut_net) * 100,
                        'flow': fl(ym), 'stale': stale, 'to': b1,
                        'parts': {'hisse': round(c_st * 100, 2), 'vadeli': round((c_sum - c_st - m_carry) * 100, 2),
                                  'prim': round(m_carry * 100, 2), 'faiz': round(c_cash * 100, 2),
                                  'diger': round((rf - c_sum - c_cash) * 100, 2)},
                        'hedge': [[u, round(v[0], 1), round(v[1], 2)] for u, v in
                                  sorted(hedge.items(), key=lambda x: -abs(x[1][0])) if abs(v[0]) >= 0.5][:6],
                        'bist': (bist.asof(b1) / bist.asof(b0) - 1) * 100,
                        'best': [x for x in contrib if x[1] >= 0.3][:3],
                        'worst': [x for x in contrib[::-1] if x[1] <= -0.3][:2],
                        'trades': _trades(con, code, per if prior else None, ym if ym in reps else None, b0, b1, px, fv, reps)})
    total = ((nav.after(months[-1][2]) or nav.v[-1]) / v0 - 1) * 100
    b_tot = (bist.asof(months[-1][2]) / bist.asof(months[0][1]) - 1) * 100
    st = sorted(stock_pts.items(), key=lambda x: -x[1])
    res = {
        'code': code, 'name': name, 'start': months[0][1], 'end': months[-1][2],
        'total': total, 'bist': b_tot,
        'stocks': sum(stock_pts.values()), 'futures': sum(fut_pts.values()), 'carry': carry_pts, 'cash': cash_pts,
        'other': resid_pts,
        'fut_by': fut_pts,
        'top': [[s, v, names.get(s)] for s, v in st[:6] if v > 0],
        'worst': [[s, v, names.get(s)] for s, v in st[::-1][:4] if v < 0],
        'avg_stock_w': statistics.mean(w_hist) if w_hist else None,
        'avg_net': statistics.mean(net_hist) if net_hist else None,
        'monthly': [{k2: x.get(k2) for k2 in ('m', 'ret', 'bist', 'top', 'best', 'worst', 'trades', 'resid', 'w', 'net', 'flow', 'carry', 'parts', 'hedge', 'stale', 'to')}
                    for x in monthly],
        'reports': sorted({x['per'] for x in monthly if x['per']} | {x['m'] for x in monthly if x['m'] in reps}),
        'notes': sorted(set(notes)) + ([f"{_span(no_rep)} için KAP raporu yok"] if no_rep else []),
        'missing_w': missing_w,
    }
    res['text'] = _text(res)
    return res


def _trades(con, code, p0, p1, b0, b1, px, fv, reps):
    """
    İki ay sonu raporu arasındaki lot değişimleri → alım/satım. Alış fiyatı: raporun maliyet sütunu (yoksa ay ortalaması);
    satış fiyatı raporda yok → ayın ortalama kapanışı (tahmini). Fon değerinin %0,5'inden küçük işlemler atlanır.
    """
    if not p0 or not p1:
        return None
    q = 'SELECT stock, lots, avg_cost, value FROM kap_holdings WHERE fund_code=? AND period=?'
    a = {r['stock']: r for r in con.execute(q, (code, p0))}
    b = {r['stock']: r for r in con.execute(q, (code, p1))}
    size = reps[p1]['fund_value'] or fv
    if not size:
        return None
    out = []
    for st in set(a) | set(b):
        l0 = (a[st]['lots'] if st in a else 0) or 0
        l1 = (b[st]['lots'] if st in b else 0) or 0
        dl = l1 - l0
        if abs(dl) < 1e-9 or (l0 and abs(dl) / l0 < 0.10):
            continue
        avg = px(st).mean_in(b0, b1)
        if not avg:
            continue
        tl = abs(dl) * avg
        if tl / size < 0.005:
            continue
        if dl > 0:
            kind = 'buy' if not l0 else 'add'
            price = None
            if st in b and b[st]['avg_cost']:
                c1 = b[st]['avg_cost']
                c0 = (a[st]['avg_cost'] or 0) if st in a else 0
                price = (c1 * l1 - c0 * l0) / dl if l0 and c0 else c1        # yeni alınan lotların maliyeti
                if not (0.5 * avg < price < 2 * avg):
                    price = None
            out.append({'s': st, 'k': kind, 'lots': dl, 'px': price or avg, 'est': price is None,
                        'pct': tl / size * 100})
        else:
            kind = 'sell' if not l1 else 'cut'
            cost = a[st]['avg_cost'] if st in a else None
            ser = px(st)
            lo, hi = (min(ser.v), max(ser.v)) if ser.v else (0, 0)
            if cost and not (0.7 * lo <= cost <= 1.3 * hi):     # maliyet bölünme/bedelsiz öncesi fiyatla → kâr hesaplanamaz
                cost = None
            out.append({'s': st, 'k': kind, 'lots': dl, 'px': avg, 'est': True, 'cost': cost,
                        'pnl': (avg / cost - 1) * 100 if cost else None,
                        'pct': tl / size * 100})
    out.sort(key=lambda x: -x['pct'])
    return out[:8]


def _span(ms):
    if not ms:
        return ''
    a, b = AYLAR[int(ms[0][5:]) - 1], AYLAR[int(ms[-1][5:]) - 1]
    return a if a == b else f'{a}–{b}'


def _tl(v):
    return (f'{v:,.2f}' if v < 100 else f'{v:,.1f}' if v < 1000 else f'{v:,.0f}').replace(',', 'X').replace('.', ',').replace('X', '.')


def _p(v, d=1):
    return ('+' if v >= 0 else '−') + f'{abs(v):.{d}f}'.replace('.', ',')


def _pct(v, d=1):
    return ('%' if v >= 0 else '−%') + f'{abs(v):.{d}f}'.replace('.', ',')


def _day(s):
    d = datetime.date.fromisoformat(s)
    return f'{d.day} {AYLAR[d.month - 1]}'


_LOC = ['ta', 'ta', 'ta', 'da', 'ta', 'da', 'da', 'ta', 'de', 'de', 'da', 'ta']


def _ay(ym):
    return AYLAR[int(ym[5:]) - 1]


def _mn(v):                                              # milyon TL, kısa
    return (f'{v / 1e9:.1f} mr' if v >= 1e9 else f'{v / 1e6:.0f} mn').replace('.', ',')


def _trade_short(x):
    fx = ('~' if x['est'] else '') + _tl(x['px'])
    if x['k'] in ('buy', 'add'):
        return f"{x['s']} {'aldı' if x['k'] == 'buy' else 'ekledi'} ({fx})"
    pn = f", {'kâr' if x['pnl'] >= 0 else 'zarar'} %{abs(x['pnl']):.0f}" if x.get('pnl') is not None else ''
    return f"{x['s']} {'sattı' if x['k'] == 'sell' else 'azalttı'} ({fx}{pn})"


def _month_text(m) -> str:
    """Tek satır: getiri · neden · en büyük işlemler."""
    t = f"{_ay(m['m'])} {_pct(m['ret'])} (BIST {_pct(m['bist'])}"
    if m.get('net') is not None:
        t += f", net hisse riski {_pct(m['net'], 0)}"
        if m.get('w') is not None and m['w'] - m['net'] > 15:
            t += f" / hisse {_pct(m['w'], 0)}"
    t += ')'
    why = []
    if m.get('best'):
        why.append(', '.join(f"{x[0]} {_p(x[1])}" for x in m['best'][:2]))
    if m.get('worst'):
        why.append(', '.join(f"{x[0]} {_p(x[1])}" for x in m['worst'][:1]))
    if m.get('carry') and abs(m['carry']) >= 1:
        why.append(f"vadeli primi {_p(m['carry'])}")
    if m.get('resid') is not None and abs(m['resid']) >= 2 and abs(m['resid']) >= 0.5 * abs(m['ret']):
        why.append(f"ay içi al-sat {_p(m['resid'])}")
    if why:
        t += ': ' + ' · '.join(why)
    if m.get('trades'):
        t += ' — ' + '; '.join(_trade_short(x) for x in m['trades'][:2])
    f = m.get('flow')
    if f and f['aum'] and (f['in'] + f['out']) > f['aum']:
        t += f" — giriş {_mn(f['in'])}, çıkış {_mn(f['out'])} TL"
    return t + '.'


def _text(r) -> dict:
    """Kısa: başlık + 'Nereden kazandı' (puan sırası) + 'Ne yaptı' (duruş, akış, büyük işlemler)."""
    tot = r['total']
    head = f"{_pct(tot)} getiri (BIST100 {_pct(r['bist'])}), {_day(r['start'])} → {_day(r['end'])}."
    ms = [m for m in r['monthly']]
    # Nereden
    src = []
    top_s = ', '.join(x[0] for x in r['top'][:3])
    bad_s = ', '.join(x[0] for x in r['worst'][:2])
    hs = f"Hisseler {_p(r['stocks'])} puan"
    if top_s:
        hs += f" (kazandıran: {top_s}" + (f"; kaybettiren: {bad_s})" if bad_s else ')')
    src.append((abs(r['stocks']), hs))
    if abs(r['futures']) >= 0.5:
        src.append((abs(r['futures']), f"Vadeli (VİOP) {_p(r['futures'])} puan"
                    + (' — yükselişte korunma maliyeti' if r['futures'] < 0 else '')))
    if abs(r.get('carry') or 0) >= 0.5:
        src.append((abs(r['carry']), f"Vadeli primi (hisse al + vadeli sat arbitrajı) {_p(r['carry'])} puan"))
    if abs(r['cash']) >= 0.5:
        src.append((abs(r['cash']), f"Faiz/nakit {_p(r['cash'])} puan" if r['cash'] > 0
                    else f"Borçlanma faizi {_p(r['cash'])} puan"))
    if abs(r['other']) >= 1:
        big = sorted([m for m in ms if m.get('resid') is not None], key=lambda m: -abs(m['resid']))[:3]
        big = [m for m in big if abs(m['resid']) >= 2]
        src.append((abs(r['other']), f"Ay içi al-sat (raporlara yansımayan) {_p(r['other'])} puan"
                    + (' — ' + ', '.join(f"{_ay(m['m'])} {_p(m['resid'])}" for m in big) if big else '')))
    src.sort(key=lambda x: -x[0])
    # Ne yaptı
    did = []
    w, net = r['avg_stock_w'], r['avg_net']
    if w is not None:
        if net is not None and w - net > 15:
            did.append(f"Hisse aldı ama aynı anda vadeli açığa satarak riski düşürdü: ortalama %{w:.0f} hisse, net risk %{net:.0f}"
                       + (' (piyasaya neredeyse kapalı).' if abs(net) < 30 else '.'))
        elif w > 100.5:
            did.append(f"Borçla hisse aldı: ortalama %{w:.0f} hisse (fon değerinin üstünde).")
        elif w < 60:
            did.append(f"Temkinli: ortalama yalnızca %{w:.0f} hisse, gerisi faizde.")
        else:
            did.append(f"Klasik hisse fonu: ortalama %{w:.0f} hisse.")
    sh = {}
    for m in ms:
        if m.get('stale'):
            continue
        for u, wpct, _c in (m.get('hedge') or []):
            if wpct <= -1:
                sh.setdefault(u, []).append((m['m'], wpct))
    if sh:
        top = sorted(sh.items(), key=lambda x: sum(w for _, w in x[1]))[:4]
        did.append('Açığa sattığı (VİOP): ' + '; '.join(
            f"{u} {_span([a for a, _ in v])} (en çok {_pct(min(w for _, w in v), 0)})" for u, v in top) + '.')
    heavy = [m for m in ms if m.get('flow') and m['flow']['aum'] and (m['flow']['in'] + m['flow']['out']) > m['flow']['aum']]
    if heavy:
        m = max(heavy, key=lambda m: (m['flow']['in'] + m['flow']['out']) / m['flow']['aum'])
        did.append(f"Yoğun para giriş-çıkışı: ör. {_ay(m['m'])}'{_LOC[int(m['m'][5:]) - 1]} {_mn(m['flow']['in'])} TL giriş, {_mn(m['flow']['out'])} TL çıkış "
                   f"(fon ~{_mn(m['flow']['aum'])} TL).")
    trades = [(m['m'], x) for m in ms for x in (m.get('trades') or [])]
    trades.sort(key=lambda t: -t[1]['pct'])
    if trades:
        did.append('En büyük işlemler: ' + '; '.join(f"{_ay(mm)}: {_trade_short(x)}" for mm, x in trades[:3]) + '.')
    return {'head': head, 'src': [x[1] for x in src], 'did': did, 'bullets': [],
            'months': [_month_text(m) for m in ms]}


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
    stocks = {r[0] for r in con.execute(f"SELECT DISTINCT stock FROM kap_holdings WHERE fund_code IN ({q}) AND period >= '{YEAR - 1}-12'",
                                        list(codes))}
    syms |= stocks | {s + '#D' for s in stocks}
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
