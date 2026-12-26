"""
tefas.db'ye fon+tarih birleşik indeksleri ekler (fon bazlı sorgular: Fon Ara, fon grafiği,
istatistik fon getirisi, kapanan fon hesabı). Tek seferlik; tekrar çalıştırmak zararsız.
    python create_indexes.py
"""
import os
import sqlite3
import time

DB = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "tefas.db")
IDX = [
    ("ix_fund_daily_code_date", "fund_daily", "code, trade_date"),
    ("ix_fund_flow_code_date", "fund_flow", "code, trade_date"),
    ("ix_fund_composition_code_date", "fund_composition", "code, trade_date"),
]

con = sqlite3.connect(DB, timeout=120)
for name, tbl, cols in IDX:
    t = time.time()
    con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {tbl}({cols})")
    con.commit()
    print(f"{name}: {time.time() - t:.1f} sn")
t = time.time()
con.execute("ANALYZE")
con.commit()
print(f"ANALYZE: {time.time() - t:.1f} sn")
con.close()
