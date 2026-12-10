"""Resolve public post attachments and prepare bounded images for QQ."""
import asyncio
import io
import json
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx
from PIL import Image, ImageOps

from .media import MAX_GIF, fetch_limited, post_ids, read_limited

INSTAGRAM_HOSTS = {'instagram.com', 'www.instagram.com', 'm.instagram.com'}
THREADS_HOSTS = {'threads.com', 'www.threads.com', 'threads.net', 'www.threads.net'}
INSTAGRAM_POST = re.compile(r'/(?:[A-Za-z0-9_.]+/)?(?:p|reels?|tv)/([A-Za-z0-9_-]{1,24})/?')
THREADS_POST = re.compile(r'/(?:@[A-Za-z0-9_.]+/post|t)/([A-Za-z0-9_-]{1,24})(?:/media)?/?')
SHARE_PATH = re.compile(r'/share/(?:[pr]/)?[A-Za-z0-9_-]{1,64}/?')
X_IMAGE_PATH = re.compile(r'/media/[A-Za-z0-9_-]+(?:\.(?:jpe?g|png|gif|webp))?(?::[a-z]+)?', re.I)
META_IMAGE_PATH = re.compile(r'/v/(?:[^/]+/)*[^/]+\.(?:jpe?g|png|gif|webp)', re.I)
META_VIDEO_PATH = re.compile(r'/(?:[^/]+/)+[^/]+\.mp4', re.I)
MAX_PHOTOS = 20
MAX_PAGE = 4 * 1024 * 1024
MAX_IMAGE_SOURCE = 8 * 1024 * 1024
MAX_BATCH = MAX_GIF - 4096


@dataclass(frozen=True)
class SharedLink:
    platform: str
    target: str
    code: str = ''


def meta_host(host):
    return host.endswith('.cdninstagram.com') or (
        host.endswith('.fbcdn.net') and host.startswith(('scontent', 'instagram'))
    )


def trusted_meta_video(value):
    if not isinstance(value, str) or len(value) > 4096:
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return (url.scheme == 'https' and re.fullmatch(r'[a-z0-9.-]+', url.netloc)
            and meta_host(url.netloc) and META_VIDEO_PATH.fullmatch(url.path))


def trusted_image_url(value, *, platform=None) -> bool:
    if not isinstance(value, str) or len(value) > 4096:
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    if url.scheme != 'https' or not re.fullmatch(r'[a-z0-9.-]+', url.netloc):
        return False
    if platform != 'meta' and url.netloc == 'pbs.twimg.com':
        return X_IMAGE_PATH.fullmatch(url.path) is not None
    return platform != 'x' and meta_host(url.netloc) and META_IMAGE_PATH.fullmatch(url.path) is not None


def shared_link(value: str) -> SharedLink | None:

    try:
        url = urlsplit(value.rstrip(').,!;'))
    except ValueError:
        return None
    if url.scheme not in ('http', 'https'):
        return None
    direct = url._replace(scheme='https', netloc=url.netloc.lower(), fragment='').geturl()
    if trusted_image_url(direct):
        return SharedLink('image', direct)
    ids = post_ids(value)
    if len(ids) == 1:
        return SharedLink('x', next(iter(ids)))
    host = url.netloc.lower()
    if host in INSTAGRAM_HOSTS:
        platform, canonical, match = 'instagram', 'www.instagram.com', INSTAGRAM_POST.fullmatch(url.path)
    elif host in THREADS_HOSTS:
        platform, canonical, match = 'threads', 'www.threads.com', THREADS_POST.fullmatch(url.path)
    else:
        return None
    if match or SHARE_PATH.fullmatch(url.path):
        return SharedLink(platform, f'https://{canonical}{url.path}', match[1] if match else '')
    return None


def x_photos(post: dict, post_id: str) -> list[str]:
    if str(post.get('id_str')) != post_id:
        return []
    links = [item.get('media_url_https') for item in post.get('mediaDetails') or []
             if item.get('type') == 'photo']
    links.extend(item.get('url') for item in post.get('photos') or [])
    images = {}
    for link in links:
        if trusted_image_url(link, platform='x'):
            path = urlsplit(link).path
            images.setdefault(re.split(r'[.:]', path, maxsplit=1)[0], link)
    return list(images.values())


class PostPayloads(HTMLParser):
    def __init__(self):
        super().__init__()
        self.payloads = []
        self.in_json = False
        self.canonical = ''

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script':
            self.in_json = attrs.get('type') == 'application/json'
        elif tag == 'link' and attrs.get('rel') == 'canonical':
            self.canonical = attrs.get('href', '')
        elif tag == 'meta' and attrs.get('property') == 'og:url' and not self.canonical:
            self.canonical = attrs.get('content', '')

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_json = False

    def handle_data(self, data):
        if self.in_json:
            try:
                self.payloads.append(json.loads(data))
            except (ValueError, RecursionError):
                pass


def objects(data):
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            yield value
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def image_url(item: dict) -> str | None:
    if item.get('media_type') != 1 and item.get('__typename') not in ('GraphImage', 'XIGPolarisImageMedia'):
        return None
    if item.get('is_video') or item.get('video_versions'):
        return None
    candidates = (item.get('image_versions2') or {}).get('candidates') or []
    for value in [candidate.get('url') for candidate in candidates] + [item.get('display_uri'), item.get('display_url')]:
        if trusted_image_url(value, platform='meta'):
            return value
    return None


def meta_photos(document: str, link: SharedLink) -> list[str]:
    page = PostPayloads()
    page.feed(document)
    canonical = shared_link(page.canonical) if page.canonical else None
    code = link.code or (canonical.code if canonical and canonical.platform == link.platform else '')
    if not code:
        return []
    best = []
    for item in objects(page.payloads):
        if code not in (item.get('code'), item.get('shortcode')):
            continue
        children = item.get('carousel_media')
        if not isinstance(children, list):
            edges = (item.get('edge_sidecar_to_children') or {}).get('edges') or []
            children = [edge.get('node') for edge in edges] or [item]
        urls = list(dict.fromkeys(url for child in children if isinstance(child, dict)
                                  if (url := image_url(child))))
        if len(urls) > len(best):
            best = urls
    return best


async def fetch_meta_photos(client, link: SharedLink) -> list[str]:
    for _ in range(4):
        async with client.stream('GET', link.target, headers={'User-Agent': 'Googlebot'}) as response:
            if response.is_redirect and response.headers.get('location'):
                target = shared_link(urljoin(link.target, response.headers['location']))
                if target is None or target.platform != link.platform or target.target == link.target:
                    return []
                if link.code and target.code != link.code:
                    return []
                link = target
                continue
            body = await read_limited(response, MAX_PAGE)
            return await asyncio.to_thread(meta_photos, body.decode('utf-8', 'replace'), link)
    return []


def fit_image(data: bytes, budget: int) -> bytes | None:
    with Image.open(io.BytesIO(data)) as source:
        if source.format not in ('JPEG', 'PNG', 'GIF', 'WEBP') or source.width * source.height > 32_000_000:
            return None
        if len(data) <= budget and source.format in ('JPEG', 'PNG', 'GIF'):
            source.verify()
            return data
        if getattr(source, 'is_animated', False):
            return None
        photo = ImageOps.exif_transpose(source).convert('RGBA')
        for side, quality in ((1600, 86), (1280, 78), (960, 70), (720, 60), (480, 55)):
            photo.thumbnail((side, side), Image.Resampling.LANCZOS)
            output = io.BytesIO()
            if photo.getchannel('A').getextrema() != (255, 255):
                photo.save(output, format='PNG', optimize=True)
                if output.tell() <= budget:
                    return output.getvalue()
            output = io.BytesIO()
            flattened = Image.new('RGB', photo.size, 'white')
            flattened.paste(photo, mask=photo.getchannel('A'))
            flattened.save(output, format='JPEG', quality=quality, optimize=True)
            if output.tell() <= budget:
                return output.getvalue()
    return None


async def load_images(client, urls: list[str]) -> list[bytes]:
    urls = list(dict.fromkeys(url for url in urls if trusted_image_url(url)))[:MAX_PHOTOS]
    if not urls:
        return []
    budget = MAX_BATCH // len(urls)
    parallel = asyncio.Semaphore(4)

    async def load(url):
        async with parallel:
            try:
                data = await fetch_limited(client, url, MAX_IMAGE_SOURCE)
                return await asyncio.to_thread(fit_image, data, budget)
            except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
                return None

    return [image for image in await asyncio.gather(*(load(url) for url in urls)) if image]
