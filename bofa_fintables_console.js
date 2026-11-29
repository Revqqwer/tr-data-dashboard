/*
 * Fintables AKD (MLB / BofA) — gün gün toplu indirme.
 * Kendi giriş yapmış Fintables sekmenizin DevTools > Console'unda çalıştırın.
 *
 * 1) Aşağıdaki BASLANGIC / BITIS'i ayarlayın, tüm dosyayı konsola yapıştırıp Enter'a basın.
 * 2) Konsol "Sayfada tarihi bir kez değiştirin" derse: AKD sayfasında tarihi değiştirin
 *    (script o isteğin adresini + kimlik başlıklarını yakalayıp aynısını diğer günler için tekrarlar).
 * 3) Her yıl için ayrı bofa_akd_<yıl>.json inecek (tarayıcı 'birden fazla dosya' izni isterse izin verin).
 *
 * Hafta sonları atlanır; resmi tatil (boş sonuç) günleri kayda girmez.
 * Hata alan günler `hatalar` listesinde toplanır, script tekrar çalıştırılınca yalnızca onlar değil
 * tümü denenir (BASLANGIC/BITIS ile daraltabilirsiniz).
 */
(async () => {
  const BROKER = 'MLB';
  const BASLANGIC = '2020-01-01';
  const BITIS = '2025-12-31';
  const BEKLEME_MS = 400;

  const pad = n => String(n).padStart(2, '0');
  const fmt = d => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  const sleep = ms => new Promise(r => setTimeout(r, ms));

  // --- Sayfanın kendi AKD isteğini yakala (adres + başlıklar) ---
  let yakalanan = null;
  const eskiFetch = window.fetch;
  window.fetch = function (input, init) {
    try {
      const url = typeof input === 'string' ? input : input.url;
      if (/akd\/?\?/.test(url) && /brokerage=/.test(url)) {
        let headers = {};
        const h = (init && init.headers) || (typeof input !== 'string' && input.headers);
        if (h) {
          if (typeof h.forEach === 'function' && !Array.isArray(h)) h.forEach((v, k) => headers[k] = v);
          else if (Array.isArray(h)) h.forEach(([k, v]) => headers[k] = v);
          else headers = { ...h };
        }
        yakalanan = { url, headers, credentials: 'omit' };
      }
    } catch (e) {}
    return eskiFetch.apply(this, arguments);
  };

  // Daha önce yapılmış bir istek varsa adresini performans kaydından bulmayı dene
  const eski = performance.getEntriesByType('resource')
    .map(e => e.name).filter(u => /akd\/?\?/.test(u) && /brokerage=/.test(u)).pop();
  if (eski) yakalanan = { url: eski, headers: {}, credentials: 'omit' };

  const dene = async (tarih) => {
    const u = new URL(yakalanan.url, location.href);
    u.searchParams.set('brokerage', BROKER);
    u.searchParams.set('start', tarih);
    u.searchParams.set('end', tarih);
    const r = await eskiFetch(u.toString(), { headers: yakalanan.headers, credentials: yakalanan.credentials });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  };

  // Başlıklar (ör. Authorization) gerekiyorsa sayfanın kendi isteğine ihtiyaç var
  if (!yakalanan) {
    console.log('%cSayfada tarihi bir kez değiştirin (AKD isteği yakalanacak)…', 'color:orange;font-size:14px');
    while (!yakalanan) await sleep(300);
  } else {
    try { await dene(BITIS); }
    catch (e) {
      console.log('Doğrudan istek reddedildi (' + e.message + '). Sayfada tarihi bir kez değiştirin…');
      yakalanan = null;
      while (!yakalanan) await sleep(300);
    }
  }
  console.log('İstek yakalandı:', yakalanan.url);

  let sonuc = {}; const hatalar = [], bos = [];
  const indir = (ad) => {
    const blob = new Blob([JSON.stringify(sonuc)], { type: 'application/json' });
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = ad;
    document.body.appendChild(a); a.click(); a.remove();
    console.log(`%c${ad} indirildi (${Object.keys(sonuc).length} gün)`, 'color:cyan');
    sonuc = {};
  };
  const d = new Date(BASLANGIC + 'T00:00:00'), son = new Date(BITIS + 'T00:00:00');
  let n = 0, yil = d.getFullYear(), toplam = 0;
  for (; d <= son; d.setDate(d.getDate() + 1)) {
    if (d.getFullYear() !== yil) {           // yıl değişti: o yılı ayrı dosya olarak indir
      toplam += Object.keys(sonuc).length;
      if (Object.keys(sonuc).length) indir(`bofa_akd_${yil}.json`);
      yil = d.getFullYear();
    }
    const g = d.getDay();
    if (g === 0 || g === 6) continue;
    const tarih = fmt(d);
    let j = null, hata = null;
    for (let deneme = 0; deneme < 3 && !j; deneme++) {
      try { j = await dene(tarih); }
      catch (e) { hata = String(e.message || e); await sleep(1500); }
    }
    if (j && j.results && j.results.length) sonuc[tarih] = j;
    else if (j) bos.push(tarih);
    else hatalar.push({ tarih, hata });
    if (++n % 20 === 0) console.log(`… ${tarih}`);
    await sleep(BEKLEME_MS);
  }
  toplam += Object.keys(sonuc).length;
  if (Object.keys(sonuc).length) indir(`bofa_akd_${yil}.json`);

  window.fetch = eskiFetch;
  console.log(`%cBitti: ${toplam} gün, ${bos.length} boş (tatil/veri yok), ${hatalar.length} hata`, 'color:lime;font-size:14px');
  if (hatalar.length) console.table(hatalar);
})();
