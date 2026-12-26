"""
Para akışı API yanıtları için disk önbelleği.

Anahtar = (endpoint adı, sıralı sorgu parametreleri, fund_flow'daki son işlem tarihi).
Yeni gün verisi gelince son tarih değişir → eski kayıtlar kendiliğinden geçersizleşir
ve bir sonraki yazımda silinir. Dosyada tutulduğu için tüm web işçileri ve reload
sonrası da paylaşılır; daily_collect sonunda warm_flow_cache.py sık aralıkları önceden üretir.
"""

import hashlib
import json
import os
import threading
import time

from sqlalchemy import func
from sqlmodel import Session, select

from tefas_backend.database import FundFlow, engine

VERSION = "v1"   # hesap mantığı değişince artır → eski önbellek kullanılmaz
CACHE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "api_cache")

_mem: dict = {}
_lock = threading.Lock()
_last = {"ts": 0.0, "val": None}


GEN_FILE = os.path.join(CACHE_DIR, "_gen")


def _generation() -> str:
    try:
        with open(GEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip() or "0"
    except OSError:
        return "0"


def bump_generation():
    """Veri toplandıktan sonra çağrılır: son tarih aynı kalsa bile (geç gelen düzeltmeler)
    tüm eski önbellek geçersiz olur."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(GEN_FILE, "w", encoding="utf-8") as f:
        f.write(str(int(time.time())))
    _last.update(ts=0.0, val=None)


def last_trade_date() -> str:
    """fund_flow'daki son tarih + önbellek kuşağı; 60 sn işçi içinde tutulur."""
    now = time.time()
    if _last["val"] is not None and now - _last["ts"] < 60:
        return _last["val"]
    with Session(engine) as db:
        d = db.exec(select(func.max(FundFlow.trade_date))).first()
    _last.update(ts=now, val=f"{d}-g{_generation()}")
    return _last["val"]


def _key(name: str, args: dict, last: str) -> str:
    items = sorted((k, str(v)) for k, v in args.items() if v not in (None, ""))
    raw = json.dumps([VERSION, name, items, last], ensure_ascii=False)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def get_or_compute(name: str, args: dict, compute):
    """compute() JSON'a çevrilebilir veri döndürmeli. (veri, önbellekten_mi) döner."""
    last = last_trade_date()
    k = _key(name, args, last)
    hit = _mem.get(k)
    if hit is not None:
        return hit, True
    path = os.path.join(CACHE_DIR, f"{last}_{k}.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        _remember(k, data)
        return data, True
    except (OSError, ValueError):
        pass

    data = compute()
    _remember(k, data)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"), default=str)
        os.replace(tmp, path)
        _purge_old(last)
    except OSError:
        pass
    return data, False


def _remember(k, data):
    with _lock:
        if len(_mem) > 200:
            _mem.clear()
        _mem[k] = data


def _purge_old(last: str):
    """Son tarihe ait olmayan (eski güne ait) önbellek dosyalarını sil."""
    try:
        for fn in os.listdir(CACHE_DIR):
            if fn.endswith((".json", ".tmp")) and not fn.startswith(last + "_"):
                try:
                    os.remove(os.path.join(CACHE_DIR, fn))
                except OSError:
                    pass
    except OSError:
        pass
