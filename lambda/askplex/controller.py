import json
import logging
import random
import re
from xml.sax.saxutils import escape
from datetime import datetime
from functools import lru_cache
from logging import Logger
from typing import List, Dict, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import unidecode

from copy import deepcopy
from boto3.dynamodb.types import TypeSerializer
from ask_sdk_model import Response
from ask_sdk_model.interfaces.audioplayer import (
    AudioItem,
    ClearBehavior,
    ClearQueueDirective,
    Stream,
    AudioItemMetadata,
    PlayDirective,
    PlayBehavior,
    StopDirective,
)
from ask_sdk_model.interfaces import display
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_core.utils import get_slot_value_v2

from number_parser import parse
from number_parser.parser import SUPPORTED_LANGUAGES
from plexapi.audio import Album, Artist, Track
from requests.exceptions import RequestException
from plexapi.playqueue import PlayQueue
from plexapi.server import PlexServer
from plexapi.exceptions import NotFound, PlexApiException

from rapidfuzz import process, fuzz

from . import config
from . import prompts

ARTIST_RADIO_AUTOPLAY_CANDIDATE_LIMIT = 5
ARTIST_RADIO_RECENT_TRACK_IDS_LIMIT = 50


# Leave 100 KiB below DynamoDB's 400 KiB item limit for serialization overhead.
DYNAMODB_SAFE_ITEM_SIZE_BYTES = 300 * 1024
_DYNAMODB_TYPE_SERIALIZER = TypeSerializer()
PERSISTENT_ATTRIBUTES_DIRTY_KEY = "_persistent_attributes_dirty"
PREVIOUS_TRACK_RESTART_THRESHOLD_MS = 3000
PLEX_TOKEN_QUERY_PARAM = "X-Plex-Token"
PERSISTED_TRACK_URL_FIELDS = ("uri", "artist_art", "album_art")
PMS_REQUEST_TIMEOUT_SECONDS = 4
MAX_CONSECUTIVE_PLAYBACK_FAILURES = 3
NON_RETRYABLE_PLAYBACK_ERROR_TYPES = {
    "MEDIA_ERROR_SERVICE_UNAVAILABLE",
    "MEDIA_ERROR_INVALID_REQUEST",
}
_PLEX_TOKEN_PATTERN = re.compile(
    r"(?i)(X-Plex-Token(?:=|%3D))([^&\s'\"\)\]>]+)"
)


def sanitize_plex_secrets(text: str) -> str:
    """Redact X-Plex-Token query parameters and configured token values from text."""
    sanitized = _PLEX_TOKEN_PATTERN.sub(r"\1[REDACTED]", text)
    configured_token = getattr(config, "PMS_SERVER_TOKEN", None)
    if isinstance(configured_token, str) and len(configured_token) >= 4:
        sanitized = sanitized.replace(configured_token, "[REDACTED]")
    return sanitized


class PlexTokenSanitizingFilter(logging.Filter):
    """Logging filter that redacts Plex tokens from log messages and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        sanitized_message = sanitize_plex_secrets(message)
        if sanitized_message != message:
            record.msg = sanitized_message
            record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = sanitize_plex_secrets(record.exc_text)
        return True


def ensure_plex_token_log_filter(target_logger: Optional[Logger]) -> None:
    """Attach PlexTokenSanitizingFilter once to a logger instance."""
    if target_logger is None or not hasattr(target_logger, "filters"):
        return
    if not any(
        isinstance(existing, PlexTokenSanitizingFilter)
        for existing in target_logger.filters
    ):
        target_logger.addFilter(PlexTokenSanitizingFilter())


def _require_https_url(url: str, description: str) -> str:
    if urlsplit(url).scheme.lower() != "https":
        raise ValueError(f"{description} must use HTTPS")
    return url


def _create_plex_server() -> PlexServer:
    server_url = _require_https_url(config.PMS_SERVER_URL or "", "PMS_SERVER_URL")
    return PlexServer(
        server_url,
        config.PMS_SERVER_TOKEN,
        None,
        PMS_REQUEST_TIMEOUT_SECONDS,
    )


def escape_ssml_text(value) -> str:
    if value is None:
        return ""
    return escape(str(value))


def strip_plex_token_from_url(url: Optional[str]) -> Optional[str]:
    if url is None:
        return None

    url_parts = urlsplit(url)
    query = parse_qsl(url_parts.query, keep_blank_values=True)
    sanitized_query = [
        (key, value)
        for key, value in query
        if key.casefold() != PLEX_TOKEN_QUERY_PARAM.casefold()
    ]
    if sanitized_query == query:
        return url

    return urlunsplit(
        url_parts._replace(query=urlencode(sanitized_query, doseq=True))
    )


def add_plex_token_to_url(url: Optional[str]) -> Optional[str]:
    url = strip_plex_token_from_url(url)
    if url is None:
        return None

    _require_https_url(url, "Plex stream URL")
    if not config.PMS_SERVER_TOKEN:
        return url

    url_parts = urlsplit(url)
    query = parse_qsl(url_parts.query, keep_blank_values=True)
    query.append((PLEX_TOKEN_QUERY_PARAM, config.PMS_SERVER_TOKEN))
    return urlunsplit(url_parts._replace(query=urlencode(query, doseq=True)))


def strip_plex_tokens_from_playlist(playlist: Dict) -> bool:
    changes = []
    for track in playlist.values():
        for field in PERSISTED_TRACK_URL_FIELDS:
            url = track.get(field)
            sanitized_url = strip_plex_token_from_url(url)
            if sanitized_url != url:
                changes.append((track, field, sanitized_url))

    for track, field, sanitized_url in changes:
        track[field] = sanitized_url

    return bool(changes)


def mark_persistent_attributes_dirty(handler_input: HandlerInput) -> None:
    handler_input.attributes_manager.request_attributes[
        PERSISTENT_ATTRIBUTES_DIRTY_KEY
    ] = True


@lru_cache(maxsize=4096)
def _normalize_text_cached(text: str, lang: str) -> str:
    text = unidecode.unidecode(text.lower())
    text = parse(text, language="en")
    if lang in SUPPORTED_LANGUAGES and lang != "en":
        text = parse(text, language=lang)
    return text.strip()


def _estimate_dynamodb_serialized_size(value: object) -> int:
    serialized_value = _DYNAMODB_TYPE_SERIALIZER.serialize(value)
    serialized_json = json.dumps(serialized_value, ensure_ascii=False, separators=(",", ":"))
    return len(serialized_json.encode("utf-8"))

class Controller:
    """
    Controller class for managing playlist and playback operations.
    Attributes:
        logger (Logger): Logger instance for logging debug and info messages.
        handler_input (HandlerInput): HandlerInput instance for managing request and response attributes.
    Methods:
        add_track(track: Dict) -> None:
            Adds a track to the playlist.
        get_next_track(update_index: bool) -> Dict:
            Retrieves the next track in the playlist.
        get_previous_track() -> Dict:
            Retrieves the previous track in the playlist.
        get_current_track() -> Dict:
            Retrieves the current track in the playlist.
        shuffle_play_order(shuffle: bool) -> None:
            Shuffles the playback order of the playlist based on the shuffle parameter.
        clear_playlist() -> None:
            Clears the current playlist and resets playback settings.
        track_to_audio_item(track: Dict, offset: int, previous_token: str) -> AudioItem:
            Converts a track (Dict) to an AudioItem object.
        resume_playback() -> Response:
            Handles the resume command.
        start_playback() -> Response:
            Handles the start over command.
        pause_playback() -> Response:
            Handles the pause command.
        previous_playback() -> Response:
            Handles the previous track command.
        next_playback() -> Response:
            Handles the next track command.
        loop_playback(enable: bool) -> Response:
            Enables or disables loop mode.
        shuffle_playback(enable: bool) -> Response:
            Enables or disables shuffle mode.
        retrieve_track_details() -> Response:
            Retrieves track details to the user.
        playback_started() -> Response:
            Handles the event when playback is started.
        playback_stopped() -> Response:
            Handles the event when playback is stopped.
        playback_nearly_finished() -> Response:
            Handles the event when playback is nearly finished.
        playback_finished() -> Response:
            Handles the event when playback is finished.
        playback_failed() -> Response:
            Handles the playback failure scenario.
        load_music_section() -> Response:
            Connects to a plex media server and loads the music section.
        set_playlist_name(name: str) -> None:
            Sets the playlist name used by alexa.
        add_plex_track(plex_track: Track) -> None:
            Adds a track (Track object) to the playlist.
        add_plex_tracks(plex_track_list: List[Track]) -> None:
            Adds a list of tracks (Track objects) to the playlist.
        play_random_music() -> Response:
            Plays random music.
        play_music_by_artist() -> Response:
            Plays music by a given artist.
        play_song_by_artist() -> Response:
            Plays a specific song by a given artist.
        play_album_by_artist() -> Response:
            Plays a specific album by a given artist.
        play_playlist() -> Response:
            Plays a Plex playlist.
    """
    def __init__(self, logger : Logger, handler_input : HandlerInput) -> None:
        """
        Initializes the controller with a logger and the handler input instance.
        Args:
            logger (Logger): The logger instance to be used for logging.
            handler_input (HandlerInput): The handler input instance.
        """

        ensure_plex_token_log_filter(logger)
        self.logger = logger
        """Logger"""

        self.handler_input = handler_input
        """handler_input"""
        self._persistent_attributes_size_bytes = None


    def _set_persistent_value(self, attributes: Dict, key: str, value) -> bool:
        if key in attributes and attributes[key] == value:
            return False

        attributes[key] = value
        mark_persistent_attributes_dirty(self.handler_input)
        return True


#
# Playlist utils
#
    def add_track(self, track: Dict) -> None:
        """
        Adds a track to the playlist.
        Args:
            track (Dict): The track information
        Returns:
            None
        """

        self.logger.debug('In add_track()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        for field in PERSISTED_TRACK_URL_FIELDS:
            if field in track:
                track[field] = strip_plex_token_from_url(track[field])

        if "playlist_truncated" not in playback_info:
            self._set_persistent_value(playback_info, "playlist_truncated", False)

        playlist_len = len(playback_info["playlist"])
        if self._persistent_attributes_size_bytes is None:
            self._persistent_attributes_size_bytes = _estimate_dynamodb_serialized_size(
                persistence_attr
            )

        playlist_key = str(playlist_len)
        playlist_entry_size = len(json.dumps(
            playlist_key, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")) + 1 + _estimate_dynamodb_serialized_size(track)
        if playlist_len:
            playlist_entry_size += 1
        play_order_entry_size = _estimate_dynamodb_serialized_size(playlist_len)
        if playback_info["play_order"]:
            play_order_entry_size += 1

        added_size = playlist_entry_size + play_order_entry_size
        if self._persistent_attributes_size_bytes + added_size > DYNAMODB_SAFE_ITEM_SIZE_BYTES:
            if not playback_info["playlist_truncated"]:
                self.logger.warning("Playlist exceeds the safe DynamoDB item size; skipping tracks that do not fit")
                self._set_persistent_value(playback_info, "playlist_truncated", True)
            return

        mark_persistent_attributes_dirty(self.handler_input)
        playback_info["playlist"][playlist_key] = track
        playback_info["play_order"].append(playlist_len)
        self._persistent_attributes_size_bytes += added_size


    def get_next_track(self, update_index: bool) -> Dict:
        """
        Retrieves the next track in the playlist.
        Returns:
            Dict: The next track information
        """

        self.logger.debug('In get_next_track()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_setting = persistence_attr.get("playback_setting")
        playback_info = persistence_attr.get("playback_info")

        index = int(playback_info["index"])
        play_order = playback_info["play_order"]
        order_len = len(play_order)

        if order_len == 0 or index < 0 or index >= order_len:
            return None
        if index == (order_len - 1) and not playback_setting["loop"]:
            return None

        index = (index + 1) % order_len

        if update_index:
            self._set_persistent_value(playback_info, "index", index)
            self._set_persistent_value(playback_info, "offset_in_ms", 0)
            self._set_persistent_value(playback_info, "playback_index_changed", True)

        return playback_info["playlist"].get(str(play_order[index]))


    def get_previous_track(self) -> Dict:
        """
        Retrieves the previous track in the playlist.
        Returns:
            Dict: The previous track information
        """

        self.logger.debug('In get_previous_track()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_setting = persistence_attr.get("playback_setting")
        playback_info = persistence_attr.get("playback_info")

        index = int(playback_info["index"])
        play_order = playback_info["play_order"]
        order_len = len(play_order)

        if order_len == 0 or index < 0 or index >= order_len:
            return None
        if index == 0 and not playback_setting["loop"]:
            return None

        index = (index - 1) if index > 0 else (order_len - 1)

        self._set_persistent_value(playback_info, "index", index)
        self._set_persistent_value(playback_info, "offset_in_ms", 0)
        self._set_persistent_value(playback_info, "playback_index_changed", True)

        return playback_info["playlist"].get(str(play_order[index]))


    def get_current_track(self) -> Dict:
        """
        Retrieves the current track information
        Returns:
            Dict: The current track information
        """

        self.logger.debug('In get_current_track()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        index = int(playback_info["index"])
        play_order = playback_info["play_order"]

        if 0 <= index < len(play_order):
            return playback_info["playlist"].get(str(play_order[index]))
        return None


    def _sync_playback_index_with_token(self, token) -> bool:
        if token is None:
            return False

        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        playlist = playback_info["playlist"]
        play_order = playback_info["play_order"]
        token = str(token)
        current_index = int(playback_info["index"])

        if 0 <= current_index < len(play_order):
            current_track = playlist.get(str(play_order[current_index]))
            if current_track and str(current_track.get("id")) == token:
                return True

        for index, playlist_index in enumerate(play_order):
            track = playlist.get(str(playlist_index))
            if track and str(track.get("id")) == token:
                self._set_persistent_value(playback_info, "index", index)
                self._set_persistent_value(
                    playback_info,
                    "playback_index_changed",
                    True,
                )
                return True

        return False


    def _mark_artist_radio_started(self) -> None:
        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        current_track = self.get_current_track()
        if current_track and current_track.get("artist_radio_track"):
            self._set_persistent_value(
                playback_info,
                "artist_radio_started",
                True,
            )


    def shuffle_play_order(self, shuffle: bool) -> None:
        """
        Adjusts the playback order of the playlist based on the shuffle parameter.
        If shuffle is True, the playback order is randomized, with the current index
        being moved to the start of the new order. If shuffle is False, the playback
        order is reset to the original order.
        Args:
            shuffle (bool): A flag indicating whether to shuffle the playback order.
        Returns:
            None
        """

        self.logger.debug('In shuffle_play_order()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        index = int(playback_info["index"])
        play_order = playback_info["play_order"]
        playlist = playback_info["playlist"]
        if not play_order or not playlist:
            return

        sorted_keys = sorted(int(key) for key in playlist.keys())
        if not (0 <= index < len(play_order)):
            index = 0
        current_key = int(play_order[index])
        if current_key not in sorted_keys:
            current_key = sorted_keys[0]

        if shuffle:
            remaining = [key for key in sorted_keys if key != current_key]
            random.shuffle(remaining)
            new_play_order = [current_key] + remaining
            new_index = 0
        else:
            new_play_order = sorted_keys
            new_index = new_play_order.index(current_key)

        self._set_persistent_value(playback_info, "play_order", new_play_order)
        self._set_persistent_value(playback_info, "index", new_index)
        self._set_persistent_value(playback_info, "playback_index_changed", True)


    def clear_playlist(self) -> None:
        """
        Clears the current playlist and resets playback settings.
        This method performs the following actions:
        - Disables shuffle and loop settings.
        - Resets the playback index and offset.
        - Marks the playback index as changed.
        - Clears the playlist.
        Returns:
            None
        """

        self.logger.debug('In clear_playlist()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_setting = persistence_attr.get("playback_setting")
        playback_info = persistence_attr.get("playback_info")

        self._set_persistent_value(playback_setting, "shuffle", False)
        self._set_persistent_value(playback_setting, "loop", False)

        self._set_persistent_value(playback_info, "index", 0)
        self._set_persistent_value(playback_info, "offset_in_ms", 0)
        self._set_persistent_value(playback_info, "playback_index_changed", True)
        self._set_persistent_value(playback_info, "playlist", {})
        self._set_persistent_value(playback_info, "play_order", [])
        self._set_persistent_value(playback_info, "playlist_truncated", False)
        playback_info.pop("artist_radio_anchor_id", None)
        playback_info.pop("artist_radio_last_seed", None)
        playback_info.pop("artist_radio_recent_ids", None)
        self._set_persistent_value(playback_info, "artist_radio_started", False)
        self._set_persistent_value(playback_info, "consecutive_playback_failures", 0)
        self._persistent_attributes_size_bytes = None


#
# Playback control
#
    def track_to_audio_item(self, track: Dict, offset: int, previous_token: str) -> AudioItem:
        """
        Converts a track (Dict) to an AudioItem object.
        Args:
            track (Dict): A dictionary containing track information with keys "title", "artist", "album", "album_art", "artist_art", "id", and "uri".
            offset (int): The offset in milliseconds for the audio stream.
            previous_token (str): The expected previous token for the audio stream.
        Returns:
            AudioItem: An object containing the audio stream and metadata for the track.
        """

        self.logger.debug('In track_to_audio_item()')

        metadata = AudioItemMetadata(
            title = track["title"],
            subtitle = track["artist"]
        )        
        if track["album_art"] is not None:
            metadata.art=display.Image(
                content_description = track["album"],
                sources=[
                    display.ImageInstance(
                        url=add_plex_token_to_url(track["album_art"])
                    )
                ]
            )
        if track["artist_art"] is not None:
            metadata.background_image=display.Image(
                content_description = track["artist"],
                sources = [
                    display.ImageInstance(
                        url = add_plex_token_to_url(track["artist_art"])
                    )
                ]
            )

        stream = Stream(
            token=track["id"],
            url=add_plex_token_to_url(track["uri"]),
            offset_in_milliseconds=offset,
            expected_previous_token=previous_token,
        )
        return AudioItem(stream=stream, metadata=metadata)


    def _play_current_track(self, offset: Optional[int] = None) -> Response:
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        current_track = self.get_current_track()

        self._set_persistent_value(playback_info, "next_stream_enqueued", False)

        if current_track is None:
            self._set_persistent_value(playback_info, "in_playback_session", False)
            return self.handler_input.response_builder.response

        playback_offset = (
            int(playback_info["offset_in_ms"]) if offset is None else offset
        )
        directive = PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=self.track_to_audio_item(current_track, playback_offset, None),
        )
        self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)

        return self.handler_input.response_builder.response


    def resume_playback (self) -> Response:
        """
        Handles the resume command.
        This method resumes playback with the saved offset.
        Returns:
            Response: The response object with the play directive and the current track
            in audio item format. If there is no current track, the response object is empty.
        """

        self.logger.debug('In resume_playback()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("artist_radio_started"):
            self.logger.info(
                "Playback resume skipped because artist radio has already started"
            )
            return self.handler_input.response_builder.response

        return self._play_current_track()


    def start_playback (self) -> Response:
        """
        Handles the start over command.
        This method resets the offset of the current track and starts playback from the beginning.
        Returns:
            Response: The response object with the play directive and the current track
            in audio item format. If there is no current track, the response object is empty.
        """

        self.logger.debug('In start_playback()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        self._set_persistent_value(playback_info, "offset_in_ms", 0)

        return self._play_current_track(offset=0)


    def pause_playback (self) -> Response:
        """
        Handles the pause command.
        Saves Alexa's current position before stopping the stream, so a resume
        does not depend on the asynchronous PlaybackStopped event arriving first.
        """
        self.logger.debug('In pause_playback()')

        audio_player = getattr(
            self.handler_input.request_envelope.context, "audio_player", None
        )
        current_track = self.get_current_track()
        offset = (
            getattr(audio_player, "offset_in_milliseconds", None)
            if audio_player is not None
            else None
        )
        player_token_matches = (
            audio_player is not None
            and current_track is not None
            and getattr(audio_player, "token", None) == current_track.get("id")
        )
        playback_info = (
            self.handler_input.attributes_manager.persistent_attributes.get(
                "playback_info"
            )
        )
        if audio_player is not None and current_track is not None:
            if (
                player_token_matches
                and isinstance(offset, int)
                and not isinstance(offset, bool)
                and offset >= 0
            ):
                self._set_persistent_value(playback_info, "offset_in_ms", offset)

        self.handler_input.response_builder.add_directive(StopDirective()).set_should_end_session(True)
        return self.handler_input.response_builder.response


    def previous_playback (self) -> Response:
        """
        Handles the previous track command, restarting the current track when
        playback has passed the restart threshold or no previous track exists.
        Returns:
            Response: The response object with a play directive for the selected track.
        """

        self.logger.debug('In previous_playback()')

        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        request_envelope = self.handler_input.request_envelope
        current_offset = getattr(
            request_envelope.request, "offset_in_milliseconds", None
        )
        if not isinstance(current_offset, int):
            audio_player = getattr(request_envelope.context, "audio_player", None)
            current_offset = getattr(audio_player, "offset_in_milliseconds", None)
        if not isinstance(current_offset, int):
            current_offset = playback_info.get("offset_in_ms", 0)

        if int(current_offset) > PREVIOUS_TRACK_RESTART_THRESHOLD_MS:
            return self.start_playback()

        previous_track = self.get_previous_track()
        if previous_track is None:
            return self.start_playback()

        self._set_persistent_value(playback_info, "next_stream_enqueued", False)

        directive = PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=self.track_to_audio_item(previous_track, 0, None),
        )
        self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)

        return self.handler_input.response_builder.response


    def next_playback (self) -> Response:
        """
        Handles the next track command.
        Returns:
            Response: The response object with the play directive and the next track
            in audio item format. If there are no more tracks, the response object is empty.
        """

        self.logger.debug('In next_playback()')

        next_track = self.get_next_track(True)
        if next_track == None:
            return self.handler_input.response_builder.response

        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        self._set_persistent_value(playback_info, "next_stream_enqueued", False)

        self.logger.debug(f'next_track: {next_track["title"]} by {next_track["artist"]}')

        directive = PlayDirective(play_behavior=PlayBehavior.REPLACE_ALL, audio_item=self.track_to_audio_item(next_track, 0, None))
        self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)

        return self.handler_input.response_builder.response


    def _update_enqueued_stream_after_queue_change(self, was_enqueued: bool) -> None:
        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        if playback_info is None or not was_enqueued:
            return

        next_track = self.get_next_track(False)
        if next_track is None:
            self._set_persistent_value(playback_info, "next_stream_enqueued", False)
            self.handler_input.response_builder.add_directive(
                ClearQueueDirective(clear_behavior=ClearBehavior.CLEAR_ENQUEUED)
            ).set_should_end_session(True)
            return

        self._set_persistent_value(playback_info, "next_stream_enqueued", True)
        directive = PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ENQUEUED,
            audio_item=self.track_to_audio_item(next_track, 0, None),
        )
        self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)


    def loop_playback(self, enable: bool) -> Response:
        """
        Toggles playlist loop.
        Args:
            enable (bool): If True, enables the loop. If False, disables it.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In loop_playback()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_setting = persistence_attr.get("playback_setting")
        playback_info = persistence_attr.get("playback_info")
        was_enqueued = bool(playback_info and playback_info.get("next_stream_enqueued"))

        self._set_persistent_value(playback_setting, "loop", enable)
        self._update_enqueued_stream_after_queue_change(was_enqueued)

        return self.handler_input.response_builder.response


    def shuffle_playback(self, enable: bool) -> Response:
        """
        Toggles shuffle playback mode.
        Args:
            enable (bool): If True, shuffles the playlist. If False, re-sorts it.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In shuffle_playback()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_setting = persistence_attr.get("playback_setting")
        playback_info = persistence_attr.get("playback_info")
        was_enqueued = bool(playback_info and playback_info.get("next_stream_enqueued"))

        if playback_setting is not None:
            self._set_persistent_value(playback_setting, "shuffle", enable)

        self.shuffle_play_order(enable)
        self._update_enqueued_stream_after_queue_change(was_enqueued)

        return self.handler_input.response_builder.response


    def retrieve_track_details (self) -> Response:
        """
        Retrieves the details of the current track.
        Returns:
            Response: The response object containing the spoken output with the track details.
        """

        self.logger.debug('In retrieve_track_details()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get the current track
        current_track = self.get_current_track()

        # Ignore the request if there is no track
        if current_track == None:
            return self.handler_input.response_builder.response

        speak_output = data[prompts.SKILL_SONG_DETAILS].format(
            song=escape_ssml_text(current_track["title"]),
            artist=escape_ssml_text(current_track["artist"]),
        )
        self.logger.info(speak_output)

        self.handler_input.response_builder.speak(speak_output).set_should_end_session(True)
        return self.handler_input.response_builder.response


#
# Playback events
#
    def _is_current_playback_event(self) -> bool:
        request = self.handler_input.request_envelope.request
        event_token = getattr(request, "token", None)
        if not isinstance(event_token, str) or not event_token:
            self.logger.debug(
                "Processing AudioPlayer event without a usable track token"
            )
            return True

        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        playlist = playback_info["playlist"]
        play_order = playback_info["play_order"]
        current_index = int(playback_info["index"])
        current_track = self.get_current_track()

        matching_index = None
        search_ranges = [range(max(0, current_index), len(play_order))]
        if self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_setting", {}
        ).get("loop"):
            search_ranges.append(range(0, max(0, current_index)))

        for indices in search_ranges:
            for index in indices:
                track = playlist.get(str(play_order[index]))
                if track and str(track.get("id")) == event_token:
                    matching_index = index
                    break
            if matching_index is not None:
                break

        if matching_index is None:
            self.logger.debug(
                "Ignoring stale AudioPlayer event token %r; current track token is %r",
                event_token,
                current_track.get("id") if current_track else None,
            )
            return False

        self._set_persistent_value(playback_info, "index", matching_index)
        self._set_persistent_value(
            playback_info,
            "playback_index_changed",
            True,
        )
        return True


    def playback_started (self) -> Response:
        """
        Handles the event when playback is started.
        This method only sets the playback session and returns the response.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In playback_started()')
        if not self._is_current_playback_event():
            return self.handler_input.response_builder.response

        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        request = self.handler_input.request_envelope.request

        self._sync_playback_index_with_token(request.token)
        self._mark_artist_radio_started()
        self._set_persistent_value(playback_info, "consecutive_playback_failures", 0)
        self._set_persistent_value(playback_info, "in_playback_session", True)

        return self.handler_input.response_builder.response


    def playback_stopped (self) -> Response:
        """
        Handles the event when playback is stopped.
        This method only saves the playback offset and returns the response.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In playback_stopped()')
        request = self.handler_input.request_envelope.request
        playback_info = (
            self.handler_input.attributes_manager.persistent_attributes.get(
                "playback_info"
            )
        )
        if not self._is_current_playback_event():
            return self.handler_input.response_builder.response

        self._sync_playback_index_with_token(request.token)
        self._mark_artist_radio_started()
        offset = getattr(request, "offset_in_milliseconds", None)
        if isinstance(offset, int) and not isinstance(offset, bool) and offset >= 0:
            self._set_persistent_value(
                playback_info,
                "offset_in_ms",
                offset,
            )
        self._set_persistent_value(playback_info, "in_playback_session", True)

        return self.handler_input.response_builder.response


    def playback_nearly_finished (self) -> Response:
        """
        Handles the event when playback is nearly finished.
        This method queues the next playlist track or, at the end of the queue,
        tracks from the current artist's Plex radio station.
        Returns:
            Response: The response object with the enqueue directive and the next track
            in audio item format. If no track can be queued, the response is empty.
        """

        self.logger.debug('In playback_nearly_finished()')
        if not self._is_current_playback_event():
            return self.handler_input.response_builder.response

        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        request = self.handler_input.request_envelope.request
        self._sync_playback_index_with_token(request.token)
        self._mark_artist_radio_started()

        if playback_info.get("next_stream_enqueued"):
            self.logger.info(
                "Artist radio skipped because a stream is already enqueued"
            )
            return self.handler_input.response_builder.response

        next_track = self.get_next_track(False)
        if next_track is not None:
            current_track = self.get_current_track()
            self._set_persistent_value(playback_info, "next_stream_enqueued", True)
            self.logger.info(f'Queuing next track: {next_track["title"]} by {next_track["artist"]}')

            directive = PlayDirective(play_behavior=PlayBehavior.ENQUEUE, audio_item=self.track_to_audio_item(next_track, 0, current_track["id"]))
            self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)
            return self.handler_input.response_builder.response

        playback_setting = persistence_attr.get("playback_setting")
        if playback_setting.get("loop"):
            self.logger.info("Artist radio skipped because loop is enabled")
            return self.handler_input.response_builder.response
        if not config.PMS_ARTIST_RADIO_AUTOPLAY:
            self.logger.info("Artist radio autoplay is disabled in configuration")
            return self.handler_input.response_builder.response

        current_track = self.get_current_track()
        if current_track is None:
            self.logger.info("Artist radio skipped because there is no current track")
            return self.handler_input.response_builder.response

        seed_id = str(current_track.get("id", ""))
        if not seed_id or playback_info.get("artist_radio_last_seed") == seed_id:
            self.logger.info(
                "Artist radio skipped because the current track was already attempted"
            )
            return self.handler_input.response_builder.response

        self._set_persistent_value(playback_info, "artist_radio_last_seed", seed_id)
        lookup_stage = "connect to Plex"
        try:
            self.plex_server = _create_plex_server()
            artist_radio_anchor_id = playback_info.get("artist_radio_anchor_id")
            if artist_radio_anchor_id is not None:
                lookup_stage = "load anchored artist"
                artist = self.plex_server.fetchItem(
                    int(artist_radio_anchor_id),
                    cls=Artist,
                )
            else:
                lookup_stage = "load seed track"
                plex_track = self.plex_server.fetchItem(int(seed_id), cls=Track)
                lookup_stage = "resolve seed artist"
                artist = plex_track.artist()
                if artist is None:
                    self.logger.info(
                        "Artist radio unavailable because Plex returned no artist for track %s",
                        seed_id,
                    )
                    return self.handler_input.response_builder.response

                artist_radio_anchor_id = getattr(artist, "ratingKey", None)
                if artist_radio_anchor_id is None:
                    self.logger.info(
                        "Artist radio unavailable because Plex returned no artist ID for track %s",
                        seed_id,
                    )
                    return self.handler_input.response_builder.response
                self._set_persistent_value(
                    playback_info,
                    "artist_radio_anchor_id",
                    str(artist_radio_anchor_id),
                )

            lookup_stage = "request artist station"
            artist_station = artist.station()
            if artist_station is None:
                self.logger.info(
                    "Plex returned no artist radio station for %s",
                    getattr(artist, "title", None) or current_track.get("artist"),
                )
                return self.handler_input.response_builder.response
            lookup_stage = "create artist radio play queue"
            artist_radio_queue = PlayQueue.fromStationKey(
                self.plex_server,
                artist_station.key,
            )
            lookup_stage = "read artist radio play queue"
            station_tracks = artist_radio_queue.items or []
        except (
            PlexApiException,
            RequestException,
            ValueError,
            TypeError,
            AttributeError,
        ) as exception:
            self.logger.warning(
                "Artist radio lookup failed for track %s during %s (%s)",
                seed_id,
                lookup_stage,
                type(exception).__name__,
            )
            return self.handler_input.response_builder.response
        self.logger.info(
            "Artist radio for %s returned %d tracks",
            getattr(artist, "title", None) or current_track.get("artist"),
            len(station_tracks),
        )

        existing_ids = {
            str(track.get("id"))
            for track in playback_info["playlist"].values()
            if track.get("id") is not None
        }
        existing_ids.update(
            str(track_id)
            for track_id in playback_info.get("artist_radio_recent_ids", []) or []
        )
        existing_ids.add(seed_id)
        added_tracks = 0
        for station_track in station_tracks:
            station_track_id = getattr(station_track, "ratingKey", None)
            if station_track_id is None:
                continue
            station_track_id = str(station_track_id)
            if station_track_id in existing_ids:
                continue

            try:
                track = self._plex_track_to_dict(station_track)
                track["artist_radio_track"] = True
                for field in PERSISTED_TRACK_URL_FIELDS:
                    if field in track:
                        track[field] = strip_plex_token_from_url(track[field])
            except (PlexApiException, RequestException, ValueError, TypeError, AttributeError, IndexError) as exception:
                self.logger.warning(
                    "Could not prepare artist radio track for seed %s (%s)",
                    seed_id,
                    type(exception).__name__,
                )
                continue

            if not self._add_artist_radio_track_with_history_pruning(track):
                self.logger.info(
                    "Skipping artist radio track for seed %s: no played history can be pruned to fit the safe size limit",
                    seed_id,
                )
                continue

            existing_ids.add(station_track_id)
            added_tracks += 1
            if added_tracks >= ARTIST_RADIO_AUTOPLAY_CANDIDATE_LIMIT:
                break

        if added_tracks == 0:
            self.logger.info(
                "Artist radio found no new tracks that fit the playlist"
            )
            return self.handler_input.response_builder.response

        next_track = self.get_next_track(False)
        if next_track is None:
            self.logger.error(
                "Artist radio added tracks but could not resolve the next track for seed %s",
                seed_id,
            )
            return self.handler_input.response_builder.response

        self.logger.info(
            "Queuing artist radio track %s by %s",
            next_track["title"],
            next_track["artist"],
        )
        self._set_persistent_value(playback_info, "next_stream_enqueued", True)

        directive = PlayDirective(play_behavior=PlayBehavior.ENQUEUE, audio_item=self.track_to_audio_item(next_track, 0, current_track["id"]))
        self.handler_input.response_builder.add_directive(directive).set_should_end_session(True)

        return self.handler_input.response_builder.response


    def _add_artist_radio_track_with_history_pruning(self, track: Dict) -> bool:
        persistent_attributes = self.handler_input.attributes_manager.persistent_attributes
        try:
            projected_attributes = deepcopy(persistent_attributes)
            while True:
                candidate_attributes = deepcopy(projected_attributes)
                candidate_info = candidate_attributes["playback_info"]
                playlist_index = len(candidate_info["playlist"])
                candidate_info["playlist"][str(playlist_index)] = track
                candidate_info["play_order"].append(playlist_index)

                if (
                    _estimate_dynamodb_serialized_size(candidate_attributes)
                    <= DYNAMODB_SAFE_ITEM_SIZE_BYTES
                ):
                    playback_info = persistent_attributes["playback_info"]
                    for key in (
                        "playlist",
                        "play_order",
                        "index",
                        "playback_index_changed",
                        "artist_radio_recent_ids",
                    ):
                        if key in candidate_info:
                            self._set_persistent_value(
                                playback_info,
                                key,
                                candidate_info[key],
                            )
                    self._persistent_attributes_size_bytes = None
                    return True

                if not self._prune_oldest_played_track(
                    projected_attributes["playback_info"]
                ):
                    return False
        except (TypeError, ValueError):
            self.logger.warning(
                "Could not estimate or compact persistent attributes for artist radio"
            )
            return False


    def _prune_oldest_played_track(self, playback_info: Dict) -> bool:
        play_order = playback_info["play_order"]
        current_index = int(playback_info["index"])
        if current_index <= 0 or current_index >= len(play_order):
            return False

        playlist = playback_info["playlist"]
        removed_playlist_index = play_order[0]
        removed_track = playlist.get(str(removed_playlist_index))
        if removed_track is None:
            return False

        remaining_order = play_order[1:]
        remaining_items = []
        try:
            for key, value in playlist.items():
                playlist_index = int(key)
                if playlist_index != removed_playlist_index:
                    remaining_items.append((playlist_index, value))
            remaining_items.sort(key=lambda item: item[0])
        except (TypeError, ValueError):
            return False

        index_map = {
            old_index: new_index
            for new_index, (old_index, _) in enumerate(remaining_items)
        }
        if any(playlist_index not in index_map for playlist_index in remaining_order):
            return False

        playback_info["playlist"] = {
            str(new_index): value
            for new_index, (_, value) in enumerate(remaining_items)
        }
        playback_info["play_order"] = [
            index_map[playlist_index] for playlist_index in remaining_order
        ]
        playback_info["index"] = current_index - 1
        playback_info["playback_index_changed"] = True

        recent_track_ids = playback_info.get("artist_radio_recent_ids", []) or []
        removed_track_id = removed_track.get("id")
        if removed_track_id is not None:
            recent_ids = [
                str(track_id)
                for track_id in recent_track_ids
                if str(track_id) != str(removed_track_id)
            ]
            recent_ids.append(str(removed_track_id))
            playback_info["artist_radio_recent_ids"] = recent_ids[
                -ARTIST_RADIO_RECENT_TRACK_IDS_LIMIT:
            ]
        return True


    def _is_stale_previous_track_finished_event(self, event_token: str) -> bool:
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        play_order = playback_info["play_order"]
        order_len = len(play_order)
        current_index = int(playback_info["index"])
        if order_len <= 1 or not (0 <= current_index < order_len):
            return False

        current_track = self.get_current_track()
        if current_track and str(current_track.get("id")) == event_token:
            return False

        loop_enabled = bool(persistence_attr.get("playback_setting", {}).get("loop"))
        if current_index > 0:
            previous_index = current_index - 1
        elif loop_enabled:
            previous_index = order_len - 1
        else:
            return False

        previous_track = playback_info["playlist"].get(str(play_order[previous_index]))
        return bool(previous_track and str(previous_track.get("id")) == event_token)


    def playback_finished (self) -> Response:
        """
        Handles the event when playback is finished.
        This method only updates the next playback index (the enqueue is already
        done in the PlaybackNearlyFinishedHandler), resets the playback_session and
        next_stream_enqueued flags and sets the track's offset to 0.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In playback_finished()')
        request = self.handler_input.request_envelope.request
        event_token = getattr(request, "token", None)
        if (
            isinstance(event_token, str)
            and event_token
            and self._is_stale_previous_track_finished_event(event_token)
        ):
            self.logger.debug(
                "Ignoring late PlaybackFinished event for previous track token %r",
                event_token,
            )
            return self.handler_input.response_builder.response

        if not self._is_current_playback_event():
            return self.handler_input.response_builder.response

        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        request = self.handler_input.request_envelope.request
        self._sync_playback_index_with_token(request.token)
        self._mark_artist_radio_started()

        # get next track just to update the index
        next_track = self.get_next_track(True)
        self._set_persistent_value(playback_info, "in_playback_session", False)
        self._set_persistent_value(playback_info, "next_stream_enqueued", False)
        self._set_persistent_value(playback_info, "offset_in_ms", 0)

        if next_track is None:
            return self.handler_input.response_builder.response

        if next_track is not None:
            self.logger.info(f'Next track: {next_track["title"]} by {next_track["artist"]} updated')
        return self.handler_input.response_builder.response


    def playback_failed (self) -> Response:
        """
        Handles the playback failure scenario
        This method is called when a playback failure occurs. It logs the event,
        and tries with the next track in the queue up to a bounded retry limit.
        Returns:
            Response: The response object with no output speech.
        """

        self.logger.debug('In playback_failed()')
        if not self._is_current_playback_event():
            return self.handler_input.response_builder.response

        request = self.handler_input.request_envelope.request
        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        error = getattr(request, "error", None)
        raw_error_type = getattr(error, "type", None)
        error_type = (
            getattr(raw_error_type, "value", str(raw_error_type))
            if raw_error_type is not None
            else None
        )

        failure_count = int(playback_info.get("consecutive_playback_failures") or 0) + 1
        self._set_persistent_value(
            playback_info, "consecutive_playback_failures", failure_count
        )

        if (
            error_type in NON_RETRYABLE_PLAYBACK_ERROR_TYPES
            or failure_count > MAX_CONSECUTIVE_PLAYBACK_FAILURES
        ):
            self.logger.warning(
                "Stopping playback after failure (count=%s, error_type=%s)",
                failure_count,
                error_type,
            )
            self._set_persistent_value(playback_info, "in_playback_session", False)
            self._set_persistent_value(playback_info, "next_stream_enqueued", False)
            return self.handler_input.response_builder.response

        if self.get_next_track(False) is None:
            self._set_persistent_value(playback_info, "in_playback_session", False)
            self._set_persistent_value(playback_info, "next_stream_enqueued", False)
            return self.handler_input.response_builder.response

        return self.next_playback()

#
# Plex API utils
#
    def load_music_section (self) -> Response:
        """
        Loads the music section from the Plex server.
        This method attempts to connect to the Plex server using the provided
        configuration and retrieves the default music section. If the section
        is not found or there is a connection error, it handles the exceptions
        and returns an appropriate response.
        Returns:
            Response: The response object containing the speech output in case of error,
            otherwize returns None.
        """

        self.logger.debug('In load_music_section()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]
        section_name = config.PMS_DEFAULT_SECTION_NAME

        try:
            self.plex_server = _create_plex_server()
            self.section = self.plex_server.library.section(section_name)
        except NotFound  as exception:
            speak_output = data[prompts.PMS_SECTION_NOT_FOUND].format(
                escape_ssml_text(section_name)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response
        except Exception as exception:
            speak_output = data[prompts.PMS_CONNECTION_ERROR]
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response


    def set_playlist_name(self, name: str) -> None:
        """
        Sets the playlist name in the persistent attributes.

        Args:
            name (str): The name of the playlist to be set.

        Returns:
            None
        """

        self.logger.debug('In set_playlist_name()')
        persistence_attr = self.handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        self._set_persistent_value(playback_info, "playlist_name", name)


    def get_playing_message(self, playlist_name: str) -> str:
        """Builds the localized playback announcement, including any size warning."""
        data = self.handler_input.attributes_manager.request_attributes["_"]
        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        speak_output = data[prompts.PMS_PLAYING].format(
            escape_ssml_text(playlist_name)
        )
        if playback_info.get("playlist_truncated"):
            if playback_info.get("playlist"):
                speak_output += " " + data[prompts.PMS_PLAYLIST_SIZE_LIMIT]
            else:
                speak_output = data[prompts.PMS_PLAYLIST_SIZE_LIMIT]
        return speak_output


    def get_plex_track_stream_url(self, plex_track: Track) -> str:
        """
        Gets the Plex track stream URL, using the original file when its format
        is supported and an MP3 transcode URL otherwise.
        Args:
            plex_track (Track): The Plex track for which to get the stream URL.
        Returns:
            str: The URL for the original track or its MP3 transcode.
        """
        for part in plex_track.iterParts():
            audio_streams = part.audioStreams()
            selected_streams = [stream for stream in audio_streams if stream.selected]
            if not selected_streams:
                selected_streams = [stream for stream in audio_streams if stream.default]
            if not selected_streams and len(audio_streams) == 1:
                selected_streams = audio_streams

            container = (part.container or "").lower()
            codec = selected_streams[0].codec.lower() if len(selected_streams) == 1 and selected_streams[0].codec else ""
            if (
                (container == "mp3" and codec == "mp3")
                or (container in {"mp4", "m4a"} and codec == "aac")
            ) and part.key:
                return plex_track.url(part.key)

        profile_extra = (
            "add-transcode-target(type=musicProfile&context=streaming"
            "&protocol=http&container=mp3&audioCodec=mp3)"
        )
        stream_url = plex_track.getStreamURL(
            protocol="http",
            audioCodec="mp3",
            container="mp3",
            musicBitrate=320,
            directPlay=0,
            directStream=0,
            **{
                "X-Plex-Client-Profile-Name": "Generic",
                "X-Plex-Client-Profile-Extra": profile_extra,
            },
        )
        url_parts = urlsplit(stream_url)
        if not url_parts.path.endswith("/start.m3u8"):
            raise ValueError(f"Unexpected Plex transcode URL path: {url_parts.path}")

        transcode_path = url_parts.path[:-len("/start.m3u8")]
        return urlunsplit(
            url_parts._replace(
                path=f"{transcode_path}/start.mp3"
            )
        )


    def add_plex_track(self, plex_track: Track) -> None:
        """
        Adds a Plex track to the playlist.
        Args:
            plex_track (Track): The Plex track to be added. It should be an instance of the Track class.
        Returns:
            None
        """

        self.logger.debug('In add_plex_track()')
        self.add_track(self._plex_track_to_dict(plex_track))


    def _plex_track_to_dict(self, plex_track: Track) -> Dict:
        artist_art = plex_track.grandparentArt
        album_art = plex_track.parentThumb
        return {
            "id": str(plex_track.ratingKey),
            "title": plex_track.title,
            "artist": plex_track.grandparentTitle,
            "artist_art": plex_track.url(artist_art) if artist_art else None,
            "album": plex_track.parentTitle,
            "album_art": plex_track.url(album_art) if album_art else None,
            "uri": self.get_plex_track_stream_url(plex_track),
        }


    def add_plex_tracks(self, plex_track_list: List[Track]) -> None:
        """
        Adds a list of Plex tracks to the playlist.
        Args:
            plex_track_list (List[Track]): A list of Plex track objects to be added.
        Returns:
            None
        """

        self.logger.debug('In add_plex_tracks()')
        playback_info = self.handler_input.attributes_manager.persistent_attributes.get(
            "playback_info"
        )
        for plex_track in plex_track_list:
            if playback_info.get("playlist_truncated"):
                break
            self.add_plex_track(plex_track)


    def _get_slot_text(self, slot_name: str) -> Optional[str]:
        slot_value = get_slot_value_v2(self.handler_input, slot_name)
        raw_value = getattr(slot_value, "value", None)
        if not isinstance(raw_value, str):
            return None
        cleaned = raw_value.strip()
        return cleaned or None

    def normalize_text(self, text: str) -> str:
        self.logger.debug('In normalize_text()')

        request = getattr(
            getattr(self.handler_input, "request_envelope", None), "request", None
        )
        locale = getattr(request, "locale", None)
        if not isinstance(locale, str) or not locale.strip():
            locale = "en-US"
        lang = locale.split("-", 1)[0].lower()

        return _normalize_text_cached(text or "", lang)


    def best_match(self, query: str, candidates: List[str]) -> Optional[str]:
        self.logger.debug('In best_match()')
        
        query_n = self.normalize_text(query)
        candidates_n = [self.normalize_text(c) for c in candidates]
        
        self.logger.debug('normalized query:' + query_n)
        
        match = process.extractOne(
            query_n,
            candidates_n,
            scorer=fuzz.ratio,
            score_cutoff=config.FUZZ_MATCH_SCORE_CUTOFF
        )
        
        if not match:
            return None
        
        matched_norm, score, index = match
        return candidates[index]


    def find_best_artist(
        self, query: str, candidates: List[Artist]
    ) -> Optional[Artist]:
        if not candidates:
            return None

        artist_title = self.best_match(query, [artist.title for artist in candidates])
        if artist_title is None:
            return None

        return next(
            (artist for artist in candidates if artist.title == artist_title),
            None,
        )


    def search_best_artist(self, query: str) -> Optional[Artist]:
        candidates = self.section.searchArtists(
            title=query, maxresults=config.PMS_DEFAULT_MAX_RESULTS
        )
        matched_artist = self.find_best_artist(query, candidates)
        if matched_artist is not None:
            return matched_artist

        return self.find_best_artist(query, self.section.all())

    def find_best_tracks(
        self, query: str, candidates: List[Track], artist: Artist
    ) -> List[Track]:
        artist_tracks = [
            track for track in candidates
            if track.grandparentTitle
            and track.grandparentTitle.casefold() == artist.title.casefold()
        ]
        if not artist_tracks:
            return []

        matched_title = self.best_match(
            query, sorted({track.title for track in artist_tracks})
        )
        if matched_title is None:
            return []

        return [
            track for track in artist_tracks
            if track.title.casefold() == matched_title.casefold()
        ]

    def search_best_tracks(self, query: str, artist: Artist) -> List[Track]:
        max_results = config.PMS_DEFAULT_MAX_RESULTS
        candidates = self.section.searchTracks(
            title=query, maxresults=max_results
        )
        matched_tracks = self.find_best_tracks(query, candidates, artist)
        if not matched_tracks:
            return self.find_best_tracks(query, artist.tracks(), artist)

        if len(candidates) < max_results:
            return matched_tracks

        matched_title = matched_tracks[0].title
        all_title_candidates = self.section.searchTracks(
            title=matched_title, maxresults=None
        )
        complete_matches = self.find_best_tracks(
            matched_title, all_title_candidates, artist
        )
        return complete_matches or matched_tracks

    def _find_best_album_object(
        self, query: str, candidates: List[Album], artist: Artist
    ) -> Optional[Album]:
        artist_albums = [
            album for album in candidates
            if album.parentTitle
            and album.parentTitle.casefold() == artist.title.casefold()
        ]
        if not artist_albums:
            return None

        best_title = self.best_match(
            query, sorted({album.title for album in artist_albums})
        )
        if best_title is None:
            return None

        for album in artist_albums:
            if album.title == best_title:
                return album
        return None

    def find_best_album(
        self, query: str, candidates: List[Album], artist: Artist
    ) -> Optional[str]:
        matched_album = self._find_best_album_object(query, candidates, artist)
        return matched_album.title if matched_album is not None else None

    def _search_best_album_object(
        self, query: str, artist: Artist
    ) -> Optional[Album]:
        candidates = self.section.searchAlbums(
            title=query, maxresults=config.PMS_DEFAULT_MAX_RESULTS
        )
        matched_album = self._find_best_album_object(query, candidates, artist)
        if matched_album is not None:
            return matched_album

        return self._find_best_album_object(query, artist.albums(), artist)

    def search_best_album(self, query: str, artist: Artist) -> Optional[str]:
        matched_album = self._search_best_album_object(query, artist)
        return matched_album.title if matched_album is not None else None


#
# Plex API control
#
    def play_random_music (self) -> Response:
        """
        Plays a random selection of music tracks.
        This method searches for random tracks. If no tracks are found or an error
        occurs during the search, an appropriate response is returned. Otherwise,
        it clears the current playlist, adds the found tracks to the playlist, sets
        the playlist name, and starts playback.
        Returns:
            Response: The response object containing the result of the playback action.
        """

        self.logger.debug('In play_random_music()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get the music section
        response = self.load_music_section()
        if response is not None:
            return response

        # Search for random tracks
        try:
            plex_track_list = self.section.searchTracks(sort='random', maxresults=config.PMS_DEFAULT_MAX_RESULTS)
        except Exception as exception:
            speak_output = data[prompts.PMS_CONNECTION_ERROR]
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if len(plex_track_list) == 0:
            speak_output = data[prompts.PMS_TRACKS_SEARCH_EMPTY]
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).response

        playlist_name = data[prompts.PMS_PLNAME_RANDOM_MUSIC]
        self.clear_playlist()
        self.set_playlist_name(playlist_name)
        self.add_plex_tracks(plex_track_list)
        speak_output = self.get_playing_message(playlist_name)

        self.handler_input.response_builder.speak(speak_output)
        self.logger.info(speak_output)

        return self.start_playback()


    def play_music_by_artist (self) -> Response:
        """
        Plays a music selection by a specified artist.
        This method searches for music by the specified artist, sorted by popularity
        if available in the plex media server. If no tracks are found or an error
        occurs during the search, an appropriate response is returned. Otherwise,
        it clears the current playlist, adds the found tracks to the playlist, sets
        the playlist name, and starts playback.
        Returns:
            Response: The response object containing the result of the playback action.
        """

        self.logger.debug('In play_music_by_artist()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get variable(s) from intent
        artist_name = self._get_slot_text('artist')
        if artist_name is None:
            speak_output = data[prompts.SKILL_INTENT_SLOTS_MISSING]
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Get the music section
        response = self.load_music_section()
        if response is not None:
            return response

        try:
            matched_artist = self.search_best_artist(artist_name)
        except Exception as exception:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_ERROR].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if matched_artist is None:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_EMPTY].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Get a list the popular tracks by the artist
        plex_track_list = matched_artist.popularTracks()
        if len(plex_track_list) == 0:
            # No popular tracks, so look for any tracks
            plex_track_list = matched_artist.tracks()
            if len(plex_track_list) == 0:
                speak_output = data[prompts.PMS_TRACKS_SEARCH_EMPTY]
                return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        playlist_name = data[prompts.PMS_PLNAME_MUSIC_BY_ARTIST].format(
            matched_artist.title
        )
        self.clear_playlist()
        self.set_playlist_name(playlist_name)
        self.add_plex_tracks(plex_track_list)
        speak_output = self.get_playing_message(playlist_name)

        self.handler_input.response_builder.speak(speak_output)
        self.logger.info(speak_output)
        return self.start_playback()


    def play_song_by_artist (self) -> Response:
        """
        Play a specific song by a given artist.
        This method searches the specific song. If no track is found or an error
        occurs during the search, an appropriate response is returned. Otherwise,
        it clears the current playlist, adds the found tracks to the playlist, sets
        the playlist name, and starts playback.
        Returns:
            Response: The response object containing the result of the playback action.
        """

        self.logger.debug('In play_song_by_artist()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get variable(s) from intent
        artist_name = self._get_slot_text('artist')
        song_name = self._get_slot_text('song')
        if artist_name is None or song_name is None:
            speak_output = data[prompts.SKILL_INTENT_SLOTS_MISSING]
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Get the music section
        response = self.load_music_section()
        if response is not None:
            return response
        
        try:
            matched_artist = self.search_best_artist(artist_name)
        except Exception as exception:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_ERROR].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if matched_artist is None:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_EMPTY].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        try:
            matching_tracks = self.search_best_tracks(song_name, matched_artist)
        except Exception as exception:
            speak_output = data[prompts.PMS_SONG_SEARCH_ERROR].format(
                song=escape_ssml_text(song_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if not matching_tracks:
            speak_output = data[prompts.PMS_SONG_SEARCH_EMPTY].format(
                song=escape_ssml_text(song_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Search for the track object
        try:
            if len(matching_tracks) == 1:
                plex_track = matching_tracks[0]
            else:
                # If there are multiple matching tracks, use the following selection criteria:
                #   1. Select the track with the highest user rating (if available).
                #   2. If multiple tracks have the same highest user rating, select the track with the highest popularity (ratingCount).
                #   3. If there are still multiple tracks, select the track with the earliest release date (originallyAvailableAt).

                selection_candidates = matching_tracks
                selected_track = None

                rated_tracks = [
                    track for track in selection_candidates
                    if track.userRating is not None
                ]
                if rated_tracks:
                    highest_user_rating = max(track.userRating for track in rated_tracks)
                    top_rated_tracks = [
                        track for track in rated_tracks
                        if track.userRating == highest_user_rating
                    ]
                    if len(top_rated_tracks) == 1:
                        selected_track = top_rated_tracks[0]
                    else:
                        selection_candidates = top_rated_tracks

                if selected_track is None:
                    popular_tracks = [
                        track for track in selection_candidates
                        if getattr(track, "ratingCount", None) is not None
                        and track.ratingCount > 0
                    ]
                    if popular_tracks:
                        highest_popularity = max(track.ratingCount for track in popular_tracks)
                        top_popular_tracks = [
                            track for track in popular_tracks
                            if track.ratingCount == highest_popularity
                        ]
                        if len(top_popular_tracks) == 1:
                            selected_track = top_popular_tracks[0]
                        else:
                            selection_candidates = top_popular_tracks

                if selected_track is not None:
                    plex_track = selected_track
                else:
                    album_dates = {}

                    def _track_release_date(track: Track) -> datetime:
                        cache_key = getattr(track, "parentRatingKey", None)
                        if cache_key is not None and cache_key in album_dates:
                            return album_dates[cache_key]
                        release_date = track.album().originallyAvailableAt or datetime.max
                        if cache_key is not None:
                            album_dates[cache_key] = release_date
                        return release_date

                    plex_track = min(selection_candidates, key=_track_release_date)
        except Exception as exception:
            speak_output = data[prompts.PMS_SONG_SEARCH_ERROR].format(
                song=escape_ssml_text(song_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        playlist_name = data[prompts.PMS_PLNAME_SONG].format(
            song=plex_track.title,
            artist=matched_artist.title,
        )
        self.clear_playlist()
        self.set_playlist_name(playlist_name)
        self.add_plex_track(plex_track)
        speak_output = self.get_playing_message(playlist_name)

        self.handler_input.response_builder.speak(speak_output)
        self.logger.info(speak_output)
        return self.start_playback()


    def play_album_by_artist (self) -> Response:
        """
        Play a specific album by a given artist.
        This method searches the specific album. If no tracks are found or an error
        occurs during the search, an appropriate response is returned. Otherwise,
        it clears the current playlist, adds the found tracks to the playlist, sets
        the playlist name, and starts playback.
        Returns:
            Response: The response object containing the result of the playback action.
        """

        self.logger.debug('In play_album_by_artist()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get variable(s) from intent
        artist_name = self._get_slot_text('artist')
        album_name = self._get_slot_text('album')
        if artist_name is None or album_name is None:
            speak_output = data[prompts.SKILL_INTENT_SLOTS_MISSING]
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Get the music section
        response = self.load_music_section()
        if response is not None:
            return response
        
        try:
            matched_artist = self.search_best_artist(artist_name)
        except Exception as exception:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_ERROR].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if matched_artist is None:
            speak_output = data[prompts.PMS_ARTIST_SEARCH_EMPTY].format(
                escape_ssml_text(artist_name)
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        try:
            matched_album = self._search_best_album_object(album_name, matched_artist)
        except Exception as exception:
            speak_output = data[prompts.PMS_ALBUM_SEARCH_ERROR].format(
                album=escape_ssml_text(album_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if matched_album is None:
            speak_output = data[prompts.PMS_ALBUM_SEARCH_EMPTY].format(
                album=escape_ssml_text(album_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Load tracks directly from the matched Album object
        try:
            plex_track_list = matched_album.tracks()
        except NotFound  as exception:
            speak_output = data[prompts.PMS_ALBUM_SEARCH_EMPTY].format(
                album=escape_ssml_text(album_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response
        except Exception as exception:
            speak_output = data[prompts.PMS_ALBUM_SEARCH_ERROR].format(
                album=escape_ssml_text(album_name),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if len(plex_track_list) == 0:
            speak_output = data[prompts.PMS_ALBUM_SEARCH_EMPTY].format(
                album=escape_ssml_text(matched_album.title),
                artist=escape_ssml_text(matched_artist.title),
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        playlist_name = data[prompts.PMS_PLNAME_ALBUM].format(
            album=matched_album.title,
            artist=matched_artist.title,
        )
        self.clear_playlist()
        self.set_playlist_name(playlist_name)
        self.add_plex_tracks(plex_track_list)
        speak_output = self.get_playing_message(playlist_name)

        self.handler_input.response_builder.speak(speak_output)
        self.logger.info(speak_output)
        return self.start_playback()


    def play_playlist (self) -> Response:
        """
        Play a plex playlist.
        This method searches for a specific playlist. If no playlist is found or an error
        occurs during the search, an appropriate response is returned. Otherwise,
        it clears the current playlist, adds the found tracks to the playlist, sets
        the playlist name, and starts playback.
        Returns:
            Response: The response object containing the result of the playback action.
        """

        self.logger.debug('In play_playlist()')

        # get localization data
        data = self.handler_input.attributes_manager.request_attributes["_"]

        # Get variable(s) from intent
        requested_playlist = self._get_slot_text('playlist')
        if requested_playlist is None:
            speak_output = data[prompts.SKILL_INTENT_SLOTS_MISSING]
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        # Get the music section
        response = self.load_music_section()
        if response is not None:
            return response
        
        # Get the playlist object
        try:
            playlist_obj = self.section.playlist(title=requested_playlist)
            plex_track_list = playlist_obj.fetchItems(
                f"{playlist_obj.key}/items", maxresults=config.PMS_DEFAULT_MAX_RESULTS
            )
        except NotFound  as exception:
            speak_output = data[prompts.PMS_PLAYLIST_SEARCH_EMPTY].format(
                escape_ssml_text(requested_playlist)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response
        except Exception as exception:
            speak_output = data[prompts.PMS_PLAYLIST_SEARCH_ERROR].format(
                escape_ssml_text(requested_playlist)
            )
            self.logger.error(exception)
            return self.handler_input.response_builder.speak(speak_output).response

        if len(plex_track_list) == 0:
            speak_output = data[prompts.PMS_PLAYLIST_EMPTY].format(
                escape_ssml_text(requested_playlist)
            )
            self.logger.error(speak_output)
            return self.handler_input.response_builder.speak(speak_output).ask(speak_output).response

        playlist_name = data[prompts.PMS_PLNAME_PLAYLIST].format(
            requested_playlist
        )
        self.clear_playlist()
        self.set_playlist_name(playlist_name)
        self.add_plex_tracks(plex_track_list)
        speak_output = self.get_playing_message(playlist_name)

        self.handler_input.response_builder.speak(speak_output)
        self.logger.info(speak_output)
        return self.start_playback()