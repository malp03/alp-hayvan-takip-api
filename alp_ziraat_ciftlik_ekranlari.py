import json
import os
import re
import threading
from decimal import Decimal
from uuid import uuid4
import tkinter as tk
from urllib.parse import urlencode
from datetime import date, datetime
from tkinter import filedialog, messagebox, simpledialog, ttk

from alp_ziraat_export import export_rows_to_excel, export_rows_to_pdf


class CiftlikEkEkranlari:
    _sut_dosya_kilidi = threading.RLock()
    _sut_gonderme_kilidi = threading.Lock()

    def sut_kuyruk_kapsami(self):
        hesap = (getattr(self, "api_kullanici", None) or {}).get("id")
        sunucu = (getattr(self, "api_url", None) or "").rstrip("/")
        return [sunucu, str(hesap)] if sunucu and hesap else None

    def _sut_kuyruk_dosyasi(self):
        return os.path.join(self.data_dir, "bekleyen_sut_kayitlari.json")

    def _sut_kuyrugu_oku(self):
        try:
            with open(self._sut_kuyruk_dosyasi(), encoding="utf-8") as dosya:
                kayitlar = json.load(dosya)
        except FileNotFoundError:
            return []
        if not isinstance(kayitlar, list) or not all(isinstance(k, dict) for k in kayitlar):
            raise ValueError("Süt kuyruğu okunamadı; mevcut dosya korunuyor.")
        return kayitlar

    def _sut_kuyrugu_yaz(self, kayitlar):
        return self.json_dosyasi_kaydet(self._sut_kuyruk_dosyasi(), kayitlar,
                                      "bekleyen_sut", "Süt Kuyruğu", yedekle=False)

    def sut_bekleyen_kayitlar(self, ciftlik):
        kapsam = self.sut_kuyruk_kapsami()
        if not kapsam or not ciftlik or str(ciftlik) != str(self.ek_kayit_ciftlik_id()):
            return []
        with self._sut_dosya_kilidi:
            return [k for k in self._sut_kuyrugu_oku()
                    if k.get("kapsam") == kapsam and k.get("ciftlik") == str(ciftlik)]

    def sut_kuyruguna_ekle(self, ciftlik, veri):
        kapsam = self.sut_kuyruk_kapsami()
        if not kapsam or not ciftlik or str(ciftlik) != str(self.ek_kayit_ciftlik_id()):
            raise ValueError("Süt kaydı için bir çiftlik seçin.")
        tarih = date.fromisoformat(veri["tarih"])
        litre = veri["litre"]
        sagmal = veri["sagmal_sayisi"]
        if tarih > date.today() or not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,3})?", litre):
            raise ValueError("Tarihi ve litreyi kontrol edin (en fazla üç ondalık basamak).")
        if type(sagmal) is not int or not 0 <= sagmal <= 1_000_000:
            raise ValueError("Bu gün için sağmal sayısını girin.")
        kayit = {**veri, "id": "sut-yerel-" + uuid4().hex, "kapsam": kapsam, "ciftlik": str(ciftlik)}
        with self._sut_dosya_kilidi:
            tumu = self._sut_kuyrugu_oku()
            if any(k["tarih"] == veri["tarih"] for k in self.sut_bekleyen_kayitlar(ciftlik)):
                raise ValueError("Bu tarih için cihazda zaten bekleyen bir süt kaydı var.")
            if not self._sut_kuyrugu_yaz([*tumu, kayit]):
                raise OSError("Süt kaydı cihaza yazılamadı.")
        return kayit

    def sut_bekleyen_kaydi_sil(self, ciftlik, kimlik):
        if not self._sut_gonderme_kilidi.acquire(blocking=False):
            return False
        try:
            with self._sut_dosya_kilidi:
                if not any(k["id"] == kimlik for k in self.sut_bekleyen_kayitlar(ciftlik)):
                    return False
                return self._sut_kuyrugu_yaz([k for k in self._sut_kuyrugu_oku() if k["id"] != kimlik])
        finally:
            self._sut_gonderme_kilidi.release()

    def sut_kuyrugunu_gonder(self):
        kapsam = self.sut_kuyruk_kapsami()
        if not kapsam or not getattr(self, "api_token", None) or not self._sut_gonderme_kilidi.acquire(blocking=False):
            return False
        degisti = False
        try:
            with self._sut_dosya_kilidi:
                bekleyen = [k for k in self._sut_kuyrugu_oku()
                            if k.get("kapsam") == kapsam and not k.get("hata")]
            for kayit in bekleyen:
                if self.sut_kuyruk_kapsami() != kapsam or not getattr(self, "api_token", None):
                    break
                ciftlik = kayit["ciftlik"]
                kullanici = self.api_kullanici
                if not self.admin_mi() and str(kullanici.get("ciftlik_id")) != ciftlik:
                    continue
                sorun = None
                yol = f"/api/ciftlikler/{self.api_ref(ciftlik)}/sut-kayitlari"
                try:
                    self.api_istek("POST", yol,
                                   payload={a: kayit[a] for a in ("tarih", "litre", "sagmal_sayisi")},
                                   timeout=8, oturum_yenile=False)
                except Exception as hata:
                    kod = getattr(hata, "status", None)
                    if kod not in {400, 403, 404, 409, 422}:
                        break
                    sorun = ("Merkezde bu güne ait kayıt var; yerel kayıt gönderilmedi."
                             if kod == 409 else f"Merkez kaydı kabul etmedi (API {kod}).")
                    if kod == 409:
                        try:
                            if self.sut_kuyruk_kapsami() != kapsam:
                                break
                            merkez = self.api_istek("GET", f"{yol}?ay={kayit['tarih'][:7]}",
                                                   timeout=8, oturum_yenile=False)
                        except Exception:
                            break
                        if any(k["tarih"] == kayit["tarih"] and
                               k["sagmal_sayisi"] == kayit["sagmal_sayisi"] and
                               Decimal(str(k["litre"])) == Decimal(kayit["litre"])
                               for k in merkez["kayitlar"]):
                            sorun = None
                with self._sut_dosya_kilidi:
                    tumu = [k if k["id"] != kayit["id"] else {**k, "hata": sorun}
                            for k in self._sut_kuyrugu_oku() if sorun or k["id"] != kayit["id"]]
                    if not self._sut_kuyrugu_yaz(tumu):
                        break
                    degisti = True
        finally:
            self._sut_gonderme_kilidi.release()
        return degisti

    def ek_kayit_ciftlik_id(self):
        kullanici = getattr(self, "api_kullanici", None) or {}
        return self.admin_aktif_ciftlik_id if self.admin_mi() else kullanici.get("ciftlik_id")

    def ek_kayit_istegi(self, parent, method, path, tamamla, *, veri=None, hata=None):
        kapsam = (getattr(self, "api_url", None), self.api_son_islemler_kapsami())

        def worker():
            sonuc = None
            sorun = None
            try:
                sonuc = self.api_istek(method, path, payload=veri, timeout=12)
            except Exception as exc:
                sorun = str(exc)

            def goster():
                if not parent.winfo_exists() or kapsam != (getattr(self, "api_url", None), self.api_son_islemler_kapsami()):
                    return
                if sorun is None:
                    tamamla(sonuc)
                elif hata:
                    hata(sorun)
                else:
                    messagebox.showerror("İşlem tamamlanamadı", sorun, parent=parent)

            self.ui_threadinde_calistir(goster)

        threading.Thread(target=worker, daemon=True, name="alp-ek-kayit").start()

    def tohumlama_secenek_yolu(self, ciftlik_id=None):
        kimlik = ciftlik_id or self.ek_kayit_ciftlik_id()
        return f"/api/ciftlikler/{self.api_ref(kimlik)}/tohumlama-secenekleri" if kimlik else None

    def tohumlama_secenekleri_yukle(self, suni, veteriner, *, ciftlik_id=None):
        yol = self.tohumlama_secenek_yolu(ciftlik_id)
        if not yol or not getattr(self, "api_token", None) or self.offline_modda_mi():
            return
        if getattr(suni, "_secenek_yukleniyor", False):
            return
        suni._secenek_yukleniyor = True

        def tamamla(veri):
            suni._secenek_yukleniyor = False
            suni.configure(values=veri.get("suni") or ())
            veteriner.configure(values=veri.get("veteriner") or ())

        def hata(_):
            suni._secenek_yukleniyor = False

        self.ek_kayit_istegi(suni, "GET", yol, tamamla, hata=hata)

    def tohumlama_secenegi_ekle(self, tur):
        yol = self.tohumlama_secenek_yolu()
        if not yol:
            return messagebox.showwarning("Tohumlama", "Önce bir çiftlik seçin.", parent=self.root)
        if not getattr(self, "api_token", None):
            return messagebox.showwarning("Tohumlama", "Kayıtlı seçenekleri yönetmek için çevrimiçi giriş yapın.", parent=self.root)
        if not self.online_islem_gerekli("Tohumlama seçeneklerini yönetme", self.root):
            return
        baslik = "Suni Tohumlama Çeşitleri" if tur == "suni" else "Veterinerler"
        combo = self.suni_entry if tur == "suni" else self.tohumlama_veteriner_combo
        pencere, kart = self.modern_popup(baslik, 500, 380)
        # Reserve the footer before the expandable table requests space.
        bar = self.popup_buton_bar(kart)
        bilgi = ttk.Label(kart)
        bilgi.pack(anchor="w", padx=12, pady=(10, 0))
        tablo = self.profil_tablo_olustur(kart, ("Ad",), {"Ad": 405}, height=6)
        bekliyor = False

        def hata(mesaj):
            nonlocal bekliyor
            bekliyor = False
            bilgi.configure(text="Liste yenilenemedi." if not tablo.get_children() else "")
            messagebox.showerror("Tohumlama Seçenekleri", mesaj, parent=pencere)

        def yenile():
            nonlocal bekliyor
            bekliyor = True
            bilgi.configure(text="Yükleniyor…")

            def goster(veri):
                nonlocal bekliyor
                adlar = veri.get(tur) or ()
                tablo.delete(*tablo.get_children())
                for ad in adlar:
                    tablo.insert("", "end", values=(ad,))
                combo.configure(values=adlar)
                bilgi.configure(text="" if adlar else "Henüz kayıtlı seçenek yok.")
                bekliyor = False

            self.ek_kayit_istegi(pencere, "GET", yol, goster, hata=hata)

        def secili():
            secim = tablo.selection()
            if secim:
                return str(tablo.item(secim[0], "values")[0])
            messagebox.showwarning(baslik, "Önce listeden bir kayıt seçin.", parent=pencere)

        def kaydet(duzenle=False):
            nonlocal bekliyor
            if bekliyor:
                return
            eski = secili() if duzenle else None
            if duzenle and not eski:
                return
            ad = simpledialog.askstring("Düzenle" if duzenle else "Ekle", "Ad:",
                                        initialvalue=eski or "", parent=pencere)
            if not ad or not ad.strip():
                return
            bekliyor = True

            def tamamla(veri):
                if eski is None or combo.get() == eski:
                    combo.set(veri["ad"])
                yenile()

            hedef = f"{yol}?{urlencode({'eski_ad': eski})}" if duzenle else yol
            self.ek_kayit_istegi(pencere, "PATCH" if duzenle else "POST", hedef, tamamla,
                                 veri={"tur": tur, "ad": ad.strip()}, hata=hata)

        def sil():
            nonlocal bekliyor
            if bekliyor:
                return
            ad = secili()
            if not ad or not messagebox.askyesno("Seçeneği Sil", f"{ad} seçim listesinden silinsin mi?", parent=pencere):
                return
            bekliyor = True

            def tamamla(_):
                if combo.get() == ad:
                    combo.set("")
                yenile()

            self.ek_kayit_istegi(pencere, "DELETE", f"{yol}?{urlencode({'tur': tur, 'ad': ad})}", tamamla, hata=hata)

        for ad, komut, stil in [("Ekle", kaydet, "primary"), ("Düzenle", lambda: kaydet(True), "default"),
                               ("Sil", sil, "danger"), ("Kapat", pencere.destroy, "default")]:
            self.modern_buton(bar, ad, komut, purpose=stil, small=True).pack(side="left", padx=(0, 8))
        self.pencere_ortala(pencere, self.root)
        pencere.grab_set()
        yenile()

    def tohumlama_kayit_seceneklerini_duzenle(self, h_id, hayvan, kayit, parent, yenile):
        yol = self.tohumlama_secenek_yolu(hayvan.get("ciftlik_id"))
        if not yol or not getattr(self, "api_token", None):
            return messagebox.showwarning("Tohumlama", "Kayıtlı seçeneklere erişmek için çevrimiçi giriş yapın.", parent=parent)
        if not self.online_islem_gerekli("Tohumlama bilgisi düzenleme", parent):
            return
        if not kayit.get("id") or self.api_yazma_kuyruga_alinmali_mi(h_id):
            return messagebox.showwarning("Tohumlama", "Önce bekleyen hayvan kayıtlarını senkronize edin.", parent=parent)
        pencere, kart = self.modern_popup("Tohumlama Bilgilerini Düzenle", 480, 340, parent)
        bilgi = ttk.Label(kart, text="Seçenekler yükleniyor…")
        bilgi.pack(anchor="w", padx=14, pady=(12, 0))
        alanlar = {}
        for alan, tur, baslik in [("suni_isim", "suni", "Suni Tohumlama Çeşidi"),
                                  ("veteriner", "veteriner", "Uygulayan Veteriner")]:
            if tur == "suni" and kayit.get("sekil") != "Suni":
                continue
            ttk.Label(kart, text=baslik).pack(anchor="w", padx=14, pady=(12, 4))
            girdi = ttk.Combobox(kart, state="disabled")
            girdi.set(kayit.get(alan) or "")
            girdi.pack(fill="x", padx=14)
            alanlar[alan] = (tur, girdi)
        hazir = False
        kaydediliyor = False

        def kapat():
            if kaydediliyor:
                return
            pencere.destroy()
            if parent.winfo_exists():
                parent.grab_set()

        def secenekleri_goster(veri):
            nonlocal hazir
            var = False
            for tur, girdi in alanlar.values():
                adlar = veri.get(tur) or ()
                girdi.configure(values=adlar, state="readonly" if adlar else "disabled")
                var = var or bool(adlar)
            bilgi.configure(text="" if var else "Bu çiftlikte kayıtlı seçenek yok.")
            hazir = var

        def kaydet():
            nonlocal kaydediliyor
            if not hazir or kaydediliyor:
                return
            veri = {alan: girdi.get() for alan, (_, girdi) in alanlar.items()
                    if girdi.get() != (kayit.get(alan) or "")}
            if not veri:
                kapat()
                return
            if self.api_yazma_kuyruga_alinmali_mi(h_id):
                return messagebox.showwarning("Tohumlama", "Önce bekleyen hayvan kayıtlarını senkronize edin.", parent=pencere)
            sorgu = {"kayitli_secenekler": "true"}
            surum = hayvan.get("son_guncelleme")
            if surum:
                sorgu["beklenen_son_guncelleme"] = surum
            hedef = f"/api/hayvanlar/{self.api_ref(h_id)}/tohumlamalar/{self.api_ref(kayit['id'])}?{urlencode(sorgu)}"
            kaydediliyor = True

            def hata(mesaj):
                nonlocal kaydediliyor
                kaydediliyor = False
                messagebox.showerror("Tohumlama Kaydedilemedi", mesaj, parent=pencere)

            def tamamla(sonuc):
                nonlocal kaydediliyor
                kaydediliyor = False
                degisen = {alan: sonuc.get(alan) for alan in veri}
                kayit.update(degisen)
                yeni_surum = sonuc.get("hayvan_son_guncelleme")
                guncel = self.hayvanlar.get(h_id)
                if guncel is not None and guncel.get("son_guncelleme") == surum:
                    for tohumlama in guncel.get("tohumlamalar") or []:
                        if tohumlama.get("id") == kayit["id"]:
                            tohumlama.update(degisen)
                    if yeni_surum:
                        guncel["son_guncelleme"] = yeni_surum
                        self._api_base_versions[str(h_id)] = yeni_surum
                    self.json_dosyasi_kaydet(self.data_file, self.hayvanlar, "hayvan_verileri", "API Önbellek Kayıt Hatası")
                kapat()
                yenile()

            self.ek_kayit_istegi(pencere, "PATCH", hedef, tamamla, veri=veri, hata=hata)

        bar = self.popup_buton_bar(kart)
        self.modern_buton(bar, "Kaydet", kaydet, purpose="primary", small=True).pack(side="left", padx=(0, 8))
        self.modern_buton(bar, "Vazgeç", kapat, small=True).pack(side="left")
        pencere.protocol("WM_DELETE_WINDOW", kapat)
        self.pencere_ortala(pencere, parent)
        pencere.grab_set()
        self.ek_kayit_istegi(pencere, "GET", yol, secenekleri_goster,
                             hata=lambda mesaj: bilgi.configure(text="Seçenekler yüklenemedi."))

    def hayvan_kolonlarini_uygula(self):
        kullanici = (getattr(self, "api_kullanici", None) or {}).get("id") or "yerel"
        self._hayvan_kolon_dosyasi = self.data_dir + "/hayvan_kolonlari.json"
        tercihler = self.json_dosyasi_yukle(self._hayvan_kolon_dosyasi, {}, "hayvan_kolonlari")
        kayit = tercihler.get(kullanici) if isinstance(tercihler, dict) else None
        kolonlar = self.hayvan_tree["columns"][2:]
        varsayilan = kolonlar[:kolonlar.index("Gebelik Günü")]
        secili = [kolon for kolon in kolonlar if kolon in kayit] if isinstance(kayit, list) else varsayilan
        self.hayvan_tree.configure(displaycolumns=("Seç", *(secili or kolonlar)))

    def hayvan_kolonlarini_duzenle(self):
        pencere, kart = self.modern_popup("Liste Görünümü", 450, 350)
        secenekler = ttk.Frame(kart)
        secenekler.pack(fill="both", expand=True, padx=8, pady=8)
        mevcut = set(self.hayvan_tree["displaycolumns"])
        alanlar = {}
        for index, kolon in enumerate(self.hayvan_tree["columns"][2:]):
            var = tk.BooleanVar(pencere, kolon in mevcut)
            alanlar[kolon] = var
            ttk.Checkbutton(secenekler, text=kolon, variable=var).grid(
                row=index // 2, column=index % 2, sticky="w", padx=14, pady=6,
            )

        def uygula():
            secili = [kolon for kolon, var in alanlar.items() if var.get()]
            if not secili:
                messagebox.showwarning("Liste Görünümü", "En az bir bilgi seçin.", parent=pencere)
                return
            kullanici = (getattr(self, "api_kullanici", None) or {}).get("id") or "yerel"
            tercihler = self.json_dosyasi_yukle(self._hayvan_kolon_dosyasi, {}, "hayvan_kolonlari")
            tercihler = tercihler if isinstance(tercihler, dict) else {}
            tercihler[kullanici] = secili
            if self.json_dosyasi_kaydet(self._hayvan_kolon_dosyasi, tercihler, "hayvan_kolonlari", "Görünüm Kaydedilemedi"):
                self.hayvan_tree.configure(displaycolumns=("Seç", *secili))
                pencere.destroy()

        self.modern_buton(secenekler, "Kaydet", uygula, purpose="primary", small=True).grid(
            row=(len(alanlar) + 1) // 2, columnspan=2, pady=10,
        )
        self.pencere_ortala(pencere, self.root)
        pencere.grab_set()

    @staticmethod
    def _ek_tarih(deger):
        try:
            return date.fromisoformat(deger).strftime("%d/%m/%Y")
        except (ValueError, TypeError):
            return "-"

    @staticmethod
    def gebelik_gunu(hayvan):
        if not hayvan.get("gebe_mi") or any(hayvan.get(k) for k in ("arsivli", "olu", "kesildi", "satildi")):
            return None
        try:
            baslangic = datetime.strptime(hayvan.get("gebelik_tarihi") or "", "%d/%m/%Y").date()
        except ValueError:
            return None
        gun = (date.today() - baslangic).days
        return gun if gun >= 0 else None

    @staticmethod
    def _ek_sayi(deger):
        return "-" if deger is None else f"{deger:.2f}".replace(".", ",")

    def _ek_kayit_formu(self, parent, baslik, alanlar, gonder):
        pencere, kart = self.modern_popup(baslik, 520, 380, parent)
        girisler = {}
        for key, etiket, deger in alanlar:
            if key == "aciklama":
                ttk.Label(kart, text=etiket).pack(anchor="w", padx=12, pady=(8, 0))
                widget = tk.Text(kart, height=4, wrap="word", bg=self.renkler["input_bg"], fg=self.renkler["yazi_rengi"])
                widget.pack(fill="x", padx=12, pady=4)
                widget.insert("1.0", deger)
                girisler[key] = lambda w=widget: w.get("1.0", "end-1c")
            else:
                ttk.Label(kart, text=etiket).pack(anchor="w", padx=12, pady=(8, 0))
                widget = ttk.Entry(kart)
                widget.pack(fill="x", padx=12, pady=4)
                widget.insert(0, deger)
                girisler[key] = widget.get
        bar = self.popup_buton_bar(kart)
        busy = False

        def hata(mesaj):
            nonlocal busy
            busy = False
            messagebox.showerror("Kayıt tamamlanamadı", mesaj, parent=pencere)

        def kaydet():
            nonlocal busy
            if busy:
                return
            busy = True
            gonder(pencere, {k: f().strip() for k, f in girisler.items()}, hata)

        self.modern_buton(bar, "Kaydet", kaydet, purpose="primary", small=True).pack(side="right")
        self.modern_buton(bar, "Vazgeç", pencere.destroy, small=True).pack(side="right", padx=8)
        self.pencere_ortala(pencere, parent)
        pencere.grab_set()
        pencere.wait_window()
        if parent is not self.root and parent.winfo_exists():
            parent.grab_set()

    def _ek_kayit_sil(self, pencere, yol, kayit, yenile):
        if messagebox.askyesno("Kaydı Sil", "Seçili kayıt silinsin mi?", parent=pencere):
            hedef = f"{yol}/{self.api_ref(kayit['id'])}?surum={self.api_ref(kayit['surum'])}"
            self.ek_kayit_istegi(pencere, "DELETE", hedef, lambda _: yenile())

    def _ek_kayit_kaydet(self, pencere, yol, kayit, veri, hata, yenile):
        hedef = f"{yol}/{self.api_ref(kayit['id'])}?surum={self.api_ref(kayit['surum'])}" if kayit else yol

        def tamamla(sonuc):
            pencere.destroy()
            yenile(sonuc)

        self.ek_kayit_istegi(pencere, "PATCH" if kayit else "POST", hedef, tamamla, veri=veri, hata=hata)

    def hayvan_olaylari_penceresi(self, h_id, parent):
        if not self.online_islem_gerekli("Hayvan olayları", parent):
            return
        yol = f"/api/hayvanlar/{self.api_ref(h_id)}/olaylar"
        pencere, kart = self.modern_popup("Hayvan Olayları", 750, 500, parent)
        tablo = self.profil_tablo_olustur(kart, ("Tarih", "Olay"), {"Tarih": 115, "Olay": 560})
        detay = ttk.Label(kart, text="", wraplength=630, justify="left")
        detay.pack(fill="x", padx=12, pady=8)
        kayitlar = {}

        def secili():
            secim = tablo.selection()
            return kayitlar.get(secim[0]) if secim else None

        def doldur(veri):
            tablo.delete(*tablo.get_children())
            kayitlar.clear()
            detay.configure(text="" if veri else "Henüz olay kaydı yok.")
            for k in veri:
                kayitlar[k["id"]] = k
                tablo.insert("", "end", iid=k["id"], values=(self._ek_tarih(k["tarih"]), k["baslik"]))

        def yenile():
            self.ek_kayit_istegi(pencere, "GET", yol, doldur)

        def form(kayit=None):
            k = kayit or {}

            def gonder(dialog, veri, hata):
                try:
                    veri["tarih"] = datetime.strptime(veri["tarih"], "%d/%m/%Y").date().isoformat()
                except ValueError:
                    return hata("Tarih GG/AA/YYYY biçiminde olmalı.")
                self._ek_kayit_kaydet(dialog, yol, kayit, veri, hata, lambda _: yenile())

            self._ek_kayit_formu(pencere, "Hayvan Olayı", [
                ("tarih", "Tarih (GG/AA/YYYY)", self._ek_tarih(k.get("tarih") or date.today().isoformat())),
                ("baslik", "Olay başlığı", k.get("baslik", "")),
                ("aciklama", "Açıklama", k.get("aciklama", "")),
            ], gonder)

        tablo.bind("<<TreeviewSelect>>", lambda _: detay.configure(text=(secili() or {}).get("aciklama", "")))
        tablo.bind("<Double-Button-1>", lambda _: secili() and form(secili()))
        bar = self.popup_buton_bar(kart)
        for ad, komut, stil in [
            ("Olay Ekle", form, "primary"), ("Düzenle", lambda: secili() and form(secili()), "default"),
            ("Sil", lambda: secili() and self._ek_kayit_sil(pencere, yol, secili(), yenile), "danger"),
            ("Yenile", yenile, "default"),
        ]:
            self.modern_buton(bar, ad, komut, purpose=stil, small=True).pack(side="left", padx=4)
        self.pencere_ortala(pencere, parent)
        pencere.grab_set()
        yenile()
        pencere.wait_window()
        if parent.winfo_exists():
            parent.grab_set()

    def sut_kaydi_sekmesi(self):
        sayfa = ttk.Frame(self.notebook)
        self.notebook.add(sayfa, text="Süt Kayıtları")
        kart = self.modern_kart(sayfa)
        kart.pack(fill="both", expand=True, padx=18, pady=16)
        bar = ttk.Frame(kart)
        bar.pack(fill="x", padx=12, pady=10)
        ozet = ttk.Label(kart, text="")
        ozet.pack(anchor="w", padx=14, pady=6)
        tablo = self.profil_tablo_olustur(kart, ("Tarih", "Toplam (L)", "Sağmal", "L/inek", "Sapma", "Uyarı"),
                                        {"Uyarı": 330}, height=11)
        tablo.tag_configure("sapma", foreground=self.renkler["uyari"])
        ay = date.today().replace(day=1)
        kayitlar = {}
        durum = {}
        istek_no = 0
        ay_secici = ttk.Combobox(bar, state="readonly", width=12)
        yuklenen_ciftlik = None
        yol = None

        def litre_metni(litre):
            metin = f"{litre:.3f}"
            return (metin[:-1] if metin.endswith("0") else metin).replace(".", ",")

        def doldur(veri, ciftlik, secilecek):
            nonlocal ay, yuklenen_ciftlik
            if veri.get("ay"):
                ay = date.fromisoformat(f"{veri['ay']}-01")
            yuklenen_ciftlik = ciftlik
            try:
                bekleyen = self.sut_bekleyen_kayitlar(ciftlik)
            except (ValueError, OSError) as hata:
                bekleyen = []
                veri = {**veri, "yerel_hata": str(hata)}
            aylar = {ay.strftime("%Y-%m"), date.today().strftime("%Y-%m"), *veri.get("kayitli_aylar", []),
                     *(k["tarih"][:7] for k in bekleyen)}
            ay_secici.configure(values=[
                date.fromisoformat(f"{kayitli_ay}-01").strftime("%m/%Y")
                for kayitli_ay in sorted(aylar, reverse=True)
            ])
            ay_secici.set(ay.strftime("%m/%Y"))
            durum.clear()
            durum.update(veri)
            tablo.delete(*tablo.get_children())
            kayitlar.clear()
            ozet.configure(text=veri.get("yerel_hata") or
                            ("Merkez kayıtları yüklenemedi. Cihazdaki bekleyen kayıtlar gösteriliyor."
                             if veri.get("yerel") else
                             f"{len(veri['kayitlar'])} günlük kayıt   |   Bugünkü sağmal: {veri['guncel_sagmal_sayisi']}   |   "
                             f"Aylık toplam: {self._ek_sayi(veri['toplam_litre'])} L   |   "
                             f"Aylık verim: {self._ek_sayi(veri['ortalama_verim'])} L/inek"))
            for k in veri["kayitlar"]:
                kayitlar[k["id"]] = k
                tablo.insert("", "end", iid=k["id"], tags=("sapma",) if k["uyari"] else (), values=(
                    self._ek_tarih(k["tarih"]), litre_metni(k["litre"]), k["sagmal_sayisi"],
                    self._ek_sayi(k["verim"]), self._ek_sayi(k["sapma_yuzde"]) + "%" if k["sapma_yuzde"] is not None else "-",
                    "Sürü sağlık ve sağım kontrollerini yapın" if k["uyari"] else "-",
                ))
            for k in bekleyen:
                if not k["tarih"].startswith(ay.strftime("%Y-%m")):
                    continue
                kayitlar[k["id"]] = {**k, "yerel": True}
                tablo.insert("", "end", iid=k["id"], tags=("sapma",) if k.get("hata") else (), values=(
                    self._ek_tarih(k["tarih"]), k["litre"], k["sagmal_sayisi"], "-", "-",
                    k.get("hata") or "Cihazda kayıtlı · Senkron bekliyor",
                ))
            if secilecek in kayitlar:
                tablo.selection_set(secilecek)
                tablo.see(secilecek)

        def yenile(*, ilk_acilis=False, yeni_kayit=None):
            nonlocal istek_no, yol
            istek_no += 1
            no = istek_no
            ay_secici.set(ay.strftime("%m/%Y"))
            ciftlik = self.ek_kayit_ciftlik_id()
            yol = None
            kayitlar.clear()
            tablo.delete(*tablo.get_children())
            durum.clear()
            if not ciftlik or not self.sut_kuyruk_kapsami():
                ozet.configure(text="Süt kayıtları için bir çiftlik seçin.")
                return
            yol = f"/api/ciftlikler/{self.api_ref(ciftlik)}/sut-kayitlari"
            sorgu = {"ay": f"{ay:%Y-%m}"}
            secilecek = (yeni_kayit or {}).get("id")
            if ilk_acilis and yuklenen_ciftlik != ciftlik and not secilecek:
                sorgu["son_kayit_ayina_gec"] = "true"
            doldur({"bugun": date.today().isoformat(), "kayitlar": [], "yerel": True}, ciftlik, secilecek)
            if not getattr(self, "api_token", None):
                return
            self.ek_kayit_istegi(kart, "GET", f"{yol}?{urlencode(sorgu)}",
                                 lambda veri: no == istek_no and doldur(veri, ciftlik, secilecek),
                                 hata=lambda _: None)

        def ay_secildi(_event):
            nonlocal ay
            ay = datetime.strptime(ay_secici.get(), "%m/%Y").date()
            yenile()

        def ay_degistir(adim):
            nonlocal ay
            yil, ay_no = divmod(ay.year * 12 + ay.month - 1 + adim, 12)
            if 1 <= yil <= 9998:
                ay = date(yil, ay_no + 1, 1)
                yenile()

        def secili():
            secim = tablo.selection()
            return kayitlar.get(secim[0]) if secim else None

        def sut_raporu_al(format_adi):
            merkez_kayitlari = durum.get("kayitlar", [])
            if yuklenen_ciftlik != self.ek_kayit_ciftlik_id() or not merkez_kayitlari:
                return messagebox.showinfo("Süt Raporu", "Bu ay için raporlanacak süt kaydı yok.", parent=self.root)
            donem = ay.strftime("%m/%Y")
            metadata = self.export_metadata_olustur("Aylık süt üretimi") + [
                ("Dönem", donem),
                ("Toplam süt (L)", litre_metni(durum["toplam_litre"])),
                ("Ortalama verim (L/inek)", self._ek_sayi(durum["ortalama_verim"])),
            ]
            excel = format_adi == "xlsx"
            satirlar = []
            for kayit in sorted(merkez_kayitlari, key=lambda k: k["tarih"]):
                gun = date.fromisoformat(kayit["tarih"])
                satirlar.append([
                    gun if excel else gun.strftime("%d/%m/%Y"),
                    kayit["litre"] if excel else litre_metni(kayit["litre"]),
                    kayit["sagmal_sayisi"],
                    kayit["verim"] if excel else self._ek_sayi(kayit["verim"]),
                    kayit["sapma_yuzde"] if excel else self._ek_sayi(kayit["sapma_yuzde"]),
                    "Verim sapması" if kayit["uyari"] else "-",
                ])
            rapor_dosyasi_kaydet("Aylık Süt Raporu", "Sut_Raporu", format_adi, donem,
                                ("Tarih", "Toplam süt (L)", "Sağmal", "L/inek", "Sapma (%)", "Uyarı"),
                                satirlar, metadata)

        def isletme_raporu_al(format_adi):
            ciftlik = self.ek_kayit_ciftlik_id()
            if not ciftlik or not getattr(self, "api_token", None):
                return messagebox.showinfo("İşletme Raporu", "Çevrimiçi giriş yapın ve bir çiftlik seçin.", parent=self.root)
            donem = ay.strftime("%m/%Y")

            def disa_aktar(veri):
                if not veri["hayvanlar"]:
                    return messagebox.showinfo("İşletme Raporu", "Raporlanacak hayvan kaydı yok.", parent=self.root)
                metadata = [
                    ("Çiftlik", veri["ciftlik_ad"]),
                    ("Tohumlama dönemi", donem),
                    ("Sürü durumu tarihi", self._ek_tarih(veri["bugun"])),
                    ("Tohumlama sonucu",
                     f"{veri['tohumlama']} toplam / {veri['pozitif']} pozitif / {veri['negatif']} negatif / "
                     f"{veri['bekleyen']} bekleyen"),
                    ("Başarı oranı", f"{self._ek_sayi(veri['basari_yuzde'])} % (pozitif / sonuçlanan)"
                     if veri["basari_yuzde"] is not None else "Sonuçlanmış kayıt yok"),
                ]
                for alan, ad in (("sgs", "Ortalama SGS"), ("bos_gun", "Ortalama boş gün"),
                                 ("servis_gunu", "Ortalama servis süresi")):
                    ozet_sure = veri["sureler"][alan]
                    deger = self._ek_sayi(ozet_sure["ortalama"])
                    metadata.append((ad, f"{deger} gün / {ozet_sure['hayvan_sayisi']} hayvan" if deger != "-" else "-"))
                satirlar = []
                for h in veri["hayvanlar"]:
                    dogum = date.fromisoformat(h["son_dogum"]) if h["son_dogum"] else None
                    satirlar.append([
                        h["kupe"], h["durum"],
                        dogum if format_adi == "xlsx" else self._ek_tarih(h["son_dogum"]),
                        h["sgs"], h["bos_gun"], h["servis_gunu"], h["tohumlama"],
                        h["pozitif"], h["negatif"], h["bekleyen"],
                    ])
                rapor_dosyasi_kaydet("Süt İşletmesi Raporu", "Sut_Isletmesi_Raporu", format_adi, donem,
                                    ("Küpe", "Durum", "Son doğum", "SGS", "Boş gün", "Servis günü",
                                     "Tohumlama", "Pozitif", "Negatif", "Bekleyen"), satirlar, metadata)

            self.ek_kayit_istegi(kart, "GET",
                                 f"/api/ciftlikler/{self.api_ref(ciftlik)}/sut-kayitlari/isletme-raporu?ay={ay:%Y-%m}",
                                 disa_aktar)

        def rapor_dosyasi_kaydet(baslik, dosya_adi, format_adi, donem, kolonlar, satirlar, metadata):
            excel = format_adi == "xlsx"
            hedef = filedialog.asksaveasfilename(
                parent=self.root, title=f"{baslik} Kaydet",
                initialfile=f"ALP_Ziraat_{dosya_adi}_{donem[3:]}-{donem[:2]}.{format_adi}",
                defaultextension=f".{format_adi}",
                filetypes=[("Excel" if excel else "PDF", f"*.{format_adi}")],
            )
            if not hedef:
                return
            try:
                aktar = export_rows_to_excel if excel else export_rows_to_pdf
                aktar(hedef, f"ALP Ziraat {baslik}" if excel else baslik, kolonlar, satirlar,
                      subtitle=donem, metadata=metadata, sheet_name=baslik)
                messagebox.showinfo("Rapor Kaydedildi", hedef, parent=self.root)
            except Exception as hata:
                messagebox.showerror("Rapor Kaydedilemedi", str(hata), parent=self.root)

        def form(kayit=None):
            if not yol or not durum:
                return
            if kayit and (kayit.get("yerel") or not getattr(self, "api_token", None)):
                return messagebox.showinfo("Süt Kaydı", "Bekleyen kayıt düzenlenemez. Gerekirse yerel kaydı silip yeniden ekleyin.", parent=self.root)
            ciftlik = self.ek_kayit_ciftlik_id()
            kapsam = self.sut_kuyruk_kapsami()
            k = kayit or {}
            bugun = date.fromisoformat(durum["bugun"])
            guncel_sagmal = durum.get("guncel_sagmal_sayisi")
            tarih = k.get("tarih") or bugun.isoformat()
            alanlar = [
                ("litre", "Günlük toplam süt (litre)", str(k.get("litre", ""))),
                ("sagmal_sayisi", f"Sağmal sayısı (bugün boşsa: {guncel_sagmal})" if guncel_sagmal is not None else "Sağmal sayısı",
                 str(k.get("sagmal_sayisi", ""))),
            ]
            if not kayit:
                alanlar.insert(0, ("tarih", "Tarih (GG/AA/YYYY)", self._ek_tarih(tarih)))

            def gonder(dialog, veri, hata):
                nonlocal ay
                if ciftlik != self.ek_kayit_ciftlik_id() or kapsam != self.sut_kuyruk_kapsami():
                    return hata("Oturum veya seçili çiftlik değişti.")
                try:
                    veri["litre"] = veri["litre"].replace(",", ".")
                    veri["sagmal_sayisi"] = int(veri["sagmal_sayisi"]) if veri["sagmal_sayisi"] else None
                    if not kayit:
                        veri["tarih"] = datetime.strptime(veri["tarih"], "%d/%m/%Y").date().isoformat()
                except ValueError:
                    return hata("Tarihi ve sağmal sayısını kontrol edin.")
                if not kayit:
                    if any(k["tarih"] == veri["tarih"] for k in durum.get("kayitlar", [])):
                        return hata("Bu günün merkezde kaydı var. Değişiklik için listeden Düzenle'yi seçin.")
                    if veri["sagmal_sayisi"] is None and veri["tarih"] == bugun.isoformat():
                        veri["sagmal_sayisi"] = guncel_sagmal
                    try:
                        bekleyen = self.sut_kuyruguna_ekle(ciftlik, veri)
                    except (ValueError, OSError) as sorun:
                        return hata(str(sorun))
                    dialog.destroy()
                    ay = date.fromisoformat(veri["tarih"]).replace(day=1)
                    yenile(yeni_kayit=bekleyen)
                    def gonder_ve_yenile():
                        try:
                            if self.sut_kuyrugunu_gonder():
                                self.ui_threadinde_calistir(
                                    lambda: kart.winfo_exists() and kapsam == self.sut_kuyruk_kapsami() and yenile()
                                )
                        except (ValueError, OSError) as sorun:
                            self.hata_gunlugu_yaz("Süt kuyruğu", sorun)
                    if getattr(self, "api_token", None):
                        threading.Thread(target=gonder_ve_yenile, daemon=True, name="alp-sut-senkron").start()
                    return
                def kaydedildi(sonuc):
                    nonlocal ay
                    ay = date.fromisoformat(sonuc["tarih"]).replace(day=1)
                    yenile(yeni_kayit=sonuc)

                self._ek_kayit_kaydet(dialog, yol, kayit, veri, hata, kaydedildi)

            self._ek_kayit_formu(self.root, f"Süt Kaydı{(' - ' + self._ek_tarih(tarih)) if kayit else ''}", alanlar, gonder)

        def sil():
            k = secili()
            if not k or not yol:
                return
            if not k.get("yerel"):
                return self._ek_kayit_sil(kart, yol, k, yenile)
            if messagebox.askyesno("Yerel Süt Kaydı", "Yalnız bu cihazdaki bekleyen kayıt silinsin mi?", parent=self.root):
                try:
                    if self.sut_bekleyen_kaydi_sil(self.ek_kayit_ciftlik_id(), k["id"]):
                        return yenile()
                    messagebox.showinfo("Süt Kaydı", "Kayıt senkronlanıyor veya artık beklemiyor. Listeyi yenileyin.", parent=self.root)
                except (ValueError, OSError) as sorun:
                    messagebox.showerror("Süt Kaydı", str(sorun), parent=self.root)

        self.modern_buton(bar, "‹", lambda: ay_degistir(-1), small=True).pack(side="left")
        ay_secici.pack(side="left", padx=10)
        ay_secici.bind("<<ComboboxSelected>>", ay_secildi)
        self.modern_buton(bar, "›", lambda: ay_degistir(1), small=True).pack(side="left")
        for ad, komut, stil in [
            ("Süt Kaydı Ekle", form, "primary"), ("Düzenle", lambda: secili() and form(secili()), "default"),
            ("Sil", sil, "danger"),
            ("Yenile", yenile, "default"),
        ]:
            self.modern_buton(bar, ad, komut, purpose=stil, small=True).pack(side="left", padx=(8, 0))
        rapor_menu = tk.Menu(bar, tearoff=False)
        rapor_menu.add_command(label="Süt Raporu (Excel)", command=lambda: sut_raporu_al("xlsx"))
        rapor_menu.add_command(label="Süt Raporu (PDF)", command=lambda: sut_raporu_al("pdf"))
        rapor_menu.add_separator()
        rapor_menu.add_command(label="İşletme Raporu (Excel)", command=lambda: isletme_raporu_al("xlsx"))
        rapor_menu.add_command(label="İşletme Raporu (PDF)", command=lambda: isletme_raporu_al("pdf"))

        def rapor_menu_ac():
            try:
                rapor_menu.tk_popup(rapor_buton.winfo_rootx(), rapor_buton.winfo_rooty() + rapor_buton.winfo_height())
            finally:
                rapor_menu.grab_release()

        rapor_buton = self.modern_buton(bar, "Rapor Al", rapor_menu_ac, purpose="success", small=True)
        rapor_buton.pack(side="left", padx=(8, 0))
        self._sut_ekrani_yenile = lambda: (
            sayfa.winfo_exists() and self.notebook.select() == str(sayfa) and yenile()
        )
        self.notebook.bind("<<NotebookTabChanged>>",
                           lambda _: self.notebook.select() == str(sayfa) and yenile(ilk_acilis=True), add="+")
