import os
import sys
import tempfile
from datetime import date, datetime, timedelta
from unittest.mock import patch
from types import SimpleNamespace
from fastapi import HTTPException
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEMP = tempfile.TemporaryDirectory(prefix="alp_breeding_rules_")
for key in list(os.environ):
    if key.startswith("SUPABASE_") or key in {"DATABASE_URL", "ALP_API_URL", "ALP_PHOTO_BUCKET"}:
        os.environ.pop(key, None)
os.environ.update({
    "APPDATA": TEMP.name,
    "DATABASE_URL": "sqlite:///" + str(Path(TEMP.name) / "breeding.db").replace("\\", "/"),
    "ALP_SMOKE_TEST": "1",
})
sys.path.insert(0, str(ROOT))

from api import alt_kayit_tarihlerini_kontrol, tohumlama_sonucunu_isle
import api
from alp_ziraat_is_kurallari import sut_isletmesi_ozeti


def test_linked_positive_does_not_reopen_pregnancy():
    veri = {
        "id": "TEST-OLD-POSITIVE",
        "durum": "Sagmal Inek",
        "dogumlar": [{"tarih": "01/06/2026"}],
        "tohumlamalar": [
            {"id": "old-positive", "tarih": "01/09/2025", "gebe_mi": True},
        ],
        "gebe_mi": False,
        "gebelik_tarihi": None,
        "aktif_tohumlama_id": None,
    }

    tohumlama_sonucunu_isle(veri)

    assert veri["gebe_mi"] is False
    assert veri["gebelik_tarihi"] is None
    assert veri["aktif_tohumlama_id"] is None


def test_open_positive_still_sets_active_pregnancy():
    veri = {
        "id": "TEST-OPEN-POSITIVE",
        "durum": "Duve",
        "dogumlar": [],
        "tohumlamalar": [
            {"id": "active-positive", "tarih": "01/06/2026", "gebe_mi": True},
        ],
        "gebe_mi": False,
        "gebelik_tarihi": None,
        "aktif_tohumlama_id": None,
    }

    tohumlama_sonucunu_isle(veri)

    assert veri["gebe_mi"] is True
    assert veri["gebelik_tarihi"] == "01/06/2026"
    assert veri["aktif_tohumlama_id"] == "active-positive"


def test_unknown_historical_births_do_not_crash_validation():
    veri = {
        "id": "TEST-UNKNOWN-BIRTHS",
        "dogum_tarihi": "15/06/2023",
        "cins": "Sagmal Inek",
        "dogumlar": [
            {
                "tarih": "Bilinmiyor",
                "laktasyon_bitis_tarihi": "Bilinmiyor",
                "yavrular": [],
            },
            {
                "tarih": "13/06/2024",
                "laktasyon_bitis_tarihi": None,
                "yavrular": [],
            },
        ],
        "tohumlamalar": [],
    }

    alt_kayit_tarihlerini_kontrol(veri)


def test_sut_isletmesi_raporu_denominators():
    month, next_month, today = date(2026, 6, 1), date(2026, 7, 1), date(2026, 6, 24)
    cows = [
        {"id": "open", "cins": "Sağmal İnek", "dogumlar": [{"tarih": "01/06/2026"}],
         "tohumlamalar": [{"tarih": "10/06/2026", "gebe_mi": False},
                         {"tarih": "22/06/2026", "gebe_mi": None},
                         {"tarih": "25/06/2026", "gebe_mi": True}]},
        {"id": "pregnant", "cins": "Sağmal İnek", "gebe_mi": True, "gebelik_tarihi": "10/06/2026",
         "dogumlar": [{"tarih": "01/05/2026"}],
         "tohumlamalar": [{"tarih": "10/06/2026", "gebe_mi": True},
                         {"tarih": "20/05/2026", "gebe_mi": False}]},
        {"id": "archived", "cins": "Sağmal İnek", "arsivli": True, "dogumlar": [{"tarih": "01/04/2026"}],
         "tohumlamalar": [{"tarih": "05/06/2026", "gebe_mi": True}]},
        {"id": "heifer", "cins": "Düve"},
        {"id": "dry", "cins": "Kuru İnek", "dogumlar": [{"tarih": "01/05/2026", "laktasyon_bitis_tarihi": "20/06/2026"}]},
        {"id": "male", "cins": "Dana", "tohumlamalar": [{"tarih": "05/06/2026", "gebe_mi": True}]},
    ]
    report = sut_isletmesi_ozeti(cows, month, next_month, today)
    assert (report["tohumlama"], report["pozitif"], report["negatif"], report["bekleyen"]) == (4, 2, 1, 1)
    assert abs(report["basari_yuzde"] - 2 * 100 / 3) < 1e-9
    rows = {row["id"]: row for row in report["hayvanlar"]}
    assert rows["open"]["bos_gun"] == rows["open"]["sgs"] == 23
    assert rows["pregnant"]["bos_gun"] is None and rows["pregnant"]["servis_gunu"] == 40
    assert rows["archived"]["sgs"] is None and rows["archived"]["bos_gun"] is None
    assert rows["heifer"]["bos_gun"] is None and rows["dry"]["sgs"] is None
    assert "male" not in rows
    assert report["sureler"]["sgs"] == {"ortalama": 38.5, "hayvan_sayisi": 2}
    assert sut_isletmesi_ozeti([], month, next_month, today)["basari_yuzde"] is None


def main():
    test_linked_positive_does_not_reopen_pregnancy()
    test_open_positive_still_sets_active_pregnancy()
    test_unknown_historical_births_do_not_crash_validation()
    test_sut_isletmesi_raporu_denominators()
    state = {"cins": "Düve", "durum": "Gebe", "durum_notu": "Gebe", "tohumlamalar": []}
    tohumlama_sonucunu_isle(state)
    assert not state["gebe_mi"] and state["durum_notu"] == "Düve"
    fixed_now = datetime(2026, 6, 24, 18, 30)
    with patch.object(api, "simdi_dt", return_value=fixed_now):
        pending = {
            "id": "A", "tohumlamalar": [
                {"id": "T", "tarih": "04/06/2026", "gebe_mi": None},
            ],
        }
        alerts = api.uyarilari_hesapla([pending])
        assert alerts[0]["kalan_gun"] == 1, alerts
        pregnancy_start = (fixed_now - timedelta(days=282)).strftime("%d/%m/%Y")
        alerts = list(api.dogum_uyarilari({"id": "A", "gebe_mi": True,
            "aktif_tohumlama_id": "T", "gebelik_tarihi": pregnancy_start}))
        assert alerts[0]["kalan_gun"] == 1, alerts
    assert api.parse_zaman_sessiz("2026-06-24T12:00:00Z") == datetime(2026, 6, 24, 15, 0)
    postgres = SimpleNamespace(url=SimpleNamespace(get_backend_name=lambda: "postgresql"))
    with patch.object(api, "engine", postgres), patch.object(api, "AUTH_SECRET", api.DEFAULT_AUTH_SECRET):
        try:
            api.token_coz("any-token")
        except HTTPException as exc:
            assert exc.status_code == 503
        else:
            raise AssertionError("Production must reject the default signing secret")
    print("Breeding rule smoke OK")


if __name__ == "__main__":
    try:
        main()
    finally:
        api.engine.dispose()
        TEMP.cleanup()
