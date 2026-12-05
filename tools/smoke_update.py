import os
import sys
import tempfile
import time
import tkinter as tk
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
LIVE_ENV_KEYS = ("ALP_API_URL", "DATABASE_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY", "ALP_PHOTO_BUCKET")


def prepare_appdata():
    tmp = tempfile.mkdtemp(prefix="alp_update_smoke_")
    for key in LIVE_ENV_KEYS:
        os.environ.pop(key, None)
    os.environ["APPDATA"] = tmp
    os.environ["ALP_SMOKE_TEST"] = "1"
    os.environ["ALP_SKIP_UPDATE_CHECK"] = "1"
    cfg_dir = Path(tmp) / "ALP Ziraat" / "HayvanTakip"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "api_ayarlar.json").write_text('{"api_url":""}', encoding="utf-8")
    return tmp


def main():
    prepare_appdata()
    sys.path.insert(0, str(ROOT))

    import alp_ziraat_hayvan_takip as appmod

    assert appmod.surum_daha_yeni_mi("v1.10.0", "1.9.0")
    assert not appmod.surum_daha_yeni_mi("v1.9.0", "1.9.0")
    assert not appmod.surum_daha_yeni_mi("v1.8.9", "1.9.0")
    assert appmod.surum_daha_yeni_mi("v2.1", "2.0")
    assert not appmod.surum_daha_yeni_mi("v2.1", "2.1")

    app = appmod.HayvanTakipSistemi()
    try:
        release = {
            "tag_name": f"v{appmod.APP_VERSION}",
            "name": "Smoke Release",
            "body": "- Smoke değişiklik notu",
            "html_url": "https://example.invalid/release",
            "assets": [
                {"name": "source.zip", "browser_download_url": "https://example.invalid/source.zip"},
                {"name": appmod.UPDATE_SETUP_ASSET, "browser_download_url": "https://example.invalid/setup.exe"},
            ],
        }
        assert app.guncelleme_asset_bul(release)["name"] == appmod.UPDATE_SETUP_ASSET
        assert not app.guncelleme_var_mi(release)
        newer = dict(release, tag_name="v9.9.9")
        assert app.guncelleme_var_mi(newer)

        app.guncelleme_notu_kaydet(release)
        note = app.guncelleme_notu_yukle()
        assert note and note["title"] == "Smoke Release"
        app.guncelleme_notu_temizle()
        assert app.guncelleme_notu_yukle() is None
        os.environ.pop("ALP_SKIP_UPDATE_CHECK")
        os.environ["ALP_FORCE_UPDATE_CHECK"] = "1"

        def offline():
            raise OSError("isolated GitHub connection failure")

        app.guncelleme_latest_release_getir = offline
        app._guncelleme_kontrol_edildi = False
        app.guncelleme_kontrolunu_baslat()
        deadline = time.monotonic() + 4
        popup = None
        while popup is None and time.monotonic() < deadline:
            app.root.update()
            popup = next((w for w in app.root.winfo_children()
                          if isinstance(w, tk.Toplevel) and w.title() == "Sürüm Kontrolü"), None)
            time.sleep(0.02)
        assert popup is not None and app.root.grab_current() == popup
        app.root.tk.call(popup.protocol("WM_DELETE_WINDOW"))
        assert app.root.winfo_exists() and not popup.winfo_exists()
        assert not app._kapanis_istegi

        class SlowResponse:
            headers = {"Content-Type": "application/json"}

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self):
                time.sleep(0.15)
                return b'{"status":"ok"}'

        ticks = []
        app.root.after(20, lambda: ticks.append(True))
        with patch.object(appmod.urllib.request, "urlopen", return_value=SlowResponse()):
            assert app.api_http_yanit(object(), 1) == (b'{"status":"ok"}', "application/json")
        assert ticks, "Tk did not process events during a slow API response"
        print("Update smoke OK")
        return 0
    finally:
        app.uygulamayi_kapat()


if __name__ == "__main__":
    raise SystemExit(main())
