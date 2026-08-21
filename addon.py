import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from resources.lib.epg_parser import EPGParser
from resources.lib.m3u_parser import M3UParser
from resources.lib.playback import PlaybackHandler
from resources.lib.playlists import PlaylistStore
from resources.lib.router import Router

ADDON = xbmcaddon.Addon()
def _handle_from_argv():
    """Kodi passes -1 (or nothing) when the addon runs via RunPlugin."""
    try:
        return int(sys.argv[1])
    except (IndexError, ValueError):
        return -1


HANDLE = _handle_from_argv()
BASE_URL = sys.argv[0]

PROFILE = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
_URL_SCHEME_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9+.\-]*://\S+$')

router = Router(BASE_URL, HANDLE)
playback = PlaybackHandler()
store = PlaylistStore(PROFILE)


def L(string_id):
    return ADDON.getLocalizedString(string_id)


def setting(key, default=''):
    try:
        return (ADDON.getSetting(key) or '').strip() or default
    except Exception:
        return default


def setting_int(key, default):
    try:
        return int(ADDON.getSetting(key) or default)
    except (ValueError, TypeError):
        return default


def cache_ttl():
    """Playlist cache lifetime in seconds; 0 disables caching."""
    return max(0, setting_int('cache_minutes', 60)) * 60


def notify(heading, message, icon=xbmcgui.NOTIFICATION_INFO):
    xbmcgui.Dialog().notification(heading, message, icon)


def end_action(refresh=False):
    """Finish an action route: never navigate, optionally reload the list.

    When clicked from the addon's own listing Kodi is waiting for a directory,
    so it must be told the navigation failed; otherwise it opens an empty
    folder after the dialog closes. Launched from the settings window or a
    context menu (RunAddon) the same call returns to that previous window,
    keeping it open. Under a true RunPlugin (handle -1) there is no
    directory, so closing must be skipped -- and Container.Refresh would
    reload whatever unrelated window happens to be open, so it is only
    useful with a real handle.
    """
    if HANDLE >= 0:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False, updateListing=False)
        if refresh:
            xbmc.executebuiltin('Container.Refresh')


def make_m3u_parser():
    return M3UParser(timeout=setting_int('timeout', 30),
                     user_agent=setting('user_agent') or None)


def make_epg_parser():
    return EPGParser(timeout=setting_int('timeout', 30),
                     user_agent=setting('user_agent') or None)


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------

def _cache_path(name):
    if not os.path.isdir(PROFILE):
        os.makedirs(PROFILE, exist_ok=True)
    return os.path.join(PROFILE, name)


def _cache_key(prefix, source):
    return f'{prefix}_{hashlib.sha1(source.encode("utf-8")).hexdigest()[:16]}.json'


def cache_read(name, ttl=None):
    ttl = cache_ttl() if ttl is None else ttl
    if ttl <= 0:
        return None
    path = _cache_path(name)
    try:
        if time.time() - os.path.getmtime(path) > ttl:
            return None
        with open(path, 'r', encoding='utf-8') as handle:
            return json.load(handle)
    except Exception:
        return None


def cache_write(name, payload):
    try:
        with open(_cache_path(name), 'w', encoding='utf-8') as handle:
            json.dump(payload, handle)
    except Exception as exc:
        xbmc.log(f'[m3uplayer] cache write failed ({name}): {exc}', xbmc.LOGWARNING)


def cache_drop(name):
    try:
        os.remove(_cache_path(name))
    except OSError:
        pass


# --------------------------------------------------------------------------
# input helpers
# --------------------------------------------------------------------------

def ask_text(heading, default=''):
    """Prompt with Kodi's keyboard; returns None if the user cancelled."""
    keyboard = xbmc.Keyboard(default, heading)
    keyboard.doModal()
    if not keyboard.isConfirmed():
        return None
    return keyboard.getText().strip()


def is_valid_url(url):
    return bool(_URL_SCHEME_RE.match(url or ''))


def default_name_for(url):
    """Derive a readable fallback name from a playlist URL."""
    tail = url.split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1]
    for suffix in ('.m3u8', '.m3u', '.txt'):
        if tail.lower().endswith(suffix):
            tail = tail[:-len(suffix)]
            break
    return tail or url.split('://', 1)[-1].split('/', 1)[0] or 'Playlist'


# --------------------------------------------------------------------------
# routes
# --------------------------------------------------------------------------

@router.route('/')
def root():
    items = []

    for playlist in store.load():
        label = playlist.get('name') or default_name_for(playlist['url'])
        items.append({
            'label': label,
            'path': router.url_for(open_playlist, playlist_id=playlist['id']),
            'icon': 'DefaultPlaylist.png',
            'context': _playlist_context_menu(playlist),
        })

    # Legacy single-URL settings still work, shown alongside stored playlists.
    if setting('m3u_url'):
        items.append({
            'label': L(30030),
            'path': router.url_for(load_remote_m3u),
            'icon': 'DefaultFolder.png',
        })
    if setting('m3u_file'):
        items.append({
            'label': L(30031),
            'path': router.url_for(load_local_m3u),
            'icon': 'DefaultFolder.png',
        })

    items.append({
        'label': L(30070),
        'path': router.url_for(add_playlist_url),
        'icon': 'DefaultAddSource.png',
        'is_action': True,
    })
    items.append({
        'label': L(30071),
        'path': router.url_for(add_playlist_file),
        'icon': 'DefaultAddSource.png',
        'is_action': True,
    })

    if setting('epg_url') or setting('epg_file'):
        items.append({
            'label': L(30032),
            'path': router.url_for(refresh_epg),
            'icon': 'DefaultAddonPVRClient.png',
            'is_action': True,
        })

    items.append({
        'label': L(30033),
        'path': router.url_for(open_settings),
        'icon': 'DefaultAddonSettings.png',
        'is_action': True,
    })

    router.list_items(items)


def _playlist_context_menu(playlist):
    pid = playlist['id']
    # RunAddon(id, path) activates the Videos window on the plugin URL, so
    # the route runs in navigation mode (main GUI thread, valid handle) and
    # the rename/EPG/removal dialogs can render. RunPlugin() would run it as
    # a standalone background script where dialogs never appear.
    def run(action):
        return f'RunAddon(plugin.video.m3uplayer,/playlist/{pid}/{action})'
    return [
        (L(30082), run('refresh')),
        (L(30080), run('rename')),
        (L(30086), run('epg')),
        (L(30081), run('remove')),
    ]


@router.route('/playlist/add_url')
def add_playlist_url():
    end_action(refresh=_add_playlist_url())


def _add_playlist_url():
    """Returns True when a playlist was added (so the list needs a reload)."""
    url = ask_text(L(30072))
    if url is None:
        return False
    if not is_valid_url(url):
        notify('M3U Player', L(30079), xbmcgui.NOTIFICATION_ERROR)
        return False
    if store.exists_url(url):
        notify('M3U Player', L(30077), xbmcgui.NOTIFICATION_WARNING)
        return False

    name = ask_text(L(30073), default_name_for(url))
    if name is None:
        return False
    epg_url = ask_text(L(30074), '')
    if epg_url is None:
        epg_url = ''
    if epg_url and not is_valid_url(epg_url):
        notify('M3U Player', L(30079), xbmcgui.NOTIFICATION_ERROR)
        return False

    if store.add(name or default_name_for(url), url, epg_url, kind='remote') is None:
        notify('M3U Player', L(30078), xbmcgui.NOTIFICATION_ERROR)
        return False
    notify('M3U Player', L(30076))
    return True


@router.route('/playlist/manage')
def manage_playlists():
    """Playlist manager for the settings screen, where there is no
    context menu: pick a playlist, then pick an action."""
    changed = False
    while True:
        playlists = store.load()
        if not playlists:
            xbmcgui.Dialog().ok('M3U Player', L(30087))
            break

        labels = [f"{p.get('name') or default_name_for(p['url'])}"
                  f"  [{'file' if p.get('kind') == 'local' else 'url'}]"
                  for p in playlists]
        choice = xbmcgui.Dialog().select(L(30091), labels)
        if choice < 0:
            break

        playlist = playlists[choice]
        actions = [L(30080), L(30086), L(30082), L(30081)]  # rename/epg/refresh/remove
        action = xbmcgui.Dialog().select(playlist.get('name', ''), actions)
        if action < 0:
            continue

        if action == 0:
            changed |= _rename_playlist(playlist['id'])
        elif action == 1:
            changed |= _edit_playlist_epg(playlist['id'])
        elif action == 2:
            _drop_playlist_caches(playlist)
            notify('M3U Player', L(30082))
            changed = True
        elif action == 3:
            changed |= _remove_playlist(playlist['id'])

    end_action(refresh=changed)


@router.route('/playlist/add_file')
def add_playlist_file():
    end_action(refresh=_add_playlist_file())


def _add_playlist_file():
    path = xbmcgui.Dialog().browseSingle(1, L(30075), 'files', '.m3u|.m3u8')
    if not path:
        return False
    if store.exists_url(path, kind='local'):
        notify('M3U Player', L(30077), xbmcgui.NOTIFICATION_WARNING)
        return False

    name = ask_text(L(30073), default_name_for(path))
    if name is None:
        return False

    if store.add(name or default_name_for(path), path, '', kind='local') is None:
        notify('M3U Player', L(30078), xbmcgui.NOTIFICATION_ERROR)
        return False
    notify('M3U Player', L(30076))
    return True


@router.route('/playlist/<playlist_id>')
def open_playlist(playlist_id):
    playlist = store.get(playlist_id)
    if playlist is None:
        notify('M3U Player', L(30078), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return

    kind = playlist.get('kind', 'remote')
    parser = make_m3u_parser()
    loader = parser.parse_local if kind == 'local' else parser.parse_remote
    cache_name = _cache_key('channels', f'{kind}:{playlist["url"]}')

    channels = _load_channels(playlist['url'], loader, cache_name)
    if channels is None:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return

    groups = _distinct_groups(channels)
    if len(groups) > 1:
        # Offer a group picker: "All channels" plus one entry per group.
        _list_group_picker(playlist, channels, groups)
    else:
        list_channels(channels, epg_url=playlist.get('epg_url', ''))


def _distinct_groups(channels):
    """Return the ordered, de-duplicated list of group titles."""
    seen = []
    for ch in channels:
        g = (ch.get('group') or '').strip()
        if g and g not in seen:
            seen.append(g)
    return seen


def _list_group_picker(playlist, channels, groups):
    """Show a folder with 'All channels' + one sub-folder per group."""
    epg_url = playlist.get('epg_url', '')
    pid = playlist['id']
    items = []

    all_li = xbmcgui.ListItem(label=L(30093))
    all_li.setArt({'icon': 'DefaultFolder.png', 'thumb': 'DefaultFolder.png'})
    items.append((router.url_for(open_playlist, playlist_id=pid), all_li, True))

    for group in groups:
        li = xbmcgui.ListItem(label=group)
        li.setArt({'icon': 'DefaultFolder.png', 'thumb': 'DefaultFolder.png'})
        items.append((router.url_for(list_group, playlist_id=pid, group=group),
                      li, True))

    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.addDirectoryItems(HANDLE, items, len(items))
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(HANDLE)


@router.route('/playlist/<playlist_id>/group/<path:group>')
def list_group(playlist_id, group):
    playlist = store.get(playlist_id)
    if playlist is None:
        notify('M3U Player', L(30078), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return

    kind = playlist.get('kind', 'remote')
    parser = make_m3u_parser()
    loader = parser.parse_local if kind == 'local' else parser.parse_remote
    cache_name = _cache_key('channels', f'{kind}:{playlist["url"]}')

    channels = _load_channels(playlist['url'], loader, cache_name)
    if channels is None:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return

    filtered = [c for c in channels if (c.get('group') or '').strip() == group]
    list_channels(filtered, epg_url=playlist.get('epg_url', ''))


def _drop_playlist_caches(playlist):
    kind = playlist.get('kind', 'remote')
    cache_drop(_cache_key('channels', f'{kind}:{playlist["url"]}'))
    if playlist.get('epg_url'):
        cache_drop(_cache_key('epg', playlist['epg_url']))


def _rename_playlist(playlist_id):
    playlist = store.get(playlist_id)
    if playlist is None:
        return False
    name = ask_text(L(30073), playlist.get('name', ''))
    if not name:
        return False
    if not store.update(playlist_id, name=name):
        return False
    notify('M3U Player', L(30085))
    return True


def _edit_playlist_epg(playlist_id):
    playlist = store.get(playlist_id)
    if playlist is None:
        return False
    epg_url = ask_text(L(30074), playlist.get('epg_url', ''))
    if epg_url is None:
        return False
    if epg_url and not is_valid_url(epg_url):
        notify('M3U Player', L(30079), xbmcgui.NOTIFICATION_ERROR)
        return False
    if not store.update(playlist_id, epg_url=epg_url):
        return False
    if epg_url:
        cache_drop(_cache_key('epg', epg_url))
    return True


def _remove_playlist(playlist_id):
    playlist = store.get(playlist_id)
    if playlist is None:
        return False
    label = playlist.get('name') or default_name_for(playlist['url'])
    if not xbmcgui.Dialog().yesno('M3U Player', f'{L(30083)}\n{label}'):
        return False
    if not store.remove(playlist_id):
        return False
    _drop_playlist_caches(playlist)
    notify('M3U Player', L(30084))
    return True


# Context-menu entry points (invoked through RunAddon, i.e. in navigation
# mode with a valid handle, so they must always end with end_action() or
# Kodi would show an empty folder when the route returns).
@router.route('/playlist/<playlist_id>/rename')
def rename_playlist(playlist_id):
    end_action(refresh=_rename_playlist(playlist_id))


@router.route('/playlist/<playlist_id>/epg')
def edit_playlist_epg(playlist_id):
    end_action(refresh=_edit_playlist_epg(playlist_id))


@router.route('/playlist/<playlist_id>/remove')
def remove_playlist(playlist_id):
    end_action(refresh=_remove_playlist(playlist_id))


@router.route('/playlist/<playlist_id>/refresh')
def refresh_playlist(playlist_id):
    playlist = store.get(playlist_id)
    if playlist is None:
        end_action()
        return
    _drop_playlist_caches(playlist)
    end_action(refresh=True)


def _load_channels(source, loader, cache_name):
    cached = cache_read(cache_name)
    if cached is not None:
        return cached
    try:
        channels = loader(source)
    except Exception as exc:
        notify('M3U Player', f'{L(30053)}: {exc}', xbmcgui.NOTIFICATION_ERROR)
        xbmc.log(f'[m3uplayer] playlist load failed: {exc}', xbmc.LOGERROR)
        return None
    if not channels:
        notify('M3U Player', L(30052), xbmcgui.NOTIFICATION_WARNING)
        return None
    cache_write(cache_name, channels)
    return channels


@router.route('/load_remote_m3u')
def load_remote_m3u():
    url = setting('m3u_url')
    if not url:
        notify('M3U Player', L(30050), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    channels = _load_channels(url, make_m3u_parser().parse_remote,
                              _cache_key('channels', f'remote:{url}'))
    if channels is None:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    list_channels(channels)


@router.route('/load_local_m3u')
def load_local_m3u():
    path = setting('m3u_file')
    if not path:
        notify('M3U Player', L(30051), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    channels = _load_channels(path, make_m3u_parser().parse_local,
                              _cache_key('channels', f'local:{path}'))
    if channels is None:
        xbmcplugin.endOfDirectory(HANDLE, succeeded=False)
        return
    list_channels(channels)


# --------------------------------------------------------------------------
# EPG
# --------------------------------------------------------------------------

def load_epg(epg_url='', force=False):
    """Return EPG data for a specific URL, falling back to the global setting."""
    url = epg_url or setting('epg_url')
    path = '' if epg_url else setting('epg_file')
    if not url and not path:
        return {}

    cache_name = _cache_key('epg', url or path)
    if not force:
        cached = cache_read(cache_name)
        if cached is not None:
            return cached

    parser = make_epg_parser()
    try:
        data = parser.parse_remote(url) if url else parser.parse_local(path)
    except Exception as exc:
        xbmc.log(f'[m3uplayer] EPG load failed: {exc}', xbmc.LOGERROR)
        return {}

    # datetimes are not JSON-serialisable; store ISO strings for the cache.
    jsonable = _epg_to_jsonable(data)
    cache_write(cache_name, jsonable)
    return jsonable


def _epg_to_jsonable(epg):
    out = {}
    for ch_id, channel in epg.items():
        out[ch_id] = dict(channel, programmes=[
            dict(prog,
                 start=prog['start'].isoformat() if prog['start'] else None,
                 stop=prog['stop'].isoformat() if prog['stop'] else None)
            for prog in channel['programmes']
        ])
    return out


@router.route('/refresh_epg')
def refresh_epg():
    data = load_epg(force=True)
    if data:
        notify('EPG', L(30055) % len(data))
    else:
        notify('EPG', L(30056), xbmcgui.NOTIFICATION_WARNING)
    end_action()


def _now_playing(entry):
    now = datetime.now(timezone.utc)
    for prog in entry.get('programmes', []):
        start, stop = prog.get('start'), prog.get('stop')
        if not start or not stop:
            continue
        try:
            start = datetime.fromisoformat(start) if isinstance(start, str) else start
            stop = datetime.fromisoformat(stop) if isinstance(stop, str) else stop
        except ValueError:
            continue
        if start <= now <= stop:
            return prog
    return None


def _epg_titles(epg, channel):
    if not epg:
        return None, ''
    entry = epg.get(channel.get('tvg-id') or '')
    if entry is None:
        return None, ''
    now = _now_playing(entry)
    if not now:
        return None, ''
    return now.get('title') or None, now.get('description') or ''


# --------------------------------------------------------------------------
# playback
# --------------------------------------------------------------------------

@router.route('/play/<path:url>')
def play(url, manifest_type=None, drm_key=None, license_type=None,
         stream_headers=None, user_agent=None, referer=None,
         inputstreamaddon=None):
    item = playback.resolve(url,
                            manifest_type=manifest_type,
                            drm_key=drm_key,
                            license_type=license_type,
                            stream_headers=stream_headers,
                            user_agent=user_agent,
                            referer=referer,
                            inputstreamaddon=inputstreamaddon)
    if item is not None:
        xbmcplugin.setResolvedUrl(HANDLE, True, item)
    else:
        notify('M3U Player', L(30054), xbmcgui.NOTIFICATION_ERROR)
        xbmcplugin.setResolvedUrl(HANDLE, False, xbmcgui.ListItem())


@router.route('/settings')
def open_settings():
    end_action()
    ADDON.openSettings()


def list_channels(channels, epg_url=''):
    epg = load_epg(epg_url)
    items = []

    for channel in channels:
        url = channel.get('url')
        name = channel.get('name') or 'Unknown'
        now_title, now_desc = _epg_titles(epg, channel)
        label = f'{name} - {now_title}' if now_title else name

        li = xbmcgui.ListItem(label=label)
        li.setInfo('video', {
            'title': label,
            'plot': now_desc or channel.get('description', ''),
            'duration': channel.get('duration', 0),
            'genre': channel.get('group', ''),
            'mediatype': 'video',
        })
        logo = channel.get('logo', '')
        if logo:
            li.setArt({'thumb': logo, 'icon': logo, 'poster': logo})

        if not url:
            # 'localplay=...' or otherwise unresolvable: show the channel but
            # mark it non-playable so Kodi does not try to stream an empty URL.
            li.setProperty('IsPlayable', 'false')
            li.setInfo('video', {'plot': L(30089)})
            items.append(('', li, False))
            continue

        li.setProperty('IsPlayable', 'true')
        params = {'manifest_type': channel.get('manifest_type', 'hls')}
        for key in ('drm_key', 'license_type', 'stream_headers',
                    'user_agent', 'referer', 'inputstreamaddon'):
            if channel.get(key):
                params[key] = channel[key]

        items.append((router.url_for(play, url=url, **params), li, False))

    xbmcplugin.setContent(HANDLE, 'videos')
    xbmcplugin.addDirectoryItems(HANDLE, items, len(items))
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.addSortMethod(HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    xbmcplugin.endOfDirectory(HANDLE)


if __name__ == '__main__':
    router.run()
