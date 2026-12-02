# -*- coding: utf-8 -*-
"""
	Umbrella Add-on
	Combined "Recently Watched" list from Trakt or MDBList.

	One directory containing movies AND TV shows, newest first, where each TV show
	appears once (at the time its most recent episode was watched) instead of once
	per episode. Intended to be used as a single widget.

	Source: follows the "Watch history and indicators" setting (MDBList when that is
	selected, otherwise Trakt). &source=trakt or &source=mdblist forces one.
"""

import calendar
from itertools import groupby
from resources.lib.database import cache
from resources.lib.modules import control, log_utils, trakt

getSetting = control.setting

HISTORY_URL = 'https://api.trakt.tv/users/me/history?limit=%s&page=%s'
PAGE_SIZE = 100 # rows per Trakt request
MAX_PAGES = 10 # safety cap (1000 history rows) so a binge-heavy history can't loop forever
MAX_ITEMS = 200


def _epoch(value):
	"""ISO-8601 timestamp -> UTC epoch seconds, 0 if unparseable. Used for ordering so
	timestamps from different providers compare correctly even if formatted differently.
	(Avoids strptime, which fails in threads on some Kodi builds.)"""
	try:
		d, t = str(value).replace(' ', 'T').split('T')[:2]
		y, mo, dd = (int(x) for x in d.split('-'))
		h, mi, s = (int(x) for x in t[:8].split(':'))
		return calendar.timegm((y, mo, dd, h, mi, s, 0, 0, 0))
	except Exception: return 0


def _resolve_source(source):
	from resources.lib.modules import mdblist
	source = (source or '').lower()
	if source in ('trakt', 'mdblist'): return source
	return 'mdblist' if mdblist.getMDBListIndicatorsInfo() else 'trakt'


def _mdblist_entries(limit):
	"""Same entry shape as _fetch_recent(), but read from Umbrella's local MDBList watch
	history (kept current by its existing MDBList sync), so no extra API calls are made.
	Shows are already one row each, carrying their most recent episode's watch time."""
	from resources.lib.modules import mdblist
	entries = []
	for imdb, tmdb, title, year, watched_at in (mdblist.watchedMovies() or []):
		entries.append({'title': title or '', 'originaltitle': title or '', 'year': year or '',
			'imdb': imdb or '', 'tmdb': tmdb or '', 'tvdb': '', 'lastplayed': watched_at or '',
			'next': '', 'mediatype': 'movies'})
	for show in (mdblist.watchedShows() or []):
		ids = show.get('ids') or {}
		entries.append({'imdb': str(ids.get('imdb') or ''), 'tmdb': str(ids.get('tmdb') or ''),
			'tvdb': str(ids.get('tvdb') or ''), 'lastplayed': show.get('last_watched_at') or '',
			'next': '', 'mediatype': 'tvshows'}) # title/art are filled in by TVshows.worker()
	entries.sort(key=lambda e: _epoch(e['lastplayed']), reverse=True)
	return _collapse_duplicates(entries)[:limit]


_ID_FIELDS = ('imdb', 'tmdb', 'tvdb')
_BLANK_IDS = ('', '0', 'None', None)


def _collapse_duplicates(entries):
	"""Merge entries that are the same movie/show. `entries` must be newest first.
	MDBList's local history can hold one show as several rows: episodes synced from MDBList
	carry the show's TMDb id, but episodes marked watched inside Kodi are stored without
	it, and the shows query groups by TMDb-then-IMDb, so the show comes back once per
	variant. Two entries of the same kind are the same title if they share ANY real id;
	the newest keeps its position and borrows any ids it lacks."""
	kept, index = [], {}
	for entry in entries:
		kind = entry.get('mediatype')
		keys = [(kind, f, entry[f]) for f in _ID_FIELDS if entry.get(f) not in _BLANK_IDS]
		match = next((index[k] for k in keys if k in index), None)
		if match is None:
			match = entry
			kept.append(entry)
		else:
			for f in _ID_FIELDS:
				if match.get(f) in _BLANK_IDS and entry.get(f) not in _BLANK_IDS: match[f] = entry[f]
		for f in _ID_FIELDS:
			if match.get(f) not in _BLANK_IDS: index[(kind, f, match[f])] = match
	return kept


def _unique_after_lookup(tagged):
	"""Last line of defence, run after the workers have resolved every item's TMDb id:
	two entries that only turned out to be the same title once their ids were looked up
	(e.g. one stored with just an IMDb id, the other with just a TMDb id) collapse here.
	`tagged` is newest first, so the newest occurrence wins."""
	seen, unique = set(), []
	for kind, item in tagged:
		key = (kind, str(item.get('tmdb') or item.get('imdb') or item.get('title') or ''))
		if key in seen: continue
		seen.add(key)
		unique.append((kind, item))
	return unique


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


def get(limit=None, label_media=False, folderName='', source=None):
	from sys import argv
	from resources.lib.menus.movies import Movies
	from resources.lib.menus.tvshows import TVshows
	handle = int(argv[1])
	try:
		try: limit = max(1, min(int(limit), MAX_ITEMS))
		except (TypeError, ValueError): limit = max(1, min(int(getSetting('page.item.limit') or 20), MAX_ITEMS))
		tagged = []
		source = _resolve_source(source)
		if source == 'mdblist':
			from resources.lib.modules import mdblist
			authorized, provider = mdblist.getMDBListCredentialsInfo(), 'MDBList'
		else:
			authorized, provider = trakt.getTraktCredentialsInfo(), 'Trakt'
		if not authorized:
			control.hide()
			control.notification(message='%s authorization required' % provider)
		else:
			# MDBList is read locally (cheap), so over-fetch a little: whatever duplicates get collapsed
			# below shouldn't leave the list shorter than asked for. Trimmed back to `limit` afterwards.
			entries = (_mdblist_entries(limit + max(5, limit // 4)) if source == 'mdblist' else _recent_entries(limit)) or []
			movie_menu, tv_menu = Movies(), TVshows()
			# worker() fills in TMDb metadata/art (mostly from the metacache) and drops items it can't resolve.
			movie_menu.list = [dict(e) for e in entries if e['mediatype'] == 'movies']
			movie_menu.worker()
			tv_menu.list = [dict(e) for e in entries if e['mediatype'] == 'tvshows']
			tv_menu.worker()
			# Tag each item with its kind rather than trusting a 'mediatype' value that metadata may overwrite.
			tagged = [('movies', i) for i in (movie_menu.list or [])] + [('tvshows', i) for i in (tv_menu.list or [])]
			# Order by real time (not string order); stable sort keeps ties in provider order.
			tagged.sort(key=lambda t: _epoch(t[1].get('lastplayed')), reverse=True)
			tagged = _unique_after_lookup(tagged)[:limit]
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
