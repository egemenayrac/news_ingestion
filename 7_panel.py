# -*- coding: utf-8 -*-
"""7_panel.py - Dashboard'u yerel sunucudan açar; "Detaylı analiz" tıklaması o şirketin analizini başlatır.

Çalıştırma: baslat.py -> 7 (ya da Spyder'da F5). Tarayıcıda http://127.0.0.1:8765 açılır. Kapatmak için konsolda
Ctrl+C (Spyder'da konsolun kırmızı "durdur" düğmesi).

  /                  -> data/dashboard.html (3_llm_dogrulama.py'nin ürettiği panel)
  /?sirket=<no>      -> o şirketin incelemesi: yoksa başlatılır, sürerken ilerleme gösterilir, bitince not açılır
  /?sirket=<no>&yeni=1 -> incelemeyi baştan çalıştırır

Proxy kullanıcı/şifresi ve LLM anahtarı başlangıçta bir kez sorulur. Aynı anda tek inceleme çalışır (LLM paralel
limiti 1); diğerleri sıraya girer. Sunucu yalnızca bu bilgisayardan erişilir (127.0.0.1).
Önce 3_llm_dogrulama.py (baslat.py -> 1 ya da 2) en az bir kez çalışmış olmalı; dashboard'daki bağlantı o sırada
ayarlar.AJAN_URL'den yazılır.
"""
from __future__ import annotations

import html
import queue
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ayarlar  # noqa: E402
from ews import inceleme  # noqa: E402

HOST = "127.0.0.1"
PORT = getattr(ayarlar, "PANEL_PORT", 8765)

_ISLER: dict = {}            # sirket -> {"durum": sirada|calisiyor|bitti|hata, "adimlar": [...], "html": str, ...}
_KILIT = threading.Lock()
_KUYRUK: "queue.Queue[str]" = queue.Queue()
_HTTP = {"oturum": None}


def _calisan():
    """Kuyruktaki incelemeleri sırayla çalıştırır (LLM paralel limiti 1)."""
    while True:
        sirket = _KUYRUK.get()
        is_ = _ISLER[sirket]
        is_["durum"], is_["basla"] = "calisiyor", time.time()
        try:
            araclar = inceleme.Araclar(sirket, http=_HTTP["oturum"])
            oturum, araclar = inceleme.incele(sirket, araclar=araclar, on_step=lambda s: is_["adimlar"].append(s))
            if oturum.durum == "bitti":
                _, ht = inceleme.kaydet(oturum, araclar)
                is_["html"], is_["dosya"], is_["durum"] = ht.read_text(encoding="utf-8"), str(ht), "bitti"
            else:
                is_["hata"], is_["durum"] = oturum.hata or "bilinmeyen hata", "hata"
        except Exception as exc:
            is_["hata"], is_["durum"] = f"{type(exc).__name__}: {exc}", "hata"
        finally:
            _KUYRUK.task_done()


def _ilerleme_sayfasi(sirket, is_):
    adimlar = "".join(f"<li>{html.escape(a['arac'])} <span class='k'>{html.escape(a['girdi'] if a['girdi'] != '{}' else '')}</span></li>"
                      for a in is_["adimlar"])
    if is_["durum"] == "hata":
        govde = (f"<p class='h'>Hata: {html.escape(is_.get('hata', ''))}</p>"
                 f"<p><a href='/?sirket={html.escape(sirket)}&yeni=1'>Tekrar dene</a></p>")
        yenile = ""
    else:
        sure = int(time.time() - is_["basla"]) if is_.get("basla") else 0
        sira = "Sırada bekliyor (önce başka bir analiz bitecek)." if is_["durum"] == "sirada" else f"Analiz ediliyor… {sure} sn"
        govde, yenile = f"<p>{sira} Sayfa kendiliğinden yenilenir (1-4 dakika).</p>", "<meta http-equiv='refresh' content='4'>"
    return f"""<!doctype html><html lang="tr"><head><meta charset="utf-8">{yenile}<title>Detaylı analiz {html.escape(sirket)}</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;max-width:800px;margin:24px auto;padding:0 16px}}.k{{color:#777;font-size:12px}}
.h{{color:#b00}}</style></head><body><h2>Detaylı analiz: {html.escape(sirket)}</h2>{govde}<ol>{adimlar}</ol>
<p><a href="/">← Dashboard</a></p></body></html>"""


class Panel(BaseHTTPRequestHandler):
    def log_message(self, *args):   # konsolu istek satırlarıyla doldurma
        pass

    def _gonder(self, metin, kod=200):
        veri = metin.encode("utf-8")
        self.send_response(kod)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(veri)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(veri)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        sirket = (q.get("sirket") or [""])[0].strip()
        if u.path == "/ping":   # dashboard panelin açık olduğunu buradan anlar
            veri = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "2")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(veri)
            return
        if u.path not in ("/", "/index.html"):
            return self._gonder("<p>Bulunamadı. <a href='/'>Dashboard</a></p>", 404)
        if not sirket:
            yol = Path(ayarlar.DASHBOARD_OUTPUT_PATH)
            if not yol.exists():
                return self._gonder("<p>dashboard.html henüz yok: önce baslat.py -> 1 ya da 2 çalıştırın.</p>", 404)
            return self._gonder(yol.read_text(encoding="utf-8"))
        with _KILIT:
            is_ = _ISLER.get(sirket)
            if is_ is None or (q.get("yeni") and is_["durum"] in ("bitti", "hata")):
                is_ = _ISLER[sirket] = {"durum": "sirada", "adimlar": []}
                _KUYRUK.put(sirket)
                print(f"[PANEL] Detaylı analiz kuyruğa alındı: {sirket}")
        if is_["durum"] == "bitti":
            ust = (f"<div style='font-family:Segoe UI,Arial;margin:8px 16px'><a href='/'>← Dashboard</a> · "
                   f"<a href='/?sirket={html.escape(sirket)}&yeni=1'>Yeniden analiz et</a> · "
                   f"<span style='color:#777'>{html.escape(is_.get('dosya', ''))}</span></div>")
            return self._gonder(is_["html"].replace("<body>", "<body>" + ust, 1))
        return self._gonder(_ilerleme_sayfasi(sirket, is_))


def main() -> None:
    print("[PANEL] Dış kaynaklar (ilan.gov.tr, KAP, Google News) için proxy bilgisi:")
    _HTTP["oturum"] = inceleme.dis_oturum(interactive=True)
    inceleme.llm_hazirla()
    threading.Thread(target=_calisan, daemon=True).start()
    sunucu = ThreadingHTTPServer((HOST, PORT), Panel)
    adres = f"http://{HOST}:{PORT}/"
    print(f"[PANEL] Açık: {adres}  (kapatmak için Ctrl+C / Spyder'da durdur)")
    if getattr(ayarlar, "AJAN_URL", "").rstrip("/") != adres.rstrip("/"):
        print(f"[UYARI] ayarlar.AJAN_URL ({ayarlar.AJAN_URL}) panel adresinden farklı; dashboard'daki bağlantı çalışmayabilir.")
    try:
        webbrowser.open(adres)
    except Exception:
        pass
    try:
        sunucu.serve_forever()
    except KeyboardInterrupt:
        print("\n[PANEL] Kapatıldı.")
    finally:
        sunucu.server_close()


if __name__ == "__main__":
    main()
