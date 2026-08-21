import json
import os
import time
import uuid

import xbmc


class PlaylistStore:
    """Persists the user's playlists as JSON in the addon profile directory."""

    FILENAME = 'playlists.json'

    def __init__(self, profile_dir):
        self.profile_dir = profile_dir
        self.path = os.path.join(profile_dir, self.FILENAME)

    def _ensure_dir(self):
        if not os.path.isdir(self.profile_dir):
            os.makedirs(self.profile_dir, exist_ok=True)

    def load(self):
        try:
            with open(self.path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return []
        except Exception as exc:
            xbmc.log(f'[m3uplayer] playlists.json unreadable: {exc}', xbmc.LOGERROR)
            return []

        if not isinstance(data, list):
            return []
        return [p for p in data if isinstance(p, dict) and p.get('id') and p.get('url')]

    def save(self, playlists):
        self._ensure_dir()
        tmp = self.path + '.tmp'
        try:
            with open(tmp, 'w', encoding='utf-8') as handle:
                json.dump(playlists, handle, indent=2)
            os.replace(tmp, self.path)  # atomic, so a crash cannot truncate the list
            return True
        except Exception as exc:
            xbmc.log(f'[m3uplayer] could not save playlists: {exc}', xbmc.LOGERROR)
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False

    def get(self, playlist_id):
        for playlist in self.load():
            if playlist['id'] == playlist_id:
                return playlist
        return None

    def add(self, name, url, epg_url='', kind='remote'):
        playlists = self.load()
        entry = {
            'id': uuid.uuid4().hex[:12],
            'name': name,
            'url': url,
            'epg_url': epg_url,
            'kind': kind,
            'added': int(time.time()),
        }
        playlists.append(entry)
        return entry if self.save(playlists) else None

    def update(self, playlist_id, **fields):
        playlists = self.load()
        for playlist in playlists:
            if playlist['id'] == playlist_id:
                playlist.update(fields)
                return self.save(playlists)
        return False

    def remove(self, playlist_id):
        playlists = self.load()
        remaining = [p for p in playlists if p['id'] != playlist_id]
        if len(remaining) == len(playlists):
            return False
        return self.save(remaining)

    def exists_url(self, url, kind='remote'):
        return any(p['url'] == url and p.get('kind', 'remote') == kind
                   for p in self.load())
