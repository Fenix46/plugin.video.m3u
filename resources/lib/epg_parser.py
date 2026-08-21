import gzip
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests
import xbmc

_GZIP_MAGIC = b'\x1f\x8b'
_XMLTV_TIME_RE = re.compile(r'^\s*(\d{14})(?:\s*([+-]\d{4}))?')


class EPGParser:
    def __init__(self, timeout=30, user_agent=None):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': user_agent or 'Mozilla/5.0 (Kodi EPG Parser)'
        })

    def parse_remote(self, url):
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            content = resp.content
            if content[:2] == _GZIP_MAGIC:
                content = gzip.decompress(content)
            return self._parse_xml(content)
        except Exception as exc:
            xbmc.log(f'[m3uplayer] remote EPG failed ({url}): {exc}', xbmc.LOGERROR)
            raise

    def parse_local(self, filepath):
        try:
            with open(filepath, 'rb') as handle:
                content = handle.read()
            if content[:2] == _GZIP_MAGIC:
                content = gzip.decompress(content)
            return self._parse_xml(content)
        except Exception as exc:
            xbmc.log(f'[m3uplayer] local EPG failed ({filepath}): {exc}', xbmc.LOGERROR)
            raise

    def _parse_xml(self, xml_content):
        # ET handles the encoding declaration itself when fed bytes.
        root = ET.fromstring(xml_content)

        # One pass over programmes, grouped by channel id, instead of an
        # XPath lookup per channel (which was quadratic and broke on ids
        # containing quotes).
        by_channel = defaultdict(list)
        for prog in root.findall('programme'):
            ch_id = prog.get('channel')
            if not ch_id:
                continue
            by_channel[ch_id].append({
                'start': self._parse_time(prog.get('start')),
                'stop': self._parse_time(prog.get('stop')),
                'title': self._text(prog.find('title')),
                'description': self._text(prog.find('desc')),
            })

        for programmes in by_channel.values():
            programmes.sort(key=lambda p: (p['start'] is None, p['start']))

        epg = {}
        for channel in root.findall('channel'):
            ch_id = channel.get('id')
            if not ch_id:
                continue
            names = [self._text(el) for el in channel.findall('display-name')]
            names = [n for n in names if n]
            icon = channel.find('icon')
            epg[ch_id] = {
                'name': names[0] if names else ch_id,
                'names': names or [ch_id],
                'logo': icon.get('src', '') if icon is not None else '',
                'programmes': by_channel.pop(ch_id, []),
            }

        # Programmes whose channel was never declared still deserve an entry.
        for ch_id, programmes in by_channel.items():
            epg[ch_id] = {
                'name': ch_id,
                'names': [ch_id],
                'logo': '',
                'programmes': programmes,
            }

        return epg

    @staticmethod
    def _text(element):
        if element is None or element.text is None:
            return ''
        return element.text.strip()

    @staticmethod
    def _parse_time(time_str):
        """Parse an XMLTV timestamp into an aware UTC datetime."""
        if not time_str:
            return None
        match = _XMLTV_TIME_RE.match(time_str)
        if not match:
            return None
        stamp, offset = match.groups()
        try:
            parsed = datetime.strptime(stamp, '%Y%m%d%H%M%S')
        except ValueError:
            return None

        if offset:
            sign = 1 if offset[0] == '+' else -1
            delta = timedelta(hours=int(offset[1:3]), minutes=int(offset[3:5]))
            return (parsed - sign * delta).replace(tzinfo=timezone.utc)
        # No offset given: XMLTV says treat it as local time.
        return parsed.astimezone(timezone.utc)

    def get_now_playing(self, epg_data, channel_id):
        now = datetime.now(timezone.utc)
        channel = epg_data.get(channel_id)
        if not channel:
            return None
        for prog in channel['programmes']:
            if prog['start'] and prog['stop'] and prog['start'] <= now <= prog['stop']:
                return prog
        return None
