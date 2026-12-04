"""Use the Windows client against the mobile contract suite's local server."""

import os
from pathlib import Path
import sys
from urllib.parse import urlsplit


def main():
    api_url = os.environ["ALP_TEST_API_URL"]
    url = urlsplit(api_url)
    if (
        os.environ.get("ALP_SMOKE_TEST") != "1"
        or url.scheme != "http" or url.hostname != "127.0.0.1" or not url.port
        or url.username or url.password or url.path or url.query or url.fragment
    ):
        raise RuntimeError("The bridge only works with a local fixture server.")

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from alp_ziraat_hayvan_takip import HayvanTakipSistemi

    animal_id, farm_id, birth_id, calf_id = sys.argv[1:]
    app = object.__new__(HayvanTakipSistemi)
    app.api_url = api_url
    app.api_token = os.environ["ALP_TEST_FARM_TOKEN"]
    app.api_kullanici = {"rol": "ciftlik", "ciftlik_id": farm_id}
    app.api_baglanti_durumu_ata = lambda *args, **kwargs: None
    app.ui_threadinde_calistir = lambda *args: None
    mother = app.api_istek("GET", f"/api/hayvanlar/{app.api_ref(animal_id)}")
    recorded = next(row for row in mother["dogumlar"] if row["id"] == birth_id)
    assert [calf["hayvan_id"] for calf in recorded["yavrular"]] == [calf_id]
    app._api_base_versions = {animal_id: mother["son_guncelleme"]}
    mother["ad"] = "Local desktop edit"
    _, saved = app.api_hayvan_kayit_gonder(animal_id, mother, {animal_id})
    assert saved["ad"] == mother["ad"]
    print("Desktop preserved the mobile birth in a full profile write.")


if __name__ == "__main__":
    main()
