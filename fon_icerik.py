# -*- coding: utf-8 -*-
"""
Fon İçerikleri sayfası için sorgular (data/kap_fund_holdings.db — kap_funds.py'nin doldurduğu KAP verisi).

Aylık değişim hesabı yalnızca HER İKİ dönemde de raporu olan fonlar üzerinden yapılır
(raporu eksik fon, "sattı" ya da "aldı" gibi görünmesin diye).
"""
import os
import sqlite3
import re
import statistics
import threading
import functools

try:
    from kap_funds import classify
except Exception:                                    # noqa: BLE001
    def classify(name):
        return 'Diğer'

_ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_ROOT, 'data', 'kap_fund_holdings.db')


_FUT_CODES = {'KISA', 'UZUN'}
_OUTLIER = (0.4, 2.5)                                # ima edilen fiyat / ortanca bu aralık dışındaysa satır bozuk sayılır


def _canonical_isins(rows) -> dict:
    """{hisse: asıl ISIN} — satırların en az yarısında geçen (≥3 kez) ISIN."""
    from collections import Counter
    cnt = {}
    for r in rows:
        if r[6]:
            cnt.setdefault(r[2], Counter())[r[6]] += 1
    out = {}
    for st, c in cnt.items():
        top = c.most_common(2)
        isin, n = top[0]
        if n >= 3 and (len(top) == 1 or n >= 2 * top[1][1]):   # açık ara en sık ISIN
            out[st] = isin
    return out


def _isin_owner(rows) -> dict:
    """{TRY… ISIN (fon payı): onu taşıyan asıl kod} — aynı ISIN birden çok koda yazılmışsa açık ara en sık kod.
    'TEB … ALTIN FONU' gibi ad satırları yüzünden bir fon payı ALTIN/GMSTR koduna yazılabiliyor."""
    from collections import Counter
    cnt = {}
    for r in rows:
        if r[6] and r[6].startswith('TRY'):
            cnt.setdefault(r[6], Counter())[r[2]] += 1
    out = {}
    for isin, c in cnt.items():
        top = c.most_common(2)
        if len(top) > 1 and top[0][1] >= 2 * top[1][1]:
            out[isin] = top[0][0]
    return out


def _misfiled(st, isin, canon, owner) -> bool:
    """Satır başka bir fonun payı mı (ad satırındaki kelime yüzünden yanlış koda yazılmış)?"""
    if not isin or not isin.startswith('TRY'):
        return False
    if canon.get(st) and canon[st] != isin:
        return True
    return bool(owner.get(isin)) and owner[isin] != st


_MEMO, _MEMO_LOCK = {}, threading.Lock()


def _db_stamp():
    """Veri değişince önbellek düşsün: fon DB'si + TEFAS DB'sinin değişme zamanı."""
    st = []
    for pth in (DB_PATH, os.path.join(_ROOT, 'data', 'tefas.db')):
        try:
            st.append(os.path.getmtime(pth))
        except OSError:
            st.append(0)
    return tuple(st)


def _memo(fn):
    """Web isteklerinde ağır hesaplar (tüm satırları temizleme, ortanca fiyatlar) her seferinde yeniden yapılıp
    sunucu işçilerini dakikalarca meşgul etmesin: sonuç, veri değişene kadar bellekte tutulur. Aynı anda gelen
    aynı istekler tek hesap bekler."""
    @functools.wraps(fn)
    def wrap(*a, **k):
        key = (fn.__name__, a, tuple(sorted(k.items())))
        stamp = _db_stamp()
        with _MEMO_LOCK:
            hit = _MEMO.get(key)
            if hit and hit[0] == stamp and 'v' in hit[2]:
                return hit[2]['v']
            if not hit or hit[0] != stamp:
                hit = (stamp, threading.Lock(), {})
                _MEMO[key] = hit
                if len(_MEMO) > 400:
                    for old in list(_MEMO)[:100]:
                        _MEMO.pop(old, None)
        with hit[1]:
            if 'v' not in hit[2]:
                hit[2]['v'] = fn(*a, **k)
            return hit[2]['v']
    return wrap


_CLEAN = {}


def _clean_holdings(con):
    """Önbellekli: veri değişmedikçe tekrar hesaplanmaz (bkz. _clean_holdings_raw)."""
    stamp = _db_stamp()
    with _MEMO_LOCK:
        c = _CLEAN.get('v')
        if c and c[0] == stamp:
            _clean_holdings.raw, _clean_holdings.misfiled = c[2], c[3]
            return c[1]
    H, PX = _clean_holdings_raw(con)
    with _MEMO_LOCK:
        _CLEAN['v'] = (stamp, (H, PX), _clean_holdings_raw.raw, _clean_holdings_raw.misfiled)
    _clean_holdings.raw, _clean_holdings.misfiled = _clean_holdings_raw.raw, _clean_holdings_raw.misfiled
    return H, PX


def _clean_holdings_raw(con):
    """KAP satırlarını hesaba uygun hale getirir:
    - vadeli işlem (TÜREV 'Kısa/Uzun') satırları hisse sanılmasın diye atılır,
    - bir hissenin o dönemki fonlar arası ORTANCA fiyatı (değer/lot) hesaplanır,
    - ima ettiği fiyat ortancadan çok sapan satırda (lot sütunu yanlış okunmuş) lot = değer / ortanca yapılır.
    Döner: H {(fon, dönem): {hisse: lot}}, PX {hisse: [(dönem, ortanca fiyat), ... eskiden yeniye]}"""
    raw, vals = [], {}
    rows = con.execute('SELECT fund_code, period, stock, lots, value, name, isin FROM kap_holdings WHERE lots>0').fetchall()
    canon, owner = _canonical_isins(rows), _isin_owner(rows)
    _clean_holdings_raw.misfiled = lambda st, isin: _misfiled(st, isin, canon, owner)
    for fc, per, st, l, v, nm, isin in rows:
        if st in _FUT_CODES or 'VADEL' in (nm or '').upper():
            continue
        if _misfiled(st, isin, canon, owner):
            continue                                 # başka bir fonun payı, ad satırındaki kelime yüzünden bu koda yazılmış
        raw.append((fc, per, st, l, v))
        if v and v > 0:
            vals.setdefault((per, st), []).append(v / l)
    med = {k: statistics.median(x) for k, x in vals.items()}
    def mnum(per):
        return int(per[:4]) * 12 + int(per[5:])

    good = {}                                        # {(hisse, ay no): ortanca} — en az 3 satırlı aylar
    for (per, st), x in vals.items():
        if len(x) >= 3:
            good[(st, mnum(per))] = med[(per, st)]

    def ref(per, st):
        """O ayın ortancası (≥3 satır). Satır azsa: önceki VE sonraki ayın ortancası varsa ve birbirine yakınsa
        (fiyat durağan, ≤1,5 kat) onların ortalaması; yoksa None (satıra dokunulmaz — fiyatı bir ayda katlanan
        hissede doğru satır 'bozuk' sanılmasın)."""
        t = mnum(per)
        if (st, t) in good:
            return good[(st, t)]
        a, b = good.get((st, t - 1)), good.get((st, t + 1))
        if a and b and max(a, b) / min(a, b) <= 1.5:
            return (a * b) ** 0.5
        return None

    H, R = {}, {}                                    # R {(fon, dönem): {hisse: [ham lot, değer, düzeltildi mi]}}
    for fc, per, st, l, v in raw:
        lr, fixed = l, False
        m = ref(per, st)
        if m and v and v > 0 and not (_OUTLIER[0] < (v / l) / m < _OUTLIER[1]):
            l, fixed = v / m, True
        d = H.setdefault((fc, per), {})
        d[st] = d.get(st, 0.0) + l
        x = R.setdefault((fc, per), {}).setdefault(st, [0.0, 0.0, False])
        x[0] += lr; x[1] += v or 0.0; x[2] = x[2] or fixed
    _clean_holdings_raw.raw = R
    PX = {}
    for (per, st), m in sorted(med.items()):
        PX.setdefault(st, []).append((per, m, len(vals[(per, st)])))
    return H, PX


def _price_at(PX, st, per):
    """Hissenin seçili döneme en yakın (≤) ortanca fiyatı. O ayda 3'ten az satır varsa ortanca tek bir bozuk
    satırla kayabilir: 2 ay içindeki en yakın güvenilir (≥3 satır) aya düşülür; o da yoksa mevcut değer."""
    cand = [x for x in PX.get(st, ()) if x[0] <= per]
    if not cand:
        return None
    if cand[-1][2] >= 3:
        return cand[-1][1]
    lo = _month_add(per, -2)
    good = [x for x in cand if x[2] >= 3 and x[0] >= lo]
    return good[-1][1] if good else cand[-1][1]


def _halted_funds(per: str) -> set:
    """Seçili ay sonunda TEFAS'ta işlemleri durmuş fonlar (fiyat ya da büyüklük 0 — ör. Tera krizi sonrası THF).
    Son raporları aylar önceye takılı kalır; o eski hareket her ay 'en çok alınan' olarak tekrar görünmesin."""
    if not os.path.exists(TEFAS_DB):
        return set()
    try:
        t = sqlite3.connect(f'file:{TEFAS_DB}?mode=ro', uri=True, timeout=30)
        last = t.execute('SELECT MAX(trade_date) FROM fund_daily WHERE trade_date <= ?', (per + '-31',)).fetchone()[0]
        out = {r[0] for r in t.execute('SELECT code FROM fund_daily WHERE trade_date=? AND (price<=0 OR aum<=0)', (last,))} if last else set()
        t.close()
        return out
    except sqlite3.Error:
        return set()


def _pair_lots(H, R, PX, fc, ap, pp):
    """Bir fonun iki raporu arasında hisse başına (bu lot, önceki lot) — temizlenmiş lotlarla.
    Raporlardan biri boşsa (okunamamış) None: her şey 'yeni alım' / 'çıkış' görünmesin."""
    c, p_ = H.get((fc, ap), {}), H.get((fc, pp), {})
    if not c or not p_:
        return None
    rc, rp = R.get((fc, ap), {}), R.get((fc, pp), {})
    out = {}
    for st in set(c) | set(p_):
        a, b = c.get(st, 0.0), p_.get(st, 0.0)
        ra, rb = rc.get(st), rp.get(st)
        if ra and rb and ra[0] > 0 and rb[0] > 0 and ra[1] > 0 and rb[1] > 0:
            k = (ra[1] / ra[0]) / (rb[1] / rb[0])        # iki raporun ima ettiği fiyatların oranı
            if _OUTLIER[0] < k < _OUTLIER[1]:
                if ra[2] != rb[2]:
                    # aynı (tuhaf) birim: biri düzeltildiyse öteki de aynı katsayıyla — sahte alım/satım çıkmasın
                    if ra[2]:
                        b = rb[0] * (a / ra[0])
                    else:
                        a = ra[0] * (b / rb[0])
            else:
                # fonun kendi iki raporu birbirini tutmuyor (lot sütunu bir ayda kaymış): lot yerine değerden
                pa, pb = _price_at(PX, st, ap), _price_at(PX, st, pp)
                if pa and pb:
                    a, b = ra[1] / pa, rb[1] / pb
        out[st] = (a, b)
    return out


def _aggregate_moves(con, pairs, per, limit, qq):
    """pairs {fon: (bu rapor dönemi, önceki rapor dönemi)} → en çok alınan/satılan listeleri."""
    H, PX = _clean_holdings(con)
    R = _clean_holdings.raw
    names = _stock_names(con)
    agg = {}
    halted = _halted_funds(per)
    for fc, (ap, pp) in pairs.items():
        if fc in halted:
            continue
        pl = _pair_lots(H, R, PX, fc, ap, pp)
        if not pl:
            continue
        for st, (a, b) in pl.items():
            x = agg.setdefault(st, [0.0, 0.0, 0, 0, 0, 0, 0])   # cur, prev, new, up, down, exit, hold
            x[0] += a; x[1] += b
            if a > b and b == 0: x[2] += 1
            elif a > b: x[3] += 1
            elif a < b and a > 0: x[4] += 1
            elif a == 0 and b > 0: x[5] += 1
            if a > 0: x[6] += 1
    out = []
    for st, (cl, pl, nn, nu, nd, ne, nh) in agg.items():
        if qq and qq not in st and qq not in (names.get(st) or '').upper():
            continue
        px = _price_at(PX, st, per)
        if not px:
            continue
        d = cl - pl
        out.append({'code': st, 'name': names.get(st), 'cur_lots': cl, 'prev_lots': pl, 'd_lots': d, 'd_tl': d * px, 'price': px,
                    'n_new': nn, 'n_up': nu, 'n_down': nd, 'n_exit': ne, 'n_hold': nh})
    bought = sorted([x for x in out if x['d_tl'] > 0], key=lambda x: -x['d_tl'])[:limit]
    sold = sorted([x for x in out if x['d_tl'] < 0], key=lambda x: x['d_tl'])[:limit]
    return {'total_buy': sum(x['d_tl'] for x in out if x['d_tl'] > 0), 'total_sell': sum(x['d_tl'] for x in out if x['d_tl'] < 0),
            'bought': bought, 'sold': sold}


_JUNK_NAME = re.compile(r'V[İI]OP|TEM[İI]NAT|\bTEM\.|LBMA|XAU|XAG|KAYD[İI]|\(GR\)|^\W', re.I)
_NAME_FIX = {'ALTIN': 'Darphane Altın Sertifikası', 'ISGLK': 'İş Portföy Altın Katılım Borsa Yatırım Fonu'}
_NAME_CACHE = {'key': None, 'map': {}}


def _stock_names(con) -> dict:
    """{hisse: şirket adı} — raporlardaki ad alanları kirli olabiliyor (VİOP teminat satırı '_VIOP Tem.',
    fiziki altın 'LBMA 995 …', fon payı adları). Temiz adlar arasından en az 2 raporda geçen en uzunu seçilir."""
    from collections import Counter
    key = con.execute('SELECT COUNT(*), MAX(rowid) FROM kap_holdings').fetchone()
    key = tuple(key)
    if _NAME_CACHE['key'] == key:
        return _NAME_CACHE['map']
    cnt = {}
    for st, nm in con.execute('SELECT stock, name FROM kap_holdings WHERE name IS NOT NULL AND name != ""'):
        nm = ' '.join(nm.split())
        if len(nm) < 3 or nm.upper() == st or _JUNK_NAME.search(nm) or sum(ch.isdigit() for ch in nm) > 3:
            continue
        cnt.setdefault(st, Counter())[nm] += 1
    def score(x):                                    # bozuk karaktersiz > en az 2 raporda geçen > en uzun (ad parçaları kısa gelir)
        nm, n = x
        return (not any(ch in nm for ch in '\ufffd\ufffe'), n >= 2, len(nm))
    out = {st: max(c.items(), key=score)[0] for st, c in cnt.items()}
    # fon sepeti fonlarının taşıdığı diğer fonlar (IDL, CPU, MPF, GMSTR…): raporlarda adı 'AKTİF', 'QNB' gibi
    # kırpık geliyor — kod bir fonsa KAP'taki tam fon adı
    for code, fname in con.execute('SELECT code, name FROM kap_funds WHERE name IS NOT NULL'):
        if code in cnt or code in out:
            cur = out.get(code) or ''
            if len(cur) < 20 or 'PORTF' in cur.upper():
                out[code] = ' '.join(fname.split())
    out.update(_NAME_FIX)
    _NAME_CACHE.update(key=key, map=out)
    return out


def _con():
    if not os.path.exists(DB_PATH):
        return None
    con = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def _class_map(con) -> dict:
    """{fon kodu: klasman} — fon adından hesaplanır (DB şemasından bağımsız)."""
    return {r['code']: classify(r['name']) for r in con.execute('SELECT code, name FROM kap_funds')}


def _month_add(period: str, delta: int) -> str:
    y, m = int(period[:4]), int(period[5:])
    t = y * 12 + (m - 1) + delta
    return f'{t // 12}-{t % 12 + 1:02d}'


def _asof(con, per: str, max_age_months: int = 12) -> dict:
    """{fon: seçili dönem itibarıyla en son rapor dönemi} (en fazla max_age_months eski)."""
    lo = _month_add(per, -(max_age_months - 1))
    return {r[0]: r[1] for r in con.execute(
        'SELECT fund_code, MAX(period) FROM kap_reports WHERE period<=? AND period>=? GROUP BY fund_code', (per, lo))}


def _prev_reports(con) -> dict:
    """{fon: [dönemler, yeniden eskiye]}"""
    out = {}
    for r in con.execute('SELECT fund_code, period FROM kap_reports ORDER BY period DESC'):
        out.setdefault(r[0], []).append(r[1])
    return out


def _prev_of(plist, period):
    for p in plist:
        if p < period:
            return p
    return None


def _stock_detail_asof(code, period):
    con = _con()
    if not con:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        if not per:
            return {'empty': True}
        asof = _asof(con, per)
        plist = _prev_reports(con)
        names = {r['code']: r['name'] for r in con.execute('SELECT code, name FROM kap_funds')}
        rows = con.execute('SELECT fund_code, period, lots, value, weight_pct, avg_cost FROM kap_holdings WHERE stock=?', (code,)).fetchall()
        by = {}
        for r in rows:
            by.setdefault((r['fund_code'], r['period']), r)
        funds, exited = [], []
        for fc, ap in asof.items():
            cur = by.get((fc, ap))
            pp = _prev_of(plist.get(fc, []), ap)
            prv = by.get((fc, pp)) if pp else None
            if ap != per:                    # eski rapor: pozisyon gösterilir ama 'bu ayki değişim' sayılmaz
                pp, prv = None, None
            if cur:
                pl = prv['lots'] if prv else 0
                funds.append({'fund': fc, 'name': names.get(fc), 'fclass': classify(names.get(fc)), 'weight': cur['weight_pct'],
                              'lots': cur['lots'], 'value': cur['value'], 'avg_cost': cur['avg_cost'], 'rperiod': ap, 'prev_rperiod': pp,
                              'prev_lots': pl if pp else None, 'delta_lots': (cur['lots'] - pl) if pp else None,
                              'status': None if not pp else ('new' if not pl else ('up' if cur['lots'] > pl else ('down' if cur['lots'] < pl else 'same')))})
            elif prv:
                exited.append({'fund': fc, 'name': names.get(fc), 'fclass': classify(names.get(fc)), 'prev_lots': prv['lots'],
                               'prev_value': prv['value'], 'prev_weight': prv['weight_pct'], 'rperiod': ap})
        funds.sort(key=lambda f: -(f['value'] or 0))
        series = [dict(r) for r in con.execute(
            'SELECT period, COUNT(*) funds, SUM(lots) lots, SUM(value) value FROM kap_holdings WHERE stock=? GROUP BY period ORDER BY period', (code,))]
        nm = (_stock_names(con).get(code),)
        return {'empty': False, 'scope': 'asof', 'code': code, 'name': nm[0] if nm else None, 'period': per, 'prev': None,
                'periods': periods, 'funds': funds, 'exited': exited, 'series': series}
    finally:
        con.close()


def _top_moves_asof(period, limit, cls, q):
    """Her fonun seçili dönem itibarıyla SON raporu ile bir önceki raporu arasındaki lot değişimi (aylık + seyrek raporlayanlar)."""
    con = _con()
    if not con:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        if not per:
            return {'empty': True, 'periods': periods}
        asof = _asof(con, per)
        plist = _prev_reports(con)
        cmap = _class_map(con) if cls else {}
        pairs = {}
        for fc, ap in asof.items():
            if ap != per:                    # hareket = seçili ayın raporu; son raporu eski olan fonun
                continue                     # Temmuz/Ağustos hareketi Kasım listesine girmesin
            if cls and cmap.get(fc, 'Diğer') != cls:
                continue
            pp = _prev_of(plist.get(fc, []), ap)
            if pp:
                pairs[fc] = (ap, pp)
        if not pairs:
            return {'empty': True, 'periods': periods}
        qq = (q or '').strip().upper()
        res = _aggregate_moves(con, pairs, per, limit, qq)
        stale = sum(1 for fc, (ap, pp) in pairs.items() if pp != _month_add(per, -1))   # önceki raporu bir önceki ay olmayan
        return {'empty': False, 'scope': 'asof', 'period': per, 'prev': None, 'periods': periods, 'comparable_funds': len(pairs),
                'stale_funds': stale, 'cls': cls, 'q': qq, **res}
    finally:
        con.close()



def _class_funds_asof(cls, period):
    con = _con()
    if not con or not cls:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        cmap = _class_map(con)
        total = skipped = no_report = 0
        for r in con.execute("SELECT code, COALESCE(status,'') st FROM kap_funds"):
            if cmap.get(r['code'], 'Diğer') != cls:
                continue
            total += 1
            skipped += r['st'] == 'skipped'
            no_report += r['st'] == 'no_report'
        funds = []
        if per:
            asof = _asof(con, per)
            for r in con.execute('SELECT f.code, f.name FROM kap_funds f'):
                if cmap.get(r['code'], 'Diğer') != cls or r['code'] not in asof:
                    continue
                ap = asof[r['code']]
                rep = con.execute('SELECT fund_value, stock_pct FROM kap_reports WHERE fund_code=? AND period=?', (r['code'], ap)).fetchone()
                nh = con.execute('SELECT COUNT(*) FROM kap_holdings WHERE fund_code=? AND period=?', (r['code'], ap)).fetchone()[0]
                funds.append({'code': r['code'], 'name': r['name'], 'holdings': nh, 'stock_pct': rep['stock_pct'] if rep else None,
                              'fund_value': rep['fund_value'] if rep else None, 'rperiod': ap})
        funds.sort(key=lambda x: (-(x['holdings'] > 0), -(x['fund_value'] or 0)))
        return {'empty': False, 'scope': 'asof', 'cls': cls, 'period': per, 'total': total, 'skipped': skipped, 'no_report': no_report,
                'with_report': len(funds), 'with_stocks': sum(1 for f in funds if f['holdings'] > 0), 'funds': funds}
    finally:
        con.close()


def _prev(periods: list, period: str):
    """periods: yeniden eskiye sıralı; verilen dönemin bir önceki ayı (listede varsa)."""
    y, m = int(period[:4]), int(period[5:])
    y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    p = f'{y}-{m:02d}'
    return p if p in periods else None


def months() -> dict:
    con = _con()
    if not con:
        return {'periods': []}
    try:
        rows = con.execute('SELECT period, COUNT(*) n FROM kap_reports GROUP BY period ORDER BY period DESC').fetchall()
        cmap = _class_map(con)
        latest = rows[0]['period'] if rows else None
        stat = {}
        for r in con.execute('SELECT code, COALESCE(status, \'\') st FROM kap_funds'):
            k = cmap.get(r['code'], 'Diğer')
            d = stat.setdefault(k, {'total': 0, 'with_report': 0, 'with_stocks': 0})
            d['total'] += 1
        if latest:
            for r in con.execute('SELECT DISTINCT fund_code FROM kap_reports WHERE period=?', (latest,)):
                stat.setdefault(cmap.get(r[0], 'Diğer'), {'total': 0, 'with_report': 0, 'with_stocks': 0})['with_report'] += 1
            for r in con.execute('SELECT DISTINCT fund_code FROM kap_holdings WHERE period=?', (latest,)):
                stat.setdefault(cmap.get(r[0], 'Diğer'), {'total': 0, 'with_report': 0, 'with_stocks': 0})['with_stocks'] += 1
        if latest:                                                # son rapor (as-of) sayaçları
            asof = _asof(con, latest)
            hold = {(r[0], r[1]) for r in con.execute('SELECT DISTINCT fund_code, period FROM kap_holdings')}
            for fc, ap in asof.items():
                d = stat.setdefault(cmap.get(fc, 'Diğer'), {'total': 0, 'with_report': 0, 'with_stocks': 0})
                d['with_report_asof'] = d.get('with_report_asof', 0) + 1
                if (fc, ap) in hold:
                    d['with_stocks_asof'] = d.get('with_stocks_asof', 0) + 1
        for v in stat.values():
            v.setdefault('with_report_asof', 0)
            v.setdefault('with_stocks_asof', 0)
        classes = [{'name': k, **v, 'funds': v['with_stocks']} for k, v in sorted(stat.items(), key=lambda x: (-x[1]['with_stocks_asof'], -x[1]['total']))]
        return {'periods': [{'period': r['period'], 'funds': r['n']} for r in rows], 'classes': classes}
    finally:
        con.close()


# Elle doğrulanmış "rapor var, hisse var ama sayfa düzeni ayrıştırıcı tarafından hâlâ tanınmıyor" fonlar
# (589 hissesiz fonun tamamı 2026-09'da tek tek incelendi; bunlar dışındakiler ya yapısı gereği hissesiz
# ya da henüz hiç raporu çekilmemiş — bkz. project_fon_icerikleri hafıza notu). Yeni tanınmayan format
# bulundukça buraya eklenir/çıkarılır (parser düzeltilince çıkar).
_KNOWN_FORMAT_GAP = {'KUB', 'NVT'}


@_memo
def coverage() -> dict:
    """Kapsam özeti: KAP'ta taranan fonlar ve rapor sayıları (sayfadaki bilgi notu için)."""
    con = _con()
    if not con:
        return {}
    try:
        st = dict(con.execute("SELECT COALESCE(status,'pending'), COUNT(*) FROM kap_funds GROUP BY 1").fetchall())
        with_rep = con.execute('SELECT COUNT(DISTINCT fund_code) FROM kap_reports').fetchone()[0]
        with_stock = con.execute('SELECT COUNT(DISTINCT fund_code) FROM kap_holdings').fetchone()[0]
        ok = st.get('ok', 0)
        unresolved = con.execute("""
            SELECT f.code, f.fund_class, (SELECT MAX(period) FROM kap_reports r WHERE r.fund_code = f.code) mp
            FROM kap_funds f WHERE f.status = 'ok' AND f.code NOT IN (SELECT fund_code FROM kap_holdings)""").fetchall()
        structural = sum(1 for r in unresolved if r['fund_class'] in ('Fon Sepeti', 'Katılım', 'Altın / Kıymetli Maden', 'BYF'))
        foreign = sum(1 for r in unresolved if r['fund_class'] == 'Hisse Senedi Yoğun')
        no_report_yet = sum(1 for r in unresolved if r['fund_class'] in ('Serbest', 'Değişken') and not r['mp'])
        format_gap = sum(1 for r in unresolved if r['code'] in _KNOWN_FORMAT_GAP)
        stockless_confirmed = len(unresolved) - structural - foreign - no_report_yet - format_gap
        return {'status': st, 'funds_total': sum(st.values()), 'funds_with_reports': with_rep, 'funds_with_stocks': with_stock,
                # sayfadaki kapsam notu için ayrıntı: KAP'ta rapor konusu bulunamayan / yapısı gereği atlanan / henüz okunamayan
                'no_report': st.get('no_report', 0), 'skipped': st.get('skipped', 0), 'error': st.get('error', 0),
                'ok': ok, 'ok_without_stocks': max(ok - with_stock, 0),
                'ok_structural': structural, 'ok_foreign': foreign, 'ok_no_report_yet': no_report_yet,
                'ok_stockless_confirmed': stockless_confirmed, 'ok_format_gap': format_gap}
    finally:
        con.close()


def _periods(con) -> list:
    return [r[0] for r in con.execute('SELECT DISTINCT period FROM kap_reports ORDER BY period DESC')]


@_memo
def stock_list(period: str = None) -> list:
    """Seçili dönemde en az bir fonun taşıdığı hisseler (arama listesi): kod, ad, fon sayısı."""
    con = _con()
    if not con:
        return []
    try:
        per = period or (_periods(con) or [None])[0]
        rows = con.execute('SELECT stock, name, COUNT(*) OVER (PARTITION BY stock) n FROM kap_holdings WHERE period=?', (per,)).fetchall()
        nmap = _stock_names(con)
        best = {}
        for r in rows:
            if r['stock'] not in best:
                best[r['stock']] = {'code': r['stock'], 'name': nmap.get(r['stock']), 'funds': r['n']}
        return sorted(best.values(), key=lambda x: -x['funds'])
    finally:
        con.close()


@_memo
def stock_detail(code: str, period: str = None, scope: str = 'monthly') -> dict:
    """Bir hisseyi hangi fonlar taşıyor + önceki aya göre değişim + aylık toplam seri."""
    code = (code or '').strip().upper()
    if scope == 'asof':
        return _stock_detail_asof(code, period)
    con = _con()
    if not con:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        if not per:
            return {'empty': True}
        prev = _prev(periods, per)
        rows = con.execute(
            'SELECT h.fund_code, f.name fname, f.type ftype, h.lots, h.value, h.weight_pct, h.avg_cost '
            'FROM kap_holdings h LEFT JOIN kap_funds f ON f.code=h.fund_code '
            'WHERE h.stock=? AND h.period=? ORDER BY h.value DESC', (code, per)).fetchall()
        prev_lots = {}
        prev_has = set()
        if prev:
            prev_has = {r[0] for r in con.execute('SELECT fund_code FROM kap_reports WHERE period=?', (prev,))}
            prev_rows = {r['fund_code']: r for r in con.execute(
                'SELECT fund_code, lots, value, weight_pct FROM kap_holdings WHERE stock=? AND period=?', (code, prev))}
            prev_lots = {fc: r['lots'] for fc, r in prev_rows.items()}
        funds = []
        for r in rows:
            pl = prev_lots.get(r['fund_code'])
            comparable = r['fund_code'] in prev_has
            funds.append({
                'fund': r['fund_code'], 'name': r['fname'], 'fclass': classify(r['fname']), 'weight': r['weight_pct'], 'lots': r['lots'],
                'value': r['value'], 'avg_cost': r['avg_cost'],
                'prev_lots': pl if comparable else None,
                'delta_lots': (r['lots'] - (pl or 0)) if comparable else None,
                'status': None if not comparable else ('new' if not pl else ('up' if r['lots'] > pl else ('down' if r['lots'] < pl else 'same'))),
            })
        # Önceki ay taşıyıp bu ay çıkanlar
        exited = []
        if prev:
            cur = {r['fund_code'] for r in rows}
            cur_has = {r[0] for r in con.execute('SELECT fund_code FROM kap_reports WHERE period=?', (per,))}
            for fc, pl in prev_lots.items():
                if fc not in cur and fc in cur_has:
                    nm = con.execute('SELECT name FROM kap_funds WHERE code=?', (fc,)).fetchone()
                    nm = nm[0] if nm else None
                    exited.append({'fund': fc, 'name': nm, 'fclass': classify(nm), 'prev_lots': pl,
                                   'prev_value': prev_rows[fc]['value'], 'prev_weight': prev_rows[fc]['weight_pct']})
        series = [dict(r) for r in con.execute(
            'SELECT period, COUNT(*) funds, SUM(lots) lots, SUM(value) value FROM kap_holdings WHERE stock=? GROUP BY period ORDER BY period', (code,))]
        name = (_stock_names(con).get(code),)
        name = name[0] if name else None
        return {'empty': False, 'code': code, 'name': name, 'period': per, 'prev': prev, 'periods': periods,
                'funds': funds, 'exited': exited, 'series': series}
    finally:
        con.close()


@_memo
def top_moves(period: str = None, limit: int = 25, cls: str = None, q: str = None, scope: str = 'monthly') -> dict:
    """
    Dönem içinde fonların en çok aldığı / sattığı hisseler.
    Yalnızca iki dönemde de raporu olan fonlar; değişim = Σ (lot_bu_ay − lot_önceki_ay); TL karşılığı bu ayın
    ortanca ima edilen fiyatı ile (bozuk satırlar _clean_holdings'te düzeltilir).
    """
    if scope == 'asof':
        return _top_moves_asof(period, limit, cls, q)
    con = _con()
    if not con:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        prev = _prev(periods, per) if per else None
        if not per or not prev:
            return {'empty': True, 'periods': periods}
        both = [r[0] for r in con.execute(
            'SELECT a.fund_code FROM kap_reports a JOIN kap_reports b ON a.fund_code=b.fund_code AND b.period=? WHERE a.period=?', (prev, per))]
        if cls:                                          # yalnızca seçili klasmandaki fonlar
            cmap = _class_map(con)
            both = [c for c in both if cmap.get(c, 'Diğer') == cls]
        qq = (q or '').strip().upper()                   # hisse filtresi: kod ya da ad içinde arar
        res = _aggregate_moves(con, {fc: (per, prev) for fc in both}, per, limit, qq)
        return {'empty': False, 'period': per, 'prev': prev, 'periods': periods, 'comparable_funds': len(both), 'cls': cls, 'q': qq, **res}
    finally:
        con.close()



TEFAS_DB = os.path.join(_ROOT, 'data', 'tefas.db')


def _fund_sizes(con, per: str) -> dict:
    """{fon: ay sonu fon büyüklüğü TL}. KAP raporlarının çoğunda fon toplam değeri boş geldiği için sırayla:
    1) KAP rapordaki fund_value, 2) TEFAS ay sonu portföy büyüklüğü (fund_daily.aum),
    3) hisse toplamı ÷ hisse oranı (stock_pct)."""
    out, stock_based = {}, {}
    for r in con.execute("""SELECT r.fund_code, r.fund_value, r.stock_pct,
                                   (SELECT SUM(value) FROM kap_holdings h WHERE h.fund_code=r.fund_code AND h.period=r.period) sv
                            FROM kap_reports r WHERE r.period=?""", (per,)):
        if r['fund_value'] and r['fund_value'] > 0:
            out[r['fund_code']] = r['fund_value']
        elif r['sv'] and r['stock_pct'] and r['stock_pct'] > 1:
            stock_based[r['fund_code']] = r['sv'] / (r['stock_pct'] / 100)
    if os.path.exists(TEFAS_DB):
        try:
            t = sqlite3.connect(f'file:{TEFAS_DB}?mode=ro', uri=True, timeout=30)
            last = t.execute('SELECT MAX(trade_date) FROM fund_daily WHERE trade_date <= ?', (per + '-31',)).fetchone()[0]
            if last:
                for code, aum in t.execute('SELECT code, aum FROM fund_daily WHERE trade_date=? AND aum > 0', (last,)):
                    out.setdefault(code, aum)
            t.close()
        except sqlite3.Error:
            pass
    for code, v in stock_based.items():
        out.setdefault(code, v)
    return out


@_memo
def big_moves(period: str = None, min_pct: float = 10.0, min_tl: float = 1e6, cls: str = None, q: str = None,
              limit: int = 300, scope: str = 'monthly') -> dict:
    """
    Fonlardaki büyük hareketler: bir fonun o ay TEK hissede, fon büyüklüğüne göre eşik üstü alım/satımı.
    Lotlar 'en çok alınan' hesabıyla aynı temizlikten geçer (vadeli 'Kısa/Uzun' satırları atılır, kaymış lot
    sütunları düzeltilir, işlemi durmuş / raporu okunamamış fonlar dışarıda). Δ değer = Δ lot × hissenin o ayki
    fonlar arası ortanca fiyatı. Oran = |Δ değer| ÷ fon büyüklüğü.
    scope='monthly': iki ayda da raporu olan fonlar; 'asof': seçili ayda raporu olan her fon, kendi önceki raporuyla.
    """
    con = _con()
    if not con:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        prev = _prev(periods, per) if per else None
        if not per or not prev:
            return {'empty': True, 'periods': periods}
        if scope == 'asof':
            plist = _prev_reports(con)
            pairs = {}
            for (fc,) in con.execute('SELECT fund_code FROM kap_reports WHERE period=?', (per,)):
                pp = _prev_of(plist.get(fc, []), per)
                if pp and pp >= _month_add(per, -12):
                    pairs[fc] = pp
        else:
            pairs = {r[0]: prev for r in con.execute(
                'SELECT a.fund_code FROM kap_reports a JOIN kap_reports b ON a.fund_code=b.fund_code AND b.period=? WHERE a.period=?', (prev, per))}
        halted = _halted_funds(per)
        pairs = {f: pp for f, pp in pairs.items() if f not in halted}
        # Oran paydası: önceki rapor ve bu ay sonu büyüklüğünün büyüğü — ay içinde boşalan fonda oranlar şişmesin
        sizes = _fund_sizes(con, per)
        psz = {}
        for pp in set(pairs.values()):
            psz[pp] = _fund_sizes(con, pp)
        names = {r[0]: r[1] for r in con.execute('SELECT code, name FROM kap_funds')}
        if cls:
            pairs = {f: pp for f, pp in pairs.items() if classify(names.get(f)) == cls}
        H, PX = _clean_holdings(con)
        R = _clean_holdings.raw
        snames = _stock_names(con)
        wt = {}
        for r in con.execute('SELECT fund_code, period, stock, SUM(weight_pct) w FROM kap_holdings WHERE period IN (%s) GROUP BY fund_code, period, stock'
                             % ','.join('?' * (len(set(pairs.values())) + 1)), (per, *set(pairs.values()))):
            wt[(r[0], r[1], r[2])] = r[3]
        qq = (q or '').strip().upper()
        out, compared = [], 0
        for f, pp in pairs.items():
            size_p = psz.get(pp, {}).get(f)
            size = max(sizes.get(f) or 0, size_p or 0)
            if not size:
                continue
            pl = _pair_lots(H, R, PX, f, per, pp)
            if not pl:
                continue
            compared += 1
            for st, (a, b) in pl.items():
                d = a - b
                if abs(d) < 1e-6:
                    continue
                price = _price_at(PX, st, per)
                if not price:
                    continue
                dv = d * price
                pct = abs(dv) / size * 100
                if pct < min_pct or abs(dv) < min_tl:
                    continue
                if qq and qq not in st and qq not in f and qq not in (names.get(f) or '').upper() \
                        and qq not in (snames.get(st) or '').upper():
                    continue
                out.append({'fund': f, 'fund_name': names.get(f), 'fclass': classify(names.get(f)), 'fund_value': size,
                            'size_prev': size_p, 'size_cur': sizes.get(f), 'prev_period': pp,
                            'code': st, 'name': snames.get(st), 'prev_lots': b, 'lots': a, 'delta_lots': d,
                            'price': price, 'delta_value': dv, 'pct': pct,
                            'prev_weight': wt.get((f, pp, st)) or 0, 'weight': wt.get((f, per, st)) or 0,
                            'status': 'new' if not b else 'exit' if not a else 'up' if d > 0 else 'down'})
        out.sort(key=lambda x: -x['pct'])
        return {'empty': False, 'scope': scope, 'period': per, 'prev': prev, 'periods': periods, 'comparable_funds': compared,
                'min_pct': min_pct, 'min_tl': min_tl, 'count': len(out),
                'n_buy': sum(1 for x in out if x['delta_value'] > 0), 'n_sell': sum(1 for x in out if x['delta_value'] < 0),
                'funds': len({x['fund'] for x in out}), 'moves': out[:limit]}
    finally:
        con.close()


@_memo
def class_funds(cls: str, period: str = None, scope: str = 'monthly') -> dict:
    """Bir sınıftaki fonlar: KAP'taki toplam, raporu olanlar ve hisse portföyü okunanlar (liste + sayaçlar)."""
    if scope == 'asof':
        return _class_funds_asof(cls, period)
    con = _con()
    if not con or not cls:
        return {'empty': True}
    try:
        periods = _periods(con)
        per = period if period in periods else (periods[0] if periods else None)
        cmap = _class_map(con)
        total = skipped = no_report = 0
        for r in con.execute("SELECT code, COALESCE(status,'') st FROM kap_funds"):
            if cmap.get(r['code'], 'Diğer') != cls:
                continue
            total += 1
            skipped += r['st'] == 'skipped'
            no_report += r['st'] == 'no_report'
        funds = []
        if per:
            rows = con.execute(
                "SELECT f.code, f.name, r.fund_value, r.stock_pct, "
                "(SELECT COUNT(*) FROM kap_holdings h WHERE h.fund_code=f.code AND h.period=?) nh "
                "FROM kap_funds f JOIN kap_reports r ON r.fund_code=f.code AND r.period=?", (per, per)).fetchall()
            for r in rows:
                if cmap.get(r['code'], 'Diğer') != cls:
                    continue
                funds.append({'code': r['code'], 'name': r['name'], 'holdings': r['nh'], 'stock_pct': r['stock_pct'], 'fund_value': r['fund_value']})
        funds.sort(key=lambda x: (-(x['holdings'] > 0), -(x['fund_value'] or 0)))
        return {'empty': False, 'cls': cls, 'period': per, 'total': total, 'skipped': skipped, 'no_report': no_report,
                'with_report': len(funds), 'with_stocks': sum(1 for f in funds if f['holdings'] > 0), 'funds': funds}
    finally:
        con.close()


def fund_search(q: str, limit: int = 30, cls: str = None) -> list:
    """Kod/ad araması; klasman verilirse o klasmandaki fonlar (arama boşsa da listelenir)."""
    q = (q or '').strip()
    con = _con()
    if not con or (not q and not cls):
        return []
    try:
        like = f'%{q.upper()}%'
        rows = con.execute(
            "SELECT f.code, f.name, f.type, (SELECT MAX(period) FROM kap_reports r WHERE r.fund_code=f.code) last, "
            "(SELECT COUNT(*) FROM kap_holdings h WHERE h.fund_code=f.code AND h.period=(SELECT MAX(period) FROM kap_reports r2 WHERE r2.fund_code=f.code)) nh "
            "FROM kap_funds f WHERE (UPPER(f.code) LIKE ? OR UPPER(f.name) LIKE ?) "
            "AND EXISTS (SELECT 1 FROM kap_reports r WHERE r.fund_code=f.code) ORDER BY (UPPER(f.code)=?) DESC, nh DESC, f.code",
            (like, like, q.upper())).fetchall()
        out = []
        for r in rows:
            c = classify(r['name'])
            if cls and c != cls:
                continue
            out.append({'code': r['code'], 'name': r['name'], 'type': r['type'], 'last': r['last'], 'fclass': c, 'holdings': r['nh']})
            if len(out) >= limit:
                break
        return out
    finally:
        con.close()


@_memo
def fund_detail(code: str, period: str = None) -> dict:
    code = (code or '').strip().upper()
    con = _con()
    if not con:
        return {'empty': True}
    try:
        f = con.execute('SELECT code, name, type FROM kap_funds WHERE code=?', (code,)).fetchone()
        rep = con.execute('SELECT period, fund_value, stock_pct, published FROM kap_reports WHERE fund_code=? ORDER BY period DESC', (code,)).fetchall()
        if not f or not rep:
            return {'empty': True}
        periods = [r['period'] for r in rep]
        per = period if period in periods else periods[0]
        prev = _prev(periods, per)
        H, PX = _clean_holdings(con)
        mis = _clean_holdings.misfiled
        # vadeli 'Kısa/Uzun' satırı hisse değil; başka fonun payı yanlış koda yazılmışsa o da değil
        fut = lambda r: r['stock'] in _FUT_CODES or 'VADEL' in (r['name'] or '').upper() or mis(r['stock'], r['isin'])
        cur = [r for r in con.execute('SELECT stock, name, isin, lots, value, weight_pct, avg_cost FROM kap_holdings WHERE fund_code=? AND period=? ORDER BY value DESC',
                                      (code, per)).fetchall() if not fut(r)]
        pl, pv = {}, {}
        if prev:
            for r in con.execute('SELECT stock, isin, lots, value, name FROM kap_holdings WHERE fund_code=? AND period=?', (code, prev)):
                if fut(r):
                    continue
                pl[r['stock']] = r['lots']
                pv[r['stock']] = r
        # Lot değişimi diğer sekmelerle aynı temizlikten (kaymış lot sütunu, birim farkı): {hisse: (bu lot, önceki lot)}
        pair = _pair_lots(H, _clean_holdings.raw, PX, code, per, prev) if prev else None
        if pair:
            pl = {s_: b for s_, (a, b) in pair.items() if b > 0 and s_ in pv}
        # Dönem sonu fiyatı = rapordaki değer / lot. Δ değer = Δ lot × bu fiyat (ay içindeki gerçek işlem
        # fiyatları bilinmediği için yaklaşık). Çıkan hissede fondaki fiyat yok → o ay başka fonlardaki fiyat.
        px = {r[0]: r[1] for r in con.execute(
            'SELECT stock, SUM(value) / SUM(lots) FROM kap_holdings WHERE period=? AND lots > 0 GROUP BY stock', (per,))}
        holdings = []
        for r in cur:
            p = pl.get(r['stock']) if prev else None
            lots = pair[r['stock']][0] if pair and r['stock'] in pair and pair[r['stock']][0] > 0 else r['lots']
            d = (lots - (p or 0)) if prev else None
            price = _price_at(PX, r['stock'], per) or ((r['value'] / r['lots']) if r['lots'] else px.get(r['stock']))
            holdings.append({'code': r['stock'], 'name': _stock_names(con).get(r['stock'], r['name']), 'lots': lots, 'value': r['value'], 'weight': r['weight_pct'],
                             'avg_cost': r['avg_cost'], 'prev_lots': p if prev else None, 'price': price,
                             'delta_lots': d, 'delta_value': (d * price) if d is not None and price else None,
                             'status': None if not prev else ('new' if not p else ('up' if d > 1e-6 else ('down' if d < -1e-6 else 'same')))})
        exited = []
        if prev:
            cs = {r['stock'] for r in cur}
            for s, l in pl.items():
                if s not in cs:
                    o = pv[s]
                    price = _price_at(PX, s, per) or px.get(s) or ((o['value'] / l) if l else None)
                    exited.append({'code': s, 'name': _stock_names(con).get(s, o['name']), 'prev_lots': l, 'prev_value': o['value'], 'price': price,
                                   'delta_value': -l * price if price else None})
        weights = {}
        for r in con.execute('SELECT period, stock, weight_pct FROM kap_holdings WHERE fund_code=?', (code,)):
            weights.setdefault(r['stock'], {})[r['period']] = r['weight_pct']
        fund_size = _fund_sizes(con, per).get(code)
        return {'empty': False, 'fund': {'code': f['code'], 'name': f['name'], 'type': f['type'], 'fclass': classify(f['name'])}, 'period': per, 'prev': prev,
                'fund_size': fund_size,
                'periods': periods, 'reports': [dict(r) for r in rep], 'holdings': holdings, 'exited': exited, 'weights': weights,
                'exposure': _exposure(con, code, per, holdings, fund_size, rep)}
    finally:
        con.close()


def _exposure(con, code, per, holdings, fund_size, rep) -> dict:
    """
    Hisse (spot) pozisyonu ile VİOP vadeli pozisyonunun birlikte görünümü.
    Vadeli nominal = kontrat × uzlaşma fiyatı × çarpan (rapordaki 'değer'); kısa = negatif.
      • hisse bazında: spot değer, vadeli nominal, net değer, korunma oranı (= −vadeli / spot)
      • fon bazında: hisse %, uzun vadeli %, kısa vadeli %, net hisse riski % (fon büyüklüğüne göre)
      • ay ay geçmiş: aynı oranlar (hedge'in zaman içinde nasıl değiştiği)
    Vadeli bölümü henüz okunmamış raporlarda 'parsed'=False döner (veri yok ≠ vadeli yok).
    """
    try:
        drows = con.execute('SELECT period, contract, underlying, expiry, side, contracts, price, settle, notional '
                            'FROM kap_derivs WHERE fund_code=?', (code,)).fetchall()
        dver = {r[0]: r[1] for r in con.execute('SELECT period, deriv_ver FROM kap_reports WHERE fund_code=?', (code,))}
    except sqlite3.Error:
        return {'parsed': False}
    by_per = {}
    for r in drows:
        by_per.setdefault(r['period'], []).append(r)

    def sgn(d):
        return -1 if d['side'] == 'short' else (1 if d['side'] == 'long' else 0)

    cur = by_per.get(per, [])
    spot = {h['code']: h['value'] or 0 for h in holdings}
    # Payda: KAP rapordaki fon toplam değeri; yoksa hisse toplamı ÷ KAP hisse oranı (sayfadaki "hisse oranı" ile tutarlı);
    # ikisi de yoksa dışarıdan gelen fon büyüklüğü (TEFAS).
    r0 = next((r for r in rep if r['period'] == per), None)
    if r0 is not None and r0['fund_value']:
        fund_size = r0['fund_value']
    elif r0 is not None and r0['stock_pct'] and r0['stock_pct'] > 1 and sum(spot.values()) > 0:
        fund_size = sum(spot.values()) / (r0['stock_pct'] / 100)
    names = {h['code']: h['name'] for h in holdings}
    fut = {}
    for d in cur:
        u = d['underlying'] or d['contract']
        fut[u] = fut.get(u, 0) + sgn(d) * (d['notional'] or 0)
    rows = []
    for u in sorted(set(spot) | set(fut), key=lambda x: -(abs(spot.get(x, 0)) + abs(fut.get(x, 0)))):
        s, fv = spot.get(u, 0), fut.get(u, 0)
        if not fv and u not in fut:
            continue                                     # vadelisi olmayan hisse: tabloyu şişirme (ana tabloda zaten var)
        rows.append({'code': u, 'name': names.get(u), 'index': u.startswith('XU') or u.startswith('X0'),
                     'spot': s, 'fut': fv, 'net': s + fv,
                     'hedge': (-fv / s) if s > 0 else None,
                     'spot_pct': s / fund_size * 100 if fund_size else None,
                     'fut_pct': fv / fund_size * 100 if fund_size else None,
                     'net_pct': (s + fv) / fund_size * 100 if fund_size else None})
    contracts = [{'contract': d['contract'], 'underlying': d['underlying'], 'expiry': d['expiry'], 'side': d['side'],
                  'contracts': d['contracts'], 'price': d['price'], 'settle': d['settle'],
                  'notional': d['notional'], 'pct': (d['notional'] or 0) / fund_size * 100 if fund_size else None}
                 for d in sorted(cur, key=lambda x: -(x['notional'] or 0))]

    def summ(dlist, spot_total, size):
        lg = sum(d['notional'] or 0 for d in dlist if d['side'] == 'long')
        sh = sum(d['notional'] or 0 for d in dlist if d['side'] == 'short')
        unk = sum(d['notional'] or 0 for d in dlist if d['side'] not in ('long', 'short'))
        p = (lambda v: v / size * 100) if size else (lambda v: None)
        return {'spot': spot_total, 'fut_long': lg, 'fut_short': sh, 'fut_unknown': unk, 'net': spot_total + lg - sh,
                'spot_pct': p(spot_total), 'long_pct': p(lg), 'short_pct': p(sh), 'net_pct': p(spot_total + lg - sh),
                'hedge': (sh - lg) / spot_total if spot_total > 0 else None}

    total_spot = sum(spot.values())
    out = {'parsed': bool(dver.get(per)), 'has': bool(cur), 'summary': summ(cur, total_spot, fund_size),
           'rows': rows, 'contracts': contracts}
    # ay ay geçmiş (fon büyüklüğü: KAP fund_value, yoksa hisse toplamı ÷ hisse oranı)
    sv = {r[0]: r[1] for r in con.execute('SELECT period, SUM(value) FROM kap_holdings WHERE fund_code=? GROUP BY period', (code,))}
    hist = []
    for r in sorted(rep, key=lambda x: x['period']):
        p = r['period']
        size = r['fund_value'] if r['fund_value'] else ((sv.get(p) or 0) / (r['stock_pct'] / 100) if r['stock_pct'] and r['stock_pct'] > 1 else None)
        if not size and p == per:
            size = fund_size
        s = summ(by_per.get(p, []), sv.get(p) or 0, size)
        s.update({'period': p, 'parsed': bool(dver.get(p))})
        hist.append(s)
    out['history'] = hist
    return out
