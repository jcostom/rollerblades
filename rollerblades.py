#!/usr/bin/env python3
"""rollerblades - rotate the Plex cinema trailer preroll by date."""

import json
import logging
import os
import signal
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

import requests
import urllib3

VER = '1.2.0'
USER_AGENT = f'rollerblades.py/{VER}'
KEY = 'CinemaTrailersPrerollID'
HEARTBEAT = '/tmp/rollerblades.heartbeat'
HTTP_TIMEOUT = (5, 30)  # (connect, read) seconds, applied to every request

logger = logging.getLogger('rollerblades')


class PlexError(Exception):
    """Plex rejected a request or returned something unexpected."""


# --- Configuration ---

def load_settings() -> dict:
    settings = {
        'scheme': os.getenv('SCHEME', 'https'),
        'host': os.getenv('HOST'),
        'port': os.getenv('PORT', '32400'),
        'token': os.getenv('TOKEN'),
        'prerolls': os.getenv('PREROLLS', '/config/prerolls.json'),
    }
    missing = [n for n in ('HOST', 'TOKEN') if not settings[n.lower()]]
    if missing:
        raise ValueError(f'missing required variable(s): {", ".join(missing)}')
    try:
        settings['interval'] = int(os.getenv('INTERVAL', 3600))
        settings['use_months'] = int(os.getenv('USE_MONTHS', 1)) == 1
    except ValueError as e:
        raise ValueError(f'INTERVAL and USE_MONTHS must be integers ({e})')
    if settings['interval'] < 1:
        raise ValueError('INTERVAL must be at least 1')
    return settings


def load_prerolls(file: str) -> dict:
    with open(file) as f:
        prerolls = json.load(f)
    if not isinstance(prerolls, dict):
        raise ValueError('top level must be a JSON object')
    return prerolls


# --- Plex ---

class Plex:
    def __init__(self, scheme: str, host: str, port: str, token: str):
        self.url = f'{scheme}://{host}:{port}/:/prefs'
        self.http = requests.Session()
        # Token goes in a header, never the URL, so it can't end up in logs.
        self.http.headers.update({'User-Agent': USER_AGENT,
                                  'X-Plex-Token': token})
        # Plex's certificate is issued for *.plex.direct, not your hostname.
        self.http.verify = False

    def _request(self, method: str, **kwargs) -> requests.Response:
        r = self.http.request(method, self.url, timeout=HTTP_TIMEOUT, **kwargs)
        logger.debug(f'{method} prefs: HTTP {r.status_code}')
        if r.status_code in (401, 403):
            raise PlexError(f'HTTP {r.status_code} - check TOKEN')
        if not r.ok:
            raise PlexError(f'HTTP {r.status_code} {r.text.strip()[:200]}')
        return r

    def get_preroll(self) -> str:
        r = self._request('GET')
        try:
            setting = ET.fromstring(r.content).find(f".//*[@id='{KEY}']")
        except ET.ParseError as e:
            raise PlexError(f'could not parse prefs response: {e}')
        if setting is None:
            raise PlexError(f'{KEY} not found in prefs')
        return setting.get('value', '')

    def set_preroll(self, preroll: str) -> None:
        self._request('PUT', params={KEY: preroll})


# --- Choosing the preroll ---

def resolve(spec: str) -> str | None:
    """Turn a prerolls.json entry into a value for Plex.

    A directory becomes a ;-separated list of its .mp4 files, which Plex
    picks from at random. Anything else (a file, or a ;-separated list of
    files) is passed through as-is.
    """
    if os.path.isdir(spec):
        files = sorted(os.path.join(spec, f) for f in os.listdir(spec)
                       if f.lower().endswith('.mp4'))
        if not files:
            logger.warning(f'Directory {spec} contains no .mp4 files.')
            return None
        return ';'.join(files)
    missing = [p for p in spec.split(';') if p and not os.path.exists(p)]
    if missing:
        # Plex may see a different filesystem than this container, so
        # warn but still use it.
        logger.warning(f'Not found from this container: {", ".join(missing)}')
    return spec or None


def choose_preroll(prerolls: dict, now: datetime, use_months: bool) -> str | None:
    holidays = prerolls.get('HOLIDAYS') or {}
    months = prerolls.get('MONTHS') or {}
    today, month = now.strftime('%m%d'), now.strftime('%m')

    if today in holidays:
        logger.debug(f'Using HOLIDAYS entry {today}.')
        return resolve(holidays[today])
    if use_months and month in months:
        logger.debug(f'Using MONTHS entry {month}.')
        return resolve(months[month])

    daily = prerolls.get('DAILYPATH')
    if not daily:
        logger.warning('No holiday or month match and no DAILYPATH set.')
        return None
    day = now.strftime('%A').lower()
    single = os.path.join(daily, f'{day}.mp4')
    if os.path.exists(single):
        return single
    folder = os.path.join(daily, day)
    if os.path.isdir(folder):
        return resolve(folder)
    logger.warning(f'Neither {single} nor directory {folder} exists.')
    return None


# --- Health ---

def touch_heartbeat() -> None:
    try:
        with open(HEARTBEAT, 'w') as f:
            f.write(str(time.time()))
    except OSError:
        pass


def healthcheck() -> int:
    """Exit status for Docker's HEALTHCHECK: 0 if the main loop is alive."""
    try:
        interval = int(os.getenv('INTERVAL') or 3600)
        age = time.time() - os.path.getmtime(HEARTBEAT)
    except (OSError, ValueError):
        return 1
    return 0 if age < interval + 300 else 1


def seconds_until_next_check(interval: int) -> float:
    """The interval, cut short so a new day's preroll is set just after midnight."""
    now = datetime.now()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5,
                                                 microsecond=0)
    return max(1.0, min(interval, (midnight - now).total_seconds()))


# --- Main loop ---

def check_once(plex: Plex, settings: dict, prerolls: dict) -> None:
    current = plex.get_preroll()
    logger.info(f'Current preroll is: {current}.')
    new = choose_preroll(prerolls, datetime.now(), settings['use_months'])
    if new is None:
        logger.warning('No usable preroll for today; leaving Plex unchanged.')
    elif new != current:
        plex.set_preroll(new)
        logger.info(f'Changed {current} to {new}.')


def run(plex: Plex, settings: dict, prerolls: dict) -> None:
    path = settings['prerolls']
    while True:
        touch_heartbeat()
        # Re-read every pass so edits apply without a restart. A broken
        # edit keeps the last good config.
        try:
            prerolls = load_prerolls(path)
        except (OSError, ValueError) as e:
            logger.warning(f'Could not reload {path} ({e}); using last good copy.')

        try:
            check_once(plex, settings, prerolls)
        except requests.RequestException as e:
            logger.warning(f'Could not reach Plex: {e}')
        except PlexError as e:
            logger.warning(f'Plex error: {e}')
        except Exception:  # a bug; log it and keep running
            logger.exception('Unexpected error')

        time.sleep(seconds_until_next_check(settings['interval']))


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1] == '--healthcheck':
        return healthcheck()

    debug = os.getenv('DEBUG', '0') not in ('', '0')
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO,
                        format='[%(levelname)s] %(asctime)s %(message)s',
                        datefmt='[%d %b %Y %H:%M:%S %Z]')
    # urllib3 logs request URLs at DEBUG; keep it and charset_normalizer quiet.
    for name in ('urllib3', 'charset_normalizer'):
        logging.getLogger(name).setLevel(logging.WARNING)
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    # docker stop sends SIGTERM; exit right away instead of waiting to be killed.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))

    logger.info(f'Startup {USER_AGENT}.')
    try:
        settings = load_settings()
    except ValueError as e:
        logger.error(f'Configuration error: {e}. Exiting.')
        return 1
    try:
        prerolls = load_prerolls(settings['prerolls'])
    except (OSError, ValueError) as e:
        logger.error(f'Could not load {settings["prerolls"]}: {e}. Exiting.')
        return 1
    logger.info(f'Loaded prerolls data from {settings["prerolls"]}.')

    plex = Plex(settings['scheme'], settings['host'], settings['port'],
                settings['token'])
    try:
        run(plex, settings, prerolls)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
