"""
Günlük otomatik veri güncelleme — PythonAnywhere Scheduled Task için.

Son 3 günü çeker; geç gelen / eksik kalan veriler tamamlanır.
Log: ~/tr-data-dashboard/logs/collect_YYYY-MM-DD.log
"""

import datetime
import logging
import os
import sys

# Proje kökünü path'e ekle
ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Log dizini
LOG_DIR = os.path.join(ROOT, "logs")
os.makedirs(LOG_DIR, exist_ok=True)

today = datetime.date.today()
log_file = os.path.join(LOG_DIR, f"collect_{today}.log")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(log_file, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger(__name__)

log.info("=== Günlük güncelleme başlıyor: %s ===", today)

# ── TEFAS fon verisi ──────────────────────────────────────
try:
    from tefas_backend.collector import collect_range

    end   = today
    start = end - datetime.timedelta(days=3)

    log.info("TEFAS çekiliyor: %s -> %s", start, end)
    collect_range(start, end, skip_composition=False, batch_days=7)
    log.info("TEFAS tamamlandı.")

except Exception as e:
    log.exception("TEFAS hatası: %s", e)

# ── TCMB Rezervleri (Analitik Bilanço) ───────────────────
try:
    from update import update_ab_surplus
    n = update_ab_surplus()
    log.info("TCMB AB: +%d yeni kayıt.", n)
except Exception as e:
    log.exception("TCMB AB hatası: %s", e)

# ── TÜİK konut satışları ──────────────────────────────────
try:
    from konut_satis import update_sales, update_provinces
    log.info("TÜİK konut: %d aylık kayıt güncellendi.", update_sales())
    log.info("TÜİK konut iller: %d kayıt güncellendi.", update_provinces())
except Exception as e:
    log.exception("TÜİK konut hatası: %s", e)

# ── TSPB kredili işlem verisi (yalnızca TSPB yeni dosya yayınladıysa indirir) ──
try:
    import tspb_kredili
    tspb_kredili.update(log=log.info)
except Exception as e:
    log.exception("TSPB kredili hatası: %s", e)

# ── İstatistikler: fonların 2026 getiri ayrıştırması (fund_attrib) ──
try:
    import fund_attrib
    fund_attrib.build(log=log.info)
except Exception as e:
    log.exception("Fon analizi hatası: %s", e)

# ── Para akışı sayfaları: sık aralıkları önceden hesapla (açılış hızlı olsun) ──
try:
    import warm_flow_cache
    warm_flow_cache.warm(log=log.info)
except Exception as e:
    log.exception("Akış önbelleği hatası: %s", e)

log.info("=== Tamamlandı ===")
