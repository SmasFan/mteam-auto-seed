import csv
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import DEFAULT, patch
from urllib.parse import parse_qs

import auto_seed
import monitor


class RuntimeConfigTests(unittest.TestCase):
    def test_env_is_loaded_from_script_directory_and_preserves_overrides(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / '.env').write_text(
                'MTEAM_TEST_VALUE=from=file\nMTEAM_TEST_OVERRIDE=from-file\n',
                encoding='utf-8',
            )
            with patch.object(auto_seed, 'BASE', directory), patch.dict(
                os.environ, {'MTEAM_TEST_OVERRIDE': 'from-process'}, clear=True
            ):
                auto_seed._load_env()
                self.assertEqual(os.environ['MTEAM_TEST_VALUE'], 'from=file')
                self.assertEqual(os.environ['MTEAM_TEST_OVERRIDE'], 'from-process')

    def test_login_reads_either_cookie_and_passes_encoded_credentials_via_stdin(self):
        username = 'test+user&name'
        password = 'a b&c=%中文'
        with patch.object(auto_seed, 'QBT_USER', username), patch.object(
            auto_seed, 'QBT_PASS', password
        ), patch.object(auto_seed.subprocess, 'run') as run:
            for cookie in ('SID=example', 'QBT_SID_9876=example'):
                with self.subTest(cookie=cookie):
                    run.return_value = subprocess.CompletedProcess(
                        [], 0, f'HTTP/1.1 200 OK\r\nSet-Cookie: {cookie}; HttpOnly\r\n', ''
                    )
                    self.assertEqual(auto_seed.qbt_login(), cookie)
                    args, kwargs = run.call_args
                    self.assertIn('@-', args[0])
                    self.assertNotIn(username, ' '.join(args[0]))
                    self.assertNotIn(password, ' '.join(args[0]))
                    self.assertEqual(parse_qs(kwargs['input']), {
                        'username': [username], 'password': [password],
                    })

    def test_login_failure_keeps_response_and_credentials_private(self):
        with patch.object(auto_seed, 'QBT_USER', 'test'), patch.object(
            auto_seed, 'QBT_PASS', 'password'
        ), patch.object(auto_seed.subprocess, 'run') as run:
            for status, headers in ((0, 'X-Response: secret'), (22, 'Set-Cookie: SID=secret')):
                with self.subTest(status=status):
                    run.return_value = subprocess.CompletedProcess([], status, headers, 'secret')
                    with self.assertRaisesRegex(RuntimeError, '^qBittorrent login failed$'):
                        auto_seed.qbt_login()

    def test_configured_directory_matches_windows_paths_at_component_boundaries(self):
        with patch.object(auto_seed, 'SAVEPATH', 'D:/PT/mteam-free/'):
            self.assertTrue(auto_seed.in_seed_directory('d:\\pt\\MTEAM-FREE\\'))
            for path in (
                'D:/PT/mteam-free-copy', 'D:/PT/mteam-free/nested',
                'D:/PT/mteam-free/../Other', 'D:/Other/PT/mteam-free',
                'W:/mteam-free', 'D:PT/mteam-free', '', None,
            ):
                with self.subTest(path=path):
                    self.assertFalse(auto_seed.in_seed_directory(path))
        for directory in ('D:/', 'D:/Other', 'D:mteam-free'):
            with self.subTest(directory=directory), patch.object(auto_seed, 'SAVEPATH', directory):
                self.assertFalse(auto_seed.in_seed_directory(directory))

    def test_add_rejects_a_save_directory_outside_the_dedicated_scope(self):
        with patch.object(auto_seed, 'SAVEPATH', 'D:/other'), patch.object(
            auto_seed.subprocess, 'run'
        ) as run:
            with self.assertRaisesRegex(RuntimeError, 'MTEAM_SAVEPATH'):
                auto_seed.qbt_add('cookie', 'file.torrent')
            run.assert_not_called()

    def test_csv_lists_only_torrents_in_configured_directory(self):
        torrent = {'name': 'test', 'size': 0, 'state': 'uploading'}
        torrents = [
            dict(torrent, hash='inside', save_path='d:\\MTEAM-FREE\\'),
            dict(torrent, hash='outside', save_path='D:/mteam-free-copy'),
        ]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'picks.csv'
            with patch.object(auto_seed, 'SAVEPATH', 'D:/mteam-free'), patch.object(
                auto_seed, 'CSV', target
            ), patch.object(auto_seed, 'qbt_get', return_value=torrents):
                auto_seed.update_csv({'items': {}}, 'cookie')
            with target.open(newline='', encoding='utf-8-sig') as stream:
                self.assertEqual([row['info_hash'] for row in csv.DictReader(stream)], ['inside'])

    def test_monitor_does_not_restore_torrent_moved_outside_configured_directory(self):
        torrents = [
            {'hash': 'inside', 'save_path': 'D:/mteam-free', 'state': 'stoppedDL'},
            {'hash': 'outside', 'save_path': 'D:/mteam-free-copy', 'state': 'stoppedDL'},
        ]
        monitor_state = {'night_paused': {'inside': 1, 'outside': 1}}
        with patch.object(auto_seed, 'SAVEPATH', 'D:/mteam-free'), patch.multiple(
            auto_seed, qbt_login=DEFAULT, qbt_get=DEFAULT, qbt_post=DEFAULT, in_night=DEFAULT,
            data_free_gb=DEFAULT, load_state=DEFAULT, save_state=DEFAULT, update_csv=DEFAULT,
            mt_detail=DEFAULT,
        ) as seed, patch.multiple(
            monitor, load=DEFAULT, save=DEFAULT, log=DEFAULT, delete_one=DEFAULT,
        ) as patrol:
            patrol['load'].return_value = monitor_state
            seed['qbt_login'].return_value = 'cookie'
            seed['qbt_get'].side_effect = [{}, torrents]
            seed['in_night'].return_value = False
            seed['data_free_gb'].return_value = 100
            seed['load_state'].return_value = {'items': {'inside': {'id': '1'}}}
            seed['mt_detail'].return_value = {'code': 0, 'data': {'status': {'discount': 'FREE'}}}
            monitor.main()
            seed['qbt_post'].assert_called_once_with(
                'cookie', '/api/v2/torrents/start', 'hashes=inside'
            )
            patrol['delete_one'].assert_not_called()


if __name__ == '__main__':
    unittest.main()
