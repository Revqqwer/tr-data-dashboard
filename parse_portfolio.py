#!/usr/bin/env python3
"""Parse broker account statement(s) → data/portfolio.json

İki ekstre birleştirilir:
  OLD_PDF_PATH — hesabın açılışından CUTOVER_DATE'e kadar (bu tarihten sonrası
                 için sadece OLD_PDF'teki satırlar kullanılır, ondan sonrası yok sayılır).
  NEW_PDF_PATH — CUTOVER_DATE'ten (dahil) itibaren, daha güncel/eksiksiz ekstre.
Bu ikisi hesabın tam işlem geçmişini oluşturur; aralarında tarih çakışması
olsa bile OLD sadece CUTOVER öncesini, NEW sadece CUTOVER-ve-sonrasını kullanır.
"""
import re
import json
import os
import time
import requests
from datetime import datetime, date, timedelta
from collections import defaultdict

OLD_PDF_PATH  = os.path.join(os.path.dirname(__file__), '..', '..', 'Downloads', 'Ekstre3 (1).pdf')
NEW_PDF_PATH  = os.path.join(os.path.dirname(__file__), '..', '..', 'Downloads', 'Ekstre3 (1) (1).pdf')
CUTOVER_DATE  = date(2026, 1, 1)
OUT_PATH      = os.path.join(os.path.dirname(__file__), 'data', 'portfolio.json')

# Para piyasası fonları — "<KOD> B Tipi <adet> Payx<fiyat> Alış/Satış" satırlarından
# ayrı ayrı takip edilir (her biri kendi units/value serisiyle).
MMF_FUNDS = {
    'NSP': 'Nurol Portföy Para Piyasası Katılım Fonu',
    'GOP': 'Golden Global Portföy Para Piyasası Katılım Fonu',
    'MPK': 'MPK Para Piyasası Fonu',
}

# TEFAS fon fiyatı vermediğinde (2026-09 itibarıyla API boş dönüyor) elle girilen son
# fiyatlar. Bilinen noktalar arası iş günleri DOĞRUSAL doldurulur — para piyasası fonu
# her gün az az değerlenir; son fiyat tek günde eklenince grafikte sahte sıçrama olurdu.
MANUAL_MMF_PRICES = {
    # örn. 'NSP': {'2026-10-05': 1.931160},
}

# Ekstre sonundaki gerçek nakit (kullanıcı beyanı). Teorik nakit (işlem tutarları) komisyon,
# stopaj, saklama vb. küçük kalemleri içermediği için zamanla kayar; None değilse tüm seri
# sabit bir farkla kaydırılıp son gün bu değere oturtulur.
FINAL_CASH = 25549.52  # 2026-12-09: 242,16 + VAKBN/YKBNK/ENJSA satışı 23.307,36 (09/12 kapanış, komisyonsuz)

# Pusula hesabı Ekim 2026'da kapandı (NSP/MPK satılıp EFT ile, hisseler virmanla başka kuruma
# taşındı); sonraki işlemler ekstrede yok, kullanıcının bildirdiği şekilde buradan eklenir.
# Hisse: {ticker, date (işlem günü), qty, price, type 'alis'|'satis'}; tutar = qty × price.
POST_STATEMENT_TRADES = [
    {'ticker': 'PEKGY',  'date': '2026-10-12', 'qty': 509,  'price': 1.96,  'type': 'satis'},
    {'ticker': 'AKCNS',  'date': '2026-11-02', 'qty': 49,   'price': 172.6, 'type': 'satis'},
    {'ticker': 'DMLKTG', 'date': '2026-11-02', 'qty': 1370, 'price': 6.9,   'type': 'alis'},
    # 2026-12-09: NSP ve DMLKTG hariç her şey 09/12 kapanışından satıldı (kullanıcı beyanı)
    {'ticker': 'VAKBN',  'date': '2026-12-09', 'qty': 159,  'price': 28.64, 'type': 'satis'},
    {'ticker': 'YKBNK',  'date': '2026-12-09', 'qty': 300,  'price': 31.6,  'type': 'satis'},
    {'ticker': 'ENJSA',  'date': '2026-12-09', 'qty': 92,   'price': 100.8, 'type': 'satis'},
]
# Para piyasası fonu: NSP/MPK satışından kalan net 84.324 TL (brüt 86.325 − stopaj 2.001) yeniden NSP'ye.
POST_STATEMENT_MMF_TRADES = [
    {'code': 'NSP', 'date': '2026-10-08', 'units': 43578, 'price': 1.935008, 'type': 'alis'},
]

# GENKMH is a rights-derived lot, treat as same stock GENKM
TICKER_NORM = {'GENKMH': 'GENKM', 'GOLDAH': 'GOLDA', 'SOHOEH': 'SOHOE', 'INTETH': 'INTET'}

# Halka arz tahsisatıyla gelen (normal "Alis" satırı olmayan) hisseler — maliyet
# ekstrede "AHMET EMİN TAHTACI - ŞİRKET ..." teslim satırında (qty ekstrede yok/kesik),
# ve bu ekstrede ne "Talep...kabul..." tahsisat satırı ne normal "Alis" satırı var.
# Sadece bu ekstrede satışı olup alışı olmayan tickerlara uygulanır (gate: process()).
IPO_ALLOCATIONS = [
    {'ticker': 'EKIM',  'date': '2026-07-01', 'qty': 143, 'price': 30.26, 'amount': 4327.18},
    {'ticker': 'ORZAX', 'date': '2026-06-30', 'qty': 35,  'price': 69.00, 'amount': 2415.00},
    {'ticker': 'SSAAT', 'date': '2026-07-07', 'qty': 26,  'price': 56.00, 'amount': 1456.00},
    {'ticker': 'SARAE', 'date': '2026-07-09', 'qty': 70,  'price': 70.00, 'amount': 4900.00},
    {'ticker': 'MASFN', 'date': '2026-07-23', 'qty': 46,  'price': 45.68, 'amount': 2101.28},
    {'ticker': 'QUICK', 'date': '2026-07-29', 'qty': 35,  'price': 76.60, 'amount': 2681.00},
    {'ticker': 'TKNKA', 'date': '2026-08-20', 'qty': 25,  'price': 85.40, 'amount': 2135.00},
]


def tr_float(s: str) -> float:
    return float(s.strip().replace('.', '').replace(',', '.'))


def infer_year(month: int, row_date: date) -> int:
    y = row_date.year
    if row_date.month <= 2 and month >= 11:
        y -= 1
    elif row_date.month >= 11 and month <= 2:
        y += 1
    return y


def extract_lines(pdf_path: str):
    """Extract raw transaction rows from all pages."""
    line_re    = re.compile(r'^(\d{2}/\d{2}/\d{4})\s+1200\.100\s+(.+)$')
    amounts_re = re.compile(r'(-?[\d\.]+,\d{2})\s+(-?[\d\.]+,\d{2})\s+(-?[\d\.]+,\d{2})\s*$')
    import pdfplumber   # yalnızca PDF okurken gerekir (update_portfolio.py PA'da bunsuz çalışır)
    rows = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text() or ''
            for line in text.split('\n'):
                m = line_re.match(line.strip())
                if not m:
                    continue
                rest = m.group(2)
                m2 = amounts_re.search(rest)
                if not m2:
                    continue
                rows.append({
                    'row_date':    datetime.strptime(m.group(1), '%d/%m/%Y').date(),
                    'description': rest[:m2.start()].strip(),
                    'borc':        tr_float(m2.group(1)),
                    'alacak':      tr_float(m2.group(2)),
                    'bakiye':      tr_float(m2.group(3)),
                })
    return rows


STOCK_RE    = re.compile(r'(\d{2}/\d{2})\s+([A-Z][A-Z0-9]+)\s+([\d\.]+)x([\d,]+)\s+TL\s+(Ali[sş]?|Sati[sş]?|Sat[ıi][sş]?)', re.I)
RIGHTS_RE   = re.compile(r'([A-Z][A-Z0-9]+)\s+\d+\s+Talep\s+\d+x[\d,]+\s+-\s+kabul\s+(\d+)x([\d,]+)')
DIVIDEND_RE = re.compile(r'([A-Z][A-Z0-9]+)\s+(\d+)\s+Lot.*?Temett', re.I)
KOMIS_RE    = re.compile(r'KOMISYON|Borsa Pay|Islem Komisyonu|Saklama Komisyonu|Stopaj|Vergi|BSMV|Temerrut', re.I)
MMF_RE      = re.compile(r'(' + '|'.join(MMF_FUNDS) + r')\s+B\s+Tipi\s+([\d\.]+)\s+Payx([\d,]+)\s+(Sat|Ali)', re.I)


def process(rows, date_filter=None, apply_ipo_allocations=True):
    """Ham ekstre satırlarını trades/mmf_trades/dividends/balance'a dönüştürür.

    date_filter: (date) -> bool — verilirse sadece bu şartı sağlayan satırlar işlenir
                 (iki ekstreyi CUTOVER_DATE'ten bölmek için kullanılır).
    apply_ipo_allocations: IPO_ALLOCATIONS listesi sadece bu satırların ait olduğu
                 ekstrede uygulanmalı (tarihleri o pencereye ait); diğer ekstre
                 çağrısında False verilmeli, yoksa tarih penceresi dışına da eklenir.
    """
    trades        = []
    mmf_trades    = defaultdict(list)   # fund_code -> [{date, units, price, type}]
    dividends     = []
    balance_pts   = {}   # date -> last bakiye
    total_komis   = 0.0

    for r in rows:
        d    = r['row_date']
        if date_filter and not date_filter(d):
            continue
        desc = r['description']
        balance_pts[d.isoformat()] = r['bakiye']

        # Para piyasası fonu (NSP, GOP, ...) — ayrı ayrı takip edilir
        m = MMF_RE.search(desc)
        if m:
            code  = m.group(1).upper()
            units = float(m.group(2).replace('.', ''))   # "58.075" → 58075 (thousands sep)
            price = tr_float(m.group(3))
            # Use borc/alacak to determine direction — Turkish char encoding is unreliable
            ttype = 'alis' if r['borc'] > 0 else 'satis'
            mmf_trades[code].append({
                'date':  d.isoformat(),
                'units': units,
                'price': price,
                'type':  ttype,
            })
            continue

        # Commission / fees
        if KOMIS_RE.search(desc):
            total_komis += r['borc']
            continue

        # Dividend
        m = DIVIDEND_RE.search(desc)
        if m and r['alacak'] > 0:
            ticker = TICKER_NORM.get(m.group(1), m.group(1))
            dividends.append({
                'date':   d.isoformat(),
                'ticker': ticker,
                'qty':    int(m.group(2)),
                'net':    r['alacak'],
            })
            continue

        # Rights issue settlement (Talep/kabul)
        m = RIGHTS_RE.search(desc)
        if m:
            ticker = TICKER_NORM.get(m.group(1), m.group(1))
            qty    = int(m.group(2))
            price  = tr_float(m.group(3))
            if qty > 0:
                trades.append({
                    'date':       d.isoformat(),
                    'settle_date': d.isoformat(),
                    'ticker':     ticker,
                    'qty':        qty,
                    'price':      price,
                    'type':       'alis',
                    'amount':     round(qty * price, 2),
                    'is_rights':  True,
                })
            continue

        # Regular stock trade
        m = STOCK_RE.search(desc)
        if m:
            dd_mm  = m.group(1)
            ticker = TICKER_NORM.get(m.group(2), m.group(2))
            qty    = int(m.group(3).replace('.', ''))
            price  = tr_float(m.group(4))
            ttype  = 'alis' if m.group(5).lower().startswith('ali') else 'satis'
            month  = int(dd_mm[3:5])
            year   = infer_year(month, d)
            tdate  = date(year, month, int(dd_mm[:2]))
            amount = r['alacak'] if ttype == 'satis' else r['borc']
            trades.append({
                'date':        tdate.isoformat(),
                'settle_date': d.isoformat(),
                'ticker':      ticker,
                'qty':         qty,
                'price':       price,
                'type':        ttype,
                'amount':      amount,
                'is_rights':   False,
            })

    # Halka arz tahsisatı: alışı olmayan hisselere maliyet ekle (satılmış ya da hâlâ elde)
    if apply_ipo_allocations:
        _has_buy = {t['ticker'] for t in trades if t['type'] == 'alis'}
        for ipo in IPO_ALLOCATIONS:
            tk = ipo['ticker']
            if tk not in _has_buy:
                trades.append({
                    'date':        ipo['date'],
                    'settle_date': ipo['date'],
                    'ticker':      tk,
                    'qty':         ipo['qty'],
                    'price':       ipo['price'],
                    'type':        'alis',
                    'amount':      ipo['amount'],
                    'is_rights':   False,
                    'is_ipo':      True,
                })

    # Fon başına pozisyon geçmişi: her işlem tarihindeki kümülatif adet
    mmf_position_history = {}
    for code, code_trades in mmf_trades.items():
        units = 0.0
        hist = []
        for t in sorted(code_trades, key=lambda x: x['date']):
            units += t['units'] if t['type'] == 'alis' else -t['units']
            hist.append({
                'date':  t['date'],
                'units': round(units, 3),
                'price': t['price'],
                'value': round(units * t['price'], 2),
            })
        mmf_position_history[code] = hist

    # Daily balance (keep last value per day, sorted)
    balance_history = [
        {'date': k, 'balance': v}
        for k, v in sorted(balance_pts.items())
    ]

    return trades, dict(mmf_trades), mmf_position_history, dividends, balance_history, total_komis


def compute_pnl(trades):
    """FIFO realized P&L per ticker + cumulative P&L timeline."""
    lots     = defaultdict(list)   # ticker -> [{qty, price}]
    summary  = {}
    timeline = []   # [{date, ticker, pnl, cumulative_pnl}]
    closed   = []   # her SATIŞ ayrı bir kapanan işlem (FIFO ile eşleşen alımlarla)
    cum_pnl  = 0.0

    # Anchor point at day before first trade
    sorted_trades = sorted(trades, key=lambda x: x['date'])
    if sorted_trades:
        from datetime import datetime, timedelta
        first = datetime.strptime(sorted_trades[0]['date'], '%Y-%m-%d').date()
        anchor = (first - timedelta(days=1)).isoformat()
        timeline.append({'date': anchor, 'ticker': '', 'pnl': 0.0, 'cumulative_pnl': 0.0})

    for t in sorted_trades:
        ticker = t['ticker']
        if ticker not in summary:
            summary[ticker] = {
                'buy_qty': 0, 'buy_amount': 0.0,
                'sell_qty': 0, 'sell_amount': 0.0,
                'realized_pnl': 0.0,
            }
        s = summary[ticker]

        if t['type'] == 'alis':
            lots[ticker].append({'qty': t['qty'], 'price': t['price'], 'date': t['date']})
            s['buy_qty']    += t['qty']
            s['buy_amount'] += t['amount']
        else:
            remaining    = t['qty']
            cost_of_sold = 0.0
            buy_dates    = []
            while remaining > 0 and lots[ticker]:
                lot  = lots[ticker][0]
                take = min(lot['qty'], remaining)
                cost_of_sold += take * lot['price']
                buy_dates.append(lot['date'])
                lot['qty']   -= take
                remaining    -= take
                if lot['qty'] == 0:
                    lots[ticker].pop(0)
            pnl = t['amount'] - cost_of_sold
            s['sell_qty']     += t['qty']
            s['sell_amount']  += t['amount']
            s['realized_pnl'] += pnl
            cum_pnl           += pnl
            matched = t['qty'] - remaining
            closed.append({
                'ticker':    ticker,
                'buy_date':  min(buy_dates) if buy_dates else None,
                'sell_date': t['date'],
                'qty':       t['qty'],
                'avg_buy':   round(cost_of_sold / matched, 4) if matched else 0,
                'avg_sell':  round(t['amount'] / t['qty'], 4) if t['qty'] else 0,
                'cost':      round(cost_of_sold, 2),
                'proceeds':  round(t['amount'], 2),
                'pnl':       round(pnl, 2),
                'pnl_pct':   round(pnl / cost_of_sold * 100, 2) if cost_of_sold else 0,
            })
            timeline.append({
                'date':           t['settle_date'],
                'ticker':         ticker,
                'pnl':            round(pnl, 2),
                'cumulative_pnl': round(cum_pnl, 2),
            })

    # Open positions (remaining lots)
    open_positions = {}
    for ticker, remaining_lots in lots.items():
        total_qty = sum(l['qty'] for l in remaining_lots)
        if total_qty > 0:
            avg = sum(l['qty'] * l['price'] for l in remaining_lots) / total_qty
            open_positions[ticker] = {
                'qty':        total_qty,
                'avg_cost':   round(avg, 4),
                'cost_basis': round(total_qty * avg, 2),
            }

    compute_pnl.closed_trades = closed
    return summary, open_positions, timeline


_TEFAS_CHUNK_CACHE: dict = {}   # (bas, bit) -> {fon_kodu: {tarih: fiyat}} — bir istek TÜM fonları döndürür


def fetch_mmf_prices(fund_code: str, start_date: date, end_date: date) -> dict:
    """Bir fonun TEFAS günlük fiyatları {date_str: price}.

    TEFAS 14 günden uzun aralıkta boş döner → 14 günlük parçalar. Her parça TÜM YAT
    fonlarını getirdiği için sonuçlar önbelleğe alınır (NSP/GOP/MPK aynı parçayı tekrar
    çekmez). TEFAS art arda isteklerde 429 (çok fazla istek) döner — eskiden bu yanıt
    'veri yok' sanılıp sessizce geçiliyordu ve fiyatlar haftalarca eksik kalıyordu;
    artık durum kodu kontrol edilip beklenerek yeniden denenir.
    """
    TEFAS_URL = 'https://www.tefas.gov.tr/api/funds/fonGnlBlgSiraliGetirDosya'
    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/plain, */*',
        'Referer': 'https://www.tefas.gov.tr/',
    }
    prices = {}
    s = requests.Session()
    s.headers.update(HEADERS)
    try:
        s.get('https://www.tefas.gov.tr/', timeout=15)
    except Exception:
        pass
    chunk_start = start_date
    while chunk_start <= end_date:
        chunk_end = min(chunk_start + timedelta(days=13), end_date)
        key = (chunk_start.strftime('%Y%m%d'), chunk_end.strftime('%Y%m%d'))
        if key not in _TEFAS_CHUNK_CACHE:
            payload = {
                'dil': 'TR', 'fonTipi': 'YAT', 'islem': 1,
                'basTarih': key[0], 'bitTarih': key[1],
                'kurucuKodu': None, 'sfonTurKod': None,
                'fonTurAciklama': None, 'fonTurKod': None, 'fonGrubu': None,
                'donemGetiri1a': '1', 'donemGetiri3a': '1', 'donemGetiri6a': '1',
                'donemGetiri1y': '1', 'donemGetiriyb': '1',
                'donemGetiri3y': '1', 'donemGetiri5y': '1',
            }
            got = None
            for attempt in range(6):
                try:
                    resp = s.post(TEFAS_URL, json=payload, timeout=30)
                    if resp.status_code == 429 or resp.status_code >= 500:
                        wait = float(resp.headers.get('Retry-After') or 0) or min(5 * 2 ** attempt, 60)
                        print(f'  TEFAS {resp.status_code} ({key[0]}-{key[1]}), {wait:.0f} sn bekleniyor...')
                        time.sleep(wait)
                        continue
                    resp.raise_for_status()
                    got = {}
                    for row in resp.json().get('resultList') or []:
                        if row.get('fonKodu') and row.get('fiyat'):
                            got.setdefault(row['fonKodu'], {})[row['tarih']] = float(row['fiyat'])
                    break
                except Exception as e:
                    time.sleep(3 + attempt * 3)
                    if attempt == 5:
                        print(f'  TEFAS parça {key[0]}-{key[1]} alınamadı: {e}')
            if got is None:
                print(f'  UYARI: TEFAS parça {key[0]}-{key[1]} alınamadı — bu aralıkta fon fiyatı eksik kalacak')
                got = {}
            else:
                _TEFAS_CHUNK_CACHE[key] = got
            time.sleep(1.5)                 # hız sınırına takılmamak için
        else:
            got = _TEFAS_CHUNK_CACHE[key]
        prices.update(got.get(fund_code, {}))
        chunk_start = chunk_end + timedelta(days=1)
    return prices


def _fill_mmf_prices(prices: dict, hist: list, manual: dict) -> dict:
    """TEFAS fiyatları + işlem fiyatları + elle girilen fiyatlar; aradaki iş günlerini doğrusal doldurur."""
    known = dict(prices)
    for h in hist:
        known.setdefault(h['date'], h['price'])
    known.update(manual)
    if not manual:
        return prices
    pts = sorted((date.fromisoformat(k), v) for k, v in known.items())
    out = dict(prices)
    out.update(manual)
    for (d0, p0), (d1, p1) in zip(pts, pts[1:]):
        span = (d1 - d0).days
        d = d0 + timedelta(days=1)
        while d < d1:
            k = d.isoformat()
            if d.weekday() < 5 and k not in out:
                out[k] = p0 + (p1 - p0) * (d - d0).days / span
            d += timedelta(days=1)
    return out


def build_nsp_daily_value(nsp_position_history: list, nsp_prices: dict) -> list:
    """
    For every date with a TEFAS price, find how many NSP units were held
    (step function from transaction history) and compute value = units * price.
    """
    if not nsp_position_history:
        return []

    # Build step-function: sorted list of (date_str, units)
    steps = sorted([(e['date'], e['units']) for e in nsp_position_history], key=lambda x: x[0])

    def units_at(d_str: str) -> float:
        """Return units held on date d_str using step function."""
        units = 0.0
        for step_date, step_units in steps:
            if step_date <= d_str:
                units = step_units
            else:
                break
        return units

    result = []
    for d_str in sorted(nsp_prices.keys()):
        u = units_at(d_str)
        if u > 0:
            p = nsp_prices[d_str]
            result.append({
                'date':  d_str,
                'units': round(u, 3),
                'price': round(p, 6),
                'value': round(u * p, 2),
            })
    return result


def _fetch_tv_ws(symbol: str, exchange: str = 'BIST', n_bars: int = 300) -> dict:
    """
    Fetch daily close prices from TradingView via WebSocket.
    Uses only websocket-client (pip install websocket-client) — no tvdatafeed needed.
    Returns {date_str: close_price}.
    """
    import websocket as _ws
    import random, string, re

    def _gen():
        return ''.join(random.choices(string.ascii_lowercase, k=12))

    def _wrap(msg):
        s = json.dumps(msg)
        return f'~m~{len(s)}~m~{s}'

    def _send(ws, func, args):
        ws.send(_wrap({'m': func, 'p': args}))

    def _packets(message):
        for m in re.finditer(r'~m~(\d+)~m~', message):
            length = int(m.group(1))
            yield message[m.end(): m.end() + length]

    chart_sess = 'cs_' + _gen()
    results: dict = {}

    def on_message(ws, message):
        for content in _packets(message):
            if not content.startswith('{'):
                continue
            try:
                obj = json.loads(content)
            except Exception:
                continue
            if obj.get('m') == 'timescale_update':
                p = obj.get('p', [])
                if len(p) >= 2 and isinstance(p[1], dict):
                    for series_val in p[1].values():
                        if isinstance(series_val, dict):
                            for bar in series_val.get('s', []):
                                v = bar.get('v', [])
                                if len(v) >= 5:
                                    from datetime import datetime as _dt, timezone as _tz
                                    d = _dt.fromtimestamp(int(v[0]), tz=_tz.utc).date()
                                    results[str(d)] = round(float(v[4]), 4)
                ws.close()

    def on_open(ws):
        _send(ws, 'set_auth_token', ['unauthorized_user_token'])
        _send(ws, 'chart_create_session', [chart_sess, ''])
        sym_json = json.dumps({'symbol': f'{exchange}:{symbol}', 'adjustment': 'splits'})
        _send(ws, 'resolve_symbol', [chart_sess, 'sds_sym_1', f'={sym_json}'])
        _send(ws, 'create_series', [chart_sess, 's1', 's1', 'sds_sym_1', 'D', n_bars, ''])

    app = _ws.WebSocketApp(
        'wss://data.tradingview.com/socket.io/websocket',
        header={'Origin': 'https://data.tradingview.com', 'User-Agent': 'Mozilla/5.0'},
        on_message=on_message,
        on_open=on_open,
    )
    app.run_forever(ping_interval=0)
    return results


def fetch_stock_prices(tickers: list, start_date: date, end_date: date) -> dict:
    """
    Fetch daily closing prices for BIST tickers.
    Primary: yfinance (.IS suffix).
    Fallback for instruments not on Yahoo Finance: tvdatafeed (TradingView).
    Returns {ticker: {date_str: price}}.
    """
    from datetime import timedelta

    # Tickers not on Yahoo Finance → map to tvdatafeed (TradingView) symbol
    TV_FALLBACK = {
        'DMLKTG': 'DMLKT',   # Damlakent GMS → BIST:DMLKT
        'ALTINS': 'ALTIN',   # Altın Sertifikası → BIST:ALTIN
        'SOHOE':  'SOHOE',   # normalize sonrası base kod → BIST:SOHOE
        'GOLDA':  'GOLDA',   # normalize sonrası base kod → BIST:GOLDA
        'SARAE':  'SARAE',   # SA-RA Enerji (halka arz) → BIST:SARAE
    }

    try:
        import yfinance as yf
        import pandas as pd
    except ImportError:
        print('  yfinance not installed — stock prices skipped')
        return {}

    yf_tickers  = [t for t in tickers if t not in TV_FALLBACK]
    tv_tickers  = [t for t in tickers if t in TV_FALLBACK]
    is_tickers  = [f'{t}.IS' for t in yf_tickers]
    result: dict = {}
    n_bars = min(600, (date.today() - start_date).days + 30)

    # ── Yahoo Finance ──────────────────────────────────────────────────────
    if is_tickers:
        try:
            df = yf.download(
                is_tickers,
                start=start_date.isoformat(),
                end=(end_date + timedelta(days=1)).isoformat(),
                auto_adjust=True,
                progress=False,
            )
            if not df.empty:
                close_df = df['Close'] if isinstance(df.columns, pd.MultiIndex) else \
                           df[['Close']].rename(columns={'Close': is_tickers[0]})
                for ticker in yf_tickers:
                    col = f'{ticker}.IS'
                    if col in close_df.columns:
                        series = close_df[col].dropna()
                        result[ticker] = {
                            str(idx.date()): round(float(v), 4)
                            for idx, v in series.items()
                        }
        except Exception as e:
            print(f'  yfinance error: {e}')

    # ── TradingView WebSocket fallback (no package needed, uses websocket-client) ──
    # Hem TV_FALLBACK'teki (Yahoo'da hiç olmayan) tickerlar, hem de Yahoo'nun
    # bu koşuda (rate-limit vb.) veri döndürmediği tickerlar için kullanılır.
    missing = [t for t in yf_tickers if not result.get(t)]
    for ticker in tv_tickers + missing:
        tv_sym = TV_FALLBACK.get(ticker, ticker)
        try:
            prices_tv = _fetch_tv_ws(tv_sym, 'BIST', n_bars=n_bars)
            got = {d: p for d, p in prices_tv.items() if d >= start_date.isoformat()}
            if got:
                result[ticker] = got
            elif ticker not in result:
                print(f'  TV WebSocket {ticker} ({tv_sym}): veri yok')
        except Exception as e:
            print(f'  TV WebSocket {ticker} ({tv_sym}) error: {e}')

    return result


def fetch_benchmark_prices(start_date: date, end_date: date) -> dict:
    """
    Fetch benchmark comparison series:
      - xu100 : BIST 100 index daily closes (yfinance XU100.IS)
      - altin  : Gram TRY gold daily closes (TradingView FX_IDC:XAUTRYG)
    Returns { 'xu100': {date_str: price}, 'altin': {date_str: price} }.
    """
    from datetime import timedelta
    result: dict = {'xu100': {}, 'altin': {}}

    # ── XU100 (BIST 100) via yfinance ─────────────────────────────────────
    try:
        import yfinance as yf
        df = yf.download(
            'XU100.IS',
            start=start_date.isoformat(),
            end=(end_date + timedelta(days=1)).isoformat(),
            auto_adjust=True, progress=False,
        )
        if not df.empty:
            close = df['Close']
            # With MultiIndex columns (yfinance >= 0.2.x), df['Close'] is a DataFrame
            if hasattr(close, 'columns'):
                close = close.iloc[:, 0]
            result['xu100'] = {
                str(idx)[:10]: round(float(v), 2)
                for idx, v in close.dropna().items()
            }
            print(f'  XU100: {len(result["xu100"])} data points')
    except Exception as e:
        print(f'  XU100 fetch error: {e}')

    # ── Gram TRY Altın via TradingView (FX_IDC:XAUTRYG) ──────────────────
    try:
        prices_tv = _fetch_tv_ws('XAUTRYG', 'FX_IDC', n_bars=300)
        result['altin'] = {
            d: p for d, p in prices_tv.items()
            if d >= start_date.isoformat()
        }
        print(f'  Gram Altın (XAUTRYG): {len(result["altin"])} data points')
    except Exception as e:
        print(f'  XAUTRYG TradingView error: {e}')

    return result


def build_portfolio_daily_value(trades: list, mmf_trades_all: list, mmf_daily_values: dict,
                                 stock_prices: dict) -> list:
    """
    Compute daily total portfolio value = Σ(qty_held × price) + Σ(fon değeri) + theoretical cash.

    mmf_trades_all: tüm para piyasası fonlarının (NSP+GOP+...) işlemleri, tek liste
                    (theoretical cash hesaplamasında nakit akışı olarak kullanılır).
    mmf_daily_values: {fund_code: nsp_daily_value-şeklinde liste} — her fonun günlük değeri.

    "Theoretical cash" tracks in-transit money between portfolio rotations to eliminate
    artificial dips when e.g. a fund sell settles before the replacement stocks are bought,
    or when stocks are sold and the proceeds sit idle before a fund buy.
    """
    if not any(mmf_daily_values.values()) and not stock_prices:
        return []

    # Fon başına step-function: bir tarihte fiyat yoksa son bilinen değeri taşı.
    fund_steps = {
        code: sorted({p['date']: p['value'] for p in dv}.items())
        for code, dv in mmf_daily_values.items()
    }

    def nsp_value_at(d_str: str) -> float:
        """Tüm para piyasası fonlarının o tarihteki TOPLAM değeri (isim tarihsel sebeple korundu)."""
        total = 0.0
        for steps in fund_steps.values():
            val = 0.0
            for step_d, step_v in steps:
                if step_d <= d_str:
                    val = step_v
                else:
                    break
            total += val
        return total

    # Running stock inventory (sorted trades, applied in order)
    sorted_trades = sorted(trades, key=lambda x: x['date'])
    inventory: dict = defaultdict(int)
    trade_idx = 0
    last_known_price: dict = {}   # fiyatı olmayan günlerde son bilineni taşı (dip önler)

    # ── Theoretical cash ────────────────────────────────────────────────────
    # Tracks all cash inflows (sells) and outflows (buys) by trade date.
    # This compensates for the gap when one leg of a rotation settles before the other:
    #   NSP sell (T+0) → stocks appear at trade date → theoretical_cash bridges the gap
    #   Stock sell (T) → NSP buy later → theoretical_cash bridges the reverse gap
    cash_events: list = []
    for nt in mmf_trades_all:
        amount = nt['units'] * nt['price']
        cash_events.append((nt['date'], +amount if nt['type'] == 'satis' else -amount))
    for t in trades:
        cash_events.append((t['date'], +t['amount'] if t['type'] == 'satis' else -t['amount']))
    cash_events.sort()

    # Normalise: theoretical_cash = 0 on the first trade date so that the initial
    # deposit is already "absorbed" by stock_val + nsp_val on that day.
    first_trade_date_str = sorted_trades[0]['date'] if sorted_trades else ''
    raw_at_start = sum(delta for d, delta in cash_events
                       if first_trade_date_str and d <= first_trade_date_str)
    initial_cash_offset = -raw_at_start

    if FINAL_CASH is not None and cash_events:
        final_raw = initial_cash_offset + sum(delta for _, delta in cash_events)
        initial_cash_offset += FINAL_CASH - final_raw

    def theoretical_cash_at(d_str: str) -> float:
        running = sum(delta for d, delta in cash_events if d <= d_str)
        return initial_cash_offset + running

    # Union of all dates from stock prices + tüm fonlar
    all_dates: set = set()
    for dv in mmf_daily_values.values():
        all_dates.update(p['date'] for p in dv)
    for tp in stock_prices.values():
        all_dates.update(tp.keys())
    all_dates_sorted = sorted(all_dates)

    if not all_dates_sorted:
        return []

    # First trade date — don't show before portfolio started
    first_trade_date = first_trade_date_str or all_dates_sorted[0]

    result = []
    for d_str in all_dates_sorted:
        if d_str < first_trade_date:
            continue

        # Advance inventory to include all trades up to this date
        while trade_idx < len(sorted_trades) and sorted_trades[trade_idx]['date'] <= d_str:
            t = sorted_trades[trade_idx]
            if t['type'] == 'alis':
                inventory[t['ticker']] += t['qty']
            else:
                inventory[t['ticker']] -= t['qty']
            trade_idx += 1

        # Stock value on this date — fiyatı olmayan günlerde son bilinen fiyatı taşı
        stock_val = 0.0
        for ticker, qty in inventory.items():
            if qty <= 0:
                continue
            price = stock_prices.get(ticker, {}).get(d_str)
            if price:
                last_known_price[ticker] = price
            p = last_known_price.get(ticker)
            if p:
                stock_val += qty * p

        nsp_val  = nsp_value_at(d_str)
        th_cash  = theoretical_cash_at(d_str)
        total    = round(stock_val + nsp_val + th_cash, 2)

        if total > 0:
            result.append({
                'date':        d_str,
                'stock_value': round(stock_val, 2),
                'nsp_value':   round(nsp_val, 2),
                'cash_value':  round(th_cash, 2),
                'total_value': total,
            })

    return result


def _resolve_pdf(path_hint: str) -> str:
    """path_hint'i olduğu gibi dener; bulamazsa AYNI dosya adını kullanıcının
    Downloads klasöründe arar. Eskiden burada ayrı bir 'fallback_name' string'i
    elle veriliyordu — OLD/NEW_PDF_PATH güncellenince o string unutulup eski
    dosya sessizce kullanılmaya devam ediyordu (bir kez böyle oldu). Artık
    fallback ismi path_hint'ten OTOMATİK türetiliyor, ikisi asla birbirinden
    kopamaz.
    """
    p = os.path.abspath(path_hint)
    if os.path.exists(p):
        return p
    fallback = os.path.join(os.path.expanduser('~'), 'Downloads', os.path.basename(path_hint))
    if os.path.exists(fallback):
        return fallback
    raise FileNotFoundError(f'PDF bulunamadı: {p}  (ne de {fallback})')


def main():
    old_pdf = _resolve_pdf(OLD_PDF_PATH)
    new_pdf = _resolve_pdf(NEW_PDF_PATH)

    print(f'Parsing OLD (< {CUTOVER_DATE}): {old_pdf}')
    old_rows = extract_lines(old_pdf)
    print(f'  {len(old_rows)} satır')
    (trades_old, mmf_trades_old, _mmf_hist_old, divs_old,
     balance_old, komis_old) = process(
        old_rows, date_filter=lambda d: d < CUTOVER_DATE, apply_ipo_allocations=False)

    print(f'Parsing NEW (>= {CUTOVER_DATE}): {new_pdf}')
    new_rows = extract_lines(new_pdf)
    print(f'  {len(new_rows)} satır')
    (trades_new, mmf_trades_new, _mmf_hist_new, divs_new,
     balance_new, komis_new) = process(
        new_rows, date_filter=lambda d: d >= CUTOVER_DATE, apply_ipo_allocations=True)

    trades          = trades_old + trades_new
    for p in POST_STATEMENT_TRADES:   # ekstre dışı (hesap taşındıktan sonraki) işlemler
        trades.append({'date': p['date'], 'settle_date': p['date'], 'ticker': p['ticker'],
                       'qty': p['qty'], 'price': p['price'], 'type': p['type'],
                       'amount': round(p['qty'] * p['price'], 2), 'is_rights': False, 'is_manual': True})
    for p in POST_STATEMENT_MMF_TRADES:
        mmf_trades_new.setdefault(p['code'], []).append(
            {'date': p['date'], 'units': float(p['units']), 'price': p['price'], 'type': p['type']})
    dividends       = divs_old + divs_new
    total_komis     = komis_old + komis_new
    balance_history = sorted(balance_old + balance_new, key=lambda x: x['date'])

    # Fon işlemlerini birleştir (OLD'de sadece NSP olabilir, GOP NEW'de başladı)
    mmf_trades: dict = defaultdict(list)
    for code in MMF_FUNDS:
        mmf_trades[code] = mmf_trades_old.get(code, []) + mmf_trades_new.get(code, [])
    mmf_trades = {k: v for k, v in mmf_trades.items() if v}   # boş fonu at

    print(f'Toplam: {len(trades)} hisse işlemi, '
          f'{sum(len(v) for v in mmf_trades.values())} fon işlemi ({list(mmf_trades.keys())})')

    pnl_summary, open_positions, pnl_timeline = compute_pnl(trades)

    total_realized = sum(v['realized_pnl'] for v in pnl_summary.values())
    total_divs     = sum(d['net'] for d in dividends)

    # Her fon için: pozisyon geçmişi (birleşik trade listesinden), TEFAS fiyatı, günlük değer
    mmf_position_history: dict = {}
    mmf_daily_value: dict = {}
    mmf_trades_all: list = []
    for code, code_trades in mmf_trades.items():
        units = 0.0
        hist = []
        for t in sorted(code_trades, key=lambda x: x['date']):
            units += t['units'] if t['type'] == 'alis' else -t['units']
            hist.append({'date': t['date'], 'units': round(units, 3),
                        'price': t['price'], 'value': round(units * t['price'], 2)})
        mmf_position_history[code] = hist
        mmf_trades_all.extend(code_trades)

        first_date = date.fromisoformat(hist[0]['date'])
        end_date   = date.today()
        print(f'Fetching {code} prices from TEFAS ({first_date} to {end_date})...')
        prices = fetch_mmf_prices(code, first_date, end_date)
        prices = _fill_mmf_prices(prices, hist, MANUAL_MMF_PRICES.get(code, {}))
        print(f'  Got {len(prices)} {code} price points')
        daily = build_nsp_daily_value(hist, prices)

        # TEFAS'ın veri vermediği (gap) günler için işlem fiyatından sentetik nokta ekle
        daily_dict = {e['date']: e for e in daily}
        added = 0
        for pos in hist:
            if pos['date'] not in daily_dict:
                daily.append({'date': pos['date'], 'units': round(pos['units'], 3),
                              'price': round(pos['price'], 6),
                              'value': round(pos['units'] * pos['price'], 2)})
                added += 1
        if added:
            daily.sort(key=lambda x: x['date'])
            print(f'  {code}: {added} TEFAS-boşluğu için sentetik nokta eklendi')
        mmf_daily_value[code] = daily

    def _mmf_current(code):
        dv = mmf_daily_value.get(code, [])
        if dv:
            return dv[-1]['value']
        hist = mmf_position_history.get(code, [])
        return hist[-1]['value'] if hist else 0

    # Fetch historical BIST closing prices for all traded tickers
    all_tickers = sorted({t['ticker'] for t in trades})
    if trades and all_tickers:
        first_trade_date = date.fromisoformat(sorted(trades, key=lambda x: x['date'])[0]['date'])
        print(f'Fetching BIST prices for {all_tickers} ...')
        stock_prices = fetch_stock_prices(all_tickers, first_trade_date, date.today())
        fetched = {t: len(v) for t, v in stock_prices.items()}
        print(f'  Price points: {fetched}')
        missing_tickers = [t for t in all_tickers if not stock_prices.get(t)]
        if missing_tickers:
            print(f'  UYARI: fiyat bulunamadı: {missing_tickers}')
    else:
        stock_prices = {}

    portfolio_daily_value = build_portfolio_daily_value(
        trades, mmf_trades_all, mmf_daily_value, stock_prices)
    portfolio_current_value = portfolio_daily_value[-1]['total_value'] if portfolio_daily_value else 0

    # Last known price for each ticker (for unrealized P&L of open positions)
    last_prices = {
        ticker: sorted(prices.items())[-1][1]
        for ticker, prices in stock_prices.items()
        if prices
    }

    # Fetch benchmark comparison series (XU100, Gram Altın)
    if trades:
        first_trade_date_d = date.fromisoformat(sorted(trades, key=lambda x: x['date'])[0]['date'])
        print('Fetching benchmark prices (XU100, Gram Altin)...')
        benchmark_prices = fetch_benchmark_prices(first_trade_date_d, date.today())
    else:
        benchmark_prices = {}

    first_overall = min(t['date'] for t in trades) if trades else CUTOVER_DATE.isoformat()
    last_overall  = max(r['row_date'] for r in new_rows).isoformat() if new_rows else date.today().isoformat()

    output = {
        'period':       f'{first_overall} / {last_overall}',
        'account_name': 'AHMET EMİN TAHTACI',
        'broker':       'PUSULA Yatırım',
        'summary': {
            'total_realized_pnl': round(total_realized, 2),
            'total_dividends':    round(total_divs, 2),
            'total_commission':   round(total_komis, 2),
        },
        'trades':                   trades,
        # Geriye dönük uyumluluk: nsp_* alanları sadece NSP fonuna ait kalır.
        'nsp_trades':               mmf_trades.get('NSP', []),
        'nsp_position_history':     mmf_position_history.get('NSP', []),
        'nsp_daily_value':          mmf_daily_value.get('NSP', []),
        'nsp_current_units':        mmf_position_history.get('NSP', [{'units': 0}])[-1]['units']
                                     if mmf_position_history.get('NSP') else 0,
        'nsp_current_value':        round(_mmf_current('NSP'), 2),
        # Yeni: GOP aynı şekilde ayrı alanlarda.
        'gop_trades':               mmf_trades.get('GOP', []),
        'gop_position_history':     mmf_position_history.get('GOP', []),
        'gop_daily_value':          mmf_daily_value.get('GOP', []),
        'gop_current_units':        mmf_position_history.get('GOP', [{'units': 0}])[-1]['units']
                                     if mmf_position_history.get('GOP') else 0,
        'gop_current_value':        round(_mmf_current('GOP'), 2),
        # NSP/GOP dışındaki fonlar (ör. MPK) genel yapıda — update_portfolio.py ve
        # BistPortfolio.tsx bunları kod adına bakmadan işler; yeni fon için MMF_FUNDS yeter.
        'mmf_extra': {
            code: {
                'name':             MMF_FUNDS.get(code, code),
                'trades':           mmf_trades[code],
                'position_history': mmf_position_history.get(code, []),
                'daily_value':      mmf_daily_value.get(code, []),
                'current_units':    mmf_position_history[code][-1]['units'] if mmf_position_history.get(code) else 0,
                'current_value':    round(_mmf_current(code), 2),
            }
            for code in mmf_trades if code not in ('NSP', 'GOP')
        },
        'portfolio_daily_value':    portfolio_daily_value,
        'portfolio_current_value':  round(portfolio_current_value, 2),
        'pnl_timeline':             pnl_timeline,
        'closed_trades':            compute_pnl.closed_trades,
        'balance_history':       balance_history,
        'dividends':             dividends,
        'pnl_by_ticker':   {
            k: {
                **v,
                'realized_pnl': round(v['realized_pnl'], 2),
                'buy_amount':   round(v['buy_amount'], 2),
                'sell_amount':  round(v['sell_amount'], 2),
                'avg_buy':      round(v['buy_amount'] / v['buy_qty'], 4) if v['buy_qty'] else 0,
                'avg_sell':     round(v['sell_amount'] / v['sell_qty'], 4) if v['sell_qty'] else 0,
                'pnl_pct':      round(v['realized_pnl'] / v['buy_amount'] * 100, 2) if v['buy_amount'] else 0,
            }
            for k, v in sorted(pnl_summary.items())
        },
        'open_positions':    open_positions,
        'last_prices':      last_prices,
        'benchmark_prices': benchmark_prices,
    }

    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, 'w', encoding='utf-8') as f:
        json.dump(output, f, ensure_ascii=False, indent=2, default=str)

    print(f'Trades: {len(trades)}  Dividends: {len(dividends)}')
    print(f'Open positions: {list(open_positions.keys())}')
    print(f'Total realized P&L: {total_realized:,.2f} TL')
    print(f'Total dividends:    {total_divs:,.2f} TL')
    print(f'Total commission:   {total_komis:,.2f} TL')
    for code in mmf_trades:
        print(f'{code} daily points: {len(mmf_daily_value.get(code, []))} | '
              f'Current: {_mmf_current(code):,.2f} TL')
    print(f'Portfolio daily points: {len(portfolio_daily_value)} | Current: {portfolio_current_value:,.2f} TL')
    print(f'Period: {output["period"]}')
    print(f'Written: {OUT_PATH}')


if __name__ == '__main__':
    main()
