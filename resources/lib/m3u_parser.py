import re
from urllib.parse import urljoin

import requests
import xbmc

# Anything that looks like "scheme://" plus Kodi's own scheme-less specials.
_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://')
_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
_EXTINF_RE = re.compile(r'^#EXTINF:\s*(-?\d+(?:\.\d+)?)(.*)$')


def _normalise_headers(val):
    """Normalise a stream_headers value to a JSON object string.

    Lists use either 'Key=Value' (single header) or a JSON object. Kodi's
    inputstream.adaptive expects a JSON object string, so convert the
    'Key=Value' form. Multiple headers are ';'-separated, but values may
    themselves contain ';' (e.g. User-Agent), so we only split on ';' if
    the segment after it looks like another 'Key=' pattern.
    """
    val = val.strip()
    if not val:
        return ''
    if val.startswith('{'):
        # Already JSON.
        return val
    import json
    headers = {}
    # Split on ';' but re-join segments that don't contain '=' (they are
    # continuations of the previous value).
    segments = []
    current = ''
    for part in val.split(';'):
        part = part.strip()
        if not part:
            continue
        if '=' in part and not current:
            # New header starts.
            if current:
                segments.append(current)
            current = part
        elif '=' in part:
            # Another header.
            segments.append(current)
            current = part
        else:
            # Continuation of the previous value (no '=').
            current = f'{current};{part}' if current else part
    if current:
        segments.append(current)

    for seg in segments:
        k, _, v = seg.partition('=')
        if k:
            headers[k.strip()] = v.strip()

    if not headers:
        return val
    return json.dumps(headers)


def _file_type_to_manifest(file_type):
    """Map a KODIPROP file_type value to an inputstream manifest_type."""
    return _normalise_manifest(file_type)


def _normalise_manifest(value):
    """Normalise a manifest type hint to an inputstream.adaptive token."""
    if not value:
        return None
    v = value.lower()
    if v in ('mpd', 'dash'):
        return 'mpd'
    if v in ('m3u8', 'hls'):
        return 'hls'
    if v == 'ism':
        return 'ism'
    return None


def _normalise_license_type(value):
    """Normalise a license type to the full inputstream.adaptive token.

    Lists often use short forms like 'clearkey' or 'widevine'; ISU expects
    the full URN such as 'org.w3.clearkey'.
    """
    if not value:
        return None
    v = value.lower().strip()
    mapping = {
        'clearkey': 'org.w3.clearkey',
        'widevine': 'com.widevine.alpha',
        'widevine-cenc': 'com.widevine.alpha',
        'playready': 'com.microsoft.playready',
    }
    return mapping.get(v, value)


class M3UParser:
    def __init__(self, timeout=30, user_agent=None):
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': user_agent or 'Mozilla/5.0 (Kodi M3U Player)'
        })

    def parse_remote(self, url):
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            if not resp.encoding:
                resp.encoding = 'utf-8'
            return self._parse_content(resp.text, base_url=resp.url)
        except Exception as exc:
            xbmc.log(f'[m3uplayer] remote M3U failed ({url}): {exc}', xbmc.LOGERROR)
            raise

    def parse_local(self, filepath):
        try:
            with open(filepath, 'r', encoding='utf-8', errors='replace') as handle:
                content = handle.read()
            return self._parse_content(content, base_url=filepath)
        except Exception as exc:
            xbmc.log(f'[m3uplayer] local M3U failed ({filepath}): {exc}', xbmc.LOGERROR)
            raise

    def _parse_content(self, content, base_url):
        channels = []
        current = {}
        pending_props = {}
        header_tvg = []

        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line:
                continue

            if line.startswith('#EXTM3U'):
                # The header may declare the EPG source(s) via url-tvg.
                for tvg in _ATTR_RE.findall(line):
                    if tvg[0].lower() == 'url-tvg':
                        header_tvg = [u.strip() for u in tvg[1].split(',') if u.strip()]
                continue

            if line.startswith('#EXTINF:'):
                current = self._parse_extinf(line)
                current.update(pending_props)
                pending_props = {}
                continue

            if line.startswith(('#EXTVLCOPT:', '#KODIPROP:', '#EXTHTTP:', '#KMSURI:')):
                target = current if current else pending_props
                self._parse_option(line, target)
                continue

            if line.startswith('#EXTGRP:'):
                (current if current else pending_props)['group'] = line.split(':', 1)[1].strip()
                continue

            if line.startswith('#'):
                continue

            # A non-comment line is the stream URL (or a special directive such
            # as 'localplay=...'). Relative URLs are resolved against base_url.
            if self._is_absolute(line):
                current['url'] = line
            elif '=' in line and not line.startswith('/'):
                # Special non-URL directive (e.g. localplay=nove). Keep it as-is
                # so the playback layer can interpret it.
                current['url'] = line
            else:
                current['url'] = urljoin(base_url, line)
            channels.append(current)
            current = {}
            pending_props = {}

        return self._post_process(channels, header_tvg)

    @staticmethod
    def _is_absolute(line):
        return bool(_SCHEME_RE.match(line))

    def _parse_extinf(self, line):
        match = _EXTINF_RE.match(line)
        if not match:
            return {'name': 'Unknown', 'duration': 0}

        duration_str, remainder = match.groups()
        try:
            duration = int(float(duration_str))
        except ValueError:
            duration = 0
        # Live streams report -1; Kodi renders a negative duration literally.
        if duration < 0:
            duration = 0

        attrs_part, name = self._split_attrs_and_name(remainder)

        channel = {'duration': duration, 'name': name or 'Unknown'}
        for key, val in _ATTR_RE.findall(attrs_part):
            channel[key.lower()] = val
        return channel

    @staticmethod
    def _split_attrs_and_name(remainder):
        """Split the part after the duration into attributes and display name.

        The name is everything after the first comma that is not inside a
        quoted attribute value, so names containing commas survive intact.
        """
        in_quotes = False
        for idx, char in enumerate(remainder):
            if char == '"':
                in_quotes = not in_quotes
            elif char == ',' and not in_quotes:
                return remainder[:idx], remainder[idx + 1:].strip()
        return remainder, ''

    @staticmethod
    def _parse_option(line, target):
        prefix, _, value = line.partition(':')
        value = value.strip()
        if not value:
            return

        if prefix == '#KMSURI':
            target['drm_key'] = value
            return

        key, sep, val = value.partition('=')
        if not sep:
            return
        key = key.strip().lower()
        val = val.strip()

        if prefix == '#KODIPROP':
            if key == 'inputstream.adaptive.license_key':
                target['drm_key'] = val
            elif key == 'inputstream.adaptive.license_type':
                target['license_type'] = _normalise_license_type(val)
            elif key == 'inputstream.adaptive.manifest_type':
                target['manifest_type_override'] = val
            elif key == 'inputstream.adaptive.file_type':
                # Most reliable manifest type hint (m3u8 / mpd / ...).
                target['file_type'] = val
            elif key == 'inputstreamaddon':
                target['inputstreamaddon'] = val
            elif key in ('inputstream.adaptive.stream_headers',
                         'inputstream.adaptive.manifest_headers'):
                # Value is 'Key=Value' (or JSON in some lists). Normalise to a
                # JSON object string so the playback layer can use it directly.
                target['stream_headers'] = _normalise_headers(val)
            return

        # #EXTVLCOPT / #EXTHTTP
        if key == 'http-user-agent':
            target['user_agent'] = val
        elif key == 'http-referrer':
            target['referer'] = val

    def _post_process(self, channels, header_tvg=None):
        for channel in channels:
            url = channel.get('url', '')

            # Manifest type priority: explicit KODIPROP manifest_type >
            # KODIPROP file_type > detection from the URL. Normalise values
            # like 'dash' to the inputstream.adaptive token 'mpd'.
            file_type = channel.pop('file_type', None)
            manifest_override = channel.pop('manifest_type_override', None)
            channel['manifest_type'] = (
                _normalise_manifest(manifest_override)
                or _file_type_to_manifest(file_type)
                or self._detect_manifest_type(url)
            )

            # 'localplay=xxx' is not a real URL; flag it so playback can skip
            # it (or resolve it later) instead of trying to stream it.
            if url.startswith('localplay='):
                channel['localplay'] = url.split('=', 1)[1].strip()
                channel['url'] = ''

            channel.setdefault('logo', channel.get('tvg-logo', ''))
            if channel.get('group-title'):
                channel['group'] = channel['group-title']
            channel.setdefault('group', '')
            channel.setdefault('description', '')
            channel.setdefault('tvg-id', '')
            channel.setdefault('group-logo', channel.get('group-logo', ''))
        return channels

    @staticmethod
    def _detect_manifest_type(url):
        url_lower = url.lower().split('?', 1)[0]
        if '.mpd' in url_lower:
            return 'mpd'
        if '.ism' in url_lower:
            return 'ism'
        return 'hls'
