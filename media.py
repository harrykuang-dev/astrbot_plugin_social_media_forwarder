"""Resolve X clips for QQ video delivery or GIF conversion."""
import asyncio
import json
import math
import os
import re
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .timing import measure

POST_HOSTS = {'x.com', 'www.x.com', 'mobile.x.com', 'twitter.com',
              'www.twitter.com', 'mobile.twitter.com'}
POST_PATH = re.compile(r'/(?:[a-zA-Z0-9_]{1,50}|i/web)/status/([0-9]{1,20})(?:/(?:video|photo)/[0-9]+)?/?')
URLS = re.compile(r'https?://[^\s<>"\[\]，。！？；、）】]+', re.I)
SYNDICATION = 'https://cdn.syndication.twimg.com/tweet-result'
MAX_SOURCE = 16 * 1024 * 1024
MAX_GIF = 6 * 1024 * 1024
MAX_QQ_VIDEO = 1536 * 1024 * 1024
PREFERRED_QQ_VIDEO = 16 * 1024 * 1024
MAX_DURATION = 30
SHORT_VIDEO_SECONDS = 10
GIF_CDN_PATH = re.compile(r'/tweet_video/[A-Za-z0-9_-]+\.mp4')
VIDEO_CDN_PATH = re.compile(r'/(?:amplify_video|ext_tw_video)/[0-9]+/(?:pu/)?vid/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.mp4')


def post_ids(text: str) -> set[str]:
    ids = set()
    for link in URLS.findall(text):
        try:
            url = urlsplit(link.rstrip(').,!;'))
            if url.netloc.lower() not in POST_HOSTS:
                continue
            match = POST_PATH.fullmatch(url.path)
            if match:
                ids.add(match[1])
        except ValueError:
            continue
    return ids


def syndication_token(post_id: str) -> str:

    number = int(post_id) / 1e15 * math.pi
    whole = int(number)
    alphabet = '0123456789abcdefghijklmnopqrstuvwxyz'
    digits = []
    while whole:
        whole, digit = divmod(whole, 36)
        digits.append(alphabet[digit])
    digits.reverse()
    fraction = number % 1
    for _ in range(14):
        fraction *= 36
        digit = int(fraction)
        digits.append(alphabet[digit])
        fraction -= digit
    return ''.join(digits).replace('0', '')


def x_duration(item: dict) -> float | None:
    duration = (item.get('video_info') or {}).get('duration_millis')
    if isinstance(duration, (int, float)) and duration > 0 and math.isfinite(duration):
        return duration / 1000
    return None


def media_sources(clips: list[dict]):
    formats = [('animated_gif', GIF_CDN_PATH), ('video', VIDEO_CDN_PATH)]
    for media_type, allowed_path in formats:
        for item in clips:
            if item.get('type') != media_type:
                continue
            info = item.get('video_info') or {}
            duration = x_duration(item)
            is_video = media_type == 'video'
            long_video = is_video and duration is not None and duration >= SHORT_VIDEO_SECONDS
            if not is_video and duration is not None and duration > MAX_DURATION:
                continue
            limit = MAX_QQ_VIDEO if long_video else MAX_SOURCE
            candidates = []
            for variant in info.get('variants', []):
                link = variant.get('url')
                if variant.get('content_type') != 'video/mp4' or not isinstance(link, str):
                    continue
                url = urlsplit(link)
                if url.scheme != 'https' or url.netloc != 'video.twimg.com' or not allowed_path.fullmatch(url.path):
                    continue
                bitrate = variant.get('bitrate') or 0
                estimate = bitrate * (duration or MAX_DURATION) / 8

                rank = bitrate if estimate < limit * 0.8 else -bitrate
                candidates.append((rank, link))
            if candidates:
                yield [link for _, link in sorted(set(candidates), reverse=True)], is_video, long_video


async def read_limited(response, limit: int) -> bytes:
    response.raise_for_status()
    if int(response.headers.get('content-length', '0')) > limit:
        raise ValueError('Response exceeds size limit')
    output = bytearray()
    async for chunk in response.aiter_bytes():
        if len(output) + len(chunk) > limit:
            raise ValueError('Response exceeds size limit')
        output.extend(chunk)
    return bytes(output)


async def fetch_limited(client, url, limit, **kwargs) -> bytes:
    async with client.stream('GET', url, **kwargs) as response:
        return await read_limited(response, limit)


async def media_command(*args: str) -> bytes:
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        output, _ = await process.communicate()
    except asyncio.CancelledError:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        raise
    if process.returncode:
        raise ValueError(f'{args[0]} rejected media')
    return output


async def probe(path: Path, container: str) -> dict:
    data = await media_command(
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', container,
        '-select_streams', 'v:0', '-show_entries',
        'stream=width,height,duration,nb_frames', '-of', 'json', str(path),
    )
    return json.loads(data)['streams'][0]


async def convert(source: Path, destination: Path, info: dict) -> bool:
    width, height = info['width'], info['height']
    duration = float(info['duration'])
    if not (0 < duration <= MAX_DURATION and 0 < width <= 1920 and 0 < height <= 1920):
        return False
    for size, fps, colors in ((480, 15, 256), (360, 12, 192), (240, 8, 96)):
        target_w = max(2, round(width * min(1, size / max(width, height))))
        target_h = max(2, round(height * min(1, size / max(width, height))))
        graph = (f'fps={fps}:round=up,scale={target_w}:{target_h}:flags=lanczos,split[a][b];'
                 f'[a]palettegen=max_colors={colors}[p];[b][p]paletteuse=dither=bayer')
        await media_command(
            'ffmpeg', '-v', 'error', '-nostdin', '-y', '-max_alloc', '67108864',
            '-protocol_whitelist', 'file', '-f', 'mov', '-threads', '1', '-i', str(source),
            '-filter_complex_threads', '1', '-filter_complex', graph,
            '-t', str(MAX_DURATION + 1), '-an', '-loop', '0', '-fs', str(MAX_GIF),
            '-threads', '1', '-f', 'gif', str(destination),
        )
        if not 6 < destination.stat().st_size < MAX_GIF:
            continue
        output = await probe(destination, 'gif')
        if int(output['nb_frames']) > 1 and float(output['duration']) >= duration - 1 / fps - .06:
            return True
    return False


async def fetch_x_post(client, post_id: str) -> dict:
    data = await fetch_limited(
        client, SYNDICATION, 512 * 1024,
        params={'id': post_id, 'token': syndication_token(post_id)},
    )
    post = json.loads(data)
    return post if isinstance(post, dict) and str(post.get('id_str')) == post_id else {}


async def fetch_reader(path: str, *, timeout: int) -> dict:
    socket_path = os.environ.get('ASTRBOT_MEDIA_READER_SOCKET')
    if not socket_path or not Path(socket_path).is_socket():
        return {}
    transport = httpx.AsyncHTTPTransport(uds=socket_path)
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(transport=transport, timeout=timeout, trust_env=False) as client:
                data = await fetch_limited(client, 'http://media-reader' + path, 512 * 1024)
        post = json.loads(data)
    except (httpx.HTTPError, OSError, TimeoutError, ValueError):
        return {}
    return post if isinstance(post, dict) else {}


async def validate_video_source(client, link: str) -> int | None:
    async with client.stream('GET', link, headers={'Range': 'bytes=0-15'}) as response:
        response.raise_for_status()
        size = (response.headers.get('content-range') or '').rpartition('/')[2]
        if not size.isdigit() and response.status_code == 200:
            size = response.headers.get('content-length', '')
        if size.isdigit() and int(size) > MAX_QQ_VIDEO:
            raise ValueError('Video exceeds the QQ upload limit')
        if response.headers.get('content-type', '').split(';', 1)[0] != 'video/mp4':
            raise ValueError('Media CDN did not return an MP4')
        return int(size) if size.isdigit() else None


async def pick_video_source(client, links: Iterable[str]) -> str | None:
    """Prefer the highest offered rendition within the upload size target."""
    fallback = None
    with measure('video_cdn_check'):
        try:
            async with asyncio.timeout(6):
                for link in dict.fromkeys(links):
                    try:
                        size = await validate_video_source(client, link)
                    except (httpx.HTTPError, ValueError):
                        continue
                    if size is None or size <= PREFERRED_QQ_VIDEO:
                        return link
                    if fallback is None or size < fallback[0]:
                        fallback = size, link
        except TimeoutError:
            pass
    return fallback[1] if fallback else None


async def prepare_motion(client, clip: dict, directory: Path, *, allow_gif: bool) -> Path | str | None:
    source = directory / 'source.mp4'
    animation = directory / 'animation.gif'
    for links, is_video, long_video in media_sources([clip]):
        if long_video:
            if selected := await pick_video_source(client, links):
                return selected
            continue
        for link in links:
            try:
                with measure('clip_download'):
                    source.write_bytes(await fetch_limited(client, link, MAX_SOURCE))
                with measure('clip_probe'):
                    info = await probe(source, 'mov')
                if is_video and float(info['duration']) >= SHORT_VIDEO_SECONDS:
                    return link
                if allow_gif:
                    with measure('gif_convert'):
                        if await convert(source, animation, info):
                            return animation
            except (httpx.HTTPError, OSError, ValueError, LookupError):
                continue
    return None
