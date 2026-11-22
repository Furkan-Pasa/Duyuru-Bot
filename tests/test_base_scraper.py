"""scrapers/base_scraper.py testleri: yeniden deneme mantığı, charset ve yardımcılar."""

import gzip
import hashlib
import io
import socket
import unittest
from unittest.mock import PropertyMock, patch

import requests
import urllib3
from bs4 import BeautifulSoup

import tests.support  # noqa: F401
import bot_config
from scrapers.base_scraper import BaseScraper


class ConcreteScraper(BaseScraper):
    def parse_announcements(self, soup):
        return []

    def fetch_announcement_content(self, url):
        return None


class TrackingStream(io.BytesIO):
    """Stream okuma ve kapatma davranışını doğrulamak için yardımcı akış."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.read_called = False
        self.was_closed = False
        self.released = False

    def read(self, size=-1):
        self.read_called = True
        return super().read(size)

    def release_conn(self):
        self.released = True

    def close(self):
        self.was_closed = True
        super().close()


def make_response(status_code: int, content_type: str = 'text/html; charset=utf-8'):
    result = requests.Response()
    result.status_code = status_code
    result._content = b'<html></html>'
    if content_type:
        result.headers['Content-Type'] = content_type
    return result


class TestBaseScraper(unittest.TestCase):
    def setUp(self):
        self._patches = [
            patch.object(bot_config, 'MAX_RETRIES', 3),
            patch.object(bot_config, 'RETRY_DELAY', 0),
            patch.object(bot_config, 'REQUEST_DELAY_MS', 0),
            patch('scrapers.base_scraper.socket.getaddrinfo', side_effect=socket.gaierror('offline test')),
        ]
        for p in self._patches:
            p.start()
        self.scraper = ConcreteScraper('https://example.test', 'Test')

    def tearDown(self):
        self.scraper.close()
        for p in reversed(self._patches):
            p.stop()

    def _stub_get(self, outcomes):
        calls = []

        def get(url, **kwargs):
            calls.append(url)
            outcome = outcomes[min(len(calls), len(outcomes)) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        self.scraper.session.get = get
        return calls

    def test_client_errors_are_not_retried(self):
        for status in (400, 401, 403, 404, 410):
            with self.subTest(status=status):
                calls = self._stub_get([make_response(status)])
                with self.assertRaises(requests.exceptions.HTTPError):
                    self.scraper._fetch_url('https://example.test/x')
                self.assertEqual(len(calls), 1)

    def test_temporary_http_errors_are_retried_until_limit(self):
        for status in (429, 500, 502, 503):
            with self.subTest(status=status):
                calls = self._stub_get([make_response(status)])
                with self.assertRaisesRegex(Exception, 'deneme sonrası'):
                    self.scraper._fetch_url('https://example.test/x')
                self.assertEqual(len(calls), 3)

    def test_network_errors_are_retried_until_limit(self):
        for error in (
            requests.exceptions.Timeout('zaman aşımı'),
            requests.exceptions.ConnectionError('bağlantı koptu'),
        ):
            with self.subTest(error=type(error).__name__):
                calls = self._stub_get([error])
                with self.assertRaisesRegex(Exception, 'deneme sonrası'):
                    self.scraper._fetch_url('https://example.test/x')
                self.assertEqual(len(calls), 3)

    def test_recovers_after_temporary_failure(self):
        calls = self._stub_get([make_response(500), make_response(200)])

        result = self.scraper._fetch_url('https://example.test/x')

        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(calls), 2)

    def test_unexpected_errors_are_not_retried(self):
        calls = self._stub_get([ValueError('beklenmeyen')])
        with self.assertRaises(ValueError):
            self.scraper._fetch_url('https://example.test/x')
        self.assertEqual(len(calls), 1)

    def test_charset_header_skips_apparent_encoding_detection(self):
        resp_with_charset = make_response(200, 'text/html; charset=utf-8')
        self._stub_get([resp_with_charset])
        with patch.object(requests.Response, 'apparent_encoding', new_callable=PropertyMock) as mock_apparent:
            self.scraper._fetch_url('https://example.test/x')
            mock_apparent.assert_not_called()

        resp_without_charset = make_response(200, 'text/html')
        resp_without_charset.encoding = None
        self._stub_get([resp_without_charset])
        result = self.scraper._fetch_url('https://example.test/x')
        self.assertIsNotNone(result.encoding)

    def test_clean_text_collapses_whitespace(self):
        self.assertEqual(self.scraper._clean_text('  a \n\t b   c '), 'a b c')
        self.assertEqual(self.scraper._clean_text(''), '')
        self.assertEqual(self.scraper._clean_text(None), '')

    def test_generate_id_from_url_uses_last_segment(self):
        for url, expected in (
            ('/bilgisayar/Icerik/Duyuru_1', 'Duyuru_1'),
            ('/bilgisayar/Icerik/Duyuru_1/', 'Duyuru_1'),
            ('Duyuru_2', 'Duyuru_2'),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.scraper._generate_id_from_url(url), expected)


    def test_sanitize_url_encodes_turkish_characters_and_spaces_without_double_encoding(self):
        calls = self._stub_get([make_response(200), make_response(200)])

        raw_url = 'https://www.bilecik.edu.tr/muhendislik/Icerik/Mezun_izleme_ve_Değerlendirme Anketi?q=ğüşıöç İĞ'
        self.scraper._fetch_url(raw_url)
        encoded = calls[0]
        self.assertEqual(
            encoded,
            'https://www.bilecik.edu.tr/muhendislik/Icerik/Mezun_izleme_ve_De%C4%9Ferlendirme%20Anketi?q=%C4%9F%C3%BC%C5%9F%C4%B1%C3%B6%C3%A7%20%C4%B0%C4%9E',
        )

        # Zaten yüzde-kodlanmış URL tekrar kodlanmamalı
        self.scraper._fetch_url(encoded)
        self.assertEqual(calls[1], encoded)

    def test_non_html_response_closes_stream_and_skips_body_and_encoding(self):
        stream = TrackingStream(b'%PDF-1.4 binary')
        resp = requests.Response()
        resp.status_code = 200
        resp.headers['Content-Type'] = 'application/pdf'
        resp.raw = stream

        seen_stream = []

        def fake_get(url, **kwargs):
            seen_stream.append(kwargs.get('stream'))
            return resp

        self.scraper.session.get = fake_get
        with patch.object(requests.Response, 'apparent_encoding', new_callable=PropertyMock) as mock_apparent:
            result = self.scraper._fetch_url('https://example.test/dosya')

        self.assertIs(result, resp)
        self.assertEqual(seen_stream, [True])
        self.assertTrue(stream.was_closed)
        self.assertFalse(stream.read_called)
        mock_apparent.assert_not_called()

    def test_oversized_html_by_content_length_raises_and_closes(self):
        stream = TrackingStream(b'<html></html>')
        resp = requests.Response()
        resp.status_code = 200
        resp.headers['Content-Type'] = 'text/html; charset=utf-8'
        resp.headers['Content-Length'] = str(BaseScraper.MAX_HTML_BYTES + 1)
        resp.raw = stream

        calls = self._stub_get([resp])
        with self.assertRaises(ValueError):
            self.scraper._fetch_url('https://example.test/big')

        self.assertEqual(len(calls), 1)
        self.assertTrue(stream.was_closed)
        self.assertFalse(stream.read_called)

    def test_oversized_streamed_html_without_content_length_raises_and_closes(self):
        stream = TrackingStream(b'a' * 100)
        resp = requests.Response()
        resp.status_code = 200
        resp.headers['Content-Type'] = 'text/html; charset=utf-8'
        resp.raw = stream

        calls = self._stub_get([resp])
        with patch.object(BaseScraper, 'MAX_HTML_BYTES', 64):
            with self.assertRaises(ValueError):
                self.scraper._fetch_url('https://example.test/big-stream')

        self.assertEqual(len(calls), 1)
        self.assertTrue(stream.was_closed)

    def test_streamed_html_response_reads_body_and_detects_encoding(self):
        html_text = '<html><body><p>Bilecik Şeyh Edebali Üniversitesi Duyuruları ve Öğrenci İşleri Bildirimi</p></body></html>'
        stream = TrackingStream(html_text.encode('utf-8'))
        resp = requests.Response()
        resp.status_code = 200
        resp.headers['Content-Type'] = 'text/html'
        resp.raw = stream

        self._stub_get([resp])
        result = self.scraper._fetch_url('https://example.test/tr')

        self.assertTrue(stream.read_called)
        self.assertTrue(stream.released)
        self.assertEqual(result.text, html_text)

    def test_fetch_page_rejects_non_html_response(self):
        self._stub_get([make_response(200, 'application/pdf')])
        with self.assertRaises(ValueError):
            self.scraper.fetch_page()

    def test_normalize_content_hashes_inline_data_uri(self):
        data_a = 'data:image/png;base64,AAAA'
        data_b = 'data:image/png;base64,BBBB'
        html = (
            f'<div><p>Metin</p><img src="{data_a}"/><img src="foto.png"/></div>'
        )
        soup = BeautifulSoup(html, 'lxml').find('div')
        normalized = self.scraper._normalize_content(soup, base_url='https://example.test/duyuru/1')

        digest_a = hashlib.sha256(data_a.encode('utf-8')).hexdigest()
        digest_b = hashlib.sha256(data_b.encode('utf-8')).hexdigest()
        self.assertEqual(
            normalized,
            f'Metin\nmedia:data:{digest_a}\nmedia:https://example.test/duyuru/foto.png',
        )
        self.assertNotIn(data_a, normalized)
        self.assertNotEqual(digest_a, digest_b)

    def test_is_html_response_rejects_ooxml_svg_and_non_html_xml(self):
        for non_html in (
            'application/pdf',
            'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'application/vnd.openxmlformats-officedocument.presentationml.presentation',
            'image/svg+xml',
            'application/octet-stream; name="rapor.xml"',
        ):
            with self.subTest(content_type=non_html):
                self.assertFalse(BaseScraper._is_html_response(make_response(200, non_html)))

        for html_type in (
            'text/html; charset=utf-8',
            'application/xhtml+xml',
            'text/plain',
            'text/xml',
            'application/xml',
        ):
            with self.subTest(content_type=html_type):
                self.assertTrue(BaseScraper._is_html_response(make_response(200, html_type)))

    def test_chunked_encoding_error_is_retried_until_recovery_and_limit(self):
        calls = self._stub_get([
            requests.exceptions.ChunkedEncodingError('gövde kesildi'),
            make_response(200),
        ])
        result = self.scraper._fetch_url('https://example.test/x')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(calls), 2)

        calls = self._stub_get([requests.exceptions.ChunkedEncodingError('gövde kesildi')])
        with self.assertRaisesRegex(Exception, 'deneme sonrası'):
            self.scraper._fetch_url('https://example.test/x')
        self.assertEqual(len(calls), 3)

    def test_http_error_closes_stream(self):
        stream = TrackingStream(b'not found')
        resp = requests.Response()
        resp.status_code = 404
        resp.headers['Content-Type'] = 'text/html; charset=utf-8'
        resp.raw = stream

        self._stub_get([resp])
        with self.assertRaises(requests.exceptions.HTTPError):
            self.scraper._fetch_url('https://example.test/missing')

        self.assertTrue(stream.was_closed)

    def test_manual_redirect_follows_location_without_reading_3xx_body(self):
        redirect_stream = TrackingStream(b'redirect payload that must not be read')
        redirect_resp = requests.Response()
        redirect_resp.status_code = 302
        redirect_resp.headers['Location'] = '/hedef.html'
        redirect_resp.raw = redirect_stream

        target_resp = make_response(200, 'text/html; charset=utf-8')
        target_resp._content = b'<p>hedef</p>'

        seen_kwargs = []

        def fake_get(url, **kwargs):
            seen_kwargs.append((url, kwargs.get('allow_redirects')))
            return redirect_resp if len(seen_kwargs) == 1 else target_resp

        self.scraper.session.get = fake_get
        result = self.scraper._fetch_url('https://example.test/ilk')

        self.assertEqual(
            seen_kwargs,
            [
                ('https://example.test/ilk', False),
                ('https://example.test/hedef.html', False),
            ],
        )
        self.assertFalse(redirect_stream.read_called)
        self.assertTrue(redirect_stream.was_closed)
        self.assertEqual(result.text, '<p>hedef</p>')

    def test_too_many_redirects_raises_without_retry(self):
        def make_loop_redirect(url, **kwargs):
            r = requests.Response()
            r.status_code = 302
            r.headers['Location'] = '/dongu'
            r.raw = TrackingStream(b'')
            return r

        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            return make_loop_redirect(url)

        self.scraper.session.get = fake_get
        with self.assertRaises(requests.exceptions.TooManyRedirects):
            self.scraper._fetch_url('https://example.test/dongu')

        self.assertEqual(len(calls), BaseScraper.MAX_REDIRECTS + 1)

    def test_ssrf_blocks_private_literals_localhost_dns_and_redirects(self):
        for bad_url in (
            'http://127.0.0.1/admin',
            'http://169.254.169.254/latest/meta-data/',
            'http://[::1]/admin',
            'http://[::ffff:127.0.0.1]/admin',
            'http://localhost/admin',
            'http://svc.internal/api',
        ):
            with self.subTest(url=bad_url):
                calls = self._stub_get([make_response(200)])
                with self.assertRaises(ValueError):
                    self.scraper._fetch_url(bad_url)
                self.assertEqual(calls, [])

        calls = self._stub_get([make_response(200)])
        with patch('scrapers.base_scraper.socket.getaddrinfo', return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('10.0.0.5', 0))]):
            with self.assertRaises(ValueError):
                self.scraper._fetch_url('https://evil.example/a')
        self.assertEqual(calls, [])

        redirect_resp = requests.Response()
        redirect_resp.status_code = 302
        redirect_resp.headers['Location'] = 'http://169.254.169.254/latest/meta-data/'
        redirect_resp.raw = TrackingStream(b'')
        calls = self._stub_get([redirect_resp])
        with self.assertRaises(ValueError):
            self.scraper._fetch_url('https://example.test/out')
        self.assertEqual(len(calls), 1)

    def test_invalid_content_length_and_prepopulated_oversized_content(self):
        resp = make_response(200, 'text/html; charset=utf-8')
        resp.headers['Content-Length'] = 'not-a-number'
        resp._content = b'<p>ok</p>'
        self._stub_get([resp])
        self.assertEqual(self.scraper._fetch_url('https://example.test/x').text, '<p>ok</p>')

        big_resp = make_response(200, 'text/html; charset=utf-8')
        big_resp._content = b'a' * 100
        self._stub_get([big_resp])
        with patch.object(BaseScraper, 'MAX_HTML_BYTES', 50):
            with self.assertRaises(ValueError):
                self.scraper._fetch_url('https://example.test/big-content')

    def test_real_urllib3_gzip_stream_decompresses_and_enforces_byte_limit(self):
        html_text = '<html><body><p>Sıkıştırılmış Türkçe İçerik ŞĞÜİÖÇ</p></body></html>'
        compressed_ok = gzip.compress(html_text.encode('utf-8'))
        resp_ok = requests.Response()
        resp_ok.status_code = 200
        resp_ok.headers['Content-Type'] = 'text/html; charset=utf-8'
        resp_ok.raw = urllib3.HTTPResponse(
            body=io.BytesIO(compressed_ok),
            headers={'Content-Encoding': 'gzip', 'Content-Type': 'text/html; charset=utf-8'},
            status=200,
            preload_content=False,
            decode_content=False,
        )

        self._stub_get([resp_ok])
        result = self.scraper._fetch_url('https://example.test/gz')
        self.assertEqual(result.text, html_text)

        compressed_bomb = gzip.compress(b'A' * 2048)
        resp_bomb = requests.Response()
        resp_bomb.status_code = 200
        resp_bomb.headers['Content-Type'] = 'text/html; charset=utf-8'
        resp_bomb.raw = urllib3.HTTPResponse(
            body=io.BytesIO(compressed_bomb),
            headers={'Content-Encoding': 'gzip', 'Content-Type': 'text/html; charset=utf-8'},
            status=200,
            preload_content=False,
            decode_content=False,
        )

        calls = self._stub_get([resp_bomb])
        with patch.object(BaseScraper, 'MAX_HTML_BYTES', 256):
            with self.assertRaises(ValueError):
                self.scraper._fetch_url('https://example.test/bomb')
        self.assertEqual(len(calls), 1)

    def test_ssrf_blocks_backslash_differential_userinfo_legacy_ipv4_and_nat64_ipv6(self):
        bypass_urls = (
            'http://127.0.0.1:8080\\@8.8.8.8/',
            'http://169.254.169.254\\/latest/meta-data/',
            'http://user@example.test/',
            'http://2130706433/',
            'http://0x7f000001/',
            'http://0177.0.0.1/',
            'http://127.1/',
            'http://0/',
            'http://[64:ff9b::127.0.0.1]/',
            'http://[::127.0.0.1]/',
            'http://[::ffff:0:127.0.0.1]/',
        )
        for bad_url in bypass_urls:
            with self.subTest(url=bad_url):
                calls = self._stub_get([make_response(200)])
                with self.assertRaises(ValueError):
                    self.scraper._fetch_url(bad_url)
                self.assertEqual(calls, [])

    def test_redirect_decodes_raw_utf8_turkish_location_header(self):
        raw_utf8_as_latin1 = '/duyuru/Sınav'.encode('utf-8').decode('latin-1')
        redirect_resp = requests.Response()
        redirect_resp.status_code = 302
        redirect_resp.headers['Location'] = raw_utf8_as_latin1
        redirect_resp.raw = TrackingStream(b'')

        target_resp = make_response(200, 'text/html; charset=utf-8')
        target_resp._content = b'<p>ok</p>'

        calls = self._stub_get([redirect_resp, target_resp])
        result = self.scraper._fetch_url('https://example.test/ilk')

        self.assertEqual(result.text, '<p>ok</p>')
        self.assertEqual(calls[1], 'https://example.test/duyuru/S%C4%B1nav')

    def test_redirect_without_or_whitespace_location_raises_immediately(self):
        for headers in ({}, {'Location': '   '}):
            with self.subTest(headers=headers):
                r = requests.Response()
                r.status_code = 302
                r.headers.update(headers)
                r.raw = TrackingStream(b'redirect body')
                calls = self._stub_get([r])
                with self.assertRaises(ValueError):
                    self.scraper._fetch_url('https://example.test/broken-redirect')
                self.assertEqual(len(calls), 1)
                self.assertTrue(r.raw.was_closed)


if __name__ == '__main__':
    unittest.main()
