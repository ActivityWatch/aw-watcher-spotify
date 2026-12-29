import importlib
import io
import logging
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from spotipy.exceptions import SpotifyException

watcher_main = importlib.import_module("aw_watcher_spotify.main")


class AuthTests(unittest.TestCase):
    @patch.object(watcher_main, "Spotify")
    @patch.object(watcher_main, "SpotifyOAuth")
    @patch.object(watcher_main, "TokenCache")
    @patch.object(watcher_main.dirs, "get_cache_dir")
    def test_auth_uses_activitywatch_cache_dir(
        self, get_cache_dir, cache_handler_cls, oauth_cls, spotify_cls
    ):
        get_cache_dir.return_value = "/tmp/activitywatch/aw-watcher-spotify"

        watcher_main.auth("alice", "client-id", "client-secret")

        cache_handler_cls.assert_called_once_with(
            cache_path=os.path.join(
                "/tmp/activitywatch/aw-watcher-spotify", "spotify-token-cache-alice"
            )
        )
        oauth_kwargs = oauth_cls.call_args.kwargs
        self.assertIs(oauth_kwargs["cache_handler"], cache_handler_cls.return_value)
        self.assertNotIn("cache_path", oauth_kwargs)
        self.assertEqual(
            set(oauth_kwargs["scope"].split()),
            {"user-read-currently-playing"},
        )
        spotify_cls.assert_called_once_with(auth_manager=oauth_cls.return_value)


class PollingTests(unittest.TestCase):
    def test_retry_delay_is_exponential_and_capped(self):
        self.assertEqual(watcher_main.retry_delay(1, 5.0), 5.0)
        self.assertEqual(watcher_main.retry_delay(3, 5.0), 20.0)
        self.assertEqual(watcher_main.retry_delay(20, 5.0), 300.0)

    def test_poll_refreshes_access_token_after_401(self):
        spotify = Mock()
        spotify.currently_playing.side_effect = [
            SpotifyException(401, -1, "expired token"),
            {"is_playing": True, "item": {}},
        ]
        spotify.auth_manager.get_cached_token.return_value = {
            "refresh_token": "refresh-me"
        }

        returned_spotify, track = watcher_main.poll_current_track(
            spotify, "alice", "client-id", "client-secret"
        )

        self.assertIs(returned_spotify, spotify)
        self.assertTrue(track["is_playing"])
        spotify.auth_manager.refresh_access_token.assert_called_once_with("refresh-me")
        self.assertEqual(spotify.currently_playing.call_count, 2)

    @patch.object(watcher_main, "clear_token_cache")
    @patch.object(watcher_main, "auth")
    def test_poll_reauthenticates_when_no_refresh_token_exists(self, auth, clear):
        expired_spotify = Mock()
        expired_spotify.currently_playing.side_effect = SpotifyException(
            401, -1, "expired token"
        )
        expired_spotify.auth_manager.get_cached_token.return_value = None
        replacement_spotify = Mock()
        replacement_spotify.currently_playing.return_value = {
            "is_playing": True,
            "item": {},
        }
        auth.return_value = replacement_spotify

        returned_spotify, track = watcher_main.poll_current_track(
            expired_spotify, "alice", "client-id", "client-secret"
        )

        self.assertIs(returned_spotify, replacement_spotify)
        self.assertTrue(track["is_playing"])
        auth.assert_called_once_with("alice", "client-id", "client-secret")
        clear.assert_called_once_with("alice")

    @patch.object(watcher_main, "auth")
    def test_failed_refresh_drops_rejected_cache_before_reauth(self, auth):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "spotify-token-cache")
            with open(cache, "w") as f:
                f.write('{"access_token": "rejected", "refresh_token": "revoked"}')
            expired_spotify = Mock()
            expired_spotify.currently_playing.side_effect = SpotifyException(
                401, -1, "revoked"
            )
            expired_spotify.auth_manager.get_cached_token.return_value = {
                "refresh_token": "revoked"
            }
            expired_spotify.auth_manager.refresh_access_token.side_effect = (
                watcher_main.SpotifyOauthError("revoked", error="invalid_grant")
            )
            cache_seen_by_auth = []

            def fake_auth(*args):
                cache_seen_by_auth.append(os.path.exists(cache))
                replacement = Mock()
                replacement.currently_playing.return_value = None
                return replacement

            auth.side_effect = fake_auth
            with patch.object(watcher_main, "token_cache_path", return_value=cache):
                watcher_main.poll_current_track(
                    expired_spotify, "alice", "client-id", "client-secret"
                )
            self.assertEqual(cache_seen_by_auth, [False])
            # Idempotent when the cache is already gone.
            with patch.object(watcher_main, "token_cache_path", return_value=cache):
                watcher_main.clear_token_cache("alice")


class DirectOauthErrorTests(unittest.TestCase):
    """spotipy refreshes an expired token before the request, so a revoked
    refresh token arrives as SpotifyOauthError, never as a 401."""

    @patch.object(watcher_main, "clear_token_cache")
    @patch.object(watcher_main, "auth")
    def test_invalid_grant_from_the_poll_reauthenticates(self, auth, clear):
        revoked = Mock()
        revoked.currently_playing.side_effect = watcher_main.SpotifyOauthError(
            "revoked", error="invalid_grant"
        )
        replacement = Mock()
        replacement.currently_playing.return_value = {"is_playing": True, "item": {}}
        auth.return_value = replacement

        returned, track = watcher_main.poll_current_track(
            revoked, "alice", "client-id", "client-secret"
        )

        self.assertIs(returned, replacement)
        self.assertTrue(track["is_playing"])
        clear.assert_called_once_with("alice")
        auth.assert_called_once_with("alice", "client-id", "client-secret")

    @patch.object(watcher_main, "clear_token_cache")
    @patch.object(watcher_main, "auth")
    def test_transient_oauth_errors_from_the_poll_propagate(self, auth, clear):
        for code in ("server_error", "invalid_client"):
            with self.subTest(code=code):
                spotify = Mock()
                error = watcher_main.SpotifyOauthError("down", error=code)
                spotify.currently_playing.side_effect = error
                with self.assertRaises(watcher_main.SpotifyOauthError) as raised:
                    watcher_main.poll_current_track(
                        spotify, "alice", "client-id", "client-secret"
                    )
                self.assertIs(raised.exception, error)
        auth.assert_not_called()
        clear.assert_not_called()

    @patch.object(watcher_main, "clear_token_cache")
    @patch.object(watcher_main, "auth")
    def test_invalid_grant_after_refresh_reauthenticates(self, auth, clear):
        spotify = Mock()
        spotify.currently_playing.side_effect = [
            SpotifyException(401, -1, "expired"),
            watcher_main.SpotifyOauthError("revoked", error="invalid_grant"),
        ]
        spotify.auth_manager.get_cached_token.return_value = {"refresh_token": "r"}
        replacement = Mock()
        replacement.currently_playing.return_value = None
        auth.return_value = replacement

        returned, track = watcher_main.poll_current_track(
            spotify, "alice", "client-id", "client-secret"
        )

        self.assertIs(returned, replacement)
        self.assertIsNone(track)
        clear.assert_called_once_with("alice")


class RefreshFailureTests(unittest.TestCase):
    @patch.object(watcher_main, "auth")
    def test_transient_refresh_errors_preserve_cache_and_propagate(self, auth):
        import tempfile

        errors = [
            watcher_main.RequestException("connection timed out"),
            watcher_main.SpotifyOauthError("server down", error="server_error"),
            watcher_main.SpotifyOauthError("bad client", error="invalid_client"),
        ]
        for error in errors:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as tmp:
                cache = os.path.join(tmp, "spotify-token-cache")
                token = '{"access_token": "expired", "refresh_token": "valid"}'
                with open(cache, "w") as f:
                    f.write(token)
                spotify = Mock()
                spotify.currently_playing.side_effect = SpotifyException(
                    401, -1, "expired token"
                )
                spotify.auth_manager.get_cached_token.return_value = {
                    "refresh_token": "valid"
                }
                spotify.auth_manager.refresh_access_token.side_effect = error
                with patch.object(watcher_main, "token_cache_path", return_value=cache):
                    with self.assertRaises(type(error)) as raised:
                        watcher_main.poll_current_track(
                            spotify, "alice", "client-id", "client-secret"
                        )
                self.assertIs(raised.exception, error)
                with open(cache) as f:
                    self.assertEqual(f.read(), token)
                auth.assert_not_called()


class MainLoopTests(unittest.TestCase):
    def test_stale_warning_covers_all_poll_failures_and_resets_after_success(self):
        config = {
            "aw-watcher-spotify": {
                "username": "alice",
                "client_id": "client-id",
                "client_secret": "client-secret",
                "poll_time": 5.0,
            }
        }
        for error in [watcher_main.RequestException("offline"), KeyError("is_playing")]:
            with self.subTest(error=error), patch.multiple(
                watcher_main,
                setup_logging=Mock(),
                load_config=Mock(return_value=config),
                ActivityWatchClient=Mock(),
                auth=Mock(),
                print_statusline=Mock(),
                monotonic=Mock(side_effect=[0, 901, 902, 903, 1804, 1805]),
                poll_current_track=Mock(
                    side_effect=[error, error, (Mock(), None), error, error]
                ),
            ), patch.object(
                watcher_main.sys, "argv", ["aw-watcher-spotify"]
            ), patch.object(
                watcher_main, "sleep", side_effect=[None] * 4 + [KeyboardInterrupt]
            ) as sleep, self.assertLogs(
                level="WARNING"
            ) as logs:
                with self.assertRaises(KeyboardInterrupt):
                    watcher_main.main()
                stale_warnings = [
                    line
                    for line in logs.output
                    if "No successful Spotify response" in line
                ]
                self.assertEqual(len(stale_warnings), 2)
                self.assertEqual(
                    [call.args[0] for call in sleep.call_args_list], [5, 10, 5, 5, 10]
                )


class StartedByActivityWatchTests(unittest.TestCase):
    TITLE = "\u591c\u306b\u99c6\u3051\u308b"

    def recorded_titles(self, **replaced):
        """The titles that reach the server in two polls while TITLE is playing."""
        track = {
            "is_playing": True,
            "progress_ms": 61000,
            "item": {
                "type": "track",
                "name": self.TITLE,
                "uri": "spotify:track:1",
                "artists": [{"name": "YOASOBI"}],
                "album": {"name": "THE BOOK"},
            },
        }
        config = dict(username="alice", client_id="i", client_secret="s", poll_time=5.0)
        client = Mock(client_name="aw-watcher-spotify", client_hostname="host")
        with patch.multiple(
            watcher_main,
            setup_logging=Mock(),
            load_config=Mock(return_value={"aw-watcher-spotify": config}),
            ActivityWatchClient=Mock(return_value=client),
            auth=Mock(),
            migrate_legacy_token_cache=Mock(),
            poll_current_track=Mock(return_value=(Mock(), track)),
            sleep=Mock(side_effect=[None, KeyboardInterrupt]),
            **replaced,
        ), patch.object(watcher_main.sys, "argv", ["aw-watcher-spotify"]):
            with self.assertRaises(KeyboardInterrupt):
                watcher_main.main()
        return [call.args[1].data["title"] for call in client.heartbeat.call_args_list]

    def test_a_title_that_stdout_cannot_encode_is_recorded_and_printed(self):
        # What stdout is on Windows when ActivityWatch starts the watcher
        # (Python before 3.15): a pipe in the system's code page.
        stdout = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
        with patch.object(watcher_main.sys, "stdout", stdout):
            self.assertEqual(self.recorded_titles(), [self.TITLE] * 2)
        stdout.flush()
        self.assertIn(b"????? - YOASOBI", stdout.buffer.getvalue())

    def test_a_song_is_recorded_when_nothing_can_be_printed(self):
        broken = Mock(side_effect=OSError("broken pipe"))
        with patch.object(watcher_main.traceback, "print_exc"):
            titles = self.recorded_titles(print_statusline=broken)
        self.assertEqual(titles, [self.TITLE] * 2)


class RefusedLoginTests(unittest.TestCase):
    """Every retry of a refused login would open another browser tab."""

    def run_main(self, error, saved_login=False):
        config = {
            "aw-watcher-spotify": {
                "username": "alice",
                "client_id": "client-id",
                "client_secret": "client-secret",
                "poll_time": 5.0,
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            cache = os.path.join(tmp, "token")
            if saved_login:
                open(cache, "w").close()
            with patch.object(watcher_main, "setup_logging"), patch.object(
                watcher_main, "load_config", return_value=config
            ), patch.object(watcher_main, "ActivityWatchClient"), patch.object(
                watcher_main, "migrate_legacy_token_cache"
            ), patch.object(
                watcher_main, "token_cache_path", return_value=cache
            ), patch.object(
                watcher_main, "auth"
            ), patch.object(
                watcher_main, "poll_current_track", side_effect=error
            ) as poll, patch.object(
                watcher_main, "sleep", side_effect=[None, KeyboardInterrupt]
            ), patch(
                "sys.argv", ["aw-watcher-spotify"]
            ), self.assertLogs(
                level=logging.WARNING
            ) as logs:
                try:
                    watcher_main.main()
                except (SystemExit, KeyboardInterrupt) as stop:
                    return type(stop), poll.call_count, "\n".join(logs.output)

    def test_cancelled_login_stops_and_says_so(self):
        error = watcher_main.SpotifyOauthError("denied", error="access_denied")
        stop, polls, logs = self.run_main(error)
        self.assertEqual((stop, polls), (SystemExit, 1))
        self.assertIn("login was cancelled", logs)

    def test_wrong_client_secret_stops_and_names_the_setting(self):
        error = watcher_main.SpotifyOauthError("wrong", error="invalid_client")
        stop, polls, logs = self.run_main(error)
        self.assertEqual((stop, polls), (SystemExit, 1))
        self.assertIn("client_secret", logs)

    def test_refused_client_with_a_saved_login_is_retried(self):
        error = watcher_main.SpotifyOauthError("wrong", error="invalid_client")
        stop, polls, _ = self.run_main(error, saved_login=True)
        self.assertEqual((stop, polls), (KeyboardInterrupt, 2))


class TrackParsingTests(unittest.TestCase):
    def test_ad_without_item_is_not_a_track(self):
        # During ads Spotify reports is_playing with item: null.
        spotify = Mock()
        spotify.currently_playing.return_value = {
            "is_playing": True,
            "item": None,
            "currently_playing_type": "ad",
        }
        self.assertIsNone(watcher_main.get_current_track(spotify))

    def test_song_time_tolerates_null_progress(self):
        # progress_ms "can be null" per the Web API docs; it must not abort the heartbeat.
        self.assertEqual(watcher_main.song_time({"progress_ms": None}), (0, 0))
        self.assertEqual(watcher_main.song_time({"progress_ms": 125_000}), (2, 5))


class LegacyTokenCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self.addCleanup(os.chdir, self.cwd)
        self.new_path = os.path.join(self.tmp.name, "cache", "spotify-token-cache")
        patcher = patch.object(
            watcher_main, "token_cache_path", return_value=self.new_path
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_copies_token_saved_in_working_directory(self):
        with open(".cache-alice", "w") as f:
            f.write('{"refresh_token": "old"}')

        watcher_main.migrate_legacy_token_cache("alice")

        with open(self.new_path) as f:
            self.assertEqual(f.read(), '{"refresh_token": "old"}')
        self.assertTrue(os.path.exists(".cache-alice"))

    def test_keeps_existing_new_token(self):
        os.makedirs(os.path.dirname(self.new_path))
        with open(self.new_path, "w") as f:
            f.write("new")
        with open(".cache-alice", "w") as f:
            f.write("old")

        watcher_main.migrate_legacy_token_cache("alice")

        with open(self.new_path) as f:
            self.assertEqual(f.read(), "new")

    def test_no_legacy_token_writes_nothing(self):
        watcher_main.migrate_legacy_token_cache("alice")

        self.assertFalse(os.path.exists(self.new_path))

    @patch.object(watcher_main, "Spotify")
    @patch.object(watcher_main, "SpotifyOAuth")
    def test_auth_logs_before_a_browser_login(self, oauth_cls, spotify_cls):
        with self.assertLogs(level="INFO") as logs:
            watcher_main.auth("alice", "id", "secret")

        self.assertTrue(any("browser" in line for line in logs.output))

    @patch.object(watcher_main, "Spotify")
    @patch.object(watcher_main, "SpotifyOAuth")
    def test_auth_uses_migrated_token_without_login_message(
        self, oauth_cls, spotify_cls
    ):
        with open(".cache-alice", "w") as f:
            f.write('{"access_token": "a", "refresh_token": "r", "expires_at": 1}')
        watcher_main.migrate_legacy_token_cache("alice")

        with self.assertLogs(level="INFO") as logs:
            logging.info("assertLogs needs at least one line")
            watcher_main.auth("alice", "id", "secret")

        self.assertFalse(any("browser" in line for line in logs.output))

    @patch.object(watcher_main, "Spotify")
    @patch.object(watcher_main, "SpotifyOAuth")
    def test_reauth_does_not_bring_back_a_rejected_legacy_token(
        self, oauth_cls, spotify_cls
    ):
        with open(".cache-alice", "w") as f:
            f.write('{"access_token": "a", "refresh_token": "revoked"}')
        watcher_main.migrate_legacy_token_cache("alice")
        spotify_cls.return_value.currently_playing.return_value = None
        rejected = Mock()
        rejected.currently_playing.side_effect = watcher_main.SpotifyOauthError(
            "revoked", error="invalid_grant"
        )

        watcher_main.poll_current_track(rejected, "alice", "id", "secret")

        # No saved token left, so spotipy opens the login page.
        self.assertFalse(os.path.exists(self.new_path))


class TokenPerUsernameTest(unittest.TestCase):
    def test_another_username_does_not_reuse_the_saved_login(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            watcher_main.dirs, "get_cache_dir", return_value=tmp
        ):
            alice = watcher_main.auth("alice", "id", "secret").auth_manager
            alice.cache_handler.save_token_to_cache({"access_token": "a"})

            again = watcher_main.auth("alice", "id", "secret").auth_manager
            bob = watcher_main.auth("bob", "id", "secret").auth_manager

            self.assertEqual(
                again.cache_handler.get_cached_token(), {"access_token": "a"}
            )
            self.assertIsNone(bob.cache_handler.get_cached_token())


class UnwritableTokenCacheTest(unittest.TestCase):
    def test_token_stays_in_memory_when_the_file_cannot_be_written(self):
        with tempfile.TemporaryDirectory() as tmp:
            # a directory in place of the file: every write and read fails
            cache = watcher_main.TokenCache(cache_path=tmp)
            cache.save_token_to_cache({"access_token": "a"})
            self.assertEqual(cache.get_cached_token(), {"access_token": "a"})


if __name__ == "__main__":
    unittest.main()
