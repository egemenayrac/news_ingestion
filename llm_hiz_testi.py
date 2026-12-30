"""llm_hiz_testi.py - kurum içi LLM modellerinin hız ve isabet karşılaştırması (Spyder'da F5).

Önbellekte ana modelin cevabı olan ORNEK adet gerçek (haber, şirket) eşleşmesi, EWS'in kendi soruları (ews.olay.ask_pair:
alaka + olay; promptlar zaten /no_think ile biter) ile her modele yeniden sorulur:
  ana    ayarlar.LLM_URL
  mini   ayarlar.LLM_MINI_URL (yoksa LLM_URL'deki "<ANA_LLM_ADI>" -> "<MINI_LLM_ADI>"),
         model adı ayarlar.LLM_MINI_MODEL (yoksa MINI_MODEL; mini sunucu ana modelin adını 404 ile reddediyor)
  diğerleri  EK_MODELLER (coder, large, dev coder); hata veren model atlanmaz, hatası tablonun altına yazılır
Ölçülenler:
  süre           isteğin gidiş-dönüş süresi (kuyruk + prompt okuma + cevap üretme)
  token          sunucunun döndürdüğü usage (prompt_tokens, completion_tokens; düşünme tokenları dahil)
  tok/s          toplam cevap tokenı / toplam süre (pratikte önemli olan bu)
  TTFT, üretim   tek bir akışlı (stream) istekte ilk tokena kadar geçen süre ve saf üretim hızı
  uyum           alaka, olay tipi ve seviye, önbellekteki ana model cevabıyla aynı mı
Önbelleğe bir şey yazılmaz. Sonuç: data/llm_hiz_testi.xlsx. Paralel limit 1 olduğu için istekler sıralıdır.
"""

from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

import pandas as pd
import requests

ROOT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT_DIR))

import ayarlar  # noqa: E402
from ews import olay  # noqa: E402
from ews.llm import Cache, LLMClient, resolve_ssl_verify  # noqa: E402

logger = logging.getLogger("ews_llm_hiz")

ORNEK = 20                 # eşleşme sayısı (yarısı olaylı haberlerden); 2 model x ~2 soru x ORNEK istek
CIKTI = ayarlar.DATA_DIR / "llm_hiz_testi.xlsx"
MINI_MODEL = "<MINI_MODEL>"   # mini sunucunun kabul ettiği model adı
# Denenecek başka modeller (kurumun model tablosundan doldurulur): (ad, sunucu adı, model adı). URL, ana URL'deki
# ANA_SUNUCU bu sunucu adıyla değiştirilerek kurulur. Model adı boşsa sunucunun /v1/models listesinden alınır.
ANA_SUNUCU = "<ANA_LLM_SUNUCU>"
EK_MODELLER = [
    # ("ad", "<LLM_SUNUCU>", "<MODEL>"),
]


class OlcenSession(requests.Session):
    """Her POST'un süresini ve usage bilgisini kaydeder."""

    def __init__(self):
        super().__init__()
        self.kayit = []

    def post(self, *args, **kwargs):
        t = time.perf_counter()
        r = super().post(*args, **kwargs)
        u = {}
        try:
            u = r.json().get("usage") or {}
        except ValueError:
            pass
        self.kayit.append({"sure": time.perf_counter() - t, "http": r.status_code,
                           "prompt_tok": u.get("prompt_tokens"), "cevap_tok": u.get("completion_tokens")})
        return r


def akis_olc(url, model, key, verify, system, user) -> dict:
    """Akışlı tek istek: ilk tokena kadar süre (TTFT) ve saf üretim hızı (token/sn)."""
    payload = {"model": model, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
               "temperature": 0.0, "max_tokens": ayarlar.LLM_MAX_TOKENS, "stream": True,
               "stream_options": {"include_usage": True}}
    headers = {"Authorization": f"Bearer {key}"}
    for _ in range(2):
        t0 = time.perf_counter()
        r = requests.post(url, json=payload, headers=headers, verify=verify, timeout=ayarlar.LLM_TIMEOUT, stream=True)
        if r.status_code == 400 and "stream_options" in payload:   # desteklemeyen sunucu
            payload.pop("stream_options")
            continue
        break
    if not r.ok:
        return {"ttft": None, "uretim_tok_s": None, "akis_not": f"HTTP {r.status_code}"}
    ilk = son = None
    parca, usage = 0, {}
    for satir in r.iter_lines():   # sunucu charset göndermiyor -> bayt gelir; elle çözülür
        satir = satir.decode("utf-8", "replace") if isinstance(satir, bytes) else satir
        if not satir or not satir.startswith("data:"):
            continue
        veri = satir[5:].strip()
        if veri == "[DONE]":
            break
        try:
            j = json.loads(veri)
        except ValueError:
            continue
        usage = j.get("usage") or usage
        delta = ((j.get("choices") or [{}])[0].get("delta") or {})
        if delta.get("content") or delta.get("reasoning_content"):
            son = time.perf_counter()
            ilk = ilk or son
            parca += 1
    if ilk is None:
        return {"ttft": None, "uretim_tok_s": None, "akis_not": "akışta token gelmedi"}
    n = usage.get("completion_tokens") or parca
    return {"ttft": round(ilk - t0, 2), "uretim_tok_s": round(n / max(son - ilk, 1e-6), 1),
            "akis_not": "" if usage.get("completion_tokens") else "token sayısı parça sayısından"}


def model_adi(url, key, verify) -> str:
    """Sunucunun sunduğu ilk model (OpenAI uyumlu GET /v1/models); bulunamazsa boş."""
    try:
        r = requests.get(url.replace("/chat/completions", "/models"), headers={"Authorization": f"Bearer {key}"},
                         verify=verify, timeout=30)
        return ((r.json().get("data") or [{}])[0].get("id") or "") if r.ok else ""
    except (requests.RequestException, ValueError):
        return ""


def ornekler(cache: Cache) -> list:
    """Önbellekte hatasız ana model cevabı olan eşleşmeler; yarısı olaylı (tipi hicbiri/rutin dışı) haberlerden."""
    df = olay.eslestirme.run_matching()
    if df.empty:
        raise SystemExit("Eşleşme yok; önce haber taraması ve 2 (LLM) çalışmış olmalı.")
    df = df.reset_index(drop=True)
    df["_Anahtar"] = olay.pair_keys(df)
    df["_ref"] = df["_Anahtar"].map(lambda k: cache.get(k))
    df = df[df["_ref"].map(lambda r: isinstance(r, dict) and "hata" not in r and "alaka" in r)]
    olayli = df[df["_ref"].map(lambda r: bool(olay.tip_seviyesi(r.get("olay_tipi"))))]
    kalan = df.drop(olayli.index)
    secim = pd.concat([olayli.sample(min(len(olayli), ORNEK // 2), random_state=1),
                       kalan.sample(min(len(kalan), ORNEK - min(len(olayli), ORNEK // 2)), random_state=1)])
    return secim.to_dict("records")


def run() -> Path:
    cache = Cache(ayarlar.CACHE_PATH)
    kayitlar = ornekler(cache)
    url = ayarlar.LLM_URL if "<SUNUCU>" not in ayarlar.LLM_URL else ayarlar.get_llm_url(interactive=True)
    key = ayarlar.LLM_API_KEY or ayarlar.get_llm_api_key(interactive=True)
    mini = getattr(ayarlar, "LLM_MINI_URL", "") or (url.replace("<ANA_LLM_ADI>", "<MINI_LLM_ADI>") if "<ANA_LLM_ADI>" in url else "")
    if not mini:
        mini = input("Mini modelin URL'si (.../v1/chat/completions): ").strip()
    verify = resolve_ssl_verify(ayarlar.LLM_VERIFY_SSL)
    konfig = [("ana", url, ayarlar.LLM_MODEL), ("mini", mini, getattr(ayarlar, "LLM_MINI_MODEL", "") or MINI_MODEL)]
    for ad, sunucu, m in EK_MODELLER:
        if ANA_SUNUCU not in url:
            logger.warning("%s atlandı: ana URL'de %s yok, URL kurulamadı.", ad, ANA_SUNUCU)
            continue
        u = url.replace(ANA_SUNUCU, sunucu)
        konfig.append((ad, u, m or model_adi(u, key, verify)))
    logger.info("%d eşleşme x %d model soruluyor: %s", len(kayitlar), len(konfig),
                " | ".join(f"{ad}: {m} @ {u}" for ad, u, m in konfig))

    ornek = kayitlar[0]
    ozet, detay = [], []
    for ad, u, model in konfig:
        llm = LLMClient(url=u, key=key, model=model, verify=verify, timeout=ayarlar.LLM_TIMEOUT,
                        retries=2, max_tokens=ayarlar.LLM_MAX_TOKENS)
        oturum = OlcenSession()
        llm._local.session = oturum
        a = t = s = hata = 0
        for rec in kayitlar:
            ref, sonuc = rec["_ref"], olay.ask_pair(llm, rec)
            satir = {"yapilandirma": ad, "sirket": rec["Şirket_Adi"], "baslik": str(rec.get("Başlık") or "")[:120],
                     "ref_alaka": ref.get("alaka"), "alaka": sonuc.get("alaka"),
                     "ref_tip": ref.get("olay_tipi"), "tip": sonuc.get("olay_tipi"), "hata": sonuc.get("hata", "")}
            detay.append(satir)
            if "hata" in sonuc:
                hata += 1
                continue
            a += sonuc["alaka"] == ref["alaka"]
            t += (sonuc.get("olay_tipi") or "") == (ref.get("olay_tipi") or "")
            s += olay.tip_seviyesi(sonuc.get("olay_tipi")) == olay.tip_seviyesi(ref.get("olay_tipi"))
        k = pd.DataFrame(oturum.kayit)
        ok = k[k["http"] == 200] if len(k) else k
        cevap_tok = pd.to_numeric(ok.get("cevap_tok"), errors="coerce") if len(ok) else pd.Series(dtype=float)
        n = len(kayitlar) - hata
        user = olay.ALAKA_PROMPT.format(unvan=ornek["Şirket_Adi"], alias=ornek["Eşleşen_Alias"],
                                        baslik=str(ornek.get("Başlık") or ""), snippet=ornek.get("Metin_Snippet") or "",
                                        bas=str(ornek.get("Metin") or "")[:1000])
        try:   # akış ölçümü yan bilgi; patlarsa 20 eşleşmenin sonucu kaybolmasın
            akis = akis_olc(u, model, key, verify, olay.SYSTEM_ALAKA, user)
        except Exception as e:  # noqa: BLE001
            akis = {"ttft": None, "uretim_tok_s": None, "akis_not": f"{type(e).__name__}: {e}"[:200]}
        ozet.append({"yapilandirma": ad, "model": model, "istek": len(k), "hata": hata,
                     "ort_sure_sn": round(ok["sure"].mean(), 2) if len(ok) else None,
                     "medyan_sure_sn": round(ok["sure"].median(), 2) if len(ok) else None,
                     "ort_prompt_tok": round(pd.to_numeric(ok.get("prompt_tok"), errors="coerce").mean(), 0) if len(ok) else None,
                     "ort_cevap_tok": round(cevap_tok.mean(), 0) if len(ok) else None,
                     "tok_s": round(cevap_tok.sum() / ok["sure"].sum(), 1) if len(ok) and cevap_tok.notna().any() else None,
                     **akis,
                     "alaka_uyumu": f"{a}/{n}", "tip_uyumu": f"{t}/{n}", "seviye_uyumu": f"{s}/{n}",
                     "eslesme_basi_sn": round(ok["sure"].sum() / max(len(kayitlar), 1), 1) if len(ok) else None})
        logger.info("  %s: %s", ad, ozet[-1])
        with pd.ExcelWriter(CIKTI) as w:   # her modelden sonra yazılır: sonraki model patlasa da bu sonuç kalır
            pd.DataFrame(ozet).to_excel(w, sheet_name="Ozet", index=False)
            pd.DataFrame(detay).to_excel(w, sheet_name="Detay", index=False)

    print("\n" + pd.DataFrame(ozet)[["yapilandirma", "model", "ort_sure_sn", "ort_cevap_tok", "tok_s", "ttft", "uretim_tok_s",
                                     "alaka_uyumu", "tip_uyumu", "seviye_uyumu", "eslesme_basi_sn", "hata"]].to_string(index=False))
    for ad in {d["yapilandirma"] for d in detay if d["hata"]}:   # hatalı modelde ilk hata metni (404 model adı, 401 anahtar...)
        print(f"{ad} hatası: " + next(d["hata"] for d in detay if d["yapilandirma"] == ad and d["hata"])[:300])
    print(f"\nRapor: {CIKTI}")
    return CIKTI


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    logging.getLogger("ews_eslestirme").setLevel(logging.WARNING)
    run()
