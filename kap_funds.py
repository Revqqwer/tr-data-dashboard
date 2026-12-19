# -*- coding: utf-8 -*-
"""
KAP fon "Portföy Dağılım Raporu" toplayıcı + ayrıştırıcı (KAP'ın kamuya açık uç noktaları).

Akış (fon başına):
  1) fon listesi    : GET /tr/YatirimFonlari/<TİP>  (tablo satırları: kod, permalink, ad)
  2) fon kimlikleri : GET /tr/fon-bildirimleri/<permalink>  -> mkkMemberOid (fon kimliği) +
                      bildirim konuları içinden "Portföy Dağılım Raporu" konu kimliği
  3) rapor listesi  : GET /tr/api/disclosure/filter/FILTERYFBF/<fon>/<konu>/<gün>
  4) ek + PDF       : GET /tr/api/notification/attachment-detail/<index>  ->  /tr/api/file/download/<objId>
  5) ayrıştırma     : "A.PAY" bölümü satırları -> hisse bazında lot, değer, ağırlık, ortalama maliyet

Emeklilik fonları (EYF) KAP'ta bu raporu yayımlamaz; yalnızca YF, BYF, YYF taranır.
Para piyasası / likit / borçlanma araçları fonları hisse taşımadığı için atlanır.

Veri data/kap_fund_holdings.db'ye yazılır (gitignore). İstekler kısıtlı hızda yapılır.

CLI:
    python kap_funds.py discover                 # fon listesi + kimlikler (önbellekli, devam eder)
    python kap_funds.py run [--days 130] [--budget 60] [--workers 2]
    python kap_funds.py monthly [--budget 240]   # PA günlük görevi: eksik fonları tamamlar (bitmişse istek atmaz)
    python kap_funds.py fund MAC                 # tek fon
    python kap_funds.py status
"""
import argparse
import html
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime

BASE = 'https://www.kap.org.tr/tr'
HEADERS = {'User-Agent': 'Mozilla/5.0 (3nfinans fon takip)', 'Accept-Language': 'tr'}
FUND_TYPES = ('YF', 'BYF', 'YYF')
SKIP_NAME = re.compile(r'PARA P[İI]YASASI|L[İI]K[İI]T|BORÇLANMA ARAÇLARI|KISA VADEL[İI] BORÇ', re.I)
RATE_SLEEP = 1.2            # her istekten sonra (worker başına)

_ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(_ROOT, 'data', 'kap_fund_holdings.db')

SCHEMA = """
CREATE TABLE IF NOT EXISTS kap_funds (
    code TEXT PRIMARY KEY, name TEXT, type TEXT, permalink TEXT,
    oid TEXT, subject_oid TEXT,
    status TEXT,                       -- NULL: çözülmedi | ok | no_report | skipped | error
    last_checked TEXT
);
CREATE TABLE IF NOT EXISTS kap_reports (
    fund_code TEXT NOT NULL, period TEXT NOT NULL,            -- period: YYYY-MM (rapor ayı)
    disclosure_index INTEGER, published TEXT, fund_value REAL, stock_pct REAL,
    PRIMARY KEY (fund_code, period)
);
CREATE TABLE IF NOT EXISTS kap_holdings (
    fund_code TEXT NOT NULL, period TEXT NOT NULL, stock TEXT NOT NULL,
    isin TEXT, name TEXT, lots REAL, value REAL, weight_pct REAL, avg_cost REAL,
    PRIMARY KEY (fund_code, period, stock)
);
CREATE INDEX IF NOT EXISTS idx_kh_stock ON kap_holdings (stock, period);
CREATE INDEX IF NOT EXISTS idx_kh_period ON kap_holdings (period);
-- VİOP vadeli pozisyonları (rapordaki "TÜREV / Futures" bölümü). side: 'short' (Kısa) | 'long' (Uzun) | NULL (belirtilmemiş)
CREATE TABLE IF NOT EXISTS kap_derivs (
    fund_code TEXT NOT NULL, period TEXT NOT NULL, contract TEXT NOT NULL,
    underlying TEXT, expiry TEXT, side TEXT, contracts REAL, price REAL, settle REAL, notional REAL,
    PRIMARY KEY (fund_code, period, contract, side)
);
CREATE INDEX IF NOT EXISTS idx_kd_under ON kap_derivs (underlying, period);
"""

_rate_lock = threading.Lock()
PARSER_VERSION = 6            # ayrıştırıcı iyileşince artır: eski sürümle ayrıştırılan boş raporlar yeniden denenir

_CLASS_RULES = (              # (sınıf, ad içinde aranacak kalıplar) — ilk eşleşen kazanır
    ('BYF', ('BORSA YATIRIM FONU',)),
    ('Fon Sepeti', ('FON SEPETİ', 'FON SEPETI')),
    ('Serbest', ('SERBEST',)),
    ('Hisse Senedi Yoğun', ('HİSSE SENEDİ', 'HISSE SENEDI')),
    ('Değişken', ('DEĞİŞKEN', 'DEGISKEN')),
    ('Karma', ('KARMA',)),
    ('Endeks', ('ENDEKS',)),
    ('Altın / Kıymetli Maden', ('ALTIN', 'KIYMETLİ MADEN', 'GÜMÜŞ', 'PLATİN')),
    ('Borçlanma Araçları', ('BORÇLANMA ARAÇLARI', 'BORCLANMA ARACLARI')),
    ('Para Piyasası / Likit', ('PARA PİYASASI', 'PARA PIYASASI', 'LİKİT', 'LIKIT')),
    ('Katılım', ('KATILIM',)),
    ('Yabancı', ('YABANCI', 'FUNDS', ' SICAV')),
)


def classify(name: str) -> str:
    """Fon adından klasman (KAP fon adında sınıf ifadesi geçer: '(HİSSE SENEDİ YOĞUN FON)', 'SERBEST FON' vb.)."""
    u = (name or '').upper()
    for cls, keys in _CLASS_RULES:
        if any(k in u for k in keys):
            return cls
    return 'Diğer'


# Hisse taşıması beklenmeyen sınıflar: yeniden ayrıştırmada atlanır
_NO_STOCK_CLASSES = ('Fon Sepeti', 'Borçlanma Araçları', 'Para Piyasası / Likit', 'Altın / Kıymetli Maden')


def _get(path: str, raw=False, tries=5):
    url = path if path.startswith('http') else f'{BASE}/{path}'
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=60) as r:
                data = r.read()
            time.sleep(RATE_SLEEP)
            return data if raw else json.loads(data.decode('utf-8'))
        except urllib.error.HTTPError as e:
            last = e
            # 429 (istek sınırı): uzun bekle ve tekrar dene
            time.sleep(45 * (i + 1) if e.code == 429 else 2 * (i + 1))
        except Exception as e:                       # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f'{url}: {last}')


# ── Fon keşfi ───────────────────────────────────────────────────────────────
def list_funds(fund_type: str) -> list:
    raw = _get(f'https://www.kap.org.tr/tr/YatirimFonlari/{fund_type}', raw=True).decode('utf-8', 'ignore')
    s = html.unescape(raw)
    out = {}
    for m in re.finditer(r'<a href="/tr/fon-bilgileri/ozet/([^"]+)"><span[^>]*>([A-Z0-9]+)</span></a></td>'
                         r'<td[^>]*><a href="[^"]+">([^<]*)</a>', s):
        out[m.group(2)] = {'code': m.group(2), 'permalink': m.group(1), 'name': m.group(3).strip(), 'type': fund_type}
    return list(out.values())


def resolve_fund(permalink: str):
    """(fon kimliği, 'Portföy Dağılım Raporu' konu kimliği) — konu yoksa ikincisi None."""
    raw = _get(f'https://www.kap.org.tr/tr/fon-bildirimleri/{permalink}', raw=True).decode('utf-8', 'ignore')
    s = html.unescape(raw).replace('\\"', '"')
    oid = (re.findall(r'"mkkMemberOid":"([0-9A-Fa-f]{32})"', s) or [None])[0]
    subj = None
    for val, label in re.findall(r'\{"value":"([0-9a-f]{32})","label":"([^"]+)"\}', s):
        if label.strip() == 'Portföy Dağılım Raporu':
            subj = val
            break
    return oid, subj


def fund_reports(oid: str, subject: str, days: int) -> list:
    items = _get(f'api/disclosure/filter/FILTERYFBF/{oid}/{subject}/{min(days, 365)}')   # KAP 365 günden fazlasında boş liste döner
    res = []
    for it in items:
        b = it['disclosureBasic']
        # Yalnızca aylık raporlar (haftalık raporların 'dönem' numarası 13+ olur)
        if b.get('title') != 'Portföy Dağılım Raporu' or not b.get('year') or not b.get('donem') or int(b['donem']) > 12:
            continue
        res.append({'index': b['disclosureIndex'], 'published': b['publishDate'],
                    'period': f"{b['year']}-{int(b['donem']):02d}"})
    return res


class NoPdf(RuntimeError):
    """Duyuruda PDF eki yok: fon (nitelikli yatırımcı fonu vb.) portföy dağılım raporu yükümlülüğünden muaf; okunacak veri yok."""


def _pdf_ids(disclosure_index: int) -> list:
    det = _get(f'api/notification/attachment-detail/{disclosure_index}')
    ids = []

    def walk(o):
        if isinstance(o, dict):
            if 'objId' in o and str(o.get('fileExtension', 'pdf')).lower() == 'pdf':
                ids.append(o['objId'])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(det)
    if not ids:
        raise NoPdf(f'{disclosure_index}: PDF eki yok')
    return list(dict.fromkeys(ids))


def report_pdf(disclosure_index: int) -> bytes:
    return _get(f'api/file/download/{_pdf_ids(disclosure_index)[0]}', raw=True)


# ── PDF ayrıştırma ──────────────────────────────────────────────────────────
def _num(s: str) -> float:
    return float(s.replace('.', '').replace(',', '.').replace('%', ''))      # Türkçe (eski ad)


_pdf_lock = threading.Lock()      # PDFium iş parçacığı güvenli DEĞİL (çoklu iş parçacığında çöker)
_heavy_lock = threading.Lock()    # pdfplumber / OCR: bellek yiyen okumalar aynı anda tek tane

MEM_LIMIT_MB = int(os.environ.get('KAP_MEM_LIMIT_MB', '1400'))   # PA hesap sınırı 3 GB; süreç bunu aşmadan kendini bitirir


def _rss_mb() -> float:
    """Sürecin bellek kullanımı (MB); /proc yoksa (Windows) 0."""
    try:
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    return 0.0


def _mem_ok(log=None) -> bool:
    """Bellek sınırı aşıldıysa False: yeni iş başlatılmaz, süreç temiz kapanır (saatlik görev taze süreçle devam eder)."""
    m = _rss_mb()
    if m > MEM_LIMIT_MB:
        if log:
            log(f'bellek {m:.0f} MB > {MEM_LIMIT_MB} MB: yeni iş başlatılmıyor, süreç kapanıyor (sonraki çalıştırma devam eder)')
        return False
    return True


def _pdf_lines(pdf_bytes: bytes) -> list:
    try:
        import pypdfium2 as pdfium
        with _pdf_lock:
            pdf = pdfium.PdfDocument(pdf_bytes)
            lines = []
            for i in range(len(pdf)):
                page = pdf[i]
                tp = page.get_textpage()
                lines += tp.get_text_range().replace('\r', '').split('\n')
                tp.close()
                page.close()
            pdf.close()
        return lines
    except ImportError:
        import pdfplumber
        lines = []
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
            for pg in p.pages:
                lines += (pg.extract_text() or '').split('\n')
        return lines


_DATE = re.compile(r'^\d{2}\.\d{2}\.\d{4}$')
_NUM = r'(-?\d[\d.]*,\d+)'                     # eksi: takası bekleyen satış satırı (net pozisyondan düşülür)
# Şablon B satırı:  TL [ISIN] nominal maliyet gg/aa/yy seansNo fiyat değer grup% ara% toplam%
_ROW_B = re.compile(r'^TL\s+(?:(TR[A-Z0-9]{9}\d)\s+)?' + _NUM + r'\s+' + _NUM + r'\s+(\d{2}/\d{2}/\d{2,4})\s+(?:[^\s,]+\s+)?'
                    + _NUM + r'\s+' + _NUM + r'\s+' + _NUM + r'\s+' + _NUM + r'\s+' + _NUM + r'$')
# Şablon C (Ziraat): 'sıra KOD.E ŞİRKET nominal değer oran% fiyat'   (sayılar Türkçe: 1.400.001,000)
_ROW_C = re.compile(r'^\s*\d+\s+([A-Z0-9]{3,6})\.E\s+(.*?)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s*$')
# Şablon D (Yapı Kredi): 'KOD ISIN ŞİRKET nominal değer oran'   (sayılar İngilizce: 600,200.00)
_ROW_D = re.compile(r'^([A-Z0-9]{3,6})\s+(TR[A-Z0-9]{9}\d)\s+(.+?)\s+(\d[\d,]*\.\d+)\s+(\d[\d,]*\.\d+)\s+(\d[\d,]*\.\d+)\s*$')
_ISIN = re.compile(r'^TR[A-Z0-9]{9}\d$')
# Şablon H (İş/AK Portföy vb.): 'KOD TL [ŞİRKET] ISIN nominal maliyet gg/aa/yy fiyat değer grup% ara% toplam%'
_N = r'(-?\d[\d.,]*)'
_ROW_H = re.compile(r'^([A-Z0-9]{3,6})\s+TL\s+(?:(.*?)\s+)?(TR[A-Z0-9]{9}\d)\s+' + _N + r'\s+' + _N + r'\s+(\d{2}/\d{2}/\d{2,4})\s+(?:\d{8,}\s+)?'
                    + _N + r'\s+' + _N + r'\s+' + _N + r'\s+' + _N + r'\s+' + _N + r'$')
_tickers_cache = None


def _num_tr(s: str) -> float:
    return float(s.replace('.', '').replace(',', '.').replace('%', ''))


def _num_en(s: str) -> float:
    return float(s.replace(',', '').replace('%', ''))


def _num_auto(s: str) -> float:
    """Biçimi kendisi çözer: hem ',' hem '.' varsa sonuncusu ondalıktır."""
    s = s.strip().replace('%', '')
    if ',' in s and '.' in s:
        return _num_en(s) if s.rfind('.') > s.rfind(',') else _num_tr(s)
    if ',' in s:
        return _num_en(s) if re.fullmatch(r'\d{1,3}(,\d{3})+', s) else _num_tr(s)
    if '.' in s:
        return _num_tr(s) if re.fullmatch(r'\d{1,3}(\.\d{3})+', s) else float(s)
    return float(s)


def _doc_num(lines):
    """Belgenin sayı biçimi: İngilizce (1,234.56) ağırlıklıysa _num_en, değilse _num_tr."""
    en = tr = 0
    for l in lines:
        en += bool(re.search(r'\d{1,3}(,\d{3})+\.\d{2}\b', l))
        tr += bool(re.search(r'\d{1,3}(\.\d{3})+,\d{2}\b', l))
    return _num_en if en > tr else _num_tr


def _tickers() -> set:
    """Hisse kodu doğrulama kümesi: BofA/AKD verisindeki kodlar + daha önce ayrıştırılanlar."""
    global _tickers_cache
    if _tickers_cache is None:
        t = set()
        for path, q in ((os.path.join(_ROOT, 'data', 'bofa_akd.db'), "SELECT DISTINCT code FROM bofa_daily WHERE code NOT LIKE '%.F'"),
                        (DB_PATH, 'SELECT DISTINCT stock FROM kap_holdings')):
            try:
                c = sqlite3.connect(path)
                t |= {r[0] for r in c.execute(q)}
                c.close()
            except Exception:                        # noqa: BLE001
                pass
        _tickers_cache = t
    return _tickers_cache


def _add(agg, code, isin, name, nominal, cost, value, pct):
    a = agg.setdefault(code, {'stock': code, 'isin': isin, 'name': name, 'lots': 0.0, 'value': 0.0,
                              'weight_pct': 0.0, 'cost_x_lot': 0.0, 'cost_lots': 0.0})
    if isin and not a['isin']:
        a['isin'] = isin
    if len(name or '') > len(a['name'] or ''):
        a['name'] = name
    a['lots'] += nominal
    a['value'] += value
    a['weight_pct'] += pct
    if cost is not None and nominal > 0:       # bazı şablonlarda alış maliyeti yok; eksi (satış) satırı maliyeti bozmasın
        a['cost_x_lot'] += cost * nominal
        a['cost_lots'] += nominal


def _parse_a(lines, num) -> dict:
    """Şablon A: 'KOD.E  ŞİRKET ADI  ISIN ... nominal maliyet gg.aa.yyyy ... değer grup% toplam%'"""
    agg = {}
    for ln in lines:
        t = ln.split()
        if len(t) < 12 or not re.match(r'^[A-Z0-9]+\.[A-Z]$', t[0]):
            continue
        if not (t[-1].endswith('%') and t[-2].endswith('%')):
            continue
        isin = next((x for x in t if _ISIN.match(x)), None)
        di = next((i for i, x in enumerate(t) if _DATE.match(x)), None)
        if not isin or di is None or di < 3:
            continue
        try:
            nominal, cost = num(t[di - 2]), num(t[di - 1])
            value, pct = num(t[-3]), num(t[-1])
        except ValueError:
            continue
        _add(agg, t[0].split('.')[0], isin, ' '.join(t[1:t.index(isin)]), nominal, cost, value, pct)
    return agg


def _parse_b(lines, num) -> dict:
    """Şablon B: 'KOD ŞİRKET' satırı + ad parçaları + 'TL [ISIN] nominal maliyet gg/aa/yy ... değer % % %' satırı."""
    tick = _tickers()
    # Yalnızca ilk hisse bölümü ('HİSSE SENETLERİ' … 'GRUP TOPLAMI'): aynı biçimli satırlar alım/satım listelerinde
    # ve diğer gruplarda da var; bölüm dışı satırlar son hisseye eklenip oranı şişiriyordu (BHI/LPH).
    sec = None
    hs = [i for i, l in enumerate(lines) if re.match(r'^\s*H.SSE SENETLER.\s*$', l, re.I)]
    for h in hs:
        e = next((j for j in range(h + 1, len(lines)) if re.search(r'GRUP TOPLAM', lines[j], re.I)), len(lines))
        ms = [m for m in (_ROW_B.match(lines[j].strip()) for j in range(h, e)) if m]
        if ms and all(not m.group(1) or m.group(1)[:3] in ('TRA', 'TRE') for m in ms):   # pay ISIN'leri
            sec = (h, e)
            break
    agg, cur, cur_name = {}, None, ''
    for i, ln in enumerate(lines):
        if sec and not (sec[0] <= i < sec[1]):
            continue
        t = ln.split()
        # sayfa sonunda ad ile değer satırı yapışık: 'TUCLK TUĞÇELİK ALÜMİNYU TL TRE… 200.000,00 …' / 'TSKB TÜRKİYE SINAİ TL 50.000,00 …'
        #   ya da 'SASA TL SASA TRASASAW91E4 -6.747.900,00 …' (eksi satış satırı)
        g = re.search(r'\sTL\s+(?:[^\s\d,]+\s+)*?(TR[A-Z0-9]{9}\d\s+)?(-?\d[\d.]*,\d+\s.*)$', ln)
        row = 'TL ' + (g.group(1) or '') + g.group(2) if g else None
        g = g if g and _ROW_B.match(row.strip()) else None
        if t and (len(t) >= 2) and not re.match(r'^\d', t[0]) and (
                t[0] in tick or (g and re.match(r'^[A-Z][A-Z0-9]{2,5}$', t[0]) and t[0] not in ('TL', 'GRUP'))):
            cur, cur_name = t[0], ' '.join(t[1:])
            if not g:
                continue
            cur_name = ln[:g.start()].split(None, 1)[1] if len(ln[:g.start()].split()) > 1 else t[0]
            ln = row
        elif g and not ln.lstrip().startswith('TL'):         # 'SINAİ TL 50.000,00 …': adın son parçası değer satırına yapışık
            ln = row
        m = _ROW_B.match(ln.strip())
        if not m or not cur:
            continue
        isin, nominal, cost, _d, _price, value, _g, _mid, tot = m.groups()
        if not isin:                                   # ISIN bir alt/üst satırda olabilir
            for j in (i + 1, i - 1):
                if 0 <= j < len(lines) and _ISIN.match(lines[j].strip()):
                    isin = lines[j].strip()
                    break
        try:
            _add(agg, cur, isin, cur_name, num(nominal), num(cost), num(value), num(tot))
        except ValueError:
            continue
    return agg


def _parse_c(lines, num) -> dict:
    """Şablon C (Ziraat): 'sıra KOD.E ŞİRKET nominal değer oran% fiyat' — maliyet yok; '.F' (fon) satırları atlanır."""
    agg = {}
    for ln in lines:
        m = _ROW_C.match(ln)
        if not m:
            continue
        code, name, nominal, value, pct, _price = m.groups()
        try:
            _add(agg, code, None, name, _num_tr(nominal), None, _num_tr(value), _num_tr(pct))
        except ValueError:
            continue
    return agg


def _parse_d(lines, num) -> dict:
    """Şablon D (Yapı Kredi): 'KOD ISIN ŞİRKET nominal değer oran' — İngilizce sayılar; yalnızca 'A) HİSSE SENETLERİ' bölümü."""
    agg, inside = {}, False
    for ln in lines:
        u = ln.strip().upper().replace('İ', 'I')
        if re.match(r'^A\)\s*HISSE SENETLERI', u):
            inside = True
            continue
        if inside and re.match(r'^[B-Z]\)\s*\S', u):
            inside = False
        if not inside:
            continue
        m = _ROW_D.match(ln.strip())
        if not m:
            continue
        code, isin, name, nominal, value, pct = m.groups()
        try:
            _add(agg, code, isin, name, _num_en(nominal), None, _num_en(value), _num_en(pct))
        except ValueError:
            continue
    return agg


def _fund_value(lines, num):
    for ln in lines:
        m = re.search(r'TOPLAM DE.ER:\s*\(TL\)\s*([\d.,]+)', ln)
        if m:
            try:
                return _num_auto(m.group(1))
            except ValueError:
                return None
    for ln in lines:                                     # "IV-FON TOPLAM DEĞERİ TABLOSU" → "FON TOPLAM DEĞERİ 333.612.732,89 100,00 %"
        m = re.search(r'FON TOPLAM DE.ER.\s+([\d.]+,\d{2})\s+100', ln)
        if m:
            return _num_tr(m.group(1))
    for ln in lines:                                     # "E - FON TOPLAM DEĞERİ : 903.961.208,600" / "FON TOPLAM DEĞERİ 204,005,290.87"
        m = re.search(r'(?:FON TOPLAM DE.ER.|TOPLAM DE.ER/NET VARLIK(?: DE.ER.)?)\s*:?\s*(\d{1,3}(?:[.,]\d{3})+[.,]\d{2,3})\s*$', ln.strip())
        if m:
            try:
                v = _num_auto(m.group(1))
                if v > 1000:
                    return v
            except ValueError:
                pass
    return None


# VİOP vadeli satırı: 'F_AKBNK0726 TL TRVXIST05JN1 3.150,00 79,470000 30/06/26 80105125 79,220000 24.954.300,00 ...'
_FUT_ROW = re.compile(r'^(F_[A-Z0-9]+)\s+TL\s+\S+\s+([\d.]+,\d+)\s+([\d.]+,\d+)\s+\d{2}/\d{2}/\d{2,4}\s+\S+\s+([\d.]+,\d+)\s+([\d.]+,\d{2})')
_FUT_CODE = re.compile(r'^F_([A-Z]+?\d*?)(\d{2})(\d{2})(?:N\d+)?$')      # F_AKBNK0726 / F_BIMAS0726N1 / F_XU0300826


_FUT_PAREN = re.compile(r'F_[A-Z0-9]+\s*\((UZUN|KISA|KıSA|KİSA)\)', re.I)


def _undouble(t: str) -> str:
    """Kalın yazı PDF'te harfleri ikiler: '2255,,0000' → '25,00'."""
    return t[::2] if len(t) >= 4 and len(t) % 2 == 0 and t[::2] == t[1::2] else t


def _parse_derivs_rows(pdf_bytes: bytes) -> list:
    """
    Ziraat/Ünlü tipi raporlar: 'O) VİOP İŞLEMLERİ' altında tek satır
      'TRY Uzun 31.12.2026 62 F_XU0301226 (UZUN) 0,00 0 25,00 14.336,08 30.10.2026 0,00 0,00 14.108,00 3.527.000,00 ...'
    (62 = vadeye kalan gün; kontrat = ilk sıfır olmayan sayı; uzlaşma = işlem tarihinden sonraki ilk sıfır olmayan sayı).
    Metin katmanında sütunlar dağıldığı için pdfplumber kelime koordinatlarıyla satır kurulur.
    Nominal = kontrat × uzlaşma × çarpan (endeks 10, pay 100).
    """
    import pdfplumber
    out = []
    with _heavy_lock, pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
        for pg in p.pages:
            ws = pg.extract_words()
            for h in [w for w in ws if w['text'].startswith('F_')]:
                row = [_undouble(w['text']) for w in sorted((w for w in ws if abs(w['top'] - h['top']) < 4), key=lambda w: w['x0'])]
                i = row.index(_undouble(h['text']))
                side_tok = (row[i + 1] if i + 1 < len(row) else '').upper().replace('İ', 'I').replace('ı', 'I')
                side = 'long' if 'UZUN' in side_tok else ('short' if 'KISA' in side_tok else None)
                if side is None:
                    continue
                rest = row[i + 2:]
                nums, date_seen, settle = [], False, None
                for t in rest:
                    m = re.match(r'^([\d.,]+?)(\d{2}[./]\d{2}[./]\d{2,4})?$', t)
                    if not m:
                        continue
                    try:
                        v = _num_auto(m.group(1)) if m.group(1) else None
                    except ValueError:
                        v = None
                    if date_seen and v and settle is None and not re.fullmatch(r'\d{2}[./]\d{2}[./]\d{2,4}', t):
                        settle = v
                    if m.group(2) or re.fullmatch(r'\d{2}[./]\d{2}[./]\d{2,4}', t):
                        date_seen = True
                    elif v is not None and not date_seen:
                        nums.append(v)
                contracts = next((v for v in nums if v), None)
                code = row[i]
                cm = _FUT_CODE.match(code)
                if not (contracts and settle and cm):
                    continue
                und = cm.group(1)
                mult = 10 if und.startswith('X') else 100
                out.append({'contract': code, 'underlying': und, 'expiry': f'20{cm.group(3)}-{cm.group(2)}', 'side': side,
                            'contracts': contracts, 'price': None, 'settle': settle, 'notional': contracts * settle * mult})
    return out


def _derivs_all(lines, pdf_bytes) -> list:
    ds = _parse_derivs(lines)
    if not ds and pdf_bytes and any(_FUT_PAREN.search(l) for l in lines):
        try:
            ds = _parse_derivs_rows(pdf_bytes)
        except Exception:                                  # noqa: BLE001
            ds = []
    return ds


def _parse_derivs(lines) -> list:
    """Vadeli (futures) pozisyonları. Yön, tablodaki 'Kısa' / 'Uzun' alt başlığından okunur."""
    out, side = [], None
    for ln in lines:
        t = ln.strip()
        u = t.upper().replace('İ', 'I').replace('ı', 'I')
        if u in ('KISA', 'SHORT', 'KISA POZISYON'):
            side = 'short'
            continue
        if u in ('UZUN', 'LONG', 'UZUN POZISYON'):
            side = 'long'
            continue
        m = _FUT_ROW.match(t)
        if not m:
            continue
        code = m.group(1)
        cm = _FUT_CODE.match(code)
        try:
            out.append({'contract': code, 'underlying': cm.group(1) if cm else None,
                        'expiry': f'20{cm.group(3)}-{cm.group(2)}' if cm else None, 'side': side,
                        'contracts': _num_tr(m.group(2)), 'price': _num_tr(m.group(3)),
                        'settle': _num_tr(m.group(4)), 'notional': _num_tr(m.group(5))})
        except ValueError:
            continue
    return out


# Şablon E (Aktif): tek satırda 'KOD ... ISIN nominal maliyet gg/aa/yy seans fiyat değer % % %'
_ROW_E = re.compile(r'^([A-Z0-9]{3,6})\s+.*?(TR[A-Z0-9]{9}\d)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+\d{2}/\d{2}/\d{2,4}\s+\S+\s+'
                    r'(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)\s+(\d[\d.]*,\d+)$')
# Şablon F (Astra/Ata/Atlas/...): 'KOD ŞİRKET nominal değer oran%'  (oran % ile başlayabilir/bitebilir; sayılar TR ya da EN)
_ROW_F = re.compile(r'^([A-Z0-9]{3,6})\s+(.+?)\s+(\d[\d.,]*\d)\s+(\d[\d.,]*\d)\s+%?\s?(\d[\d.,]*\d)\s?%?$')


def _parse_e(lines, num) -> dict:
    agg = {}
    tick = _tickers()
    for ln in lines:
        m = _ROW_E.match(ln.strip())
        if not m or (tick and m.group(1) not in tick):
            continue
        code, isin, nominal, cost, _price, value, _g, _mid, tot = m.groups()
        try:
            _add(agg, code, isin, code, _num_tr(nominal), _num_tr(cost), _num_tr(value), _num_tr(tot))
        except ValueError:
            continue
    return agg


def _parse_f(lines, num) -> dict:
    """Hisse kodu (bilinen kodlar) + ad + nominal + değer + oran. Ondalık biçimi belgeye göre (TR/EN)."""
    agg = {}
    tick = _tickers()
    if not tick:
        return agg
    for ln in lines:
        s0 = ln.strip()
        if '%' not in s0:
            continue
        m = _ROW_F.match(s0)
        if not m or m.group(1) not in tick:
            continue
        code, name, nominal, value, pct = m.groups()
        try:
            _add(agg, code, None, name, num(nominal), None, num(value), num(pct))
        except ValueError:
            continue
    return agg


# Şablon G (OCR'lı/taranmış raporlar): 'KOD ŞİRKET ISIN nominal değer grup% toplam%' (yüzde işareti okunmayabilir;
# OCR kod ile adı bitiştirebilir: 'TUPRSTUPRAS-TURKiYE...' → kod bilinen hisse kodlarından ayrılır)
_ROW_G = re.compile(r'^(.+?)\s+(TR[A-Z0-9]{9,10})\s+(\d[\d.,]*\d)\s+(\d[\d.,]*\d)\s+(\d[\d.,]*\d)\s*%?\s+(\d[\d.,]*\d)\s*%?$')


def _split_code(head: str, tick: set):
    """('KOD ad ...' | 'KODad...') → (kod, ad); kod bilinen hisse kodlarında değilse (None, None)."""
    parts = head.split(None, 1)
    first = parts[0]
    if first in tick:
        return first, (parts[1] if len(parts) > 1 else '')
    for n in (6, 5, 4, 3):                            # bitişik yazılmış: en uzun eşleşen kod
        if len(first) > n and first[:n] in tick and first[:n].isalnum():
            rest = first[n:] + (' ' + parts[1] if len(parts) > 1 else '')
            return first[:n], rest
    return None, None


def _parse_g(lines, num) -> dict:
    agg = {}
    tick = _tickers()
    if not tick:
        return agg
    for ln in lines:
        m = _ROW_G.match(ln.strip())
        if not m:
            continue
        head, isin, nominal, value, _grp, tot = m.groups()
        if isin.startswith('TRY'):                    # TRY... = yatırım fonu payı, hisse değil
            continue
        code, name = _split_code(head, tick)
        if not code:
            continue
        try:
            _add(agg, code, isin[:12], name, num(nominal), None, num(value), num(tot))
        except ValueError:
            continue
    return agg


def _parse_h(lines, num) -> dict:
    """Şablon H: satır başında hisse kodu + 'TL' (ticker-ilk düzen). Repo teminat satırları (değer 0) atlanır."""
    tick = _tickers()
    agg = {}
    for ln in lines:
        m = _ROW_H.match(ln.strip())
        if not m or m.group(1) not in tick:
            continue
        code, name, isin, nominal, cost, _d, _price, value, _g, _mid, tot = m.groups()
        if re.search(r'\d{2}/\d{2}/\d{2}', name or ''):
            continue
        try:
            v = num(value)
            if v <= 0:
                continue
            _add(agg, code, isin, name or '', num(nominal), num(cost), v, num(tot))
        except ValueError:
            continue
    return agg


_ROW_I = re.compile(r'^([A-Z0-9]{3,6})\s+(\d[\d.,]*)\s+(\d[\d.,]*)\s+%?\s*(\d[\d.,]*)\s*%?$')


def _parse_i(lines, num) -> dict:
    """Şablon I (Rota vb.): 'KOD nominal değer oran%' — yalnızca 4 parçalı, oranı olan satırlar; maliyet yok."""
    tick = _tickers()
    agg = {}
    for ln in lines:
        t = ln.strip()
        if '%' not in t:
            continue
        m = _ROW_I.match(t)
        if not m or m.group(1) not in tick:
            continue
        code, nominal, value, pct = m.groups()
        try:
            n_, v_, p_ = num(nominal), num(value), num(pct)
        except ValueError:
            continue
        if v_ <= 0 or not (0 < p_ <= 100):
            continue
        _add(agg, code, None, '', n_, None, v_, p_)
    return agg


_PARSERS = (_parse_a, _parse_b, _parse_c, _parse_d, _parse_e, _parse_f, _parse_g, _parse_h, _parse_i)


# ── OCR (taranmış/görüntü PDF'ler) ──────────────────────────────────────────
_ocr_lock = threading.Lock()
_ocr_engine = None


def _ocr_lines(pdf_bytes: bytes, maxpages: int = 12) -> list:
    """Metin katmanı olmayan PDF'i OCR ile okur; kutuları y konumuna göre satırlara dizer. OCR kütüphanesi yoksa []."""
    global _ocr_engine
    try:
        import numpy as np
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except Exception:                                # noqa: BLE001
        return []
    out = []
    with _heavy_lock, _pdf_lock, _ocr_lock:                   # PDFium ve OCR motoru tek iş parçacığında
        if _ocr_engine is None:
            _ocr_engine = RapidOCR()
        pdf = pdfium.PdfDocument(pdf_bytes)
        for i in range(min(maxpages, len(pdf))):
            page = pdf[i]
            w = page.get_width()
            scale = max(1.0, min(3.0, 1900.0 / w))   # ~1900 px genişlik: hızlı ve okunaklı
            img = page.render(scale=scale).to_pil().convert('RGB')
            page.close()
            arr = np.array(img)
            del img
            res, _ = _ocr_engine(arr)
            del arr
            boxes = []
            for b in (res or []):
                ys = [pt[1] for pt in b[0]]
                xs = [pt[0] for pt in b[0]]
                boxes.append({'y': sum(ys) / 4, 'h': max(ys) - min(ys), 'x': min(xs), 't': b[1].strip()})
            boxes.sort(key=lambda b: b['y'])
            row, last_y, hs = [], None, [b['h'] for b in boxes] or [10]
            tol = 0.6 * sorted(hs)[len(hs) // 2]
            for b in boxes:
                if last_y is not None and abs(b['y'] - last_y) > tol:
                    out.append(' '.join(x['t'] for x in sorted(row, key=lambda z: z['x'])))
                    row = []
                row.append(b)
                last_y = b['y'] if not row[:-1] else last_y
            if row:
                out.append(' '.join(x['t'] for x in sorted(row, key=lambda z: z['x'])))
        pdf.close()
    import gc
    gc.collect()
    return out


def _plumber_lines(pdf_bytes: bytes, maxpages: int = 40) -> list:
    """İkinci okuma: sayfadaki konuma göre satır kurar (sütun sütun yazılmış PDF'lerde satırlar doğru gelir)."""
    try:
        import pdfplumber
    except ImportError:
        return []
    out = []
    try:
        with _heavy_lock, pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
            for pg in p.pages[:maxpages]:
                out += (pg.extract_text() or '').split('\n')
                pg.flush_cache()                     # sayfa nesneleri birikip belleği şişirmesin
    except Exception:                                # noqa: BLE001
        return []
    import gc
    gc.collect()
    return out


_NUM_TL_TOKEN = re.compile(r'^-?\d[\d.]*,\d+$')


def _parse_wordtable(pdf_bytes: bytes) -> dict:
    """Son çare: bazı raporlarda şirket adı yazı tipi yüzünden harf harf ayrık basılıyor, metin çıkarımı
    (extract_text) bunları başka satırların harfleriyle karıştırıp anlamsız çorbaya çeviriyor. Ama aynı
    belgede rakamlar (nominal, fiyat, değer, yüzdeler) ve ISIN kodu tek parça kelime olarak sağlam çıkıyor.
    Bu yüzden isme hiç dokunmadan: bilinen hisse kodu kelimelerini satır çapası kabul edip, aralarındaki
    virgüllü sayı kelimelerini x-konumuna göre sıralayarak nominal/maliyet/güncel fiyat/değer/ağırlık% okur."""
    try:
        import pdfplumber
    except ImportError:
        return {}
    tick = _tickers()
    agg = {}
    # "HİSSE SENETLERİ" alt-bölümünden sonraki ilk hisse-dışı kategoriye kadar: aksi halde repo teminatı gibi
    # başka bölümlerde tekrar eden aynı hisse kodları (teminat referansı) yanlışlıkla pozisyon sanılır.
    _STOP = ('BORÇLANMA', 'REPO', 'TAKASBANK', 'TAKAS', 'DEVLET', 'ÖZEL SEKTÖR', 'TÜREV', 'VARLIĞA',
             'KİRA SERTİFİKA', 'MEVDUAT', 'FİNANSMAN', 'TPP', 'BPP', 'YATIRIM FONU', 'T.REPO')
    in_section = False                                    # bölüm bir sayfadan diğerine başlıksız devam edebilir
    try:
        with _heavy_lock, pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
            for pg in p.pages:
                words = pg.extract_words(use_text_flow=False, keep_blank_chars=False)
                pg.flush_cache()
                hdr = next((w['top'] for w in words if w['text'].upper().startswith('HİSSE') and w['x0'] < pg.width * 0.05), None)
                start = hdr if hdr is not None else (0 if in_section else None)
                if start is None:
                    continue
                stop = next((w['top'] for w in words if w['top'] > start + 5 and w['x0'] < pg.width * 0.05
                             and any(w['text'].upper().startswith(s) for s in _STOP)), None)
                in_section = stop is None                 # bu sayfada bölüm bitmediyse devamı bir sonraki sayfada
                sect = [w for w in words if start <= w['top'] < (stop if stop is not None else 999999)]
                anchors = sorted((w for w in sect if w['x0'] < pg.width * 0.05 and w['text'] in tick),
                                  key=lambda w: w['top'])
                for i, a in enumerate(anchors):
                    top0 = a['top']
                    top1 = anchors[i + 1]['top'] if i + 1 < len(anchors) else (stop if stop is not None else 999999)
                    block = [w for w in sect if top0 <= w['top'] < top1]
                    isin = next((w['text'] for w in block if _ISIN.match(w['text'])), None)
                    nums = sorted((w['text'] for w in block if _NUM_TL_TOKEN.match(w['text'])),
                                  key=lambda t: next(w['x0'] for w in block if w['text'] == t))
                    if len(nums) < 7:
                        continue
                    try:
                        nominal, cost = _num_tr(nums[0]), _num_tr(nums[1])
                        value, tot = _num_tr(nums[-4]), _num_tr(nums[-1])
                    except ValueError:
                        continue
                    if value <= 0 or not (0 < tot <= 100):
                        continue
                    _add(agg, a['text'], isin, '', nominal, cost, value, tot)
    except Exception:                                    # noqa: BLE001
        return {}
    import gc
    gc.collect()
    return agg


_BLK_STOP = re.compile(r'TOPLAM DE.ER. TABLOSU|PORTF.YDEN SATI|PORTF.YE ALI|R.ÇHAN|GE.EN AY .Ç.NDE|YAPILAN G.DER|'
                       r'B\)\s*VARANT|VARANTLAR|DEVLET TAHV.L. VE BONO|GRUP TOPLAM', re.I)
_DATE_TOK = re.compile(r'^\d{1,2}[./]\d{2}[./]\d{2,4}$')
_GLUED_DATE = re.compile(r'^(-?[\d.,]+?)(\d{1,2}[./]\d{2}[./]\d{4})$')


def _tok_num(t: str):
    t = t.replace('%', '').strip()
    if not t or _DATE_TOK.match(t) or not re.fullmatch(r'-?[\d.,]+', t) or not re.search(r'\d', t):
        return None
    try:
        return _num_auto(t)
    except ValueError:
        return None


def _char_rows(pg) -> list:
    """Satırları doğrudan karakterlerden kurar: aynı yere ikinci kez basılan (kalın efekti) karakterler atılır,
    kelimeler karakter arası boşluğa göre yeniden oluşturulur. extract_words bu belgelerde sayıları harf harf böler."""
    chars = sorted((c for c in pg.chars if c['text'].strip()), key=lambda c: (c['top'], c['x0']))
    rows, cur = [], []
    for c in chars:
        if cur and c['top'] - cur[0]['top'] > 1.5:
            rows.append(cur)
            cur = []
        cur.append(c)
    if cur:
        rows.append(cur)
    out = []
    for r in rows:
        r.sort(key=lambda c: c['x0'])
        kept = []
        for c in r:
            if any(k['text'] == c['text'] and abs(k['x0'] - c['x0']) < 0.9 for k in kept[-3:]):
                continue                                   # çift basılmış karakter
            kept.append(c)
        toks, t = [], None
        for c in kept:
            gap = c['x0'] - t['x1'] if t else 99
            if t is None or gap > max(1.1, (c['x1'] - c['x0']) * 0.6):
                t = {'t': c['text'], 'x0': c['x0'], 'x1': c['x1']}
                toks.append(t)
            else:
                t['t'] += c['text']
                t['x1'] = max(t['x1'], c['x1'])
        out.append({'top': r[0]['top'], 'toks': toks, 'text': ' '.join(x['t'] for x in toks)})
    return out


def _match_holding(toks):
    """Bir hisse satırının sayı sütunlarını şablondan bağımsız tanır: lot × fiyat ≈ değer (±%0,6).
    Döner: (lot, maliyet, değer, ağırlık%) ya da None. Ağırlık = değerden sonraki son ≤100 sayı."""
    nums = []
    for t in toks:
        m = _GLUED_DATE.match(t.replace('%', ''))
        nums.append(_tok_num(m.group(1)) if m else _tok_num(t))
    cand = [(j, v) for j, v in enumerate(nums) if v is not None]
    pairs = []                                             # '3' '4' '7.00' / '6' '0' '.' '90' → rakam rakam basılmış sayı
    for j in range(len(toks) - 1):
        if re.fullmatch(r'\d', toks[j]) and not (j and re.fullmatch(r'[\d.,]', toks[j - 1])):
            k, sx = j, ''
            while k < len(toks) - 1 and re.fullmatch(r'[\d.,]', toks[k]):
                sx += toks[k]
                k += 1
            v = _tok_num(sx + toks[k])
            if v:
                pairs.append((k, v))
    best = None
    for jn, n in cand[:4]:
        if n == 0:
            continue
        for jv, v in cand:
            if jv <= jn or v == 0 or (v > 0) != (n > 0):     # eksi satır (takası bekleyen satış): lot ve değer birlikte eksi
                continue
            for jp, pr in cand + pairs:
                if jn < jp < jv and pr > 0 and abs(n * pr - v) <= abs(v) * 0.006 + 1:
                    if best is None or abs(v) > abs(best[3]):
                        best = (jn, n, pr, v, jv, jp)
        if best:
            break
    if not best:
        return None
    jn, n, pr, v, jv, jp = best
    after = [x for j, x in cand if j > jv and 0 < abs(x) <= 100 and (x > 0) == (v > 0)]
    if not after:
        return None
    cost = next((x for j, x in cand if jn < j < jv and j != jp and x > 0), None)
    return n, cost or pr, v, after[-1]


def _parse_blocks(pdf_bytes: bytes) -> dict:
    """
    Genel yedek ayrıştırıcı (Eki 2026'da düzeni değişen raporlar: sütunları karışık, rakamları harf harf ya da çift
    basılmış, dar sütunda alt satıra kayan sayılar). Hisse kodu (ALBRK / ALBRK.E) satır çapası; sütunlar
    _match_holding ile tanınır. Satırda eşleşme yoksa sonraki çapasız satırlar x-konumuna göre sütun sütun eklenir.
    Bölüm sonu (GRUP TOPLAMI, varantlar, portföyden satışlar, rüçhan/temettü…) sonrası çapalar yok sayılır.
    """
    import pdfplumber
    tick = _tickers()
    norm = lambda t: re.sub(r'\.[A-Z]$', '', _undouble(t))       # noqa: E731
    agg, stopped = {}, False
    with _heavy_lock, pdfplumber.open(io.BytesIO(pdf_bytes)) as p:
        pages = []
        for pg in p.pages:
            pages.append((pg.width, _char_rows(pg)))
            pg.flush_cache()
        for pi, (pw, rows) in enumerate(pages):
            if stopped:
                break
            anc = []
            for ri, r in enumerate(rows):
                tk = next((x for x in r['toks'] if norm(x['t']) in tick and x['x0'] < pw * 0.6), None)
                if tk and _METAL_RE.search(r['text']):      # fiziki altın/gümüş kaydı (ALTIN KAYDİ (GR) …)
                    tk = None
                if tk:
                    anc.append((ri, tk))
            if not anc:
                continue
            first = rows[anc[0][0]]['top']
            stop_ri = next((ri for ri, r in enumerate(rows) if r['top'] > first + 1 and _BLK_STOP.search(r['text'])), None)
            if stop_ri is not None:
                anc = [(ri, tk) for ri, tk in anc if ri < stop_ri]
                stopped = True
            for ai, (ri, tk) in enumerate(anc):
                nxt = anc[ai + 1][0] if ai + 1 < len(anc) else (stop_ri if stop_ri is not None else min(len(rows), ri + 5))
                right = [x for x in rows[ri]['toks'] if x['x0'] > tk['x1'] - 0.5]
                res = _match_holding([_undouble(x['t']) for x in right])
                if res is None and nxt - ri > 1:            # alt satıra kayan sayılar: sütun sütun birleştir
                    ws = right + [x for rr in rows[ri + 1:min(nxt, ri + 5)] for x in rr['toks'] if x['x0'] > tk['x1'] - 0.5]
                    cols = []
                    for x in sorted(ws, key=lambda x: x['x0']):
                        c = next((c for c in cols if x['x0'] < c['x1'] + 0.5 and x['x1'] > c['x0'] - 0.5), None)
                        if c:
                            c['parts'].append(x)
                            c['x0'], c['x1'] = min(c['x0'], x['x0']), max(c['x1'], x['x1'])
                        else:
                            cols.append({'x0': x['x0'], 'x1': x['x1'], 'parts': [x]})
                    res = _match_holding([''.join(_undouble(x['t']) for x in c['parts']) for c in sorted(cols, key=lambda c: c['x0'])])
                if res is None and pi + 1 < len(pages):       # tablo yatayda iki sayfaya bölünmüş: sağ yarı sonraki sayfada aynı yükseklikte
                    nr = next((r for r in pages[pi + 1][1] if abs(r['top'] - rows[ri]['top']) < 1.5), None)
                    if nr is not None and not any(norm(x['t']) in tick for x in nr['toks']):
                        res = _match_holding([_undouble(x['t']) for x in right] + [_undouble(x['t']) for x in nr['toks']])
                if res:
                    n, cost, v, w = res
                    _add(agg, norm(tk['t']), None, '', n, cost, v, w)
    return agg


_ISIN_MAP = None


def _isin_map() -> dict:
    """ISIN → hisse kodu (geçmiş raporlardan öğrenilmiş)."""
    global _ISIN_MAP
    if _ISIN_MAP is None:
        try:
            con = connect()
            _ISIN_MAP = {i: s for i, s in con.execute(
                "SELECT isin, stock FROM kap_holdings WHERE isin LIKE 'TR%' GROUP BY isin")}
            con.close()
        except Exception:                                  # noqa: BLE001
            _ISIN_MAP = {}
    return _ISIN_MAP


def _parse_text_rows(lines) -> dict:
    """OCR / düz metin satırları için genel yedek: satır hisse koduyla başlıyorsa (ARASE ... / ALBRK.E ...)
    sütunlar _match_holding ile tanınır. Bölüm sonu (_BLK_STOP) sonrası satırlar (temettü, satışlar…) yok sayılır."""
    tick = _tickers()
    imap = _isin_map()
    agg, grp = {}, None
    for ln in lines:
        if agg and _BLK_STOP.search(ln):
            if re.search(r'GRUP TOPLAM', ln, re.I):       # hisse grubunun fondaki payı (son ≤100 sayı)
                pc = [x for x in (_tok_num(t) for t in ln.split()) if x is not None and 0 < x <= 100]
                grp = pc[-1] if pc else None
            break
        toks = ln.split()
        if not toks:
            continue
        code, start = re.sub(r'\.[A-Z]$', '', toks[0]), 1
        if code not in tick:                               # isim alt satıra taşmış: kodu ISIN'den bul
            j = next((j for j, t in enumerate(toks) if re.fullmatch(r'TR[A-Z0-9]{10}', t)), None)
            if j is None:
                continue
            isin = toks[j]
            code = imap.get(isin)
            if not code:
                m = re.match(r'TRA([A-Z]{4,5})9', isin)
                code = m.group(1) if m and m.group(1) in tick else None
            if not code:
                continue
            start = j + 1
        res = _match_holding(toks[start:])
        if res is None:                                    # fiyatsız sade düzen: '... ISIN lot değer ağırlık%'
            nums = [x for x in (_tok_num(t) for t in toks[start:]) if x is not None]
            if (len(nums) in (3, 4) and nums[0] > 0 and all(0 < x <= 100 for x in nums[2:])
                    and 0.05 < nums[1] / nums[0] < 50000):
                res = (nums[0], None, nums[1], nums[-1])
        if res:
            n, cost, v, w = res
            _add(agg, code, None, '', n, cost, v, w)
    tot = sum(a['weight_pct'] for a in agg.values())
    if agg and grp and abs(tot - 100) < 1.5 and grp < 99:  # 'Grup (%)' sütunu grup içi pay: fondaki paya çevir
        for a in agg.values():
            a['weight_pct'] *= grp / 100
    return agg


def _looks_columnar(lines) -> bool:
    """Hisse kodları tek başına satır satır dizilmişse (sütun düzeni) ikinci okuma değer."""
    tick = _tickers()
    return sum(1 for l in lines if l.strip() in tick or (l.split()[:1] and l.split()[0] in tick)) >= 3


def _run_parsers(lines, num) -> dict:
    for fn in _PARSERS:
        try:
            agg = fn(lines, num)
        except Exception:                           # noqa: BLE001 — bir şablon çökse de diğerleri denensin
            agg = {}
        if agg:
            return agg
    return {}


def _reweight(holdings: list, fund_value) -> bool:
    """
    Raporun yüzde sütunu bozuksa (grup içi pay, kaymış sütun, %14.199 gibi saçma toplamlar) ağırlığı
    değer ÷ fon toplam değeri olarak yeniden hesaplar. Yalnızca ikisi belirgin çeliştiğinde devreye girer;
    kaldıraçlı fonlarda (hisse > fon değeri) gerçek oran korunur. Döner: değişti mi.
    """
    if not fund_value or fund_value <= 0 or not holdings:
        return False
    implied = sum(h['value'] for h in holdings) / fund_value * 100
    reported = sum(h['weight_pct'] for h in holdings)
    if not (5 <= implied <= 400) or abs(implied - reported) <= max(2.0, implied * 0.03):
        return False
    for h in holdings:
        h['weight_pct'] = h['value'] / fund_value * 100
    return True


_CANON_ISIN = None


def _canon_isins() -> dict:
    """{hisse: asıl ISIN} — geçmiş raporlarda satırların en az yarısında (≥3 kez) geçen ISIN."""
    global _CANON_ISIN
    if _CANON_ISIN is None:
        out = {}
        try:
            con = connect()
            cnt = {}
            for st, isin, n in con.execute('SELECT stock, isin, COUNT(*) FROM kap_holdings WHERE isin IS NOT NULL GROUP BY stock, isin'):
                cnt.setdefault(st, []).append((n, isin))
            con.close()
            for st, lst in cnt.items():
                lst.sort(reverse=True)
                n, isin = lst[0]
                if n >= 3 and (len(lst) == 1 or n >= 2 * lst[1][0]):   # açık ara en sık ISIN
                    out[st] = isin
        except Exception:                                  # noqa: BLE001
            pass
        _CANON_ISIN = out
    return _CANON_ISIN


_METAL_RE = re.compile(r'KAYD[İIı]\s*\(GR|\(GR\)|\bXA[UG]\b|XAU\d|XAG\d|ALTIN\s+KAYD|G[ÜU]M[ÜU][ŞS]\s+KAYD', re.I)


def _drop_metal(lines):
    """Fiziki değerli maden kayıtları ('ALTIN KAYDİ (GR) TL XAU995/1000 …') hisse sanılmasın:
    satır başındaki ALTIN/GÜMÜŞ kelimesi BIST kodu (ALTIN sertifikası vb.) gibi okunuyordu."""
    return [l for l in lines if not _METAL_RE.search(l)]


def parse_report(pdf_bytes: bytes) -> dict:
    """Hisse (PAY) pozisyonlarını hisse bazında toplar; şablonlar sırayla denenir (ilk sonuç veren kazanır)."""
    lines = _drop_metal(_pdf_lines(pdf_bytes))
    num = _doc_num(lines)
    agg = _run_parsers(lines, num)
    columnar = False
    if not agg and sum(len(l) for l in lines) < 300:  # metin katmanı yok (taranmış görüntü): OCR
        ol = _drop_metal(_ocr_lines(pdf_bytes))
        if ol:
            lines = ol
            num = _doc_num(lines)
            agg = _run_parsers(lines, num)
            if not agg:
                agg = _parse_text_rows(lines)
    elif not agg and _looks_columnar(lines):        # sütun düzeni: konuma göre satır kurup yeniden dene
        columnar = True
        pl = _drop_metal(_plumber_lines(pdf_bytes))
        if pl:
            lines = pl
            num = _doc_num(lines)
            agg = _run_parsers(lines, num)
    else:
        columnar = False
    if not agg and columnar:
        agg = _parse_wordtable(pdf_bytes)              # isim yazı tipi harf harf ayrık basılan raporlar
    if not agg:
        try:
            agg = _parse_blocks(pdf_bytes)             # genel yedek (Eki 2026 düzen değişiklikleri)
        except Exception:                              # noqa: BLE001
            agg = {}
    holdings = []
    canon = _canon_isins()
    for a in agg.values():
        if a['value'] <= 0 or a['lots'] <= 0:        # satışı tamamlanmış (alış + eksi satış satırı netlenince sıfır)
            continue
        ci = canon.get(a['stock'])
        if a['isin'] and a['isin'].startswith('TRY') and ci and ci != a['isin']:
            continue                                 # başka bir fonun payı ('ALTIN KATILIM FONU' → ALTIN sanılıyordu)
        a['avg_cost'] = a['cost_x_lot'] / a['cost_lots'] if a['cost_lots'] else None
        del a['cost_x_lot'], a['cost_lots']
        holdings.append(a)
    fv = _fund_value(lines, num)
    _reweight(holdings, fv)
    holdings.sort(key=lambda x: -x['weight_pct'])
    return {'fund_value': fv, 'stock_pct': sum(h['weight_pct'] for h in holdings), 'holdings': holdings,
            'derivs': _derivs_all(lines, pdf_bytes)}


def parse_disclosure(disclosure_index: int) -> dict:
    """Duyurudaki PDF eklerini sırayla dener (bazı fonlar portföy tablosunu ikinci ekte yollar); hisse çıkan ilk ek kazanır."""
    best, fund_value = None, None
    for oid in _pdf_ids(disclosure_index):
        r = parse_report(_get(f'api/file/download/{oid}', raw=True))
        if r['fund_value'] and fund_value is None:
            fund_value = r['fund_value']
        if r['holdings']:
            if r['fund_value'] is None:
                r['fund_value'] = fund_value
            return r
        best = best or r
    if best is not None and best['fund_value'] is None:
        best['fund_value'] = fund_value
    return best


# ── Depolama ────────────────────────────────────────────────────────────────
def connect():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=60)
    con.executescript(SCHEMA)
    for ddl in ('ALTER TABLE kap_funds ADD COLUMN fund_class TEXT',
                'ALTER TABLE kap_reports ADD COLUMN parse_ver INTEGER DEFAULT 1',
                'ALTER TABLE kap_funds ADD COLUMN hist_checked TEXT',
                'ALTER TABLE kap_reports ADD COLUMN deriv_ver INTEGER',
                'ALTER TABLE kap_reports ADD COLUMN repair_ver INTEGER'):   # 1: genel yedek ayrıştırıcı denendi   # 1: vadeli bölümü de okundu
        try:
            con.execute(ddl)
        except sqlite3.OperationalError:
            pass                                     # sütun zaten var
    # klasmanı olmayan fonları doldur
    rows = con.execute('SELECT code, name FROM kap_funds WHERE fund_class IS NULL').fetchall()
    if rows:
        con.executemany('UPDATE kap_funds SET fund_class=? WHERE code=?', [(classify(n), c) for c, n in rows])
        con.commit()
    return con


def save_report(con, code: str, rep: dict, parsed: dict):
    con.execute('DELETE FROM kap_holdings WHERE fund_code=? AND period=?', (code, rep['period']))
    con.execute('DELETE FROM kap_derivs WHERE fund_code=? AND period=?', (code, rep['period']))
    con.execute('INSERT OR REPLACE INTO kap_reports (fund_code, period, disclosure_index, published, fund_value, stock_pct, parse_ver, deriv_ver) '
                'VALUES (?,?,?,?,?,?,?,1)',
                (code, rep['period'], rep['index'], rep['published'], parsed['fund_value'], parsed['stock_pct'], PARSER_VERSION))
    con.executemany('INSERT INTO kap_holdings VALUES (?,?,?,?,?,?,?,?,?)',
                    [(code, rep['period'], h['stock'], h['isin'], h['name'], h['lots'], h['value'], h['weight_pct'], h['avg_cost'])
                     for h in parsed['holdings']])
    con.executemany('INSERT OR REPLACE INTO kap_derivs VALUES (?,?,?,?,?,?,?,?,?,?)',
                    [(code, rep['period'], d['contract'], d['underlying'], d['expiry'], d['side'], d['contracts'], d['price'],
                      d['settle'], d['notional']) for d in parsed.get('derivs', [])])


def discover(con, log=print):
    """Fon listesini KAP'tan alır; yeni fonları ekler (mevcut kimlik bilgilerini korur)."""
    n_new = 0
    for t in FUND_TYPES:
        for f in list_funds(t):
            status = 'skipped' if SKIP_NAME.search(f['name']) else None
            cur = con.execute('INSERT OR IGNORE INTO kap_funds (code,name,type,permalink,status,fund_class) VALUES (?,?,?,?,?,?)',
                              (f['code'], f['name'], t, f['permalink'], status, classify(f['name'])))
            n_new += cur.rowcount
        con.commit()
    log(f'fon listesi: {n_new} yeni fon eklendi')


def _process_fund(fund: dict, days: int, have: set, max_new=None) -> dict:
    """Ağ + PDF işi (iş parçacığında). DB yazımı çağıran tarafta."""
    res = {'code': fund['code'], 'oid': fund['oid'], 'subject_oid': fund['subject_oid'], 'status': 'ok',
           'reports': [], 'errors': []}
    try:
        if not fund['oid'] or not fund['subject_oid']:
            oid, subj = resolve_fund(fund['permalink'])
            res['oid'], res['subject_oid'] = oid, subj
            if not oid or not subj:
                res['status'] = 'no_report'
                return res
        new = [r for r in fund_reports(res['oid'], res['subject_oid'], days) if r['period'] not in have]
        if max_new:
            new = new[:max_new]                      # en yeni max_new rapor (liste yeniden eskiye sıralı)
        for rep in new:
            try:
                res['reports'].append((rep, parse_disclosure(rep['index'])))
            except NoPdf:
                continue                             # muaf fon: hata değil, atla
            except Exception as e:                   # noqa: BLE001
                res['errors'].append(f"{rep['period']}: {str(e)[:80]}")
    except Exception as e:                           # noqa: BLE001
        res['status'] = 'error'
        res['errors'].append(str(e)[:120])
    return res


def run(days=130, budget_min=60, workers=2, only_codes=None, log=print, skip_checked_today=False, do_discover=True,
        max_new=None, mark_hist=False):
    con = connect()
    if do_discover:
        discover(con, log)
    today = date.today().isoformat()
    q = "SELECT code,name,type,permalink,oid,subject_oid,status,last_checked FROM kap_funds WHERE COALESCE(status,'') NOT IN ('skipped')"
    funds = [dict(zip(('code', 'name', 'type', 'permalink', 'oid', 'subject_oid', 'status', 'last_checked'), r))
             for r in con.execute(q)]
    if only_codes:
        funds = [f for f in funds if f['code'] in only_codes]

    def _prio(f):                       # hisse taşıması en olası fonlar önce işlensin
        n = (f['name'] or '').upper().replace('İ', 'I')
        return 0 if 'HISSE' in n else (1 if any(k in n for k in ('DEGISKEN', 'KARMA', 'SERBEST', 'ENDEKS')) else 2)
    funds.sort(key=lambda f: (_prio(f), f['code']))
    if skip_checked_today:
        funds = [f for f in funds if f['last_checked'] != today]
    have_by = {}
    for c, p in con.execute('SELECT fund_code, period FROM kap_reports'):
        have_by.setdefault(c, set()).add(p)

    deadline = time.time() + budget_min * 60
    done = new_reports = errs = 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(funds)
        pending = set()

        def submit_next():
            if time.time() > deadline or not _mem_ok(log):
                return False
            f = next(it, None)
            if f is None:
                return False
            pending.add(ex.submit(_process_fund, f, days, have_by.get(f['code'], set()), max_new))
            return True

        for _ in range(workers * 2):
            if not submit_next():
                break
        while pending:
            for fut in as_completed(list(pending)):
                pending.discard(fut)
                r = fut.result()
                if r['status'] != 'error' or r['oid']:
                    con.execute('UPDATE kap_funds SET oid=?, subject_oid=?, status=?, last_checked=? WHERE code=?',
                                (r['oid'], r['subject_oid'], r['status'], today, r['code']))
                    if mark_hist and r['status'] == 'ok' and not r['errors']:      # hatalı fon işaretlenmez, bir sonraki turda yeniden denenir
                        con.execute('UPDATE kap_funds SET hist_checked=? WHERE code=?', (today, r['code']))
                for rep, parsed in r['reports']:
                    save_report(con, r['code'], rep, parsed)
                    new_reports += 1
                errs += len(r['errors'])
                for e in r['errors'][:2]:
                    log(f"  ! {r['code']}: {e}")
                con.commit()
                done += 1
                if done % 25 == 0:
                    log(f'[{(time.time() - t0) / 60:.1f} dk] {done}/{len(funds)} fon, {new_reports} yeni rapor, {errs} hata')
                submit_next()
                break
    con.close()
    left = len(funds) - done
    log(f'bitti: {done} fon işlendi, {new_reports} yeni rapor, {errs} hata' + (f', {left} fon kaldı (süre doldu)' if left > 0 else ''))
    return left


def reparse(budget_min=45, workers=2, log=print) -> int:
    """
    Eski ayrıştırıcı sürümüyle hisse çıkarılamayan raporları (hisse satırı olmayan) yeniden indirip dener.
    Yine boş çıkarsa parse_ver güncellenir; böylece aynı rapor tekrar tekrar denenmez.
    """
    con = connect()
    skip = ','.join('?' * len(_NO_STOCK_CLASSES))
    rows = con.execute(f"""
        SELECT r.fund_code, r.period, r.disclosure_index, r.published
        FROM kap_reports r JOIN kap_funds f ON f.code = r.fund_code
        WHERE COALESCE(r.parse_ver, 1) < ?
          AND NOT EXISTS (SELECT 1 FROM kap_holdings h WHERE h.fund_code = r.fund_code AND h.period = r.period)
          AND COALESCE(f.fund_class, '') NOT IN ({skip})
        ORDER BY r.period DESC, r.fund_code""", (PARSER_VERSION, *_NO_STOCK_CLASSES)).fetchall()
    log(f'yeniden ayrıştırılacak rapor: {len(rows)}')
    deadline = time.time() + budget_min * 60
    done = fixed = 0

    def work(row):
        code, period, index, published = row
        try:
            return row, parse_disclosure(index), None
        except Exception as e:                       # noqa: BLE001
            return row, None, str(e)[:100]

    with ThreadPoolExecutor(max_workers=workers) as ex:
        it = iter(rows)
        pending = set()

        def nxt():
            if time.time() > deadline or not _mem_ok(log):
                return False
            r = next(it, None)
            if r is None:
                return False
            pending.add(ex.submit(work, r))
            return True

        for _ in range(workers * 2):
            if not nxt():
                break
        while pending:
            for fut in as_completed(list(pending)):
                pending.discard(fut)
                (code, period, index, published), parsed, err = fut.result()
                if parsed is not None:
                    save_report(con, code, {'period': period, 'index': index, 'published': published}, parsed)
                    fixed += bool(parsed['holdings'])
                else:
                    log(f'  ! {code} {period}: {err}')
                con.commit()
                done += 1
                if done % 25 == 0:
                    log(f'reparse {done}/{len(rows)}, {fixed} rapor düzeldi')
                nxt()
                break
    con.close()
    log(f'reparse bitti: {done} rapor denendi, {fixed} tanesinde hisse bulundu, {len(rows) - done} kaldı')
    return len(rows) - done


def history(budget_min=60, workers=2, log=print) -> int:
    """
    Seyrek (üç aylık vb.) raporlayan fonlar: son iki aydır hiç raporu olmayan 'ok' fonların 400 günlük geçmişinden
    en yeni 3 raporu alınır; sayfada "son rapor" olarak gösterilir. Bir fon ayda bir yeniden denenir (hist_checked).
    """
    per = expected_period()
    y, m = int(per[:4]), int(per[5:])
    y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    per_prev = f'{y}-{m:02d}'
    con = connect()
    stale = [c for (c,) in con.execute("""
        SELECT f.code FROM kap_funds f
        WHERE f.status = 'ok'
          AND (f.hist_checked IS NULL OR f.hist_checked < date('now', '-30 day'))
          AND COALESCE((SELECT MAX(period) FROM kap_reports r WHERE r.fund_code = f.code), '') < ?""", (per_prev,))]
    con.close()
    log(f'geçmiş raporu çekilecek (seyrek raporlayan) fon: {len(stale)}')
    if not stale:
        return 0
    return run(days=365, budget_min=budget_min, workers=workers, only_codes=set(stale), log=log, do_discover=False,
               max_new=3, mark_hist=True)


def backfill(since='2026-01', budget_min=180, workers=1, log=print) -> int:
    """
    İstatistikler sayfasındaki fonların (aktif hisse yoğun, ~145 fon) `since` ayından bu yana EKSİK tüm aylık
    raporlarını çeker. Normal akış yalnızca son ayları tutar; bu fonlar için yılbaşından beri içerik istendi.
    Kaldığı yerden devam eder (var olan dönemler atlanır), monthly ile aynı kilidi kullanır.
    """
    if not _acquire_lock():
        log('başka bir kap_funds süreci çalışıyor, çıkılıyor')
        return -1
    try:
        from sqlmodel import Session
        from tefas_backend.database import engine
        from tefas_api import stats_fund_codes
        with Session(engine) as db:
            codes, _, _ = stats_fund_codes(db)
        y, m = int(since[:4]), int(since[5:])
        y2, m2 = (y, m + 1) if m < 12 else (y + 1, 1)
        days = (date.today() - date(y2, m2, 1)).days + 3      # `since` ayının raporu ertesi ayın başında yayımlanır
        con = connect()
        known = {c for (c,) in con.execute('SELECT code FROM kap_funds')}
        have = {}
        for c, p in con.execute('SELECT fund_code, period FROM kap_reports WHERE period >= ?', (since,)):
            have.setdefault(c, set()).add(p)
        con.close()
        log(f'backfill {since}→: {len(codes)} fon (KAP tablosunda {len(codes & known)}), '
            f'şu an {sum(len(v) for k, v in have.items() if k in codes)} rapor var, {days} gün geriye bakılacak')
        return run(days=days, budget_min=budget_min, workers=workers, only_codes=codes & known, log=log,
                   do_discover=False)
    finally:
        _release_lock()


def derivs(since='2026-01', budget_min=120, log=print, lock=True) -> int:
    """
    Vadeli pozisyon (TÜREV/Futures) bölümü henüz okunmamış raporları (deriv_ver IS NULL) yeniden indirip yalnızca
    vadeli satırlarını + 'FON TOPLAM DEĞERİ' yedeğini yazar. Önce İstatistikler fonları, sonra kalanlar. Kaldığı yerden devam eder.
    """
    if lock and not _acquire_lock():
        log('başka bir kap_funds süreci çalışıyor, çıkılıyor')
        return -1
    try:
        try:
            from sqlmodel import Session
            from tefas_backend.database import engine
            from tefas_api import stats_fund_codes
            with Session(engine) as db:
                prio, _, _ = stats_fund_codes(db)
        except Exception:                                  # noqa: BLE001
            prio = set()
        con = connect()
        skip = ','.join('?' * len(_NO_STOCK_CLASSES))
        rows = con.execute(f"""
            SELECT r.fund_code, r.period, r.disclosure_index, r.fund_value
            FROM kap_reports r JOIN kap_funds f ON f.code = r.fund_code
            WHERE r.deriv_ver IS NULL AND r.period >= ? AND COALESCE(f.fund_class, '') NOT IN ({skip})
            ORDER BY r.period DESC, r.fund_code""", (since, *_NO_STOCK_CLASSES)).fetchall()
        rows.sort(key=lambda r: (r[0] not in prio,))       # stabil: öncelikli fonlar başa
        log(f'vadeli bölümü okunacak rapor: {len(rows)} ({sum(r[0] in prio for r in rows)} İstatistikler fonu)')
        deadline = time.time() + budget_min * 60
        done = with_d = 0
        for code, period, index, fv in rows:
            if time.time() > deadline or not _mem_ok(log):
                break
            try:
                pdf = report_pdf(index)
                lines = _pdf_lines(pdf)
            except Exception as e:                         # noqa: BLE001
                log(f'  ! {code} {period}: {str(e)[:100]}')
                continue
            ds = _derivs_all(lines, pdf)
            con.execute('DELETE FROM kap_derivs WHERE fund_code=? AND period=?', (code, period))
            con.executemany('INSERT OR REPLACE INTO kap_derivs VALUES (?,?,?,?,?,?,?,?,?,?)',
                            [(code, period, d['contract'], d['underlying'], d['expiry'], d['side'], d['contracts'], d['price'],
                              d['settle'], d['notional']) for d in ds])
            nfv = fv if fv else _fund_value(lines, None)
            con.execute('UPDATE kap_reports SET deriv_ver=1, fund_value=? WHERE fund_code=? AND period=?', (nfv, code, period))
            con.commit()
            done += 1
            with_d += bool(ds)
            if done % 25 == 0:
                log(f'derivs {done}/{len(rows)}, {with_d} raporda vadeli var')
        con.close()
        log(f'derivs bitti: {done}/{len(rows)}, {with_d} raporda vadeli')
        return len(rows) - done
    finally:
        if lock:
            _release_lock()


def repair(since='2026-01', log=print, budget_min=None) -> int:
    """
    Hisse listesi boş kalan raporları (Eki 2026 düzen değişiklikleri) _parse_blocks ile yeniden dener.
    Yarım okumayı yazmamak için: toplam ağırlık önceki raporun hisse oranının en az %85'i (önceki yoksa ≥%50) olmalı.
    Vadeli satırları ve fon değeri de yazılır.
    """
    try:
        from sqlmodel import Session
        from tefas_backend.database import engine
        from tefas_api import stats_fund_codes
        with Session(engine) as db:
            prio, _, _ = stats_fund_codes(db)
    except Exception:                                      # noqa: BLE001
        prio = set()
    con = connect()
    skip = ','.join('?' * len(_NO_STOCK_CLASSES))
    rows = con.execute(f"""SELECT r.fund_code, r.period, r.disclosure_index, r.published FROM kap_reports r
                          JOIN kap_funds f ON f.code = r.fund_code
                          WHERE r.period >= ? AND COALESCE(f.fund_class, '') NOT IN ({skip}) AND r.repair_ver IS NULL
                            AND NOT EXISTS (SELECT 1 FROM kap_holdings h WHERE h.fund_code=r.fund_code AND h.period=r.period)
                          ORDER BY r.period DESC""", (since, *_NO_STOCK_CLASSES)).fetchall()
    rows.sort(key=lambda r: r[0] not in prio)              # İstatistikler fonları önce
    log(f'onarılacak boş rapor: {len(rows)} ({sum(r[0] in prio for r in rows)} İstatistikler fonu)')
    fixed = done = 0
    deadline = time.time() + budget_min * 60 if budget_min else None
    for code, period, index, published in rows:
        if (deadline and time.time() > deadline) or not _mem_ok(log):
            break
        done += 1
        if done % 25 == 0:
            log(f'repair {done}/{len(rows)}, {fixed} onarıldı')
        con.execute('UPDATE kap_reports SET repair_ver=1 WHERE fund_code=? AND period=?', (code, period))
        con.commit()                                       # okunamasa da bir daha denenmesin (yeni düzen eklenirse sıfırlanır)
        try:
            pdf = report_pdf(index)
            lines = _pdf_lines(pdf)
            agg = _parse_blocks(pdf)
            if not agg and sum(len(l) for l in lines) < 300:   # taranmış görüntü: OCR
                ol = _ocr_lines(pdf, maxpages=20)
                if ol:
                    lines = ol
                    agg = _parse_text_rows(ol)
        except Exception as e:                             # noqa: BLE001
            log(f'  ! {code} {period}: {str(e)[:80]}')
            con.execute('UPDATE kap_reports SET repair_ver=NULL WHERE fund_code=? AND period=?', (code, period))
            con.commit()                                   # geçici ağ hatası: sonra yeniden denensin
            continue
        if not agg:
            continue
        agg = {k: a for k, a in agg.items() if a['value'] > 0 and a['lots'] > 0}
        w = sum(a['weight_pct'] for a in agg.values())
        prev = con.execute('SELECT stock_pct FROM kap_reports WHERE fund_code=? AND period<? AND stock_pct>0 ORDER BY period DESC LIMIT 1',
                           (code, period)).fetchone()
        ok = (w >= prev[0] * 0.85) if prev else (w >= 50)
        if not ok or w > 99.5 or (not prev and len(agg) < 5):
            log(f'  ~ {code} {period}: {len(agg)} hisse %{w:.1f} (önceki %{prev[0] if prev else 0:.1f}) — eksik/şüpheli, yazılmadı')
            continue
        holdings = []
        for a in agg.values():
            a['avg_cost'] = a['cost_x_lot'] / a['cost_lots'] if a['cost_lots'] else None
            del a['cost_x_lot'], a['cost_lots']
            holdings.append(a)
        save_report(con, code, {'period': period, 'index': index, 'published': published},
                    {'fund_value': _fund_value(lines, None), 'stock_pct': w, 'holdings': holdings, 'derivs': _derivs_all(lines, pdf)})
        con.commit()
        fixed += 1
        log(f'  ✓ {code} {period}: {len(holdings)} hisse %{w:.1f}')
    con.close()
    log(f'onarıldı: {fixed}/{len(rows)}')
    return fixed


def expected_period(today=None) -> str:
    """Bugün itibarıyla tamamlanmış olması beklenen son rapor ayı.
    Raporlar ayın ~8'inde yayımlanır; ayın 12'sinden itibaren geçen ay beklenir, öncesinde bir önceki ay."""
    d = today or date.today()
    back = 1 if d.day >= 12 else 2
    y, m = d.year, d.month - back
    while m < 1:
        y, m = y - 1, m + 12
    return f'{y}-{m:02d}'


def monthly(budget_min=240, workers=2, log=print) -> int:
    """
    PA görevi (saatlik çalıştırılabilir, kendini tamamlar): beklenen dönem için raporu olmayan fonları kontrol eder.
      • tek örnek kilidi: süreç ölürse bir sonraki çalıştırma kaldığı yerden devam eder
      • ayın 12'sinde yeni ay başlar; kalan fonlar ertesi günlerde kaldığı yerden devam eder
      • hepsi tamamsa hiç istek atmadan çıkar
    Fon listesi ayın 12-13'ünde (ve tablo boşsa) KAP'tan tazelenir.
    """
    if not _acquire_lock():
        log('başka bir kap_funds monthly süreci çalışıyor, çıkılıyor')
        return 0
    try:
        return _monthly(budget_min, workers, log)
    finally:
        _release_lock()


LOCK_PATH = os.path.join(_ROOT, 'data', 'kap_monthly.lock')


def _acquire_lock() -> bool:
    """Tek örnek kilidi: pid dosyası; ölü bir sürecin kilidi (kill/konsol kapanması) devralınır."""
    try:
        with open(LOCK_PATH) as f:
            pid = int(f.read().strip() or 0)
        if pid and pid != os.getpid():
            try:
                os.kill(pid, 0)
                return False                     # süreç yaşıyor
            except OSError:
                pass                             # ölü süreç → kilidi devral
    except (OSError, ValueError):
        pass
    os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
    with open(LOCK_PATH, 'w') as f:
        f.write(str(os.getpid()))
    return True


def _release_lock():
    try:
        os.remove(LOCK_PATH)
    except OSError:
        pass


def _monthly(budget_min, workers, log) -> int:
    today = date.today()
    per = expected_period(today)
    con = connect()
    empty = con.execute('SELECT COUNT(*) FROM kap_funds').fetchone()[0] == 0
    if empty or today.day in (12, 13):
        discover(con, log)
    have = {c for (c,) in con.execute('SELECT fund_code FROM kap_reports WHERE period=?', (per,))}
    todo = [c for (c,) in con.execute("SELECT code FROM kap_funds WHERE COALESCE(status,'') NOT IN ('skipped','no_report')")
            if c not in have]
    con.close()
    log(f'{today} hedef dönem {per}: {len(have)} fonun raporu var, {len(todo)} fon kontrol edilecek')
    t0 = time.time()
    left = 0
    if todo:
        # Aynı gün zaten kontrol edilen fonları (raporu henüz yayımlanmamış olabilir) yeniden sorgulama
        left = run(days=70, budget_min=budget_min, workers=workers, only_codes=set(todo), log=log, skip_checked_today=True,
                   do_discover=False)
    remaining = budget_min - (time.time() - t0) / 60
    if left == 0 and remaining > 1:                       # seyrek raporlayan fonların geçmişi
        left = history(budget_min=remaining, workers=workers, log=log)
        remaining = budget_min - (time.time() - t0) / 60
    if left == 0 and remaining > 1:                       # bekleyen fon kalmadıysa boş kalan raporları yeniden ayrıştır
        left = reparse(budget_min=remaining, workers=workers, log=log)
        remaining = budget_min - (time.time() - t0) / 60
    if left == 0 and remaining > 1:                       # vadeli (VİOP) bölümü okunmamış raporlar
        left = derivs(budget_min=remaining, log=log, lock=False)
        remaining = budget_min - (time.time() - t0) / 60
    if left == 0 and remaining > 1:                       # hisse listesi boş kalan raporlar (yeni düzenler / OCR)
        repair(log=log, budget_min=remaining)
    return left


def status() -> dict:
    con = connect()
    try:
        return {
            'funds': dict(con.execute('SELECT COALESCE(status,"pending"), COUNT(*) FROM kap_funds GROUP BY 1').fetchall()),
            'reports': con.execute('SELECT COUNT(*), COUNT(DISTINCT fund_code), MIN(period), MAX(period) FROM kap_reports').fetchone(),
            'by_period': con.execute('SELECT period, COUNT(*) FROM kap_reports GROUP BY 1 ORDER BY 1 DESC LIMIT 6').fetchall(),
            'holdings': con.execute('SELECT COUNT(*) FROM kap_holdings').fetchone()[0],
        }
    finally:
        con.close()


def suspect(since='2026-09', log=print, pause=3.0, dry=False) -> int:
    """Şüpheli raporları yeniden okur: ima ettiği fiyatı (değer/lot) o ayın ortancasından çok sapan satırı olan
    raporlar (fiziki altın/gümüş kaydı ya da kayık lot sütunu). KAP'a yavaş gider (istek arası `pause` sn)."""
    import statistics
    con = connect()
    rows = con.execute('SELECT fund_code, period, stock, lots, value FROM kap_holdings WHERE period>=? AND lots>0 AND value>0',
                       (since,)).fetchall()
    vals = {}
    for fc, per, st, l, v in rows:
        vals.setdefault((per, st), []).append(v / l)
    med = {k: statistics.median(x) for k, x in vals.items() if len(x) >= 3}
    bad = sorted({(fc, per) for fc, per, st, l, v in rows
                  if (per, st) in med and not (0.4 < (v / l) / med[(per, st)] < 2.5)})
    log(f'şüpheli rapor: {len(bad)}')
    n = 0
    for fc, per in bad:
        r = con.execute('SELECT disclosure_index, published FROM kap_reports WHERE fund_code=? AND period=?', (fc, per)).fetchone()
        if not r or dry:
            log(f'  {fc} {per} {r}')
            continue
        try:
            parsed = parse_disclosure(r[0])
        except Exception as e:                       # noqa: BLE001
            log(f'  {fc} {per} HATA {e}')
            time.sleep(pause * 3)
            continue
        if parsed is not None:
            save_report(con, fc, {'period': per, 'index': r[0], 'published': r[1]}, parsed)
            con.commit()
            n += 1
            log(f'  {fc} {per} -> {len(parsed["holdings"])} hisse')
        time.sleep(pause)
    con.close()
    return n


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['discover', 'run', 'monthly', 'fund', 'status', 'reparse', 'history', 'backfill', 'derivs', 'repair', 'suspect'])
    ap.add_argument('arg', nargs='?')
    ap.add_argument('--days', type=int, default=130)
    ap.add_argument('--budget', type=int, default=60, help='dakika')
    ap.add_argument('--workers', type=int, default=2)
    a = ap.parse_args()
    if a.cmd in ('run', 'history', 'reparse', 'fund', 'suspect') and not _acquire_lock():
        print('başka bir kap_funds süreci çalışıyor (data/kap_monthly.lock), çıkılıyor')
        sys.exit(0)
    if a.cmd == 'discover':
        c = connect()
        discover(c)
        print(status())
    elif a.cmd == 'run':
        run(a.days, a.budget, a.workers)
        print(status())
    elif a.cmd == 'monthly':
        monthly(a.budget, a.workers)
    elif a.cmd == 'history':
        history(a.budget, a.workers)
    elif a.cmd == 'reparse':
        reparse(a.budget, a.workers)
    elif a.cmd == 'backfill':                     # python kap_funds.py backfill 2026-01 --budget 180 --workers 1
        backfill(a.arg or '2026-01', a.budget, a.workers)
        print(status())
    elif a.cmd == 'repair':                       # python kap_funds.py repair 2026-01
        repair(a.arg or '2026-01', budget_min=a.budget)
    elif a.cmd == 'derivs':                       # python kap_funds.py derivs 2026-01 --budget 180
        derivs(a.arg or '2026-01', a.budget)
    elif a.cmd == 'suspect':                      # python kap_funds.py suspect 2026-09  (dry: arg=dry)
        suspect('2026-09' if a.arg in (None, 'dry') else a.arg, dry=(a.arg == 'dry'))
    elif a.cmd == 'fund':
        run(a.days, a.budget, 1, only_codes={a.arg.upper()})
        print(status())
    else:
        print(json.dumps(status(), ensure_ascii=False, indent=1, default=str))
