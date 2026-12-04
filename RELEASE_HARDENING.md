# Guvenlik duzeltmeleri ve dagitim sirasi

1. Temiz kaynak checkout'unda masaustu/API smoke testlerini ve yerel API
   ile mobil entegrasyon testlerini calistir. Ozellikle
   `tools/smoke_database_config.py` ve `tools/smoke_safety_controls.py`
   gonderilecek kaynaklara dahil edilmeli.
2. [Android yayin imzasini](ANDROID_RELEASE_SIGNING.md) mevcut APK'nin
   sertifikasiyla dogrula. Ayni anahtarla imzalanmis gecis APK'sinin sahadaki
   surum uzerine kurulabildigini dene. Eski uygulamayi kaldirmayin.
3. [Tam yedek ve geri yukleme provasini](SERVER_BACKUPS.md) ayri bir ortamda
   tamamla. Zamanlanmis servisi ve bagimsiz depo hedefini dogrula.
4. Ilk olarak API'yi yayinla. Uretimde test sifirlama/temizlik kapali kalir.
   API yeni giris-deneme tablosunu olusturur. Eski kupeler, saatler ve
   dogumlar toplu olarak degistirilmez. Mevcut kupe cakismalari bulunursa
   kayitlari birlestirmeden ayri bir veri kontrolu yap.
5. Sonra Windows/Android paketlerini yayinla ve manifesti guncelle.
   Eski Android istemcileri yeni APK'yi zorunlu saydigindan, gecis surumunun
   imzasi ve kurulumu iki kez dogrulanmali. Yeni istemcilerde minimum surumu
   ancak acil zorunlulukta artir; normal surumler bildirim olarak kalir.

Bu belgeyi uygularken canli ciftlikte deneme kaydi olusturma veya silme.
Yuk kontrolu icin sentetik test ortamiyla calis.
