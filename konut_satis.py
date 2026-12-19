"""TÜİK aylık konut satış sayılarını SQLite önbelleğine aktarır."""

import csv
import sqlite3
from datetime import date
from pathlib import Path

import requests

TUIK_BASE = 'https://databrowser2.tuik.gov.tr/api/core/nodes/1/datasets/'
SALES_FLOW = 'DF_SATIS_SEKLI_SATIS_DURUMU_V3'
FOREIGN_FLOW = 'DF_YABANCILARA_SATIS_V3'
DB_PATH = Path(__file__).resolve().parent / 'data' / 'cache.db'
PROVINCE_FLOW = 'DF_SATIS_SEKLI_DURUMU_ILILCE_V3'
# İBBS düzey 3 il kodları.
PROVINCES = {
    'TR100': 'İstanbul',
    'TR211': 'Tekirdağ',
    'TR212': 'Edirne',
    'TR213': 'Kırklareli',
    'TR221': 'Balıkesir',
    'TR222': 'Çanakkale',
    'TR310': 'İzmir',
    'TR321': 'Aydın',
    'TR322': 'Denizli',
    'TR323': 'Muğla',
    'TR331': 'Manisa',
    'TR332': 'Afyonkarahisar',
    'TR333': 'Kütahya',
    'TR334': 'Uşak',
    'TR411': 'Bursa',
    'TR412': 'Eskişehir',
    'TR413': 'Bilecik',
    'TR421': 'Kocaeli',
    'TR422': 'Sakarya',
    'TR423': 'Düzce',
    'TR424': 'Bolu',
    'TR425': 'Yalova',
    'TR510': 'Ankara',
    'TR521': 'Konya',
    'TR522': 'Karaman',
    'TR611': 'Antalya',
    'TR612': 'Isparta',
    'TR613': 'Burdur',
    'TR621': 'Adana',
    'TR622': 'Mersin',
    'TR631': 'Hatay',
    'TR632': 'Kahramanmaraş',
    'TR633': 'Osmaniye',
    'TR711': 'Kırıkkale',
    'TR712': 'Aksaray',
    'TR713': 'Niğde',
    'TR714': 'Nevşehir',
    'TR715': 'Kırşehir',
    'TR721': 'Kayseri',
    'TR722': 'Sivas',
    'TR723': 'Yozgat',
    'TR811': 'Zonguldak',
    'TR812': 'Karabük',
    'TR813': 'Bartın',
    'TR821': 'Kastamonu',
    'TR822': 'Çankırı',
    'TR823': 'Sinop',
    'TR831': 'Samsun',
    'TR832': 'Tokat',
    'TR833': 'Çorum',
    'TR834': 'Amasya',
    'TR901': 'Trabzon',
    'TR902': 'Ordu',
    'TR903': 'Giresun',
    'TR904': 'Rize',
    'TR905': 'Artvin',
    'TR906': 'Gümüşhane',
    'TRA11': 'Erzurum',
    'TRA12': 'Erzincan',
    'TRA13': 'Bayburt',
    'TRA21': 'Ağrı',
    'TRA22': 'Kars',
    'TRA23': 'Iğdır',
    'TRA24': 'Ardahan',
    'TRB11': 'Malatya',
    'TRB12': 'Elazığ',
    'TRB13': 'Bingöl',
    'TRB14': 'Tunceli',
    'TRB21': 'Van',
    'TRB22': 'Muş',
    'TRB23': 'Bitlis',
    'TRB24': 'Hakkari',
    'TRC11': 'Gaziantep',
    'TRC12': 'Adıyaman',
    'TRC13': 'Kilis',
    'TRC21': 'Şanlıurfa',
    'TRC22': 'Diyarbakır',
    'TRC31': 'Mardin',
    'TRC32': 'Batman',
    'TRC33': 'Şırnak',
    'TRC34': 'Siirt',
}
DETAIL_COLUMNS = ('satis_ilk', 'satis_ikinci', 'satis_yabanci')


def download_series(flow, filters=None, timeout=45):
    criteria = [{"id": key, "filterValues": [value]} for key, value in (filters or {}).items()]
    response = requests.post(f'{TUIK_BASE}TR,{flow},1.0/download/csv', json=criteria, timeout=timeout)
    response.raise_for_status()
    return csv.DictReader(response.content.decode('utf-8-sig').splitlines())


def read_monthly(flow, dimensions):
    series = {name: {} for name in dimensions.values()}
    for row in download_series(flow):
        if (row['FREQ'], row['REF_AREA'], row['INDICATOR'], row['DUZELTME']) != ('M', 'TR', 'MII_KSS', '_Z'):
            continue
        key = (row['SATIS_TURU'], row['KONUT_ISYERI_GSTERGE'], row['SATIS_ADET_PAY'])
        if key not in dimensions:
            continue
        month = date.fromisoformat(row['TIME_PERIOD'] + '-01').isoformat()
        target = series[dimensions[key]]
        if month in target:
            raise ValueError(f'TÜİK mükerrer veri: {month}')
        target[month] = int(row['OBS_VALUE'])
    for name, values in series.items():
        if not values or min(values) != '2013-01-01':
            raise ValueError(f'TÜİK {name} serisi eksik.')
        last = date.fromisoformat(max(values))
        if len(values) != (last.year - 2013) * 12 + last.month or min(values.values()) < 0:
            raise ValueError(f'TÜİK {name} serisinde eksik veya geçersiz değer var.')
    return series


def fetch_sales():
    series = read_monthly(SALES_FLOW, {
        ('_T', '2', '_T'): 'toplam', ('1', '2', '1'): 'ipotekli',
        ('2', '3', '1'): 'ilk', ('3', '3', '1'): 'ikinci',
    })
    total, mortgage, first, existing = (series[key] for key in ('toplam', 'ipotekli', 'ilk', 'ikinci'))
    if any(values.keys() != total.keys() for values in (mortgage, first, existing)):
        raise ValueError('TÜİK satış serilerinin dönemleri uyuşmuyor.')
    if any(mortgage[m] > n or first[m] + existing[m] != n for m, n in total.items()):
        raise ValueError('TÜİK konut satış sayıları tutarsız.')
    return [(m, total[m], mortgage[m], first[m], existing[m]) for m in sorted(total)]


def update_sales(db_path=DB_PATH):
    rows = fetch_sales()
    foreign = read_monthly(FOREIGN_FLOW, {('_Z', '4', '1'): 'yabanci'})['yabanci']
    if any(foreign.get(month, 0) > total for month, total, *_ in rows):
        raise ValueError('TÜİK yabancı satış sayısı toplam satışı aşıyor.')
    with sqlite3.connect(db_path) as conn:
        columns = {row[1] for row in conn.execute('PRAGMA table_info(konut)')}
        for column in DETAIL_COLUMNS:
            if column not in columns:
                conn.execute(f'ALTER TABLE konut ADD COLUMN {column} REAL')
        conn.executemany("""
            INSERT INTO konut (tarih, satis_toplam, satis_ipotekli, satis_ilk, satis_ikinci, satis_yabanci)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tarih) DO UPDATE SET
                satis_toplam=excluded.satis_toplam, satis_ipotekli=excluded.satis_ipotekli,
                satis_ilk=excluded.satis_ilk, satis_ikinci=excluded.satis_ikinci,
                satis_yabanci=COALESCE(excluded.satis_yabanci, konut.satis_yabanci)
        """, [(*row, foreign.get(row[0])) for row in rows])
    return len(rows)


def update_provinces(db_path=DB_PATH):
    """Yeni ulusal satış ayı geldiğinde 81 ilin aylık satış serilerini yeniler."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS konut_il (
            tarih TEXT NOT NULL, il TEXT NOT NULL, satis INTEGER NOT NULL,
            PRIMARY KEY (tarih, il))""")
        latest = conn.execute('SELECT MAX(tarih) FROM konut WHERE satis_toplam IS NOT NULL').fetchone()[0]
        cached = conn.execute('SELECT MAX(tarih) FROM konut_il').fetchone()[0]
        if not latest or cached == latest:
            return 0
        national = dict(conn.execute('SELECT tarih, satis_toplam FROM konut WHERE satis_toplam IS NOT NULL'))
    by_month = {}
    filters = {"FREQ": "M", "SATIS_TURU": "_T", "KONUT_ISYERI_GSTERGE": "2",
               "INDICATOR": "MII_KSS", "DUZELTME": "_Z", "SATIS_ADET_PAY": "_Z"}
    for row in download_series(PROVINCE_FLOW, filters):
        if (row['FREQ'], row['SATIS_TURU'], row['KONUT_ISYERI_GSTERGE'], row['INDICATOR'], row['DUZELTME'], row['SATIS_ADET_PAY']) != ('M', '_T', '2', 'MII_KSS', '_Z', '_Z'):
            continue
        code = row['REF_AREA']
        if code not in PROVINCES:
            continue
        month = date.fromisoformat(row['TIME_PERIOD'] + '-01').isoformat()
        bucket = by_month.setdefault(month, {})
        if code in bucket:
            raise ValueError(f'TÜİK il verisi mükerrer: {month} {code}')
        bucket[code] = int(row['OBS_VALUE'])
    if set(by_month) != set(national) or any(sum(values.values()) != national[month] or min(values.values()) < 0 for month, values in by_month.items()):
        raise ValueError('TÜİK il satışları eksik veya toplamla uyuşmuyor.')
    # Toplam tutuyorsa yayımlanmayan ilde o ay satış olmamıştır.
    rows = [(month, name, values.get(code, 0)) for month, values in by_month.items() for code, name in PROVINCES.items()]
    with sqlite3.connect(db_path) as conn:
        conn.executemany('INSERT INTO konut_il VALUES (?,?,?) ON CONFLICT(tarih, il) DO UPDATE SET satis=excluded.satis', rows)
    return len(rows)


if __name__ == '__main__':
    print(f'TÜİK: {update_sales()} aylık konut satış kaydı güncellendi.')
    print(f'TÜİK: {update_provinces()} il satış kaydı güncellendi.')
