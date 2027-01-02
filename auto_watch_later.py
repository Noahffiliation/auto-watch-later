#!/usr/bin/env python3
"""
YouTube Subscription Auto-Adder with Logging

This script automatically finds new videos from your YouTube subscriptions
and adds them to a custom "Automated Watch Later" playlist.

Requirements:
- Python 3.6+
- google-api-python-client
- google-auth-oauthlib
- google-auth-httplib2

Setup (two modes):

  Mode 1 - Desktop/PC (browser available):
    1. Create a project in Google Cloud Console (https://console.cloud.google.com/)
    2. Enable YouTube Data API v3
    3. Create OAuth 2.0 credentials (Desktop application)
    4. Download the JSON file, rename it to 'client_secrets.json' and place it next to this script
    5. Install dependencies: uv sync
    6. Run the script — a browser window will open automatically for authentication

  Mode 2 - Headless/Docker/Server (no browser):
    1. Create a project in Google Cloud Console (https://console.cloud.google.com/)
    2. Enable YouTube Data API v3
    3. Create OAuth 2.0 credentials (TVs and Limited Input devices)
    4. Set environment variables: YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET
       (or place client_secrets.json next to the script as a fallback)
    5. Install dependencies: uv sync
    6. Run the script — it will display a short URL and code to validate from any device

The script detects automatically which mode to use based on browser availability.
"""

import datetime
import os
import pickle
import re
import sys
import time
from typing import ClassVar

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# If modifying these SCOPES, delete the file token.pickle.
# Note: youtube.force-ssl is intentionally omitted — it is incompatible with the
# Device Flow (headless/Docker mode) and redundant since the API uses HTTPS by default.
SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/youtube",
]

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105
GOOGLE_DEVICE_CODE_URI = "https://oauth2.googleapis.com/device/code"

# Playlist description defaults and timestamp marker
DEFAULT_PLAYLIST_NAME = "Automated Watch Later"
DEFAULT_PLAYLIST_DESCRIPTION = "Automatically updated playlist with new videos from subscriptions."
UTC_OFFSET = "+00:00"
LAST_CHECK_MARKER = "Last checked:"
LAST_CHECK_PATTERN = re.compile(
    r"Last checked:\s*(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))"
)

# ---------------------------------------------------------------------------
# Content filter & playlist settings — controlled via environment variables
#
# INCLUDE_SHORTS=true/false        Include YouTube Shorts  (default: false)
# INCLUDE_TEASERS=true/false       Include teasers/trailers by title keyword (default: false)
# SHORT_PLAYLIST=true/false        Route Shorts to a dedicated "Automated Watch Later Shorts"
#                                  playlist. Takes precedence over INCLUDE_SHORTS: when true,
#                                  Shorts are always collected and added to the dedicated
#                                  playlist regardless of INCLUDE_SHORTS. (default: false)
# EXCLUDE_SHORTS_CHANNELS=a,b,c    Comma-separated channels (IDs like UC... and/or exact channel
#                                  names, case-insensitive) whose Shorts are ignored instead of
#                                  being added to the dedicated Shorts playlist. Only used when
#                                  SHORT_PLAYLIST=true; their regular videos are still added to
#                                  the main playlist. (default: none)
# CLEAR_PLAYLIST=true/false        Remove existing videos from the playlist(s) before adding
#                                  new ones on a fresh run, so you can keep a single playlist
#                                  for timekeeping without deleting it in YouTube. (default: false)
# LAST_CHECK_TIME=<ISO 8601 UTC>   Optional one-off override for the cutoff timestamp
#                                  (e.g. 2026-12-25T17:31:02Z). When omitted, the timestamp is
#                                  read from the main playlist's description.
#
# Examples (docker-compose.yml):
#   environment:
#     - INCLUDE_SHORTS=true
#     - INCLUDE_TEASERS=true
#     - SHORT_PLAYLIST=true
#     - EXCLUDE_SHORTS_CHANNELS=UCxxxxxxxxxxxxxxxxxxxxxx,Some Channel Name
#     - CLEAR_PLAYLIST=true
# ---------------------------------------------------------------------------


def _env_bool(name, default):
    """Read a boolean environment variable. Accepts 'true'/'false' (case-insensitive)."""
    val = os.environ.get(name, "").strip().lower()
    if val == "true":
        return True
    if val == "false":
        return False
    return default


def _env_list(name):
    """Read a comma-separated environment variable as a set of lowercase, trimmed entries."""
    raw = os.environ.get(name, "")
    return frozenset(item.strip().lower() for item in raw.split(",") if item.strip())


INCLUDE_SHORTS = _env_bool("INCLUDE_SHORTS", default=False)
INCLUDE_TEASERS = _env_bool("INCLUDE_TEASERS", default=False)
SHORT_PLAYLIST = _env_bool("SHORT_PLAYLIST", default=False)
EXCLUDE_SHORTS_CHANNELS = _env_list("EXCLUDE_SHORTS_CHANNELS")
CLEAR_PLAYLIST = _env_bool("CLEAR_PLAYLIST", default=False)

# File to cache subscribed channel IDs
SUBSCRIPTIONS_CACHE_FILE = "subscriptions_cache.json"

# How many hours before refreshing the subscriptions cache
SUBSCRIPTIONS_CACHE_TTL_HOURS = 24

# File to persist videos discovered but not yet added to the playlist
PENDING_VIDEOS_FILE = "pending_videos.json"

# File to persist scan progress (last channel index + partial shorts cache)
SCAN_PROGRESS_FILE = "scan_progress.json"

# File to cache playlist IDs (JSON object keyed by playlist name)
PLAYLIST_ID_CACHE_FILE = "playlists_id.txt"

# API Endpoint Constants
ENDPOINT_PLAYLIST_ITEMS_LIST = "playlistItems.list"
ENDPOINT_PLAYLIST_ITEMS_DELETE = "playlistItems.delete"
ENDPOINT_PLAYLISTS_LIST = "playlists.list"
ENDPOINT_PLAYLISTS_UPDATE = "playlists.update"

# Global log file handle
log_file = None


class QuotaTracker:
    """
    Tracks YouTube Data API v3 quota consumption during a run.

    Google does not expose a real-time quota endpoint, so this class
    counts units locally based on known costs per endpoint.
    The reported total reflects only what this script consumed — other
    apps on the same Google Cloud project may have used additional quota.

    Each call is recorded just before the request is sent, so requests that
    fail (e.g. 404 playlistNotFound on a channel without Shorts) are counted
    too: YouTube charges at least one unit for every request, valid or not.
    A failed insert is counted at its full cost, so the total may slightly
    over-estimate the real consumption, never under-estimate it.

    Quota resets daily at midnight Pacific Time.
    Daily limit: 10,000 units.
    """

    COSTS: ClassVar[dict[str, int]] = {
        "subscriptions.list": 1,
        "activities.list": 1,
        ENDPOINT_PLAYLIST_ITEMS_LIST: 1,
        "playlistItems.insert": 50,
        ENDPOINT_PLAYLIST_ITEMS_DELETE: 50,
        ENDPOINT_PLAYLISTS_LIST: 1,
        "playlists.insert": 50,
        ENDPOINT_PLAYLISTS_UPDATE: 50,
        "channels.list": 1,
        "search.list": 100,
    }
    DAILY_LIMIT = 10_000

    def __init__(self):
        self._total = 0
        self._calls = {}

    def track(self, endpoint):
        """Record one call to the given endpoint."""
        cost = self.COSTS.get(endpoint, 1)
        self._total += cost
        self._calls[endpoint] = self._calls.get(endpoint, 0) + 1

    @property
    def total(self):
        return self._total

    def report(self):
        """Log a summary of quota consumed during this run."""
        log_print("\n=== API Quota consumed ===")
        for ep, count in sorted(self._calls.items(), key=lambda x: -x[1] * self.COSTS.get(x[0], 1)):
            unit = self.COSTS.get(ep, 1)
            total_cost = count * unit
            log_print(f"  {ep}: {count}× ({unit} unit/call) = {total_cost} units")
        pct = round(self._total / self.DAILY_LIMIT * 100, 1)
        log_print(f"  Total: {self._total} / {self.DAILY_LIMIT} units ({pct}% of daily quota)")
        if self._total > self.DAILY_LIMIT * 0.8:
            log_print("  WARNING: more than 80% of the daily quota consumed.")
        log_print("")


quota = QuotaTracker()


class QuotaExceededException(Exception):
    """Raised when the YouTube API quota is exceeded."""


def setup_logging():
    """Setup logging to file in log folder."""
    global log_file

    # Create log folder if it doesn't exist
    log_folder = "logs"
    if not os.path.exists(log_folder):
        os.makedirs(log_folder)

    # Create log filename with current date and time
    current_time = datetime.datetime.now()
    log_filename = current_time.strftime("%Y-%m-%d_%H-%M-%S.txt")
    log_path = os.path.join(log_folder, log_filename)

    # Open log file for writing (closed in cleanup_logging)
    log_file = open(log_path, "w", encoding="utf-8")  # noqa: SIM115

    # Write header to log file
    log_file.write(f"YouTube Auto-Adder Log - {current_time.strftime('%Y-%m-%d %H:%M:%S')}\n")
    log_file.write("=" * 50 + "\n\n")
    log_file.flush()

    return log_path


def log_print(message):
    """Print message to console and write to log file."""
    print(message)
    if log_file:
        log_file.write(message + "\n")
        log_file.flush()


def cleanup_logging():
    """Close log file."""
    if log_file:
        log_file.close()


def load_credentials(token_file):
    """Load credentials from token file if it exists."""
    if os.path.exists(token_file):
        log_print("Loading saved credentials...")
        with open(token_file, "rb") as token:
            return pickle.load(token)  # noqa: S301
    return None


def handle_refresh_error(token_file):
    """Handle token refresh error by removing the invalid token file."""
    if os.path.exists(token_file):
        os.remove(token_file)
        log_print("Deleted invalid token file.")


def _has_browser():
    """Detect whether a runnable browser is available on this system."""
    import webbrowser

    try:
        webbrowser.get()
        return True
    except webbrowser.Error:
        return False


def _get_client_credentials():
    """
    Retrieve client_id and client_secret from environment variables or client_secrets.json.

    Priority:
      1. YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET environment variables
      2. client_secrets.json file in the current directory

    Returns:
        Tuple (client_id, client_secret)
    """
    client_id = os.environ.get("YOUTUBE_CLIENT_ID")
    client_secret = os.environ.get("YOUTUBE_CLIENT_SECRET")

    if client_id and client_secret:
        log_print("Using OAuth credentials from environment variables.")
        return client_id, client_secret

    if os.path.exists("client_secrets.json"):
        import json

        log_print("Using OAuth credentials from client_secrets.json.")
        with open("client_secrets.json") as f:
            secrets = json.load(f)
        cfg = secrets.get("installed") or secrets.get("web")
        if not cfg:
            log_print("ERROR: client_secrets.json format not recognized.")
            sys.exit(1)
        return cfg["client_id"], cfg["client_secret"]

    log_print("ERROR: No OAuth credentials found.")
    log_print("Provide YOUTUBE_CLIENT_ID and YOUTUBE_CLIENT_SECRET environment variables,")
    log_print("or place a client_secrets.json file in the working directory.")
    sys.exit(1)


def _get_credentials_browser_flow(client_id, client_secret):
    """Authenticate via browser (Desktop/PC mode).

    Opens a local browser window and handles the OAuth redirect automatically.
    """
    config = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": GOOGLE_AUTH_URI,
            "token_uri": GOOGLE_TOKEN_URI,
            "redirect_uris": ["http://localhost"],
        }
    }
    flow = InstalledAppFlow.from_client_config(config, SCOPES)
    return flow.run_local_server(port=0)


def _get_credentials_device_flow(client_id, client_secret):
    """Authenticate via Device Flow (headless/Docker/server mode).

    Displays a short URL and user code — validate from any device, no interaction needed here.
    """
    import json
    import urllib.error
    import urllib.parse
    import urllib.request

    # Step 1: Request device code and user code
    data = urllib.parse.urlencode({"client_id": client_id, "scope": " ".join(SCOPES)}).encode()
    req = urllib.request.Request(GOOGLE_DEVICE_CODE_URI, data=data)
    response = json.loads(urllib.request.urlopen(req).read())  # noqa: S310

    device_code = response["device_code"]
    interval = response.get("interval", 5)

    log_print("\n=== AUTHENTIFICATION REQUISE ===")
    log_print(f"1. Va sur : {response['verification_url']}")
    log_print(f"2. Entre le code : {response['user_code']}")
    log_print("En attente de la validation...\n")

    # Step 2: Poll until the user completes authentication
    while True:
        time.sleep(interval)
        poll_data = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "client_secret": client_secret,
                "device_code": device_code,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            }
        ).encode()

        try:
            poll_req = urllib.request.Request(GOOGLE_TOKEN_URI, data=poll_data)
            token_response = json.loads(urllib.request.urlopen(poll_req).read())  # noqa: S310

            from google.oauth2.credentials import Credentials

            log_print("Authentification réussie.")
            return Credentials(
                token=token_response["access_token"],
                refresh_token=token_response.get("refresh_token"),
                token_uri=GOOGLE_TOKEN_URI,
                client_id=client_id,
                client_secret=client_secret,
                scopes=SCOPES,
            )
        except urllib.error.HTTPError as e:
            error = json.loads(e.read())
            if error.get("error") == "authorization_pending":
                continue
            elif error.get("error") == "slow_down":
                interval += 5
                continue
            else:
                log_print(f"Erreur d'authentification : {error}")
                sys.exit(1)


def get_new_credentials():
    """
    Get new OAuth credentials using the appropriate flow:
    - Browser flow if a browser is available (Desktop/PC)
    - Device flow if running headless (Docker/server)

    Credentials source (in priority order):
    1. YOUTUBE_CLIENT_ID / YOUTUBE_CLIENT_SECRET environment variables
    2. client_secrets.json file in the current directory
    """
    client_id, client_secret = _get_client_credentials()

    if _has_browser():
        log_print("Browser detected — using browser-based authentication flow.")
        return _get_credentials_browser_flow(client_id, client_secret)
    else:
        log_print("No browser detected — using Device Flow (headless mode).")
        return _get_credentials_device_flow(client_id, client_secret)


def save_credentials(credentials, token_file):
    """Save credentials to token file."""
    with open(token_file, "wb") as token:
        pickle.dump(credentials, token)
        log_print("Saved new credentials.")


def get_authenticated_service():
    """Get authenticated YouTube API service."""
    token_file = "token.pickle"  # noqa: S105
    credentials = load_credentials(token_file)

    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            log_print("Refreshing credentials...")
            try:
                credentials.refresh(Request())
            except RefreshError as e:
                log_print(f"Token refresh failed: {e}")
                log_print("The stored token has expired or been revoked.")
                log_print("Deleting the token file and requesting new authentication...")
                credentials = handle_refresh_error(token_file)

        if not credentials or not credentials.valid:
            log_print("Getting new credentials...")
            credentials = get_new_credentials()
            save_credentials(credentials, token_file)

    return build("youtube", "v3", credentials=credentials)


def load_subscriptions_cache():
    """
    Load subscriptions from local cache if it exists and is still fresh.

    Returns:
        List of channel IDs if cache is valid, None otherwise.
    """
    import json

    if not os.path.exists(SUBSCRIPTIONS_CACHE_FILE):
        return None

    try:
        with open(SUBSCRIPTIONS_CACHE_FILE) as f:
            cache = json.load(f)

        cached_at = datetime.datetime.fromisoformat(cache["cached_at"])
        age_hours = (datetime.datetime.now(datetime.UTC) - cached_at).total_seconds() / 3600

        if age_hours < SUBSCRIPTIONS_CACHE_TTL_HOURS:
            channel_ids = cache["channel_ids"]
            log_print(
                f"Using cached subscriptions ({len(channel_ids)} channels, "
                f"cached {age_hours:.1f}h ago, refresh in {SUBSCRIPTIONS_CACHE_TTL_HOURS - age_hours:.1f}h)."
            )
            return channel_ids
        else:
            log_print(f"Subscriptions cache expired ({age_hours:.1f}h old). Refreshing...")
            return None

    except Exception as e:
        log_print(f"Could not read subscriptions cache: {e}. Fetching from API...")
        return None


def save_subscriptions_cache(channel_ids):
    """Save channel IDs to local cache with a timestamp."""
    import json

    cache = {
        "cached_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "channel_ids": channel_ids,
    }
    with open(SUBSCRIPTIONS_CACHE_FILE, "w") as f:
        json.dump(cache, f)
    log_print(f"Subscriptions cache saved ({len(channel_ids)} channels).")


def fetch_subscriptions_from_api(youtube):
    """Fetch all subscribed channel IDs from the YouTube API."""
    log_print("Fetching subscriptions from YouTube API...")

    channel_ids = []
    request = youtube.subscriptions().list(part="snippet", mine=True, maxResults=50)

    while request:
        quota.track("subscriptions.list")
        response = request.execute()
        for item in response["items"]:
            channel_ids.append(item["snippet"]["resourceId"]["channelId"])
        request = youtube.subscriptions().list_next(request, response)

    log_print(f"Found {len(channel_ids)} subscriptions.")
    return channel_ids


def get_subscriptions(youtube, force_refresh=False):
    """
    Get list of subscribed channel IDs, using a local cache when possible.

    The cache is stored in SUBSCRIPTIONS_CACHE_FILE and refreshed automatically
    after SUBSCRIPTIONS_CACHE_TTL_HOURS hours, or immediately if force_refresh=True.

    Args:
        youtube: Authenticated YouTube API client
        force_refresh: If True, bypass cache and fetch from API

    Returns:
        List of channel IDs
    """
    if not force_refresh:
        cached = load_subscriptions_cache()
        if cached is not None:
            return cached

    channel_ids = fetch_subscriptions_from_api(youtube)
    save_subscriptions_cache(channel_ids)
    return channel_ids


def extract_last_check_time(description):
    """Extract and validate the ISO 8601 timestamp from a playlist description."""
    if not description:
        return None

    match = LAST_CHECK_PATTERN.search(description)
    if not match:
        return None

    timestamp = match.group(1)
    try:
        datetime.datetime.fromisoformat(timestamp.replace("Z", UTC_OFFSET))
    except ValueError:
        log_print(f"Ignoring invalid timestamp in playlist description: {timestamp}")
        return None
    return timestamp


def build_playlist_description(existing_description, check_time):
    """Return a playlist description with the Last checked marker updated or appended."""
    marker_line = f"{LAST_CHECK_MARKER} {check_time}"
    if existing_description and LAST_CHECK_PATTERN.search(existing_description):
        return LAST_CHECK_PATTERN.sub(lambda _: marker_line, existing_description, count=1)

    base = (existing_description or "").strip() or DEFAULT_PLAYLIST_DESCRIPTION
    return f"{base}\n{marker_line}"


def get_last_check_time(playlist_description=None):
    """
    Get the timestamp of the last time we checked for new videos.

    Priority:
      1. LAST_CHECK_TIME environment variable (manual override / backfill)
      2. 'Last checked: <ISO 8601>' marker in the main playlist's description
      3. Default to 1 day ago (UTC)
    """
    env_override = os.environ.get("LAST_CHECK_TIME", "").strip()
    if env_override:
        log_print(f"Using LAST_CHECK_TIME override from environment: {env_override}")
        return env_override

    description_ts = extract_last_check_time(playlist_description)
    if description_ts:
        log_print(f"Loaded last check time from playlist description: {description_ts}")
        return description_ts

    # Default to 1 day ago if no last check time is recorded yet
    one_day_ago = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=1)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    log_print(f"No last check time found in playlist description; defaulting to {one_day_ago}")
    return one_day_ago


def _utc_now_iso():
    """Return the current UTC time as an ISO 8601 string, truncated to the second."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def save_check_time(youtube, playlist_id, playlist_title, existing_description="", check_time=None):
    """
    Persist the last check time inside the main playlist's description.

    Args:
        youtube: Authenticated YouTube API client
        playlist_id: Target playlist ID whose description stores the timestamp
        playlist_title: Current playlist title (required by YouTube playlists.update)
        existing_description: Current playlist description text to preserve
        check_time: ISO 8601 timestamp to save. The caller should pass the time the
                    scan started: anything published while the scan was running is
                    then looked at again by the next run (a possible duplicate,
                    caught by the duplicate check) instead of being missed.
                    Defaults to the current time.

    Raises QuotaExceededException if the API quota is hit.
    """
    check_time = check_time or _utc_now_iso()
    new_description = build_playlist_description(existing_description, check_time)

    try:
        quota.track(ENDPOINT_PLAYLISTS_UPDATE)
        youtube.playlists().update(
            part="snippet",
            body={
                "id": playlist_id,
                "snippet": {
                    "title": playlist_title,
                    "description": new_description,
                },
            },
        ).execute()
    except Exception as e:
        if "quota" in str(e).lower():
            log_print("Quota exceeded while saving last check time to playlist description.")
            raise QuotaExceededException()
        raise

    return check_time


# ---------------------------------------------------------------------------
# Pending videos persistence
# ---------------------------------------------------------------------------


def load_pending_videos():
    """
    Load the list of videos discovered but not yet added to the playlist.

    Returns:
        List of video dicts with 'id', 'title', 'channel', or [] if none.
    """
    import json

    if not os.path.exists(PENDING_VIDEOS_FILE):
        return []
    try:
        with open(PENDING_VIDEOS_FILE) as f:
            data = json.load(f)
        log_print(f"Resuming: {len(data)} pending videos found from previous interrupted run.")
        return data
    except Exception as e:
        log_print(f"Could not read pending videos file: {e}. Starting fresh.")
        return []


def save_pending_videos(videos):
    """Persist the pending video list to disk (atomic write)."""
    import json

    tmp = PENDING_VIDEOS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(videos, f)
    os.replace(tmp, PENDING_VIDEOS_FILE)


def clear_pending_videos():
    """Remove the pending videos file once all videos have been added."""
    if os.path.exists(PENDING_VIDEOS_FILE):
        os.remove(PENDING_VIDEOS_FILE)


# ---------------------------------------------------------------------------
# Scan progress persistence
# ---------------------------------------------------------------------------


def load_scan_progress():
    """
    Load scan progress from a previous interrupted run.

    Returns:
        Dict with 'last_channel_index' (int), 'shorts_cache' (list) and, when saved
        by a recent version, 'scan_started_at' (str), or None if no progress file exists.
    """
    import json

    if not os.path.exists(SCAN_PROGRESS_FILE):
        return None
    try:
        with open(SCAN_PROGRESS_FILE) as f:
            data = json.load(f)
        log_print(
            f"Resuming scan from channel index {data['last_channel_index']} "
            f"({data['last_channel_index']} channels already processed)."
        )
        return data
    except Exception as e:
        log_print(f"Could not read scan progress file: {e}. Starting scan from scratch.")
        return None


def save_scan_progress(last_channel_index, shorts_cache, scan_started_at=None):
    """
    Persist current scan position and shorts cache to disk (atomic write).

    scan_started_at is the time the interrupted scan started; it is kept so that the
    run which finishes the scan saves it as the last check time, leaving no gap for
    the channels scanned before the interruption.
    """
    import json

    tmp = SCAN_PROGRESS_FILE + ".tmp"
    data = {
        "last_channel_index": last_channel_index,
        "shorts_cache": list(shorts_cache),
    }
    if scan_started_at:
        data["scan_started_at"] = scan_started_at
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, SCAN_PROGRESS_FILE)


def clear_scan_progress():
    """Remove the scan progress file once a full scan completes successfully."""
    if os.path.exists(SCAN_PROGRESS_FILE):
        os.remove(SCAN_PROGRESS_FILE)


def get_channel_shorts_playlist_id(channel_id):
    """
    Convert a channel ID to its corresponding Shorts playlist ID.

    Args:
        channel_id: YouTube channel ID (starts with "UC")

    Returns:
        Shorts playlist ID (starts with "UUSH") or None if invalid channel ID
    """
    if not channel_id or not channel_id.startswith("UC"):
        return None

    # Replace "UC" with "UUSH" to get the Shorts playlist
    return "UUSH" + channel_id[2:]


def process_playlist_item(item, cutoff_time):
    """Process a single playlist item and return video ID if it's recent enough."""
    from datetime import datetime

    published_at_str = item["snippet"]["publishedAt"]
    published_at = datetime.fromisoformat(published_at_str.replace("Z", UTC_OFFSET))

    if published_at > cutoff_time:
        return item["contentDetails"]["videoId"]
    return None


def fetch_playlist_page(youtube, request, cutoff_time, shorts_video_ids, max_results):
    """Fetch and process a single page of playlist items."""
    try:
        if not request:
            return None
        quota.track(ENDPOINT_PLAYLIST_ITEMS_LIST)
        response = request.execute()
        should_continue = False

        for item in response.get("items", []):
            video_id = process_playlist_item(item, cutoff_time)
            if video_id:
                shorts_video_ids.add(video_id)
                should_continue = True
            else:
                return None  # Stop if we hit an old video

        if should_continue and len(shorts_video_ids) < max_results:
            return youtube.playlistItems().list_next(request, response)
        return None

    except Exception as e:
        error_msg = str(e).lower()
        if "quota" in error_msg:
            raise QuotaExceededException()
        # 404 playlistNotFound is expected for channels that have no Shorts playlist
        if "notfound" in error_msg or "not found" in error_msg or "forbidden" in error_msg:
            return None
        log_print(f"Error fetching playlist page: {e!s}")
        return None


def get_channel_shorts_video_ids(youtube, channel_id, published_after, max_results=50):
    """
    Get video IDs from a channel's Shorts playlist published after a certain time.

    Args:
        youtube: YouTube API client
        channel_id: Channel ID to check
        published_after: ISO 8601 timestamp to filter videos after
        max_results: Maximum number of Shorts to retrieve

    Returns:
        Set of video IDs that are Shorts published after the given time
    """
    shorts_playlist_id = get_channel_shorts_playlist_id(channel_id)
    if not shorts_playlist_id:
        return set()

    try:
        from datetime import datetime

        shorts_video_ids: set[str] = set()
        cutoff_time = datetime.fromisoformat(published_after.replace("Z", UTC_OFFSET))

        request = youtube.playlistItems().list(
            part="contentDetails,snippet",
            playlistId=shorts_playlist_id,
            maxResults=min(max_results, 50),
        )

        while request and len(shorts_video_ids) < max_results:
            request = fetch_playlist_page(
                youtube, request, cutoff_time, shorts_video_ids, max_results
            )

        return shorts_video_ids

    except QuotaExceededException:
        raise
    except Exception:
        return set()


def _shorts_detection_needed():
    """Shorts only need to be told apart when they are excluded or routed elsewhere."""
    return SHORT_PLAYLIST or not INCLUDE_SHORTS


def add_channel_shorts_to_cache(youtube, channel_id, published_after, shorts_cache, candidates):
    """
    Look up a channel's recent Shorts, only when it has new videos to classify.

    Reading the Shorts playlist of every subscribed channel before the scan cost one
    request per channel (most of them 404 for channels without Shorts) and missed
    Shorts published while the scan was running. Looking them up right after the
    channel's new videos are found costs one request per channel with new videos.
    A Short published seconds before the lookup may still be missing from the
    channel's Shorts playlist and be treated as a regular video: rare and harmless.

    Args:
        youtube: YouTube API client
        channel_id: Channel ID the candidate videos come from
        published_after: ISO 8601 timestamp to filter Shorts after
        shorts_cache: Set of known Shorts video IDs, updated in place
        candidates: The channel's new videos (dicts with 'id'); nothing is looked up
                    if empty or if every candidate is already a known Short

    Raises QuotaExceededException if the API quota is hit.
    """
    if not candidates or not _shorts_detection_needed():
        return
    if all(video["id"] in shorts_cache for video in candidates):
        return
    shorts_cache.update(
        get_channel_shorts_video_ids(youtube, channel_id, published_after, max_results=20)
    )


def is_youtube_short_efficient(video_id, shorts_cache):
    """
    Efficiently check if a video is a YouTube Short using pre-built cache.

    Args:
        video_id: ID of the video to check
        shorts_cache: Set of known Shorts video IDs

    Returns:
        Boolean indicating whether the video is a YouTube Short
    """
    return video_id in shorts_cache


def is_channel_excluded_from_shorts(channel_id, channel_name):
    """
    Check whether a channel is listed in EXCLUDE_SHORTS_CHANNELS.

    Entries can be channel IDs (UC...) or exact channel names; matching is case-insensitive.

    Args:
        channel_id: ID of the channel, or None if unknown
        channel_name: Display name of the channel

    Returns:
        Boolean indicating whether the channel's Shorts must stay out of the Shorts playlist
    """
    candidates = {(channel_id or "").lower(), (channel_name or "").lower()}
    return not candidates.isdisjoint(EXCLUDE_SHORTS_CHANNELS)


def is_teaser_or_trailer(video_title):
    """
    Check if a video title contains 'teaser' or 'trailer' keywords.

    Args:
        video_title: The title of the video to check

    Returns:
        Boolean indicating whether the video is a teaser or trailer
    """
    title_lower = video_title.lower()
    return "teaser" in title_lower or "trailer" in title_lower


def _evaluate_video_for_filter(video, shorts_cache, context="", channel_id=None):
    """
    Evaluate a single video against content preferences.

    Args:
        video: Video dict with 'id', 'title', 'channel'
        shorts_cache: Set of known Shorts video IDs
        context: Context string for logging
        channel_id: ID of the channel the video belongs to, or None if unknown. Only used to
                    apply EXCLUDE_SHORTS_CHANNELS.

    Returns:
        tuple: (video_or_none, skip_reason)
               video_or_none is the video dict if it should be included, or None if skipped.
               skip_reason is 'short', 'teaser', or None indicating filtered category.
    """
    video_id = video["id"]
    video_title = video["title"]
    channel = video["channel"]

    if is_youtube_short_efficient(video_id, shorts_cache):
        if SHORT_PLAYLIST:
            if is_channel_excluded_from_shorts(channel_id, channel):
                log_print(
                    f"Skipping Short from channel excluded from the Shorts playlist ({context}): "
                    f"{video_title} ({channel})"
                )
                return None, "short"
            video["is_short"] = True  # routed to the dedicated Shorts playlist
            log_print(f"Found new Short for Shorts playlist ({context}): {video_title} ({channel})")
            return video, None
        if INCLUDE_SHORTS:
            log_print(f"Found new Short ({context}): {video_title} ({channel})")
            return video, None
        log_print(f"Skipping Short ({context}): {video_title} ({channel})")
        return None, "short"

    if is_teaser_or_trailer(video_title):
        if INCLUDE_TEASERS:
            log_print(f"Found new teaser/trailer ({context}): {video_title} ({channel})")
            return video, None
        log_print(f"Skipping teaser/trailer ({context}): {video_title} ({channel})")
        return None, "teaser"

    log_print(f"Found new video ({context}): {video_title} ({channel})")
    return video, None


def filter_videos(video_list, shorts_cache, context="", channel_id=None):
    """
    Filter videos based on content type preferences.

    Filtering is controlled by environment variables:
      INCLUDE_SHORTS=true/false   (default: false — Shorts are excluded)
      INCLUDE_TEASERS=true/false  (default: false — teasers/trailers are excluded)
      SHORT_PLAYLIST=true/false   (default: false — takes precedence over INCLUDE_SHORTS:
                                   when true, Shorts are always kept and tagged with
                                   'is_short' so the caller can route them to the
                                   dedicated Shorts playlist)
      EXCLUDE_SHORTS_CHANNELS=a,b (default: none — only used when SHORT_PLAYLIST=true:
                                   Shorts from these channels are skipped instead of being
                                   tagged for the Shorts playlist; their regular videos
                                   are kept)

    Args:
        video_list: List of video dicts with 'id', 'title', 'channel'
        shorts_cache: Set of known Shorts video IDs
        context: Context string for logging
        channel_id: ID of the channel all the videos come from, or None if unknown. Used to
                    apply EXCLUDE_SHORTS_CHANNELS.

    Returns:
        Filtered list of videos according to current settings. Shorts destined for
        the dedicated playlist carry an 'is_short' key set to True.
    """
    filtered_videos = []
    shorts_count = 0
    teaser_trailer_count = 0

    for video in video_list:
        kept_video, skip_reason = _evaluate_video_for_filter(
            video, shorts_cache, context, channel_id
        )
        if kept_video is not None:
            filtered_videos.append(kept_video)
        elif skip_reason == "short":
            shorts_count += 1
        elif skip_reason == "teaser":
            teaser_trailer_count += 1

    if shorts_count > 0:
        log_print(f"Filtered out {shorts_count} Shorts from {context} results")
    if teaser_trailer_count > 0:
        log_print(f"Filtered out {teaser_trailer_count} teasers/trailers from {context} results")

    return filtered_videos


def get_videos_from_activities(youtube, channel_id, last_check_time, shorts_cache):
    """Try to get videos using the activities endpoint."""
    try:
        # Activities endpoint only costs 1 unit per request
        request = youtube.activities().list(
            part="snippet,contentDetails",
            channelId=channel_id,
            publishedAfter=last_check_time,
            maxResults=10,
        )

        quota.track("activities.list")
        response = request.execute()
        candidate_videos = []

        for item in response.get("items", []):
            if item["snippet"]["type"] == "upload" and "upload" in item.get("contentDetails", {}):
                video_id = item["contentDetails"]["upload"]["videoId"]
                title = item["snippet"]["title"]
                channel_title = item["snippet"]["channelTitle"]

                candidate_videos.append({"id": video_id, "title": title, "channel": channel_title})

    except Exception as e:
        error_msg = str(e)

        # If quota error, propagate immediately to stop all processing
        if "quota" in error_msg.lower():
            log_print("Quota exceeded in activities endpoint.")
            raise QuotaExceededException()

        log_print(f"Error fetching activities for channel {channel_id}: {error_msg}")
        # For other errors, return None to trigger fallback to search
        return None

    # Outside the try block: a quota error here must stop the scan, not trigger the
    # (much more expensive) search fallback.
    add_channel_shorts_to_cache(
        youtube, channel_id, last_check_time, shorts_cache, candidate_videos
    )
    # Filter videos according to content preferences
    return filter_videos(candidate_videos, shorts_cache, "activities", channel_id)


def get_videos_from_search(youtube, channel_id, last_check_time, shorts_cache):
    """Fall back to search API to get videos."""
    try:
        log_print(f"Trying fallback search API for channel {channel_id}...")
        # Format date correctly for search API
        formatted_date = last_check_time
        if "+" in formatted_date:  # Remove any timezone offset if present
            formatted_date = formatted_date.split("+")[0] + "Z"

        request = youtube.search().list(
            part="snippet",
            channelId=channel_id,
            publishedAfter=formatted_date,
            maxResults=5,
            type="video",
            order="date",
        )

        quota.track("search.list")
        response = request.execute()
        candidate_videos = []

        for item in response.get("items", []):
            video_id = item["id"]["videoId"]
            title = item["snippet"]["title"]
            channel_title = item["snippet"]["channelTitle"]

            candidate_videos.append({"id": video_id, "title": title, "channel": channel_title})

        add_channel_shorts_to_cache(
            youtube, channel_id, last_check_time, shorts_cache, candidate_videos
        )
        # Filter videos according to content preferences
        return filter_videos(candidate_videos, shorts_cache, "search", channel_id)

    except QuotaExceededException:
        raise
    except Exception as search_error:
        error_msg = str(search_error)

        # If quota error, propagate immediately
        if "quota" in error_msg.lower():
            log_print("Quota exceeded in search fallback.")
            raise QuotaExceededException()

        log_print(f"Search fallback also failed: {error_msg}")
        return []


def _log_excluded_shorts_channels():
    """Log how EXCLUDE_SHORTS_CHANNELS applies to this run (nothing if it is not set)."""
    if not EXCLUDE_SHORTS_CHANNELS:
        return
    if SHORT_PLAYLIST:
        log_print(
            f"Shorts skipped for {len(EXCLUDE_SHORTS_CHANNELS)} channel(s) "
            "excluded from the Shorts playlist."
        )
    else:
        log_print(
            "EXCLUDE_SHORTS_CHANNELS is set but ignored: it only applies when SHORT_PLAYLIST=true."
        )


def get_new_videos_with_shorts_filtering(
    youtube, channel_ids, last_check_time, resume_progress=None
):
    """
    Get new videos from subscribed channels with efficient Shorts filtering.

    Everything is kept in memory — no disk writes during the scan.
    On quota exceeded, the caller is responsible for persisting state.

    Args:
        youtube: Authenticated YouTube API client
        channel_ids: List of all subscribed channel IDs
        last_check_time: ISO 8601 timestamp to filter videos after
        resume_progress: Dict from load_scan_progress() to resume an interrupted scan,
                         or None to start fresh.

    Returns:
        Tuple (new_videos, scan_state) where scan_state is a dict with
        'last_channel_index', 'shorts_cache' and 'scan_started_at' (the time this
        scan started, or the original start time of a resumed scan). If quota is exceeded while
        scanning channels, this returns early with the partial new_videos found
        so far and a scan_state pointing at the channel reached — the caller
        detects an incomplete scan by comparing scan_state['last_channel_index']
        to len(channel_ids).

    Shorts are looked up per channel, only for channels with new videos (see
    add_channel_shorts_to_cache); shorts_cache collects them across the scan.
    """
    log_print(f"Checking for new videos since {last_check_time}...")

    # --- Resume or start fresh ---
    if resume_progress:
        start_index = resume_progress["last_channel_index"]
        shorts_cache = set(resume_progress["shorts_cache"])
        # Keep the start time of the interrupted scan: the channels it already covered
        # were scanned back then. A progress file from an older version has no start
        # time; fall back to the previous check time so that nothing can be missed.
        scan_started_at = resume_progress.get("scan_started_at") or last_check_time
        log_print(
            f"Resuming scan: {start_index}/{len(channel_ids)} channels already done, "
            f"{len(shorts_cache)} Shorts in cache."
        )
    else:
        start_index = 0
        scan_started_at = _utc_now_iso()
        shorts_cache = set()

    # Log active filter settings
    filters_off = []
    if SHORT_PLAYLIST:
        filters_off.append("Shorts routed to dedicated playlist")
    elif INCLUDE_SHORTS:
        filters_off.append("Shorts included")
    else:
        filters_off.append("Shorts excluded")
    if INCLUDE_TEASERS:
        filters_off.append("teasers/trailers included")
    else:
        filters_off.append("teasers/trailers excluded")
    log_print(f"Content filters: {', '.join(filters_off)}.")
    _log_excluded_shorts_channels()
    log_print(
        "(Set INCLUDE_SHORTS=true, INCLUDE_TEASERS=true or SHORT_PLAYLIST=true to change; "
        "EXCLUDE_SHORTS_CHANNELS skips the Shorts of chosen channels.)"
    )
    new_videos: list[dict] = []
    batch_size = 5
    remaining = channel_ids[start_index:]
    total = len(channel_ids)
    absolute_index = start_index

    for batch_offset in range(0, len(remaining), batch_size):
        batch = remaining[batch_offset : batch_offset + batch_size]
        log_print(
            f"Processing channels {absolute_index + 1}–"
            f"{min(absolute_index + batch_size, total)}/{total}"
        )

        for channel_id in batch:
            try:
                channel_videos = get_channel_videos(
                    youtube, channel_id, last_check_time, shorts_cache
                )
            except QuotaExceededException:
                log_print(
                    f"Quota exceeded mid-scan at channel {absolute_index}/{total}; "
                    "returning partial results for the caller to persist."
                )
                scan_state = {
                    "last_channel_index": absolute_index,
                    "shorts_cache": shorts_cache,
                    "scan_started_at": scan_started_at,
                }
                return new_videos, scan_state
            new_videos.extend(channel_videos)
            absolute_index += 1

    log_print(f"Found {len(new_videos)} new videos after filtering.")

    scan_state = {
        "last_channel_index": absolute_index,
        "shorts_cache": shorts_cache,
        "scan_started_at": scan_started_at,
    }
    return new_videos, scan_state


def process_channel_batch(youtube, channel_ids, last_check_time, shorts_cache):
    """Process a batch of channels to find new videos."""
    new_videos = []

    for channel_id in channel_ids:
        channel_videos = get_channel_videos(youtube, channel_id, last_check_time, shorts_cache)
        new_videos.extend(channel_videos)

    return new_videos


def get_channel_videos(youtube, channel_id, last_check_time, shorts_cache):
    """Get new videos from a specific channel."""
    # Try using activities endpoint first
    videos_from_activities = get_videos_from_activities(
        youtube, channel_id, last_check_time, shorts_cache
    )
    if videos_from_activities is not None:
        return videos_from_activities

    # Fall back to search API if activities endpoint fails
    return get_videos_from_search(youtube, channel_id, last_check_time, shorts_cache)


def _fetch_or_create_playlist(youtube, name=DEFAULT_PLAYLIST_NAME):
    """
    Scan the user's playlists for the given name, creating it if absent.
    Always makes API calls — use get_playlist_info() for the cached version.

    Returns:
        Dict with 'id', 'title', and 'description'.
    """
    custom_playlist_name = name

    request = youtube.playlists().list(part="snippet,id", mine=True, maxResults=50)
    while request:
        quota.track(ENDPOINT_PLAYLISTS_LIST)
        response = request.execute()
        for playlist in response["items"]:
            snippet = playlist["snippet"]
            if snippet["title"] == custom_playlist_name:
                log_print(
                    f"Found existing '{custom_playlist_name}' playlist with ID: {playlist['id']}"
                )
                return {
                    "id": playlist["id"],
                    "title": snippet["title"],
                    "description": snippet.get("description", ""),
                }
        request = youtube.playlists().list_next(request, response)

    log_print(f"Creating new '{custom_playlist_name}' playlist...")
    quota.track("playlists.insert")
    result = (
        youtube.playlists()
        .insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": custom_playlist_name,
                    "description": DEFAULT_PLAYLIST_DESCRIPTION,
                },
                "status": {"privacyStatus": "private"},
            },
        )
        .execute()
    )
    log_print(f"Created new playlist with ID: {result['id']}")
    return {
        "id": result["id"],
        "title": custom_playlist_name,
        "description": DEFAULT_PLAYLIST_DESCRIPTION,
    }


def _load_playlist_id_cache():
    """Load the {playlist_name: playlist_id} cache, or {} if missing/invalid."""
    import json

    if not os.path.exists(PLAYLIST_ID_CACHE_FILE):
        return {}
    try:
        with open(PLAYLIST_ID_CACHE_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_playlist_id_cache(cache):
    """Persist the {playlist_name: playlist_id} cache to disk (atomic write)."""
    import json

    tmp = PLAYLIST_ID_CACHE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cache, f)
    os.replace(tmp, PLAYLIST_ID_CACHE_FILE)


def get_playlist_info(youtube, name=DEFAULT_PLAYLIST_NAME):
    """
    Return metadata ({'id', 'title', 'description'}) for the given playlist name.

    IDs for every playlist (main and Shorts) are stored together in
    PLAYLIST_ID_CACHE_FILE as a JSON object keyed by playlist name, and validated
    with a single 1-unit playlists.list(part="id,snippet") call that also reads
    the current title and description.
    If the cached ID is stale (playlist deleted/renamed), this function falls
    back to a fresh scan automatically.
    """
    cache = _load_playlist_id_cache()
    cached_id = cache.get(name)
    if cached_id:
        # Validate the cached ID and read its snippet in the same 1-unit call
        try:
            quota.track(ENDPOINT_PLAYLISTS_LIST)
            resp = youtube.playlists().list(part="id,snippet", id=cached_id).execute()
            items = resp.get("items")
            if items:
                snippet = items[0].get("snippet", {})
                log_print(f"Using cached playlist ID for '{name}': {cached_id}")
                return {
                    "id": cached_id,
                    "title": snippet.get("title", name),
                    "description": snippet.get("description", ""),
                }
            else:
                log_print(
                    f"Cached playlist ID for '{name}' no longer valid. Scanning for playlist..."
                )
        except Exception as e:
            if "quota" in str(e).lower():
                raise QuotaExceededException()
            log_print(
                f"Could not validate cached playlist ID for '{name}'. Scanning for playlist..."
            )

    # Cache miss or invalid — fetch from API and cache the result
    playlist_info = _fetch_or_create_playlist(youtube, name)
    cache[name] = playlist_info["id"]
    _save_playlist_id_cache(cache)
    log_print(f"Playlist ID for '{name}' cached to {PLAYLIST_ID_CACHE_FILE}.")
    return playlist_info


def get_playlist_id(youtube, name=DEFAULT_PLAYLIST_NAME):
    """Return the playlist ID for the given name, using a local cache."""
    return get_playlist_info(youtube, name)["id"]


def fetch_playlist_items(youtube, playlist_id):
    """
    Fetch all playlist items as (playlist_item_id, video_id) tuples.

    Raises QuotaExceededException if the API quota is hit.
    """
    items: list[tuple[str, str]] = []
    request = youtube.playlistItems().list(
        part="id,contentDetails", playlistId=playlist_id, maxResults=50
    )
    while request:
        try:
            quota.track(ENDPOINT_PLAYLIST_ITEMS_LIST)
            response = request.execute()
            for item in response.get("items", []):
                items.append((item["id"], item["contentDetails"]["videoId"]))
            request = youtube.playlistItems().list_next(request, response)
        except Exception as e:
            error_msg = str(e)
            if "quota" in error_msg.lower():
                log_print("Quota exceeded while fetching playlist items.")
                raise QuotaExceededException()
            log_print(f"Error fetching playlist items: {error_msg}")
            break

    return items


def _partition_items_to_delete(items, keep_video_ids):
    """Split playlist items into entries to delete and the count of kept overlapping items."""
    keep = set(keep_video_ids or ())
    kept_once: set[str] = set()
    to_delete: list[tuple[str, str]] = []

    for item_id, video_id in items:
        if video_id in keep and video_id not in kept_once:
            kept_once.add(video_id)
        else:
            to_delete.append((item_id, video_id))

    return to_delete, len(kept_once)


def _delete_playlist_item(youtube, item_id, video_id):
    """Delete a single playlist item, returning True on success."""
    try:
        quota.track(ENDPOINT_PLAYLIST_ITEMS_DELETE)
        youtube.playlistItems().delete(id=item_id).execute()
        time.sleep(0.5)
        return True
    except Exception as e:
        error_msg = str(e).lower()
        if "quota" in error_msg:
            log_print("Quota exceeded while clearing playlist.")
            raise QuotaExceededException()
        if "notfound" in error_msg or "not found" in error_msg:
            return False
        log_print(f"Failed to remove video {video_id} (item {item_id}): {e!s}")
        return False


def clear_playlist(youtube, playlist_id, keep_video_ids=None):
    """
    Remove existing videos from a playlist, optionally keeping overlapping new videos.

    Keeping videos that are about to be added avoids paying 50 units to delete
    and another 50 units to re-insert the same video (and makes retries after a
    failed description update idempotent).

    Returns:
        Number of playlist items deleted.

    Raises QuotaExceededException if the API quota is hit.
    """
    items = fetch_playlist_items(youtube, playlist_id)
    if not items:
        log_print("Playlist is already empty; nothing to clear.")
        return 0

    to_delete, kept_count = _partition_items_to_delete(items, keep_video_ids)
    if not to_delete:
        log_print(f"All {kept_count} item(s) already overlap with new videos; nothing to clear.")
        return 0

    log_print(f"Clearing {len(to_delete)} old video(s) from playlist...")
    deleted_count = 0

    for item_id, video_id in to_delete:
        if _delete_playlist_item(youtube, item_id, video_id):
            deleted_count += 1

    log_print(
        f"Cleared {deleted_count} old video(s) from playlist"
        + (f" (kept {kept_count} overlapping)." if kept_count else ".")
    )
    return deleted_count


def clear_playlists_for_new_videos(youtube, new_videos, main_playlist_id, shorts_playlist_id):
    """Clear old videos from target playlist(s) while preserving overlapping new videos."""
    if shorts_playlist_id:
        main_keep = {v["id"] for v in new_videos if not v.get("is_short")}
        shorts_keep = {v["id"] for v in new_videos if v.get("is_short")}
    else:
        main_keep = {v["id"] for v in new_videos}
        shorts_keep = set()

    log_print("\n--- Clearing main playlist ---")
    clear_playlist(youtube, main_playlist_id, keep_video_ids=main_keep)
    if shorts_playlist_id:
        log_print("\n--- Clearing Shorts playlist ---")
        clear_playlist(youtube, shorts_playlist_id, keep_video_ids=shorts_keep)


def fetch_playlist_video_ids(youtube, playlist_id):
    """
    Fetch all video IDs currently in the playlist in a single paginated call.

    Instead of checking each video individually before inserting (1 API call per
    video), this fetches the entire playlist once and returns a set of IDs for
    fast local lookups. This reduces N API calls to ceil(playlist_size / 50).

    Args:
        youtube: Authenticated YouTube API client
        playlist_id: Target playlist ID

    Returns:
        Set of video ID strings currently in the playlist.

    Raises QuotaExceededException if the API quota is hit.
    """
    video_ids = set()
    request = youtube.playlistItems().list(
        part="contentDetails", playlistId=playlist_id, maxResults=50
    )
    while request:
        try:
            quota.track(ENDPOINT_PLAYLIST_ITEMS_LIST)
            response = request.execute()
            for item in response.get("items", []):
                video_ids.add(item["contentDetails"]["videoId"])
            request = youtube.playlistItems().list_next(request, response)
        except Exception as e:
            error_msg = str(e)
            if "quotaExceeded" in error_msg:
                log_print("Quota exceeded while fetching playlist contents.")
                raise QuotaExceededException()
            log_print(f"Error fetching playlist contents: {error_msg}")
            break

    log_print(f"Loaded {len(video_ids)} existing video IDs from playlist.")
    return video_ids


def add_to_watch_later(youtube, videos, playlist_id):
    """
    Add videos to the specified playlist.

    Fetches all existing video IDs from the playlist once at the start, then
    performs duplicate checks locally in memory. This replaces N individual
    playlistItems.list calls (one per video) with ceil(playlist_size / 50) calls.

    Everything is kept in memory — no disk writes during the loop.
    On quota exceeded, raises QuotaExceededException; the caller is
    responsible for persisting the remaining (un-added) videos.

    Args:
        youtube: Authenticated YouTube API client
        videos: List of video dicts with 'id', 'title', 'channel'
        playlist_id: Target playlist ID

    Returns:
        Tuple (added_count, remaining_videos) where remaining_videos is the
        subset not yet added (empty list on full success).

    Raises QuotaExceededException if the API quota is hit.
    """
    log_print(f"Adding {len(videos)} videos to playlist...")

    # Fetch all existing video IDs once — avoids one API call per video
    existing_ids = fetch_playlist_video_ids(youtube, playlist_id)

    added_count = 0
    already_in_playlist_count = 0
    remaining = list(videos)

    for video in videos:
        video_id = video["id"]
        try:
            # Local duplicate check — no API call needed
            if video_id in existing_ids:
                log_print(f"Video {video_id} is already in the playlist. Skipping.")
                already_in_playlist_count += 1
                remaining.remove(video)
                continue

            # Add the video to the playlist
            quota.track("playlistItems.insert")
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {"kind": "youtube#video", "videoId": video_id},
                    }
                },
            ).execute()

            added_count += 1
            existing_ids.add(video_id)  # keep in-memory set consistent
            log_print(f"Added: {video_id}")
            remaining.remove(video)

            # Small delay to avoid rate limiting
            time.sleep(0.5)

        except Exception as e:
            error_msg = str(e)
            if "quotaExceeded" in error_msg:
                log_print(
                    "Quota exceeded while adding videos. Remaining videos will be saved by caller."
                )
                raise QuotaExceededException()
            elif "videoNotFound" in error_msg or "notFound" in error_msg:
                log_print(f"Video {video_id} may have been removed or is not accessible.")
                remaining.remove(video)
            elif "playlistForbidden" in error_msg or "forbidden" in error_msg.lower():
                log_print(
                    "Access to playlist is restricted. Make sure you've granted the proper permissions."
                )
            else:
                log_print(f"Failed to add video {video_id}: {error_msg}")

    log_print(
        f"Summary: Added {added_count} videos, {already_in_playlist_count} already in playlist."
    )
    return added_count, remaining


def add_videos_to_playlists(youtube, videos, main_playlist_id, shorts_playlist_id):
    """
    Route videos to the main playlist or the dedicated Shorts playlist.

    Videos tagged with 'is_short' (set by filter_videos when SHORT_PLAYLIST=true)
    go to shorts_playlist_id; everything else goes to main_playlist_id. When
    shorts_playlist_id is None (SHORT_PLAYLIST disabled), every video goes to the
    main playlist — this also keeps resume robust if the setting was toggled off
    between runs.

    Args:
        youtube: Authenticated YouTube API client
        videos: List of video dicts with 'id', 'title', 'channel'
        main_playlist_id: Target playlist ID for regular videos
        shorts_playlist_id: Target playlist ID for Shorts, or None

    Returns:
        Combined list of videos not yet added (empty on full success). Tags are
        preserved so the caller can re-persist and resume.

    Raises QuotaExceededException if the API quota is hit.
    """
    if shorts_playlist_id:
        shorts_videos = [v for v in videos if v.get("is_short")]
        main_videos = [v for v in videos if not v.get("is_short")]
    else:
        shorts_videos = []
        main_videos = list(videos)

    remaining = []
    main_added = shorts_added = 0
    if main_videos:
        log_print("\n--- Main playlist ---")
        main_added, rem = add_to_watch_later(youtube, main_videos, main_playlist_id)
        remaining.extend(rem)
    if shorts_videos:
        log_print("\n--- Shorts playlist ---")
        shorts_added, rem = add_to_watch_later(youtube, shorts_videos, shorts_playlist_id)
        remaining.extend(rem)
    if main_videos and shorts_videos:
        log_print(
            f"\nTotal added: {main_added + shorts_added} videos "
            f"({main_added} to the main playlist, {shorts_added} to the Shorts playlist)."
        )
    return remaining


def check_quota_usage(youtube):
    """Check the current quota usage for the YouTube API."""
    try:
        # Make a minimal API call to check if quota is exceeded
        quota.track("channels.list")
        youtube.channels().list(part="id", mine=True).execute()
        log_print("YouTube API quota is available.")
        return True
    except Exception as e:
        if "quota" in str(e).lower():
            log_print("YouTube API quota has been exceeded for today.")
            log_print("The quota resets at midnight Pacific Time.")
            return False
        else:
            log_print(f"Error checking quota: {e!s}")
            return True  # Assume quota is available if error is not quota-related


def _resolve_playlists(youtube):
    """Get or create the watch later playlist (with metadata) and optional Shorts playlist."""
    main_playlist = get_playlist_info(youtube)
    log_print(f"Using playlist ID: {main_playlist['id']}")

    shorts_playlist_id = None
    if SHORT_PLAYLIST:
        shorts_playlist_id = get_playlist_id(youtube, "Automated Watch Later Shorts")
        log_print(f"Using Shorts playlist ID: {shorts_playlist_id}")

    return main_playlist, shorts_playlist_id


def _resume_pending_videos(youtube, saved_pending, playlist_id, shorts_playlist_id):
    """Resume adding pending videos from a previous run."""
    log_print(f"\nResuming: adding {len(saved_pending)} pending videos from previous run...")
    remaining = add_videos_to_playlists(youtube, saved_pending, playlist_id, shorts_playlist_id)
    if not remaining:
        clear_pending_videos()
        log_print("All pending videos processed. Proceeding with new scan.")
    return remaining


def _validate_scan_progress(saved_progress, total_channels):
    """Validate saved scan progress, discarding and clearing it if it covers all channels."""
    if saved_progress and saved_progress.get("last_channel_index", 0) >= total_channels:
        log_print("Saved scan progress covers the full channel list; ignoring it and clearing it.")
        clear_scan_progress()
        return None
    return saved_progress


def _process_new_videos(youtube, new_videos, playlist_id, shorts_playlist_id):
    """Log newly discovered videos and add them to playlists."""
    if not new_videos:
        log_print("No new videos found since last check.")
        return []

    log_print("\nNew videos found:")
    for i, video in enumerate(new_videos):
        log_print(f"{i + 1}. {video['title']} - {video['channel']}")

    return add_videos_to_playlists(youtube, new_videos, playlist_id, shorts_playlist_id)


def _handle_quota_exceeded(pending_videos, scan_state, total_channels):
    """Persist pending state when quota is exceeded during execution."""
    log_print("\nYouTube API quota exceeded during execution.")
    if pending_videos:
        save_pending_videos(pending_videos)
        log_print(f"Saved {len(pending_videos)} pending videos to {PENDING_VIDEOS_FILE}.")
    if scan_state and scan_state["last_channel_index"] < total_channels:
        save_scan_progress(
            scan_state["last_channel_index"],
            scan_state["shorts_cache"],
            scan_state.get("scan_started_at"),
        )
        log_print(f"Saved scan progress at channel {scan_state['last_channel_index']}.")
    log_print("The next run will resume exactly where this one stopped.")
    log_print("Playlist last-check timestamp has NOT been updated — no videos will be missed.")
    log_print("Quota resets at midnight Pacific Time.")


def main():
    # Setup logging
    log_path = setup_logging()
    log_print(f"Log file created: {log_path}")

    try:
        # Get authenticated YouTube API service
        youtube = get_authenticated_service()

        # Check quota status before doing anything
        quota_available = check_quota_usage(youtube)
        if not quota_available:
            log_print("Quota exceeded. Cannot proceed. Quota resets at midnight Pacific Time.")
            return

        # In-memory state — only written to disk on quota exceeded
        pending_videos = []  # videos found but not yet added
        scan_state = None  # current scan position + shorts cache
        channel_ids = []  # populated once subscriptions are fetched below

        try:
            # Get or create the watch later playlist (with description) and optional Shorts playlist
            main_playlist, shorts_playlist_id = _resolve_playlists(youtube)
            playlist_id = main_playlist["id"]

            # --- Resume from previous quota-exceeded run if applicable ---
            saved_pending = load_pending_videos()
            saved_progress = load_scan_progress()

            if saved_pending:
                pending_videos = saved_pending  # persist correctly if quota hits again here
                pending_videos = _resume_pending_videos(
                    youtube, saved_pending, playlist_id, shorts_playlist_id
                )
                # If remaining is non-empty, QuotaExceededException was raised above

            # --- Scan for new videos (in memory, resume if progress file exists) ---
            channel_ids = get_subscriptions(youtube)
            last_check_time = get_last_check_time(main_playlist["description"])

            # A saved scan_state only represents a real interruption if it stopped
            # short of the full channel list. A scan that finished but whose
            # *add-to-playlist* step then hit quota would otherwise be replayed as
            # "already scanned", silently skipping the search for new videos next run.
            saved_progress = _validate_scan_progress(saved_progress, len(channel_ids))
            resuming = bool(saved_pending or saved_progress)

            new_videos, scan_state = get_new_videos_with_shorts_filtering(
                youtube, channel_ids, last_check_time, resume_progress=saved_progress
            )

            if scan_state["last_channel_index"] < len(channel_ids):
                # Scan itself was interrupted mid-way (not the add-to-playlist step) —
                # route through the same quota-exceeded handling below.
                pending_videos = new_videos
                raise QuotaExceededException()

            # On a fresh run with CLEAR_PLAYLIST enabled, remove old videos before
            # inserting new ones (skipped when resuming so already-added videos stay intact).
            if CLEAR_PLAYLIST and not resuming:
                clear_playlists_for_new_videos(youtube, new_videos, playlist_id, shorts_playlist_id)

            pending_videos = new_videos  # track in memory before any quota-risking insert step
            pending_videos = _process_new_videos(
                youtube, new_videos, playlist_id, shorts_playlist_id
            )

            # Full run completed — clear state files and update last check time in
            # the playlist description. The scan start time is saved, not the current
            # time: a video published while the scan was running is then picked up by
            # the next run.
            clear_pending_videos()
            clear_scan_progress()
            check_time = save_check_time(
                youtube,
                playlist_id,
                main_playlist["title"],
                main_playlist["description"],
                scan_state.get("scan_started_at"),
            )
            log_print(
                f"Updated last check time in playlist description to: {check_time} "
                "(start of this scan)"
            )

        except QuotaExceededException:
            # Only write to disk here — quota exceeded is the one predictable interruption
            _handle_quota_exceeded(pending_videos, scan_state, len(channel_ids))

        except Exception as e:
            log_print(f"Unexpected error: {e!s}")

    finally:
        quota.report()
        cleanup_logging()


if __name__ == "__main__":
    main()
