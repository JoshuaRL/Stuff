"""Synthetic credential-capture and transactional-promotion regressions."""
import copy
import importlib.util
import io
from pathlib import Path
import unittest
from unittest import mock
import urllib.error
import urllib.parse


SPEC = importlib.util.spec_from_file_location('refresh_under_test', Path(__file__).resolve().parents[1] / 'worker/refresh.py')
worker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(worker)

URL = 'https://example.invalid/get.php?username=SYNTHETICUSER&password=SYNTHETICPASS&type=m3u_plus&output=ts'


class RefreshTests(unittest.TestCase):
    def test_html_escaped_url_is_decoded_before_capture(self):
        creds = worker.extract_creds('<a href="' + URL.replace('&', '&amp;') + '">download</a>', '')
        self.assertEqual(creds['upstream_m3u_url'], URL)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(creds['xmltv_url']).query)
        self.assertEqual(query['password'], ['SYNTHETICPASS'])
        self.assertNotIn('amp;password', query)

    def test_placeholder_username_password_url_is_not_accepted(self):
        self.assertEqual(worker.extract_creds('https://example.invalid/get.php?username=username&password=password', ''), {})

    def test_valid_candidate_after_placeholder_is_selected(self):
        text = 'https://example.invalid/get.php?username=value&password=value ' + URL
        self.assertEqual(worker.extract_creds(text, '')['upstream_m3u_url'], URL)

    def test_xmltv_query_preserves_encoded_special_characters(self):
        url = 'https://example.invalid/get.php?' + urllib.parse.urlencode({'username': 'SYNTHETICUSER', 'password': 'SYNTHETIC&+secret'})
        creds = worker.extract_creds(url, '')
        query = urllib.parse.parse_qs(urllib.parse.urlparse(creds['xmltv_url']).query)
        self.assertEqual(query['password'], ['SYNTHETIC&+secret'])

    def test_validation_accepts_nonempty_playlist(self):
        body = b'#EXTM3U\n#EXTINF:-1,Synthetic\nhttps://example.invalid/live\n'
        with mock.patch.object(worker.urllib.request, 'urlopen', return_value=io.BytesIO(body)):
            self.assertTrue(worker.validate_candidate({'upstream_m3u_url': URL})[0])

    def test_validation_rejects_login_page(self):
        with mock.patch.object(worker.urllib.request, 'urlopen', return_value=io.BytesIO(b'<html>login</html>')):
            self.assertFalse(worker.validate_candidate({'upstream_m3u_url': URL})[0])

    def test_validation_error_does_not_disclose_request_url(self):
        error = urllib.error.HTTPError(URL, 404, 'Not Found', {}, None)
        self.addCleanup(error.close)
        with mock.patch.object(worker.urllib.request, 'urlopen', side_effect=error):
            valid, reason = worker.validate_candidate({'upstream_m3u_url': URL})
        self.assertFalse(valid)
        self.assertIn('404', reason)
        self.assertNotIn('SYNTHETICPASS', reason)
        self.assertNotIn('https://', reason)

    def test_failed_new_candidate_preserves_previous_credentials(self):
        original = {'upstream_m3u_url': 'https://example.invalid/old', 'username': 'OLD_SYNTHETIC_USER', 'password': 'OLD_SYNTHETIC_PASSWORD'}
        saved = []
        with mock.patch.object(worker, 'load_state', return_value=copy.deepcopy(original)), \
                mock.patch.object(worker, 'save_state', side_effect=lambda value: saved.append(copy.deepcopy(value))), \
                mock.patch.object(worker, 'try_playwright', return_value=({'upstream_m3u_url': URL}, None)), \
                mock.patch.object(worker, 'validate_candidate', return_value=(False, 'synthetic rejection')), \
                mock.patch.object(worker, 'log'), mock.patch('sys.argv', ['refresh.py']):
            self.assertEqual(worker.main(), 1)
        for key, value in original.items():
            self.assertEqual(saved[-1][key], value)
        self.assertEqual(saved[-1]['status'], 'needs-human')


if __name__ == '__main__':
    unittest.main()
