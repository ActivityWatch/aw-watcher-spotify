#!/usr/bin/env python3

import argparse
import io
import json
import logging
import os
import shutil
import sys
import traceback
from datetime import datetime, timezone
from time import monotonic, sleep
from typing import Optional, Tuple

from requests import RequestException
from spotipy.exceptions import SpotifyException
from spotipy import Spotify
from spotipy.oauth2 import CacheFileHandler, SpotifyOAuth, SpotifyOauthError

from aw_core import dirs
from aw_core.models import Event
from aw_client.client import ActivityWatchClient
from aw_core.log import setup_logging

DEFAULT_CONFIG = """
[aw-watcher-spotify]
username = ""
client_id = ""
client_secret = ""
poll_time = 5.0"""

# currently_playing() needs only this scope. A wider one would make spotipy
# discard every token saved by earlier versions and ask for a new login.
SPOTIFY_SCOPE = "user-read-currently-playing"
MAX_RETRY_SECONDS = 300.0
STALE_WARNING_SECONDS = 15 * 60


def get_current_track(sp) -> Optional[dict]:
    current_track = sp.currently_playing(additional_types=["episode"])
    # Ads and other undescribed content report is_playing with item: null.
    if (
        current_track
        and current_track["is_playing"]
        and current_track.get("item") is not None
    ):
        return current_track
    return None


def song_time(track: dict) -> Tuple[int, int]:
    """(minutes, seconds) of playback progress; progress_ms can be null."""
    seconds = int((track.get("progress_ms") or 0) / 1000)
    return seconds // 60, seconds % 60


def data_from_track(track: dict, sp) -> dict:
    song_name = track["item"]["name"]
    data = {}
    data["title"] = song_name
    data["uri"] = track["item"]["uri"]

    if track["item"]["type"] == "track":
        artist_name = track["item"]["artists"][0]["name"]
        album_name = track["item"]["album"]["name"]
        data["popularity"] = track["item"].get("popularity", -1) or -1
        data["album"] = album_name
        data["artist"] = artist_name
        logging.debug("TRACK: {} - {} ({})".format(song_name, artist_name, album_name))
    elif track["item"]["type"] == "episode":
        publisher = track["item"]["show"]["publisher"]
        data["artist"] = publisher
        data["album"] = track["item"]["show"]["name"]
        logging.debug("EPISODE: {} - {}".format(song_name, publisher))

    return data


def token_cache_path(username: str) -> str:
    # One file per username, so changing it in the config asks for a new login.
    return os.path.join(
        dirs.get_cache_dir("aw-watcher-spotify"), f"spotify-token-cache-{username}"
    )


def clear_token_cache(username: str) -> None:
    """Drop a rejected token so the next auth() reaches the login flow."""
    try:
        os.remove(token_cache_path(username))
    except FileNotFoundError:
        pass


def migrate_legacy_token_cache(username: str) -> None:
    """Copy the token that versions before this one saved in the working directory.

    The old file is left in place: the folder may not be writable.
    """
    new_path = token_cache_path(username)
    legacy_path = f".cache-{username}"
    if os.path.exists(new_path) or not os.path.isfile(legacy_path):
        return
    try:
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        shutil.copyfile(legacy_path, new_path)
        logging.info(
            "Copied the saved Spotify login from %s to %s", legacy_path, new_path
        )
    except OSError:
        logging.warning(
            "Could not copy the saved Spotify login from %s", legacy_path, exc_info=True
        )


class TokenCache(CacheFileHandler):
    """The token file, plus a copy in memory.

    spotipy asks the cache before every request. If the file cannot be written,
    that would mean a new login page on every poll.
    """

    token = None

    def get_cached_token(self):
        return self.token or super().get_cached_token()

    def save_token_to_cache(self, token_info):
        self.token = token_info
        super().save_token_to_cache(token_info)


def auth(username: str, client_id: str, client_secret: str) -> Spotify:
    cache_handler = TokenCache(cache_path=token_cache_path(username))
    if cache_handler.get_cached_token() is None:
        logging.info("No saved Spotify login; a browser window will open to log in")
    auth_manager = SpotifyOAuth(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri="http://127.0.0.1:8088",
        scope=SPOTIFY_SCOPE,
        cache_handler=cache_handler,
    )
    return Spotify(auth_manager=auth_manager)


def retry_delay(failure_count: int, poll_time: float) -> float:
    base_delay = max(poll_time, 1.0)
    exponent = min(max(failure_count - 1, 0), 10)
    return min(base_delay * 2**exponent, MAX_RETRY_SECONDS)


def refresh_access_token(sp: Spotify) -> bool:
    token_info = sp.auth_manager.get_cached_token()
    refresh_token = token_info.get("refresh_token") if token_info else None
    if not refresh_token:
        return False
    sp.auth_manager.refresh_access_token(refresh_token)
    return True


def poll_current_track(
    sp: Spotify, username: str, client_id: str, client_secret: str
) -> Tuple[Spotify, Optional[dict]]:
    try:
        return sp, get_current_track(sp)
    except SpotifyOauthError as error:
        # spotipy refreshes an expired access token itself before the request,
        # so a revoked refresh token surfaces here, not as an HTTP 401.
        # Transport/server failures keep the cached token: back off instead.
        if error.error != "invalid_grant":
            raise
        logging.warning(
            "Spotify refresh token was rejected; reauthenticating", exc_info=True
        )
    except SpotifyException as error:
        if error.http_status != 401:
            raise

        logging.warning("Spotify access token was rejected; refreshing it")
        try:
            if refresh_access_token(sp):
                return sp, get_current_track(sp)
        except SpotifyOauthError as refresh_error:
            if refresh_error.error != "invalid_grant":
                raise
            logging.warning(
                "Spotify refresh token was rejected; reauthenticating", exc_info=True
            )

    # The cache still holds the rejected token; a new SpotifyOAuth on the same
    # file would reuse it and never reach the login flow.
    clear_token_cache(username)
    sp = auth(username, client_id, client_secret)
    return sp, get_current_track(sp)


def refused_login_message(error: Exception, username: str) -> Optional[str]:
    """What to tell the user when Spotify refused the login itself, else None.

    Trying again would only open the login page again and again.
    """
    if not isinstance(error, SpotifyOauthError):
        return None
    if error.error == "access_denied":
        return (
            "The Spotify login was cancelled. Start aw-watcher-spotify again to log in."
        )
    # With a saved login no page opens, so the normal retry is harmless.
    if error.error == "invalid_client" and not os.path.exists(
        token_cache_path(username)
    ):
        return (
            "Spotify does not accept the client_id or client_secret. Correct them in "
            f"{dirs.get_config_dir('aw-watcher-spotify')}, then start aw-watcher-spotify again."
        )
    return None


def load_config():
    from aw_core.config import load_config_toml as _load_config

    return _load_config("aw-watcher-spotify", DEFAULT_CONFIG)


def allow_any_title_on_stdout() -> None:
    """Print "?" for characters that stdout cannot encode, instead of raising.

    Started by ActivityWatch on Windows, stdout is a pipe in the system's code page.
    A song title in another script raised there before the song was recorded.
    """
    # Without a console (pythonw) there is no stdout at all.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(errors="replace")


def print_statusline(msg):
    last_msg_length = (
        len(print_statusline.last_msg) if hasattr(print_statusline, "last_msg") else 0
    )
    print(" " * last_msg_length, end="\r")
    print(msg, end="\r")
    print_statusline.last_msg = msg


def main():
    argparser = argparse.ArgumentParser()
    argparser.add_argument("--testing", action="store_true")
    argparser.add_argument("--verbose", action="store_true")
    args = argparser.parse_args()
    allow_any_title_on_stdout()
    setup_logging(
        name="aw-watcher-spotify",
        testing=args.testing,
        verbose=args.verbose,
        log_stderr=True,
        log_file=True,
    )
    config_dir = dirs.get_config_dir("aw-watcher-spotify")

    config = load_config()
    poll_time = float(config["aw-watcher-spotify"].get("poll_time"))
    username = config["aw-watcher-spotify"].get("username", None)
    client_id = config["aw-watcher-spotify"].get("client_id", None)
    client_secret = config["aw-watcher-spotify"].get("client_secret", None)
    if not username or not client_id or not client_secret:
        logging.warning(
            "username, client_id or client_secret is missing. Fill them in in %s and remove "
            'the "#" in front of each. '
            "Get your client_id and client_secret here: https://developer.spotify.com/dashboard",
            os.path.join(config_dir, "aw-watcher-spotify.toml"),
        )
        sys.exit(1)

    aw = ActivityWatchClient("aw-watcher-spotify", testing=args.testing)
    bucketname = "{}_{}".format(aw.client_name, aw.client_hostname)
    aw.create_bucket(bucketname, "currently-playing", queued=True)
    aw.connect()

    # Only at startup: copying again before a new login would bring back the
    # token that Spotify just rejected.
    migrate_legacy_token_cache(username)
    try:
        sp = auth(username, client_id=client_id, client_secret=client_secret)
    except SpotifyOauthError:
        logging.exception("Spotify authentication failed")
        sys.exit(1)

    last_track = None
    track = None
    failure_count = 0
    last_successful_poll = monotonic()
    stale_warning_logged = False
    while True:
        try:
            sp, track = poll_current_track(sp, username, client_id, client_secret)
            # from pprint import pprint
            # pprint(track)
        except Exception as error:
            message = refused_login_message(error, username)
            if message:
                logging.error(message)
                sys.exit(1)

            failure_count += 1
            delay = retry_delay(failure_count, poll_time)
            if isinstance(
                error,
                (
                    json.JSONDecodeError,
                    RequestException,
                    SpotifyException,
                    SpotifyOauthError,
                ),
            ):
                logging.warning(
                    "Spotify poll failed (%s): %s; retrying in %.1fs",
                    type(error).__name__,
                    error,
                    delay,
                )
            else:
                logging.exception(
                    "Unexpected Spotify poll failure; retrying in %.1fs", delay
                )
            if (
                not stale_warning_logged
                and monotonic() - last_successful_poll >= STALE_WARNING_SECONDS
            ):
                logging.warning(
                    "No successful Spotify response for at least %d minutes",
                    STALE_WARNING_SECONDS // 60,
                )
                stale_warning_logged = True
            sleep(delay)
            continue

        failure_count = 0
        last_successful_poll = monotonic()
        stale_warning_logged = False

        try:
            # Record first: a problem with the output must not cost the song
            track_data = data_from_track(track, sp) if track else None
            if track_data:
                event = Event(timestamp=datetime.now(timezone.utc), data=track_data)
                aw.heartbeat(bucketname, event, pulsetime=poll_time + 1, queued=True)

            # Outputs a new line when a song ends, giving a short history directly in the log
            if last_track:
                last_track_data = data_from_track(last_track, sp)
                if not track_data or last_track_data["uri"] != track_data["uri"]:
                    print_statusline(
                        "Track ended ({}:{:02d}): {title} - {artist} ({album})\n".format(
                            *song_time(last_track), **last_track_data
                        )
                    )

            if track_data:
                print_statusline(
                    "Current track ({}:{:02d}): {title} - {artist} ({album})".format(
                        *song_time(track), **track_data
                    )
                )
            else:
                print_statusline("Waiting for track to start playing...")

            last_track = track
        except Exception as e:
            print("An exception occurred: {}".format(e))
            traceback.print_exc()
        sleep(poll_time)


if __name__ == "__main__":
    main()
