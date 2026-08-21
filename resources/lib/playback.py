import json

import xbmc
import xbmcaddon
import xbmcgui

# Kodi 21 introduced the 'inputstream' property; 19/20 only understand the
# old 'inputstreamaddon' name, so pick based on the running version.
_KODI_MAJOR = int(xbmc.getInfoLabel('System.BuildVersion').split('.')[0] or 0)
_INPUTSTREAM_PROP = 'inputstream' if _KODI_MAJOR >= 21 else 'inputstreamaddon'


class PlaybackHandler:
    def __init__(self):
        self.addon = xbmcaddon.Addon()

    def _setting_bool(self, key, default=False):
        try:
            return self.addon.getSettingBool(key)
        except Exception:
            return default

    def _setting(self, key, default=''):
        try:
            return (self.addon.getSetting(key) or '').strip() or default
        except Exception:
            return default

    def resolve(self, url, manifest_type=None, drm_key=None, license_type=None,
                stream_headers=None, user_agent=None, referer=None,
                inputstreamaddon=None):
        if not url:
            # 'localplay=...' channels have no real URL; nothing to resolve.
            xbmc.log('[m3uplayer] resolve: empty url (localplay or unset)',
                     xbmc.LOGWARNING)
            return None

        headers = self._build_headers(stream_headers, user_agent, referer)
        use_ia = self._setting_bool('use_inputstream', True)

        # The inputstream addon to use: honour the per-channel declaration,
        # falling back to inputstream.adaptive when the user enabled it.
        isa = inputstreamaddon or ('inputstream.adaptive' if use_ia else None)

        if isa:
            play_url = url
        elif headers:
            # Without an inputstream addon, headers ride on the URL itself as
            # |Key=Value&Key=Value; Kodi does not URL-decode those values.
            play_url = url + '|' + '&'.join(
                f'{key}={value}' for key, value in headers.items())
        else:
            play_url = url

        li = xbmcgui.ListItem(path=play_url)
        li.setMimeType(self._mime_for(manifest_type))
        li.setContentLookup(False)

        if isa:
            li.setProperty(_INPUTSTREAM_PROP, isa)

            if isa == 'inputstream.adaptive':
                # Deprecated in Kodi 21 in favour of autodetection, but still
                # honoured and more reliable for live streams. The parser now
                # supplies a trustworthy manifest_type, so only fall back to
                # URL detection when it is missing.
                manifest_type = manifest_type or self._detect_manifest(url)
                li.setProperty('inputstream.adaptive.manifest_type', manifest_type)

                if headers:
                    # ISU expects a JSON object string, not key=value pairs.
                    json_headers = json.dumps(headers)
                    li.setProperty('inputstream.adaptive.stream_headers',
                                   json_headers)
                    li.setProperty('inputstream.adaptive.manifest_headers',
                                   json_headers)

                if drm_key:
                    lic = (license_type or 'org.w3.clearkey').lower()
                    if 'clearkey' in lic:
                        # ClearKey: ISU v21 uses drm_legacy, not license_type.
                        li.setProperty('inputstream.adaptive.drm_legacy',
                                       'org.w3.clearkey')
                        li.setProperty('inputstream.adaptive.license_key', drm_key)
                    else:
                        # Widevine / PlayReady: license_type + license_key.
                        li.setProperty('inputstream.adaptive.license_type', lic)
                        li.setProperty('inputstream.adaptive.license_key', drm_key)

        return li

    def _build_headers(self, stream_headers, user_agent, referer):
        """Collect the effective headers as a {name: value} dict."""
        if stream_headers:
            try:
                parsed = json.loads(stream_headers)
            except (ValueError, TypeError):
                xbmc.log(f'[m3uplayer] ignoring invalid JSON stream_headers: '
                         f'{stream_headers!r}', xbmc.LOGWARNING)
            else:
                if isinstance(parsed, dict):
                    return {str(k): str(v) for k, v in parsed.items()}
                xbmc.log(f'[m3uplayer] ignoring non-object stream_headers: '
                         f'{stream_headers!r}', xbmc.LOGWARNING)
        headers = {}
        ua = user_agent or self._setting('user_agent')
        if ua:
            headers['User-Agent'] = ua
        if referer:
            headers['Referer'] = referer
        return headers

    @staticmethod
    def _mime_for(manifest_type):
        return {
            'mpd': 'application/dash+xml',
            'hls': 'application/vnd.apple.mpegurl',
            'ism': 'application/vnd.ms-sstr+xml',
        }.get(manifest_type, 'application/vnd.apple.mpegurl')

    @staticmethod
    def _detect_manifest(url):
        url_lower = url.lower().split('?', 1)[0]
        if '.mpd' in url_lower:
            return 'mpd'
        if '.ism' in url_lower:
            return 'ism'
        return 'hls'
