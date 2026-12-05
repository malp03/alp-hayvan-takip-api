# Android yayin imzasi

Dagitilan APK ile ayni imza anahtari kullanilmalidir. Yeni ve alakasiz bir
anahtar olusturmak sahadaki APK'larin uzerine kurulum saglamaz.

- Mevcut dagitim anahtarini dogrula ve Git disinda sifreli, yetkisi sinirli
  bir konumda yedekle. Anahtar ve parolayi ayri sakla.
- Mobil projenin gitignore kapsamindaki `android/key.properties` dosyasinda
  `storeFile`, `storePassword`, `keyAlias`, `keyPassword` ayarla.
  Eski APK'nin sertifikasi dogrulanmadan release dagitma. Debug derleme
  kendi ayariyla calismaya devam eder; release otomatik debug anahtarina dusmez.
- Yerel dosya kullanilmiyorsa imza ayarlarini yalnizca derleme surecinin
  `ALP_ANDROID_KEYSTORE`, `ALP_ANDROID_STORE_PASSWORD`, `ALP_ANDROID_KEY_ALIAS`
  ve `ALP_ANDROID_KEY_PASSWORD` ortam degiskenleriyle ver. Iki ayar yontemi
  birlestirilmez.
- `tools/android_update_manifest.ps1` ile onceki APK'ya karsi sertifika,
  paket ve build kontrolu yap. Normal manifest yeni Android istemcilerinde
  istege baglidir. Acil zorunlu guncellemede ayri minimum surumu kullan.
  Onceki istemciler yeni manifesti hala zorunlu saydigindan ilk gecis
  surumunun uzerine kurulumunu manifest yayinindan once dogrula.
- Evrensel APK eski istemciler ve bilinmeyen mimari icin yedek secenektir.
  Ayni paket adi, build, surum ve imzayla uretilmis mimari APK'larini
  `flutter build apk --release --split-per-abi` ile uret ve `-AbiApks` ile
  manifest aracina ver. Mobil Gradle ayari Flutter'in mimariye ozel build
  numarasi eklemesini gecersiz kilar. Manifest araci APK'nin gercek build
  numarasini, mimarisini ve imzasini denetler. Evrensel ve uygun mimari
  APK'larinin her ikisi de yayinlanmadan canli manifesti degistirme.
