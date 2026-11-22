"""core/telegram_bot.py testleri: mesaj formatlama, RetryAfter ve yönetici bildirimleri."""

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter, TelegramError

import tests.support  # noqa: F401
import bot_config
from core import telegram_bot as telegram_module
from core.telegram_bot import (
    MAX_RETRY_AFTER_SECONDS,
    MAX_TELEGRAM_MESSAGE_LENGTH,
    SEND_ANNOUNCEMENT_TIMEOUT,
    TelegramNotifier,
    send_admin_alert,
    send_to_telegram,
)


class TestTelegramBot(unittest.TestCase):
    def setUp(self):
        with patch('core.telegram_bot.Bot'):
            self.notifier = TelegramNotifier()
        self.notifier.bot.send_message = AsyncMock()

    # ------------------------------------------------------- Mesaj formatlama

    def test_format_message_converts_iso_date_and_escapes_html(self):
        msg = self.notifier._format_message(
            site_name='BŞEÜ & <Test>',
            announcement={
                'id': '1',
                'title': 'Sınav <1> & "2"',
                'url': "https://example.test/a'b",
                'date': '2026-01-20',
            },
            message_type='new',
        )

        self.assertIn('🔔 <b>Yeni Duyuru - BŞEÜ &amp; &lt;Test&gt;</b>', msg)
        self.assertIn('<b>Sınav &lt;1&gt; &amp; &quot;2&quot;</b>', msg)
        self.assertIn('📅 <i>20.01.2026</i>', msg)
        self.assertIn("href='https://example.test/a%27b'", msg)

    def test_format_message_uses_update_header_and_keeps_non_iso_date(self):
        msg = self.notifier._format_message(
            site_name='Site',
            announcement={'id': '1', 'title': 'Başlık', 'url': '', 'date': 'yakında'},
            message_type='update',
        )

        self.assertIn('🔄 <b>Duyuru Güncellendi - Site</b>', msg)
        self.assertIn('📅 <i>yakında</i>', msg)

    # ------------------------------------------------------------ RetryAfter

    def test_retry_after_short_wait_sleeps_and_retries(self):
        self.notifier.bot.send_message.side_effect = [RetryAfter(3), None]

        with patch('core.telegram_bot.asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
            ok = asyncio.run(
                self.notifier.send_announcement('-100', 'Site', {'id': '1', 'title': 'T', 'url': '', 'date': ''})
            )

        self.assertTrue(ok)
        mock_sleep.assert_awaited_once_with(4.0)
        self.assertEqual(self.notifier.bot.send_message.await_count, 2)

    def test_retry_after_long_wait_returns_false_without_sleeping(self):
        self.notifier.bot.send_message.side_effect = RetryAfter(45)

        with patch('core.telegram_bot.asyncio.sleep', new_callable=AsyncMock) as mock_sleep:
            ok = asyncio.run(
                self.notifier.send_announcement('-100', 'Site', {'id': '1', 'title': 'T', 'url': '', 'date': ''})
            )

        self.assertFalse(ok)
        mock_sleep.assert_not_called()
        self.assertEqual(self.notifier.bot.send_message.await_count, 1)

    def test_retry_after_returns_false_when_second_attempt_fails(self):
        self.notifier.bot.send_message.side_effect = [RetryAfter(1), TelegramError('hata')]

        with patch('core.telegram_bot.asyncio.sleep', new_callable=AsyncMock):
            ok = asyncio.run(
                self.notifier.send_announcement('-100', 'Site', {'id': '1', 'title': 'T', 'url': '', 'date': ''})
            )

        self.assertFalse(ok)
        self.assertEqual(self.notifier.bot.send_message.await_count, 2)

    # ------------------------------------------------------- Yönetici bildirimi

    def test_send_admin_message_skips_when_not_configured(self):
        with patch.object(bot_config, 'ADMIN_CHAT_ID', None):
            self.assertFalse(asyncio.run(self.notifier.send_admin_message('uyarı')))
            self.assertFalse(send_admin_alert('uyarı'))
        self.notifier.bot.send_message.assert_not_called()

    def test_send_admin_message_sends_escaped_alert(self):
        with patch.object(bot_config, 'ADMIN_CHAT_ID', '99999'):
            ok = asyncio.run(self.notifier.send_admin_message('Site <A> çöktü'))

        self.assertTrue(ok)
        kwargs = self.notifier.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs['chat_id'], '99999')
        self.assertIn('Site &lt;A&gt; çöktü', kwargs['text'])

    def test_format_message_escapes_url_html_entities_and_quotes(self):
        msg = self.notifier._format_message(
            site_name='Site',
            announcement={
                'id': '1',
                'title': 'Duyuru',
                'url': 'https://example.test/duyuru?id=1&copy=2&x="<y>\'z',
                'date': '2026-01-20',
            },
            message_type='new',
        )

        self.assertIn(
            "href='https://example.test/duyuru?id=1&amp;copy=2&amp;x=%22&lt;y&gt;%27z'",
            msg,
        )

    def test_format_message_truncates_overlong_title_within_telegram_limit(self):
        msg = self.notifier._format_message(
            site_name='Site',
            announcement={
                'id': '1',
                'title': 'Başlık & <> ' * 600,
                'url': 'https://example.test/1',
                'date': '2026-01-20',
            },
            message_type='new',
        )

        self.assertLessEqual(len(msg), MAX_TELEGRAM_MESSAGE_LENGTH)
        self.assertIn('...</b>', msg)
        self.assertIn("href='https://example.test/1'", msg)

    def test_send_admin_message_truncates_overlong_text_within_telegram_limit(self):
        with patch.object(bot_config, 'ADMIN_CHAT_ID', '99999'):
            ok = asyncio.run(self.notifier.send_admin_message('Hata <> & ' * 600))

        self.assertTrue(ok)
        text = self.notifier.bot.send_message.await_args.kwargs['text']
        self.assertLessEqual(len(text), MAX_TELEGRAM_MESSAGE_LENGTH)
        self.assertTrue(text.endswith('...'))

    def test_send_announcement_timeout_exceeds_retry_after_window(self):
        self.assertGreaterEqual(SEND_ANNOUNCEMENT_TIMEOUT, MAX_RETRY_AFTER_SECONDS + 30)

    def test_format_message_bounds_overlong_date_and_site_name_within_limit(self):
        msg = self.notifier._format_message(
            site_name='Site & <> ' * 80,
            announcement={
                'id': '1',
                'title': 'Duyuru',
                'url': 'https://example.test/1',
                'date': 'tarih & <> ' * 500,
            },
            message_type='new',
        )

        self.assertLessEqual(len(msg), MAX_TELEGRAM_MESSAGE_LENGTH)

    def test_format_message_drops_unsafe_schemes_and_encodes_spaces_in_url(self):
        for bad_url in ('tg://resolve?domain=duyuru', 'javascript:alert(1)', 'http://', 'mailto:a@b.c'):
            with self.subTest(url=bad_url):
                msg = self.notifier._format_message(
                    site_name='Site',
                    announcement={'id': '1', 'title': 'T', 'url': bad_url, 'date': ''},
                    message_type='new',
                )
                self.assertNotIn('<a href=', msg)

        msg_spaces = self.notifier._format_message(
            site_name='Site',
            announcement={'id': '1', 'title': 'T', 'url': 'https://example.test/Sınav Dosyası.pdf', 'date': ''},
            message_type='new',
        )
        self.assertIn("href='https://example.test/Sınav%20Dosyası.pdf'", msg_spaces)

    def test_format_message_drops_overlong_url_when_template_overflows(self):
        msg = self.notifier._format_message(
            site_name='Site',
            announcement={
                'id': '1',
                'title': 'Kısa Başlık',
                'url': 'https://example.test/' + ('a' * 4200),
                'date': '2026-01-20',
            },
            message_type='new',
        )

        self.assertLessEqual(len(msg), MAX_TELEGRAM_MESSAGE_LENGTH)
        self.assertNotIn('Duyuruyu Aç', msg)

    def test_send_to_telegram_passes_announcement_timeout(self):
        dummy_notifier = self.notifier
        dummy_notifier.send_announcement = lambda *args, **kwargs: 'coro-placeholder'
        with (
            patch.object(telegram_module, '_notifier', dummy_notifier),
            patch.object(telegram_module, '_loop', object()),
            patch.object(telegram_module._loop_ready, 'is_set', return_value=True),
            patch.object(telegram_module, '_submit_coroutine', return_value=True) as mock_submit,
        ):
            ok = send_to_telegram('-100', 'Site', {'id': '1', 'title': 'T', 'url': '', 'date': ''}, 'new')

        self.assertTrue(ok)
        self.assertEqual(mock_submit.call_args.kwargs['timeout'], SEND_ANNOUNCEMENT_TIMEOUT)

    def test_format_message_preserves_min_title_space_before_keeping_huge_url(self):
        msg = self.notifier._format_message(
            site_name='Site',
            announcement={
                'id': '1',
                'title': 'Çok önemli sınav duyurusu metni burada korunmalı',
                'url': 'https://example.test/' + ('a' * 3950),
                'date': '2026-01-20',
            },
            message_type='new',
        )

        self.assertLessEqual(len(msg), MAX_TELEGRAM_MESSAGE_LENGTH)
        self.assertIn('Çok önemli sınav duyurusu metni burada korunmalı', msg)
        self.assertNotIn('Duyuruyu Aç', msg)

    def test_format_message_rejects_url_control_chars_and_non_string_date(self):
        for bad_url in ('https://ex\nample.com/a', 'https://example.com/a\x00b', 'https://example.com/\tb'):
            with self.subTest(url=bad_url):
                msg = self.notifier._format_message(
                    site_name='Site',
                    announcement={'id': '1', 'title': 'T', 'url': bad_url, 'date': ''},
                    message_type='new',
                )
                self.assertNotIn('<a href=', msg)

        self.assertEqual(self.notifier._format_date(20260120), '20.01.2026')
        self.assertEqual(self.notifier._format_date(12345), '12345')


if __name__ == '__main__':
    unittest.main()
