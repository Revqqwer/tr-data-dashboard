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
    today = date.today()
    flow_start = max(date(2014, 2, 28), date.fromisoformat(last_flow) - timedelta(days=42)) if last_flow else date(2014, 2, 28)
    stock_start = max(date(2024, 6, 28), date.fromisoformat(last_stock) - timedelta(days=42)) if last_stock else date(2024, 6, 28)
    flows = fetch_weekly(FLOW, flow_start, today, key)
    stocks = fetch_weekly(STOCK, stock_start, today, key)
    if not flows or not stocks:
        raise ValueError('EVDS DTH veri gruplarından biri boş döndü.')
    with sqlite3.connect(db_path) as conn:
        for day, values in flows.items():
            upsert_detail(conn, day, values)
        for day, values in stocks.items():
            if all(k in values for k in ('bireysel', 'tuzel', 'toplam')):
                conn.execute('''INSERT INTO dth (tarih,bireysel,tuzel,toplam) VALUES (?,?,?,?)
                    ON CONFLICT(tarih) DO UPDATE SET bireysel=excluded.bireysel,tuzel=excluded.tuzel,toplam=excluded.toplam''',
                    (day, values['bireysel'], values['tuzel'], values['toplam']))
            upsert_detail(conn, day, values)
    return len(flows), len(stocks)


if __name__ == '__main__':
    flow_count, stock_count = update_detail()
    print(f'TCMB DTH: {flow_count} haftalık akım, {stock_count} haftalık stok kaydı güncellendi.')
