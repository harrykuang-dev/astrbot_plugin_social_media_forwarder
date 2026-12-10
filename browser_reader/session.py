"""Resolve public post attachments from a guest Chromium session."""
from __future__ import annotations

import base64
import json
import re
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


POST_ID = re.compile(r'[0-9]{1,20}')
POST_RESPONSES = {'TweetDetail', 'TweetResultByRestId', 'TweetResultsByRestIds'}
IMAGE_PATH = re.compile(r'/media/[A-Za-z0-9_-]+\.[A-Za-z0-9]+')
VIDEO_PATH = re.compile(r'/(?:tweet_video|amplify_video|ext_tw_video)/[A-Za-z0-9_/-]+\.mp4')
INSTAGRAM_PATH = re.compile(r'/(?:[\w.]+/)?(?:p|reels?|tv)/([A-Za-z0-9_-]{1,24})/?', re.ASCII)
INSTAGRAM_SHARE = re.compile(r'/share/(?:[pr]/)?[A-Za-z0-9_-]{1,64}/?', re.ASCII)


def webdriver(base, path, data=None, timeout=12):
    request = Request(base + path, data=json.dumps(data).encode() if data is not None else None,
                      headers={'Content-Type': 'application/json'})
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)['value']


def objects(payload):
    pending = [payload]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            yield item
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)


def cdn_url(value, host, path):
    if not isinstance(value, str) or len(value) > 4096:
        return False
    url = urlsplit(value)
    return url.scheme == 'https' and url.netloc == host and path.fullmatch(url.path) is not None


def extract(payload, post_id):
    for result in objects(payload):
        if result.get('rest_id') != post_id or not isinstance(result.get('legacy'), dict):
            continue
        post = result['legacy']
        if not (post.get('id_str', post_id) == post_id and (post.get('full_text') is not None or 'extended_entities' in post)):
            continue
        author = ((result.get('core') or {}).get('user_results') or {}).get('result') or {}
        protected = (author.get('privacy') or {}).get('protected')
        if protected is None:
            protected = (author.get('legacy') or {}).get('protected')
        if protected is not False or any(result.get(key) for key in (
            'limitedActionResults', 'limited_actions', 'trusted_friends_info', 'exclusive_tweet_info',
        )):
            continue
        attachments = (post.get('extended_entities') or post.get('entities') or {}).get('media') or []
        media = []
        for item in attachments[:20]:
            kind = item.get('type')
            if kind == 'photo':
                image = item.get('media_url_https')
                if cdn_url(image, 'pbs.twimg.com', IMAGE_PATH):
                    media.append({'type': 'photo', 'media_url_https': image})
            elif kind in ('animated_gif', 'video'):
                info = item.get('video_info') or {}
                variants = [
                    {'url': v['url'], 'content_type': 'video/mp4', 'bitrate': v.get('bitrate') or 0}
                    for v in info.get('variants') or []
                    if v.get('content_type') == 'video/mp4' and cdn_url(v.get('url'), 'video.twimg.com', VIDEO_PATH)
                ]
                if variants:
                    media.append({'type': kind, 'video_info': {'variants': variants, 'duration_millis': info.get('duration_millis')}})
        return {'id_str': post_id, 'mediaDetails': media}
    return None


def instagram_item(item):
    is_video = item.get('media_type') == 2 or bool(item.get('video_versions'))
    variants = (item.get('video_versions') or []) if is_video else (
        (item.get('image_versions2') or {}).get('candidates') or []
    )
    return {'type': 'video' if is_video else 'image', 'urls': [
        candidate['url'] for candidate in variants[:6]
        if isinstance(candidate.get('url'), str) and len(candidate['url']) < 4096
    ]}


class Browser:
    def __init__(self, base: str):
        self.base = base.rstrip('/')
        self.sid = ''

    def start(self):
        if self.sid:
            try:
                self.call('/url', timeout=3)
                return
            except OSError:
                self.close()
        data = webdriver(self.base, '/session', {
            'capabilities': {'alwaysMatch': {
                'browserName': 'chrome', 'pageLoadStrategy': 'eager',
                'goog:loggingPrefs': {'performance': 'ALL'},
                'goog:chromeOptions': {'args': [
                    '--no-first-run', '--disable-sync', '--guest',
                    '--window-size=1210,820',
                ]},
            }},
        }, timeout=65)
        self.sid = data['sessionId']
        self.call('/timeouts', {'pageLoad': 12000, 'script': 5000})
        self.cdp('Network.enable', {'maxTotalBufferSize': 8000000, 'maxResourceBufferSize': 5000000})

    def call(self, command, data=None, timeout=12):
        return webdriver(self.base, '/session/' + self.sid + command, data, timeout=timeout)

    def cdp(self, command, params):
        return self.call('/goog/cdp/execute', {'cmd': command, 'params': params})

    def close(self):
        if self.sid:
            request = Request(f'{self.base}/session/{self.sid}', method='DELETE')
            self.sid = ''
            try:
                with urlopen(request, timeout=4):
                    pass
            except OSError:
                pass

    def instagram(self, path):
        requested = INSTAGRAM_PATH.fullmatch(path)
        if not requested and not INSTAGRAM_SHARE.fullmatch(path):
            raise ValueError('Invalid Instagram post path')
        self.start()
        original = self.call('/window')
        tab = self.call('/window/new', {'type': 'tab'})['handle']
        self.call('/window', {'handle': tab})
        try:
            self.call('/url', {'url': 'https://www.instagram.com' + path}, timeout=17)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                current = urlsplit(self.call('/url'))
                matched = INSTAGRAM_PATH.fullmatch(current.path)
                if current.netloc != 'www.instagram.com' or current.path.startswith('/accounts/login'):
                    return None
                if matched and (not requested or requested[1] == matched[1]):
                    code = matched[1]
                    scripts = self.call('/execute/sync', {'script': '''
if (document.querySelector('a[href^="/direct/inbox"]')) return [];
return Array.from(document.querySelectorAll('script[type="application/json"]'), s => s.textContent)
    .filter(s => s.includes(arguments[0]) && s.length < 3000000).slice(0, 12);
''', 'args': [code]})
                    for script in scripts:
                        try:
                            payload = json.loads(script)
                        except ValueError:
                            continue
                        for post in objects(payload):
                            if code not in (post.get('code'), post.get('shortcode')):
                                continue
                            owner = post.get('user') or post.get('owner') or {}
                            if owner.get('is_private') is not False or any(post.get(key) for key in (
                                'is_close_friends', 'is_close_friends_only', 'is_subscriber_only', 'is_exclusive',
                            )):
                                continue
                            media = post.get('carousel_media') or [post]
                            if any(item.get('video_versions') or item.get('image_versions2') for item in media):
                                return {'code': code, 'media': [instagram_item(item) for item in media[:20]]}
                time.sleep(.4)
            return None
        finally:
            try:
                request = Request(f'{self.base}/session/{self.sid}/window', method='DELETE')
                with urlopen(request, timeout=4):
                    pass
            finally:
                self.call('/window', {'handle': original}, timeout=4)

    def post_visible(self, post_id):
        script = '''
const [postId] = arguments;
if (location.origin !== 'https://x.com' || document.querySelector('[data-testid=SideNav_AccountSwitcher_Button]')) return false;
for (const article of document.querySelectorAll('article[data-testid="tweet"]')) {
    const time = article.querySelector('a[href] time');
    if (!time || !new URL(time.parentElement.href).pathname.endsWith('/status/' + postId)) continue;
    for (const media of article.querySelectorAll('[data-testid="tweetPhoto"] img, video')) {
        if (media.getClientRects().length && getComputedStyle(media).visibility === 'visible') return true;
    }
}
return false;
'''
        return bool(self.call('/execute/sync', {'script': script, 'args': [post_id]}))

    def post(self, post_id):
        if not POST_ID.fullmatch(post_id):
            raise ValueError('Invalid post ID')
        self.start()

        original = self.call('/window')
        tab = self.call('/window/new', {'type': 'tab'})['handle']
        self.call('/window', {'handle': tab})
        try:
            self.call('/se/log', {'type': 'performance'})
            self.call('/url', {'url': f'https://x.com/i/status/{post_id}'}, timeout=17)
            deadline = time.monotonic() + 10
            responses = {}
            post = None
            while time.monotonic() < deadline:
                for entry in self.call('/se/log', {'type': 'performance'}):
                    event = json.loads(entry['message']).get('message') or {}
                    params = event.get('params') or {}
                    req = params.get('requestId')
                    if event.get('method') == 'Network.responseReceived':
                        response = params.get('response') or {}
                        url = urlsplit(response.get('url', ''))
                        if (url.scheme == 'https' and url.netloc == 'x.com'
                                and url.path.startswith('/i/api/graphql/')
                                and url.path.rsplit('/', 1)[-1] in POST_RESPONSES):
                            responses[req] = True
                    if event.get('method') == 'Network.loadingFinished' and req in responses:
                        responses.pop(req)
                        content = self.cdp('Network.getResponseBody', {'requestId': req})
                        body = content['body']
                        if len(body) > 6_000_000:
                            continue
                        if content.get('base64Encoded'):
                            body = base64.b64decode(body)
                        candidate = extract(json.loads(body), post_id)
                        if candidate is not None:
                            post = candidate
                if post is not None and post['mediaDetails'] and self.post_visible(post_id):
                    return post
                time.sleep(.35)
            return None
        finally:
            try:
                request = Request(f'{self.base}/session/{self.sid}/window', method='DELETE')
                with urlopen(request, timeout=4):
                    pass
            finally:
                self.call('/window', {'handle': original}, timeout=4)
