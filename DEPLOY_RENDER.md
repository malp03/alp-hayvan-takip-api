# Render Deploy

Bu proje icin online API deploy hedefi Render Web Service.

## Ayarlar

- Build Command: `pip install -r requirements-api.txt`
- Start Command: `uvicorn api:app --host 0.0.0.0 --port $PORT`
- Health Check Path: `/api/health`

## Environment Variables

Render servisinde su degiskenleri ayarla:

- `DATABASE_URL`: Supabase Transaction Pooler PostgreSQL URL
- `ALP_AUTH_SECRET`: Kullanici tokenlari icin guclu ve gizli anahtar
- `ALP_API_CORS_ORIGINS`: `*` simdilik yeterli; Android yayina cikinca daha daraltabiliriz.
- `SUPABASE_URL`: Supabase project URL. Fotograf Storage icin gerekli.
- `SUPABASE_SERVICE_ROLE_KEY`: Supabase service role key. Sadece Render secret olarak saklanmali.
- `ALP_PHOTO_BUCKET`: Fotograf bucket adi. Varsayilan: `animal-photos`
- `ALP_PHOTO_BUCKET_PUBLIC`: Fotograflar herkese acik URL ile servis edilsin mi. Canli kullanim icin `false` olmali.
- `ALP_PHOTO_SIGNED_URL_TTL_SECONDS`: Private fotograflar icin gecici goruntuleme linki suresi. Varsayilan `604800` (7 gun).
- `ALP_STORAGE_QUOTA_MB`: Storage kota takibi icin bilgi amacli limit. Supabase Free icin `1024`.
- `ALP_DB_QUOTA_MB`: Database kota takibi icin bilgi amacli limit. Supabase Free icin `500`.

Render sirlarini kaynak koda yazma veya GitHub'a gonderme. Render ortam degiskenlerini servisin kendi panelinde tut.

## Yerel Veritabani Yapilandirmasi

Yerel gelistirmede Windows kullanici/sistem ortaminda genel bir `DATABASE_URL` tanimlama.
`database.py` ile ayni klasorde `.env.example` dosyasindan bir `.env` olustur ve
`DATABASE_URL` degerini sadece bu dosyada tut. Dosya Git tarafindan yok sayilir;
GitHub'a, yedek/release paketlerine veya EXE'ye eklenmemelidir.

- Oncelik: surece ozel `DATABASE_URL`, modulun yanindaki `.env`, yerel SQLite.
- `.env` okuma mevcut calisma klasorunu veya ust klasorleri taramaz ve
  `os.environ` icine hicbir deger yazmaz. `api_deploy` ayri calistirilacaksa
  onun `database.py` dosyasinin yaninda ayri bir yerel `.env` gerekir.
- Paketlenmis masaustu uygulamasi ve `ALP_SMOKE_TEST=1` testleri `.env` okumaz.
- Render mevcut `DATABASE_URL` secret'ini kullanmaya devam eder; Windows'taki
  degiskenin kaldirilmasi Render'i etkilemez.
- Windows kullanici degiskenini kaldirdiktan sonra eski degeri devralmis IDE,
  Codex, terminal ve uygulamalari kapatip yeniden ac. Acik sureclerin ortami
  kendiliginden degismez.

## Private Fotograf Storage

Supabase Storage'da `animal-photos` adli bucket olustur. Canli kullanimda bucket `Private` olmali; public bucket kullanilacaksa sadece test icin `ALP_PHOTO_BUCKET_PUBLIC=true` ayarla. Bucket adi farkli olacaksa Render'da `ALP_PHOTO_BUCKET` ayni ada ayarlanmali.

API yeni hayvan fotograflarini once kucultulmus base64 olarak alabilir; Storage ayarlari varsa otomatik olarak bucket'a yukler ve veritabaninda kalici public URL yerine `foto_paths` saklar. API cevap verirken oturumlu istek icin gecici `foto_urls` signed URL'leri uretir. Storage ayarlari yoksa eski `foto_datas` alanlariyla calismaya devam eder.

Android icin daha verimli yol `POST /api/hayvanlar/{hayvan_ref}/fotograflar` multipart endpoint'idir. Bu endpoint kamera/galeri dosyalarini dogrudan alir, Storage aktifse private path'e cevirir ve cevapta gecici goruntuleme URL'si dondurur. Hayvan veya fotograf silindiginde Storage'daki ilgili dosyalar da temizlenir.

## Render Cold Start

Render Free servisleri uykuya gecebilir. GitHub Actions icindeki `Render Keepalive` workflow'u `/api/health` adresini 10 dakikada bir pingler. `ALP_API_URL` secret'i tanimliysa onu, tanimli degilse canli Render API adresini kullanir. Workflow basarisiz olursa hata gizlenmez ve Actions ekraninda gorunur.

## Bakim ve Minimum Surum

Bu ayarlar varsayilan olarak kapali. Yeni Windows ve Android paketleri dagitilip
dogrulanmadan minimum surum veya eski istemci engelini acma.

- `ALP_MAINTENANCE_MODE=1`: Uygulama API islemlerini durdurur. `ALP_MAINTENANCE_MESSAGE` istege bagli aciklamadir. Bitince modu `0` yap.
- `ALP_MIN_WINDOWS_VERSION`: Windows'un en dusuk kabul edilen surumu. Ornek: `2.3`.
- `ALP_MIN_ANDROID_BUILD`: Android'in en dusuk kabul edilen APK `versionCode` degeri. Ornek: `9`; gorunen `1.0.8` surum adi degil.
- `ALP_BLOCK_LEGACY_CLIENTS=1`: Bir minimum surum tanimliyken surum bildirmeyen eski istemcileri de reddeder.

`/api/health` ve `/api/client-policy` erisilebilir kalir. Kisitlama verileri,
oturumlari veya cihazdaki senkron kuyrugunu silmez. Istemci ilk kez sunucuya
ulasana kadar yeni bir kisitlamayi bilemez; sunucuya ulasan islemlerde API kurali uygular.
Kisitlamayi kaldirmak icin ilgili ortam ayarini bosalt ve servisin yeni ayarla
calistigini dogrula. Bakim modu sirasinda API yedegi de durur; bakimdan once
guncel yedegi al. Servis tokeni yapilandirilmamissa yedekleme is akisi Windows
uyumlu protokol surumu `2.5` bildirir; Windows minimumu ileride artarsa GitHub
Actions degiskeni `ALP_BACKUP_WINDOWS_PROTOCOL_VERSION` degerini de guncelle.
Minimumlari acmadan once yeni is akisiyla yedek alindigini dogrula.

Servis tokeniyle zamanlanmis yedegi ve bagimsiz hedefi ayarlamak icin
[`SERVER_BACKUPS.md`](SERVER_BACKUPS.md) dosyasina bak. API belgeleri varsayilan
olarak kapalidir; sadece gelistirme ortaminda `ALP_ENABLE_API_DOCS=1` ile ac.
Test sifirlama ve temizlik sadece depolama baglantisi olmayan, acikca
etkinlestirilmis yerel SQLite test ortaminda calisir.

## Android Uygulama Ici Guncelleme

1. Bir onceki dagitilan APK'yi ve yeni imzali APK'yi hazirla. Versiyon adi ayri,
   Android `versionCode` degeri bir oncekinden buyuk olmali. Paket adi ve
   imzalayan sertifika ayni kalmali; farkliysa kullanicidan uygulamayi kaldirmasini isteme.
2. `tools/android_update_manifest.ps1 -Apk <yeni-apk> -PreviousApk <dagitilan-apk> -ReleaseTag <etiket>`
   komutu paket, imza ve surumu kontrol eder; APK yuklemez ve JSON uretir.
3. APK'yi JSON'daki dosya adiyla herkese acik `malp03/alp-hayvan-takip-api`
   reposunda **var olan masaustu release'ine ek dosya** olarak yukle. Android
   icin ayni repoda ayri bir `Latest` release acma; masaustu guncelleyicisi de bu
   repoyu izliyor. Mobil kaynak reposuna veya GitHub anahtarina cihazdan erisim gerekmez.
4. JSON'u Render'da `ALP_ANDROID_UPDATE` olarak ayarla. Bu ayar bosken uygulama
   ici guncelleme gosterilmez. `/api/android-update` bakim ve zorunlu guncelleme
   sirasinda da acik kalir, APK'yi kendi uzerinden aktarmadan adresini bildirir.
5. APK'nin oturum acmadan indirildigini ve bir test cihazinda eski uygulamanin
   uzerine kurulabildigini dogrula. **Bundan sonra** Android minimum surumunu ac.
   Bu ozelligi hic almamis cihazlar ilk gecisi mevcut APK uzerine elle kurar.

Android kurulumu kullanici onayi ister. Sorun cikarsa minimum Android surumunu
ve gerekiyorsa yeni APK manifestini kaldir; mevcut uygulamayi silme. Eski APK'ya
donmek yerine ayni imzayla daha yuksek `versionCode` kullanan duzeltme paketi hazirla.

## Yedekleme

Online verinin geri donusu icin iki yedek katmani kullan:

- PostgreSQL/Supabase otomatik yedekleri
- `tools/server_backup.py` ile gunluk `/api/yedek` JSON yedegi

Detayli kurulum icin `SERVER_BACKUPS.md` dosyasina bak.

## Android Hazirligi

Android uygulamasi ayni API'yi kullanacak. Endpointler, offline senkron kurali ve yerel tablo onerileri `ANDROID_API_CONTRACT.md` dosyasinda tutuluyor.
