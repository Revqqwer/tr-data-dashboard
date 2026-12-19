"""TÜİK aylık konut satış sayılarını SQLite önbelleğine aktarır."""

import csv
import sqlite3
from datetime import date
from pathlib import Path

import requests

TUIK_URL = (
    'https://databrowser2.tuik.gov.tr/api/core/nodes/1/datasets/'
    'TR,DF_SATIS_SEKLI_SATIS_DURUMU_V3,1.0/download/csv'
)
DB_PATH = Path(__file__).resolve().parent / 'data' / 'cache.db'


def fetch_sales():
    response = requests.post(TUIK_URL, json=[], timeout=45)
    response.raise_for_status()
    total, mortgage = {}, {}
    for row in csv.DictReader(response.content.decode('utf-8-sig').splitlines()):
        if (row['FREQ'], row['REF_AREA'], row['INDICATOR'],
                row['KONUT_ISYERI_GSTERGE'], row['DUZELTME']) != ('M', 'TR', 'MII_KSS', '2', '_Z'):
            continue
        series = (row['SATIS_TURU'], row['SATIS_ADET_PAY'])
        if series not in {('_T', '_T'), ('1', '1')}:
            continue
        month = date.fromisoformat(row['TIME_PERIOD'] + '-01').isoformat()
        value = int(row['OBS_VALUE'])
        target = total if series == ('_T', '_T') else mortgage
        if month in target:
            raise ValueError(f'TÜİK mükerrer satış verisi: {month}')
        target[month] = value

    if not total or total.keys() != mortgage.keys() or min(total) != '2013-01-01':
        raise ValueError('TÜİK toplam ve ipotekli satış serileri eksik.')
    last = date.fromisoformat(max(total))
    expected_months = (last.year - 2013) * 12 + last.month
    if len(total) != expected_months:
        raise ValueError('TÜİK konut satış serisinde eksik ay var.')
    if any(not 0 <= mortgage[month] <= count for month, count in total.items()):
        raise ValueError('TÜİK konut satış sayıları tutarsız.')
    return [(month, total[month], mortgage[month]) for month in sorted(total)]


def update_sales(db_path=DB_PATH):
    rows = fetch_sales()
    with sqlite3.connect(db_path) as conn:
        conn.executemany('''
            INSERT INTO konut (tarih, satis_toplam, satis_ipotekli) VALUES (?, ?, ?)
            ON CONFLICT(tarih) DO UPDATE SET
                satis_toplam=excluded.satis_toplam,
                satis_ipotekli=excluded.satis_ipotekli
        ''', rows)
    return len(rows)


if __name__ == '__main__':
    print(f'TÜİK: {update_sales()} aylık konut satış kaydı güncellendi.')
