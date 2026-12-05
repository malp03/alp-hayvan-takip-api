import copy
import json
import os
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path
import tkinter as tk
from tkinter import simpledialog, ttk
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


ROOT = Path(__file__).resolve().parents[1]
LIVE_ENV_KEYS = ("ALP_API_URL", "DATABASE_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "ALP_PHOTO_BUCKET")
SAMPLE_PHOTOS = [
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEElEQVR4nGP8zwACTGCSAQANHQEDgslx/wAAAABJRU5ErkJggg==",
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAE0lEQVR4nGNk+M/AwMDABCIYGAAMHgEDrNiLpwAAAABJRU5ErkJggg==",
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAIAAAD91JpzAAAAEklEQVR4nGNkYPjPwMDAxAAGAAsfAQMU4wsAAAAAAElFTkSuQmCC",
]


def prepare_local_appdata():
    tmp = tempfile.mkdtemp(prefix="alp_ui_smoke_")
    for key in LIVE_ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["APPDATA"] = tmp
    os.environ["ALP_SMOKE_TEST"] = "1"
    cfg_dir = Path(tmp) / "ALP Ziraat" / "HayvanTakip"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "api_ayarlar.json").write_text('{"api_url":""}', encoding="utf-8")
    return tmp


def patch_dialogs():
    from tkinter import filedialog, messagebox

    messagebox.showinfo = lambda *args, **kwargs: None
    messagebox.showwarning = lambda *args, **kwargs: None
    messagebox.showerror = lambda *args, **kwargs: None
    messagebox.askyesno = lambda *args, **kwargs: True
    filedialog.askopenfilename = lambda *args, **kwargs: ""
    filedialog.askopenfilenames = lambda *args, **kwargs: ()
    return messagebox


def make_animal(**overrides):
    data = {
        "id": "h1",
        "kupe_no": "C001",
        "resmi_kupe_no": "TR001",
        "ciftlik_kupe_no": "C001",
        "dogum_tarihi": "01/01/2024",
        "yas_gun": 500,
        "cins": "D\u00fcve",
        "irk": "Simental",
        "durum": "D\u00fcve",
        "tohumlamalar": [],
        "dogumlar": [],
        "asi_prosedurler": [],
        "arsivli": False,
        "olu": False,
        "kesildi": False,
        "gebe_mi": False,
    }
    data.update(overrides)
    return data


def widget_texts(widget):
    texts = []
    try:
        value = widget.cget("text")
        if value:
            texts.append(str(value))
    except tk.TclError:
        pass
    except Exception:
        pass
    for child in widget.winfo_children():
        texts.extend(widget_texts(child))
    return texts


def widgets_by_class(widget, cls):
    bulunan = []
    if isinstance(widget, cls):
        bulunan.append(widget)
    for child in widget.winfo_children():
        bulunan.extend(widgets_by_class(child, cls))
    return bulunan


def assert_farm_record_views(app):
    assert "Laktasyon" in app.hayvan_tree["displaycolumns"]
    app.hayvan_kolonlarini_duzenle()
    popup = next(w for w in app.root.winfo_children()
                 if isinstance(w, tk.Toplevel) and w.title() == "Liste Görünümü")
    checks = {w.cget("text"): w for w in widgets_by_class(popup, ttk.Checkbutton)}
    checks["Irk"].invoke()
    checks["Gebelik Günü"].invoke()
    save = next(w for w in widgets_by_class(popup, tk.Canvas)
                if hasattr(w, "text_item") and w.itemcget(w.text_item, "text") == "Kaydet")
    save.command()
    app.hayvan_kolonlarini_uygula()
    visible = app.hayvan_tree["displaycolumns"]
    assert "Irk" not in visible and "Gebelik Günü" in visible and visible[0] == "Seç"

    month_now = date.today().replace(day=1)
    old_day = month_now - timedelta(days=1)
    old_month = old_day.strftime("%Y-%m")
    milk_requests = []
    saved_milk = []

    def push_milk(method, path, *, payload=None, **_):
        assert method == "POST" and path == "/api/ciftlikler/smoke-farm/sut-kayitlari"
        assert payload == {"tarih": date.today().isoformat(), "litre": "70.125", "sagmal_sayisi": 4}
        saved_milk.append({
            "id": "new-milk", "tarih": date.today().isoformat(), "litre": 70.125,
            "sagmal_sayisi": 4, "verim": 17.53125, "sapma_yuzde": None, "uyari": False,
        })
        return saved_milk[-1]

    def milk_request(_parent, method, path, done, **options):
        if path == f"/api/ciftlikler/smoke-farm/sut-kayitlari/isletme-raporu?ay={month_now:%Y-%m}":
            assert method == "GET"
            return done({
                "ciftlik_ad": "Test Çiftliği",
                "bugun": date.today().isoformat(),
                "tohumlama": 3, "pozitif": 1, "negatif": 1, "bekleyen": 1, "basari_yuzde": 50,
                "sureler": {"sgs": {"ortalama": 30, "hayvan_sayisi": 1},
                            "bos_gun": {"ortalama": 30, "hayvan_sayisi": 1},
                            "servis_gunu": {"ortalama": None, "hayvan_sayisi": 0}},
                "hayvanlar": [{"kupe": "TR-RAPOR", "durum": "Sağmal İnek",
                              "son_dogum": old_day.isoformat(), "sgs": 30, "bos_gun": 30,
                              "servis_gunu": None, "tohumlama": 3, "pozitif": 1,
                              "negatif": 1, "bekleyen": 1}],
            })
        assert method == "GET" and path.startswith("/api/ciftlikler/smoke-farm/sut-kayitlari?ay=")
        query = parse_qs(urlsplit(path).query)
        milk_requests.append(query)
        has_rows = query["ay"] == [old_month] or query.get("son_kayit_ayina_gec") == ["true"]
        months = [old_month] if not saved_milk else [month_now.strftime("%Y-%m"), old_month]
        total = 80.125 if has_rows else sum(row["litre"] for row in saved_milk)
        done({"ay": old_month if has_rows else query["ay"][0], "kayitli_aylar": months,
              "bugun": date.today().isoformat(), "guncel_sagmal_sayisi": 4,
              "toplam_litre": total, "ortalama_verim": total / 4 if total else None,
              "kayitlar": [
                  {"id": "smoke-milk", "tarih": old_day.isoformat(), "litre": 80.125,
                   "sagmal_sayisi": 4, "verim": 20, "sapma_yuzde": -10, "uyari": True},
              ] if has_rows else saved_milk})

    token, user, url = app.api_token, app.api_kullanici, app.api_url
    try:
        app.api_token = "ui-smoke-token"
        app.api_url = "http://fixture.test"
        app.api_kullanici = {"id": "ui-milk-user", "rol": "ciftlik", "ciftlik_id": "smoke-farm"}
        app.ek_kayit_ciftlik_id = lambda: "smoke-farm"
        app.ek_kayit_istegi = milk_request
        tab = next(t for t in app.notebook.tabs() if app.notebook.tab(t, "text") == "Süt Kayıtları")
        app.notebook.select(tab)
        app.root.update()
        page = app.notebook.nametowidget(tab)
        assert "Aylık verim: 20,03 L/inek" in "\n".join(widget_texts(page))
        table = widgets_by_class(page, ttk.Treeview)[0]
        assert table.exists("smoke-milk") and "sapma" in table.item("smoke-milk", "tags")
        assert table.item("smoke-milk", "values")[:2] == (old_day.strftime("%d/%m/%Y"), "80,125")
        selector = widgets_by_class(page, ttk.Combobox)[0]
        assert selector.get() == old_day.strftime("%m/%Y")
        assert milk_requests[0]["son_kayit_ayina_gec"] == ["true"]
        selector.set(month_now.strftime("%m/%Y"))
        selector.event_generate("<<ComboboxSelected>>")
        app.root.update()
        assert not table.get_children()
        assert "son_kayit_ayina_gec" not in milk_requests[-1]
        selector.set(old_day.strftime("%m/%Y"))
        selector.event_generate("<<ComboboxSelected>>")
        app.root.update()
        assert table.exists("smoke-milk")

        def submit(_parent, _title, fields, send):
            assert fields[0] == ("tarih", "Tarih (GG/AA/YYYY)", date.today().strftime("%d/%m/%Y"))
            dialog = tk.Toplevel(app.root)
            dialog.withdraw()
            send(dialog, {"tarih": fields[0][2], "litre": "70,125", "sagmal_sayisi": ""},
                 lambda error: (_ for _ in ()).throw(AssertionError(error)))

        app.api_token = None
        with patch.object(app, "_ek_kayit_formu", side_effect=submit):
            add = next(w for w in widgets_by_class(page, tk.Canvas)
                       if hasattr(w, "text_item") and w.itemcget(w.text_item, "text") == "Süt Kaydı Ekle")
            add.command()
        app.root.update()
        assert selector.get() == month_now.strftime("%m/%Y")
        pending, = table.selection()
        assert pending.startswith("sut-yerel-") and "Senkron bekliyor" in table.item(pending, "values")[-1]
        assert not saved_milk
        app.api_token = "ui-smoke-token"
        with patch.object(app, "api_istek", side_effect=push_milk):
            assert app.sut_kuyrugunu_gonder()
        refresh = next(w for w in widgets_by_class(page, tk.Canvas)
                       if hasattr(w, "text_item") and w.itemcget(w.text_item, "text") == "Yenile")
        refresh.command()
        assert not table.exists(pending)
        assert table.item("new-milk", "values")[:2] == (date.today().strftime("%d/%m/%Y"), "70,125")

        from openpyxl import load_workbook

        export_dir = Path(app.data_dir)
        files = [export_dir / ("smoke_" + name) for name in ("sut.xlsx", "sut.pdf", "isletme.xlsx", "isletme.pdf")]
        menu = widgets_by_class(page, tk.Menu)[0]
        with patch("alp_ziraat_ciftlik_ekranlari.filedialog.asksaveasfilename",
                   side_effect=[str(p) for p in files]):
            for choice in (0, 1, 3, 4):
                menu.invoke(choice)
        with files[0].open("rb") as f:
            milk_book = load_workbook(f)
            rows = list(milk_book.active.values)
            saved = next(row for row in rows if row[1] == 70.125)
            assert saved[0].date() == date.today() and saved[2] == 4
            assert next(row for row in rows if row[0] == "Toplam süt (L)")[1] == "70,125"
            milk_book.close()
        with files[2].open("rb") as f:
            herd_book = load_workbook(f)
            herd_rows = list(herd_book.active.values)
            animal = next(row for row in herd_rows if row[0] == "TR-RAPOR")
            assert animal[3:7] == (30, 30, None, 3)
            herd_book.close()
        assert all(p.read_bytes().startswith(b"%PDF-") for p in (files[1], files[3]))
    finally:
        app.api_token = token
        app.api_kullanici = user
        app.api_url = url
        del app.ek_kayit_ciftlik_id
        del app.ek_kayit_istegi


def assert_insemination_choice_views(app, animal_id):
    choices = {"suni": [], "veteriner": ["Dr. Ada"]}
    animal = app.hayvanlar[animal_id]
    record = animal["tohumlamalar"][0]
    saved = []

    def request(_parent, method, url, done, *, veri=None, hata=None):
        path = urlsplit(url)
        params = parse_qs(path.query)
        if path.path.endswith("/tohumlama-secenekleri"):
            assert path.path.startswith("/api/ciftlikler/test-farm/")
            if method == "POST":
                choices[veri["tur"]].append(veri["ad"])
            elif method == "PATCH":
                names = choices[veri["tur"]]
                names[names.index(params["eski_ad"][0])] = veri["ad"]
            elif method == "DELETE":
                choices[params["tur"][0]].remove(params["ad"][0])
            done(choices if method == "GET" else veri)
        else:
            assert method == "PATCH" and params["kayitli_secenekler"] == ["true"]
            assert veri == {"veteriner": "Dr. Ada"}, veri
            done({**veri, "hayvan_son_guncelleme": "01/11/2026 01:02:03"})

    def button(window, text):
        return next(w for w in widgets_by_class(window, tk.Canvas)
                    if hasattr(w, "text_item") and w.itemcget(w.text_item, "text") == text)

    def assert_popup_buttons_visible(popup):
        app.root.update()
        table = widgets_by_class(popup, ttk.Treeview)[0]
        for text in ("Ekle", "Düzenle", "Sil", "Kapat"):
            control = button(popup, text)
            assert control.winfo_viewable(), (popup.title(), popup.geometry(), text)
            x = control.winfo_rootx() - popup.winfo_rootx()
            y = control.winfo_rooty() - popup.winfo_rooty()
            assert 0 <= x and x + control.winfo_width() <= popup.winfo_width(), text
            assert 0 <= y and y + control.winfo_height() <= popup.winfo_height(), text
            assert control.winfo_rooty() >= table.winfo_rooty() + table.winfo_height(), text

    with (patch.object(app, "ek_kayit_istegi", request),
          patch.object(app, "ek_kayit_ciftlik_id", return_value="test-farm"),
          patch.object(app, "online_islem_gerekli", return_value=True),
          patch.object(app, "api_token", "ui-smoke"),
          patch.object(simpledialog, "askstring", side_effect=["Simental A", "Simental B"])):
        app.tohumlama_secenegi_ekle("suni")
        popup = next(w for w in app.root.winfo_children()
                     if isinstance(w, tk.Toplevel) and w.title() == "Suni Tohumlama Çeşitleri")
        assert_popup_buttons_visible(popup)
        table = widgets_by_class(popup, ttk.Treeview)[0]
        assert not table.get_children()
        button(popup, "Ekle").command()
        table.selection_set(table.get_children()[0])
        button(popup, "Düzenle").command()
        assert choices["suni"] == ["Simental B"]
        table.selection_set(table.get_children()[0])
        button(popup, "Sil").command()
        assert not table.get_children() and not choices["suni"]
        button(popup, "Kapat").command()

        app.tohumlama_secenegi_ekle("veteriner")
        popup = next(w for w in app.root.winfo_children()
                     if isinstance(w, tk.Toplevel) and w.title() == "Veterinerler")
        assert_popup_buttons_visible(popup)
        min_width, min_height = popup.minsize()
        popup.geometry(f"{min_width}x{min_height}")
        assert_popup_buttons_visible(popup)
        button(popup, "Kapat").command()

        app.tohumlama_kayit_seceneklerini_duzenle(animal_id, animal, record, app.root, lambda: saved.append(True))
        editor = next(w for w in app.root.winfo_children()
                      if isinstance(w, tk.Toplevel) and w.title() == "Tohumlama Bilgilerini Düzenle")
        inputs = widgets_by_class(editor, ttk.Combobox)
        vet = next(w for w in inputs if "Dr. Ada" in w["values"])
        assert str(vet["state"]) == "readonly"
        vet.current(0)
        button(editor, "Kaydet").command()
        assert saved and record["veteriner"] == "Dr. Ada"
        app.root.grab_release()


def wait_for_startup(app, timeout=8):
    start = time.time()
    while time.time() - start < timeout:
        app.root.update()
        if getattr(app, "_baslangic_hazirligi_tamam", False):
            return
        time.sleep(0.02)
    raise AssertionError("startup did not complete")


def assert_profile_birth_refresh_and_delete(app, appmod):
    from tkinter import ttk
    from unittest.mock import patch

    cached = make_animal(id="birth-mother", ciftlik_id="farm-a", cins="Sa\u011fmal \u0130nek",
                         ciftlik_kupe_no="BIRTH-MOTHER")
    calf = {"hayvan_id": "not-cached", "resmi_kupe_no": "TR-NEW-CALF",
            "cins": "Erkek Buza\u011f\u0131"}
    older_birth = {"id": "older", "tarih": "01/02/2025", "yavrular": []}
    current_birth = {"id": "current", "tarih": "01/11/2026", "yavrular": [calf]}
    # The server has a calf link, but neither the link nor the calf is cached here.
    version = "02/11/2026 10:00:00"
    server = {**cached, "dogumlar": [older_birth, current_birth], "son_guncelleme": version}
    calls = []

    def request(method, path, **kwargs):
        calls.append((method, path))
        if method == "GET":
            return copy.deepcopy(server)
        assert method == "DELETE" and path.startswith(
            "/api/hayvanlar/birth-mother/dogumlar/current?beklenen_son_guncelleme="
        ), (method, path)
        return {"status": "ok", "son_guncelleme": "02/11/2026 10:00:01"}

    def profile():
        return next((w for w in app.root.winfo_children() if isinstance(w, tk.Toplevel)
                     and w.title() == "Hayvan Profili - BIRTH-MOTHER"), None)

    with patch.multiple(
        app, api_modu=True, api_url="https://example.test", api_token="test-token",
        api_kullanici={"id": "test-user", "ciftlik_id": "farm-a"},
        hayvanlar={"birth-mother": cached}, _api_base_versions={}, _api_son_idler=set(),
        api_istek=request, json_dosyasi_kaydet=lambda *a: True,
    ):
        app.hayvan_detay_penceresi("birth-mother")
        deadline = time.monotonic() + 4
        while profile() is None and time.monotonic() < deadline:
            app.root.update()
            time.sleep(0.01)
        window = profile()
        assert window is not None, "Online profile did not render"
        assert calls == [("GET", "/api/hayvanlar/birth-mother")]
        tree = next(w for w in widgets_by_class(window, ttk.Treeview) if "Yavrular" in w["columns"])
        rows = [tree.item(row, "values") for row in tree.get_children()]
        assert len(rows) == 2 and "TR-NEW-CALF" in rows[1][2], rows
        assert "not-cached" not in app.hayvanlar
        assert app._api_base_versions["birth-mother"] == version
        delete = next(w for w in widgets_by_class(window, tk.Canvas)
                      if hasattr(w, "text_item") and w.itemcget(w.text_item, "text") == "Seçili Doğum Kaydını Sil")
        delete.command()
        assert len(calls) == 1, "Deletion attempted without selection"
        tree.selection_set(tree.get_children()[1])
        with patch.object(appmod.messagebox, "askyesno", return_value=False):
            delete.command()
        assert len(calls) == 1, "Cancelled deletion reached the API"
        delete.command()
        app.root.update()
        assert [method for method, _ in calls] == ["GET", "DELETE"]
        assert app.hayvanlar["birth-mother"]["dogumlar"] == [older_birth]
        assert app._api_base_versions["birth-mother"] == "02/11/2026 10:00:01"
        window = profile()
        assert window is not None
        tree = next(w for w in widgets_by_class(window, ttk.Treeview) if "Yavrular" in w["columns"])
        assert len(tree.get_children()) == 1
        window.destroy()


def assert_main_layout(app):
    app.root.geometry("1280x820")
    app.root.update_idletasks()
    app.root.update()
    assert hasattr(app, "custom_tab_bar"), "custom tab bar missing"
    assert hasattr(app, "notebook"), "notebook missing"
    assert hasattr(app, "rapor_scroll_sayfa"), "report scroll page missing"
    assert hasattr(app, "asi_scroll_sayfa"), "vaccine/procedure scroll page missing"
    assert hasattr(app, "asi_tree_scroll_v") and hasattr(app, "asi_tree_scroll_h"), "vaccine/procedure table scrollbars missing"
    assert hasattr(app, "dashboard_ciftlik_label"), "dashboard farm/status label missing"
    assert hasattr(app, "dashboard_risk_label"), "dashboard risk label missing"
    assert len(getattr(app, "tab_buttons", [])) >= 7, "main tabs missing"
    dashboard_text = "\n".join(widget_texts(app.dashboard_frame))
    for expected in ("Öncelik Özeti", "Yaklaşan İşler", "Son İşlemler"):
        assert expected in dashboard_text, expected
    tab_y = app.custom_tab_bar.winfo_rooty()
    notebook_y = app.notebook.winfo_rooty()
    assert tab_y < notebook_y, f"tab bar is below content: tab_y={tab_y}, notebook_y={notebook_y}"
    bar_width = app.custom_tab_bar.winfo_width()
    for button in app.tab_buttons:
        assert button.winfo_x() + button.winfo_width() <= bar_width + 2, "tab button overflows custom tab bar"

    assert hasattr(app, "header_action_group"), "header action group missing"
    assert hasattr(app, "header_action_fallback"), "header action fallback missing"
    assert app.header_action_fallback.winfo_ismapped(), "header actions should wrap below header at 1280px"

    app.root.geometry("1540x820")
    app.root.update_idletasks()
    app.root.update()
    assert app.header_action_group.winfo_ismapped(), "header actions should stay top-right on wide screens"
    assert not app.header_action_fallback.winfo_ismapped(), "fallback action row should hide on wide screens"


def assert_sync_review_dialog(app, tmp):
    def review(farm, tag):
        return {
            "tur": "hayvan", "hayvan_id": tag, "ciftlik_id": farm, "kupe_no": tag,
            "zaman": "01/12/2026 12:00:00", "hata": "Kaynak surumu bilinmiyor",
            "kayitlar": {tag: {"id": tag, "irk": "Simental"}},
        }

    ours = review("farm-a", "A-17")
    target = str(Path(tmp) / "sync-review-test.json")
    with patch.multiple(app, api_kullanici={"rol": "user", "ciftlik_id": "farm-a"},
                        bekleyen_senkron={"inceleme": {"a": ours, "b": review("farm-b", "B-22")}}), patch(
                            "alp_ziraat_hayvan_takip.filedialog.asksaveasfilename", return_value=target):
        app.senkron_inceleme_penceresi()
        app.root.update()
        popup = next(w for w in app.root.winfo_children()
                     if isinstance(w, tk.Toplevel) and w.title() == "Senkron İnceleme")
        try:
            tree = widgets_by_class(popup, ttk.Treeview)[0]
            assert tree.get_children() == ("a",)
            assert "A-17" in tree.item("a", "values")
            assert any("Kaynak surumu bilinmiyor" in text for text in widget_texts(popup))
            buttons = [w for w in widgets_by_class(popup, tk.Canvas)
                       if hasattr(w, 'text_item') and w.itemcget(w.text_item, 'text') == "Yerel Kaydı Dışa Aktar"]
            assert len(buttons) == 1 and buttons[0].winfo_ismapped(), (
                popup.geometry(), popup.state(), len(buttons))
            buttons[0].command()
            assert json.loads(Path(target).read_text(encoding="utf-8")) == ours
        finally:
            popup.destroy()


def assert_client_policy_dialog(app):
    app.istemci_politikasini_guncelle({"code": "maintenance", "message": "Test maintenance"})
    app.root.update()
    popup = app._istemci_kisitlama_pencere
    assert popup.winfo_viewable()
    assert app.root.grab_current() == popup
    assert "Test maintenance" in next(w.get("1.0", "end") for w in widgets_by_class(popup, tk.Text))
    buttons = [w for w in widgets_by_class(popup, tk.Canvas)
               if hasattr(w, 'text_item') and w.itemcget(w.text_item, 'text') == "Tekrar Kontrol Et"]
    assert len(buttons) == 1 and buttons[0].winfo_viewable()
    with patch.object(app, "api_istek", return_value={"code": "ok"}):
        buttons[0].command()
        deadline = time.monotonic() + 2
        while popup.winfo_exists() and time.monotonic() < deadline:
            app.root.update()
            time.sleep(0.01)
    assert not popup.winfo_exists() and app._istemci_kisitlamasi is None


def main():
    tmp = prepare_local_appdata()
    messagebox = patch_dialogs()
    sys.path.insert(0, str(ROOT))

    import alp_ziraat_hayvan_takip as appmod

    appmod.messagebox.showinfo = messagebox.showinfo
    appmod.messagebox.showwarning = messagebox.showwarning
    appmod.messagebox.showerror = messagebox.showerror
    appmod.messagebox.askyesno = messagebox.askyesno

    app = appmod.HayvanTakipSistemi()
    try:
        wait_for_startup(app)
        assert_main_layout(app)
        for entry_name in ("dogum_tarihi_entry", "tohumlama_tarih_entry"):
            entry = getattr(app, entry_name)
            entry.delete(0, tk.END)
            entry.insert(0, "01/01/2026")
            app.tarih_secici_ac(entry)
            app.root.update_idletasks()
            app.root.update()
            takvimler = [
                child for child in app.root.winfo_children()
                if isinstance(child, tk.Toplevel) and "Tarih" in child.title()
            ]
            assert takvimler, f"date picker popup not opened for {entry_name}"
            takvim_text = "\n".join(widget_texts(takvimler[-1]))
            assert "Tarih" in takvim_text and "Seçili tarih" in takvim_text and "Ocak 2026" in takvim_text, takvim_text
            day_buttons = [child for child in widgets_by_class(takvimler[-1], tk.Button) if child.cget("text") == "15"]
            assert day_buttons, f"date picker day button not found for {entry_name}"
            day_buttons[0].invoke()
            app.root.update_idletasks()
            app.root.update()
            assert entry.get() == "15/01/2026", entry.get()
            assert entry.winfo_ismapped(), f"{entry_name} selected date field is not visible"
            assert entry.master.winfo_ismapped(), f"{entry_name} date field container is not visible"
            assert entry.winfo_width() >= 80, f"{entry_name} selected date field is too narrow: {entry.winfo_width()}"

        assert_sync_review_dialog(app, tmp)
        assert_client_policy_dialog(app)
        app.root.withdraw()
        assert app.api_modu is False

        app.hayvanlar = {}
        for entry in (app.resmi_kupe_no_entry, app.ciftlik_kupe_no_entry, app.dogum_tarihi_entry, app.anne_kupe_entry):
            entry.delete(0, tk.END)
        app.resmi_kupe_no_entry.insert(0, "TR987654321")
        app.ciftlik_kupe_no_entry.insert(0, "CF99123456")
        app.dogum_tarihi_entry.insert(0, "01/01/2024")
        app.cins_combo.set("D\u00fcve")
        app.irk_combo.set("Simental")
        app.yeni_hayvan_foto_datas = list(SAMPLE_PHOTOS)
        app.yeni_hayvan_foto_data = SAMPLE_PHOTOS[0]
        app.yeni_hayvan_foto_onizleme_guncelle()
        app.root.update()
        assert all(getattr(slot, "image", None) for slot in app.yeni_hayvan_foto_previews)
        for slot in app.yeni_hayvan_foto_previews:
            img = getattr(slot, "image", None)
            assert img.width() >= slot.winfo_width() - 2, "photo preview does not fill slot width"
            assert img.height() >= slot.winfo_height() - 2, "photo preview does not fill slot height"
        app.yeni_hayvan_foto_previews[1].event_generate("<Button-1>", x=126, y=10)
        app.root.update()
        assert len(app.yeni_hayvan_foto_datas) == 2
        app.yeni_hayvan_foto_datas = list(SAMPLE_PHOTOS)
        app.yeni_hayvan_foto_data = SAMPLE_PHOTOS[0]
        app.hayvan_kaydet()

        assert len(app.hayvanlar) == 1, app.hayvanlar
        created_id = next(iter(app.hayvanlar))
        created = app.hayvanlar[created_id]
        assert created["resmi_kupe_no"] == "TR987654321"
        assert created["ciftlik_kupe_no"] == "CF99123456"
        assert created["irk"] == "Simental"
        assert len(created["foto_datas"]) == 3
        assert created["foto_data"] == SAMPLE_PHOTOS[0]
        assert getattr(app, "yeni_hayvan_foto_datas", []) == []

        for save in (False, True):
            app.hayvan_duzenle_penceresi(created_id)
            edit = next(w for w in app.root.winfo_children()
                        if isinstance(w, tk.Toplevel) and w.title().startswith("Kayıt Düzenle"))
            actions = {
                w.itemcget(w.text_item, "text"): w.command
                for w in widgets_by_class(edit, tk.Canvas) if hasattr(w, "text_item") and hasattr(w, "command")
            }
            actions["Tümünü Kaldır"]()
            assert app.hayvan_fotograflari(app.hayvanlar[created_id]) == SAMPLE_PHOTOS
            if save:
                actions["GENEL BİLGİLERİ KAYDET"]()
                assert not app.hayvan_fotograflari(app.hayvanlar[created_id])
            edit.destroy()
        app.hayvan_fotograflari_ata(app.hayvanlar[created_id], SAMPLE_PHOTOS)

        for arama in ("TR987654321", "CF99123456", "123456", "TR 9876", "TR 76543"):
            app.filtre_combo.set("Aktif")
            app.arama_entry.delete(0, tk.END)
            app.arama_entry.insert(0, arama)
            app.hayvan_listesini_guncelle()
            assert len(app.hayvan_tree.get_children()) == 1, f"search failed: {arama}"
        app.arama_entry.delete(0, tk.END)
        app.arama_entry.insert(0, "ZZ 9876")
        app.hayvan_listesini_guncelle()
        assert len(app.hayvan_tree.get_children()) == 0, "wrong official tag abbreviation matched"
        app.arama_entry.delete(0, tk.END)

        app.hayvanlar["arch"] = make_animal(
            id="arch",
            kupe_no="C003",
            resmi_kupe_no="TR003",
            ciftlik_kupe_no="C003",
            dogum_tarihi="01/01/2022",
            yas_gun=1200,
            cins="\u0130nek",
            durum="Ar\u015fivli",
            arsivli=True,
        )

        app.hayvan_listesini_guncelle()
        assert len(app.hayvan_tree.get_children()) == 1
        filter_values = list(app.filtre_combo["values"])
        assert "Aktif" in filter_values and "Ar\u015fivli" in filter_values
        app.filtre_combo.set("Ar\u015fivli")
        app.hayvan_listesini_guncelle()
        assert len(app.hayvan_tree.get_children()) == 1

        app.hayvan_arsivden_cikar("arch", app.root)
        assert not app.hayvanlar["arch"].get("arsivli")

        app.tohumlama_ekranina_hayvanla_git(created_id)
        assert app.tohumlama_hayvan_combo.get() == "CF99123456", app.tohumlama_hayvan_combo.get()
        assert app.tohumlama_tarih_entry.get()
        app.tohumlama_sekli_combo.set("Suni")
        app.suni_entry.delete(0, tk.END)
        app.suni_entry.insert(0, "Smoke")
        app.tohumlama_veteriner_combo.set("Smoke Vet")
        app.tohumlama_kaydet()
        created = app.hayvanlar[created_id]
        assert len(created.get("tohumlamalar", [])) == 1
        assert created["tohumlamalar"][0]["suni_isim"] == "Smoke"
        assert created["tohumlamalar"][0]["veteriner"] == "Smoke Vet"

        created.setdefault("tohumlamalar", []).append({
            "id": "smoke-toh",
            "tarih": "01/02/2026",
            "sekil": "Suni",
            "suni_isim": "Smoke",
            "gebe_mi": True,
        })
        created["gebe_mi"] = True
        created["gebelik_tarihi"] = (date.today() - timedelta(days=80)).strftime("%d/%m/%Y")
        created.setdefault("dogumlar", []).append({
            "tarih": "01/05/2026",
            "yavrular": [{"cins": "Di\u015fi Buza\u011f\u0131", "resmi_kupe_no": "TRY1", "ciftlik_kupe_no": "CY1"}],
        })
        created.setdefault("asi_prosedurler", []).append({
            "ad": "Smoke A\u015f\u0131",
            "tarih": "01/05/2026",
            "sonraki_tarih": "01/06/2026",
            "not": "test",
        })
        app.raporlari_guncelle()
        app.root.update()
        report_text = "\n".join(widget_texts(app.rapor_frame))
        for expected in ("Aktif hayvan", "Gebelik kontrol", "Cinsiyet Da\u011f\u0131l\u0131m\u0131", "S\u00fcr\u00fcdeki Hayvan Tipleri", "\u00d6zel Durumlar"):
            assert expected in report_text, expected
        chart_titles = [text for text in widget_texts(app.rapor_frame) if "Da\u011f\u0131l\u0131m\u0131" in text or text in ("S\u00fcr\u00fcdeki Hayvan Tipleri", "\u00d6zel Durumlar")]
        assert len(chart_titles) >= 3, chart_titles

        app.hayvan_detay_penceresi(created_id)
        app.root.update()
        profiles = [
            child for child in app.root.winfo_children()
            if isinstance(child, tk.Toplevel) and "Hayvan Profili" in child.title()
        ]
        assert profiles, "profile window not opened"
        profile_text = "\n".join(widget_texts(profiles[-1]))
        assert "80 gün" in profile_text
        for expected in ("Foto\u011fraflar", "Kimlik ve Durum", "Irk", "Simental", "\u00d6zet", "Tohumlama Ge\u00e7mi\u015fi", "Do\u011fum ve Yavru Ge\u00e7mi\u015fi", "A\u015f\u0131 ve Prosed\u00fcrler"):
            assert expected in profile_text, expected
        popup = app.fotograf_buyut_penceresi(SAMPLE_PHOTOS[0], "Smoke Foto", profiles[-1])
        assert popup and popup.winfo_exists()
        popup.destroy()
        profiles[-1].destroy()

        # General profile edits must not regenerate real births or their calf links.
        app.hayvanlar[created_id]['cins'] = "Sağmal İnek"
        before_births = copy.deepcopy(app.hayvanlar[created_id]['dogumlar'])
        app.hayvan_duzenle_penceresi(created_id)
        app.root.update()
        editors = [child for child in app.root.winfo_children()
                   if isinstance(child, tk.Toplevel) and "Kayıt Düzenle" in child.title()]
        assert editors
        editor = editors[-1]
        breed_inputs = [w for w in widgets_by_class(editor, ttk.Combobox) if w.get() == "Simental"]
        assert breed_inputs
        breed_inputs[0].set("Holstein")
        buttons = [w for w in widgets_by_class(editor, tk.Canvas)
                   if hasattr(w, 'text_item') and w.itemcget(w.text_item, 'text') == "GENEL BİLGİLERİ KAYDET"]
        assert buttons
        buttons[0].command()
        app.root.update()
        assert app.hayvanlar[created_id]['irk'] == "Holstein"
        assert app.hayvanlar[created_id]['dogumlar'] == before_births
        editor.destroy()

        male = make_animal(id="male", kupe_no="M1", resmi_kupe_no="TRM", ciftlik_kupe_no="M1", cins="Dana")
        assert not app.hayvan_tohumlanabilir_mi(male)
        assert app.foto_data_to_image(None) is None
        assert_profile_birth_refresh_and_delete(app, appmod)
        assert_farm_record_views(app)
        assert_insemination_choice_views(app, created_id)

        print(f"UI smoke OK: {tmp}")
        return 0
    finally:
        app.uygulamayi_kapat()


if __name__ == "__main__":
    raise SystemExit(main())
