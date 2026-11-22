# scrapers/base_scraper.py
"""
Tüm scraper'lar için soyut (abstract) temel sınıf.

Bu sınıf, tüm scraper'lar için ortak olan şu işlevleri sağlar:
- `requests.Session` yönetimi (performans ve ortak header'lar için).
- `fetch_page`: Sayfayı `requests` ile çekme, 'retry' (yeniden deneme) mantığı.
- `scrape`: Ana orkestrasyon metodu (fetch -> parse).
- `_clean_text`, `_normalize_content`, `_generate_id_from_url` gibi yardımcı metotlar.

Bu sınıftan miras alan (inherit eden) her alt sınıf,
iki metodu @abstractmethod gereği EZMEK (override) zorundadır:
1. `parse_announcements`: Sayfa listesini (soup) alıp duyuru listesi döndürür.
2. `fetch_announcement_content`: Tek bir duyuru URL'ine gidip normalize edilmiş içerik metnini döndürür.
"""

import hashlib
import ipaddress
import socket
import time
import requests
from bs4 import BeautifulSoup
from typing import List, Dict, Optional
from abc import ABC, abstractmethod  # Soyut sınıf için
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url as urllib3_parse_url

import bot_config
from core.logger import log_info, log_error, log_debug, log_scraper_error, log_scraper_success, log_warning


class BaseScraper(ABC):
    DIRECT_FILE_EXTENSIONS = (
        '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx',
        '.odt', '.ods', '.odp', '.zip', '.rar', '.7z',
        '.jpg', '.jpeg', '.png', '.gif', '.webp', '.svg', '.mp4', '.mp3',
    )
    MAX_HTML_BYTES = 5 * 1024 * 1024  # 5 MB
    MAX_REDIRECTS = 5
    REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
    HTML_CONTENT_TYPES = frozenset({
        'text/html', 'application/xhtml+xml', 'text/plain', 'text/xml', 'application/xml',
    })
    _BLOCKED_IPV6_NETWORKS = (
        ipaddress.IPv6Network('64:ff9b::/96'),
        ipaddress.IPv6Network('64:ff9b:1::/48'),
        ipaddress.IPv6Network('::/96'),
        ipaddress.IPv6Network('::ffff:0:0:0/96'),
    )
    """
    Soyut temel scraper sınıfı.
    (Yukarıdaki modül docstring'ini inceleyin)
    """

    def __init__(self, url: str, name: str):
        """
        Scraper'ı başlatır ve HTTP session'ı oluşturur.

        Args:
            url (str): Scrape edilecek ana liste URL'si.
            name (str): Scraper adı (loglama ve DB için).
        """
        self.url = url
        self.name = name
        # HTTP oturumunu (session) başlat
        self.session = self._create_session()
        log_debug(f"🔧 {self.name} scraper hazırlandı")

    def _create_session(self) -> requests.Session:
        """
        Ortak header'ları (User-Agent vb.) olan bir 'requests.Session' oluşturur.

        Session kullanmak, TCP bağlantılarını yeniden kullanarak
        performansı artırır (HTTP Keep-Alive).
        """
        session = requests.Session()

        # Standart tarayıcı gibi görün (bot engeline takılmamak için)
        session.headers.update({
            "User-Agent": bot_config.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        })

        return session

    @staticmethod
    def _close_response(response: object) -> None:
        """Açık HTTP yanıtını (bağlantı akışı varsa) güvenli şekilde kapatır."""
        if getattr(response, "raw", None) is not None or getattr(response, "_content_consumed", False):
            close_fn = getattr(response, "close", None)
            if callable(close_fn):
                close_fn()

    def _read_limited_content(self, response: requests.Response) -> None:
        """HTML yanıt gövdesini `MAX_HTML_BYTES` sınırını aşmayacak şekilde okur."""
        content_length = response.headers.get("Content-Length") if response.headers else None
        if content_length is not None:
            try:
                declared_length = int(content_length)
            except (TypeError, ValueError):
                declared_length = None
            if declared_length is not None and declared_length > self.MAX_HTML_BYTES:
                raise ValueError(
                    f"HTML yanıt boyutu üst sınırı aşıyor ({declared_length} > {self.MAX_HTML_BYTES} bayt)"
                )

        raw_content = getattr(response, "_content", None)
        if raw_content is False:
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                total += len(chunk)
                if total > self.MAX_HTML_BYTES:
                    raise ValueError(
                        f"HTML yanıt boyutu üst sınırı aşıyor (>{self.MAX_HTML_BYTES} bayt)"
                    )
                chunks.append(chunk)
            response._content = b"".join(chunks)
            response._content_consumed = True
        elif isinstance(raw_content, (bytes, bytearray)) and len(raw_content) > self.MAX_HTML_BYTES:
            raise ValueError(
                f"HTML yanıt boyutu üst sınırı aşıyor ({len(raw_content)} > {self.MAX_HTML_BYTES} bayt)"
            )

    def _fetch_url(self, url: str) -> requests.Response:
        """
        Yeniden deneme (retry), yönlendirme ve SSRF koruması içeren HTTP GET yardımcısı.

        Tüm HTTP istekleri bu metodu kullanır. `bot_config`'deki
        'MAX_RETRIES' ve 'RETRY_DELAY' ayarlarına göre geçici hatalarda
        (Timeout, ConnectionError, ChunkedEncodingError, 5xx, 429) yeniden dener.
        Kalıcı 4xx istemci hatalarında (429 hariç) yeniden denemeden hata fırlatır.
        Yönlendirmeler her adımda hedef URL ve HTML dışı yanıtlar için gövde
        indirilmeden güvenli biçimde takip edilir.

        Args:
            url: Çekilecek URL.

        Returns:
            requests.Response: Başarılı HTTP yanıtı (HTML ise encoding düzeltilmiş).

        Raises:
            Exception: Max retry aşıldığında veya yeniden denenemez hata durumunda.
        """
        request_url = self._sanitize_url(url)
        retries = 0

        while retries < bot_config.MAX_RETRIES:
            try:
                current_url = request_url
                redirects = 0

                while True:
                    if not self._is_public_url(current_url):
                        raise ValueError(f"İzin verilmeyen hedef adresi: {current_url}")

                    # İstekler arası güvenlik gecikmesi
                    time.sleep(bot_config.REQUEST_DELAY_MS / 1000.0)

                    self._validate_request_url(current_url)

                    response = self.session.get(
                        current_url,
                        timeout=bot_config.REQUEST_TIMEOUT,
                        stream=True,
                        allow_redirects=False,
                    )
                    redirect_target = None
                    try:
                        if response.status_code in self.REDIRECT_STATUS_CODES:
                            headers = getattr(response, "headers", None)
                            raw_location = headers.get("Location") if headers else None
                            decoded_location = self._decode_redirect_location(raw_location)
                            if not decoded_location:
                                raise ValueError(
                                    f"Yönlendirme yanıtında geçerli Location başlığı yok "
                                    f"({response.status_code}): {current_url}"
                                )
                            redirects += 1
                            if redirects > self.MAX_REDIRECTS:
                                raise requests.exceptions.TooManyRedirects(
                                    f"Azami yönlendirme sınırı ({self.MAX_REDIRECTS}) aşıldı: {url}"
                                )
                            redirect_target = self._sanitize_url(urljoin(current_url, decoded_location))
                        else:
                            # HTTP 4xx veya 5xx hata kodları için kontrol
                            response.raise_for_status()

                            if isinstance(response, requests.Response) and not response.url:
                                response.url = current_url

                            if not self._is_html_response(response):
                                return response

                            self._read_limited_content(response)
                    finally:
                        self._close_response(response)

                    if redirect_target is not None:
                        current_url = redirect_target
                        continue

                    break

                # Sunucu Content-Type içinde charset bildirmediyse tahmini veya utf-8 kullan
                content_type = response.headers.get("Content-Type", "") if response.headers else ""
                if "charset" not in content_type.lower():
                    response.encoding = response.apparent_encoding or "utf-8"

                return response

            except requests.exceptions.HTTPError as e:
                # 4xx istemci hataları (429 Too Many Requests hariç) kalıcıdır
                status_code = e.response.status_code if e.response is not None else None
                if status_code and 400 <= status_code < 500 and status_code != 429:
                    log_warning(f"⚠️ [{self.name}] İstemci hatası ({status_code}). Yeniden denenmeyecek: {url}")
                    raise

                retries += 1
                log_warning(f"⚠️ [{self.name}] HTTP hatası ({status_code or e.__class__.__name__}). Retry {retries}/{bot_config.MAX_RETRIES}: {url}")
                if retries < bot_config.MAX_RETRIES:
                    time.sleep(bot_config.RETRY_DELAY)

            except (
                requests.exceptions.Timeout,
                requests.exceptions.ConnectionError,
                requests.exceptions.ChunkedEncodingError,
            ) as e:
                retries += 1
                log_warning(f"⚠️ [{self.name}] Bağlantı hatası ({e.__class__.__name__}). Retry {retries}/{bot_config.MAX_RETRIES}: {url}")
                if retries < bot_config.MAX_RETRIES:
                    time.sleep(bot_config.RETRY_DELAY)

            except Exception as e:
                # Diğer beklenmeyen hatalar
                log_error(f"❌ [{self.name}] Beklenmeyen HTTP hatası: {url}, hata: {e}", exc_info=True)
                raise

        # Yeniden deneme sayısı aşıldı
        raise Exception(f"{self.name}: {bot_config.MAX_RETRIES} deneme sonrası URL çekilemedi: {url}")

    def fetch_page(self) -> BeautifulSoup:
        """
        Ana duyuru listesi sayfasının HTML'ini çeker ve 'soup' döndürür.

        `_fetch_url` ile retry destekli olarak sayfayı çeker,
        ardından BeautifulSoup ile parse eder.

        Returns:
            BeautifulSoup: Parse edilmiş HTML nesnesi.

        Raises:
            Exception: HTTP hatası veya max_retries aşıldığında.
        """
        log_debug(f"🌐 [{self.name}] Sayfa çekiliyor... ({self.url})")

        response = self._fetch_url(self.url)
        if not self._is_html_response(response):
            content_type = response.headers.get("Content-Type", "") if response.headers else ""
            raise ValueError(f"Beklenmeyen içerik tipi: {content_type}")

        # lxml parser ile parse et (hızlı)
        soup = BeautifulSoup(response.text, "lxml")

        log_debug(f"✅ {self.name}: Sayfa başarıyla çekildi")
        return soup

    @abstractmethod
    def parse_announcements(self, soup: BeautifulSoup) -> List[Dict]:
        """
        [ZORUNLU] HTML (soup)'u parse ederek duyuru listesini döndürür.

        Bu metot, alt sınıflar tarafından mutlaka ezilmeli (override) ve
        o sitenin HTML yapısına göre yazılmalıdır.

        Args:
            soup: `fetch_page`'den gelen BeautifulSoup nesnesi.

        Returns:
            Duyuru sözlüklerinin listesi.
            Sözlük yapısı (contract) şöyle olmalı:
            [
                {
                    'id': 'benzersiz_duyuru_id',
                    'title': 'Duyuru başlığı',
                    'url': 'https://... (tam URL)',
                    'date': '2025-01-01' (ISO YYYY-MM-DD, opsiyonel)
                },
                ...
            ]
        """
        pass

    @abstractmethod
    def fetch_announcement_content(self, url: str) -> Optional[str]:
        """
        [ZORUNLU] Tek bir duyurunun URL'ine giderek içeriğini çeker.

        Bu metot, alt sınıflar tarafından mutlaka ezilmelidir.
        Döndürdüğü string, 'content_hash' oluşturmak ve saklamak için kullanılır;
        görünür metinle birlikte bağlantı ve medya adreslerini de içerecek
        şekilde normalize edilmiş olmalıdır.

        Args:
            url: Tek bir duyurunun tam URL'i.

        Returns:
            Optional[str]: Normalize edilmiş içerik metni.
                          Sayfa geldi ama içerik bulunamadıysa None döner.

        Raises:
            Exception: Sayfa çekilemezse (ağ/HTTP hatası) exception
                       FIRLATILMALIDIR, None döndürülmemelidir. Scheduler,
                       "içerik yok" ile "çekilemedi" durumlarını bu sayede ayırır.
        """
        pass

    def scrape(self) -> List[Dict]:
        """
        Ana scraping orkestrasyon metodu.

        Sırasıyla `fetch_page()` ve `parse_announcements()`'i çağırır.
        Tüm süreci yönetir ve duyuru listesini döndürür.
        Scheduler bu metodu çağırır.

        Returns:
            Duyuru listesi (veya hata durumunda boş liste).
        """
        try:
            # 1. Sayfayı çek (retry mantığı içerir)
            soup = self.fetch_page()

            # 2. Duyuruları parse et (alt sınıfın mantığı)
            announcements = self.parse_announcements(soup)

            log_scraper_success(self.name, len(announcements))
            return announcements

        except Exception as e:
            # fetch_page veya parse_announcements'dan gelen hatalar
            log_scraper_error(self.name, e)
            return []  # Hata durumunda boş liste döndür, scheduler devam etsin

    def _clean_text(self, text: str) -> str:
        """
        Yardımcı metot: Metni (genellikle başlıkları) temizler.
        Fazla boşlukları, satır başlarını vb. kaldırır.

        Args:
            text: Ham metin (örn: "\n\n   Başlık \r\n  ")

        Returns:
            Temizlenmiş metin (örn: "Başlık")
        """
        if not text:
            return ""

        # 'str.split()' tüm whitespace'leri (space, \n, \t, \r) ayırır,
        # ' '.join() ile tek boşlukla birleştirir.
        text = " ".join(text.split())
        return text.strip()

    def _normalize_content(self, element: Optional[BeautifulSoup], base_url: Optional[str] = None) -> Optional[str]:
        """
        Bir HTML içerik bloğundan normalize edilmiş metin ve bağlantı özeti üretir.

        Script/style etiketlerini temizler, metindeki fazla boşlukları sadeleştirir
        ve yalnız bağlantı URL'lerinin (ör. PDF dosyaları) değiştiği durumların da
        algılanabilmesi için `href` ve `src` adreslerini çıktıya ekler.

        Args:
            element: İçeriği barındıran BeautifulSoup öğesi.
            base_url: Göreceli linklerin çözümleneceği temel URL.

        Returns:
            Normalize edilmiş içerik string'i veya içerik boşsa None.
        """
        if element is None:
            return None

        for tag in element.find_all(['script', 'style']):
            tag.decompose()

        root_url = base_url or self.url
        parts: List[str] = []

        text = self._clean_text(element.get_text(" "))
        if text:
            parts.append(text)

        for anchor in element.find_all('a', href=True):
            href = anchor['href'].strip()
            if not href or href.startswith('#') or href.lower().startswith('javascript:'):
                continue
            parts.append(f"link:{urljoin(root_url, href)}")

        for media_tag in element.find_all(['img', 'iframe'], src=True):
            src = media_tag['src'].strip()
            if not src:
                continue
            if src.lower().startswith('data:'):
                digest = hashlib.sha256(src.encode('utf-8')).hexdigest()
                parts.append(f"media:data:{digest}")
            else:
                parts.append(f"media:{urljoin(root_url, src)}")

        return "\n".join(parts) if parts else None

    @classmethod
    def _is_direct_file_url(cls, url: str) -> bool:
        """URL path kısmı doğrudan bir belge, arşiv veya medya dosyasına işaret ediyorsa True döndürür."""
        path = urlsplit(url.strip()).path.lower().rstrip('/')
        return path.endswith(cls.DIRECT_FILE_EXTENSIONS)

    @classmethod
    def _is_html_response(cls, response: object) -> bool:
        """HTTP yanıtının medya tipi izinli HTML/XML/metin tiplerinden biriyse (veya başlık yoksa) True döndürür."""
        headers = getattr(response, 'headers', None)
        if not headers:
            return True
        content_type = (headers.get('Content-Type') or '').strip()
        if not content_type:
            return True
        media_type = content_type.split(';', 1)[0].strip().lower()
        return media_type in cls.HTML_CONTENT_TYPES

    @staticmethod
    def _decode_redirect_location(location: Optional[str]) -> str:
        """HTTP Location başlığındaki ham UTF-8 baytlarını mojibake olmadan çözer."""
        if not location:
            return ""
        text = str(location).strip()
        if not text:
            return ""
        try:
            return text.encode("latin-1").decode("utf-8").strip()
        except (UnicodeEncodeError, UnicodeDecodeError):
            return text

    @staticmethod
    def _parse_ip_literal(host: str):
        """IP adresini (standart ve eski IPv4 biçimleri dahil) ayrıştırır; değilse None döndürür."""
        try:
            return ipaddress.ip_address(host)
        except ValueError:
            pass
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None

    @classmethod
    def _is_public_ip(cls, ip_obj) -> bool:
        """IP adresinin genel (loopback, özel ağ, link-local, multicast ve gömülü önek dışı) olduğunu doğrular."""
        if isinstance(ip_obj, ipaddress.IPv6Address):
            mapped = getattr(ip_obj, 'ipv4_mapped', None)
            if mapped is not None:
                return mapped.is_global and not mapped.is_multicast
            if any(ip_obj in net for net in cls._BLOCKED_IPV6_NETWORKS):
                return False
        return ip_obj.is_global and not ip_obj.is_multicast

    @classmethod
    def _is_public_url(cls, url: str) -> bool:
        """URL'in http/https şemasına, ayrıştırıcı-uyumlu host'a ve genel hedef adresine sahip olduğunu kontrol eder."""
        cleaned = str(url).strip()
        if not cleaned or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            return False

        try:
            parts = urlsplit(cleaned)
            split_port = parts.port
            u3 = urllib3_parse_url(cleaned)
        except (ValueError, LocationParseError):
            return False

        scheme = parts.scheme.lower()
        if scheme not in ('http', 'https') or not parts.hostname:
            return False
        if '\\' in parts.netloc or '@' in parts.netloc:
            return False

        u3_scheme = (u3.scheme or '').lower()
        u3_host = (u3.host or '').strip('[]').lower()
        expected_host = parts.hostname.lower()
        try:
            idna_host = expected_host.encode('idna').decode('ascii').lower()
        except UnicodeError:
            idna_host = expected_host

        if u3_scheme != scheme or u3_host not in (expected_host, idna_host) or u3.port != split_port:
            return False

        lower_host = expected_host.rstrip('.')
        if not lower_host or lower_host == 'localhost' or lower_host.endswith(('.localhost', '.local', '.internal')):
            return False

        ip_obj = cls._parse_ip_literal(lower_host)
        if ip_obj is not None:
            return cls._is_public_ip(ip_obj)
        return True

    def _validate_request_url(self, url: str) -> None:
        """İstek gönderilmeden önce URL'i şema ve iç ağ (SSRF) kurallarına göre doğrular."""
        if not self._is_public_url(url):
            raise ValueError(f"İzin verilmeyen hedef adresi: {url}")

        hostname = urlsplit(url.strip()).hostname or ''
        lower_host = hostname.lower().rstrip('.')
        if self._parse_ip_literal(lower_host) is not None:
            return

        try:
            infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
        except socket.gaierror:
            return

        for info in infos:
            addr = info[4][0].split('%', 1)[0]
            try:
                ip_obj = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if not self._is_public_ip(ip_obj):
                raise ValueError(f"İzin verilmeyen iç ağ hedefi: {hostname}")

    @staticmethod
    def _sanitize_url(url: str) -> str:
        """URL'in path ve query kısımlarındaki ASCII dışı karakterleri ve boşlukları RFC 3986 uyumlu kodlar."""
        parts = urlsplit(url.strip())
        safe_path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        safe_query = quote(parts.query, safe="/%?:@!$&'()*+,;=-._~")
        return urlunsplit((parts.scheme, parts.netloc, safe_path, safe_query, parts.fragment))

    def _generate_id_from_url(self, url: str) -> str:
        """
        Yardımcı metot: URL'den basit bir ID üretmeye çalışır.

        Genellikle URL'nin son parçasını (/.../Icerik/12345) alır.
        Bu, ID'nin net olarak verilmediği siteler için bir 'fallback'tir.

        Args:
            url: Duyuru URL'i (göreceli veya tam olabilir).

        Returns:
            ID string (örn: "12345").
        """
        parts = url.rstrip("/").split("/")
        return parts[-1] if parts else url

    def close(self):
        """
        Scraper'a ait 'requests.Session'ı kapatır.
        Scheduler'ın 'shutdown' metodunda çağrılır.
        """
        if self.session:
            self.session.close()
            log_info(f"🔒 {self.name}: Session kapatıldı")
