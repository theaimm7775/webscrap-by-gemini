# Web Scrap

Android के लिए वेब scraper और archiver। सारा काम फ़ोन के अंदर होता है: कोई बाहरी server, Kaggle या laptop नहीं चाहिए।

## बनावट

| हिस्सा | किससे बना है |
|---|---|
| Scraping engine | आपका WebData Studio वाला Python engine, APK के अंदर Python 3.13 (Chaquopy) पर |
| Interface | HTML/CSS/JS, app के अंदर WebView में। Python को सीधे call करता है, बीच में कोई server नहीं |
| Browser से scraping | Android System WebView (Chromium), बिना screen दिखाए |
| Download के तरीके | OkHttp, cURL (अगर build में आ सका), requests, browser |
| Proxy / tunnel | sing-box, wireproxy, Tor (सब APK के अंदर) |

## Phone पर install करना

1. GitHub पर इस repository का **Releases** page खोलें।
2. सबसे नई `WebScrap-…-arm64.apk` download करके खोलें।
3. Android पूछे तो "इस source से install की अनुमति" दें।
4. पहली बार खोलने पर Settings → Background में notification की अनुमति दें और battery restriction हटाएँ, ताकि लंबे काम बीच में बंद न हों (iQOO के phones में यह ज़रूरी है)।

## क्या-क्या है

- **Crawl** — पूरी website को Markdown, text और data में सेव करना।
- **Deep scan** — page, link, file, sitemap, feed, web archive और certificate logs से पते ढूँढना।
- **Story extractor** — सूची वाले pages से कहानियाँ/articles निकालना; JSONL, JSON, CSV, Parquet, TXT, HTML और ZIP में export।
- **Inspect** — एक page का Markdown, sitemap, पूरे page का screenshot या PDF।
- **Library** — सेव की हुई files देखना, share करना, ZIP बनाना।
- **Hugging Face** — Settings → Storage में token डालें; files आपकी private dataset में sync होती हैं और चाहें तो phone से हटाकर जगह खाली कर सकते हैं।
- **Links only** — Story extractor में इस option से सिर्फ़ list pages और उनके links निकलते हैं; आखिरी page पर काम रुक जाता है। बाद में "Now extract these stories" से कहानियाँ निकाल सकते हैं।
- **Stop / Force stop** — Stop पर चल रहा काम और उसके browser pages तुरंत बंद होते हैं। Settings के सबसे नीचे "Force stop and close app" है।
- **Settings** — theme (System / Light / Dark / AMOLED), रंग, text size, engine, speed, output, storage, notification, privacy, logs।

## Proxy और VPN

| Provider | कैसे चलता है |
|---|---|
| HTTP / SOCKS5 proxy (अपना) | एक साथ कई lines import हो सकती हैं |
| Auto-Proxy (free public proxy) | free proxies अक्सर धीमे या बंद होते हैं |
| Cloudflare WARP | app खुद free profile बनाता है |
| WireGuard / ProtonVPN `.conf` | अपनी config import करें |
| Tor | app के अंदर, देश चुनने के साथ |
| Tailscale | प्रयोगात्मक; auth key और exit node चाहिए |
| VPN Gate | सिर्फ़ सूची और `.ovpn` export (OpenVPN app में खोलें) |

Tunnel सिर्फ़ Web Scrap के अपने traffic पर लगता है, पूरे phone पर नहीं। आपने जो VPN/proxy चालू किया है, वह आपके Disconnect करने तक चालू माना जाता है: app बंद होकर खुले या connection टूटे तो वह दोबारा जुड़ता है, और तब तक requests रुकी रहती हैं (60 second बाद काम रुक जाता है) ताकि कुछ भी आपके अपने IP से न जाए। Proxy, tunnel और Hugging Face sync को अपने phone और account के साथ एक बार खुद जाँच लें।

## Speed और parallel

- **कई browsers।** Android 9+ पर हर extra browser एक अलग process है, जिसका अपना Chromium renderer होता है, इसलिए pages सच में साथ-साथ बनते हैं। सीमा phone की RAM से तय होती है: 8 GB पर 5 browsers × 12 pages (एक साथ अधिकतम 48), 6 GB पर 3 × 8 (अधिकतम 20), उससे कम पर 2 × 3 (अधिकतम 6)। RAM कम पड़ने लगे तो हर browser एक-एक page पर आ जाता है।
- **Fast Grab** (Tools) — URLs paste करें, browsers × pages और mode चुनें, और सारे pages का HTML एक ZIP में `manifest.csv` के साथ लें। काम पूरा होने पर सारे browsers बंद हो जाते हैं।
  - `fast`: सिर्फ़ download, कोई browser नहीं (सबसे तेज़)।
  - `auto`: पहले download; page script से बनता हो तभी browser में खोलता है।
  - `browser`: हर page browser में पूरा बनता है।
  - Command line भी है: `grab 5x10 fast site.com/a site.com/b`, `stop`, `close`, `status`, `help`।
- **Speed test** (Fast Grab के अंदर) — आपके phone पर अलग-अलग settings नापता है और सबसे अच्छी setting लगा सकता है।
- List pages आगे के page पहले से खोलकर पढ़े जाते हैं और कहानियाँ उसी समय download होती हैं।
- Settings → Performance: parallel downloads (64 तक), browsers (5 तक) × tabs, और एक site के requests के बीच delay। Delay default में 0 है; site रोकने लगे या robots.txt delay माँगे तो app खुद धीमा हो जाता है।
- **अलग IP:** कई proxy save करें, एक connect करें और "Spread parallel downloads" चालू करें; तब हर browser अलग proxy से निकल सकता है।
- App का समय website के जवाब और internet की speed से कम नहीं हो सकता।

## Data मिटाना और backup

Settings के "Delete data" में आप चुन सकते हैं कि Hugging Face token और encryption key रखनी है या नहीं, और मिटाने से पहले पूरा encrypted backup HF पर डालना है या नहीं। Backup की हर file upload होकर HF पर दिखने के बाद ही phone का data मिटता है। "Restore" सबसे नया पूरा backup वापस लाता है। Token, key और proxy/VPN passwords backup में नहीं जाते।

## Encryption

Hugging Face पर कोई भी file बिना encrypt हुए नहीं जाती। Settings → Storage में अपनी key डालें (8 या उससे ज़्यादा अक्षर; app खुद key नहीं बनाता)। File का content AES-256-GCM से और file/folder के नाम AES-256-SIV से encrypt होते हैं; key scrypt से बनती है और phone के keystore से सुरक्षित रहती है।

- Key खो गई तो HF पर पड़ा data कोई नहीं पढ़ सकता, आप भी नहीं।
- दूसरे phone पर वही key **और वही dataset नाम** चाहिए।
- पुराने versions की बिना encrypt वाली files जस की तस रहती हैं, और delete करने पर भी dataset की history में रह सकती हैं। पूरी तरह हटाने के लिए Hugging Face पर वह dataset delete करें।

## Website block करे तो

App एक ही visitor की तरह पेश आता है:

1. **पहले homepage, फिर आपका page।** `site.com/page/22` माँगने पर app पहले `site.com` खोलता है, ताकि cookies बन जाएँ।
2. **एक ही cookie store।** Browser, OkHttp और बाकी तरीके एक ही cookies इस्तेमाल करते हैं, और app बंद होने पर भी वे बनी रहती हैं।
3. **Phone की असली browser पहचान** भेजी जाती है, desktop की नहीं।
4. **Browser session।** साधारण download मना हो, तो app उसी site का एक page WebView में खुला रखता है और बाकी pages उसके अंदर से parallel download करता है।
5. **"Just a moment…" जैसी जाँच** के पूरा होने का इंतज़ार करता है (कितने second, यह Settings → Bot checks में; 0 से 60)।
6. **Open site।** CAPTCHA या login माँगने वाली site पर "Open site" button आता है। Settings → Bot checks में "Let me handle checks" चालू हो तो काम रुककर 10 मिनट तक आपका इंतज़ार करता है और Done दबाते ही आगे बढ़ता है; बंद हो तो वह page छोड़ दिया जाता है।
7. **robots.txt** का पालन चालू रहता है। Site अगर व्यस्त visitor को किसी मना किए गए page पर भेजे, तो app थोड़ा रुककर असली page दोबारा माँगता है। इसे सिर्फ़ अपनी site या मालिक की अनुमति वाली site के लिए बंद करें।

App CAPTCHA खुद हल नहीं करता। कोई भी तरीका हर website पर काम करने की गारंटी नहीं दे सकता; कुछ sites IP address (खासकर free proxy या VPN) के आधार पर मना करती हैं। Cookies मिटाने के लिए Settings → Privacy → "Forget site sessions and cookies"।

## Desktop version से फ़र्क

- पूरे phone के लिए system VPN (TUN) नहीं है।
- Cloudflare quick tunnel हटाया गया है, क्योंकि अब कोई server ही नहीं है।
- बाहरी command-line scanners (katana, gau) नहीं हैं; app का अपना scanner काम करता है।
- cURL client (`curl_cffi`) APK में शामिल है, पर phone पर अभी जाँचा नहीं गया (emulator के लिए इसका build उपलब्ध नहीं है)। इसलिए "Automatic" में OkHttp चलता है; cURL को Settings → Scraping engine में खुद चुनें।

## Build और जाँच (GitHub Actions)

हर push पर `.github/workflows/build.yml` तीन काम करता है:

1. **Engine and interface tests** — Python tests, phone के आकार वाले browser में पूरा interface, और sing-box configs की जाँच।
2. **Build the APK** — arm64 APK बनाकर Release में डालता है।
3. **Run the app on an Android emulator** — app को Android पर चलाता है: interface, HTTP और browser scraping, कई browser processes, screenshot/PDF, crawl, proxy binaries, और speed के माप (report की `BENCH` वाली lines)। WARP और Tor का नतीजा सिर्फ़ report होता है। Screenshots और report `device-test-results` में मिलते हैं।

अपने computer पर (Android SDK और NDK, JDK 21, Python 3.13, Go, Gradle 8.14 के साथ):

```bash
bash scripts/fetch_binaries.sh arm64-v8a
gradle :app:assembleRelease            # -PwithCurl=true से cURL client भी
python tests/test_engine.py
```

## सुरक्षा

- Hugging Face token, proxy password और VPN keys Android Keystore से encrypt होकर phone में ही रहते हैं; repository में कभी नहीं जाते।
- `app/sideload.keystore` (password `android`) जान-बूझकर repository में रखी है, ताकि हर नया build पुराने app के ऊपर install हो जाए। **Repository private रखें।** Play Store पर डालना हो तो नई, गुप्त key बनानी होगी।

## ज़िम्मेदारी से इस्तेमाल

वही content download करें जिसकी आपको अनुमति है। Website के नियम, robots.txt और copyright का ध्यान रखें।
