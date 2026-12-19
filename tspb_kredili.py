"""
TSPB — Aracı kurumların kredili işlemleri (hisse senedi teminatlı kredi).

Kaynak: https://tspb.org.tr/veriler/  ("Aracı Kurumların Kredili İşlemleri" xlsx'leri)
  - güncel yıl dosyası (2026-, aylık)  +  arşiv (2002-2025; 2025 aylık, öncesi çeyreklik)
Çıktı: data/tspb_kredili.json  →  {updated, source_files, rows:[{p, firms, agreements, users, volume, per_user}]}

Kullanım:  python tspb_kredili.py        (yalnızca yeni dosya yayınlandıysa indirir)
           python tspb_kredili.py --force
"""
import datetime
import io
import json
import os
import re
import sys

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, 'data', 'tspb_kredili.json')
PAGE = 'https://tspb.org.tr/veriler/'
UA = {'User-Agent': 'Mozilla/5.0 (3nfinans veri guncelleyici)'}


def _links():
    html = requests.get(PAGE, headers=UA, timeout=30).text
    urls = re.findall(r'href="(https://tspb\.org\.tr/wp-content/uploads/[^"]+\.xlsx?)"', html)
    cur = [u for u in urls if 'Kredili_Islemleri' in u]
    spz = [u for u in urls if 'Spozet' in u]
    arc = [u for u in urls if re.search(r'Krediler_\d{4}-\d{6}', u)]
    if not cur and not arc:
        raise RuntimeError('TSPB sayfasında kredili işlem dosyası bulunamadı')
    return (cur[0] if cur else None), (arc[0] if arc else None), (spz[0] if spz else None)


def _parse(content: bytes):
    import openpyxl
    ws = openpyxl.load_workbook(io.BytesIO(content), data_only=True).worksheets[0]
    rows = []
    for r in ws.iter_rows(values_only=True):
        p = str(r[1] or '').replace(' ', '')
        if not re.fullmatch(r'\d{4}-\d{2}', p) or r[5] in (None, ''):
            continue
        firms, agr, users, vol = (float(r[i]) if r[i] not in (None, '') else None for i in (2, 3, 4, 5))
        rows.append({'p': p, 'firms': int(firms) if firms else None, 'agreements': int(agr) if agr else None,
                     'users': int(users) if users else None, 'volume': vol,
                     'per_user': (vol / users) if vol and users else None})
    return rows


def _mcap(content: bytes):
    """Sermaye Piyasası Özet Verileri: 'Halka Açık Şirketlerin Toplam Piyasa Değeri' (milyon TL) → {YYYY-MM: TL}."""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    out = {}
    for ws in wb.worksheets:
        hdr = None
        for row in ws.iter_rows(values_only=True):
            cells = [c for c in row if c not in (None, '')]
            pers = [str(c).strip() for c in cells if re.fullmatch(r'\d{4}/\d{2}', str(c).strip())]
            if len(pers) >= 3:
                hdr = row
                continue
            lab = str(cells[0]).strip() if cells else ''
            if hdr and ((lab.startswith('Halka A') and 'Toplam' in lab) or lab.startswith('Toplam Piyasa De')):
                yr = ws.title.strip() if re.fullmatch(r'\d{4}', ws.title.strip()) else None
                for h, v in zip(hdr, row):
                    h = str(h or '').strip()
                    if re.fullmatch(r'\d{4}/\d{2}', h) and isinstance(v, (int, float)) and v > 0:
                        # TSPB başlıklarında yıl yazım hataları var (2017 sayfasında '2016/04' gibi) → yıl sayfa adından
                        out[f"{yr or h[:4]}-{h[5:]}"] = float(v) * 1e6
                break
    return out


def _add_usd(rows, log=print):
    """Her döneme ay sonu USD/TRY kuru (TradingView FX_IDC, o güne kadarki son kapanış) + USD karşılıkları."""
    import calendar
    from tv_ws import _fetch_tv_ws
    fx = _fetch_tv_ws('USDTRY', 'FX_IDC', n_bars=7000) or {}
    days = sorted(fx)
    if not days:
        log('TSPB kredili: USDTRY alınamadı, USD alanları boş')
        return
    import bisect
    for r in rows:
        y, m = int(r['p'][:4]), int(r['p'][5:])
        end = f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"
        i = bisect.bisect_right(days, end) - 1
        if i < 0:
            continue
        rate = fx[days[i]]
        r['usdtry'] = rate
        r['volume_usd'] = r['volume'] / rate if r.get('volume') else None
        r['per_user_usd'] = r['per_user'] / rate if r.get('per_user') else None
    # BIST100 ay sonu kapanışı (TradingView, 2020 sıfır atması düzeltilmiş) + USD karşılığı
    xu = _fetch_tv_ws('XU100', 'BIST', n_bars=7000) or {}
    xd = sorted(xu)
    if not xd:
        log('TSPB kredili: XU100 alınamadı')
        return
    for r in rows:
        y, m = int(r['p'][:4]), int(r['p'][5:])
        end = f"{y}-{m:02d}-{calendar.monthrange(y, m)[1]:02d}"
        i = bisect.bisect_right(xd, end) - 1
        if i >= 0 and r.get('usdtry'):
            r['xu100'] = xu[xd[i]]
            r['xu100_usd'] = xu[xd[i]] / r['usdtry']


def load():
    try:
        with open(OUT, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def update(force=False, log=print, cur_override=None):
    cur, arc, spz = _links()
    if cur_override:
        cur = cur_override
    old = load() or {}
    files = [u for u in (arc, cur, spz) if u]
    if not force and old.get('source_files') == files and old.get('rows') and 'xu100_usd' in old['rows'][-1]:
        log('TSPB kredili: değişiklik yok')
        return False
    by_p = {}
    for u in (arc, cur):                               # arşiv önce, güncel dosya üzerine yazar
        if u:
            for r in _parse(requests.get(u, headers=UA, timeout=60).content):
                by_p[r['p']] = r
    # TSPB bazen yalnızca birkaç kurumun bildirdiği eksik ayı yayımlıyor (14.12.2026 dosyası: Ağu 5, Eki 3 kurum;
    # Kasım silinmiş). Kurum sayısı komşu aylara göre çok düşükse o ayı alma; önceki eksiksiz değeri koru.
    import statistics
    olds = {r['p']: r for r in (old.get('rows') or [])}
    def _ok(r, ref):
        return r.get('firms') and r['firms'] >= 0.6 * ref
    ref = statistics.median([r['firms'] for r in by_p.values() if r.get('firms')] or [0])
    for k in list(by_p):
        if not _ok(by_p[k], ref):
            if k in olds and _ok(olds[k], ref):
                log(f"TSPB kredili: {k} eksik ({by_p[k]['firms']} kurum) → önceki veri korundu")
                by_p[k] = {f: olds[k][f] for f in ('p', 'firms', 'agreements', 'users', 'volume', 'per_user')}
            else:
                log(f"TSPB kredili: {k} eksik ({by_p[k]['firms']} kurum) → atlandı")
                del by_p[k]
    last_new = max(by_p) if by_p else ''
    for k, r in olds.items():                      # yeni dosyada kaybolan son aylar (ör. silinen Kasım)
        if k > last_new and _ok(r, ref):
            log(f"TSPB kredili: {k} yeni dosyada yok → önceki veri korundu")
            by_p[k] = {f: r[f] for f in ('p', 'firms', 'agreements', 'users', 'volume', 'per_user')}
    rows = [by_p[k] for k in sorted(by_p)]
    if len(rows) < 12:
        raise RuntimeError(f'TSPB kredili: beklenenden az satır ({len(rows)})')
    _add_usd(rows, log)
    if spz:
        try:
            mc = _mcap(requests.get(spz, headers=UA, timeout=120).content)
            for r in rows:
                if r['p'] in mc:
                    r['mcap'] = mc[r['p']]
                    r['ratio'] = r['volume'] / mc[r['p']] * 100 if r.get('volume') else None
            log(f'TSPB piyasa değeri: {len(mc)} ay')
        except Exception as e:                      # piyasa değeri yoksa kredi verisi yine yazılır
            log(f'TSPB piyasa değeri okunamadı: {e}')
    data = {'updated': datetime.datetime.now().isoformat(timespec='seconds'), 'source': PAGE,
            'source_files': files, 'rows': rows}
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, OUT)
    log(f"TSPB kredili: {len(rows)} dönem, son {rows[-1]['p']}")
    return True


if __name__ == '__main__':
    _o = [a for a in sys.argv[1:] if a.startswith('http')]
    update(force='--force' in sys.argv, cur_override=_o[0] if _o else None)
