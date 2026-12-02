# -*- coding: utf-8 -*-
"""
	Umbrella Add-on
	Combined "Recently Watched" list from Trakt.

	One directory containing movies AND TV shows, newest first, where each TV show
	appears once (at the time its most recent episode was watched) instead of once
	per episode. Intended to be used as a single widget.
"""

from itertools import groupby
from resources.lib.database import cache
from resources.lib.modules import control, log_utils, trakt

getSetting = control.setting

HISTORY_URL = 'https://api.trakt.tv/users/me/history?limit=%s&page=%s'
PAGE_SIZE = 100 # rows per Trakt request
MAX_PAGES = 10 # safety cap (1000 history rows) so a binge-heavy history can't loop forever
MAX_ITEMS = 200


def _entry_from_row(row):
	"""Turn one Trakt history row into the value dict the movie/show indexers expect.
	Movie rows describe the movie; episode rows are reduced to their parent show."""
	kind = row.get('type')
	if kind == 'movie': media = row.get('movie')
	elif kind == 'episode': media = row.get('show')
	else: return None
	if not media or not media.get('title'): return None
	ids = media.get('ids') or {}
	title = media['title']
	values = {
		'title': title,
		'originaltitle': title,
		'year': str(media['year']) if media.get('year') else '',
		'imdb': str(ids.get('imdb') or ''),
		'tmdb': str(ids.get('tmdb') or ''),
		'lastplayed': row.get('watched_at') or '',
		'next': '',
	}
	if kind == 'movie':
		values['tvdb'] = ''
		values['mediatype'] = 'movies'
		dedupe_key = ('movie', ids.get('trakt') or ids.get('slug') or title)
	else:
		values['tvdb'] = str(ids.get('tvdb') or '')
		values['tvshowtitle'] = title
		values['mediatype'] = 'tvshows'
		dedupe_key = ('show', ids.get('trakt') or ids.get('slug') or title)
	return values, dedupe_key


def _fetch_recent(limit):
	"""Walk /users/me/history (newest first) collecting `limit` distinct movies/shows.
	Many consecutive episodes of one show collapse into one entry, so more than one page
	may be needed to reach `limit`. Returned list is JSON-like so cache.get can store it."""
	results, seen = [], set()
	for page in range(1, MAX_PAGES + 1):
		rows = trakt.getTraktAsJson(HISTORY_URL % (PAGE_SIZE, page), silent=True)
		if not rows or not isinstance(rows, list): break
		for row in rows:
			try: parsed = _entry_from_row(row)
			except Exception:
				log_utils.error()
				continue
			if not parsed: continue
			values, key = parsed
			if key in seen: continue
			seen.add(key)
			results.append(values)
			if len(results) >= limit: return results
		if len(rows) < PAGE_SIZE: break # last page
	return results


def _recent_entries(limit):
	# Same freshness rule the existing Trakt history lists use: bypass the cache as soon as
	# Trakt reports new activity, otherwise honor the "Trakt history" cache duration setting.
	if trakt.getBrowseActivity() > cache.timeout(_fetch_recent, limit):
		return cache.get(_fetch_recent, 0, limit)
	try: hours = int(getSetting('cache.trakthistory'))
	except (TypeError, ValueError): hours = 24
	return cache.get(_fetch_recent, hours, limit)


def get(limit=None, label_media=False, folderName=''):
	from sys import argv
	from resources.lib.menus.movies import Movies
	from resources.lib.menus.tvshows import TVshows
	handle = int(argv[1])
	try:
		try: limit = max(1, min(int(limit), MAX_ITEMS))
		except (TypeError, ValueError): limit = max(1, min(int(getSetting('page.item.limit') or 20), MAX_ITEMS))
		tagged = []
		if not trakt.getTraktCredentialsInfo():
			control.hide()
			control.notification(message='Trakt authorization required')
		else:
			entries = _recent_entries(limit) or []
			movie_menu, tv_menu = Movies(), TVshows()
			# worker() fills in TMDb metadata/art (mostly from the metacache) and drops items it can't resolve.
			movie_menu.list = [dict(e) for e in entries if e['mediatype'] == 'movies']
			movie_menu.worker()
			tv_menu.list = [dict(e) for e in entries if e['mediatype'] == 'tvshows']
			tv_menu.worker()
			# Tag each item with its kind rather than trusting a 'mediatype' value that metadata may overwrite.
			tagged = [('movies', i) for i in (movie_menu.list or [])] + [('tvshows', i) for i in (tv_menu.list or [])]
			# ISO-8601 UTC timestamps sort correctly as strings; stable sort keeps ties in Trakt order.
			tagged.sort(key=lambda t: t[1].get('lastplayed') or '', reverse=True)
			# The directory builders append in the order given and each call is one "batch", so feed
			# them consecutive same-type runs to keep movies and shows interleaved by watch time.
			for kind, group in groupby(tagged, key=lambda t: t[0]):
				run = [item for _, item in group]
				if kind == 'movies':
					movie_menu.movieDirectory(run, next=False, finalize=False, label_media=label_media, folderName=folderName)
				else:
					tv_menu.tvshowDirectory(run, next=False, finalize=False, label_media=label_media, folderName=folderName)
			if not tagged:
				control.hide()
				control.notification(title=32001, message=33049)
	except Exception:
		log_utils.error()
		control.hide()
	# Mixed content: use a poster-capable container, same as the combined search results.
	control.content(handle, 'movies')
	control.directory(handle, cacheToDisc=False)
