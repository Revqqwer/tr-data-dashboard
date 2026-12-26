"""
Para akışı sayfalarının sık kullanılan aralıklarını önceden hesaplayıp disk önbelleğine yazar.
daily_collect.py sonunda çağrılır; elle: python warm_flow_cache.py
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _ranges(dates, presets):
    """Frontend'deki useTableRange ile aynı başlangıç/bitiş seçimi (dates: yeniden eskiye)."""
    out = []
    for p in presets:
        if p == "all":
            out.append((p, dates[-1], dates[0]))
        elif p == "ytd":
            inyear = [d for d in dates if d[:4] == dates[0][:4]]
            out.append((p, inyear[-1], dates[0]))
        else:
            n = int(p)
            out.append((p, dates[min(n - 1, len(dates) - 1)], dates[0]))
    return out


def _qs(**kw):
    from urllib.parse import urlencode
    return urlencode({k: v for k, v in kw.items() if v})


def warm(log=print):
    from flask import Flask
    from tefas_api import tefas_bp
    from tefas_backend import resp_cache

    resp_cache.bump_generation()
    app = Flask(__name__)
    app.register_blueprint(tefas_bp)
    c = app.test_client()
    t0 = time.time()

    def hit(url):
        t = time.time()
        r = c.get(url)
        log(f"  {r.status_code} {time.time() - t:6.1f}s {url}")

    hit("/api/flow/available-dates?limit=365")
    dates = c.get("/api/flow/available-dates?limit=365").get_json() or []
    if not dates:
        log("tarih yok, ısıtma atlandı")
        return

    # Akış sayfası (FlowExplorer) — fon tipi: tümü
    for p, s, e in _ranges(dates, ["1", "7", "14", "30", "60", "90", "ytd", "all"]):
        if s == e:
            hit("/api/flow/asset-class?" + _qs(date=e))
            hit("/api/categories?" + _qs(date=e))
            hit("/api/flow/asset-class/history?" + _qs(days="1"))
        else:
            hit("/api/flow/asset-class/history?" + _qs(start=s, end=e))
            hit("/api/flow/asset-class?" + _qs(start=s, end=e))
            hit("/api/categories?" + _qs(start=s, end=e))

    # Liderboard — fon tipi: tümü, kategori yok
    for p, s, e in _ranges(dates, ["1", "7", "14", "30", "60", "90", "all"]):
        if s == e:
            hit("/api/leaderboard?" + _qs(limit="50", date=e))
        else:
            hit("/api/leaderboard?" + _qs(limit="50", start=s, end=e))

    # İstatistikler — BIST'i geçen hisse yoğun fonlar (varsayılan 90G) + Fon Ara listesi
    for d in ["90", "30", "7", "14", "all"]:
        hit("/api/stats/beat-bist?" + _qs(days=d))
    hit("/api/funds")

    log(f"Akış önbelleği ısıtıldı: {time.time() - t0:.0f} sn")


if __name__ == "__main__":
    warm()
