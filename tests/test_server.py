import base64
import importlib.util
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.cfg = {
            'ha_token': 'test-only-token', 'auth': {'username': 'test', 'password': 'test-only-password'},
            'title': '</script><script>bad()</script>', 'timezone': 'UTC',
            'include_entities': ['light.test', 'climate.test', 'media_player.test', 'media_player.second', 'media_player.plex_amp'],
            'music_players': ['media_player.test', 'media_player.second', 'media_player.plex_amp'],
        }
        path = Path(cls.temp.name) / 'config.json'
        path.write_text(json.dumps(cls.cfg))
        with patch.dict(os.environ, {'DASHBOARD_CONFIG': str(path), 'DASHBOARD_DEMO': '0', 'HA_TOKEN': '', 'DASHBOARD_USERNAME': '', 'DASHBOARD_PASSWORD': ''}):
            spec = importlib.util.spec_from_file_location('tested_server', ROOT / 'server.py')
            cls.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.module)
        cls.http = cls.module.ThreadingHTTPServer(('127.0.0.1', 0), cls.module.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = 'http://127.0.0.1:%s' % cls.http.server_port
        cls.auth = 'Basic ' + base64.b64encode(b'test:test-only-password').decode()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.temp.cleanup()

    def setUp(self):
        self.calls = []
        self.states = [
            {'entity_id': 'light.test', 'state': 'off', 'attributes': {'friendly_name': 'Test lamp', 'access_token': 'never-export-this'}},
            {'entity_id': 'light.private', 'state': 'on', 'attributes': {}},
            {'entity_id': 'climate.test', 'state': 'heat', 'attributes': {'min_temp': 50, 'max_temp': 90, 'temperature': 69, 'hvac_modes': ['heat', 'off'], 'preset_modes': ['none', 'eco']}},
            {'entity_id': 'media_player.test', 'state': 'playing', 'attributes': {'group_members': ['media_player.test', 'media_player.second']}},
            {'entity_id': 'media_player.second', 'state': 'idle', 'attributes': {}},
            {'entity_id': 'media_player.plex_amp', 'state': 'idle', 'attributes': {'friendly_name': 'Plex (Plexamp - Desktop)', 'supported_features': 152127, 'media_content_id': 6520, 'media_title': 'Boomtown'}},
        ]

        def ha(path, data=None, timeout=12):
            if data is not None:
                self.calls.append((path, data))
                return {}
            if path == 'states':
                return self.states
            if path.startswith('states/'):
                return next(x for x in self.states if x['entity_id'] == path[7:])
            raise AssertionError(path)

        self.mock = patch.object(self.module, 'ha', side_effect=ha)
        self.mock.start()
        self.addCleanup(self.mock.stop)

    def request(self, path='/', payload=None, auth=True, origin=None):
        headers = {'Content-Type': 'application/json'}
        if auth:
            headers['Authorization'] = self.auth
        if payload is not None:
            headers['X-Dashboard'] = 'ipad'
        if origin:
            headers['Origin'] = origin
        req = urllib.request.Request(self.base + path, headers=headers, data=None if payload is None else json.dumps(payload).encode())
        try:
            result = urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError as err:
            result = err
        with result:
            return result.status, result.read()

    def test_every_endpoint_requires_authentication(self):
        for path in ['/', '/health', '/api/devices', '/api/art/media_player.test', '/api/camera/camera.test']:
            self.assertEqual(self.request(path, auth=False)[0], 401)
        self.assertFalse(self.calls)

    def test_public_config_is_escaped_and_has_no_credentials(self):
        status, body = self.request()
        self.assertEqual(status, 200)
        self.assertIn(b'\\u003c/script>', body)
        self.assertNotIn(b'test-only-token', body)
        self.assertNotIn(b'test-only-password', body)

    def test_devices_are_allowlisted_and_secrets_removed(self):
        _, body = self.request('/api/devices')
        data = json.loads(body)
        self.assertEqual(len(data['devices']), 5)
        self.assertNotIn(b'never-export-this', body)
        self.assertNotIn(b'light.private', body)

    def test_commands_route_to_expected_service(self):
        status, _ = self.request('/api/control', {'entity': 'light.test', 'action': 'turn_on'}, origin=self.base)
        self.assertEqual(status, 200)
        self.assertEqual(self.calls, [('services/light/turn_on', {'entity_id': 'light.test'})])

    def test_bad_origin_does_not_control_devices(self):
        self.assertEqual(self.request('/api/control', {'entity': 'light.test', 'action': 'turn_on'}, origin='https://other.example')[0], 403)
        self.assertFalse(self.calls)

    def test_invalid_commands_never_call_services(self):
        for command in [
            {'entity': 'light.private', 'action': 'turn_on'},
            {'entity': 'light.test', 'action': 'delete_everything'},
            {'entity': 'media_player.test', 'action': 'volume_set', 'volume_level': 9},
            {'entity': 'climate.test', 'action': 'set_temperature', 'temperature': 999},
            {'entity': 'media_player.test', 'action': 'set_speakers', 'members': ['media_player.test', 'media_player.stranger']},
        ]:
            self.assertIn(self.request('/api/control', command)[0], (400, 403, 404))
        self.assertFalse(self.calls)

    def test_group_selection_keeps_existing_main(self):
        status, _ = self.request('/api/control', {'entity': 'media_player.test', 'action': 'set_speakers', 'members': ['media_player.test', 'media_player.second']})
        self.assertEqual(status, 200)
        self.assertEqual(self.calls, [('services/media_player/join', {'entity_id': 'media_player.test', 'group_members': ['media_player.second']})])

    def test_removed_speaker_is_unjoined(self):
        status, _ = self.request('/api/control', {'entity': 'media_player.test', 'action': 'set_speakers', 'members': ['media_player.test']})
        self.assertEqual(status, 200)
        self.assertIn(('services/media_player/unjoin', {'entity_id': 'media_player.second'}), self.calls)

    def test_demo_cannot_send_commands(self):
        with patch.object(self.module, 'DEMO', True):
            self.assertEqual(self.request('/api/control', {'entity': 'light.test', 'action': 'turn_on'})[0], 409)
        self.assertFalse(self.calls)

    def test_unknown_media_cannot_be_played(self):
        with patch.object(self.module, 'music_items', return_value=[{'id': 'library://radio/1', 'title': 'Allowed', 'type': 'music'}]):
            status, _ = self.request('/api/control', {'entity': 'media_player.test', 'action': 'play_selection', 'category': 'radio', 'item': 'https://attacker.example/audio'})
        self.assertEqual(status, 400)
        self.assertFalse(self.calls)

    def browse_tree(self):
        tree = {'title': 'Server', 'children': [
            {'title': 'Music', 'media_content_id': 'plex://srv/3', 'media_content_type': 'library', 'can_play': False, 'can_expand': True},
            {'title': 'Recommended', 'media_content_id': 'plex://srv/server/Recommended', 'media_content_type': 'server', 'can_play': False, 'can_expand': True},
            {'title': 'Abba', 'media_content_id': 'plex://srv/1364', 'media_content_type': 'artist', 'can_play': True, 'can_expand': True},
        ]}
        original = self.module.ha

        def ha(path, data=None, timeout=12):
            if path.startswith('services/media_player/browse_media'):
                self.calls.append((path, data))
                return {'service_response': {data['entity_id']: tree}}
            return original(path, data, timeout)
        return patch.object(self.module, 'ha', side_effect=ha)

    def test_plex_players_are_provider_tagged_and_renamed(self):
        data = json.loads(self.request('/api/devices')[1])['devices']
        plex = next(d for d in data if d['id'] == 'media_player.plex_amp')
        self.assertEqual((plex['name'], plex['attributes']['provider']), ('Plexamp - Desktop', 'plex'))
        self.assertEqual(next(d for d in data if d['id'] == 'media_player.test')['attributes']['provider'], 'default')
        self.assertEqual(plex['attributes']['media_content_id'], '6520')

    def test_browse_lists_items_and_hides_recommended(self):
        self.module.browse_cache.clear()
        with self.browse_tree():
            status, body = self.request('/api/browse?entity=media_player.plex_amp')
        self.assertEqual(status, 200)
        self.assertEqual([x['title'] for x in json.loads(body)['items']], ['Music', 'Abba'])
        self.assertEqual(self.request('/api/browse?entity=light.test')[0], 400)

    def test_only_browsed_items_can_be_played_and_plex_can_shuffle(self):
        self.module.browse_cache.clear()
        self.module.browse_seen.clear()
        play = {'entity': 'media_player.plex_amp', 'action': 'play_browse', 'type': 'artist', 'id': 'plex://srv/1364'}
        self.assertEqual(self.request('/api/control', play)[0], 400)
        self.assertFalse(self.calls)
        with self.browse_tree():
            self.request('/api/browse?entity=media_player.plex_amp')
        self.calls.clear()
        self.assertEqual(self.request('/api/control', dict(play, id='https://attacker.example/a'))[0], 400)
        self.assertEqual(self.request('/api/control', play)[0], 200)
        self.assertEqual(self.request('/api/control', dict(play, shuffle=True))[0], 200)
        self.assertEqual(self.calls, [
            ('services/media_player/play_media', {'entity_id': 'media_player.plex_amp', 'media_content_id': 'plex://srv/1364', 'media_content_type': 'artist'}),
            ('services/media_player/play_media', {'entity_id': 'media_player.plex_amp', 'media_content_id': 'plex://srv/1364?shuffle=1', 'media_content_type': 'artist'}),
        ])

    def test_plex_players_reject_music_assistant_only_actions(self):
        for path, payload in [
            (None, {'entity': 'media_player.plex_amp', 'action': 'play_selection', 'category': 'radio', 'item': 'x'}),
            (None, {'entity': 'media_player.plex_amp', 'action': 'favorite'}),
            (None, {'entity': 'media_player.test', 'action': 'set_speakers', 'members': ['media_player.test', 'media_player.plex_amp']}),
        ]:
            self.assertEqual(self.request('/api/control', payload)[0], 400)
        self.assertEqual(self.request('/api/music-queue?entity=media_player.plex_amp')[0], 400)
        self.assertFalse(self.calls)

    def test_rustamp_radio_overlays_idle_plex_player(self):
        radio = {'station': 'LOFI BEATS', 'title': 'Laffey - Forever Changing', 'label': 'Internet radio', 'paused': False, 'art': 'https://example.test/icon.png', 'volume': 81}

        def devices():
            return {d['id']: d for d in json.loads(self.request('/api/devices')[1])['devices']}
        with patch.object(self.module, 'rustamp_now', side_effect=lambda e: radio if e == 'media_player.plex_amp' else None):
            plex = devices()['media_player.plex_amp']
            self.assertEqual((plex['state'], plex['attributes']['media_title'], plex['attributes']['media_artist']), ('playing', 'Laffey - Forever Changing', 'LOFI BEATS'))
            self.assertEqual((plex['attributes']['radio'], plex['attributes']['supported_features'], plex['attributes']['volume_level']), (True, 20485, 0.81))
            self.assertNotIn('radio', devices()['media_player.test']['attributes'])
            self.states[5]['state'] = 'playing'  # a real Plex session wins over the radio overlay
            self.assertNotIn('radio', devices()['media_player.plex_amp']['attributes'])

    def test_radio_controls_go_to_rustamp_not_ha(self):
        radio = {'station': 'S', 'title': 'T', 'label': 'Internet radio', 'paused': False, 'art': None, 'volume': 50}
        sent = []
        with patch.object(self.module, 'rustamp_now', side_effect=lambda e: radio if e == 'media_player.plex_amp' else None), patch.object(self.module, 'rustamp_post', side_effect=lambda e, p: sent.append(p)):
            def send(action, **extra): return self.request('/api/control', dict({'entity': 'media_player.plex_amp', 'action': action}, **extra))[0]
            self.assertEqual(send('media_play'), 200)   # already playing: nothing to toggle
            self.assertEqual(send('media_pause'), 200)
            radio['paused'] = True
            self.assertEqual(send('media_pause'), 200)  # already paused
            self.assertEqual(send('media_play'), 200)
            self.assertEqual(send('media_stop'), 200)
            self.assertEqual(send('volume_set', volume_level=0.256), 200)
            self.assertEqual(send('volume_set', volume_level=9), 400)
            self.assertEqual(send('media_next_track'), 409)
        self.assertEqual(sent, ['/api/playpause', '/api/playpause', '/api/stop', '/api/volume?v=26'])
        self.assertFalse(self.calls)

    def radio_patches(self, sent, fetched):
        stations = {'/api/radio/favorites': [{'stationuuid': 'fav-1', 'name': 'Saved FM', 'url': 'http://s/1', 'codec': 'MP3', 'bitrate': 128, 'countrycode': 'US'}],
                    '/api/radio/top': [{'stationuuid': 'top-1', 'name': 'Top FM', 'url': 'http://s/2', 'url_resolved': 'http://s/2r', 'favicon': 'http://s/i.png', 'codec': 'AAC', 'bitrate': 64}, {'name': 'No id'}]}

        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        real = urllib.request.urlopen

        def urlopen(req, timeout=0):
            path = req if isinstance(req, str) else req.full_url
            if 'rust.test:1' not in path:
                return real(req, timeout=timeout)  # the test's own client
            path = path.split('rust.test:1', 1)[1]
            fetched.append(path)
            return Reply(json.dumps(stations[path.split('?')[0]]).encode())
        return (patch.dict(self.module.RUSTAMP, {'media_player.plex_amp': 'http://rust.test:1'}), patch.object(self.module.urllib.request, 'urlopen', side_effect=urlopen),
                patch.object(self.module, 'rustamp_post', side_effect=lambda e, p, b=None: sent.append((p, b))), patch.object(self.module, 'rustamp_now', return_value=None))

    def test_radio_lists_stations_and_only_listed_ones_can_be_played_or_saved(self):
        sent, fetched = [], []
        a, b, c, d = self.radio_patches(sent, fetched)
        with a, b, c, d:
            status, body = self.request('/api/radio?entity=media_player.plex_amp&view=top')
            items = json.loads(body)['items']
            self.assertEqual((status, [x['id'] for x in items], items[0]['fav'], items[0]['kind']), (200, ['top-1'], False, 'AAC 64k'))
            self.assertEqual([x['id'] for x in json.loads(self.request('/api/radio?entity=media_player.plex_amp&view=favorites')[1])['items']], ['fav-1'])
            def send(action, station, **extra): return self.request('/api/control', dict({'entity': 'media_player.plex_amp', 'action': action, 'station': station}, **extra))[0]
            self.assertEqual(send('radio_play', 'top-1'), 200)
            self.assertEqual(send('radio_play', 'never-listed'), 400)
            self.assertEqual(send('radio_favorite', 'top-1', on=True), 200)
            self.assertEqual(send('radio_favorite', 'fav-1', on=False), 200)
            self.assertEqual(send('radio_favorite', 'fav-1', on='maybe'), 400)
            self.assertEqual(self.request('/api/radio?entity=media_player.test&view=top')[0], 400)
            self.assertEqual(self.request('/api/radio?entity=media_player.plex_amp&view=evil')[0], 400)
        self.assertIn(('/api/radio/play?uuid=top-1&name=Top+FM&favicon=http%3A%2F%2Fs%2Fi.png&url=http%3A%2F%2Fs%2F2r', None), sent)
        self.assertEqual(sent[1][0], '/api/radio/favorites/add')
        self.assertEqual(sent[1][1]['stationuuid'], 'top-1')
        self.assertEqual(sent[2], ('/api/radio/favorites/remove?uuid=fav-1', None))
        self.assertEqual(len(sent), 3)
        self.assertFalse(self.calls)

    def test_rustamp_status_parsing_and_failure(self):
        class Reply(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        payload = {'volume': 81, 'now': {'source': 'radio', 'title': None, 'subtitle': 'LOFI BEATS', 'label': 'Internet radio', 'paused': True, 'art': {'kind': 'station', 'path': 'https://example.test/i.png'}}}
        with patch.dict(self.module.RUSTAMP, {'media_player.plex_amp': 'http://rust.test:1'}), patch.object(self.module.urllib.request, 'urlopen', return_value=Reply(json.dumps(payload).encode())):
            self.module.rustamp_cache.clear()
            now = self.module.rustamp_now('media_player.plex_amp')
        self.assertEqual((now['title'], now['paused'], now['art'], now['volume']), ('LOFI BEATS', True, 'https://example.test/i.png', 81))
        with patch.dict(self.module.RUSTAMP, {'media_player.plex_amp': 'http://rust.test:1'}), patch.object(self.module.urllib.request, 'urlopen', side_effect=OSError('down')):
            self.module.rustamp_cache.clear()
            self.assertIsNone(self.module.rustamp_now('media_player.plex_amp'))
        self.assertIsNone(self.module.rustamp_now('media_player.test'))

    def test_plex_can_be_stopped(self):
        self.assertEqual(self.request('/api/control', {'entity': 'media_player.plex_amp', 'action': 'media_stop'})[0], 200)
        self.assertEqual(self.calls, [('services/media_player/media_stop', {'entity_id': 'media_player.plex_amp'})])

    def test_auto_and_eco_target_changes_are_rejected(self):
        climate = self.states[2]
        for state, preset in [('heat_cool', 'none'), ('heat', 'eco'), ('off', 'none')]:
            climate['state'] = state
            climate['attributes']['preset_mode'] = preset
            self.assertEqual(self.request('/api/control', {'entity': 'climate.test', 'action': 'set_temperature', 'temperature': 70})[0], 409)
        self.assertFalse(self.calls)


class WizardTests(unittest.TestCase):
    def test_wizard_discovers_selected_entities_and_writes_private_config(self):
        spec = importlib.util.spec_from_file_location('setup_wizard', ROOT / 'setup.py')
        wizard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wizard)
        states = [{'entity_id': domain + '.sample', 'attributes': {'friendly_name': domain, 'app_id': 'music_assistant'}} for domain in ['calendar', 'camera', 'media_player', 'light', 'climate', 'sensor', 'weather']]
        states.append({'entity_id': 'media_player.plex_phone', 'attributes': {'friendly_name': 'Plex (Plexamp - Phone)'}})

        def fake_open(req, timeout):
            return io.BytesIO(json.dumps({'time_zone': 'UTC'} if req.full_url.endswith('/api/config') else states).encode())

        answers = iter(['http://ha.example:8123'] + ['all'] * 8 + ['Test home', 'test'])
        old_cwd = os.getcwd()
        try:
            with tempfile.TemporaryDirectory() as directory:
                os.chdir(directory)
                with patch('builtins.input', side_effect=lambda _: next(answers)), patch.object(wizard.getpass, 'getpass', side_effect=['fake-token', 'fake-password']), patch.dict(os.environ, {'HA_TOKEN': ''}), patch.object(wizard.urllib.request, 'urlopen', side_effect=fake_open), patch('sys.stdout', new_callable=io.StringIO):
                    wizard.main()
                config = json.loads(Path('config.json').read_text())
                self.assertEqual(config['music_players'], ['media_player.sample', 'media_player.plex_phone'])
                self.assertEqual(config['plex_players'], ['media_player.plex_phone'])
                self.assertEqual(config['calendars'], {'calendar.sample': 'calendar'})
                self.assertEqual(config['include_entities'], ['camera.sample', 'media_player.sample', 'media_player.plex_phone', 'light.sample', 'climate.sample', 'sensor.sample'])
                if os.name != 'nt':
                    self.assertEqual(Path('config.json').stat().st_mode & 0o777, 0o600)
                os.chdir(old_cwd)  # Windows cannot delete the temp dir while it is the cwd
        finally:
            os.chdir(old_cwd)


if __name__ == '__main__':
    unittest.main()
