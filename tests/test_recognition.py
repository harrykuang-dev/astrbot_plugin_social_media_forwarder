import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from astrbot.api.message_components import At, Json, Plain

from ..browser_reader.session import Browser, extract
from ..main import triggering_link


class LinkRecognitionTests(TestCase):
    def event(self, *parts, private=False, adapter='aiocqhttp', sender='10001'):
        return SimpleNamespace(
            get_platform_name=lambda: adapter,
            get_platform_id=lambda: 'custom-adapter-id',
            get_sender_id=lambda: sender,
            get_self_id=lambda: '10002',
            get_group_id=lambda: '' if private else '10003',
            get_messages=lambda: parts,
            is_private_chat=lambda: private,
        )

    def test_group_requires_a_mention_and_accepts_video_suffix(self):
        text = Plain('https://x.com/example/status/123/video/1?a=example&s=19')
        self.assertIsNone(triggering_link(self.event(text)))
        link = triggering_link(self.event(At(qq='10002'), text))
        self.assertEqual((link.platform, link.target), ('x', '123'))

    def test_share_card_uses_only_one_supported_target(self):
        card = Json(data=json.dumps({'meta': {'news': {
            'jumpUrl': 'https://www.instagram.com/p/Demo_1/?igsh=example',
        }}}))
        self.assertEqual(triggering_link(self.event(card, private=True)).target,
                         'https://www.instagram.com/p/Demo_1/')
        another = Plain('https://www.threads.com/@example/post/Demo_2')
        self.assertIsNone(triggering_link(self.event(card, another, private=True)))

    def test_other_adapters_and_self_messages_are_ignored(self):
        message = Plain('https://x.com/example/status/123')
        self.assertIsNone(triggering_link(self.event(message, private=True, adapter='telegram')))
        self.assertIsNone(triggering_link(self.event(message, private=True, sender='10002')))

    def test_unapproved_image_host_is_ignored(self):
        message = Plain('https://pbs.twimg.com.example.org/media/example.jpg')
        self.assertIsNone(triggering_link(self.event(message, private=True)))


class GuestReaderTests(TestCase):
    def test_guest_session_has_no_configured_profile(self):
        instance = Browser('http://127.0.0.1:4444')
        with patch.object(instance, 'call'), patch.object(instance, 'cdp'), patch(
            'astrbot_plugin_social_media_forwarder.browser_reader.session.webdriver',
            return_value={'sessionId': 'synthetic'},
        ) as driver:
            instance.start()
        args = driver.call_args.args[2]['capabilities']['alwaysMatch']['goog:chromeOptions']['args']
        self.assertIn('--guest', args)
        self.assertFalse(any(arg.startswith('--user-data-dir') for arg in args))

    def test_protected_post_requires_an_explicitly_public_author(self):
        result = {
            'rest_id': '123',
            'legacy': {'id_str': '123', 'full_text': 'Synthetic fixture'},
            'core': {'user_results': {'result': {'privacy': {'protected': True}}}},
        }
        self.assertIsNone(extract(result, '123'))
        result['core']['user_results']['result']['privacy'] = {}
        self.assertIsNone(extract(result, '123'))
        result['core']['user_results']['result']['privacy'] = {'protected': False}
        self.assertEqual(extract(result, '123')['id_str'], '123')
        self.assertIsNone(extract(result, '456'))
        result['exclusive_tweet_info'] = {'audience': 'synthetic'}
        self.assertIsNone(extract(result, '123'))
