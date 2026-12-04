import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from smoke_api import ROOT, free_port, wait_for_health
from smoke_sync_integrity import app_fixture, desktop


POLICY_KEYS = (
    "ALP_MAINTENANCE_MODE", "ALP_MAINTENANCE_MESSAGE",
    "ALP_MIN_WINDOWS_VERSION", "ALP_MIN_ANDROID_BUILD", "ALP_BLOCK_LEGACY_CLIENTS",
    "ALP_ANDROID_UPDATE",
    "ALP_BACKUP_SUPABASE_URL", "ALP_BACKUP_SUPABASE_KEY",
    "ALP_ALLOW_TEST_RESET", "ALP_ENABLE_API_DOCS",
)


@contextmanager
def start_api(settings):
    with tempfile.TemporaryDirectory(prefix="alp_policy_") as tmp:
        env = {k: v for k, v in os.environ.items() if k not in POLICY_KEYS and not k.startswith("SUPABASE_")}
        env.update({
            "APPDATA": tmp, "ALP_SMOKE_TEST": "1",
            "DATABASE_URL": "sqlite:///" + (Path(tmp) / "policy.db").as_posix(),
            "ALP_AUTH_SECRET": "test-policy-key-long-enough-for-isolated-tests",
            "ALP_BOOTSTRAP_ADMIN_USERNAME": "policy-admin",
            "ALP_BOOTSTRAP_ADMIN_PASSWORD": "PolicySmokeOnly1234",
        })
        env.update(settings)
        port = free_port()
        base_url = f"http://127.0.0.1:{port}"
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "api:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            wait_for_health(proc, base_url)
            yield base_url
        finally:
            proc.terminate()
            proc.communicate(timeout=10)


def request(base_url, path, code, *, platform=None, version=None, method="GET"):
    headers = {}
    if platform is not None:
        headers["X-ALP-Platform"] = platform
    if version is not None:
        headers["X-ALP-Version"] = version
    req = urllib.request.Request(base_url + path, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            status, body = response.status, json.load(response)
    except urllib.error.HTTPError as error:
        status, body = error.code, json.load(error)
    assert status == code, (method, path, status, body)
    return body


def check_maintenance():
    with start_api({"ALP_MAINTENANCE_MODE": "1", "ALP_MAINTENANCE_MESSAGE": "Test pause"}) as url:
        assert request(url, "/api/health", 200)["status"] == "ok"
        assert request(url, "/api/client-policy", 200)["code"] == "maintenance"
        assert request(url, "/api/android-update", 200) == {"update": None}
        assert request(url, "/api/auth/login", 423, method="POST")["detail"]["message"] == "Test pause"
        assert request(url, "/api/hayvanlar/A", 423, method="DELETE")["detail"]["code"] == "maintenance"
        desktop_app = app_fixture()
        desktop_app.api_url = url
        desktop_app.bekleyen_senkron_upsert("A", desktop_app.hayvanlar["A"])
        before = desktop_app.bekleyen_senkron["upserts"].copy()
        try:
            desktop_app.api_uyandir(maksimum_bekleme=1)
        except desktop.IstemciKisitlamasi as error:
            assert error.status == 423
        else:
            raise AssertionError("Desktop did not enter maintenance.")
        assert desktop_app.api_baglanti_durumu == "maintenance" and not desktop_app.api_cevrimdisi
        assert not desktop_app.bekleyen_senkron_gonder(sessiz=True)
        assert not desktop_app.veri_kaydet("A", hata_mesaji_goster=False)
        assert desktop_app.bekleyen_senkron["upserts"] == before


def check_versions():
    settings = {
        "ALP_MIN_WINDOWS_VERSION": "2.2.0", "ALP_MIN_ANDROID_BUILD": "9",
        "ALP_BLOCK_LEGACY_CLIENTS": "true",
    }
    manifest = {
        "version": "1.0.8", "build": 9, "size": 10, "sha256": "0" * 64,
        "url": ("https://github.com/malp03/alp-hayvan-takip-api/releases/download/"
                "v2.3/ALP_Ziraat_Suru_Takip_Mobil_v1.0.8.apk"),
    }
    with start_api({**settings, "ALP_ANDROID_UPDATE": json.dumps(manifest)}) as url:
        assert request(url, "/api/hayvanlar", 426)["detail"]["code"] == "update_required"
        assert request(url, "/api/auth/login", 426, platform="android", version="8", method="POST")[
            "detail"]["minimum_build"] == 9
        assert request(url, "/api/android-update", 200, platform="android", version="8")["update"] == manifest
        assert request(url, "/api/hayvanlar", 426, platform="android", version="x")["detail"]["code"] == "update_required"
        request(url, "/api/hayvanlar", 401, platform="android", version="9")
        request(url, "/api/hayvanlar", 426, platform="windows", version="2.1.99")
        request(url, "/api/hayvanlar", 401, platform="windows", version="2.2")
        assert request(url, "/api/health", 200)["client_policy"]["code"] == "update_required"
        assert request(url, "/api/client-policy", 200, platform="windows", version="2.10")["code"] == "ok"
        desktop_app = app_fixture()
        desktop_app.api_url = url
        # The real desktop HTTP client must send its platform and version.
        assert desktop_app.api_uyandir(maksimum_bekleme=1)
        with tempfile.TemporaryDirectory(prefix="alp_api_backup_policy_") as tmp:
            env = {**os.environ, "ALP_API_URL": url,
                   "ALP_BACKUP_USERNAME": "policy-admin", "ALP_BACKUP_PASSWORD": "PolicySmokeOnly1234",
                   "ALP_BACKUP_WINDOWS_PROTOCOL_VERSION": "2.3", "ALP_BACKUP_DIR": tmp}
            subprocess.run([sys.executable, str(ROOT / "tools" / "server_backup.py")],
                           cwd=ROOT, env=env, check=True, capture_output=True, timeout=20)
            assert len(list(Path(tmp).glob("alp_online_yedek_*.json"))) == 1
    bad_manifest = {**manifest, "url": "https://example.com/ALP_Ziraat_Suru_Takip_Mobil.apk"}
    with start_api({"ALP_ANDROID_UPDATE": json.dumps(bad_manifest)}) as url:
        assert request(url, "/api/android-update", 200)["update"] is None


if __name__ == "__main__":
    check_maintenance()
    check_versions()
    print("Client policy HTTP smoke passed: maintenance, legacy clients, platform minimums and desktop queue preservation.")
