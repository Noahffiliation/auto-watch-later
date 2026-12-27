import datetime
import os
import sys
from email.message import Message
from unittest.mock import MagicMock, mock_open

import pytest

# Add the parent directory to sys.path so we can import the module
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import auto_watch_later


@pytest.fixture
def mock_youtube_client():
    return MagicMock()


def test_setup_logging(mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "log_file", None)
    mock_makedirs = mocker.patch("os.makedirs")
    mocker.patch("os.path.exists", return_value=False)  # Ensure makedirs is called
    mock_open_func = mocker.mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("datetime.datetime")

    auto_watch_later.setup_logging()

    mock_makedirs.assert_called_with("logs")
    assert auto_watch_later.log_file is not None


def test_cleanup_logging(monkeypatch):
    # Setup mock log file
    mock_file = MagicMock()
    monkeypatch.setattr(auto_watch_later, "log_file", mock_file)

    auto_watch_later.cleanup_logging()

    mock_file.close.assert_called_once()


def test_log_print(capsys, monkeypatch):
    # Mock log_file
    mock_file = MagicMock()
    monkeypatch.setattr(auto_watch_later, "log_file", mock_file)

    message = "Test message"
    auto_watch_later.log_print(message)

    # Check stdout
    captured = capsys.readouterr()
    assert message in captured.out

    # Check file write
    mock_file.write.assert_called()


def test_get_channel_shorts_playlist_id():
    # Valid channel ID
    assert auto_watch_later.get_channel_shorts_playlist_id("UC12345") == "UUSH12345"
    # Invalid channel ID
    assert auto_watch_later.get_channel_shorts_playlist_id("XY12345") is None


def test_is_teaser_or_trailer():
    assert auto_watch_later.is_teaser_or_trailer("Official Trailer") is True
    assert auto_watch_later.is_teaser_or_trailer("Movie Teaser") is True
    assert auto_watch_later.is_teaser_or_trailer("Regular Video") is False
    assert auto_watch_later.is_teaser_or_trailer("TRAILER compilation") is True


def test_extract_last_check_time():
    # Valid UTC Z timestamp
    desc = (
        "Automatically updated playlist with new videos from subscriptions.\n"
        "Last checked: 2026-12-25T17:31:02Z"
    )
    assert auto_watch_later.extract_last_check_time(desc) == "2026-12-25T17:31:02Z"

    # Valid offset timestamp
    assert (
        auto_watch_later.extract_last_check_time(
            "Custom\nLast checked:   2026-12-25T17:31:02+00:00"
        )
        == "2026-12-25T17:31:02+00:00"
    )

    # Missing or empty description
    assert auto_watch_later.extract_last_check_time("") is None
    assert auto_watch_later.extract_last_check_time(None) is None
    assert auto_watch_later.extract_last_check_time("No marker here") is None

    # Invalid calendar date rejected cleanly
    assert auto_watch_later.extract_last_check_time("Last checked: 2026-99-99T00:00:00Z") is None


def test_build_playlist_description():
    # Empty description uses default prefix
    res_empty = auto_watch_later.build_playlist_description("", "2026-12-25T17:31:02Z")
    assert res_empty == (
        f"{auto_watch_later.DEFAULT_PLAYLIST_DESCRIPTION}\nLast checked: 2026-12-25T17:31:02Z"
    )

    # Existing description without marker appends marker
    res_append = auto_watch_later.build_playlist_description(
        "My custom note\n", "2026-12-25T17:31:02Z"
    )
    assert res_append == "My custom note\nLast checked: 2026-12-25T17:31:02Z"

    # Existing description with marker replaces it in place
    res_replace = auto_watch_later.build_playlist_description(
        "My custom note\nLast checked: 2026-12-24T10:00:00Z\nFooter",
        "2026-12-25T17:31:02Z",
    )
    assert res_replace == "My custom note\nLast checked: 2026-12-25T17:31:02Z\nFooter"


def test_get_last_check_time(mocker):
    # Case 1: Environment variable override takes priority
    mocker.patch.dict("os.environ", {"LAST_CHECK_TIME": "2023-01-01T12:00:00Z"}, clear=True)
    dt = auto_watch_later.get_last_check_time("Last checked: 2026-12-25T17:31:02Z")
    assert dt == "2023-01-01T12:00:00Z"

    # Case 2: Read from playlist description when env var not set
    mocker.patch.dict("os.environ", {}, clear=True)
    dt_desc = auto_watch_later.get_last_check_time(
        "Automatically updated playlist.\nLast checked: 2026-12-25T17:31:02Z"
    )
    assert dt_desc == "2026-12-25T17:31:02Z"

    # Case 3: Missing marker defaults to ~1 day ago
    dt_default = auto_watch_later.get_last_check_time("")
    assert isinstance(dt_default, str)
    assert dt_default.endswith("Z")

    # Case 4: None description defaults to ~1 day ago
    dt_none = auto_watch_later.get_last_check_time(None)
    assert isinstance(dt_none, str)
    assert dt_none.endswith("Z")


def test_save_check_time(mock_youtube_client, mocker):
    tracker = auto_watch_later.QuotaTracker()
    mocker.patch.object(auto_watch_later, "quota", tracker)

    saved = auto_watch_later.save_check_time(
        mock_youtube_client,
        "PL123",
        "Automated Watch Later",
        "Existing note",
    )

    assert isinstance(saved, str)
    assert saved.endswith("Z")
    assert tracker.total == 50
    mock_youtube_client.playlists().update.assert_called_once_with(
        part="snippet",
        body={
            "id": "PL123",
            "snippet": {
                "title": "Automated Watch Later",
                "description": f"Existing note\nLast checked: {saved}",
            },
        },
    )


def test_save_check_time_errors(mock_youtube_client):
    mock_youtube_client.playlists().update().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.save_check_time(
            mock_youtube_client, "PL123", "Automated Watch Later", "", "2026-12-25T17:31:02Z"
        )

    mock_youtube_client.playlists().update().execute.side_effect = Exception("network error")
    with pytest.raises(Exception, match="network error"):
        auto_watch_later.save_check_time(
            mock_youtube_client, "PL123", "Automated Watch Later", "", "2026-12-25T17:31:02Z"
        )


def test_is_youtube_short_efficient():
    shorts_cache = {"vid1", "vid2"}
    assert auto_watch_later.is_youtube_short_efficient("vid1", shorts_cache) is True
    assert auto_watch_later.is_youtube_short_efficient("vid3", shorts_cache) is False


def test_filter_videos():
    video_list = [
        {"id": "v1", "title": "Short Video", "channel": "c1"},
        {"id": "v2", "title": "Long Video", "channel": "c1"},
        {"id": "v3", "title": "Movie Trailer", "channel": "c1"},
    ]
    shorts_cache = {"v1"}

    filtered = auto_watch_later.filter_videos(video_list, shorts_cache)

    assert len(filtered) == 1
    assert filtered[0]["id"] == "v2"


def test_get_subscriptions(mock_youtube_client):
    # Mock list() to return a request object
    mock_list_request = MagicMock()
    mock_youtube_client.subscriptions().list.return_value = mock_list_request

    # Mock responses
    response1 = {
        "items": [{"snippet": {"resourceId": {"channelId": "c1"}}}],
        "nextPageToken": "token",
    }
    response2 = {"items": [{"snippet": {"resourceId": {"channelId": "c2"}}}]}

    mock_list_request.execute.side_effect = [response1, response2]

    # Mock list_next to return the request object ONCE, then None to stop loop
    mock_youtube_client.subscriptions().list_next.side_effect = [
        mock_list_request,
        None,
    ]

    subs = auto_watch_later.get_subscriptions(mock_youtube_client)

    assert len(subs) == 2
    assert "c1" in subs
    assert "c2" in subs


def test_get_channel_shorts_video_ids(mock_youtube_client):
    # Mock list() return value
    mock_list_request = MagicMock()
    mock_youtube_client.playlistItems().list.return_value = mock_list_request

    # Mock response
    response = {
        "items": [
            {
                "snippet": {
                    "resourceId": {"videoId": "v1"},
                    "publishedAt": "2025-01-01T12:00:00Z",
                },
                "contentDetails": {"videoId": "v1"},
            },
            {
                "snippet": {
                    "resourceId": {"videoId": "v2"},
                    "publishedAt": "2025-01-01T12:00:00Z",
                },
                "contentDetails": {"videoId": "v2"},
            },
        ]
    }
    mock_list_request.execute.return_value = response

    # IMPORTANT: mock list_next to return None to prevent infinite loop
    mock_youtube_client.playlistItems().list_next.return_value = None

    shorts = auto_watch_later.get_channel_shorts_video_ids(
        mock_youtube_client, "UC123", "2024-01-01T00:00:00Z"
    )

    assert "v1" in shorts
    assert "v2" in shorts


def test_get_videos_from_activities(mock_youtube_client):
    # Mock list() return value
    mock_list_request = MagicMock()
    mock_youtube_client.activities().list.return_value = mock_list_request

    # Mock response
    response = {
        "items": [
            {
                "snippet": {
                    "type": "upload",
                    "title": "Video 1",
                    "channelTitle": "Channel 1",
                },
                "contentDetails": {"upload": {"videoId": "v1"}},
            },
            {"snippet": {"type": "like"}, "contentDetails": {}},  # Should be ignored
        ]
    }
    mock_list_request.execute.return_value = response

    videos = auto_watch_later.get_videos_from_activities(
        mock_youtube_client, "UC123", "2024-01-01Z", set()
    )

    assert videos is not None
    assert len(videos) == 1
    assert videos[0]["id"] == "v1"
    assert videos[0]["title"] == "Video 1"


def test_get_videos_from_search(mock_youtube_client):
    # Mock list()
    mock_list_request = MagicMock()
    mock_youtube_client.search().list.return_value = mock_list_request

    # Mock response
    response = {
        "items": [
            {
                "id": {"videoId": "v1"},
                "snippet": {"title": "Video 1", "channelTitle": "Channel 1"},
            }
        ]
    }
    mock_list_request.execute.return_value = response

    videos = auto_watch_later.get_videos_from_search(
        mock_youtube_client, "UC123", "2024-01-01Z", set()
    )

    assert len(videos) == 1
    assert videos[0]["id"] == "v1"
    assert videos[0]["title"] == "Video 1"


def test_fetch_or_create_playlist_existing(mock_youtube_client):
    # Mock list()
    mock_list_request = MagicMock()
    mock_youtube_client.playlists().list.return_value = mock_list_request

    # Mock response: playlist exists
    mock_list_request.execute.return_value = {
        "items": [
            {
                "snippet": {
                    "title": "Automated Watch Later",
                    "description": "Last checked: 2026-12-25T17:31:02Z",
                },
                "id": "PL123",
            }
        ]
    }
    mock_youtube_client.playlists().list_next.return_value = None

    info = auto_watch_later._fetch_or_create_playlist(mock_youtube_client)
    assert info == {
        "id": "PL123",
        "title": "Automated Watch Later",
        "description": "Last checked: 2026-12-25T17:31:02Z",
    }


def test_fetch_or_create_playlist_new(mock_youtube_client):
    # Mock list()
    mock_list_request = MagicMock()
    mock_youtube_client.playlists().list.return_value = mock_list_request

    # Mock response: playlist does not exist
    mock_list_request.execute.return_value = {"items": []}
    mock_youtube_client.playlists().list_next.return_value = None

    # Mock insert
    mock_youtube_client.playlists().insert().execute.return_value = {"id": "PL_NEW"}

    info = auto_watch_later._fetch_or_create_playlist(mock_youtube_client)
    assert info == {
        "id": "PL_NEW",
        "title": "Automated Watch Later",
        "description": auto_watch_later.DEFAULT_PLAYLIST_DESCRIPTION,
    }


def test_get_playlist_id_cached_valid(mock_youtube_client, mocker):
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("builtins.open", mock_open(read_data='{"Automated Watch Later": "PL_CACHED"}'))

    mock_list_request = MagicMock()
    mock_youtube_client.playlists().list.return_value = mock_list_request
    mock_list_request.execute.return_value = {
        "items": [
            {
                "id": "PL_CACHED",
                "snippet": {
                    "title": "Automated Watch Later",
                    "description": "Last checked: 2026-12-25T17:31:02Z",
                },
            }
        ]
    }

    info = auto_watch_later.get_playlist_info(mock_youtube_client)
    assert info == {
        "id": "PL_CACHED",
        "title": "Automated Watch Later",
        "description": "Last checked: 2026-12-25T17:31:02Z",
    }
    mock_youtube_client.playlists().list.assert_called_with(part="id,snippet", id="PL_CACHED")


def test_get_playlist_id_cached_invalid(mock_youtube_client, mocker):
    mocker.patch("os.path.exists", return_value=True)
    mock_open_func = mock_open(read_data='{"Automated Watch Later": "PL_CACHED"}')
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.replace")

    mock_list_request = MagicMock()
    mock_youtube_client.playlists().list.return_value = mock_list_request
    mock_list_request.execute.return_value = {"items": []}  # invalid/deleted playlist

    mock_fetch = mocker.patch(
        "auto_watch_later._fetch_or_create_playlist",
        return_value={"id": "PL_NEW", "title": "Automated Watch Later", "description": ""},
    )

    pid = auto_watch_later.get_playlist_id(mock_youtube_client)
    assert pid == "PL_NEW"
    mock_fetch.assert_called_once()


def test_get_playlist_id_no_cache(mock_youtube_client, mocker):
    mocker.patch("os.path.exists", return_value=False)
    mock_open_func = mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.replace")

    mock_fetch = mocker.patch(
        "auto_watch_later._fetch_or_create_playlist",
        return_value={"id": "PL_NEW", "title": "Automated Watch Later", "description": ""},
    )

    pid = auto_watch_later.get_playlist_id(mock_youtube_client)
    assert pid == "PL_NEW"
    mock_fetch.assert_called_once()


def test_add_to_watch_later(mock_youtube_client, mocker):
    mocker.patch("time.sleep")  # Speed up test

    mock_list_request = MagicMock()
    mock_youtube_client.playlistItems().list.return_value = mock_list_request
    # Mock existing items in the playlist (only v2 is in the playlist)
    mock_list_request.execute.return_value = {"items": [{"contentDetails": {"videoId": "v2"}}]}
    # Mock list_next to return None to prevent infinite loop
    mock_youtube_client.playlistItems().list_next.return_value = None

    added_count, remaining = auto_watch_later.add_to_watch_later(
        mock_youtube_client, [{"id": "v1"}, {"id": "v2"}], "PL123"
    )

    # v1 added, v2 skipped
    assert added_count == 1
    assert remaining == []
    # Check insert called once for v1
    mock_youtube_client.playlistItems().insert.assert_called_once()


def test_check_quota_usage(mock_youtube_client):
    # Case 1: Success
    mock_youtube_client.channels().list().execute.return_value = {}
    assert auto_watch_later.check_quota_usage(mock_youtube_client) is True

    # Case 2: Quota exceeded
    mock_youtube_client.channels().list().execute.side_effect = Exception("quotaExceeded")
    assert auto_watch_later.check_quota_usage(mock_youtube_client) is False


def test_process_playlist_item(mocker):
    # Tests logic for date filtering
    import datetime

    # Use timezone-aware datetime for comparison
    cutoff = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)

    # Recent video
    item_recent = {
        "snippet": {"publishedAt": "2025-01-02T12:00:00Z"},
        "contentDetails": {"videoId": "v1"},
    }
    assert auto_watch_later.process_playlist_item(item_recent, cutoff) == "v1"

    # Old video
    item_old = {
        "snippet": {"publishedAt": "2024-12-31T12:00:00Z"},
        "contentDetails": {"videoId": "v1"},
    }
    assert auto_watch_later.process_playlist_item(item_old, cutoff) is None


def test_get_new_videos_with_shorts_filtering(mock_youtube_client, mocker):
    mocker.patch(
        "auto_watch_later.get_channel_videos",
        return_value=[{"id": "v1", "title": "New Video", "channel": "C1"}],
    )

    videos, scan_state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["c1"], "2025-01-01Z"
    )

    assert len(videos) == 1
    assert videos[0]["id"] == "v1"
    assert scan_state["last_channel_index"] == 1


def test_process_channel_batch(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[{"id": "v1"}])
    videos = auto_watch_later.process_channel_batch(
        mock_youtube_client, ["c1"], "2025-01-01Z", set()
    )
    assert len(videos) == 1


def test_get_channel_videos(mock_youtube_client, mocker):
    # Case 1: Activities works
    mocker.patch("auto_watch_later.get_videos_from_activities", return_value=[{"id": "v1"}])
    assert len(auto_watch_later.get_channel_videos(mock_youtube_client, "c1", "date", set())) == 1

    # Case 2: Activities fails (returns None), Search works
    mocker.patch("auto_watch_later.get_videos_from_activities", return_value=None)
    mocker.patch("auto_watch_later.get_videos_from_search", return_value=[{"id": "v2"}])
    assert len(auto_watch_later.get_channel_videos(mock_youtube_client, "c1", "date", set())) == 1


# Credentials tests
def test_load_credentials(mocker):
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("pickle.load", return_value="creds")
    mocker.patch("builtins.open", mock_open())
    assert auto_watch_later.load_credentials("token") == "creds"

    mocker.patch("os.path.exists", return_value=False)
    assert auto_watch_later.load_credentials("token") is None


def test_handle_refresh_error(mocker):
    mocker.patch("os.path.exists", return_value=True)
    mock_remove = mocker.patch("os.remove")
    auto_watch_later.handle_refresh_error("token")
    mock_remove.assert_called_with("token")


def test_save_credentials(mocker):
    mocker.patch("builtins.open", mock_open())
    mock_dump = mocker.patch("pickle.dump")
    auto_watch_later.save_credentials("creds", "token")
    mock_dump.assert_called()


def test_has_browser(mocker):
    # Case 1: Browser is available
    mocker.patch("webbrowser.get", return_value=MagicMock())
    assert auto_watch_later._has_browser() is True

    # Case 2: Browser not available
    import webbrowser

    mocker.patch("webbrowser.get", side_effect=webbrowser.Error)
    assert auto_watch_later._has_browser() is False


def test_get_client_credentials_env(mocker):
    mocker.patch.dict(
        "os.environ",
        {"YOUTUBE_CLIENT_ID": "env_id", "YOUTUBE_CLIENT_SECRET": "env_secret"},
    )
    client_id, client_secret = auto_watch_later._get_client_credentials()
    assert client_id == "env_id"
    assert client_secret == "env_secret"


def test_get_client_credentials_file_installed(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    mocker.patch("os.path.exists", return_value=True)
    mock_open_func = mock_open(
        read_data='{"installed": {"client_id": "file_id", "client_secret": "file_secret"}}'
    )
    mocker.patch("builtins.open", mock_open_func)

    client_id, client_secret = auto_watch_later._get_client_credentials()
    assert client_id == "file_id"
    assert client_secret == "file_secret"


def test_get_client_credentials_file_web(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    mocker.patch("os.path.exists", return_value=True)
    mock_open_func = mock_open(
        read_data='{"web": {"client_id": "file_id_web", "client_secret": "file_secret_web"}}'
    )
    mocker.patch("builtins.open", mock_open_func)

    client_id, client_secret = auto_watch_later._get_client_credentials()
    assert client_id == "file_id_web"
    assert client_secret == "file_secret_web"


def test_get_client_credentials_file_invalid(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    mocker.patch("os.path.exists", return_value=True)
    mock_open_func = mock_open(read_data='{"other": {}}')
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("sys.exit", side_effect=SystemExit)

    with pytest.raises(SystemExit):
        auto_watch_later._get_client_credentials()


def test_get_client_credentials_missing(mocker):
    mocker.patch.dict("os.environ", {}, clear=True)
    mocker.patch("os.path.exists", return_value=False)
    mocker.patch("sys.exit", side_effect=SystemExit)

    with pytest.raises(SystemExit):
        auto_watch_later._get_client_credentials()


def test_get_credentials_browser_flow(mocker):
    mock_flow = MagicMock()
    mocker.patch(
        "google_auth_oauthlib.flow.InstalledAppFlow.from_client_config",
        return_value=mock_flow,
    )
    mock_flow.run_local_server.return_value = "browser_creds"

    creds = auto_watch_later._get_credentials_browser_flow("id", "secret")
    assert creds == "browser_creds"


def test_get_credentials_device_flow_success(mocker):
    # Mock urllib.request.urlopen
    mock_response1 = MagicMock()
    mock_response1.read.return_value = b'{"device_code": "dev_code", "user_code": "user_code", "verification_url": "http://verify", "interval": 1}'

    mock_response2 = MagicMock()
    mock_response2.read.return_value = (
        b'{"access_token": "token123", "refresh_token": "refresh123"}'
    )

    mocker.patch("urllib.request.urlopen", side_effect=[mock_response1, mock_response2])
    mocker.patch("time.sleep")  # do not sleep

    creds = auto_watch_later._get_credentials_device_flow("id", "secret")

    assert creds.token == "token123"
    assert creds.refresh_token == "refresh123"
    assert creds.client_id == "id"
    assert creds.client_secret == "secret"


def test_get_credentials_device_flow_pending_then_success(mocker):
    import urllib.error
    from io import BytesIO

    mock_response1 = MagicMock()
    mock_response1.read.return_value = b'{"device_code": "dev_code", "user_code": "user_code", "verification_url": "http://verify", "interval": 1}'

    # First poll returns authorization_pending error, second returns success
    fp = BytesIO(b'{"error": "authorization_pending"}')
    err = urllib.error.HTTPError("url", 400, "Bad Request", Message(), fp)

    mock_response2 = MagicMock()
    mock_response2.read.return_value = (
        b'{"access_token": "token123", "refresh_token": "refresh123"}'
    )

    mocker.patch("urllib.request.urlopen", side_effect=[mock_response1, err, mock_response2])
    mocker.patch("time.sleep")

    creds = auto_watch_later._get_credentials_device_flow("id", "secret")
    assert creds.token == "token123"


def test_get_credentials_device_flow_slow_down_then_success(mocker):
    import urllib.error
    from io import BytesIO

    mock_response1 = MagicMock()
    mock_response1.read.return_value = b'{"device_code": "dev_code", "user_code": "user_code", "verification_url": "http://verify", "interval": 1}'

    # First poll returns slow_down error, second returns success
    fp = BytesIO(b'{"error": "slow_down"}')
    err = urllib.error.HTTPError("url", 400, "Bad Request", Message(), fp)

    mock_response2 = MagicMock()
    mock_response2.read.return_value = (
        b'{"access_token": "token123", "refresh_token": "refresh123"}'
    )

    mocker.patch("urllib.request.urlopen", side_effect=[mock_response1, err, mock_response2])
    mocker.patch("time.sleep")

    creds = auto_watch_later._get_credentials_device_flow("id", "secret")
    assert creds.token == "token123"


def test_get_credentials_device_flow_other_error(mocker):
    import urllib.error
    from io import BytesIO

    mock_response1 = MagicMock()
    mock_response1.read.return_value = b'{"device_code": "dev_code", "user_code": "user_code", "verification_url": "http://verify", "interval": 1}'

    # First poll returns access_denied error
    fp = BytesIO(b'{"error": "access_denied"}')
    err = urllib.error.HTTPError("url", 400, "Bad Request", Message(), fp)

    mocker.patch("urllib.request.urlopen", side_effect=[mock_response1, err])
    mocker.patch("time.sleep")
    mocker.patch("sys.exit", side_effect=SystemExit)

    with pytest.raises(SystemExit):
        auto_watch_later._get_credentials_device_flow("id", "secret")


def test_get_new_credentials_browser(mocker):
    mocker.patch("auto_watch_later._get_client_credentials", return_value=("id", "secret"))
    mocker.patch("auto_watch_later._has_browser", return_value=True)
    mocker.patch("auto_watch_later._get_credentials_browser_flow", return_value="browser_creds")

    assert auto_watch_later.get_new_credentials() == "browser_creds"


def test_get_new_credentials_device(mocker):
    mocker.patch("auto_watch_later._get_client_credentials", return_value=("id", "secret"))
    mocker.patch("auto_watch_later._has_browser", return_value=False)
    mocker.patch("auto_watch_later._get_credentials_device_flow", return_value="device_creds")

    assert auto_watch_later.get_new_credentials() == "device_creds"


def test_get_authenticated_service(mocker):
    # Case 1: Valid credentials loaded (easiest)
    mock_creds = MagicMock()
    mock_creds.valid = True
    mocker.patch("auto_watch_later.load_credentials", return_value=mock_creds)
    mock_build = mocker.patch("auto_watch_later.build")

    auto_watch_later.get_authenticated_service()
    mock_build.assert_called()


def test_main(mocker):
    # Mock everything to avoid IO
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mock_auth = mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mock_subs = mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(
            [{"id": "v1", "title": "T", "channel": "C"}],
            {"last_channel_index": 1, "shorts_cache": set()},
        ),
    )
    mock_add = mocker.patch("auto_watch_later.add_to_watch_later", return_value=(1, []))
    mock_save_time = mocker.patch("auto_watch_later.save_check_time")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)

    auto_watch_later.main()

    # Verify core flow steps happened
    mock_auth.assert_called()
    mock_subs.assert_called()
    mock_add.assert_called()
    mock_save_time.assert_called()

    # Test quota exceeded
    mocker.patch("auto_watch_later.check_quota_usage", return_value=False)
    auto_watch_later.main()


def test_get_authenticated_service_refresh(mocker):
    # Case: Credentials exist but expired, refresh successful
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.expired = True
    mock_creds.refresh_token = True

    # Simulate refresh making credentials valid
    def make_valid(*args, **kwargs):
        mock_creds.valid = True

    mock_creds.refresh.side_effect = make_valid

    mocker.patch("auto_watch_later.load_credentials", return_value=mock_creds)
    mock_build = mocker.patch("auto_watch_later.build")
    mock_save_creds = mocker.patch("auto_watch_later.save_credentials")

    auto_watch_later.get_authenticated_service()

    mock_creds.refresh.assert_called()
    mock_build.assert_called()
    # Verify we did NOT try to get new credentials or save them
    mock_save_creds.assert_not_called()


def test_get_authenticated_service_refresh_fail(mocker):
    # Case: Credentials expired, refresh failed -> get new creds
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.expired = True
    mock_creds.refresh_token = True

    # Refresh raises error
    from google.auth.exceptions import RefreshError

    mock_creds.refresh.side_effect = RefreshError("Fail")

    mocker.patch("auto_watch_later.load_credentials", return_value=mock_creds)
    mock_handle_err = mocker.patch(
        "auto_watch_later.handle_refresh_error", return_value=None
    )  # Clears creds
    mock_get_new = mocker.patch("auto_watch_later.get_new_credentials", return_value="new_creds")
    mocker.patch("auto_watch_later.save_credentials")
    mocker.patch("auto_watch_later.build")

    auto_watch_later.get_authenticated_service()

    mock_creds.refresh.assert_called()
    mock_handle_err.assert_called()
    mock_get_new.assert_called()


def test_env_bool(mocker):
    mocker.patch.dict(
        "os.environ",
        {"TEST_TRUE": "true", "TEST_FALSE": "false", "TEST_OTHER": "maybe"},
    )
    assert auto_watch_later._env_bool("TEST_TRUE", default=False) is True
    assert auto_watch_later._env_bool("TEST_FALSE", default=True) is False
    assert auto_watch_later._env_bool("TEST_OTHER", default=True) is True
    assert auto_watch_later._env_bool("TEST_MISSING", default=False) is False


def test_env_list(mocker):
    mocker.patch.dict("os.environ", {"TEST_LIST": " UC1 , ,Foo Bar,", "TEST_EMPTY": ""})
    assert auto_watch_later._env_list("TEST_LIST") == {"uc1", "foo bar"}
    assert auto_watch_later._env_list("TEST_EMPTY") == frozenset()
    assert auto_watch_later._env_list("TEST_MISSING") == frozenset()


def test_quota_tracker_and_report(capsys):
    qt = auto_watch_later.QuotaTracker()
    qt.track("playlists.list")
    assert qt.total == 1
    qt.track("playlists.insert")
    assert qt.total == 51

    # Check warning on 80% daily quota limit
    for _ in range(160):
        qt.track("playlists.insert")
    qt.report()
    captured = capsys.readouterr()
    assert "WARNING" in captured.out


def test_subscriptions_cache_loading_and_saving(mocker):
    mocker.patch(
        "os.path.exists",
        side_effect=lambda path: path == auto_watch_later.SUBSCRIPTIONS_CACHE_FILE,
    )

    # 1. Loading successfully
    import json

    cached_data = {
        "cached_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "channel_ids": ["c1", "c2"],
    }
    mocker.patch("builtins.open", mock_open(read_data=json.dumps(cached_data)))
    assert auto_watch_later.load_subscriptions_cache() == ["c1", "c2"]

    # 2. Loading expired cache
    expired_cached_data = {
        "cached_at": (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=25)
        ).isoformat(),
        "channel_ids": ["c1", "c2"],
    }
    mocker.patch("builtins.open", mock_open(read_data=json.dumps(expired_cached_data)))
    assert auto_watch_later.load_subscriptions_cache() is None

    # 3. Loading with JSON decode / other error
    mocker.patch("builtins.open", mock_open(read_data="invalid json"))
    assert auto_watch_later.load_subscriptions_cache() is None

    # 4. Save cache
    mock_open_func = mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.path.exists", return_value=False)
    auto_watch_later.save_subscriptions_cache(["c1"])
    mock_open_func.assert_called_with(auto_watch_later.SUBSCRIPTIONS_CACHE_FILE, "w")


def test_fetch_subscriptions_from_api(mock_youtube_client):
    mock_list_request = MagicMock()
    mock_youtube_client.subscriptions().list.return_value = mock_list_request
    mock_list_request.execute.return_value = {
        "items": [{"snippet": {"resourceId": {"channelId": "c1"}}}]
    }
    mock_youtube_client.subscriptions().list_next.return_value = None

    channels = auto_watch_later.fetch_subscriptions_from_api(mock_youtube_client)
    assert channels == ["c1"]


def test_get_subscriptions_force_refresh(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.load_subscriptions_cache", return_value=["c_cached"])
    mocker.patch("auto_watch_later.fetch_subscriptions_from_api", return_value=["c_api"])
    mocker.patch("auto_watch_later.save_subscriptions_cache")

    subs = auto_watch_later.get_subscriptions(mock_youtube_client, force_refresh=True)
    assert subs == ["c_api"]

    subs_cached = auto_watch_later.get_subscriptions(mock_youtube_client, force_refresh=False)
    assert subs_cached == ["c_cached"]


def test_pending_videos_io(mocker):
    # 1. load_pending_videos file exists
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("builtins.open", mock_open(read_data='[{"id": "v1"}]'))
    assert auto_watch_later.load_pending_videos() == [{"id": "v1"}]

    # 2. load_pending_videos read error
    mocker.patch("builtins.open", side_effect=Exception("error"))
    assert auto_watch_later.load_pending_videos() == []

    # 3. save_pending_videos
    mock_open_func = mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.replace")
    auto_watch_later.save_pending_videos([{"id": "v1"}])
    mock_open_func.assert_called_with(auto_watch_later.PENDING_VIDEOS_FILE + ".tmp", "w")

    # 4. clear_pending_videos
    mocker.patch("os.path.exists", return_value=True)
    mock_remove = mocker.patch("os.remove")
    auto_watch_later.clear_pending_videos()
    mock_remove.assert_called_with(auto_watch_later.PENDING_VIDEOS_FILE)


def test_scan_progress_io(mocker):
    # 1. load_scan_progress exists
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch(
        "builtins.open",
        mock_open(read_data='{"last_channel_index": 2, "shorts_cache": ["s1"]}'),
    )
    assert auto_watch_later.load_scan_progress() == {
        "last_channel_index": 2,
        "shorts_cache": ["s1"],
    }

    # 2. load_scan_progress read error
    mocker.patch("builtins.open", side_effect=Exception("error"))
    assert auto_watch_later.load_scan_progress() is None

    # 3. save_scan_progress
    mock_open_func = mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.replace")
    auto_watch_later.save_scan_progress(3, {"s2"})
    mock_open_func.assert_called_with(auto_watch_later.SCAN_PROGRESS_FILE + ".tmp", "w")

    # 4. clear_scan_progress
    mocker.patch("os.path.exists", return_value=True)
    mock_remove = mocker.patch("os.remove")
    auto_watch_later.clear_scan_progress()
    mock_remove.assert_called_with(auto_watch_later.SCAN_PROGRESS_FILE)


def test_fetch_playlist_page_cases(mock_youtube_client):
    # Case: Encounter old video -> should return None
    mock_request = MagicMock()
    mock_request.execute.return_value = {
        "items": [
            {
                "snippet": {"publishedAt": "2024-01-01T00:00:00Z"},
                "contentDetails": {"videoId": "old_vid"},
            }
        ]
    }
    cutoff = datetime.datetime(2025, 1, 1, tzinfo=datetime.UTC)
    shorts = set()
    res = auto_watch_later.fetch_playlist_page(
        mock_youtube_client, mock_request, cutoff, shorts, 50
    )
    assert res is None
    assert len(shorts) == 0

    # Case: quota error exception
    mock_request.execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.fetch_playlist_page(mock_youtube_client, mock_request, cutoff, shorts, 50)

    # Case: forbidden error exception -> should return None
    mock_request.execute.side_effect = Exception("forbidden")
    res = auto_watch_later.fetch_playlist_page(
        mock_youtube_client, mock_request, cutoff, shorts, 50
    )
    assert res is None


def test_get_channel_shorts_video_ids_cases(mock_youtube_client, mocker):
    # Invalid channel ID
    res = auto_watch_later.get_channel_shorts_video_ids(
        mock_youtube_client, "invalid", "2025-01-01Z"
    )
    assert res == set()

    # Exception handling
    mocker.patch("auto_watch_later.get_channel_shorts_playlist_id", return_value="UUSH123")
    mock_youtube_client.playlistItems().list.side_effect = Exception("General Error")
    res = auto_watch_later.get_channel_shorts_video_ids(mock_youtube_client, "UC123", "2025-01-01Z")
    assert res == set()

    # QuotaExceededException handling
    mock_youtube_client.playlistItems().list.side_effect = auto_watch_later.QuotaExceededException()
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.get_channel_shorts_video_ids(mock_youtube_client, "UC123", "2025-01-01Z")


def test_filter_videos_with_options(mocker):
    mocker.patch("auto_watch_later.INCLUDE_SHORTS", True)
    mocker.patch("auto_watch_later.INCLUDE_TEASERS", True)

    videos = [
        {"id": "v_short", "title": "Short", "channel": "C"},
        {"id": "v_teaser", "title": "Official Teaser", "channel": "C"},
        {"id": "v_normal", "title": "Normal", "channel": "C"},
    ]
    shorts_cache = {"v_short"}

    res = auto_watch_later.filter_videos(videos, shorts_cache)
    assert len(res) == 3


def test_filter_videos_short_playlist(mocker):
    mocker.patch("auto_watch_later.SHORT_PLAYLIST", True)
    mocker.patch("auto_watch_later.INCLUDE_SHORTS", False)

    videos = [
        {"id": "v_short", "title": "Short", "channel": "C"},
        {"id": "v_normal", "title": "Normal", "channel": "C"},
    ]
    shorts_cache = {"v_short"}

    res = auto_watch_later.filter_videos(videos, shorts_cache)
    assert len(res) == 2
    assert res[0]["id"] == "v_short"
    assert res[0].get("is_short") is True
    assert "is_short" not in res[1]


def test_is_channel_excluded_from_shorts(monkeypatch):
    monkeypatch.setattr(
        auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc_excluded", "foo bar"})
    )

    # Match by ID, case-insensitive
    assert auto_watch_later.is_channel_excluded_from_shorts("UC_EXCLUDED", "Other") is True
    # Match by name, case-insensitive
    assert auto_watch_later.is_channel_excluded_from_shorts("UC_OTHER", "FOO bar") is True
    # Unknown ID, match by name
    assert auto_watch_later.is_channel_excluded_from_shorts(None, "Foo Bar") is True
    # No match
    assert auto_watch_later.is_channel_excluded_from_shorts("UC_OTHER", "Other") is False
    assert auto_watch_later.is_channel_excluded_from_shorts(None, "Other") is False

    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset())
    assert auto_watch_later.is_channel_excluded_from_shorts("UC_EXCLUDED", "Foo Bar") is False


def test_filter_videos_short_playlist_skips_excluded_channel_by_id(monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc_excluded"}))

    videos = [
        {"id": "v_short", "title": "Short", "channel": "C"},
        {"id": "v_long", "title": "Long", "channel": "C"},
    ]

    res = auto_watch_later.filter_videos(videos, {"v_short"}, channel_id="UC_EXCLUDED")

    # The Short is ignored, the long video still goes to the main playlist (no 'is_short' tag)
    assert [v["id"] for v in res] == ["v_long"]
    assert "is_short" not in res[0]


def test_filter_videos_short_playlist_skips_excluded_channel_by_name(monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"some channel"}))

    videos = [
        {"id": "v_short", "title": "Short", "channel": "Some Channel"},
        {"id": "v_long", "title": "Long", "channel": "Some Channel"},
    ]

    res = auto_watch_later.filter_videos(videos, {"v_short"}, channel_id="UC_ANY")

    assert [v["id"] for v in res] == ["v_long"]
    assert "is_short" not in res[0]


def test_filter_videos_short_playlist_keeps_shorts_of_other_channels(monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc_excluded"}))

    videos = [{"id": "v_short", "title": "Short", "channel": "Other"}]

    res = auto_watch_later.filter_videos(videos, {"v_short"}, channel_id="UC_OTHER")

    assert len(res) == 1
    assert res[0].get("is_short") is True


def test_filter_videos_exclusion_ignored_without_short_playlist(monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", False)
    monkeypatch.setattr(auto_watch_later, "INCLUDE_SHORTS", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc_excluded"}))

    videos = [{"id": "v_short", "title": "Short", "channel": "C"}]

    res = auto_watch_later.filter_videos(videos, {"v_short"}, channel_id="UC_EXCLUDED")

    # The exclusion only concerns the dedicated Shorts playlist
    assert len(res) == 1
    assert "is_short" not in res[0]


def test_log_excluded_shorts_channels(monkeypatch, capsys):
    monkeypatch.setattr(auto_watch_later, "log_file", None)

    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset())
    auto_watch_later._log_excluded_shorts_channels()
    assert capsys.readouterr().out == ""

    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"a", "b"}))
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    auto_watch_later._log_excluded_shorts_channels()
    assert "Shorts skipped for 2 channel(s)" in capsys.readouterr().out

    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", False)
    auto_watch_later._log_excluded_shorts_channels()
    assert "ignored" in capsys.readouterr().out


def test_get_videos_from_activities_skips_shorts_of_excluded_channel(
    mock_youtube_client, monkeypatch
):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc123"}))
    mock_youtube_client.activities().list.return_value.execute.return_value = {
        "items": [
            {
                "snippet": {"type": "upload", "title": "A Short", "channelTitle": "Channel 1"},
                "contentDetails": {"upload": {"videoId": "v_short"}},
            },
            {
                "snippet": {"type": "upload", "title": "A Long", "channelTitle": "Channel 1"},
                "contentDetails": {"upload": {"videoId": "v_long"}},
            },
        ]
    }

    videos = auto_watch_later.get_videos_from_activities(
        mock_youtube_client, "UC123", "2025-01-01Z", {"v_short"}
    )

    assert videos is not None
    assert [v["id"] for v in videos] == ["v_long"]


def test_get_videos_from_activities_exception(mock_youtube_client):
    # Quota exceeded exception
    mock_youtube_client.activities().list().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.get_videos_from_activities(
            mock_youtube_client, "UC123", "2025-01-01Z", set()
        )

    # Other exception
    mock_youtube_client.activities().list().execute.side_effect = Exception("other")
    res = auto_watch_later.get_videos_from_activities(
        mock_youtube_client, "UC123", "2025-01-01Z", set()
    )
    assert res is None


def test_get_videos_from_search_cases(mock_youtube_client):
    # Date formatting + timezone offset handling
    mock_youtube_client.search().list().execute.return_value = {"items": []}
    auto_watch_later.get_videos_from_search(
        mock_youtube_client, "UC123", "2025-01-01T00:00:00+00:00", set()
    )

    # Quota exceeded exception
    mock_youtube_client.search().list().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.get_videos_from_search(mock_youtube_client, "UC123", "2025-01-01Z", set())

    # Other exception
    mock_youtube_client.search().list().execute.side_effect = Exception("other")
    res = auto_watch_later.get_videos_from_search(
        mock_youtube_client, "UC123", "2025-01-01Z", set()
    )
    assert res == []


def test_get_videos_from_search_skips_shorts_of_excluded_channel(mock_youtube_client, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "EXCLUDE_SHORTS_CHANNELS", frozenset({"uc123"}))
    mock_youtube_client.search().list.return_value.execute.return_value = {
        "items": [
            {
                "id": {"videoId": "v_short"},
                "snippet": {"title": "A Short", "channelTitle": "Channel 1"},
            },
            {
                "id": {"videoId": "v_long"},
                "snippet": {"title": "A Long", "channelTitle": "Channel 1"},
            },
        ]
    }

    videos = auto_watch_later.get_videos_from_search(
        mock_youtube_client, "UC123", "2025-01-01Z", {"v_short"}
    )

    assert [v["id"] for v in videos] == ["v_long"]


def test_get_new_videos_with_shorts_filtering_resume(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])
    resume = {"last_channel_index": 1, "shorts_cache": ["s1"]}
    _, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["c1", "c2"], "2025-01-01Z", resume_progress=resume
    )
    assert state["last_channel_index"] == 2
    assert "s1" in state["shorts_cache"]


def test_get_playlist_id_validation_exception(mock_youtube_client, mocker):
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("builtins.open", mock_open(read_data='{"Automated Watch Later": "PL_CACHED"}'))
    mocker.patch("os.replace")

    # Exception during validation list()
    mock_youtube_client.playlists().list.side_effect = Exception("Validation error")
    mocker.patch(
        "auto_watch_later._fetch_or_create_playlist",
        return_value={"id": "PL_NEW", "title": "Automated Watch Later", "description": ""},
    )

    pid = auto_watch_later.get_playlist_id(mock_youtube_client)
    assert pid == "PL_NEW"

    # Quota error during validation propagates immediately
    mock_youtube_client.playlists().list.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.get_playlist_info(mock_youtube_client)


def test_fetch_playlist_video_ids_exception(mock_youtube_client):
    # Quota exceeded exception
    mock_youtube_client.playlistItems().list().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.fetch_playlist_video_ids(mock_youtube_client, "PL123")

    # Other exception (should return empty set)
    mock_youtube_client.playlistItems().list().execute.side_effect = Exception("other")
    res = auto_watch_later.fetch_playlist_video_ids(mock_youtube_client, "PL123")
    assert res == set()


def test_add_to_watch_later_exceptions(mock_youtube_client, mocker):
    mocker.patch("time.sleep")
    mocker.patch("auto_watch_later.fetch_playlist_video_ids", return_value=set())

    # 1. QuotaExceededException
    mock_youtube_client.playlistItems().insert().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.add_to_watch_later(mock_youtube_client, [{"id": "v1"}], "PL123")

    # 2. videoNotFound exception (should just remove and continue)
    mock_youtube_client.playlistItems().insert().execute.side_effect = Exception("videoNotFound")
    added, remaining = auto_watch_later.add_to_watch_later(
        mock_youtube_client, [{"id": "v1"}], "PL123"
    )
    assert added == 0
    assert remaining == []

    # 3. playlistForbidden exception (should print and continue)
    mock_youtube_client.playlistItems().insert().execute.side_effect = Exception(
        "playlistForbidden"
    )
    added, remaining = auto_watch_later.add_to_watch_later(
        mock_youtube_client, [{"id": "v1"}], "PL123"
    )
    assert added == 0
    assert remaining == [{"id": "v1"}]


def test_check_quota_usage_other_exception(mock_youtube_client):
    # Non-quota exception -> should return True
    mock_youtube_client.channels().list().execute.side_effect = Exception("Other random error")
    assert auto_watch_later.check_quota_usage(mock_youtube_client) is True


def test_main_resume_and_exception_paths(mocker):
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")

    # Mock resume scenario
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[{"id": "v_pending"}])
    mocker.patch(
        "auto_watch_later.load_scan_progress",
        return_value={"last_channel_index": 0, "shorts_cache": []},
    )
    mocker.patch("auto_watch_later.add_to_watch_later", return_value=(1, []))
    mock_clear_pending = mocker.patch("auto_watch_later.clear_pending_videos")

    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=([], {"last_channel_index": 1, "shorts_cache": set()}),
    )
    mocker.patch("auto_watch_later.save_check_time")
    mocker.patch("auto_watch_later.clear_scan_progress")

    auto_watch_later.main()
    mock_clear_pending.assert_called()

    # Mock QuotaExceededException in main flow
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        side_effect=auto_watch_later.QuotaExceededException(),
    )
    mocker.patch("auto_watch_later.save_pending_videos")
    mocker.patch("auto_watch_later.save_scan_progress")

    # We trigger QuotaExceededException. Let's make sure it is handled gracefully in main.
    auto_watch_later.main()

    # Mock generic Exception in main flow
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        side_effect=Exception("Generic Error"),
    )
    auto_watch_later.main()  # Should catch and log it


def test_load_cache_files_not_found(mocker):
    mocker.patch("os.path.exists", return_value=False)
    assert auto_watch_later.load_subscriptions_cache() is None
    assert auto_watch_later.load_pending_videos() == []
    assert auto_watch_later.load_scan_progress() is None


def test_fetch_playlist_page_edges(mock_youtube_client, mocker):
    cutoff = datetime.datetime.now(datetime.UTC)
    shorts = set()

    # None request
    assert (
        auto_watch_later.fetch_playlist_page(mock_youtube_client, None, cutoff, shorts, 50) is None
    )

    # Normal request with generic exception
    mock_req = MagicMock()
    mock_req.execute.side_effect = Exception("network glitch")
    assert (
        auto_watch_later.fetch_playlist_page(mock_youtube_client, mock_req, cutoff, shorts, 50)
        is None
    )

    # Request with item not meeting cutoff (should stop)
    old_time = (cutoff - datetime.timedelta(days=10)).isoformat().replace("+00:00", "Z")
    mock_req_old = MagicMock()
    mock_req_old.execute.return_value = {
        "items": [
            {
                "snippet": {"publishedAt": old_time},
                "contentDetails": {"videoId": "old1"},
            }
        ]
    }
    assert (
        auto_watch_later.fetch_playlist_page(mock_youtube_client, mock_req_old, cutoff, shorts, 50)
        is None
    )

    # Request reaching max_results (covers line 610 return None)
    new_time = (cutoff + datetime.timedelta(days=1)).isoformat().replace("+00:00", "Z")
    mock_req_max = MagicMock()
    mock_req_max.execute.return_value = {
        "items": [
            {
                "snippet": {"publishedAt": new_time},
                "contentDetails": {"videoId": "vid_max"},
            }
        ]
    }
    # Passing max_results=1 with already 1 item in shorts_video_ids
    shorts_filled = {"existing_vid"}
    assert (
        auto_watch_later.fetch_playlist_page(
            mock_youtube_client, mock_req_max, cutoff, shorts_filled, 1
        )
        is None
    )


def test_scan_channels_with_active_filters(mock_youtube_client, mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "INCLUDE_SHORTS", True)
    monkeypatch.setattr(auto_watch_later, "INCLUDE_TEASERS", True)
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])

    vids, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["UC123"], "2026-01-01T00:00:00+00:00"
    )
    assert vids == []
    assert state["last_channel_index"] == 1


def test_scan_channels_returns_partial_results_on_mid_scan_quota_exceeded(
    mock_youtube_client, mocker
):
    # Quota dies while scanning the 2nd of 3 channels. The function must return the
    # videos already found plus a scan_state pointing at channel 1 (not yet done),
    # instead of raising and losing everything found so far.
    mocker.patch(
        "auto_watch_later.get_channel_videos",
        side_effect=[
            [{"id": "v1", "title": "T1", "channel": "C1"}],
            auto_watch_later.QuotaExceededException(),
        ],
    )

    vids, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["UC1", "UC2", "UC3"], "2026-01-01T00:00:00+00:00"
    )
    assert vids == [{"id": "v1", "title": "T1", "channel": "C1"}]
    assert state["last_channel_index"] == 1


def test_add_videos_to_playlist_unhandled_exception(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.fetch_playlist_video_ids", return_value=set())
    mock_youtube_client.playlistItems().insert().execute.side_effect = Exception(
        "unhandled api error"
    )

    added, remaining = auto_watch_later.add_to_watch_later(
        mock_youtube_client, [{"id": "v1", "title": "Test", "channel": "Ch"}], "PL123"
    )
    assert added == 0
    assert remaining == [{"id": "v1", "title": "Test", "channel": "Ch"}]


def test_main_saves_scan_progress_when_scan_incomplete(mocker):
    # Quota dies mid-scan (2 of 3 channels done) — this IS a genuine interruption,
    # so scan progress must be persisted for the next run to resume from channel 2.
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1", "c2", "c3"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(
            [{"id": "p1", "title": "T1", "channel": "C1"}],
            {"last_channel_index": 2, "shorts_cache": ["s1"]},
        ),
    )
    mock_add = mocker.patch("auto_watch_later.add_to_watch_later")

    mock_save_pending = mocker.patch("auto_watch_later.save_pending_videos")
    mock_save_scan = mocker.patch("auto_watch_later.save_scan_progress")

    auto_watch_later.main()

    mock_save_pending.assert_called_once_with([{"id": "p1", "title": "T1", "channel": "C1"}])
    mock_save_scan.assert_called_once_with(2, ["s1"], None)
    # The scan itself was the interruption — we never even reach the add-to-playlist step.
    mock_add.assert_not_called()


def test_main_quota_exceeded_during_add_after_full_scan(mocker):
    # Regression test: the scan completes fully (last_channel_index == len(channel_ids)),
    # and quota is hit afterwards while adding to the playlist. Since the scan genuinely
    # finished, scan_progress.json must NOT be written — otherwise the next run's resume
    # logic treats the scan as "already done" and silently skips searching for new videos.
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(
            [{"id": "p1", "title": "T1", "channel": "C1"}],
            {"last_channel_index": 1, "shorts_cache": ["s1"]},
        ),
    )
    mocker.patch(
        "auto_watch_later.add_to_watch_later",
        side_effect=auto_watch_later.QuotaExceededException(),
    )

    mock_save_pending = mocker.patch("auto_watch_later.save_pending_videos")
    mock_save_scan = mocker.patch("auto_watch_later.save_scan_progress")

    auto_watch_later.main()

    mock_save_pending.assert_called_once_with([{"id": "p1", "title": "T1", "channel": "C1"}])
    mock_save_scan.assert_not_called()


def test_main_resumes_pending_videos_and_hits_quota_again(mocker):
    # Regression test: quota was already exceeded once while adding a previous run's
    # pending videos. If it happens again while re-adding them, they must still be
    # persisted (and logged) rather than silently left untracked.
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")

    saved_pending = [{"id": "v_pending", "title": "T", "channel": "C"}]
    mocker.patch("auto_watch_later.load_pending_videos", return_value=saved_pending)
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.add_to_watch_later",
        side_effect=auto_watch_later.QuotaExceededException(),
    )

    mock_save_pending = mocker.patch("auto_watch_later.save_pending_videos")

    auto_watch_later.main()

    mock_save_pending.assert_called_once_with(saved_pending)


def test_main_ignores_stale_complete_scan_progress(mocker):
    # A scan_progress.json left over from before this fix (or from a run where only
    # the add-to-playlist step failed) can claim the scan already covers every
    # channel. main() must detect that, discard it, and clear the file — instead of
    # passing it through as a valid resume point and skipping the scan entirely.
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="time")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch(
        "auto_watch_later.load_scan_progress",
        return_value={"last_channel_index": 1, "shorts_cache": ["s1"]},
    )
    mock_clear_scan = mocker.patch("auto_watch_later.clear_scan_progress")
    mock_scan = mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=([], {"last_channel_index": 1, "shorts_cache": ["s1"]}),
    )
    mocker.patch("auto_watch_later.save_check_time")
    mocker.patch("auto_watch_later.clear_pending_videos")

    auto_watch_later.main()

    mock_clear_scan.assert_called()
    # The stale progress must not be forwarded as a resume point.
    assert mock_scan.call_args.kwargs["resume_progress"] is None


def test_scan_channels_with_short_playlist_filter(mock_youtube_client, mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    monkeypatch.setattr(auto_watch_later, "INCLUDE_TEASERS", False)
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])

    vids, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["UC123"], "2026-01-01T00:00:00+00:00"
    )
    assert vids == []
    assert state["last_channel_index"] == 1


def test_load_playlist_id_cache_invalid_json(mocker):
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("builtins.open", mock_open(read_data="{invalid-json"))
    cache = auto_watch_later._load_playlist_id_cache()
    assert cache == {}


def test_add_videos_to_playlists_with_shorts_playlist(mock_youtube_client, mocker):
    videos = [
        {"id": "v_short", "title": "Short", "channel": "C", "is_short": True},
        {"id": "v_main", "title": "Normal", "channel": "C"},
    ]
    mock_add = mocker.patch("auto_watch_later.add_to_watch_later", side_effect=[(1, []), (1, [])])

    remaining = auto_watch_later.add_videos_to_playlists(
        mock_youtube_client, videos, "PL_MAIN", "PL_SHORTS"
    )
    assert remaining == []
    assert mock_add.call_count == 2
    mock_add.assert_any_call(
        mock_youtube_client,
        [{"id": "v_main", "title": "Normal", "channel": "C"}],
        "PL_MAIN",
    )
    mock_add.assert_any_call(
        mock_youtube_client,
        [{"id": "v_short", "title": "Short", "channel": "C", "is_short": True}],
        "PL_SHORTS",
    )


def test_main_short_playlist_enabled(mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mock_get_info = mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL_MAIN", "title": "Automated Watch Later", "description": ""},
    )
    mock_get_pl = mocker.patch("auto_watch_later.get_playlist_id", return_value="PL_SHORTS")
    mocker.patch("auto_watch_later.get_subscriptions", return_value=[])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="2026-01-01T00:00:00Z")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch("auto_watch_later.save_check_time")

    auto_watch_later.main()

    mock_get_info.assert_called_once_with(mocker.ANY)
    mock_get_pl.assert_called_once_with(mocker.ANY, "Automated Watch Later Shorts")


def test_resolve_playlists(mock_youtube_client, mocker, monkeypatch):
    main_info = {"id": "PL_MAIN", "title": "Automated Watch Later", "description": ""}
    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", False)
    mocker.patch("auto_watch_later.get_playlist_info", return_value=main_info)
    pl, shorts = auto_watch_later._resolve_playlists(mock_youtube_client)
    assert pl == main_info
    assert shorts is None

    monkeypatch.setattr(auto_watch_later, "SHORT_PLAYLIST", True)
    mocker.patch("auto_watch_later.get_playlist_id", return_value="PL_SHORTS")
    pl, shorts = auto_watch_later._resolve_playlists(mock_youtube_client)
    assert pl == main_info
    assert shorts == "PL_SHORTS"


def test_resume_pending_videos(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.add_videos_to_playlists", return_value=[])
    mock_clear = mocker.patch("auto_watch_later.clear_pending_videos")
    remaining = auto_watch_later._resume_pending_videos(
        mock_youtube_client, [{"id": "v1"}], "PL_MAIN", None
    )
    assert remaining == []
    mock_clear.assert_called_once()

    mocker.patch("auto_watch_later.add_videos_to_playlists", return_value=[{"id": "v1"}])
    mock_clear.reset_mock()
    remaining = auto_watch_later._resume_pending_videos(
        mock_youtube_client, [{"id": "v1"}], "PL_MAIN", None
    )
    assert remaining == [{"id": "v1"}]
    mock_clear.assert_not_called()


def test_validate_scan_progress(mocker):
    mock_clear = mocker.patch("auto_watch_later.clear_scan_progress")
    assert auto_watch_later._validate_scan_progress(None, 5) is None
    mock_clear.assert_not_called()

    progress = {"last_channel_index": 2}
    assert auto_watch_later._validate_scan_progress(progress, 5) == progress
    mock_clear.assert_not_called()

    progress_full = {"last_channel_index": 5}
    assert auto_watch_later._validate_scan_progress(progress_full, 5) is None
    mock_clear.assert_called_once()


def test_process_new_videos(mock_youtube_client, mocker):
    mock_add = mocker.patch("auto_watch_later.add_videos_to_playlists", return_value=[])
    assert auto_watch_later._process_new_videos(mock_youtube_client, [], "PL_MAIN", None) == []
    mock_add.assert_not_called()

    videos = [{"id": "v1", "title": "Test", "channel": "Ch"}]
    remaining = auto_watch_later._process_new_videos(mock_youtube_client, videos, "PL_MAIN", None)
    assert remaining == []
    mock_add.assert_called_once_with(mock_youtube_client, videos, "PL_MAIN", None)


def test_handle_quota_exceeded(mocker):
    mock_save_pending = mocker.patch("auto_watch_later.save_pending_videos")
    mock_save_scan = mocker.patch("auto_watch_later.save_scan_progress")

    # Both pending videos and incomplete scan
    scan_state = {"last_channel_index": 1, "shorts_cache": ["s1"]}
    pending = [{"id": "v1"}]
    auto_watch_later._handle_quota_exceeded(pending, scan_state, 3)
    mock_save_pending.assert_called_once_with(pending)
    mock_save_scan.assert_called_once_with(1, ["s1"], None)

    # No pending videos, scan complete
    mock_save_pending.reset_mock()
    mock_save_scan.reset_mock()
    auto_watch_later._handle_quota_exceeded([], {"last_channel_index": 3, "shorts_cache": []}, 3)
    mock_save_pending.assert_not_called()
    mock_save_scan.assert_not_called()


def test_save_check_time_uses_given_time(mock_youtube_client):
    saved = auto_watch_later.save_check_time(
        mock_youtube_client,
        "PL123",
        "Automated Watch Later",
        "Auto playlist\nLast checked: 2026-12-04T17:00:00Z",
        "2026-12-05T17:00:17Z",
    )

    assert saved == "2026-12-05T17:00:17Z"
    mock_youtube_client.playlists().update.assert_called_once_with(
        part="snippet",
        body={
            "id": "PL123",
            "snippet": {
                "title": "Automated Watch Later",
                "description": "Auto playlist\nLast checked: 2026-12-05T17:00:17Z",
            },
        },
    )


def test_save_scan_progress_keeps_scan_start(mocker):
    mock_open_func = mock_open()
    mocker.patch("builtins.open", mock_open_func)
    mocker.patch("os.replace")
    mock_dump = mocker.patch("json.dump")

    auto_watch_later.save_scan_progress(3, {"s2"}, "2026-12-05T17:00:17Z")

    data = mock_dump.call_args.args[0]
    assert data["scan_started_at"] == "2026-12-05T17:00:17Z"


def test_fresh_scan_records_its_start_time(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])
    mocker.patch("auto_watch_later._utc_now_iso", return_value="2026-12-05T17:00:17Z")

    _, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["c1"], "2026-12-04T17:00:00Z"
    )

    assert state["scan_started_at"] == "2026-12-05T17:00:17Z"


def test_resumed_scan_keeps_original_start_time(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])
    resume = {
        "last_channel_index": 1,
        "shorts_cache": [],
        "scan_started_at": "2026-12-04T17:00:00Z",
    }

    _, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["c1", "c2"], "2026-12-03T17:00:00Z", resume_progress=resume
    )

    assert state["scan_started_at"] == "2026-12-04T17:00:00Z"


def test_resumed_scan_without_start_time_falls_back_to_last_check(mock_youtube_client, mocker):
    # Progress file written by an older version: no scan_started_at. The previous
    # check time is the only value that cannot leave a gap.
    mocker.patch("auto_watch_later.get_channel_videos", return_value=[])
    resume = {"last_channel_index": 1, "shorts_cache": []}

    _, state = auto_watch_later.get_new_videos_with_shorts_filtering(
        mock_youtube_client, ["c1", "c2"], "2026-12-03T17:00:00Z", resume_progress=resume
    )

    assert state["scan_started_at"] == "2026-12-03T17:00:00Z"


def test_main_saves_scan_start_as_last_check_time(mocker):
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mock_youtube = MagicMock()
    mocker.patch("auto_watch_later.get_authenticated_service", return_value=mock_youtube)
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={
            "id": "PL123",
            "title": "Automated Watch Later",
            "description": "Last checked: 2026-12-04T17:05:26Z",
        },
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="2026-12-04T17:05:26Z")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(
            [],
            {
                "last_channel_index": 1,
                "shorts_cache": set(),
                "scan_started_at": "2026-12-05T17:00:17Z",
            },
        ),
    )
    mock_save_time = mocker.patch(
        "auto_watch_later.save_check_time", return_value="2026-12-05T17:00:17Z"
    )

    auto_watch_later.main()

    mock_save_time.assert_called_once_with(
        mock_youtube,
        "PL123",
        "Automated Watch Later",
        "Last checked: 2026-12-04T17:05:26Z",
        "2026-12-05T17:00:17Z",
    )


def test_quota_counts_failed_requests(mock_youtube_client, mocker):
    # A 404 on a channel's Shorts playlist still costs quota and must be counted.
    tracker = auto_watch_later.QuotaTracker()
    mocker.patch.object(auto_watch_later, "quota", tracker)
    mock_request = MagicMock()
    mock_request.execute.side_effect = Exception("playlistNotFound: not found")

    result = auto_watch_later.fetch_playlist_page(
        mock_youtube_client, mock_request, datetime.datetime.now(datetime.UTC), set(), 20
    )

    assert result is None
    assert tracker.total == 1


def test_quota_counts_cached_playlist_validation(mock_youtube_client, mocker):
    tracker = auto_watch_later.QuotaTracker()
    mocker.patch.object(auto_watch_later, "quota", tracker)
    mocker.patch("os.path.exists", return_value=True)
    mocker.patch("builtins.open", mock_open(read_data='{"Automated Watch Later": "PL_CACHED"}'))
    mock_youtube_client.playlists().list().execute.return_value = {"items": [{"id": "PL_CACHED"}]}

    assert auto_watch_later.get_playlist_id(mock_youtube_client) == "PL_CACHED"
    assert tracker.total == 1


def test_add_videos_to_playlists_logs_total(mock_youtube_client, mocker):
    videos = [
        {"id": "v_short", "title": "Short", "channel": "C", "is_short": True},
        {"id": "v_main", "title": "Normal", "channel": "C"},
    ]
    mocker.patch("auto_watch_later.add_to_watch_later", side_effect=[(2, []), (3, [])])
    mock_log = mocker.patch("auto_watch_later.log_print")

    auto_watch_later.add_videos_to_playlists(mock_youtube_client, videos, "PL_MAIN", "PL_SHORTS")

    mock_log.assert_any_call(
        "\nTotal added: 5 videos (2 to the main playlist, 3 to the Shorts playlist)."
    )


def test_fetch_playlist_items(mock_youtube_client):
    mock_req = MagicMock()
    mock_youtube_client.playlistItems().list.return_value = mock_req
    mock_req.execute.side_effect = [
        {"items": [{"id": "item1", "contentDetails": {"videoId": "v1"}}]},
        {"items": [{"id": "item2", "contentDetails": {"videoId": "v2"}}]},
    ]
    mock_youtube_client.playlistItems().list_next.side_effect = [mock_req, None]

    items = auto_watch_later.fetch_playlist_items(mock_youtube_client, "PL123")
    assert items == [("item1", "v1"), ("item2", "v2")]


def test_fetch_playlist_items_errors(mock_youtube_client):
    mock_youtube_client.playlistItems().list().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.fetch_playlist_items(mock_youtube_client, "PL123")

    mock_youtube_client.playlistItems().list().execute.side_effect = Exception("network error")
    assert auto_watch_later.fetch_playlist_items(mock_youtube_client, "PL123") == []


def test_clear_playlist_deletes_old_and_keeps_overlapping(mock_youtube_client, mocker):
    tracker = auto_watch_later.QuotaTracker()
    mocker.patch.object(auto_watch_later, "quota", tracker)
    # v_keep appears twice: one copy is kept, duplicate copy + old video are deleted
    mocker.patch(
        "auto_watch_later.fetch_playlist_items",
        return_value=[
            ("item_old", "v_old"),
            ("item_keep_1", "v_keep"),
            ("item_keep_dup", "v_keep"),
        ],
    )

    deleted = auto_watch_later.clear_playlist(
        mock_youtube_client, "PL123", keep_video_ids={"v_keep"}
    )

    assert deleted == 2
    assert tracker.total == 100
    assert mock_youtube_client.playlistItems().delete.call_count == 2
    mock_youtube_client.playlistItems().delete.assert_any_call(id="item_old")
    mock_youtube_client.playlistItems().delete.assert_any_call(id="item_keep_dup")


def test_clear_playlist_empty_and_all_overlapping(mock_youtube_client, mocker):
    mocker.patch("auto_watch_later.fetch_playlist_items", return_value=[])
    assert auto_watch_later.clear_playlist(mock_youtube_client, "PL123") == 0

    mocker.patch("auto_watch_later.fetch_playlist_items", return_value=[("item1", "v1")])
    assert auto_watch_later.clear_playlist(mock_youtube_client, "PL123", keep_video_ids={"v1"}) == 0
    mock_youtube_client.playlistItems().delete.assert_not_called()


def test_clear_playlist_errors(mock_youtube_client, mocker):
    mocker.patch(
        "auto_watch_later.fetch_playlist_items",
        return_value=[("item1", "v1"), ("item2", "v2")],
    )

    # Quota error raises QuotaExceededException
    mock_youtube_client.playlistItems().delete().execute.side_effect = Exception("quotaExceeded")
    with pytest.raises(auto_watch_later.QuotaExceededException):
        auto_watch_later.clear_playlist(mock_youtube_client, "PL123")

    # notFound and generic errors are skipped without crashing
    mock_youtube_client.playlistItems().delete().execute.side_effect = [
        Exception("playlistItemNotFound: not found"),
        Exception("temporary server error"),
    ]
    deleted = auto_watch_later.clear_playlist(mock_youtube_client, "PL123")
    assert deleted == 0


def test_clear_playlists_for_new_videos(mock_youtube_client, mocker):
    mock_clear = mocker.patch("auto_watch_later.clear_playlist", return_value=0)
    videos = [
        {"id": "v_main", "title": "Main", "channel": "C"},
        {"id": "v_short", "title": "Short", "channel": "C", "is_short": True},
    ]

    # Single playlist mode keeps all new videos
    auto_watch_later.clear_playlists_for_new_videos(mock_youtube_client, videos, "PL_MAIN", None)
    mock_clear.assert_called_once_with(
        mock_youtube_client, "PL_MAIN", keep_video_ids={"v_main", "v_short"}
    )

    # Dedicated Shorts playlist splits keep sets
    mock_clear.reset_mock()
    auto_watch_later.clear_playlists_for_new_videos(
        mock_youtube_client, videos, "PL_MAIN", "PL_SHORTS"
    )
    assert mock_clear.call_count == 2
    mock_clear.assert_any_call(mock_youtube_client, "PL_MAIN", keep_video_ids={"v_main"})
    mock_clear.assert_any_call(mock_youtube_client, "PL_SHORTS", keep_video_ids={"v_short"})


def test_main_clears_playlist_on_fresh_run(mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "CLEAR_PLAYLIST", True)
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mock_youtube = MagicMock()
    mocker.patch("auto_watch_later.get_authenticated_service", return_value=mock_youtube)
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="2026-12-25T17:31:02Z")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    new_vids = [{"id": "v1", "title": "T", "channel": "C"}]
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(new_vids, {"last_channel_index": 1, "shorts_cache": set()}),
    )
    mock_clear = mocker.patch("auto_watch_later.clear_playlists_for_new_videos")
    mock_add = mocker.patch("auto_watch_later.add_videos_to_playlists", return_value=[])
    mock_save = mocker.patch("auto_watch_later.save_check_time")

    auto_watch_later.main()

    mock_clear.assert_called_once_with(mock_youtube, new_vids, "PL123", None)
    mock_add.assert_called_once()
    mock_save.assert_called_once()


def test_main_skips_clear_when_resuming(mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "CLEAR_PLAYLIST", True)
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="2026-12-25T17:31:02Z")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[{"id": "v_pending"}])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch("auto_watch_later.add_videos_to_playlists", return_value=[])
    mocker.patch("auto_watch_later.clear_pending_videos")
    mocker.patch("auto_watch_later.clear_scan_progress")
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=([], {"last_channel_index": 1, "shorts_cache": set()}),
    )
    mock_clear = mocker.patch("auto_watch_later.clear_playlists_for_new_videos")
    mocker.patch("auto_watch_later.save_check_time")

    auto_watch_later.main()

    mock_clear.assert_not_called()


def test_main_quota_exceeded_during_clear_does_not_save_pending_or_update_time(mocker, monkeypatch):
    monkeypatch.setattr(auto_watch_later, "CLEAR_PLAYLIST", True)
    mocker.patch("auto_watch_later.setup_logging")
    mocker.patch("auto_watch_later.cleanup_logging")
    mocker.patch("auto_watch_later.get_authenticated_service")
    mocker.patch("auto_watch_later.check_quota_usage", return_value=True)
    mocker.patch(
        "auto_watch_later.get_playlist_info",
        return_value={"id": "PL123", "title": "Automated Watch Later", "description": ""},
    )
    mocker.patch("auto_watch_later.get_subscriptions", return_value=["c1"])
    mocker.patch("auto_watch_later.get_last_check_time", return_value="2026-12-25T17:31:02Z")
    mocker.patch("auto_watch_later.load_pending_videos", return_value=[])
    mocker.patch("auto_watch_later.load_scan_progress", return_value=None)
    mocker.patch(
        "auto_watch_later.get_new_videos_with_shorts_filtering",
        return_value=(
            [{"id": "v1", "title": "T", "channel": "C"}],
            {"last_channel_index": 1, "shorts_cache": set()},
        ),
    )
    mocker.patch(
        "auto_watch_later.clear_playlists_for_new_videos",
        side_effect=auto_watch_later.QuotaExceededException(),
    )
    mock_save_pending = mocker.patch("auto_watch_later.save_pending_videos")
    mock_save_scan = mocker.patch("auto_watch_later.save_scan_progress")
    mock_save_time = mocker.patch("auto_watch_later.save_check_time")

    auto_watch_later.main()

    mock_save_pending.assert_not_called()
    mock_save_scan.assert_not_called()
    mock_save_time.assert_not_called()
