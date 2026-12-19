"""Geçmiş fund_flow satırlarını collector._net_flow kuralıyla düzeltir (pay sayısı verisi hatalı günler).
Yalnızca değişen satırlar yazılır. Kullanım: python repair_flows.py [başlangıç tarihi, ör. 2025-01-01] [dry]"""
import sqlite3, sys, datetime
from types import SimpleNamespace as NS
from tefas_backend.collector import _net_flow

DB = 'data/tefas.db'
start = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] != 'dry' else '2000-01-01'
dry = 'dry' in sys.argv
c = sqlite3.connect(DB, timeout=60)
dates = [r[0] for r in c.execute('SELECT DISTINCT trade_date FROM fund_daily WHERE trade_date >= ? ORDER BY trade_date', (start,))]
prev_d = c.execute('SELECT MAX(trade_date) FROM fund_daily WHERE trade_date < ?', (dates[0],)).fetchone()[0] if dates else None
load = lambda d: {code: NS(shares=sh, price=px, aum=aum) for code, sh, px, aum in
                  c.execute('SELECT code, shares, price, aum FROM fund_daily WHERE trade_date=?', (d,))}
prev = load(prev_d) if prev_d else {}
changed, delta = 0, 0.0
for d in dates:
    cur = load(d)
    old = {code: nf for code, nf in c.execute('SELECT code, net_flow FROM fund_flow WHERE trade_date=?', (d,))}
    upd = []
    for code, t in cur.items():
        p = prev.get(code)
        if not p or t.shares is None or t.price is None or p.shares is None or code not in old:
            continue
        nf = _net_flow(p, t)
        o = old[code]
        if o is None or abs(nf - o) > 1.0:
            fp = (nf / p.aum * 100) if p.aum else None
            upd.append((nf, fp, d, code))
            delta += nf - (o or 0)
            if abs(nf - (o or 0)) > 1e8:
                print(d, code, 'eski', round((o or 0) / 1e6, 1), 'yeni', round(nf / 1e6, 1))
    if upd and not dry:
        c.executemany('UPDATE fund_flow SET net_flow=?, flow_pct=? WHERE trade_date=? AND code=?', upd)
        c.commit()
    changed += len(upd)
    prev = cur
print('degisen satir', changed, 'toplam fark mr', round(delta / 1e9, 1), '(dry)' if dry else '')
