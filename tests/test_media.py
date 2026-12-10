import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import httpx

from ..media import media_sources


class XVideoSourcesTests(TestCase):
    def test_selects_mp4_renditions_on_both_x_cdn_paths(self):
        standard = 'https://video.twimg.com/ext_tw_video/123/vid/320x180/sample.mp4'
        public = 'https://video.twimg.com/ext_tw_video/123/pu/vid/avc1/640x360/sample.mp4?tag=12'
        unsupported = (
            'https://video.twimg.com/ext_tw_video/123/other/vid/640x360/sample.mp4',
            'https://example.org/ext_tw_video/123/pu/vid/640x360/sample.mp4',
            'http://video.twimg.com/ext_tw_video/123/pu/vid/640x360/sample.mp4',
            'https://video.twimg.com/ext_tw_video/123/pu/vid/640x360/sample.m3u8',
        )
        video = {
            'type': 'video',
            'video_info': {
                'duration_millis': 7168,
                'variants': [
                    {'content_type': 'video/mp4', 'url': url, 'bitrate': bitrate}
                    for bitrate, url in enumerate((standard, public, *unsupported), start=1)
                ],
            },
        }
        self.assertEqual(list(media_sources([video])), [([public, standard], True, False)])



class XMediaDeliveryTests(IsolatedAsyncioTestCase):
    async def test_two_videos_are_prepared_in_post_order(self):
        from ..main import load_x_media

        urls = [f'https://video.twimg.com/ext_tw_video/{i}/vid/320x180/sample.mp4' for i in (123, 456)]
        post = {'id_str': '123', 'mediaDetails': [
            {'type': 'video', 'video_info': {'duration_millis': 11000, 'variants': [
                {'content_type': 'video/mp4', 'url': url, 'bitrate': 500_000}
            ]}} for url in urls
        ]}

        def respond(request):
            return httpx.Response(206, headers={'content-type': 'video/mp4', 'content-range': 'bytes 0-0/100'}, content=b'x')

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            media, complete = await load_x_media(client, post, '123')
        self.assertEqual([item.file for item in media], urls)
        self.assertTrue(complete)

    async def test_partial_media_success_blocks_the_normal_reply(self):
        from .. import main

        plugin = main.SocialMediaForwarder.__new__(main.SocialMediaForwarder)
        plugin.accepting = True
        plugin.pending_count = 0
        plugin.fetch_queue = asyncio.Lock()
        plugin.send_queue = asyncio.Lock()
        plugin.resolve_media = AsyncMock(return_value=[
            main.Image.fromURL('https://pbs.twimg.com/media/example.jpg'),
            main.Video.fromURL('https://video.twimg.com/ext_tw_video/123/vid/320x180/sample.mp4'),
        ])
        link = SimpleNamespace(platform='x')
        event = SimpleNamespace(
            send=AsyncMock(side_effect=[None, TimeoutError('video send timed out')]),
            stop_event=Mock(),
        )

        with patch.object(main, 'triggering_link', return_value=link):
            await plugin.send_media(event)

        self.assertEqual(event.send.await_count, 2)
        event.stop_event.assert_called_once()
        self.assertEqual(plugin.pending_count, 0)

class PublicPostFlowTests(IsolatedAsyncioTestCase):
    async def test_private_link_reaches_onebot_as_a_photo(self):
        import io
        from PIL import Image as PillowImage
        from .. import main

        address = 'https://pbs.twimg.com/media/sample.jpg'
        image = io.BytesIO()
        PillowImage.new('RGB', (3, 3), 'red').save(image, format='JPEG')
        def respond(request):
            if request.url.host == 'cdn.syndication.twimg.com':
                return httpx.Response(200, json={'id_str': '123', 'photos': [{'url': address}]})
            self.assertEqual(str(request.url), address)
            return httpx.Response(200, content=image.getvalue())

        plugin = main.SocialMediaForwarder.__new__(main.SocialMediaForwarder)
        plugin.accepting = True
        plugin.pending_count = 0
        plugin.fetch_queue = asyncio.Lock()
        plugin.send_queue = asyncio.Lock()
        event = SimpleNamespace(
            get_platform_name=lambda: 'aiocqhttp',
            get_sender_id=lambda: '10001',
            get_self_id=lambda: '10002',
            get_messages=lambda: [main.Plain('https://x.com/example/status/123')],
            is_private_chat=lambda: True,
            send=AsyncMock(),
            stop_event=Mock(),
        )
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch.object(main.httpx, 'AsyncClient', return_value=client):
            await plugin.send_media(event)

        event.send.assert_awaited_once()
        parts = event.send.await_args.args[0].chain
        self.assertEqual(len(parts), 1)
        self.assertIsInstance(parts[0], main.Image)
        event.stop_event.assert_called_once()
