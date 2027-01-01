from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import os
import re
import secrets
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import (TelegramAPIError, TelegramBadRequest, TelegramNetworkError,
                                TelegramRetryAfter, TelegramServerError)
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import config

import concurrent.futures

import aiohttp
import difflib
import functools
import hashlib
import http.cookiejar
import io
import random
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from importlib.metadata import version as installed_version
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from weakref import WeakKeyDictionary, WeakValueDictionary

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BusinessMessagesDeleted, FSInputFile, InputMediaPhoto
from sqlalchemy import BigInteger, Boolean, Integer, String, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

ADMIN_ID = config.ADMIN_ID
BOT_TOKEN = config.BOT_TOKEN
COOKIE_FILES = config.COOKIE_FILES
TELEGRAM_FILE_LIMIT_MB = config.TELEGRAM_FILE_LIMIT_MB
MAX_CONCURRENT_DOWNLOADS = config.MAX_CONCURRENT_DOWNLOADS
DOWNLOAD_TIMEOUT_SECONDS = config.DOWNLOAD_TIMEOUT_SECONDS
MAX_SLIDESHOW_IMAGES = config.MAX_SLIDESHOW_IMAGES
GREETING_COOLDOWN = config.GREETING_COOLDOWN
BOT_NAME = 'Message Manager'
VERSION = '1.0'
YTDLP_VERSION = installed_version('yt-dlp')

# Let yt-dlp discover runtimes installed beside the virtualenv interpreter.
os.environ['PATH'] = os.pathsep.join(dict.fromkeys([
    str(Path(sys.executable).parent), *os.environ.get('PATH', '').split(os.pathsep),
]))

def _music_normalize(value):
    value = unicodedata.normalize('NFKC', str(value)).casefold()
    value = re.sub('\\b(official|audio|video|lyrics|visualizer|vevo|topic)\\b', '', value)
    return ' '.join(re.findall('\\w+', value))

def _music_clean_metadata(artist, title):
    artist = re.sub('(?i)\\s*[-–—]\\s*topic$', '', artist).strip()
    title = re.sub('(?i)\\s*[\\[(](official|audio|video|lyrics|visualizer)[^\\])]*[\\])]', '', title).strip()
    for separator in (' - ', ' — ', ' – '):
        if separator in title:
            left, right = title.split(separator, 1)
            if _music_normalize(left) == _music_normalize(artist) or _music_normalize(artist).endswith('records') or (not artist):
                artist, title = (left.strip(), right.strip())
            break
    return (artist[:128], title[:128])

def _music_score(artist, title, candidate):
    a = difflib.SequenceMatcher(None, _music_normalize(artist), _music_normalize(candidate['artist'])).ratio()
    t = difflib.SequenceMatcher(None, _music_normalize(title), _music_normalize(candidate['title'])).ratio()
    return (a + t) / 2 if a >= 0.78 and t >= 0.78 else 0

def _music_allowed(url, kind):
    u = urllib.parse.urlsplit(url)
    host = (u.hostname or '').lower()
    if u.scheme != 'https' or u.username or u.password or (u.port not in (None, 443)):
        raise ValueError('Неверный адрес каталога')
    allowed = host in {'itunes.apple.com', 'api.deezer.com'} if kind == 'json' else host.endswith('.mzstatic.com') or host.endswith('.dzcdn.net') or host in {'i.ytimg.com', 'img.youtube.com'}
    if not allowed:
        raise ValueError('Неподдерживаемый источник обложки')

def _music_fetch(url, kind, limit):

    class Redirect(urllib.request.HTTPRedirectHandler):

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            _music_allowed(newurl, kind)
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    _music_allowed(url, kind)
    req = urllib.request.Request(url, headers={'User-Agent': 'MessageManager/1.0 (music metadata)'})
    with urllib.request.build_opener(Redirect()).open(req, timeout=6) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Слишком большая обложка')
    return json.loads(raw) if kind == 'json' else raw

def _music_catalogue(artist, title):
    query = urllib.parse.quote(artist + ' ' + title)
    candidates = []
    try:
        data = _music_fetch('https://itunes.apple.com/search?term=' + query + '&entity=song&limit=12', 'json', 1000000)
        for r in data.get('results', []):
            image = r.get('artworkUrl100', '')
            if image:
                candidates.append({'source': 'itunes', 'artist': r.get('artistName', ''), 'title': r.get('trackName', ''), 'image': re.sub('/\\d+x\\d+(bb)?\\.', '/1200x1200\\1.', image), 'duration': (r.get('trackTimeMillis') or 0) / 1000})
    except Exception:
        pass
    try:
        data = _music_fetch('https://api.deezer.com/search?q=' + query + '&limit=10', 'json', 1000000)
        for r in data.get('data', []):
            image = r.get('album', {}).get('cover_xl') or r.get('album', {}).get('cover_big')
            if image:
                candidates.append({'source': 'deezer', 'artist': r.get('artist', {}).get('name', ''), 'title': r.get('title', ''), 'image': image, 'duration': r.get('duration', 0)})
    except Exception:
        pass
    return candidates

def _music_attach_cover(directory, image):
    from PIL import Image, ImageOps
    root = Path(directory)
    with Image.open(io.BytesIO(image)) as source:
        if source.width * source.height > 20000000:
            raise ValueError('Слишком большое изображение')
        if min(source.size) < 150:
            raise ValueError('Недостаточное разрешение')
        picture = ImageOps.exif_transpose(source).convert('RGB')
        picture.thumbnail((1200, 1200))
        picture.save(root / 'cover.jpg', 'JPEG', quality=92)
        picture.thumbnail((320, 320))
        picture.save(root / 'thumbnail.jpg', 'JPEG', quality=85, optimize=True)
    output = root / 'covered.mp3'
    result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(root / 'track.mp3'), '-i', str(root / 'cover.jpg'), '-map', '0:a:0', '-map', '1:v:0', '-map_metadata', '0', '-c:a', 'copy', '-c:v', 'mjpeg', '-id3v2_version', '3', '-metadata:s:v', 'title=Album cover', '-metadata:s:v', 'comment=Cover (front)', '-disposition:v:0', 'attached_pic', str(output)], capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError('Не удалось встроить обложку')
    streams = json.loads(subprocess.run(['ffprobe', '-v', 'quiet', '-show_streams', '-of', 'json', str(output)], capture_output=True, check=True, timeout=10).stdout).get('streams', [])
    if not any((x.get('disposition', {}).get('attached_pic') for x in streams)):
        raise ValueError('В MP3 отсутствует attached_pic')
    output.replace(root / 'track.mp3')

def _music_resolve_cover(directory, artist, title, diagnostic=None, info=None):
    diagnostic = diagnostic if diagnostic is not None else {}
    info = info or {}
    artist, title = _music_clean_metadata(artist, title)
    candidates = _music_catalogue(artist, title)
    duration = float(info.get('duration') or 0)
    ranked = []
    for c in candidates:
        value = _music_score(artist, title, c)
        if duration and c['duration'] and (abs(duration - c['duration']) > max(20, duration * 0.12)):
            continue
        if value >= 0.86:
            ranked.append((value, c))
    for value, c in sorted(ranked, key=lambda pair: pair[0], reverse=True):
        try:
            _music_attach_cover(directory, _music_fetch(c['image'], 'image', 8000000))
            diagnostic.update(source=c['source'], score=round(value, 3), embedded=True, matched_title=c['title'], matched_artist=c['artist'])
            return True
        except Exception:
            continue
    diagnostic.update(embedded=False, reason='Нет достаточно точного совпадения в доступных каталогах')
    return False

def _music_edit_tags(source, output, title, artist):
    if not title.strip() or len(title) > 128 or len(artist) > 128:
        raise ValueError('Название 1–128 символов, исполнитель до 128 символов.')
    result = subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-y', '-i', str(source), '-map', '0:a:0', '-map', '0:v?', '-c', 'copy', '-id3v2_version', '3', '-metadata', 'title=' + title, '-metadata', 'artist=' + artist, str(output)], capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError('Не удалось обновить теги MP3')

# topic_store — встроено в main.py
def safe_error(value):
    text = re.sub(r'\x1b\[[0-9;]*m', '', str(value))
    text = re.sub(r'https?://\S+', '<url>', text)
    text = re.sub(r'(?i)(cookie|authorization|password|token|api_hash)\s*[:=]\s*\S+', r'\1=<hidden>', text)
    text = re.sub(r'\b[0-9]{6,}:[A-Za-z0-9_-]{20,}\b', '<token>', text)
    return ' '.join(text.split())[:1600]


class SafeLogger:
    def __init__(self):
        self.messages = []
    def debug(self, message):
        pass
    def warning(self, message):
        self.messages.append(safe_error(message))
        self.messages = self.messages[-4:]
    error = warning



@functools.lru_cache(maxsize=1)
def _youtube_js_runtimes() -> dict[str, dict[str, str]]:
    runtimes = {}
    candidates = (
        ('deno', 'deno', '--version', r'^deno\s+(\d+\.\d+\.\d+)', (2, 3, 0)),
        ('node', 'node', '--version', r'^v(\d+\.\d+\.\d+)', (22, 0, 0)),
        ('bun', 'bun', '--version', r'^(\d+\.\d+\.\d+)', (1, 2, 11)),
        ('quickjs', 'qjs', '--help', r'^QuickJS(-ng)?\s+version\s+(\d+[-.]\d+[-.]\d+)', (2023, 12, 9)),
        ('quickjs', 'quickjs', '--help', r'^QuickJS(-ng)?\s+version\s+(\d+[-.]\d+[-.]\d+)', (2023, 12, 9)),
    )
    for name, executable, arg, pattern, minimum in candidates:
        path = shutil.which(executable)
        if not path or name in runtimes:
            continue
        try:
            result = subprocess.run([path, arg], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            continue
        acceptable = (0, 1) if name == 'quickjs' else (0,)
        if result.returncode not in acceptable:
            continue
        match = re.search(pattern, result.stdout + '\n' + result.stderr, re.MULTILINE)
        if not match:
            continue
        version = tuple(int(part) for part in re.split(r'[-.]', match.groups()[-1]))
        if (name == 'quickjs' and match.group(1) == '-ng') or version >= minimum:
            runtimes[name] = {'path': path}
    return runtimes


def music_execute(request):
    from yt_dlp import YoutubeDL
    logger = SafeLogger()
    options = {
        'logger': logger,
        'quiet': True, 'no_warnings': True, 'noplaylist': True,
        'socket_timeout': 12, 'retries': 1, 'fragment_retries': 1,
        'extractor_retries': 1, 'concurrent_fragment_downloads': 1,
        'cachedir': False,
    }
    available = _youtube_js_runtimes()
    runtimes = {name: available[name] for name in ('deno', 'node') if name in available}
    if runtimes:
        options['js_runtimes'] = runtimes
    if request['action'] == 'download':
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
            raise ValueError('FFmpeg/ffprobe недоступны в PATH процесса.')
        if not runtimes:
            raise ValueError('Для музыки нужен Deno 2.3+ или Node.js 22+. Повторно запустите установщик.')
    cookie = request.get('cookie')
    if cookie and Path(cookie).is_file():
        options['cookiefile'] = cookie
    if request['action'] == 'search':
        options['extract_flat'] = 'in_playlist'
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info('ytsearch5:' + request['query'], download=False)
        return {'tracks': [
            {'id': e['id'], 'title': str(e.get('title') or 'Трек')[:160],
             'artist': str(e.get('uploader') or e.get('channel') or '')[:120],
             'duration': e.get('duration')}
            for e in info.get('entries', []) if e and re.fullmatch(r'[\w-]{11}', e.get('id', ''))
            and e.get('live_status') not in ('is_live', 'is_upcoming')
            and (e.get('duration') or 0) <= request['max_duration']
        ]}
    if not re.fullmatch(r'[\w-]{11}', request['id']):
        raise ValueError('Invalid media ID')
    def reject(info, *, incomplete=False):
        if info.get('is_live') or info.get('live_status') in ('is_live', 'is_upcoming'):
            return 'Live stream'
        if (info.get('duration') or 0) > request['max_duration']:
            return 'Track too long'
    def limit(progress):
        if (progress.get('downloaded_bytes') or 0) > request['max_bytes']:
            raise ValueError('File too large')
    options.update({
        'format': 'bestaudio/best', 'outtmpl': str(Path(request['directory']) / 'track.%(ext)s'),
        'max_filesize': request['max_bytes'], 'match_filter': reject,
        'progress_hooks': [limit], 'writethumbnail': False,
        'postprocessor_args': {'ffmpeg': ['-threads', '1']},
        'postprocessors': [
            {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3', 'preferredquality': '192'},
            {'key': 'FFmpegMetadata', 'add_metadata': True},
        ],
    })
    with YoutubeDL(options) as ydl:
        info = ydl.extract_info('https://www.youtube.com/watch?v=' + request['id'], download=True)
    path = Path(request['directory']) / 'track.mp3'
    if not info or not path.is_file() or not 0 < path.stat().st_size <= request['max_bytes']:
        raise ValueError('No MP3 or file too large')
    title = str(info.get('track') or info.get('title') or request.get('title') or 'Трек')[:128]
    artist = str(info.get('artist') or info.get('creator') or ((info.get('artists') or [''])[0]) or request.get('artist') or info.get('uploader') or '')[:128]
    if not info.get('artist') and not info.get('creator') and ' - ' in title:
        artist,title=[v.strip() for v in title.split(' - ',1)]
    diagnostic = {}

    artist,title=_music_clean_metadata(artist,title)
    cover = _music_resolve_cover(request['directory'], artist, title, diagnostic,info)
    if cover:
        title=diagnostic.get('matched_title',title);artist=diagnostic.get('matched_artist',artist)
    return {'title': title, 'artist': artist,
            'duration': int(info.get('duration') or 0), 'cover': cover, 'cover_diagnostic': diagnostic}



if __name__ == '__main__' and sys.argv[1:2] == ['--music-worker']:
    for key in list(os.environ):
        if key.lower().endswith('_proxy'):
            os.environ.pop(key)
    request = json.loads(Path(sys.argv[2]).read_text())
    try:
        result = music_execute(request)
    except Exception as exc:
        result = {'error': type(exc).__name__, 'detail': safe_error(exc)}
    Path(sys.argv[3]).write_text(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0)


BASE_DIR = Path(__file__).resolve().parent
ROOT = BASE_DIR
log = logger = logging.getLogger(__name__)
MSK = timezone(timedelta(hours=3))


def database_path(root=BASE_DIR):
    return Path(root) / 'database.db'


def configure_logging():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
        handlers=[
            RotatingFileHandler(BASE_DIR / 'log.log', maxBytes=2_000_000, backupCount=2, encoding='utf-8'),
            logging.StreamHandler(sys.stdout),
        ],
    )


def is_anonymous_forum_message(message: types.Message) -> bool:
    sender = message.sender_chat
    thread = message.message_thread_id
    return bool(
        sender and message.chat.type == 'supergroup'
        and sender.id == message.chat.id == config.FORUM_CHAT_ID
        and not message.is_automatic_forward
        and thread and thread in (config.MUSIC_TOPIC_ID, config.IDEAS_TOPIC_ID)
    )


class AllowedUserMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, 'from_user', None)
        if user and not user.is_bot and user.id in ADMIN_ID:
            return await handler(event, data)
        if isinstance(event, types.Message) and is_anonymous_forum_message(event):
            return await handler(event, data)
        return None


REPLACEMENTS = {'а': '@', 'б': 'b', 'в': 'v', 'г': 'g', 'д': '9', 'е': '3', 'з': 'z', 'и': '1', 'к': 'k', 'л': 'l', 'м': 'm', 'ж': '#', 'н': 'n', 'о': '0', 'п': '5', 'р': 'p', 'с': 's', 'т': 't', 'у': 'y', 'ф': 'f', 'х': 'x', 'ц': 'c', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ы': 'bl', 'э': 'e', 'ю': 'u', 'я': 'ya', 'a': '@', 'b': 'б', 'v': 'в', 'g': 'г', 'd': '9', 'e': '3', 'z': 'з', 'k': 'к', 'l': 'л', 'm': 'м', 'h': 'х', 'o': '0', 'p': 'п', 'r': 'р', 's': 'с', 't': 'т', 'u': 'у', 'f': 'ф', 'sch': 'ш', 'ch': 'ч', 'А': '@', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': '9', 'Е': '3', 'З': 'Z', 'И': '1', 'К': 'K', 'Л': 'L', 'М': 'M', 'Ж': '#', 'Н': 'N', 'О': '0', 'П': '5', 'Р': 'P', 'С': 'S', 'Т': 'T', 'У': 'Y', 'Ф': 'F', 'Х': 'X', 'Ц': 'C', 'Ч': 'CH', 'Ш': 'SH', 'Щ': 'SCH', 'Ы': 'BL', 'Э': 'E', 'Ю': 'U', 'Я': 'YA', 'A': '@', 'B': 'Б', 'V': 'В', 'G': 'Г', 'D': '9', 'E': '3', 'Z': 'З', 'K': 'К', 'L': 'Л', 'M': 'М', 'H': 'Х', 'O': '0', 'P': 'П', 'R': 'Р', 'S': 'С', 'T': 'Т', 'U': 'У', 'F': 'Ф', 'SCH': 'Ш', 'CH': 'Ч'}


def encrypt_message(text: str, rng=None) -> str:
    rng = rng or random.SystemRandom()
    matches = list(re.finditer(r"[^\W\d_]+", text, re.UNICODE))
    eligible = [i for i, match in enumerate(matches) if any(c in REPLACEMENTS for c in match.group())]
    count = min(len(eligible), int(len(eligible) * 0.7 + 0.5))
    chosen = set(rng.sample(eligible, count))
    pieces, end = [], 0
    for i, match in enumerate(matches):
        pieces.append(text[end:match.start()])
        word = list(match.group())
        if i in chosen:
            positions = [j for j, char in enumerate(word) if char in REPLACEMENTS]
            for j in rng.sample(positions, min(len(positions), max(1, len(word) // 3))):
                word[j] = REPLACEMENTS[word[j]]
        pieces.append("".join(word))
        end = match.end()
    pieces.append(text[end:])
    return "".join(pieces)


def menu_html_pages(text, limit):
    """Split rendered HTML, keeping tags/entities balanced and every character."""
    class Splitter(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=False)
            self.pages, self.parts, self.tags, self.size = [], [], [], 0
        def flush(self):
            if not self.size:
                return
            self.pages.append(''.join(self.parts) + ''.join('</'+tag+'>' for tag, raw in reversed(self.tags)))
            self.parts = [raw for tag, raw in self.tags]
            self.size = 0
        def handle_starttag(self, tag, attrs):
            raw = self.get_starttag_text()
            if tag == 'br':
                self.handle_data('\n')
                return
            self.parts.append(raw)
            self.tags.append((tag, raw))
        def handle_endtag(self, tag):
            if self.tags and self.tags[-1][0] == tag:
                self.parts.append('</'+tag+'>')
                self.tags.pop()
        def unit(self, value, raw):
            size = len(value.encode('utf-16-le')) // 2
            if self.size + size > limit:
                self.flush()
            self.parts.append(raw)
            self.size += size
        def handle_data(self, data):
            for char in data:
                self.unit(char, html.escape(char, quote=False))
        def handle_entityref(self, name):
            raw = '&'+name+';'
            self.unit(html.unescape(raw), raw)
        def handle_charref(self, name):
            raw = '&#'+name+';'
            self.unit(html.unescape(raw), raw)
    parser = Splitter()
    parser.feed(text or '—')
    parser.close()
    parser.flush()
    return parser.pages or ['—']


COVER_ROOT = 'https://raw.githubusercontent.com/mynameisvyach/MessagesManager/main/design'
COVER_URLS = {
    section: f'{COVER_ROOT}/{filename}.jpg'
    for section, filename in {
        'greetings': 'greetings',
        'give_id': 'contacts',
        'echo': 'attachments',
        'encrypted_msg': 'text',
        'updates': 'updates',
    }.items()
}


class MenuScreens:
    """One editable screen per owner/section; never intercept send_message globally."""
    def __init__(self, bot):
        self.bot, self.entries, self.locks = bot, {}, {}
        self.cover_file_ids: dict[str, str] = {}

    def bind(self, uid, section, message):
        if not message or getattr(message.chat, 'id', None) != uid:
            return
        old = self.entries.get((uid, section))
        if old and old['message'].message_id == message.message_id:
            return
        self.entries[(uid, section)] = {
            'message': message, 'token': None,
            'cover_url': COVER_URLS.get(section) if message.photo else None,
        }

    def current(self, uid, section):
        return self.entries.get((uid, section))

    @staticmethod
    def unavailable(exc):
        detail = str(exc).lower()
        return any(part in detail for part in (
            'message to edit not found', "message can't be edited", 'message_id_invalid',
            'message identifier is not specified', 'there is no text in the message',
            'there is no caption in the message', 'message is not a media message', 'there is no media in the message',
        ))

    def markup(self, entry, page):
        rows = [list(row) for row in (entry['markup'].inline_keyboard if entry['markup'] else [])]
        if len(entry['pages']) > 1:
            nav = []
            if page:
                nav.append(InlineKeyboardButton(text='←', callback_data=f'ui:{entry["token"]}:{page-1}'))
            nav.append(InlineKeyboardButton(text=f'{page+1}/{len(entry["pages"])}',callback_data=f'ui:{entry["token"]}:{page}'))
            if page+1 < len(entry['pages']):
                nav.append(InlineKeyboardButton(text='→', callback_data=f'ui:{entry["token"]}:{page+1}'))
            rows.append(nav)
        return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None

    async def write(self, uid, entry, page, previous=None):
        text, markup = entry['pages'][page], self.markup(entry, page)
        old = previous.get('message') if previous else None
        cover_url = entry['cover_url']
        if old and previous.get('cover_url') == cover_url:
            try:
                if cover_url:
                    result = await self.bot.edit_message_caption(
                        chat_id=uid, message_id=old.message_id, caption=text, parse_mode='HTML', reply_markup=markup
                    )
                else:
                    result = await self.bot.edit_message_text(
                        text, chat_id=uid, message_id=old.message_id, parse_mode='HTML', reply_markup=markup
                    )
                if result is not None:
                    entry['message'] = old if isinstance(result,bool) else result
                    return entry['message']
            except TelegramBadRequest as exc:
                if 'message is not modified' in str(exc).lower():
                    entry['message'] = old
                    return old
                if not self.unavailable(exc):
                    raise  # No duplicate messages on invalid HTML/rate limits/network failures.
        result = await self.send_cover(uid, cover_url, text, markup) if cover_url else None
        if result is None:
            entry['cover_url'] = None
            result = await self.bot.send_message(uid, text, parse_mode='HTML', reply_markup=markup)
        entry['message'] = result
        if old:
            try:
                await self.bot.delete_message(uid, old.message_id)
            except TelegramBadRequest:
                try:
                    await self.bot.edit_message_reply_markup(chat_id=uid,message_id=old.message_id,reply_markup=None)
                except TelegramBadRequest:
                    pass
        return result

    async def send_cover(self, uid, url, text, markup):
        try:
            if file_id := self.cover_file_ids.get(url):
                try:
                    return await self.bot.send_photo(uid, file_id, caption=text, parse_mode='HTML', reply_markup=markup)
                except TelegramBadRequest:
                    self.cover_file_ids.pop(url, None)
            message = await self.bot.send_photo(uid, url, caption=text, parse_mode='HTML', reply_markup=markup)
        except TelegramBadRequest as exc:
            log.warning('Не удалось отправить обложку %s: %s', url.rsplit('/', 1)[-1], type(exc).__name__)
            return None
        self.cover_file_ids[url] = message.photo[-1].file_id
        return message

    async def show(self, uid, section, text, *, reply_markup=None, message=None, parse_mode='HTML'):
        key = (uid, section)
        async with self.locks.setdefault(key, asyncio.Lock()):
            if message:
                self.bind(uid, section, message)
            previous = self.entries.get(key)
            value = text if parse_mode == 'HTML' else html.escape(text, quote=False)
            cover_url = COVER_URLS.get(section)
            entry = {'pages': menu_html_pages(value, 1000 if cover_url else 4000),
                     'markup': reply_markup, 'token': secrets.token_hex(8), 'cover_url': cover_url}
            result = await self.write(uid, entry, 0, previous)
            self.entries[key] = entry
            return result

    async def page(self, uid, callback):
        try:
            _, token, index = callback.data.split(':')
            index = int(index)
        except (ValueError,AttributeError):
            await callback.answer('Некорректная страница',show_alert=True)
            return
        found = next(((key,e) for key,e in self.entries.items() if key[0]==uid and e.get('token')==token),None)
        if not found or not callback.message or found[1]['message'].message_id != callback.message.message_id:
            await callback.answer('Экран устарел. Открой раздел заново.')
            return
        key, entry = found
        async with self.locks.setdefault(key,asyncio.Lock()):
            if self.entries.get(key) is not entry or not 0<=index<len(entry['pages']):
                await callback.answer('Экран устарел.')
                return
            await callback.answer()
            await self.write(uid,entry,index,entry)


_MENU_SCREENS = WeakKeyDictionary()
def menu_screens(bot):
    if bot not in _MENU_SCREENS:
        _MENU_SCREENS[bot] = MenuScreens(bot)
    return _MENU_SCREENS[bot]


async def menu_screen(bot, uid, section, text, **kwargs):
    return await menu_screens(bot).show(uid, section, text, **kwargs)


def echo_details(message):
    text = message.text or message.caption or ''
    lines = []
    for entity in message.entities or message.caption_entities or []:
        if entity.type == 'custom_emoji':
            fallback = entity.extract_from(text)
            lines.append(f'<tg-emoji emoji-id="{entity.custom_emoji_id}">{html.escape(fallback)}</tg-emoji>')
    if message.sticker:
        sticker = message.sticker
        if sticker.custom_emoji_id:
            lines.append(f'<tg-emoji emoji-id="{sticker.custom_emoji_id}">{html.escape(sticker.emoji or "🙂")}</tg-emoji>')
        lines += ['Тип: стикер', 'file_id: ' + sticker.file_id, 'file_unique_id: ' + sticker.file_unique_id,
                  f'Размеры: {sticker.width}×{sticker.height}',
                  f'Анимированный: {sticker.is_animated}; видео: {sticker.is_video}']
        if sticker.premium_animation:
            lines.append('Premium animation file_id: ' + sticker.premium_animation.file_id)
        if sticker.set_name:
            prefix = 'addemoji' if sticker.custom_emoji_id else 'addstickers'
            lines.append(f'<a href="https://t.me/{prefix}/{html.escape(sticker.set_name, quote=True)}">Набор</a>')
        lines.append('Отправка: send_sticker(chat_id, sticker=file_id)')
    if message.animation:
        a = message.animation
        lines += ['Тип: GIF / анимация', 'file_id: ' + a.file_id, 'file_unique_id: ' + a.file_unique_id,
                  f'Размеры: {a.width}×{a.height}; длительность: {a.duration} с',
                  'Отправка: send_animation(chat_id, animation=file_id)']
    elif message.document and message.document.mime_type == 'image/gif':
        d = message.document
        lines += ['GIF прислан как документ.', 'file_id: ' + d.file_id,
                  'file_unique_id: ' + d.file_unique_id,
                  'Отправка без скачивания: send_document(chat_id, document=file_id)']
    return '\n'.join(dict.fromkeys(lines))


# Backups run in the bot event loop, sharing the registered user sessions.
async def run_process(*args, shell=False, timeout=60):
    """Ограниченный вывод; при отмене завершается вся группа процессов."""
    factory = asyncio.create_subprocess_shell if shell else asyncio.create_subprocess_exec
    process = await factory(*args, stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
                            env={**os.environ, 'LC_ALL': 'C'})
    output = bytearray()

    async def drain():
        while chunk := await process.stdout.read(8192):
            if len(output) < 65536:
                output.extend(chunk[:65536-len(output)])
        await process.wait()
    try:
        await asyncio.wait_for(drain(), timeout)
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        raise
    return process.returncode, output.decode('utf-8', errors='replace')

def _idea_units(text):
    return len(text.encode('utf-16-le')) // 2

def _idea_clean(text):
    text = str(text).strip()
    text = re.sub('^\\s*\\d+[.)]\\s*', '', text)
    if not text:
        raise ValueError('Пункт не может быть пустым.')
    if _idea_units(text) > 3650:
        raise ValueError('Один пункт слишком длинный для сообщения Telegram. Исходник сохранён: сократите пункт до 3650 символов UTF-16 или разделите его осознанно на отдельные пункты.')
    return text

def _idea_pack(items, limit=3900):
    pages = []
    batch = []
    used = 0
    for number, item in enumerate(items, 1):
        plain = f"{number}) {item['text']}"
        size = _idea_units(plain)
        if size > limit:
            raise ValueError('Пункт не помещается целиком.')
        if batch and (used + 2 + size > limit or len(batch) >= 12):
            pages.append(batch)
            batch = []
            used = 0
        batch.append({'id': item['id'], 'rev': item['rev'], 'number': number, 'html': '<b>' + html.escape(plain) + '</b>'})
        used += size + (2 if used else 0)
    if batch:
        pages.append(batch)
    return pages

class _IdeaStore:

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript('PRAGMA journal_mode=WAL;\nCREATE TABLE IF NOT EXISTS ideas(id INTEGER PRIMARY KEY AUTOINCREMENT,text TEXT NOT NULL,rev INTEGER NOT NULL DEFAULT 1,author INTEGER NOT NULL,source_chat INTEGER NOT NULL,source_message INTEGER NOT NULL,created INTEGER NOT NULL,UNIQUE(source_chat,source_message));\nCREATE TABLE IF NOT EXISTS board(page INTEGER PRIMARY KEY,message_id INTEGER NOT NULL,content TEXT NOT NULL);\nCREATE TABLE IF NOT EXISTS pending(token TEXT PRIMARY KEY,owner INTEGER NOT NULL,chat INTEGER NOT NULL,thread INTEGER NOT NULL,kind TEXT NOT NULL,item TEXT NOT NULL,rev INTEGER NOT NULL DEFAULT 0,prompt INTEGER NOT NULL DEFAULT 0,expires INTEGER NOT NULL);\nCREATE TABLE IF NOT EXISTS tracks(token TEXT PRIMARY KEY,owner INTEGER NOT NULL,chat INTEGER NOT NULL,thread INTEGER NOT NULL,meta TEXT NOT NULL,message_id INTEGER NOT NULL DEFAULT 0,created INTEGER NOT NULL);\n')
        self.path.chmod(384)

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.path, timeout=15)
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def items(self):
        with self.db() as c:
            return [dict(r) for r in c.execute('SELECT * FROM ideas ORDER BY id')]

    def add(self, text, author, chat, message):
        text = _idea_clean(text)
        with self.db() as c:
            c.execute('INSERT OR IGNORE INTO ideas(text,author,source_chat,source_message,created) VALUES(?,?,?,?,?)', (text, author, chat, message, int(time.time())))
            return c.execute('SELECT id FROM ideas WHERE source_chat=? AND source_message=?', (chat, message)).fetchone()[0]

    def item(self, identity):
        with self.db() as c:
            r = c.execute('SELECT * FROM ideas WHERE id=?', (identity,)).fetchone()
            return dict(r) if r else None

    def change(self, identity, rev, text=None, delete=False):
        with self.db() as c:
            if delete:
                result = c.execute('DELETE FROM ideas WHERE id=? AND rev=?', (identity, rev))
            else:
                result = c.execute('UPDATE ideas SET text=?,rev=rev+1 WHERE id=? AND rev=?', (_idea_clean(text), identity, rev))
            if result.rowcount != 1:
                raise ValueError('Пункт уже изменился. Откройте его заново.')

    def pages(self):
        with self.db() as c:
            return [dict(r) for r in c.execute('SELECT * FROM board ORDER BY page')]

    def page(self, index, message, content):
        with self.db() as c:
            c.execute('INSERT OR REPLACE INTO board VALUES(?,?,?)', (index, message, content))

    def remove_pages(self, first):
        with self.db() as c:
            c.execute('DELETE FROM board WHERE page>=?', (first,))

    def pending(self, owner, chat, thread, kind, item, rev=0, prompt=0, ttl=600):
        token = secrets.token_hex(8)
        with self.db() as c:
            c.execute('DELETE FROM pending WHERE expires<?', (int(time.time()),))
            c.execute('INSERT INTO pending VALUES(?,?,?,?,?,?,?,?,?)', (token, owner, chat, thread, kind, str(item), rev, prompt, int(time.time()) + ttl))
        return token

    def waiting(self, owner, chat, reply):
        with self.db() as c:
            r = c.execute('SELECT * FROM pending WHERE owner=? AND chat=? AND prompt=? AND expires>?', (owner, chat, reply, int(time.time()))).fetchone()
            return dict(r) if r else None

    def waiting_anonymous(self, chat, thread, reply):
        with self.db() as c:
            row = c.execute(
                "SELECT * FROM pending WHERE chat=? AND thread=? AND prompt=? "
                "AND kind IN ('idea','music') AND expires>?",
                (chat, thread, reply, int(time.time())),
            ).fetchone()
            return dict(row) if row else None

    def take(self, token, owner, chat):
        with self.db() as c:
            r = c.execute('SELECT * FROM pending WHERE token=? AND owner=? AND chat=? AND expires>?', (token, owner, chat, int(time.time()))).fetchone()
            if r:
                c.execute('DELETE FROM pending WHERE token=?', (token,))
            return dict(r) if r else None

    def track(self, token):
        with self.db() as c:
            r = c.execute('SELECT * FROM tracks WHERE token=?', (token,)).fetchone()
            return dict(r) if r else None

    def save_track(self, token, owner, chat, thread, meta, message):
        with self.db() as c:
            c.execute('INSERT OR REPLACE INTO tracks VALUES(?,?,?,?,?,?,?)', (token, owner, chat, thread, json.dumps(meta, ensure_ascii=False), message, int(time.time())))

def _forum_markup(rows):
    from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])

def _forum_thread_of(message):
    return int(getattr(message, 'message_thread_id', 0) or 0)

def _forum_music_buttons(token, editing=False):
    if editing:
        return _forum_markup([[('Название', 'me:title:' + token), ('Исполнитель', 'me:artist:' + token)], [('Обложка', 'me:cover:' + token)], [('Назад', 'me:back:' + token)]])
    return _forum_markup([[('Всё верно', 'me:confirm:' + token), ('Изменить', 'me:change:' + token)]])

class BotExtensions:

    def __init__(self, root, admins, config, tools):
        self.root = Path(root)
        self.admins = set(admins)
        self.config = config
        self.tools = tools
        self.store = _IdeaStore(self.root / 'extensions.sqlite3')
        self.board_lock = asyncio.Lock()
        self.track_locks = {}
        self.background = set()
        self.rate = {}
        self.group = int(config.FORUM_CHAT_ID)
        self.music_topic = int(config.MUSIC_TOPIC_ID)
        self.ideas_topic = int(config.IDEAS_TOPIC_ID)
        self.prune()

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)

        def done(t):
            self.background.discard(t)
            if not t.cancelled():
                t.exception()
        task.add_done_callback(done)

    async def close(self):
        for t in self.background:
            t.cancel()
        await asyncio.gather(*list(self.background), return_exceptions=True)

    async def send(self, bot, chat, thread, text, **kwargs):
        return await bot.send_message(chat, text, message_thread_id=thread or None, **kwargs)

    @staticmethod
    def message_actor(message):
        if is_anonymous_forum_message(message):
            return message.chat.id
        user = message.from_user
        return user.id if user and not user.is_bot and not message.sender_chat else None

    async def __call__(self, handler, event, data):
        bot = data.get('bot')
        if not bot:
            return await handler(event, data)
        try:
            handled = await self.handle(bot, event)
            if handled:
                return None
        except asyncio.CancelledError:
            raise
        except Exception:
            message = getattr(event, 'message', None) or event
            chat = getattr(message, 'chat', None)
            if chat:
                with contextlib.suppress(Exception):
                    await self.send(bot, chat.id, _forum_thread_of(message), 'Не удалось завершить действие. Исходное сообщение не удалено; повторите попытку.')
            return None
        return await handler(event, data)

    async def handle(self, bot, event):
        callback = getattr(event, 'data', None)
        message = getattr(event, 'message', None) if callback is not None else event
        if not message or not getattr(message, 'chat', None):
            return False
        chat = message.chat.id
        thread = _forum_thread_of(message)
        if chat != self.group or not thread or thread not in (self.ideas_topic, self.music_topic):
            return False
        if callback is not None:
            uid = event.from_user.id
            if event.from_user.is_bot or uid not in self.admins:
                return False
            if callback.startswith('editcancel:'):
                await event.answer()
                pending = self.store.waiting(uid, chat, message.message_id)
                if pending and pending['token'] == callback.split(':', 1)[1]:
                    self.store.take(pending['token'], uid, chat)
                    await message.delete()
                return True
            if thread == self.music_topic and callback.startswith('me:'):
                await event.answer()
                await self.edit_music_prompt(bot, event)
                return True
            if thread == self.ideas_topic and callback.startswith('idea:'):
                await event.answer()
                await self.idea_callback(bot, event)
                return True
            return False

        uid = self.message_actor(message)
        anonymous = uid == self.group
        if not anonymous and uid not in self.admins:
            return False
        reply = message.reply_to_message
        waiting = None
        if reply:
            waiting = (self.store.waiting_anonymous(chat, thread, reply.message_id) if anonymous
                       else self.store.waiting(uid, chat, reply.message_id))
        if waiting and waiting['thread'] != thread:
            waiting = None
        if waiting:
            if waiting['kind'] == 'idea' and thread == self.ideas_topic:
                await self.idea_edit_reply(bot, message, waiting)
                return True
            if waiting['kind'] == 'music' and thread == self.music_topic:
                await self.music_edit_reply(bot, message, waiting)
                return True
        if thread == self.ideas_topic and message.text:
            if message.text.strip() == '/ideas_sync':
                async with self.board_lock:
                    await self.sync_ideas(bot)
                return True
            if message.text.startswith('/'):
                return False
            async with self.board_lock:
                try:
                    self.store.add(message.text, uid, chat, message.message_id)
                except ValueError as e:
                    await self.send(bot, chat, thread, str(e))
                    return True
                try:
                    await self.sync_ideas(bot)
                except Exception:
                    await self.send(bot, chat, thread, 'Пункт сохранён в базе, но публикация не завершилась. Исходник оставлен. Команда /ideas_sync повторит публикацию.')
                    return True
                with contextlib.suppress(Exception):
                    await message.delete()
            return True
        if thread == self.music_topic and message.text:
            query = message.text.strip()
            if query.startswith('/') or re.search(r'https?://|(?:^|\s)(?:www\.)?(?:youtu\.be|youtube\.com|instagram\.com|tiktok\.com|twitch\.tv)/', query, re.I):
                return False
            if not query or len(query) > 250:
                await self.send(bot, chat, thread, 'Отправьте название и исполнителя одним сообщением.')
                return True
            now = time.monotonic()
            if now - self.rate.get(uid, 0) < 5:
                await self.send(bot, chat, thread, 'Подождите несколько секунд перед следующим запросом.')
                return True
            if len(self.background) >= 16:
                await self.send(bot, chat, thread, 'Очередь загрузок заполнена. Попробуйте позже.')
                return True
            self.rate[uid] = now
            self.spawn(self.forum_music(bot, message, query))
            return True
        return False

    async def sync_ideas(self, bot):
        pages = _idea_pack(self.store.items())
        previous = {r['page']: r for r in self.store.pages()}
        from aiogram.exceptions import TelegramBadRequest
        for index, page in enumerate(pages):
            content = '\n\n'.join((item['html'] for item in page))
            buttons = _forum_markup([[('Изменить №' + str(item['number']), f"idea:edit:{item['id']}:{item['rev']}"), ('Удалить №' + str(item['number']), f"idea:delete:{item['id']}:{item['rev']}")] for item in page])
            old = previous.get(index)
            if old:
                try:
                    await bot.edit_message_text(content, chat_id=self.group, message_id=old['message_id'], parse_mode='HTML', reply_markup=buttons)
                    self.store.page(index, old['message_id'], content)
                    continue
                except TelegramBadRequest as e:
                    if 'not modified' in str(e).lower():
                        continue
                    if not any((x in str(e).lower() for x in ('message to edit not found', "message can't be edited", 'message_id_invalid'))):
                        raise
            sent = await self.send(bot, self.group, self.ideas_topic, content, parse_mode='HTML', reply_markup=buttons)
            self.store.page(index, sent.message_id, content)
        for index, old in previous.items():
            if index >= len(pages):
                try:
                    await bot.delete_message(self.group, old['message_id'])
                except TelegramBadRequest as e:
                    if 'message to delete not found' not in str(e).lower():
                        raise
        self.store.remove_pages(len(pages))

    async def idea_callback(self, bot, event):
        p = event.data.split(':')
        chat = event.message.chat.id
        uid = event.from_user.id
        if p[1] == 'confirm':
            item = self.store.take(p[2], uid, chat)
            if not item or item['kind'] != 'delete':
                return
            async with self.board_lock:
                try:
                    self.store.change(int(item['item']), item['rev'], delete=True)
                    await self.sync_ideas(bot)
                except ValueError as e:
                    await self.send(bot, chat, self.ideas_topic, str(e))
            with contextlib.suppress(Exception):
                await event.message.delete()
            return
        if p[1] == 'cancel':
            self.store.take(p[2], uid, chat)
            with contextlib.suppress(Exception):
                await event.message.delete()
            return
        if len(p) != 4:
            return
        item = self.store.item(int(p[2]))
        rev = int(p[3])
        if not item or item['rev'] != rev:
            await self.send(bot, chat, self.ideas_topic, 'Пункт изменился. Используйте его актуальные кнопки.')
            return
        if p[1] == 'edit':
            await self.edit_prompt(bot, uid, chat, self.ideas_topic, 'idea',
                                   item['id'], 'Ответьте на это сообщение новой формулировкой.\n\n' + item['text'], item['rev'])
        elif p[1] == 'delete':
            token = self.store.pending(uid, chat, self.ideas_topic, 'delete', item['id'], rev, ttl=120)
            await self.send(bot, chat, self.ideas_topic, 'Удалить этот пункт?\n' + item['text'][:300], parse_mode=None, reply_markup=_forum_markup([[('Удалить', 'idea:confirm:' + token), ('Отмена', 'idea:cancel:' + token)]]))

    async def edit_prompt(self, bot, uid, chat, thread, kind, item, text, rev=0):
        prompt = await self.send(bot, chat, thread, text, parse_mode=None)
        token = self.store.pending(uid, chat, thread, kind, item, rev, prompt.message_id)
        await bot.edit_message_reply_markup(chat_id=chat, message_id=prompt.message_id,
                                            reply_markup=_forum_markup([[('Отмена', 'editcancel:' + token)]]))

    async def idea_edit_reply(self, bot, message, pending):
        try:
            value = _idea_clean(message.text or '')
        except ValueError as e:
            await self.send(bot, message.chat.id, _forum_thread_of(message), str(e))
            return
        async with self.board_lock:
            try:
                self.store.change(int(pending['item']), pending['rev'], value)
                await self.sync_ideas(bot)
            except ValueError as e:
                await self.send(bot, message.chat.id, _forum_thread_of(message), str(e))
                return
            self.store.take(pending['token'], pending['owner'], message.chat.id)
            with contextlib.suppress(Exception):
                await bot.delete_message(message.chat.id, pending['prompt'])
            with contextlib.suppress(Exception):
                await message.delete()

    async def forum_music(self, bot, message, query):
        chat = message.chat.id
        thread = _forum_thread_of(message)
        status = await self.send(bot, chat, thread, 'Ищу трек и обложку…')
        stage = 'search'
        started = time.monotonic()
        try:
            async with self.tools.slots:
                with tempfile.TemporaryDirectory(prefix='forum-music-') as tmp:
                    request = {'directory': tmp, 'max_duration': int(getattr(self.config, 'MUSIC_MAX_DURATION_SECONDS', 900)), 'max_bytes': min(19, int(getattr(self.config, 'TELEGRAM_FILE_LIMIT_MB', 49))) * 1024 * 1024, 'cookie': (getattr(self.config, 'COOKIE_FILES', {}) or {}).get('youtube')}
                    result = await self.tools.worker({**request, 'action': 'search', 'query': query}, tmp)
                    if not result.get('tracks'):
                        raise ValueError('Трек не найден. Уточните название и исполнителя.')
                    track = result['tracks'][0]
                    stage = 'download'
                    result = await self.tools.worker({**request, 'action': 'download', **track}, tmp)
                    stage = 'upload'
                    await self.deliver(bot, chat, thread, Path(tmp) / 'track.mp3', result, self.message_actor(message))
            with contextlib.suppress(Exception):
                await status.delete()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            detail = safe_error(exc)
            log.warning(
                'music.forum_failed | stage=%s | elapsed=%.1fs | error=%s | detail=%s',
                stage, time.monotonic() - started, type(exc).__name__, detail or '—',
            )
            if isinstance(exc, TimeoutError) and stage != 'upload':
                activity = 'Поиск' if stage == 'search' else 'Загрузка'
                limit = int(getattr(self.config, 'MUSIC_JOB_TIMEOUT_SECONDS', 180))
                failure = f'{activity} трека: превышен лимит {limit} с.'
            elif isinstance(exc, ValueError):
                failure = str(exc)
            elif stage == 'upload':
                failure = 'Трек подготовлен, но произошла ошибка при отправке в Telegram.'
            elif stage == 'search':
                failure = 'Ошибка при поиске трека. Подробности в журнале бота.'
            else:
                failure = 'Ошибка при загрузке трека. Подробности в журнале бота.'
            try:
                await bot.edit_message_text(failure, chat_id=chat, message_id=status.message_id, parse_mode=None)
            except TelegramAPIError as edit_error:
                log.warning('music.status_failed | error=%s | detail=%s',
                            type(edit_error).__name__, safe_error(edit_error))

    async def deliver(self, bot, chat, thread, path, meta, owner):
        from aiogram.types import FSInputFile
        token = secrets.token_hex(8)
        path = Path(path)
        thumb = path.parent / 'thumbnail.jpg'
        try:
            if path.stat().st_size > 19 * 1024 * 1024:
                raise ValueError('Для редактирования без локального кэша MP3 должен быть не больше 19 МБ.')
            sent = await bot.send_audio(chat, FSInputFile(path, filename='track.mp3'), title=meta.get('title', 'Трек'), performer=meta.get('artist', ''), duration=int(meta.get('duration') or 0), thumbnail=FSInputFile(thumb) if thumb.exists() else None, message_thread_id=thread or None, reply_markup=_forum_music_buttons(token))
            audio = getattr(sent, 'audio', None)
            if not audio or not audio.file_id:
                raise ValueError('Telegram не вернул идентификатор аудио.')
            saved = dict(meta, _telegram_file_id=audio.file_id)
            self.store.save_track(token, owner, chat, thread, saved, sent.message_id)
            return sent
        finally:
            path.unlink(missing_ok=True)
            for name in ('thumbnail.jpg', 'cover.jpg', 'covered.mp3', 'edited.mp3'):
                (path.parent / name).unlink(missing_ok=True)
            await asyncio.to_thread(self.prune)

    def forget_track(self, token):
        with self.store.db() as c:
            prompts = [r['prompt'] for r in c.execute("SELECT prompt FROM pending WHERE kind='music' AND item LIKE ?", (token + ':%',)) if r['prompt']]
            c.execute("DELETE FROM pending WHERE kind='music' AND item LIKE ?", (token + ':%',))
            c.execute('DELETE FROM tracks WHERE token=?', (token,))
        return prompts

    def prune(self):
        with self.store.db() as c:
            rows = c.execute('SELECT * FROM tracks ORDER BY created DESC').fetchall()
        for index, row in enumerate(rows):
            meta = json.loads(row['meta'])
            if index >= 50 or row['created'] <= time.time() - 7 * 86400 or not meta.get('_telegram_file_id'):
                self.forget_track(row['token'])

    def music_item(self, token, uid, message):
        item = self.store.track(token)
        if not item or item['chat'] != message.chat.id or item['thread'] != _forum_thread_of(message):return None
        if uid != item['owner'] and uid not in self.admins:return None
        return item

    async def edit_music_prompt(self, bot, event):
        p = event.data.split(':')
        if len(p) != 3 or p[1] not in ('confirm', 'change', 'back', 'title', 'artist', 'cover'):return
        action, token = p[1:]
        uid, chat = event.from_user.id, event.message.chat.id
        async with self.track_locks.setdefault(token, asyncio.Lock()):
            item = self.music_item(token, uid, event.message)
            if not item:
                await self.send(bot, chat, _forum_thread_of(event.message), 'Трек уже подтверждён, недоступен или истёк срок редактирования.')
                return
            if item['message_id'] != event.message.message_id:
                await self.send(bot, chat, item['thread'], 'Используйте кнопки под актуальной версией трека.')
                return
            if action in ('confirm', 'change', 'back'):
                buttons = None if action == 'confirm' else _forum_music_buttons(token, action == 'change')
                from aiogram.exceptions import TelegramBadRequest
                try:await bot.edit_message_reply_markup(chat_id=chat, message_id=item['message_id'], reply_markup=buttons)
                except TelegramBadRequest as e:
                    if 'not modified' not in str(e).lower():raise
                if action == 'confirm':
                    prompts = self.forget_track(token)
                    for prompt in prompts:
                        with contextlib.suppress(Exception):await bot.delete_message(chat, prompt)
                return
            meta = json.loads(item['meta'])
            text = ('Ответьте фотографией или файлом JPEG/PNG.' if action == 'cover' else
                    'Ответьте новым значением.\n\n' + (meta.get(action) or 'Текущее значение пустое.'))
            await self.edit_prompt(bot, uid, chat, item['thread'], 'music', token + ':' + action, text)

    async def music_edit_reply(self, bot, message, pending):
        token, field = pending['item'].split(':')
        uid = self.message_actor(message)
        lock = self.track_locks.setdefault(token, asyncio.Lock())
        async with lock:
            item = self.store.track(token)
            if not item or item['chat'] != message.chat.id or item['thread'] != _forum_thread_of(message):
                return
            if uid not in (item['owner'], self.group) and uid not in self.admins:
                return
            value = (message.text or '').strip()
            if field != 'cover' and (not value or len(value) > 128):
                await self.send(bot, message.chat.id, _forum_thread_of(message), 'Введите 1–128 символов.')
                return
            meta = json.loads(item['meta'])
            # A short-lived edit workspace is removed on success, failure or cancellation.
            async with self.tools.slots:
                with tempfile.TemporaryDirectory(prefix='music-edit-') as directory:
                    root = Path(directory);path = root / 'track.mp3';output = root / 'edited.mp3'
                    await bot.download(meta['_telegram_file_id'], destination=path, timeout=60)
                    if path.stat().st_size > int(getattr(self.config, 'TELEGRAM_FILE_LIMIT_MB', 49)) * 1024 * 1024:raise ValueError('Трек превышает лимит размера.')
                    if field == 'cover':
                        image = message.photo[-1] if getattr(message, 'photo', None) else getattr(message, 'document', None)
                        if not image or (getattr(image, 'file_size', 0) or 0) > 20 * 1024 * 1024:
                            await self.send(bot, message.chat.id, item['thread'], 'Отправьте фото до 20 МБ.')
                            return
                        buffer = io.BytesIO();await bot.download(image, destination=buffer)
                        await asyncio.to_thread(_music_attach_cover, root, buffer.getvalue());meta['cover'] = True
                    else:
                        meta[field] = value
                        await asyncio.to_thread(_music_edit_tags, path, output, meta['title'], meta['artist']);output.replace(path)
                    if path.stat().st_size > 19 * 1024 * 1024:
                        raise ValueError('После изменения MP3 превышает 19 МБ. Выберите обложку меньшего размера: для следующей правки файл должен скачиваться через Telegram Bot API.')
                    thumb = root / 'thumbnail.jpg'
                    if not thumb.exists():
                        await asyncio.to_thread(subprocess.run, ['ffmpeg','-nostdin','-v','error','-y','-i',str(path),'-map','0:v:0','-frames:v','1','-vf','scale=320:320:force_original_aspect_ratio=decrease',str(thumb)], capture_output=True, timeout=30)
                    from aiogram.types import InputMediaAudio, FSInputFile
                    from aiogram.exceptions import TelegramBadRequest
                    media = InputMediaAudio(media=FSInputFile(path, filename='track.mp3'), title=meta['title'], performer=meta['artist'], duration=int(meta.get('duration') or 0), thumbnail=FSInputFile(thumb) if thumb.exists() else None)
                    try:
                        sent = await bot.edit_message_media(media=media, chat_id=item['chat'], message_id=item['message_id'], reply_markup=_forum_music_buttons(token))
                    except TelegramBadRequest:
                        sent = await bot.send_audio(item['chat'], FSInputFile(path, filename='track.mp3'), title=meta['title'], performer=meta['artist'], duration=int(meta.get('duration') or 0), thumbnail=FSInputFile(thumb) if thumb.exists() else None, message_thread_id=item['thread'] or None, reply_markup=_forum_music_buttons(token))
                        with contextlib.suppress(Exception):await bot.delete_message(item['chat'], item['message_id'])
                    audio = getattr(sent, 'audio', None)
                    if not audio or not audio.file_id:raise ValueError('Telegram не вернул идентификатор изменённого аудио.')
                    meta['_telegram_file_id'] = audio.file_id
                    self.store.save_track(token, item['owner'], item['chat'], item['thread'], meta, sent.message_id)
            self.store.take(pending['token'], pending['owner'], message.chat.id)
            with contextlib.suppress(Exception):await bot.delete_message(message.chat.id, pending['prompt'])
            with contextlib.suppress(Exception):await message.delete()


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
TIKTOK_HOSTS = {"tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com"}
INSTAGRAM_HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am", "www.instagr.am"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be", "www.youtu.be"}
TWITCH_HOSTS = {"twitch.tv", "www.twitch.tv", "m.twitch.tv", "clips.twitch.tv"}
PLATFORM_HOSTS = {
    "tiktok": TIKTOK_HOSTS,
    "instagram": INSTAGRAM_HOSTS,
    "youtube": YOUTUBE_HOSTS,
    "twitch": TWITCH_HOSTS,
}
PLATFORM_NAMES = {
    "tiktok": "TikTok",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "twitch": "Twitch",
}
TIKTOK_CDN_SUFFIXES = (".tiktokcdn.com", ".tiktokcdn-eu.com", ".tiktokcdn-us.com", ".byteoversea.com")


class MediaDownloadError(RuntimeError):
    """Безопасная для пользователя ошибка загрузки."""


class MediaTooLargeError(MediaDownloadError):
    pass


@dataclass(slots=True)
class DownloadResult:
    title: str
    author: str
    videos: list[Path]
    images: list[Path]
    media_id: str
    platform: str


class _YtdlpLogger:
    """Не допускает попадания URL, cookies из yt-dlp в обычный лог."""

    def debug(self, message: str) -> None:
        if message.startswith("[debug]"):
            return

    def warning(self, message: str) -> None:
        logger.debug("yt-dlp warning: %s", _sanitize_error(message))

    def error(self, message: str) -> None:
        logger.debug("yt-dlp error: %s", _sanitize_error(message))


def normalize_media_url(raw_url: str) -> tuple[str, str]:
    """Проверяет домен/тип ссылки и удаляет tracking-параметры."""
    candidate = raw_url.strip().rstrip(".,;:!?)]}>'\"")
    parts = urlsplit(candidate)
    host = (parts.hostname or "").lower().rstrip(".")
    platform = next((name for name, hosts in PLATFORM_HOSTS.items() if host in hosts), None)
    if parts.scheme not in {"http", "https"} or not platform:
        raise MediaDownloadError("Поддерживаются только TikTok, Instagram, Twitch и YouTube")
    if parts.username or parts.password or parts.port:
        raise MediaDownloadError("Некорректная ссылка")
    if not parts.path or parts.path == "/":
        raise MediaDownloadError("В ссылке отсутствует публикация")

    path = parts.path
    query = ""
    if platform == "instagram" and not re.match(r"^/(?:reel|reels|p|tv|share/reel)/[^/]+", path, re.I):
        raise MediaDownloadError("Нужна ссылка на Reel или видеопубликацию Instagram")
    if platform == "youtube":
        if host.endswith("youtu.be"):
            valid = bool(re.match(r"^/[^/]+", path))
        else:
            params = parse_qs(parts.query)
            valid = bool(
                (path == "/watch" and params.get("v"))
                or re.match(r"^/(?:shorts|live)/[^/]+", path, re.I)
            )
            if path == "/watch" and params.get("v"):
                query = urlencode({"v": params["v"][0]})
        if not valid:
            raise MediaDownloadError("Нужна ссылка на отдельное видео или YouTube Shorts")
    if platform == "twitch" and not (
        (host == "clips.twitch.tv" and re.match(r"^/[^/]+", path))
        or re.match(r"^/videos/\d+", path, re.I)
        or re.match(r"^/[^/]+/clip/[^/]+", path, re.I)
    ):
        raise MediaDownloadError("Поддерживаются Twitch-клипы и записи трансляций, но не текущие эфиры")

    return urlunsplit(("https", host, path, query, "")), platform


def public_media_id(url: str) -> str:
    match = re.search(r"/(?:video|photo)/(\d+)", url)
    if match:
        return match.group(1)
    parts = urlsplit(url)
    if (parts.hostname or "").endswith("youtube.com"):
        video_id = parse_qs(parts.query).get("v", [""])[0]
        if video_id:
            return re.sub(r"[^A-Za-z0-9_-]", "", video_id)[:32]
    short = re.sub(r"[^A-Za-z0-9_-]", "", Path(parts.path).name)[:32]
    return short or hashlib.sha256(url.encode()).hexdigest()[:12]


async def download_media(
    url: str,
    output_dir: str | Path,
    *,
    cookie_files: dict[str, str | None] | None = None,
    timeout_seconds: int = 120,
    max_images: int = 10,
    max_file_bytes: int = 49 * 1024 * 1024,
) -> DownloadResult:
    from yt_dlp.utils import DownloadError
    normalized, platform = normalize_media_url(url)
    target = Path(output_dir).resolve()
    target.mkdir(parents=True, exist_ok=True)
    raw_cookie_path = (cookie_files or {}).get(platform)
    cookie_path = _validate_cookie_file(raw_cookie_path) if raw_cookie_path else None
    try:
        # asyncio.to_thread нельзя безопасно оборвать: поток продолжил бы писать
        # уже после удаления временной папки. Конечное время задают socket timeout
        # и ограниченное число повторов внутри yt-dlp.
        result = await asyncio.to_thread(
            _download_sync,
            normalized,
            target,
            cookie_path,
            max_images,
            timeout_seconds,
            max_file_bytes,
            platform,
        )
    except DownloadError as exc:
        raise MediaDownloadError(_friendly_download_error(str(exc), platform)) from exc

    if result.videos:
        result.videos[0] = await fit_video_for_telegram(result.videos[0], max_file_bytes)
    return result


def _download_sync(
    url: str,
    output_dir: Path,
    cookies_file: Path | None,
    max_images: int,
    timeout_seconds: int,
    max_file_bytes: int,
    platform: str,
) -> DownloadResult:
    from yt_dlp import YoutubeDL
    from yt_dlp.networking.impersonate import ImpersonateTarget
    socket_timeout = max(10, min(30, timeout_seconds // 4))
    if platform == "tiktok":
        slideshow = _try_download_slideshow(
            url, output_dir, cookies_file, max_images, socket_timeout
        )
        if slideshow:
            return slideshow

    video_limit = max(1, int(max_file_bytes * 0.84 / (1024 * 1024)))
    audio_limit = max(1, int(max_file_bytes * 0.13 / (1024 * 1024)))
    total_limit = max(1, int(max_file_bytes / (1024 * 1024)))
    format_selector = (
        f"bv[ext=mp4][height<=1080][filesize<={video_limit}M]+ba[ext=m4a][filesize<={audio_limit}M]/"
        f"bv[ext=mp4][height<=1080][filesize_approx<={video_limit}M]+ba[ext=m4a][filesize_approx<={audio_limit}M]/"
        f"b[ext=mp4][filesize<={total_limit}M]/b[ext=mp4][filesize_approx<={total_limit}M]/"
        "bv[ext=mp4][height<=720]+ba[ext=m4a]/b[ext=mp4][height<=720]/bv+ba/b"
    )

    options: dict[str, Any] = {
        "outtmpl": str(output_dir / "%(id)s_%(playlist_index|0)s.%(ext)s"),
        "format": format_selector,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "max_filesize": max_file_bytes * 6,
        "match_filter": _reject_live_stream,
        "retries": 4,
        "fragment_retries": 4,
        "extractor_retries": 3,
        "socket_timeout": socket_timeout,
        "concurrent_fragment_downloads": 1,
        "overwrites": True,
        "continuedl": False,
        "quiet": True,
        "no_warnings": True,
        "logger": _YtdlpLogger(),
        # TikTok активно проверяет TLS/HTTP fingerprint. curl_cffi из extra
        # dependencies даёт yt-dlp реальный профиль браузера без передачи
        # запроса стороннему сервису.
        "impersonate": ImpersonateTarget.from_str("chrome"),
        "restrictfilenames": True,
        "writethumbnail": False,
        "postprocessors": [{"key": "FFmpegMetadata", "add_metadata": False}],
    }
    if cookies_file:
        options["cookiefile"] = str(cookies_file)
    # Рантайм повышает устойчивость YouTube, но не является обязательным для
    # каждой ссылки. Если его нет, yt-dlp всё равно должен попробовать доступные
    # форматы вместо мгновенного отказа ещё до обращения к YouTube.
    if js_runtimes := _youtube_js_runtimes():
        options["js_runtimes"] = js_runtimes

    with YoutubeDL(options) as ydl:
        info = ydl.extract_info(url, download=True)

    info_items = _flatten_info(info)
    files = _collect_media_files(output_dir)
    videos = [path for path in files if path.suffix.lower() in VIDEO_EXTENSIONS]
    images = [path for path in files if path.suffix.lower() in IMAGE_EXTENSIONS][:max_images]
    if not videos and not images:
        raise MediaDownloadError("В публикации не найдено доступное видео")

    first = info_items[0] if info_items else (info or {})
    return DownloadResult(
        title=str(first.get("description") or first.get("title") or "Media")[:900],
        author=str(first.get("uploader") or first.get("creator") or first.get("uploader_id") or PLATFORM_NAMES[platform])[:120],
        videos=videos[:1],
        images=images,
        media_id=str(first.get("id") or public_media_id(url))[:64],
        platform=platform,
    )


def _reject_live_stream(info: dict[str, Any], *, incomplete: bool) -> str | None:
    if info.get("is_live") or info.get("live_status") == "is_live":
        return "Текущие прямые эфиры не поддерживаются из-за ограничения размера Telegram"
    return None



def _try_download_slideshow(
    url: str,
    output_dir: Path,
    cookies_file: Path | None,
    max_images: int,
    socket_timeout: int,
) -> DownloadResult | None:
    """Читает публичные данные фотопоста только с серверов TikTok."""
    from curl_cffi import requests as curl_requests
    request_options: dict[str, Any] = {
        "impersonate": "chrome",
        "timeout": socket_timeout,
        "allow_redirects": True,
    }
    if cookies_file:
        request_options["cookies"] = _load_tiktok_cookies(cookies_file)

    try:
        response = curl_requests.get(url, **request_options)
        response.raise_for_status()
    except curl_requests.errors.RequestsError as exc:
        logger.debug("TikTok page preflight failed: %s", _sanitize_error(str(exc)))
        return None
    final_host = (urlsplit(response.url).hostname or "").lower()
    if final_host not in TIKTOK_HOSTS:
        raise MediaDownloadError("Короткая ссылка ведёт не на TikTok")

    photo_data = _extract_tiktok_photo_data(response.text)

    # В обычной странице TikTok всё чаще оставляет только служебный hydration
    # JSON. Публичная embed-страница при этом содержит данные того же поста.
    # Запрос остаётся внутри www.tiktok.com, а URL картинок ниже отдельно
    # проверяются по списку CDN TikTok.
    if photo_data is None:
        photo_match = re.search(r"/photo/(\d+)", urlsplit(response.url).path)
        if not photo_match:
            return None
        embed_url = f"https://www.tiktok.com/embed/v2/{photo_match.group(1)}"
        try:
            embed_response = curl_requests.get(
                embed_url,
                headers={"Referer": response.url},
                **request_options,
            )
            embed_response.raise_for_status()
        except curl_requests.errors.RequestsError as exc:
            logger.debug("TikTok embed preflight failed: %s", _sanitize_error(str(exc)))
            return None
        if (urlsplit(embed_response.url).hostname or "").lower() != "www.tiktok.com":
            raise MediaDownloadError("TikTok перенаправил запрос на посторонний сайт")
        photo_data = _extract_tiktok_photo_data(embed_response.text)

    if photo_data is None:
        return None
    item, detail, slides = photo_data
    if not slides:
        return None

    jobs: list[tuple[int, str]] = []
    for index, slide in enumerate(slides[:max_images], start=1):
        url_list = slide.get("imageURL", {}).get("urlList") or []
        image_url = next((candidate for candidate in url_list if _is_tiktok_cdn_url(candidate)), None)
        if image_url:
            jobs.append((index, image_url))

    # У фотопостов бывает много кадров. Независимые CDN-запросы загружаются
    # параллельно небольшим пулом, чтобы не держать обработчик бота минутами.
    images: list[Path] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(2, len(jobs) or 1)) as pool:
        futures = [
            pool.submit(
                _download_tiktok_image,
                index,
                image_url,
                output_dir,
                request_options,
            )
            for index, image_url in jobs
        ]
        for future in concurrent.futures.as_completed(futures):
            image_path = future.result()
            if image_path is not None:
                images.append(image_path)
    images.sort(key=lambda path: path.name)

    if not images:
        raise MediaDownloadError("TikTok вернул фотопост без доступных изображений")
    author_data = item.get("author") or {}
    return DownloadResult(
        title=str(item.get("desc") or detail.get("shareMeta", {}).get("desc") or "TikTok Photos")[:900],
        author=str(author_data.get("nickname") or author_data.get("uniqueId") or "TikTok")[:120],
        videos=[],
        images=images,
        media_id=str(item.get("id") or public_media_id(response.url))[:64],
        platform="tiktok",
    )


def _extract_tiktok_photo_data(
    page_text: str,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]] | None:
    """Поддерживает обычный hydration JSON и JSON публичного embed-плеера."""
    universal = _script_json(page_text, "__UNIVERSAL_DATA_FOR_REHYDRATION__")
    if isinstance(universal, dict):
        try:
            detail = universal["__DEFAULT_SCOPE__"]["webapp.video-detail"]
            item = detail["itemInfo"]["itemStruct"]
            slides = item.get("imagePost", {}).get("images") or []
            if isinstance(item, dict) and isinstance(slides, list) and slides:
                return item, detail, slides
        except (KeyError, TypeError):
            pass

    frontity = _script_json(page_text, "__FRONTITY_CONNECT_STATE__")
    if not isinstance(frontity, dict):
        return None
    source_data = frontity.get("source", {}).get("data", {})
    if not isinstance(source_data, dict):
        return None
    for route_data in source_data.values():
        if not isinstance(route_data, dict):
            continue
        video_data = route_data.get("videoData")
        if not isinstance(video_data, dict):
            continue
        item_info = video_data.get("itemInfos") or {}
        author_info = video_data.get("authorInfos") or {}
        display_images = (video_data.get("imagePostInfo") or {}).get("displayImages") or []
        if not isinstance(item_info, dict) or not isinstance(display_images, list) or not display_images:
            continue
        slides = [
            {"imageURL": {"urlList": image.get("urlList") or []}}
            for image in display_images
            if isinstance(image, dict)
        ]
        item = {
            "id": item_info.get("id"),
            "desc": item_info.get("text"),
            "author": {
                "nickname": author_info.get("nickName"),
                "uniqueId": author_info.get("uniqueId"),
            },
        }
        return item, {}, slides
    return None


def _download_tiktok_image(
    index: int,
    image_url: str,
    output_dir: Path,
    request_options: dict[str, Any],
) -> Path | None:
    from curl_cffi import requests as curl_requests
    try:
        response = curl_requests.get(
            image_url,
            headers={"Referer": "https://www.tiktok.com/"},
            **request_options,
        )
        response.raise_for_status()
    except curl_requests.errors.RequestsError as exc:
        logger.debug("TikTok image download failed: %s", _sanitize_error(str(exc)))
        return None
    content_type = response.headers.get("content-type", "").lower()
    extension = ".png" if "png" in content_type else ".webp" if "webp" in content_type else ".jpg"
    image_path = output_dir / f"slide_{index:02d}{extension}"
    image_path.write_bytes(response.content)
    return image_path if image_path.stat().st_size else None


def _script_json(page_text: str, script_id: str) -> Any:
    match = re.search(
        rf'<script[^>]+id=["\']{re.escape(script_id)}["\'][^>]*>(.*?)</script>',
        page_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return None
    try:
        return json.loads(match.group(1))
    except (TypeError, json.JSONDecodeError):
        return None


def _is_tiktok_cdn_url(candidate: Any) -> bool:
    if not isinstance(candidate, str):
        return False
    parts = urlsplit(candidate)
    host = (parts.hostname or "").lower()
    return parts.scheme == "https" and any(host.endswith(suffix) for suffix in TIKTOK_CDN_SUFFIXES)


def _load_tiktok_cookies(path: Path) -> dict[str, str]:
    jar = http.cookiejar.MozillaCookieJar(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, http.cookiejar.LoadError) as exc:
        raise MediaDownloadError("Не удалось прочитать cookies.txt") from exc
    return {
        cookie.name: cookie.value
        for cookie in jar
        if cookie.domain.lstrip(".").endswith("tiktok.com")
    }


def _flatten_info(info: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not info:
        return []
    entries = info.get("entries")
    if not entries:
        return [info]
    result: list[dict[str, Any]] = []
    for entry in entries:
        if isinstance(entry, dict):
            result.extend(_flatten_info(entry))
    return result


def _collect_media_files(directory: Path) -> list[Path]:
    ignored = {".part", ".ytdl", ".json", ".description"}
    files = [
        path for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() not in ignored and path.stat().st_size > 0
    ]
    return sorted(files, key=lambda path: path.name)


async def fit_video_for_telegram(path: Path, max_bytes: int) -> Path:
    source_size = path.stat().st_size
    if source_size <= max_bytes and path.suffix.lower() == ".mp4":
        return path
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise MediaTooLargeError("Видео больше лимита Telegram, а FFmpeg не установлен")

    duration = await _probe_duration(path)
    if duration <= 0:
        raise MediaTooLargeError("Не удалось определить длительность большого видео")

    output = path.with_name(f"{path.stem}_telegram.mp4")
    audio_bitrate = 96_000
    capacity_bitrate = int((max_bytes * 8 * 0.93 / duration) - audio_bitrate)
    source_bitrate = int(source_size * 8 / duration)
    video_bitrate = max(180_000, min(capacity_bitrate, max(600_000, int(source_bitrate * 1.35))))

    for _ in range(2):
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(path),
            "-map", "0:v:0", "-map", "0:a?",
            "-c:v", "libx264", "-preset", "medium",
            "-b:v", str(video_bitrate),
            "-maxrate", str(video_bitrate),
            "-bufsize", str(video_bitrate * 2),
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            str(output),
        ]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await process.communicate()
        if process.returncode != 0 or not output.exists():
            logger.error("FFmpeg failed: %s", _sanitize_error(stderr.decode(errors="replace")))
            raise MediaTooLargeError("Не удалось подготовить большое видео к отправке")
        if output.stat().st_size <= max_bytes:
            path.unlink(missing_ok=True)
            return output
        video_bitrate = int(video_bitrate * 0.78)

    output.unlink(missing_ok=True)
    raise MediaTooLargeError("Видео не удалось ужать до лимита Telegram")


async def _probe_duration(path: Path) -> float:
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    stdout, _ = await process.communicate()
    try:
        return float(stdout.decode().strip()) if process.returncode == 0 else 0.0
    except ValueError:
        return 0.0


def _validate_cookie_file(raw_path: str) -> Path:
    path = Path(raw_path).expanduser().resolve()
    if not path.is_file():
        raise MediaDownloadError("Файл cookies не найден")
    if os.name == "posix" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise MediaDownloadError("Для cookies.txt установите права доступа 600")
    with path.open("r", encoding="utf-8", errors="replace") as stream:
        first_line = stream.readline().strip()
    if first_line not in {"# Netscape HTTP Cookie File", "# HTTP Cookie File"}:
        raise MediaDownloadError("cookies.txt имеет неверный формат")
    return path


def _friendly_download_error(message: str, platform: str) -> str:
    platform_name = PLATFORM_NAMES[platform]
    lowered = message.lower()
    if "current live streams" in lowered or "текущие прямые эфиры" in lowered:
        return "Текущие прямые эфиры не поддерживаются; отправьте ссылку на запись или клип"
    if "private" in lowered or "login required" in lowered or "friends only" in lowered:
        return f"Публикация приватная или требует входа в {platform_name}"
    if "sign in to confirm" in lowered or "not a bot" in lowered:
        return f"{platform_name} запросил проверку входа; настройте отдельный cookies-файл для этого сервиса"
    if "po token" in lowered:
        return "YouTube требует PO token для этого видео; попробуйте cookies или другой IP/прокси"
    if platform == "youtube" and (
        "javascript runtime" in lowered
        or "challenge solving failed" in lowered
        or "signature solving failed" in lowered
    ):
        return "YouTube не отдал рабочий формат. Обновите yt-dlp; для таких ссылок дополнительно помогает Deno >= 2.3 или Node.js >= 22"
    if "not available" in lowered or "removed" in lowered or "deleted" in lowered:
        return "Публикация удалена или недоступна в регионе сервера"
    if "too many requests" in lowered or "429" in lowered:
        return f"{platform_name} временно ограничил запросы; попробуйте позже или настройте прокси"
    if "larger than max-filesize" in lowered or "max-filesize" in lowered:
        return "Исходное видео слишком большое для безопасной обработки ботом"
    if "unsupported url" in lowered:
        return f"Этот тип ссылки {platform_name} пока не поддерживается"
    return f"{platform_name} не отдал данные публикации; обновите yt-dlp или настройте cookies"


def _sanitize_error(message: str) -> str:
    message = re.sub(r"https?://\S+", "<url>", message)
    message = re.sub(r"(?i)(cookie|token|password)=\S+", r"\1=<hidden>", message)
    return " ".join(message.split())[:500]



class MessageTools(BaseMiddleware):
    def __init__(self):
        self.root = BASE_DIR
        self.admins = set(ADMIN_ID)
        self.slots = asyncio.Semaphore(MAX_CONCURRENT_DOWNLOADS)
        self.bot = None
        self.modes = {}
        self.id_modes = {}
        self.id_pending = {}
        self.id_flush_tasks = {}
        self.background = set()

    async def notify(self, uid, text, *, fresh=False, section=None, **kwargs):
        if fresh:
            return await self.bot.send_message(uid, text, **kwargs)
        return await menu_screen(self.bot, uid, section, text, **kwargs)

    def close_mode(self, uid):
        mode = self.modes.pop(uid, None)
        if mode:
            mode[2].cancel()

    def set_mode(self, uid, kind):
        self.close_mode(uid)
        token = secrets.token_hex(8)
        timer = asyncio.get_running_loop().call_later(config.MODE_IDLE_SECONDS, self.close_mode, uid)
        self.modes[uid] = (kind, token, timer)
        return token

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def close(self):
        for uid in list(self.modes):
            self.close_mode(uid)
        tasks = [*self.id_modes.values(), *self.id_flush_tasks.values(), *self.background]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def __call__(self, handler, event, data):
        if isinstance(event, types.CallbackQuery) or event.chat.type != 'private':
            return await handler(event, data)
        uid = event.from_user.id
        text = event.text or ''
        mode = self.modes.get(uid)
        if not mode or text.startswith('/') or is_media_link_message(text):
            return await handler(event, data)
        kind = mode[0]
        if kind == 'echo':
            result = echo_details(event)
            await self.prompt(uid, kind, '<pre>' + html.escape(result) + '</pre>' if result else
                              'Отправьте кастомный эмодзи, стикер или GIF.')
        elif text:
            self.close_mode(uid)
            await self.notify(uid, encrypt_message(text), parse_mode=None, section=kind)

    async def prompt(self, uid, kind, text):
        token = self.set_mode(uid, kind)
        await self.notify(uid, text, section=kind, reply_markup=buttons([
            [('Отмена', f'mm_cancel:{token}', 'danger')],
        ]))

    async def stop_ids(self, uid):
        timeout = self.id_modes.pop(uid, None)
        flush = self.id_flush_tasks.pop(uid, None)
        tasks = [task for task in (timeout, flush) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.id_pending.pop(uid, None)

    async def id_timeout(self, uid):
        try:
            await asyncio.sleep(max(1, int(getattr(config, 'GIVE_ID_TIMEOUT_SECONDS', 1800))))
            self.id_modes.pop(uid, None)
            self.id_pending.pop(uid, None)
            await self.notify(uid, '/give_id отключён по таймауту.',fresh=True)
        except asyncio.CancelledError:
            pass

    async def business_message(self, message, owner, destination):
        if owner not in self.id_modes or destination not in self.admins or message.chat.type != 'private':
            return
        user = message.from_user
        if not user or user.id == owner or user.is_bot:
            return
        name = html.escape(user.full_name[:160])
        nick = f' (@{html.escape(user.username)})' if user.username else ''
        line = f'<tg-emoji emoji-id="5879770735999717115">👤</tg-emoji> {name}{nick} - id: <code>{user.id}</code>'
        pending = self.id_pending.setdefault(owner, [])
        if len(pending) < 100:
            pending.append(line)
        if owner not in self.id_flush_tasks:
            self.id_flush_tasks[owner] = asyncio.create_task(self.flush_ids(owner, destination))

    async def flush_ids(self, owner, destination):
        try:
            while owner in self.id_modes and self.id_pending.get(owner):
                await asyncio.sleep(1)
                pending = self.id_pending.get(owner, [])
                batch, size = [], 0
                while pending and size + len(pending[0]) < 3500:
                    line = pending.pop(0)
                    batch.append(line)
                    size += len(line) + 1
                if batch and owner in self.id_modes:
                    await self.notify(destination, '\n'.join(batch), parse_mode='HTML',fresh=True)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.warning('give_id.send_failed: %s', type(exc).__name__)
        finally:
            self.id_flush_tasks.pop(owner, None)
            self.id_pending.pop(owner, None)

    async def worker(self, request, directory):
        inp, out = Path(directory) / 'request.json', Path(directory) / 'result.json'
        inp.write_text(json.dumps(request, ensure_ascii=False))
        process = await asyncio.create_subprocess_exec(sys.executable, str(self.root / 'main.py'), '--music-worker', str(inp), str(out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True)
        try:
            await asyncio.wait_for(process.wait(), int(getattr(config, 'MUSIC_JOB_TIMEOUT_SECONDS', 180)))
            if process.returncode or not out.exists():
                raise ValueError('Источник не отдал трек. Попробуйте другой результат или проверьте cookies YouTube.')
            result = json.loads(out.read_text())
            if 'error' in result:
                detail = result.get('detail') or result['error']
                log.warning('music.worker_failed: %s', detail)
                raise ValueError('Не удалось скачать трек: ' + detail[:1800] + '\nМожно выбрать другой результат или ввести новый запрос.')
            return result
        finally:
            # Уничтожаем также дочерний FFmpeg, включая случай уже завершившегося worker.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)


dp = Dispatcher(storage=MemoryStorage())
toolbox = MessageTools()
download_slots = toolbox.slots
restart_requested = False
dp.message.outer_middleware(AllowedUserMiddleware())
dp.callback_query.outer_middleware(AllowedUserMiddleware())
extensions = None
dp.message.outer_middleware(toolbox)


def buttons(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=action, style=style)
         for label, action, style in row] for row in rows
    ])


def bot_commands():
    return [('greetings', 'Бизнес-приветствия'), ('give_id', 'ID собеседников'),
            ('echo', 'Данные вложений'), ('encrypted_msg', 'Изменить текст'),
            ('off', 'Выключить сервер')]


async def show_greetings(uid, *, toggle=False):
    async with business_session() as session:
        settings = await session.get(BusinessUserSettings, uid)
        enabled = bool(settings and settings.greetings_enabled)
        if toggle:
            enabled = not enabled
            if settings is None:
                session.add(BusinessUserSettings(owner_user_id=uid, greetings_enabled=enabled))
            else:
                settings.greetings_enabled = enabled
            await session.commit()
    status = 'включены' if enabled else 'выключены'
    await toolbox.notify(uid, f'Бизнес-приветствия <b>{status}</b>.', section='greetings',
                         reply_markup=buttons([[('Выключить' if enabled else 'Включить',
                                                 'mm:greeting_toggle', 'danger' if enabled else 'success')]]))


async def open_tool(uid, name):
    toolbox.close_mode(uid)
    if name == 'echo':
        await toolbox.prompt(uid, name, '<b>📎 Данные вложения</b>\n\nОтправьте кастомный эмодзи, стикер или GIF.')
    elif name == 'encrypted_msg':
        await toolbox.prompt(uid, name, '<b>✎ Изменить текст</b>\n\nОтправьте сообщение для замены символов.')
    elif name in ('greetings', 'greeting_toggle'):
        await show_greetings(uid, toggle=name == 'greeting_toggle')
    elif name == 'give_id':
        if uid not in toolbox.id_modes:
            toolbox.id_modes[uid] = asyncio.create_task(toolbox.id_timeout(uid))
        await toolbox.notify(uid, 'Показываю ID авторов новых личных сообщений Telegram Business.',
                             section=name, reply_markup=buttons([[('Остановить', 'mm:give_id_stop', 'danger')]]))
    elif name == 'give_id_stop':
        await toolbox.stop_ids(uid)
        await toolbox.notify(uid, 'Показ ID выключен.', section='give_id')


# Only the latest prompt per administrator is valid, and only in this process.
power_prompts: dict[int, tuple[str, int, float]] = {}


@dp.message(Command('off'), F.chat.type == 'private')
async def power_prompt(message: types.Message):
    uid = message.from_user.id
    if uid not in ADMIN_ID or message.chat.id != uid:
        return
    toolbox.close_mode(uid)
    token = secrets.token_hex(12)
    power_prompts.pop(uid, None)
    prompt = await message.answer(
        'Выключить сервер? Все службы остановятся. Подтверждение действует 60 секунд.',
        reply_markup=buttons([[
            ('Выключить', f'mm_off:yes:{token}', 'danger'),
            ('Отмена', f'mm_off:no:{token}', 'primary'),
        ]]),
    )
    power_prompts[uid] = (token, prompt.message_id, time.monotonic() + 60)


def poweroff():
    command = ['/usr/bin/systemctl', 'poweroff']
    if os.geteuid() != 0:
        command = ['/usr/bin/sudo', '-n', *command]
    subprocess.run(command, check=True, timeout=10, stdin=subprocess.DEVNULL)


@dp.callback_query(F.message.chat.type == 'private', F.data.startswith('mm_off:'))
async def power_button(callback: types.CallbackQuery):
    uid = callback.from_user.id
    msg = callback.message
    parts = callback.data.split(':')
    pending = power_prompts.get(uid)
    if (uid not in ADMIN_ID or not isinstance(msg, types.Message) or msg.chat.id != uid
            or len(parts) != 3 or parts[1] not in ('yes', 'no') or not pending
            or pending[:2] != (parts[2], msg.message_id) or time.monotonic() >= pending[2]):
        await callback.answer('Подтверждение недействительно. Отправьте /off ещё раз.', show_alert=True)
        return
    # Consume before any await so simultaneous taps cannot execute twice.
    del power_prompts[uid]
    await callback.answer()
    if parts[1] == 'no':
        await msg.edit_text('Выключение отменено.')
        return
    await msg.edit_text('Выключаю сервер…')
    try:
        await asyncio.to_thread(poweroff)
    except (OSError, subprocess.SubprocessError):
        log.exception('Не удалось выключить сервер')
        await msg.edit_text('Не удалось подтвердить выключение. Проверьте журнал messages-manager.service.')


async def notify_started(bot: Bot):
    async def send(uid):
        delay = 5
        while True:
            try:
                await bot.send_message(uid, 'Система запущена ✅', request_timeout=10)
                return
            except TelegramRetryAfter as exc:
                wait = exc.retry_after
            except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError):
                wait = delay
                delay = min(60, delay * 2)
            except TelegramAPIError as exc:
                log.warning('Уведомление о запуске не доставлено: %s', type(exc).__name__)
                return
            await asyncio.sleep(wait)

    await asyncio.gather(*(send(uid) for uid in set(ADMIN_ID)))


@dp.message(Command('echo', 'encrypted_msg', 'greetings', 'give_id'), F.chat.type == 'private')
async def message_tool(message: types.Message, command):
    await open_tool(message.from_user.id, command.command)


@dp.callback_query(F.message.chat.type == 'private', F.data.in_({'mm:greeting_toggle', 'mm:give_id_stop'}))
async def tool_button(callback: types.CallbackQuery):
    await callback.answer()
    await open_tool(callback.from_user.id, callback.data.split(':', 1)[1])


@dp.callback_query(F.message.chat.type == 'private', F.data.startswith('mm_cancel:'))
async def cancel_button(callback: types.CallbackQuery):
    uid = callback.from_user.id
    mode = toolbox.modes.get(uid)
    if not mode or mode[1] != callback.data.split(':', 1)[1]:
        return await callback.answer('Действие уже завершено.')
    await callback.answer()
    toolbox.close_mode(uid)
    await toolbox.notify(uid, 'Действие отменено.', section=mode[0])


@dp.callback_query(F.message.chat.type == 'private', F.data.startswith('ui:'))
async def page_button(callback: types.CallbackQuery):
    await menu_screens(callback.bot).page(callback.from_user.id, callback)


async def startup(bot):
    toolbox.bot = bot
    async with business_engine.begin() as conn:
        await conn.run_sync(BusinessBase.metadata.create_all)
    global extensions
    if config.FORUM_CHAT_ID and extensions is None:
        extensions = BotExtensions(BASE_DIR, ADMIN_ID, config, toolbox)
        dp.callback_query.outer_middleware(extensions)
        dp.message.outer_middleware(extensions)


async def shutdown():
    if extensions:
        await extensions.close()
    await toolbox.close()
    await business_engine.dispose()

MEDIA_URL_REGEX = (
    r"https?://(?:"
    r"(?:www\.|m\.|vm\.|vt\.)?tiktok\.com|"
    r"(?:www\.|m\.)?instagram\.com|(?:www\.)?instagr\.am|"
    r"(?:www\.|m\.|music\.)?youtube\.com|(?:www\.)?youtu\.be|"
    r"(?:www\.|m\.)?twitch\.tv|clips\.twitch\.tv"
    r")/[^\s<]+"
)

MEDIA_MESSAGE_REGEX = rf"(?i)^\s*{MEDIA_URL_REGEX}\s*$"


def is_media_link_message(value: str) -> bool:
    return bool(re.fullmatch(MEDIA_URL_REGEX, value.strip(), flags=re.IGNORECASE))

@dp.message(F.chat.type == 'private', F.text.regexp(MEDIA_MESSAGE_REGEX))
async def handle_media_link(message: types.Message, state: FSMContext):
    await state.clear()
    raw_url = (message.text or "").strip()
    match = re.fullmatch(MEDIA_URL_REGEX, raw_url, flags=re.IGNORECASE)
    if not match:
        return

    url = match.group(0)
    try:
        _, platform = normalize_media_url(url)
    except MediaDownloadError as exc:
        await message.answer(f"Не удалось распознать ссылку: {html.escape(str(exc))}")
        return
    request_id = public_media_id(url)
    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            async with download_slots:
                data = await download_media(
                    url,
                    tmp_dir,
                    cookie_files=COOKIE_FILES,
                    timeout_seconds=DOWNLOAD_TIMEOUT_SECONDS,
                    max_images=MAX_SLIDESHOW_IMAGES,
                    max_file_bytes=TELEGRAM_FILE_LIMIT_MB * 1024 * 1024,
                )
        except MediaDownloadError as exc:
            logger.error("download.failed | platform=%s | media_id=%s | reason=%s", platform, request_id, exc)
            await message.answer(
                "<tg-emoji emoji-id='5458779239941681169'>😔</tg-emoji> "
                f"Не удалось скачать публикацию.\n\n{html.escape(str(exc))}"
            )
            return
        except Exception as exc:
            logger.error(
                "download.unexpected_error | platform=%s | media_id=%s | error=%s",
                platform, request_id, type(exc).__name__,
            )
            await message.answer(
                "<tg-emoji emoji-id='5458779239941681169'>😔</tg-emoji> "
                "Внутренняя ошибка загрузки. Администратор уже может увидеть подробности в журнале."
            )
            return

        title = html.escape(data.title[:760])
        author_name = html.escape(data.author[:120])
        caption = (
            f"<tg-emoji emoji-id='5771887475421090729'>👤</tg-emoji> <b>{author_name}</b>"
            f" · {html.escape(PLATFORM_NAMES[data.platform])}\n\n{title}"
        )

        videos = data.videos
        if videos:
            try:
                await message.answer_video(
                    video=FSInputFile(videos[0]),
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    supports_streaming=True,
                )
            except Exception as exc:
                logger.error("upload.failed | media_id=%s | type=video | error=%s", data.media_id, type(exc).__name__)
                await message.answer(
                    "<tg-emoji emoji-id='5458779239941681169'>😔</tg-emoji> "
                    "Видео скачано, но Telegram не принял файл. Попробуйте ещё раз."
                )
                return
            return

        images = data.images
        if images:
            try:
                # Telegram принимает не больше 10 элементов в одном альбоме.
                # Длинный TikTok-фотопост отправляем несколькими альбомами,
                # сохраняя исходный порядок и подпись только у первого кадра.
                for start in range(0, len(images), 10):
                    chunk = images[start:start + 10]
                    if len(chunk) == 1:
                        await message.answer_photo(
                            photo=FSInputFile(chunk[0]),
                            caption=caption if start == 0 else None,
                            parse_mode=ParseMode.HTML,
                        )
                        continue
                    media_group = [
                        InputMediaPhoto(
                            media=FSInputFile(img_path),
                            caption=caption if start == 0 and idx == 0 else None,
                            parse_mode=ParseMode.HTML,
                        )
                        for idx, img_path in enumerate(chunk)
                    ]
                    await message.answer_media_group(media=media_group)
            except Exception as exc:
                logger.error("upload.failed | media_id=%s | type=slideshow | error=%s", data.media_id, type(exc).__name__)
                await message.answer(
                    "<tg-emoji emoji-id='5458779239941681169'>😔</tg-emoji> "
                    "Слайд-шоу скачано, но Telegram не принял изображения. Попробуйте ещё раз."
                )
                return
            return

    await message.answer("<tg-emoji emoji-id='5458779239941681169'>😔</tg-emoji> Подходящий контент не найден.")

moscow_tz = timezone(timedelta(hours=3))

def get_random_greeting() -> str:
    now = datetime.now(moscow_tz)
    hour = now.hour
    if 0 <= hour < 12:
        time_greetings = ["Доброе утро"]
    elif 12 <= hour < 18:
        time_greetings = ["Добрый день"]
    else:
        time_greetings = ["Добрейший вечерочек"]
    normal_greetings = [
        "Хай", "Привет", "Здравствуйте", "Добро пожаловать", 
        "Салют", "Здорова", "Приветик", "Приветствую"
    ]
    return random.choice(normal_greetings + time_greetings)




class BusinessBase(DeclarativeBase):
    pass

class BusinessMessageCache(BusinessBase):
    """Кэш предыдущих версий бизнес-сообщений для удаления и изменения."""
    __tablename__ = "data"

    message_id: Mapped[int] = mapped_column("id", Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_type: Mapped[str] = mapped_column("type", String, default="text")
    content: Mapped[str] = mapped_column(String, default="")
    file_id: Mapped[str] = mapped_column(String, default="")
    content_signature: Mapped[str | None] = mapped_column(String, nullable=True)
    sender_name: Mapped[str] = mapped_column("from_name", String, default="Неизвестный")
    sender_username: Mapped[str | None] = mapped_column("from_username", String, nullable=True)
    sender_user_id: Mapped[int | None] = mapped_column("from_user_id", BigInteger, nullable=True)
    deleted_processed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

class BusinessUserSettings(BusinessBase):
    """Постоянные настройки приветствий владельца бизнес-аккаунта."""
    __tablename__ = "user_settings"

    owner_user_id: Mapped[int] = mapped_column("user_id", BigInteger, primary_key=True)
    greetings_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

class BusinessGreetingHistory(BusinessBase):
    """Постоянная история приветствий по владельцу и бизнес-чату."""
    __tablename__ = "greeting_history"

    owner_user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    last_greeted_at: Mapped[int] = mapped_column(BigInteger, nullable=False)

business_engine = create_async_engine(f"sqlite+aiosqlite:///{database_path()}", echo=False)
business_session = async_sessionmaker(business_engine, expire_on_commit=False, class_=AsyncSession)
BUSINESS_MEDIA_METHODS = {
    "photo": ("send_photo", "photo"),
    "animation": ("send_animation", "animation"),
    "video": ("send_video", "video"),
    "video_note": ("send_video_note", "video_note"),
    "voice": ("send_voice", "voice"),
    "audio": ("send_audio", "audio"),
    "sticker": ("send_sticker", "sticker"),
    "document": ("send_document", "document"),
}
business_greeting_locks: WeakValueDictionary[tuple[int, int], asyncio.Lock] = WeakValueDictionary()


def business_owner_id(connection: Any) -> int:
    owner = getattr(connection, "user", None)
    return getattr(owner, "id", None) or connection.user_chat_id


def format_deleted_author(name: str, username: str | None) -> str:
    safe_name = html.escape(name or "Неизвестный", quote=False)
    if username:
        safe_username = html.escape(username.lstrip("@"), quote=False)
        return f"Удалил {safe_name} (@{safe_username})"
    return f"Удалил {safe_name}"


def is_owner_business_message(message: BusinessMessageCache, connection: Any) -> bool:
    owner_id = business_owner_id(connection)
    if message.sender_user_id is not None:
        return message.sender_user_id == owner_id

    owner = getattr(connection, "user", None)
    owner_username = getattr(owner, "username", None)
    if owner_username and message.sender_username:
        return message.sender_username.lstrip("@").casefold() == owner_username.lstrip("@").casefold()
    owner_name = getattr(owner, "full_name", None)
    return not owner_username and bool(owner_name) and message.sender_name == owner_name


def split_business_text(value: str, limit: int) -> list[str]:
    """Экранирует HTML и делит текст, не разрывая сущности вроде &amp;."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for char in value or "—":
        escaped = html.escape(char, quote=False)
        if current and current_len + len(escaped) > limit:
            chunks.append("".join(current))
            current = []
            current_len = 0
        current.append(escaped)
        current_len += len(escaped)
    if current:
        chunks.append("".join(current))
    return chunks or ["—"]


async def send_deleted_business_texts(bot: Bot, chat_id: int, messages: list[BusinessMessageCache]) -> None:
    if len(messages) == 1:
        message = messages[0]
        prefix = (
            f"<b>Удаленное сообщение</b>\n"
            f"{format_deleted_author(message.sender_name, message.sender_username)}"
            "\n\n<b>Содержание:</b>\n"
        )
        for content in split_business_text(message.content, 4000 - len(prefix)):
            await bot.send_message(chat_id, prefix + content)
        return

    header = (
        "<tg-emoji emoji-id='5841541824803509441'>🗑</tg-emoji> "
        "<b>Массовое удаление сообщений:</b>\n\n"
    )
    separator = "\n\n---\n\n"
    blocks: list[str] = []
    for message in messages:
        prefix = (
            "<tg-emoji emoji-id='5879770735999717115'>👤</tg-emoji> "
            f"<b>{format_deleted_author(message.sender_name, message.sender_username)}</b>\n"
        )
        for content in split_business_text(message.content, 3500 - len(prefix)):
            blocks.append(prefix + content)

    current = header
    for block in blocks:
        addition = block if current == header else separator + block
        if current != header and len(current) + len(addition) > 4000:
            await bot.send_message(chat_id, current)
            current = header + block
        else:
            current += addition
    if current != header:
        await bot.send_message(chat_id, current)


async def send_deleted_business_media(bot: Bot, chat_id: int, message: BusinessMessageCache) -> None:
    method_name, media_param = BUSINESS_MEDIA_METHODS[message.message_type]
    send_method = getattr(bot, method_name)
    deleted_by = format_deleted_author(message.sender_name, message.sender_username)

    if message.message_type in {"sticker", "video_note"}:
        await send_method(chat_id, **{media_param: message.file_id})
        await bot.send_message(chat_id, f"<b>Удаленное сообщение</b>\n{deleted_by}")
        return

    caption = f"<b>Удаленное сообщение</b>\n{deleted_by}"
    caption_prefix = "\n\n<b>Подпись:</b>\n"
    caption_budget = max(1, 1000 - len(caption) - len(caption_prefix))
    content_parts = split_business_text(message.content, caption_budget) if message.content else []
    if len(content_parts) == 1:
        caption += caption_prefix + content_parts[0]

    await send_method(chat_id, **{media_param: message.file_id}, caption=caption)
    if len(content_parts) > 1:
        text_prefix = "<b>Подпись к удаленному медиа:</b>\n"
        for content in split_business_text(message.content, 4000 - len(text_prefix)):
            await bot.send_message(chat_id, text_prefix + content)


async def mark_business_messages_processed(chat_id: int, message_ids: list[int]) -> None:
    if not message_ids:
        return
    async with business_session() as session:
        await session.execute(
            delete(BusinessMessageCache)
            .where(
                BusinessMessageCache.chat_id == chat_id,
                BusinessMessageCache.message_id.in_(message_ids),
            )
        )
        await session.commit()


async def business_greeting_is_due(session: AsyncSession, owner_id: int, chat_id: int) -> bool:
    history = await session.get(BusinessGreetingHistory, (owner_id, chat_id))
    if history is None:
        return True
    now_timestamp = int(datetime.now(timezone.utc).timestamp())
    return now_timestamp - history.last_greeted_at >= int(GREETING_COOLDOWN.total_seconds())


async def remember_business_greeting(owner_id: int, chat_id: int) -> None:
    async with business_session() as session:
        history = await session.get(BusinessGreetingHistory, (owner_id, chat_id))
        now_timestamp = int(datetime.now(timezone.utc).timestamp())
        if history is None:
            session.add(
                BusinessGreetingHistory(
                    owner_user_id=owner_id,
                    chat_id=chat_id,
                    last_greeted_at=now_timestamp,
                )
            )
        else:
            history.last_greeted_at = now_timestamp
        await session.commit()


def business_content_signature(message):
    import hashlib
    entities = [entity.model_dump(mode='json',exclude_none=True) for entity in (message.entities or message.caption_entities or [])]
    content = {'text':message.text or message.caption or '', 'entities':entities}
    return hashlib.sha256(json.dumps(content,ensure_ascii=False,sort_keys=True).encode()).hexdigest()


async def save_business_message(session: AsyncSession, message: types.Message) -> None:
    content = message.text or message.caption or ""
    media_candidates = (
        ("photo", message.photo[-1] if message.photo else None),
        ("animation", message.animation),
        ("video", message.video),
        ("video_note", message.video_note),
        ("voice", message.voice),
        ("audio", message.audio),
        ("sticker", message.sticker),
        ("document", message.document),
    )
    message_type = "text"
    file_id = ""
    for candidate_type, media in media_candidates:
        if media:
            message_type = candidate_type
            file_id = media.file_id
            break

    cache = await session.get(BusinessMessageCache, (message.message_id, message.chat.id))
    if cache is None:
        cache = BusinessMessageCache(message_id=message.message_id, chat_id=message.chat.id)
        session.add(cache)

    cache.content_signature = business_content_signature(message)
    cache.message_type = message_type
    cache.content = content
    cache.file_id = file_id
    cache.sender_name = message.from_user.full_name if message.from_user else "Неизвестный"
    cache.sender_username = message.from_user.username if message.from_user else None
    cache.sender_user_id = message.from_user.id if message.from_user else None
    cache.deleted_processed = False
    await session.commit()


@dp.deleted_business_messages()
async def handle_deleted_business_messages(deleted: BusinessMessagesDeleted):
    try:
        connection = await deleted.bot.get_business_connection(deleted.business_connection_id)
    except Exception:
        logger.exception("business.connection_failed | event=deleted")
        return
    if connection.user_chat_id not in ADMIN_ID:
        return

    async with business_session() as session:
        result = await session.execute(
            select(BusinessMessageCache).where(
                BusinessMessageCache.message_id.in_(deleted.message_ids),
                BusinessMessageCache.chat_id == deleted.chat.id,
                BusinessMessageCache.deleted_processed.is_(False),
            )
        )
        by_id = {item.message_id: item for item in result.scalars().all()}
        deleted_messages = [by_id[mid] for mid in deleted.message_ids if mid in by_id]

    if not deleted_messages:
        return
    owner_messages = [item for item in deleted_messages if is_owner_business_message(item, connection)]
    report_messages = [item for item in deleted_messages if not is_owner_business_message(item, connection)]

    try:
        text_messages = [item for item in report_messages if item.message_type == "text"]
        if text_messages:
            await send_deleted_business_texts(deleted.bot, connection.user_chat_id, text_messages)
        for item in report_messages:
            if item.message_type != "text":
                await send_deleted_business_media(deleted.bot, connection.user_chat_id, item)
    except Exception:
        logger.exception("business.deleted_forward_failed")
        await mark_business_messages_processed(
            deleted.chat.id,
            [item.message_id for item in owner_messages],
        )
        return

    await mark_business_messages_processed(
        deleted.chat.id,
        [item.message_id for item in deleted_messages],
    )


# Combine edits arriving together in the same business chat, like mass deletions.
business_edit_batches = {}


def edited_business_author(item):
    return format_deleted_author(item['sender_name'],item['sender_username']).replace('Удалил','Изменил',1)


async def send_edited_business_texts(bot, chat_id, items):
    single = len(items) == 1
    header = '' if single else '✏️ <b>Массовое изменение сообщений:</b>\n\n'
    separator = '\n\n---\n\n'
    blocks = []
    for item in items:
        author = edited_business_author(item)
        prefix = (f'<b>Измененное сообщение</b>\n{author}\n\n<b>Содержание:</b>\n'
                  if single else f"<tg-emoji emoji-id='5879770735999717115'>👤</tg-emoji> <b>{author}</b>\n")
        content = item['before'] + '\n→\n' + item['after']
        if item['media_changed']:
            content += '\n\nВложение изменено.'
        for part in split_business_text(content,max(1,3800-len(prefix))):
            blocks.append(prefix+part)
    current = header
    for block in blocks:
        addition = block if current == header else separator+block
        if current != header and len(current)+len(addition)>4000:
            await bot.send_message(chat_id,current)
            current = header+block
        else:
            current += addition
    if current != header:
        await bot.send_message(chat_id,current)


async def flush_edited_business_messages(bot, chat_id, key):
    try:
        await asyncio.sleep(1)
        items = business_edit_batches.pop(key,[])
        if items:
            await send_edited_business_texts(bot,chat_id,items)
    except asyncio.CancelledError:
        business_edit_batches.pop(key,None)
        raise
    except Exception:
        logger.exception('business.edit_notification_failed')


def queue_edited_business_message(bot, recipient, connection_id, source_chat, item):
    key = (recipient,connection_id,source_chat)
    if key in business_edit_batches:
        business_edit_batches[key].append(item)
    else:
        business_edit_batches[key] = [item]
        toolbox.spawn(flush_edited_business_messages(bot,recipient,key))


@dp.edited_business_message()
async def handle_edited_business_message(message: types.Message):
    try:
        connection = await message.bot.get_business_connection(message.business_connection_id)
        if connection.user_chat_id not in ADMIN_ID:
            return
        owner_id = business_owner_id(connection)
        lock = business_greeting_locks.setdefault((owner_id,message.chat.id),asyncio.Lock())
        async with lock:
            async with business_session() as session:
                old = await session.get(BusinessMessageCache,(message.message_id,message.chat.id))
                current = message.text or message.caption or ''
                old_text = old.content if old else '(предыдущая версия не сохранена)'
                new_media = next((m.file_id for m in (message.photo[-1] if message.photo else None,message.animation,message.video,message.video_note,message.voice,message.audio,message.sticker,message.document) if m), '')
                changed = (old is None or old.content != current or old.file_id != new_media or
                           bool(old.content_signature and old.content_signature != business_content_signature(message)))
                own_message = is_owner_business_message(old,connection) if old else bool(message.from_user and message.from_user.id == owner_id)
                notification = None
                if changed and not own_message:
                    notification = {
                        'sender_name': (old.sender_name if old else message.from_user.full_name if message.from_user else None) or 'Неизвестный',
                        'sender_username': old.sender_username if old else getattr(message.from_user,'username',None),
                        'before': old_text or '(без текста)',
                        'after': current or '(без текста)',
                        'media_changed': bool(old and old.file_id != new_media),
                    }
                await save_business_message(session,message)
                if notification:
                    queue_edited_business_message(message.bot,connection.user_chat_id,
                        message.business_connection_id,message.chat.id,notification)
    except Exception:
        logger.exception('business.edit_notification_failed')


@dp.business_message()
async def handle_business_message(message: types.Message):
    try:
        connection = await message.bot.get_business_connection(message.business_connection_id)
    except Exception:
        logger.exception("business.connection_failed | event=message")
        return
    if connection.user_chat_id not in ADMIN_ID:
        return

    owner_id = business_owner_id(connection)
    await toolbox.business_message(message, owner_id, connection.user_chat_id)
    lock_key = (owner_id, message.chat.id)
    lock = business_greeting_locks.setdefault(lock_key, asyncio.Lock())
    async with lock:
        async with business_session() as session:
            settings = await session.get(BusinessUserSettings, owner_id)
            should_greet = (
                bool(settings and settings.greetings_enabled)
                and message.from_user is not None
                and not message.from_user.is_bot
                and message.from_user.id != owner_id
                and await business_greeting_is_due(session, owner_id, message.chat.id)
            )
            await save_business_message(session, message)

        if not should_greet:
            return

        full_name = html.escape(message.from_user.full_name or "Неизвестный", quote=False)
        if message.from_user.username:
            username = html.escape(message.from_user.username, quote=False)
            user_info = (
                "<tg-emoji emoji-id='5875465628285931233'>✈️</tg-emoji> "
                f"@{username} | <tg-emoji emoji-id='5879770735999717115'>👤</tg-emoji> "
                f"{message.from_user.id}"
            )
        else:
            user_info = (
                "<tg-emoji emoji-id='5879770735999717115'>👤</tg-emoji> "
                f"{message.from_user.id}"
            )
        welcome_text = (
            "<tg-emoji emoji-id='5458904472598095631'>👋</tg-emoji> "
            f"{get_random_greeting()}, {full_name}!\n\n"
            "Если у вас возникли вопросы или нужна помощь, пожалуйста, пишите четко и по делу. "
            "Прошу избегать сообщений вроде «алё», «ну», «??» и других подобных.\n\n"
            "Спасибо за понимание и уважение "
            "<tg-emoji emoji-id='5442678635909621223'>❤️</tg-emoji>\n\n"
            f"{user_info}"
        )
        try:
            sent_message = await message.bot.send_message(
                chat_id=message.chat.id,
                text=welcome_text,
                reply_to_message_id=message.message_id,
                business_connection_id=message.business_connection_id,
            )
        except Exception:
            logger.exception("business.greeting_send_failed")
            return

        try:
            await remember_business_greeting(owner_id, message.chat.id)
        except Exception:
            logger.exception("business.greeting_history_failed")
        try:
            await message.bot.pin_chat_message(
                chat_id=message.chat.id,
                message_id=sent_message.message_id,
                business_connection_id=message.business_connection_id,
            )
        except Exception:
            logger.exception("business.greeting_pin_failed")
YTDLP_RELEASE_URL = "https://pypi.org/pypi/yt-dlp/json"


def version_key(value: str) -> tuple[int, ...]:
    numbers = re.findall(r"\d+", value)
    return tuple(int(number) for number in numbers[:4])


async def get_latest_ytdlp_version() -> str:
    timeout = aiohttp.ClientTimeout(total=15)
    headers = {"User-Agent": f"MessageManager/{VERSION} update-check"}
    async with aiohttp.ClientSession(
        timeout=timeout,
        headers=headers,
        trust_env=False,
    ) as session:
        async with session.get(YTDLP_RELEASE_URL) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)
    latest = str(payload.get("info", {}).get("version", "")).strip()
    if not latest or not version_key(latest):
        raise RuntimeError("PyPI вернул некорректную версию")
    return latest


async def check_ytdlp_update() -> tuple[str, bool]:
    latest = await get_latest_ytdlp_version()
    update_available = version_key(latest) > version_key(YTDLP_VERSION)
    return latest, update_available


async def notify_ytdlp_status_on_startup(bot: Bot) -> None:
    """Silent unless a newer yt-dlp release exists."""
    try:
        latest, available = await check_ytdlp_update()
    except Exception:
        logger.exception("yt-dlp.startup_check_failed")
        return
    if not available:
        return
    markup = types.InlineKeyboardMarkup(inline_keyboard=[[
        types.InlineKeyboardButton(text='⬆️ Обновить yt-dlp', callback_data='update_ytdlp')]])
    message = ('<b>Доступно обновление yt-dlp</b>\n\n'
               f'Установлено: <code>{html.escape(YTDLP_VERSION)}</code>\n'
               f'Доступно: <code>{html.escape(latest)}</code>')
    for admin_id in ADMIN_ID:
        try:
            await bot.send_message(admin_id, message, reply_markup=markup, parse_mode='HTML')
        except Exception:
            logger.exception('yt-dlp.startup_notification_failed')

_ytdlp_update_lock = asyncio.Lock()

@dp.callback_query(F.message.chat.type == 'private', F.data == 'update_ytdlp')
async def update_ytdlp_callback(callback: types.CallbackQuery):
    global restart_requested
    if callback.from_user.id not in ADMIN_ID:
        await callback.answer('Нет доступа', show_alert=True)
        return
    if _ytdlp_update_lock.locked():
        await callback.answer('Обновление уже выполняется', show_alert=True)
        return
    await callback.answer()
    async with _ytdlp_update_lock:
        try:
            code, output = await run_process(sys.executable, '-m', 'pip', 'install',
                '--disable-pip-version-check', '--no-input', '--upgrade',
                'yt-dlp[default,curl-cffi]', timeout=600)
            if code:
                logger.error('yt-dlp.update_failed | code=%s | %s', code, output[-4000:])
                await menu_screen(callback.bot,callback.from_user.id,'updates',
                    f'Обновление не удалось (код {code}). Подробности в log.log.',message=callback.message)
                return
            global YTDLP_VERSION
            YTDLP_VERSION = installed_version('yt-dlp')
            await menu_screen(callback.bot,callback.from_user.id,'updates',
                f'✅ yt-dlp обновлён до <code>{html.escape(YTDLP_VERSION)}</code>.', parse_mode='HTML',message=callback.message)
            restart_requested = True
            await dp.stop_polling()
        except Exception:
            logger.exception('yt-dlp.update_failed')
            await menu_screen(callback.bot,callback.from_user.id,'updates',
                'Ошибка обновления. Подробности в log.log.',message=callback.message)

PROFILE_LANGUAGES = ('', 'ru', 'en')


async def apply_telegram_setting(method, **kwargs):
    try:
        await method(**kwargs, request_timeout=8)
        return True
    except TelegramAPIError as exc:
        log.warning('Настройка Telegram %s: %s', method.__name__, type(exc).__name__)
        return False


def remember_menu_admins(current, *, removed=()):
    with contextlib.closing(sqlite3.connect(database_path())) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS command_menu_admins (uid INTEGER PRIMARY KEY)')
        previous = {uid for uid, in db.execute('SELECT uid FROM command_menu_admins')}
        db.executemany('INSERT OR IGNORE INTO command_menu_admins (uid) VALUES (?)', ((uid,) for uid in current))
        db.executemany('DELETE FROM command_menu_admins WHERE uid = ?', ((uid,) for uid in removed))
    return previous


async def clear_commands(bot, scope, languages=PROFILE_LANGUAGES):
    cleared = True
    for language in languages:
        if not await apply_telegram_setting(bot.delete_my_commands, scope=scope, language_code=language):
            cleared = False
    return cleared


async def setup_commands(bot: Bot):
    scopes = [
        types.BotCommandScopeDefault(),
        types.BotCommandScopeAllPrivateChats(),
        types.BotCommandScopeAllGroupChats(),
        types.BotCommandScopeAllChatAdministrators(),
    ]
    if config.FORUM_CHAT_ID:
        scopes.extend([
            types.BotCommandScopeChat(chat_id=config.FORUM_CHAT_ID),
            types.BotCommandScopeChatAdministrators(chat_id=config.FORUM_CHAT_ID),
        ])
    for scope in scopes:
        await clear_commands(bot, scope)

    admins = set(ADMIN_ID)
    previous = await asyncio.to_thread(remember_menu_admins, admins)
    removed = []
    for uid in sorted(previous - admins):
        if await clear_commands(bot, types.BotCommandScopeChat(chat_id=uid)):
            removed.append(uid)
    if removed:
        await asyncio.to_thread(remember_menu_admins, admins, removed=removed)

    for uid in sorted(admins):
        scope = types.BotCommandScopeChat(chat_id=uid)
        await clear_commands(bot, scope, PROFILE_LANGUAGES[1:])
        commands = [types.BotCommand(command=command, description=label)
                    for command, label in bot_commands()]
        await apply_telegram_setting(bot.set_my_commands, commands=commands, scope=scope)


async def setup_profile(bot: Bot):
    for language in PROFILE_LANGUAGES:
        await apply_telegram_setting(bot.set_my_name, name='' if language else BOT_NAME, language_code=language)
        await apply_telegram_setting(bot.set_my_description, description='', language_code=language)
        await apply_telegram_setting(bot.set_my_short_description, short_description='', language_code=language)


async def main():
    os.umask(0o077)
    configure_logging()
    if not BOT_TOKEN:
        raise RuntimeError('Укажите BOT_TOKEN в config.py.')
    if not ADMIN_ID:
        raise RuntimeError('Укажите ADMIN_ID в config.py.')
    bot = Bot(token=BOT_TOKEN, session=AiohttpSession(proxy=config.PROXY_URL),
              default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        try:
            await setup_commands(bot)
        except Exception as exc:
            log.warning('Не удалось обновить меню Telegram: %s', type(exc).__name__)
        await setup_profile(bot)
        await startup(bot)
        tasks = [asyncio.create_task(notify_started(bot))]
        if config.CHECK_UPDATES:
            tasks.append(asyncio.create_task(notify_ytdlp_status_on_startup(bot)))
        try:
            await dp.start_polling(bot, close_bot_session=False)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        try:
            await shutdown()
        finally:
            await bot.session.close()


if __name__ == '__main__':
    asyncio.run(main())
    if restart_requested:
        os.execv(sys.executable, [sys.executable, str(BASE_DIR / 'main.py')])
