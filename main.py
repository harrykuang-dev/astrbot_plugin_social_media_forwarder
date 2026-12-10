import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import At, Image, Json, Plain, Video
from astrbot.api.star import Context, Star

from .media import (SHORT_VIDEO_SECONDS, URLS, fetch_reader, fetch_x_post, pick_video_source,
                    prepare_motion, x_duration)
from .photos import (MAX_PHOTOS, SharedLink, fetch_meta_photos, load_images, shared_link, trusted_image_url,
                     trusted_meta_video, x_photos)
from .timing import measure, media_times, record_elapsed


MAX_PENDING_MEDIA = 12


def share_card_urls(component: Json) -> str:
    try:
        card = json.loads(component.data) if isinstance(component.data, str) else component.data
        meta = card.get('meta', {})
        return ' '.join(
            value for section in ('news', 'detail_1') for key in ('jumpUrl', 'qqdocurl')
            if isinstance(value := (meta.get(section) or {}).get(key), str)
        )
    except (AttributeError, ValueError):
        return ''


def triggering_link(event: AstrMessageEvent) -> SharedLink | None:
    if event.get_platform_name() != 'aiocqhttp':
        return None
    if str(event.get_sender_id()) == str(event.get_self_id()):
        return None
    parts = event.get_messages()
    if not event.is_private_chat():
        if not event.get_group_id() or not any(
            isinstance(part, At) and str(part.qq) == str(event.get_self_id()) for part in parts
        ):
            return None
    links = set()
    for part in parts:
        if isinstance(part, Plain):
            text = part.text
        elif isinstance(part, Json):
            text = share_card_urls(part)
        else:
            continue
        links.update(link for url in URLS.findall(text) if (link := shared_link(url)))
    return next(iter(links)) if len(links) == 1 else None


class WithMediaLink(filter.CustomFilter):
    def filter(self, event, cfg):
        return triggering_link(event) is not None


async def load_x_media(client: httpx.AsyncClient, post: dict, post_id: str) -> tuple[list[Image | Video], bool]:
    if str(post.get('id_str', '')) != post_id:
        return [], False
    attachments = post.get('mediaDetails') or []
    expected_photos = min(MAX_PHOTOS, max(
        len(post.get('photos') or []), sum(item.get('type') == 'photo' for item in attachments),
    ))
    media: list[Image | Video] = []
    try:
        async with asyncio.timeout(10):
            with measure('image_download_prepare'):
                photos = await load_images(client, x_photos(post, post_id))
            media.extend(Image.fromBytes(photo) for photo in photos)
            clips = [item for item in attachments if item.get('type') in ('animated_gif', 'video')]
            if photos:
                clips = [item for item in clips if item['type'] == 'video'
                         and ((duration := x_duration(item)) is None or duration >= SHORT_VIDEO_SECONDS)]
            if not clips:
                return media, bool(photos) and len(photos) == expected_photos
            prepared = 0
            with TemporaryDirectory(prefix='astrbot-media-') as directory:
                for clip in clips:
                    motion = await prepare_motion(client, clip, Path(directory), allow_gif=not photos)
                    if isinstance(motion, str):
                        media.append(Video.fromURL(motion))
                    elif motion is not None:
                        media.append(Image.fromBytes(motion.read_bytes()))
                    else:
                        continue
                    prepared += 1
            return media, prepared == len(clips) and len(photos) == expected_photos
    except (httpx.HTTPError, OSError, ValueError, LookupError, TimeoutError):
        return media, False


async def load_instagram_media(client: httpx.AsyncClient, link: SharedLink) -> list[Image | Video]:
    path = urlsplit(link.target).path
    with measure('browser_lookup'):
        post = await fetch_reader('/instagram' + path, timeout=28)
    if not post:
        with measure('public_lookup'):
            urls = await fetch_meta_photos(client, link)
        with measure('image_download_prepare'):
            return [Image.fromBytes(photo) for photo in await load_images(client, urls)]
    if link.code and link.code != post.get('code'):
        return []
    images = []
    videos = []
    for item in (post.get('media') or [])[:MAX_PHOTOS]:
        urls = item.get('urls') or []
        if item.get('type') == 'image':
            url = next((url for url in urls if trusted_image_url(url, platform='meta')), None)
            if url:
                images.append(url)
        elif item.get('type') == 'video':
            source = await pick_video_source(client, (url for url in urls if trusted_meta_video(url)))
            if source:
                videos.append(Video.fromURL(source))
    with measure('image_download_prepare'):
        photos = await load_images(client, images)
    return [*(Image.fromBytes(photo) for photo in photos), *videos]


class SocialMediaForwarder(Star):
    def __init__(self, context: Context):
        super().__init__(context)


        self.fetch_queue = asyncio.Lock()
        self.send_queue = asyncio.Lock()
        self.pending_count = 0
        self.accepting = True

    async def terminate(self):
        self.accepting = False

    @filter.event_message_type(
        filter.EventMessageType.GROUP_MESSAGE | filter.EventMessageType.PRIVATE_MESSAGE, priority=15000,
    )
    @filter.custom_filter(WithMediaLink)
    async def send_media(self, event: AstrMessageEvent):
        link = triggering_link(event)
        if not link or not self.accepting:
            return
        if self.pending_count >= MAX_PENDING_MEDIA:
            logger.warning('Media forwarding queue is full (%s); continuing normal reply', link.platform)
            return

        self.pending_count += 1
        trace_id = uuid4().hex[:12]
        timings: list[str] = []
        token = media_times.set(timings)
        started = monotonic()
        sent = 0
        status = 'no_media'
        logger.info('Media [%s] accepted platform=%s pending=%d', trace_id, link.platform, self.pending_count)
        try:
            async with self.fetch_queue:
                record_elapsed('fetch_queue_wait', started)
                if not self.accepting:
                    status = 'disabled'
                    return
                with measure('prepare_total'):
                    async with asyncio.timeout(58 if link.platform in ('x', 'instagram') else 20):
                        media = await self.resolve_media(link)
            if not media:
                return

            queued = monotonic()
            async with self.send_queue:
                record_elapsed('send_queue_wait', queued)
                if not self.accepting:
                    status = 'disabled'
                    return
                photos = [item for item in media if isinstance(item, Image)]
                batches = [('image', photos)] if photos else []
                batches.extend(('video', [item]) for item in media if isinstance(item, Video))
                for kind, batch in batches:
                    logger.info('Media [%s] OneBot send start kind=%s items=%d', trace_id, kind, len(batch))
                    with measure(f'onebot_send_{kind}'):
                        await event.send(MessageChain(batch))
                    sent += len(batch)
                    event.stop_event()
            status = 'sent'
        except asyncio.CancelledError:
            status = 'cancelled'
            raise
        except Exception as exc:
            status = f'{"partial" if sent else "failed"}/{type(exc).__name__}'
        finally:
            record_elapsed('total', started)
            logger.info('Media [%s] finished platform=%s status=%s sent=%d %s',
                        trace_id, link.platform, status, sent, ' '.join(timings))
            media_times.reset(token)
            self.pending_count -= 1

    async def resolve_media(self, link: SharedLink) -> list[Image | Video]:
        async with httpx.AsyncClient(timeout=7, follow_redirects=False, trust_env=False) as client:
            if link.platform == 'x':
                return await self.resolve_x_media(client, link.target)
            if link.platform == 'instagram':
                return await load_instagram_media(client, link)
            urls = [link.target]
            if link.platform != 'image':
                with measure('public_lookup'):
                    urls = await fetch_meta_photos(client, link)
            with measure('image_download_prepare'):
                return [Image.fromBytes(photo) for photo in await load_images(client, urls)]

    async def resolve_x_media(self, client: httpx.AsyncClient, post_id: str) -> list[Image | Video]:
        try:
            with measure('public_lookup'):
                async with asyncio.timeout(8):
                    post = await fetch_x_post(client, post_id)
        except (httpx.HTTPError, ValueError, TimeoutError):
            post = {}

        media, complete = await load_x_media(client, post, post_id)
        if complete:
            return media

        with measure('browser_lookup'):
            alternate = await fetch_reader('/posts/' + post_id, timeout=28)
        recovered, _ = await load_x_media(client, alternate, post_id)
        return recovered if len(recovered) >= len(media) else media
