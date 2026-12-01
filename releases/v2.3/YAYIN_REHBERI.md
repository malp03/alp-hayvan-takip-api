# v2.3 Yayın Rehberi

- Windows etiketi ve release başlığı: `v2.3`, **ALP Ziraat Sürü Takip v2.3**
- Android: `1.0.8+9`. Mobil kaynak reposuna istersen `v1.0.8` etiketi ver; cihazların indireceği APK aşağıdaki tek herkese açık release'e eklenir.
- Paket dizini: `C:\Program Files (x86)\alp\hayvantakip\build1.6son\dist\release_v2.3`

## 1. Kaynağı Gönder

`malp03/alp-hayvan-takip-api` reposuna, klasörleri koruyarak:

| Konum | Değişen dosyalar |
|---|---|
| Ana klasör | `alp_ziraat_hayvan_takip.py`, `alp_ziraat_ciftlik_ekranlari.py`, `alp_ziraat_export.py`, `alp_ziraat_is_kurallari.py`, `api.py`, `models.py`, `database.py`, `DEPLOY_RENDER.md` |
| `api_deploy/` | `api.py`, `models.py`, `database.py`, `alp_ziraat_is_kurallari.py` |
| `installer/` | `make_installer.ps1` |
| `tools/` | `run_smoke_tests.py`, `smoke_ui.py`, `smoke_api.py`, `smoke_breeding_rules.py`, `smoke_sync_integrity.py`, `smoke_workflow_regressions.py`, `smoke_render_resilience.py`, `smoke_client_policy.py`, `server_backup.py`, `android_update_manifest.ps1` |
| `.github/workflows/` | `daily-api-backup.yml` |

`schemas.py` GitHub `main` ile aynı. `releases/v2.3/` içindeki metinler kaynakta sürüm kaydı olarak tutulabilir. Windows kaynak klasörü bir Git çalışma kopyası değilse, dosyaları güncel bir repo klonuna taşı.

Android kaynak reposunda PowerShell:

```powershell
Set-Location 'C:\Users\mehme\Desktop\alp_ziraat_mobile'
git status --short
git add -u -- pubspec.yaml android/app/src/main lib test
git add -- lib/src/core/android_updater.dart lib/src/features/farm_records/milk_report_exporter.dart lib/src/features/update/android_update_panel.dart test/android_updater_test.dart test/auth_contract_integration_test.dart test/milk_report_exporter_test.dart
git diff --cached --check
git diff --cached --name-only
git commit -m "Prepare Android 1.0.8 and in-app APK updates"
git push origin HEAD
```

EXE, ZIP ve APK'yı kaynak commit'ine ekleme. `.env`, veritabanı, müşteri yedeği, oturum ve imzalama anahtarları hiçbir Git yüklemesine dahil edilmemeli.

## 2. Render ve Release

1. Supabase veritabanı ve gerekiyorsa Storage yedeğini doğrula, güncel API yedeğini al. API'yi Render'a dağıtırken bakım, minimum sürüm, eski istemci engeli ve APK bildirimi başlangıçta kapalı kalsın. Deploy yeni bir silme geçmişi tablosu ekler; mevcut kayıtları silen bir şema değişikliği yoktur.
2. `/api/health`, `/api/client-policy` ve `/api/android-update` yanıtlarını kontrol et. Yeni yedekleme iş akışının çalıştığını doğrula.
3. Herkese açık API reposunda `v2.3` release'i aç. Başlık ve açıklama için `RELEASE_NOTES.md` dosyasını kullan. En son yayın olarak işaretle; mobil için aynı açık repoda ayrıca bir Latest yayın oluşturma.
4. Release Assets alanına `ALP_Ziraat_Suru_Takip_Setup.exe`, `ALP_Ziraat_Suru_Takip_Kurulum.zip`, `ALP_Ziraat_Suru_Takip.exe`, `ALP_Ziraat_Suru_Takip_Mobil_v1.0.8_9.apk` ve `SHA256SUMS.txt` ekle. Setup ve APK adını değiştirme.
5. APK bağlantısının oturum açmadan indirildiğini doğrula. Paket dizinindeki `ANDROID_UPDATE_MANIFEST.json` içeriğini tek satır olarak Render'da `ALP_ANDROID_UPDATE` değerine gir. JSON bir release asset'i veya secret değildir; kullanıcıya dağıtılmaz.
6. Bir test cihazında mevcut APK'nın üzerine kur; açık hesap ve bekleyen işlemleri kontrol et. Windows'ta önceki sürümden güncellemeyi ayrıca dene. Ancak bundan sonra istenirse `ALP_MIN_WINDOWS_VERSION=2.3`, `ALP_MIN_ANDROID_BUILD=9` ve başlık göndermeyen eski uygulamaları durdurmak için `ALP_BLOCK_LEGACY_CLIENTS=1` ayarla.

**Sorun çıkarsa:** Önce minimum sürüm ve eski istemci engelini kaldır; manifest yanlışsa `ALP_ANDROID_UPDATE` değerini temizle. Gerekirse Render'da önceki çalışan deploy'a dön. Kullanıcılara uygulamayı kaldırmalarını veya yerel verileri silmelerini söyleme; Android düzeltmesini aynı imza ve daha yüksek yapı numarasıyla dağıt. Canlı veri yedeğini sırf uygulama sürümünü geri almak için geri yükleme.
