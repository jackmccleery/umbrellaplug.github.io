# -*- coding: utf-8 -*-
"""
	Umbrella Add-on
	MDBList recommendation sections as movie / TV show lists.

	MDBList publishes "recommended" sections. A free account can read `rising` ("Rising Fast");
	the personalised ones (e.g. `because-watched`, `recommended`) need an MDBList supporter plan.
	One request returns movies and shows together, so each menu keeps only its own type.

	&section=<name> picks the section (default: rising), &limit=N caps the number of items.
"""

import re
from resources.lib.modules import control, log_utils, mdblist

DEFAULT_SECTION = 'rising'
MAX_ITEMS = 200
# Where the section lives under MDBList's API. The first path is tried first; a 404 falls through
# to the next, so either layout works.
SECTION_PATHS = ('/lists/recommended/%s', '/recommended/%s')
_TYPE_NAMES = {'movies': ('movie', 'movies'), 'shows': ('show', 'shows', 'tv', 'series')}

_MESSAGES = {
	'premium': 'This MDBList section needs a supporter plan',
	'ratelimited': 'MDBList is rate limited, try again later',
	'notfound': 'MDBList recommendations are not available',
	'error': 'Could not load MDBList recommendations',
}


def _clean_section(section):
	"""Section names go into a URL path, so allow only plain slug characters."""
	section = (section or '').strip().lower()
	return section if re.fullmatch(r'[a-z0-9_-]{1,64}', section) else DEFAULT_SECTION


def _fetch(section):
	"""Returns (json_payload, None) or (None, reason) where reason is a key of _MESSAGES."""
	for template in SECTION_PATHS:
		url = mdblist.mdblist_baseurl + template % section
		try: response = mdblist.session.get(url, timeout=mdblist._TIMEOUT)
		except mdblist.MDBListRateLimited: return None, 'ratelimited'
		except Exception:
			log_utils.error()
			return None, 'error'
		code = getattr(response, 'status_code', None)
		if code is None: return None, 'error' # not a normal response object
		if code == 404: continue # try the next path layout
		if code == 403: return None, 'premium'
		if code != 200:
			log_utils.log('MDBList recommended/%s returned HTTP %s' % (section, code), level=log_utils.LOGDEBUG)
			return None, 'error'
		try: return response.json(), None
		except ValueError: return None, 'error'
	return None, 'notfound'


def _items_of_type(payload, media_type):
	"""Pick the movie or show entries out of the response, whichever way it is laid out:
	{'movies': [...], 'shows': [...]}  or  one flat list whose entries carry a 'mediatype'."""
	if isinstance(payload, dict):
		items = payload.get(media_type)
		if isinstance(items, list): return items
		flat = payload.get('items')
	else:
		flat = payload
	if isinstance(flat, list):
		wanted = _TYPE_NAMES[media_type]
		return [i for i in flat if isinstance(i, dict) and str(i.get('mediatype', '')).lower() in wanted]
	log_utils.log('MDBList recommendations: unrecognised response layout (%s)' % (sorted(payload) if isinstance(payload, dict) else type(payload).__name__), level=log_utils.LOGDEBUG)
	return []


def _values_from(items, media_type, limit):
	values = []
	for i in items:
		try:
			imdb = str(i.get('imdb_id') or i.get('imdb') or '')
			title = i.get('title') or ''
			if not imdb or not title: continue # no id to look the title up by
			year = i.get('release_year') or i.get('year')
			entry = {'title': title, 'originaltitle': title, 'year': str(year) if year else '',
				'premiered': year or '', 'imdb': imdb, 'rank': i.get('rank'), 'next': ''}
			if media_type == 'shows': entry['tvshowtitle'] = title
			values.append(entry)
			if len(values) >= limit: break
		except Exception: log_utils.error()
	return values


def get(media_type, section=None, limit=None, folderName=''):
	"""media_type is 'movies' or 'shows'."""
	from resources.lib.menus.movies import Movies
	from resources.lib.menus.tvshows import TVshows
	menu, items = (Movies() if media_type == 'movies' else TVshows()), []
	try:
		try: limit = max(1, min(int(limit), MAX_ITEMS))
		except (TypeError, ValueError): limit = MAX_ITEMS
		if not mdblist.getMDBListCredentialsInfo():
			control.notification(title='MDBList', message='MDBList authorization required', icon=mdblist.mdblist_icon)
		else:
			payload, problem = _fetch(_clean_section(section))
			if problem and problem != 'ratelimited': # the session already notified about rate limits
				control.notification(title='MDBList', message=_MESSAGES[problem], icon=mdblist.mdblist_icon)
			if payload is not None:
				# MDBList's own ranking is kept: worker() preserves order, and sort() is deliberately not called.
				menu.list = _values_from(_items_of_type(payload, media_type), media_type, limit)
				menu.worker()
				items = menu.list or []
	except Exception:
		log_utils.error()
	# An empty list is still handed to the builder: it hides the busy dialog and finishes the directory.
	if media_type == 'movies': menu.movieDirectory(items, next=False, folderName=folderName)
	else: menu.tvshowDirectory(items, next=False, folderName=folderName)
