"""Synthetic guide regressions; no accounts, network, Docker or Jellyfin required."""
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET


MODULE = Path(__file__).resolve().parents[1] / 'freeiptv_proxy.py'
SPEC = importlib.util.spec_from_file_location('freeiptv_proxy_under_test', MODULE)
proxy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(proxy)

PLAYLIST = (b'#EXTM3U\n#EXTINF:-1 tvg-id="actual-id" tvg-name="Synthetic Channel",Synthetic Channel\n'
            b'http://example.invalid/live\n')
GUIDE = (b'<?xml version="1.0"?><tv><channel id="guide-id"><display-name>Synthetic Channel</display-name>'
         b'</channel><programme channel="guide-id" start="20300101000000 +0000" '
         b'stop="20300101010000 +0000"><title>Synthetic programme</title></programme></tv>')


class GuideTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.patchers = [
            mock.patch.object(proxy, 'PLAYLIST_CACHE', root / 'playlist.m3u'),
            mock.patch.object(proxy, 'XMLTV_CACHE', root / 'xmltv.xml'),
            mock.patch.object(proxy, 'save_state'),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        proxy._cache.update(time=0, body=PLAYLIST)
        proxy._xmltv_cache.update(time=0, body=b'')

    def test_remap_uses_actual_playlist_id_not_a_different_hash(self):
        result = ET.fromstring(proxy.remap_xmltv_ids(GUIDE))
        self.assertEqual(result.find('channel').get('id'), 'actual-id')
        self.assertEqual(result.find('programme').get('channel'), 'actual-id')

    def test_generated_id_for_empty_playlist_id_still_matches(self):
        proxy._cache['body'] = proxy.fill_empty_tvg_ids(PLAYLIST.replace(b'actual-id', b''))
        result = ET.fromstring(proxy.remap_xmltv_ids(GUIDE))
        expected = proxy._stable_channel_id(b'Synthetic Channel').decode()
        self.assertEqual(result.find('programme').get('channel'), expected)

    def test_actual_id_is_xml_escaped_without_changing_its_value(self):
        proxy._cache['body'] = PLAYLIST.replace(b'actual-id', b'synthetic&a<b')
        result = ET.fromstring(proxy.remap_xmltv_ids(GUIDE))
        self.assertEqual(result.find('programme').get('channel'), 'synthetic&a<b')

    def test_ambiguous_display_name_is_not_remapped_arbitrarily(self):
        proxy._cache['body'] = PLAYLIST + PLAYLIST.replace(b'actual-id', b'other-id')
        self.assertEqual(proxy.remap_xmltv_ids(GUIDE), GUIDE)

    def test_country_separator_alias_and_quality_suffix_match(self):
        proxy._cache['body'] = PLAYLIST.replace(b'Synthetic Channel', b'USA: Synthetic Channel [720p]')
        guide = GUIDE.replace(b'Synthetic Channel', b'US| Synthetic Channel HD')
        result = ET.fromstring(proxy.remap_xmltv_ids(guide))
        self.assertEqual(result.find('programme').get('channel'), 'actual-id')

    def test_different_countries_and_timeshift_are_not_merged(self):
        proxy._cache['body'] = PLAYLIST.replace(b'Synthetic Channel', b'USA: Synthetic Channel [720p]')
        for name in [b'UK| Synthetic Channel HD', b'US| Synthetic Channel +1 HD']:
            guide = GUIDE.replace(b'Synthetic Channel', name)
            self.assertEqual(proxy.remap_xmltv_ids(guide), guide)

    def test_ambiguous_guide_channel_ids_are_not_guessed(self):
        guide = GUIDE.replace(b'</tv>', b'<channel id="another-id"><display-name>Synthetic Channel</display-name></channel></tv>')
        self.assertEqual(proxy.remap_xmltv_ids(guide), guide)

    def test_quality_variants_each_receive_the_same_unambiguous_programme(self):
        hd = PLAYLIST.replace(b'Synthetic Channel', b'USA: Synthetic Channel [1080p]')
        sd = PLAYLIST.replace(b'actual-id', b'sd-id').replace(b'Synthetic Channel', b'USA: Synthetic Channel [720p]')
        proxy._cache['body'] = hd + sd
        guide = GUIDE.replace(b'Synthetic Channel', b'US| Synthetic Channel HD')
        result = ET.fromstring(proxy.remap_xmltv_ids(guide))
        self.assertEqual({p.get('channel') for p in result.findall('programme')}, {'actual-id', 'sd-id'})
        self.assertEqual({c.get('id') for c in result.findall('channel')}, {'actual-id', 'sd-id'})

    def test_matched_output_omits_unselected_channels_and_programmes(self):
        extra = b'<channel id="unselected"><display-name>Unselected</display-name></channel><programme channel="unselected"><title>Unselected</title></programme>'
        guide = GUIDE.replace(b'</tv>', extra + b'</tv>')
        result = ET.fromstring(proxy.remap_xmltv_ids(guide))
        self.assertEqual(len(result.findall('programme')), 1)
        self.assertEqual(len(result.findall('channel')), 1)

    def test_duplicate_channel_declarations_do_not_duplicate_output_ids(self):
        declaration = b'<channel id="guide-id"><display-name>Synthetic Channel</display-name></channel>'
        guide = GUIDE.replace(b'</tv>', declaration + b'</tv>')
        result = ET.fromstring(proxy.remap_xmltv_ids(guide))
        self.assertEqual(len(result.findall('channel')), 1)

    def test_expanded_guide_is_bounded(self):
        with mock.patch.object(proxy, 'MAX_XMLTV_BYTES', 50):
            with self.assertRaises(ValueError):
                proxy.remap_xmltv_ids(GUIDE)

    def test_direct_id_match_takes_precedence_over_name_alias(self):
        proxy._cache['body'] = PLAYLIST.replace(b'actual-id', b'direct-id')
        direct = b'<channel id="direct-id"><display-name>Other label</display-name></channel><programme channel="direct-id"><title>Direct programme</title></programme>'
        guide = GUIDE.replace(b'</tv>', direct + b'</tv>')
        result = ET.fromstring(proxy.remap_xmltv_ids(guide))
        self.assertEqual([p.findtext('title') for p in result.findall('programme')], ['Direct programme'])

    def test_valid_nonempty_xmltv_is_accepted(self):
        self.assertTrue(proxy.validate_xmltv(GUIDE)[0])

    def test_empty_malformed_and_login_xml_are_rejected(self):
        for body in [b'<tv/>', b'<?xml version="1.0"?><html/>', b'<tv><channel>',
                     b'<tv><channel id="only-channel"/></tv>']:
            with self.subTest(body=body):
                self.assertFalse(proxy.validate_xmltv(body)[0])

    def test_current_credentials_are_tried_before_stale_xmltv_url(self):
        state = {'upstream_m3u_url': 'https://example.invalid/get.php?username=new&password=SYNTHETIC',
                 'xmltv_url': 'https://example.invalid/old.xml'}
        with mock.patch.object(proxy, 'load_state', return_value=state), \
                mock.patch.object(proxy, 'fetch_upstream', return_value=GUIDE) as fetch:
            body, source = proxy.get_xmltv()
        self.assertEqual(source, 'upstream')
        self.assertEqual(fetch.call_args.args[0], proxy.derive_xmltv_url(state))
        self.assertEqual(ET.fromstring(body).find('programme').get('channel'), 'actual-id')

    def test_empty_upstream_does_not_replace_last_good_disk_cache(self):
        proxy.XMLTV_CACHE.write_bytes(GUIDE)
        with mock.patch.object(proxy, 'load_state', return_value={'xmltv_url': 'https://example.invalid/guide'}), \
                mock.patch.object(proxy, 'fetch_upstream', return_value=b'<tv/>'):
            body, source = proxy.get_xmltv()
        self.assertEqual(source, 'stale-cache')
        self.assertEqual(body, GUIDE)
        self.assertEqual(proxy.XMLTV_CACHE.read_bytes(), GUIDE)

    def test_unusable_upstream_without_good_cache_reports_failure(self):
        with mock.patch.object(proxy, 'load_state', return_value={'xmltv_url': 'https://example.invalid/guide'}), \
                mock.patch.object(proxy, 'fetch_upstream', return_value=b'<tv/>'):
            self.assertEqual(proxy.get_xmltv(), (None, 'error'))


if __name__ == '__main__':
    unittest.main()
