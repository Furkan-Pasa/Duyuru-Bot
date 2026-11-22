"""bot_config.py testleri: yapılandırma kuralları ve doğrulama."""

import os
import tempfile
import unittest
from unittest.mock import patch

import tests.support  # noqa: F401
import bot_config
from tests.support import make_site


class TestConfig(unittest.TestCase):
    def test_current_config_is_valid(self):
        bot_config.validate_config()
        for site in bot_config.SITES:
            if site['enabled']:
                self.assertTrue(site['url'].startswith('https://www.'))

    def test_invalid_or_duplicate_site_key_raises(self):
        for bad_sites in (
            [{**make_site(), 'key': ''}],
            [{**make_site(), 'key': 'Site-A'}],
            [make_site('dup', 'A'), make_site('dup', 'B')],
        ):
            with patch.object(bot_config, 'SITES', bad_sites):
                with self.assertRaises(ValueError):
                    bot_config.validate_config()

    def test_missing_required_fields_on_enabled_site_raises(self):
        for field in ('url', 'name', 'scraper_path', 'telegram_channel_id'):
            bad = [{**make_site(), field: ''}]
            with patch.object(bot_config, 'SITES', bad):
                with self.assertRaises(ValueError):
                    bot_config.validate_config()

    def test_invalid_schedule_minutes_raises(self):
        for bad_minutes in ([], ['abc'], ['60'], ['-1'], [True], [False], [5.7]):
            bad = [{**make_site(), 'schedule_minutes': bad_minutes}]
            with patch.object(bot_config, 'SITES', bad):
                with self.assertRaises(ValueError):
                    bot_config.validate_config()

    def test_integer_schedule_minutes_are_valid(self):
        good = [{**make_site(), 'schedule_minutes': [5, 35]}]
        with patch.object(bot_config, 'SITES', good):
            bot_config.validate_config()

    def test_default_env_path_is_relative_to_config_file(self):
        expected = os.path.join(os.path.dirname(os.path.abspath(bot_config.__file__)), '.env')
        self.assertEqual(bot_config._DEFAULT_ENV_PATH, expected)

    def test_load_dotenv_fallback_handles_bom_export_quotes_and_comments(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, '.env')
            content = (
                '\ufeff'
                'export TEST_BOM_EXPORT="tok#1" # inline comment\n'
                'export # TEST_IGNORED_COMMENT=bad\n'
                'TEST_ESCAPED_QUOTES="hello \\"world\\""\n'
                'TEST_ESCAPED_HASH_COMMENT="val \\" # not a comment"\n'
                'TEST_UNQUOTED_VAL=-100123456 # kanal yorumu\n'
                "TEST_SINGLE_QUOTED='abc#def'\n"
                '=missing_key_ignored\n'
                '# full comment line\n'
            )
            with open(env_path, 'w', encoding='utf-8') as f:
                f.write(content)

            env_keys = (
                'TEST_BOM_EXPORT',
                '# TEST_IGNORED_COMMENT',
                'TEST_ESCAPED_QUOTES',
                'TEST_ESCAPED_HASH_COMMENT',
                'TEST_UNQUOTED_VAL',
                'TEST_SINGLE_QUOTED',
                '',
            )
            env_backup = {k: os.environ.pop(k, None) for k in env_keys}
            try:
                loaded = bot_config._load_dotenv_fallback(env_path)
                self.assertTrue(loaded)
                self.assertEqual(os.environ.get('TEST_BOM_EXPORT'), 'tok#1')
                self.assertNotIn('# TEST_IGNORED_COMMENT', os.environ)
                self.assertEqual(os.environ.get('TEST_ESCAPED_QUOTES'), 'hello "world"')
                self.assertEqual(os.environ.get('TEST_ESCAPED_HASH_COMMENT'), 'val " # not a comment')
                self.assertEqual(os.environ.get('TEST_UNQUOTED_VAL'), '-100123456')
                self.assertEqual(os.environ.get('TEST_SINGLE_QUOTED'), 'abc#def')
                self.assertNotIn('', os.environ)
            finally:
                for k, old in env_backup.items():
                    os.environ.pop(k, None)
                    if old is not None:
                        os.environ[k] = old

    def test_load_dotenv_reads_utf8_bom_first_key(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, '.env')
            with open(env_path, 'w', encoding='utf-8-sig') as f:
                f.write('TEST_BOM_FIRST_KEY="first-val"\n')

            old = os.environ.pop('TEST_BOM_FIRST_KEY', None)
            try:
                self.assertTrue(bot_config.load_dotenv(env_path, encoding='utf-8-sig'))
                self.assertEqual(os.environ.get('TEST_BOM_FIRST_KEY'), 'first-val')
            finally:
                os.environ.pop('TEST_BOM_FIRST_KEY', None)
                if old is not None:
                    os.environ['TEST_BOM_FIRST_KEY'] = old

    def test_disabled_site_skips_channel_and_schedule_checks(self):
        disabled = {**make_site(enabled=False), 'telegram_channel_id': None, 'schedule_minutes': []}
        with patch.object(bot_config, 'SITES', [disabled]):
            bot_config.validate_config()

    def test_limit_ordering_violations_raise(self):
        cases = [
            {'FIRST_RUN_SEND_LIMIT': 11, 'FIRST_RUN_FETCH_LIMIT': 10},
            {'FIRST_RUN_SEND_LIMIT': -1},
            {'NORMAL_RUN_UPDATE_CHECK_LIMIT': 0},
            {'NORMAL_RUN_UPDATE_CHECK_LIMIT': 11, 'NORMAL_RUN_TOTAL_CHECK_LIMIT': 10},
            {'NORMAL_RUN_TOTAL_CHECK_LIMIT': 11, 'FIRST_RUN_FETCH_LIMIT': 10},
            {'MAX_NOTIFY_ATTEMPTS': 0},
            {'ADMIN_ALERT_THRESHOLD': 0},
        ]
        for overrides in cases:
            with patch.multiple(bot_config, **overrides):
                with self.assertRaises(ValueError):
                    bot_config.validate_config()


if __name__ == '__main__':
    unittest.main()
