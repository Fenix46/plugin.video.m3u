import re
import sys
from urllib.parse import urlparse, parse_qsl, urlencode, quote, unquote

import xbmc
import xbmcaddon
import xbmcplugin
import xbmcgui


class Router:
    def __init__(self, base_url, handle):
        # The base URL must always be 'plugin://<addon-id>' so that url_for()
        # generates correct absolute URLs regardless of which route launched
        # the plugin. Using argv[0] directly would embed the current path
        # (e.g. /playlist/<id>) and cause url_for to duplicate it.
        addon_id = self._extract_addon_id(base_url)
        self.base_url = f'plugin://{addon_id}'
        self.handle = handle
        self.addon = xbmcaddon.Addon()
        self._routes = {}

    @staticmethod
    def _extract_addon_id(url):
        """Extract the addon id from a plugin:// URL or fall back to the
        xbmcaddon.Addon() id."""
        try:
            parsed = urlparse(url)
            if parsed.scheme == 'plugin' and parsed.hostname:
                return parsed.hostname
        except Exception:
            pass
        # Fallback: use the addon's own id.
        try:
            import xbmcaddon
            return xbmcaddon.Addon().getAddonInfo('id')
        except Exception:
            return 'plugin.video.m3uplayer'

    def route(self, path):
        def decorator(func):
            self._routes[path] = func
            return func
        return decorator

    def url_for(self, func, **kwargs):
        path = None
        for p, f in self._routes.items():
            if f == func:
                path = p
                break
        if path is None:
            raise ValueError(f'No route registered for {func.__name__}')

        remaining = dict(kwargs)
        for key in list(remaining):
            placeholder = f'<{key}>'
            path_placeholder = f'<path:{key}>'
            if path_placeholder in path:
                # path converters may contain slashes, keep them readable
                path = path.replace(path_placeholder, quote(str(remaining.pop(key)), safe='/'))
            elif placeholder in path:
                path = path.replace(placeholder, quote(str(remaining.pop(key)), safe=''))

        url = f'{self.base_url}{path}'
        if remaining:
            url += '?' + urlencode(remaining)
        return url

    def run(self):
        # Kodi passes the route differently depending on how the plugin was
        # launched:
        #   - Normal navigation: argv[0] = full plugin URL (with path),
        #     argv[2] = query string (may be empty).
        #   - RunAddon(id, /path): argv[0] = full plugin URL (with path),
        #     argv[2] = EMPTY.
        #   - RunPlugin: argv[0] = base plugin URL, argv[2] = '?path' or 'path'.
        #
        # The safest approach: always extract the path from argv[0] (which
        # contains the full URL), and use argv[2] only for the query string
        # if argv[0] doesn't already have one.
        base = urlparse(sys.argv[0])
        path = base.path or '/'
        query_from_argv0 = base.query

        # If argv[2] is non-empty and argv[0] doesn't have a query, argv[2]
        # may contain either a path (RunPlugin: '?path') or a query string
        # (normal navigation: '?key=value&...'). Distinguish by checking if
        # it contains '=' after the first '?'.
        args2 = sys.argv[2] if len(sys.argv) > 2 else ''
        if args2 and not query_from_argv0:
            if args2.startswith('?'):
                args2 = args2[1:]
            if '=' in args2:
                # It's a query string (key=value pairs)
                query_from_argv0 = args2
            else:
                # It's a path (RunPlugin style)
                path = f'/{args2.lstrip("/")}'

        query = dict(parse_qsl(query_from_argv0))

        for route_path, func in self._routes.items():
            match = re.match(self._pattern_for(route_path), path)
            if not match:
                continue
            kwargs = {k: unquote(v) for k, v in match.groupdict().items()}
            for key, val in query.items():
                kwargs.setdefault(key, val)
            self._call(func, kwargs)
            return

        fallback = self._routes.get('/')
        if fallback is not None:
            self._call(fallback, {})

    @staticmethod
    def _call(func, kwargs):
        code = func.__code__
        accepted = code.co_varnames[:code.co_argcount]
        takes_kwargs = bool(code.co_flags & 0x08)
        if not takes_kwargs:
            kwargs = {k: v for k, v in kwargs.items() if k in accepted}
        func(**kwargs)

    @staticmethod
    def _pattern_for(route_path):
        pattern = ''
        pos = 0
        for token in re.finditer(r'<(?:(path):)?(\w+)>', route_path):
            pattern += re.escape(route_path[pos:token.start()])
            converter, name = token.groups()
            pattern += f'(?P<{name}>.+)' if converter == 'path' else f'(?P<{name}>[^/]+)'
            pos = token.end()
        pattern += re.escape(route_path[pos:])
        return f'^{pattern}$'

    def list_items(self, items):
        if self.handle < 0:
            # Reached via RunPlugin: there is no directory to populate.
            return
        for item in items:
            li = xbmcgui.ListItem(label=item['label'])
            icon = item.get('icon', 'DefaultFolder.png')
            li.setArt({'icon': icon, 'thumb': icon})
            if item.get('context'):
                li.addContextMenuItems(item['context'])

            # Actions (open a keyboard, a file browser, a dialog) must stay
            # folders: a non-folder item makes Kodi try to *play* it, which
            # silently does nothing. The route runs the action, then calls
            # endOfDirectory(False) so Kodi stays on the current listing.
            is_folder = True if item.get('is_action') else item.get('is_folder', True)
            xbmcplugin.addDirectoryItem(self.handle, item['path'], li, is_folder)
        xbmcplugin.endOfDirectory(self.handle)
