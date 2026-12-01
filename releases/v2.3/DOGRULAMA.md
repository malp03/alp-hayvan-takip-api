# v2.3 Paket Doğrulaması

- Windows ve API smoke testleri geçici yerel veritabanlarında geçti. Süt geçmişi ve raporları, senkron bütünlüğü ve sürüm politikası dahil.
- PyInstaller paketinde sürüm `2.3` ve süt ekranındaki **Rapor Al** komutu doğrulandı. Setup ve ZIP içindeki EXE, bağımsız v2.3 EXE ile birebir aynı.
- Android'de 65 test geçti. Release APK: `com.alpziraat.alp_ziraat_mobile`, `1.0.8+9`. İmza önceki dağıtım paketi `1.0.7+8` ile eşleşiyor.
- SHA-256 listesi dört dağıtım dosyasıyla, güncelleme manifesti APK'nın gerçek boyutu ve hash değeriyle eşleşiyor. Geçici API yeni manifesti eski Android sürümüne de sunuyor.

Canlı veritabanının uygulama tabloları dağıtım öncesi salt okunur olarak yedeklendi. Yedek ve yerel kullanıcı verileri dağıtım paketlerine dahil edilmedi.
