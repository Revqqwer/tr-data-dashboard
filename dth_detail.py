"""Haftalık TCMB DTH: arındırılmış değişimler ve mevduat bileşimi."""

import os
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

DB_PATH = Path(__file__).resolve().parent / 'data' / 'cache.db'
EVDS_BASE = 'https://evds3.tcmb.gov.tr/igmevdsms-dis'

# TCMB Tablo 5 (milyon USD), Tablo 4 (milyon USD), Tablo 2 (bin TL).
FLOW = {
    'net_toplam': 'TP.HPBITABLO5.1', 'net_bireysel': 'TP.HPBITABLO5.2',
    'net_tuzel': 'TP.HPBITABLO5.7', 'parite': 'TP.HPBITABLO5.12',
    'net_birey_usd': 'TP.HPBITABLO5.3', 'net_birey_eur': 'TP.HPBITABLO5.4',
    'net_birey_diger': 'TP.HPBITABLO5.5', 'net_birey_altin': 'TP.HPBITABLO5.6',
    'net_tuzel_usd': 'TP.HPBITABLO5.8', 'net_tuzel_eur': 'TP.HPBITABLO5.9',
    'net_tuzel_diger': 'TP.HPBITABLO5.10', 'net_tuzel_altin': 'TP.HPBITABLO5.11',
}
STOCK = {
    'bireysel': 'TP.HPBITABLO4.3', 'tuzel': 'TP.HPBITABLO4.8', 'toplam': 'TP.HPBITABLO4.2',
    'birey_usd': 'TP.HPBITABLO4.4', 'birey_eur': 'TP.HPBITABLO4.5',
    'birey_diger': 'TP.HPBITABLO4.6', 'birey_altin': 'TP.HPBITABLO4.7',
    'tuzel_usd': 'TP.HPBITABLO4.9', 'tuzel_eur': 'TP.HPBITABLO4.10',
    'tuzel_diger': 'TP.HPBITABLO4.11', 'tuzel_altin': 'TP.HPBITABLO4.12',
    'tl_mevduat': 'TP.HPBITABLO2.3', 'yp_mevduat_tl': 'TP.HPBITABLO2.6',
    'birey_tl': 'TP.HPBITABLO2.4', 'birey_yp_tl': 'TP.HPBITABLO2.7',
    'tuzel_tl': 'TP.HPBITABLO2.5', 'tuzel_yp_tl': 'TP.HPBITABLO2.8',
}
DETAIL_FIELDS = tuple(FLOW) + tuple(k for k in STOCK if k not in ('bireysel', 'tuzel', 'toplam'))

# TCMB's 2025 revision is available from 28 June 2024. Before that date,
# aggregate the archived deposit-bank and participation-bank series.
ARCHIVE_START = date(2012, 12, 14)
STOCK_START = date(2024, 6, 28)
ARCHIVE_USD = {
    'bireysel': ('28', '59'), 'tuzel': ('41', '66'),
    'birey_usd': ('29', '60'), 'birey_eur': ('31', '62'),
    'birey_diger': ('32', '63'), 'birey_altin': ('321', '631'),
    'tuzel_usd': ('42', '67'), 'tuzel_eur': ('44', '69'),
    'tuzel_diger': ('45', '70'), 'tuzel_altin': ('451', '701'),
}
ARCHIVE_TL = {
    'tl_mevduat': ('003', '047'),
    # Savings deposits at deposit banks and individuals at participation banks.
    'birey_tl': ('006', '012', '018', '025', '031', '037', '049', '054'),
    'yp_mevduat_tl': ('069', '100'),
    'birey_yp_tl': ('078', '101'), 'tuzel_yp_tl': ('087', '104'),
}


def fetch_archive_group(groups, prefix, key):
    codes = {code: prefix + code for group in groups.values() for code in group}
    raw = fetch_weekly(codes, ARCHIVE_START, STOCK_START - timedelta(days=1), key)
    # EVDS can return the last weekly observation beyond the requested end date.
    first, cutoff = ARCHIVE_START.isoformat(), STOCK_START.isoformat()
    return {day: {field: sum(values[code] for code in group)
                  for field, group in groups.items() if all(code in values for code in group)}
            for day, values in raw.items() if first <= day < cutoff}


def fetch_archive_stocks(key):
    usd = fetch_archive_group(ARCHIVE_USD, 'TP.YPMEVD.M', key)
    tl = fetch_archive_group(ARCHIVE_TL, 'TP.MEVDUAT.I', key)
    rows = {}
    for day in sorted(usd.keys() | tl.keys()):
        values = {**usd.get(day, {}), **tl.get(day, {})}
        if all(field in values for field in ('bireysel', 'tuzel')):
            values['toplam'] = values['bireysel'] + values['tuzel']
        if all(field in values for field in ('tl_mevduat', 'birey_tl')):
            values['tuzel_tl'] = values['tl_mevduat'] - values['birey_tl']
        if values:
            rows[day] = values
    # Require full coverage at both ends before writing this static archive.
    first = ARCHIVE_START.isoformat()
    last = (STOCK_START - timedelta(days=7)).isoformat()
    for day in (first, last):
        if not all(field in rows.get(day, {}) for field in ('toplam', 'tl_mevduat', 'yp_mevduat_tl')):
            raise ValueError(f'EVDS arşiv verisi eksik: {day}')
    if not all(field in rows[last] for field in STOCK):
        raise ValueError('EVDS arşiv son haftasında eksik mevduat kırılımı var.')
    return rows


def init_detail(conn):
    columns = ', '.join(f'{field} REAL' for field in DETAIL_FIELDS)
    conn.execute(f'CREATE TABLE IF NOT EXISTS dth_detail (tarih TEXT PRIMARY KEY, {columns})')


def fetch_weekly(series, start, end, key):
    results = {}
    # Parçalı istekler EVDS gözlem sınırının altında kalır.
    while start <= end:
        stop = min(start + timedelta(days=729), end)
        url = (f'{EVDS_BASE}/series={"-".join(series.values())}'
               f'&startDate={start:%d-%m-%Y}&endDate={stop:%d-%m-%Y}&type=json')
        response = requests.get(url, headers={'key': key}, timeout=45)
        response.raise_for_status()
        for item in response.json().get('items', []):
            day = datetime.strptime(item['Tarih'], '%d-%m-%Y').date().isoformat()
            values = {field: float(item[code.replace('.', '_')])
                      for field, code in series.items() if item.get(code.replace('.', '_')) not in (None, '')}
            if values:
                results.setdefault(day, {}).update(values)
        start = stop + timedelta(days=1)
    return results


def upsert_detail(conn, day, values):
    fields = [field for field in DETAIL_FIELDS if field in values]
    if fields:
        columns = ','.join(['tarih', *fields])
        placeholders = ','.join('?' for _ in range(len(fields) + 1))
        updates = ','.join(f'{field}=excluded.{field}' for field in fields)
        conn.execute(f'INSERT INTO dth_detail ({columns}) VALUES ({placeholders}) ON CONFLICT(tarih) DO UPDATE SET {updates}',
                     [day, *(values[field] for field in fields)])


def update_detail(db_path=DB_PATH):
    key = os.getenv('EVDS_KEY')
    if not key:
        raise RuntimeError('EVDS_KEY tanımlı değil.')
    with sqlite3.connect(db_path) as conn:
        init_detail(conn)
        last_flow = conn.execute('SELECT MAX(tarih) FROM dth_detail WHERE net_toplam IS NOT NULL').fetchone()[0]
        last_stock = conn.execute('SELECT MAX(tarih) FROM dth_detail WHERE tl_mevduat IS NOT NULL').fetchone()[0]
        archive_loaded = conn.execute('SELECT 1 FROM dth_detail WHERE tarih = ? AND tl_mevduat IS NOT NULL', (ARCHIVE_START.isoformat(),)).fetchone()
    today = date.today()
    flow_start = max(date(2014, 2, 28), date.fromisoformat(last_flow) - timedelta(days=42)) if last_flow else date(2014, 2, 28)
    stock_start = max(STOCK_START, date.fromisoformat(last_stock) - timedelta(days=42)) if last_stock else STOCK_START
    flows = fetch_weekly(FLOW, flow_start, today, key)
    stocks = fetch_weekly(STOCK, stock_start, today, key)
    if not flows or not stocks:
        raise ValueError('EVDS DTH veri gruplarından biri boş döndü.')
    archive = {} if archive_loaded else fetch_archive_stocks(key)
    with sqlite3.connect(db_path) as conn:
        for day, values in archive.items():
            if all(k in values for k in ('bireysel', 'tuzel', 'toplam')):
                conn.execute('INSERT OR IGNORE INTO dth (tarih,bireysel,tuzel,toplam) VALUES (?,?,?,?)',
                             (day, values['bireysel'], values['tuzel'], values['toplam']))
            upsert_detail(conn, day, values)
        for day, values in flows.items():
            upsert_detail(conn, day, values)
        for day, values in stocks.items():
            if all(k in values for k in ('bireysel', 'tuzel', 'toplam')):
                conn.execute('''INSERT INTO dth (tarih,bireysel,tuzel,toplam) VALUES (?,?,?,?)
                    ON CONFLICT(tarih) DO UPDATE SET bireysel=excluded.bireysel,tuzel=excluded.tuzel,toplam=excluded.toplam''',
                    (day, values['bireysel'], values['tuzel'], values['toplam']))
            upsert_detail(conn, day, values)
    return len(flows), len(stocks) + len(archive)


if __name__ == '__main__':
    flow_count, stock_count = update_detail()
    print(f'TCMB DTH: {flow_count} haftalık akım, {stock_count} haftalık stok kaydı güncellendi.')
