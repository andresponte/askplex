import json
import logging
import os
import sys
from copy import deepcopy
from pathlib import Path

import boto3
from urllib.parse import urlsplit

from ask_sdk_core.dispatch_components import AbstractRequestHandler, AbstractRequestInterceptor, AbstractResponseInterceptor, AbstractExceptionHandler
from ask_sdk_model.interfaces.audioplayer import PlayerActivity
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_core.utils import is_request_type, is_intent_name
from ask_sdk_core.skill_builder import CustomSkillBuilder

from ask_sdk_model import Response
from ask_sdk_dynamodb.adapter import DynamoDbAdapter

from askplex import config
from askplex import prompts
from askplex import controller


_LANGUAGE_STRINGS_PATH = (
    Path(__file__).resolve().parent / "askplex" / "language_strings.json"
)
with _LANGUAGE_STRINGS_PATH.open(encoding="utf-8") as language_prompts:
    _LANGUAGE_DATA = json.load(language_prompts)


# Setup Logging
logger = logging.getLogger(__name__)
logger.setLevel(config.SKILL_LOG_LEVEL)
handler = logging.StreamHandler(sys.stdout)
handler.setLevel(config.SKILL_LOG_LEVEL)
handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
logger.addHandler(handler)
controller.ensure_plex_token_log_filter(logger)

# Defining the database region, table name and dynamodb persistence adapter
ddb_region = os.environ.get('DYNAMODB_PERSISTENCE_REGION')
ddb_table_name = os.environ.get('DYNAMODB_PERSISTENCE_TABLE_NAME')
ddb_resource = boto3.resource('dynamodb', region_name=ddb_region)
dynamodb_adapter = DynamoDbAdapter(table_name=ddb_table_name, create_table=False, dynamodb_resource=ddb_resource)

DYNAMODB_SCHEMA = 0


class PersistenceSchemaError(ValueError):
    """Raised when persisted data cannot be safely interpreted or migrated."""


def _default_persistent_attributes():
    return {
        "pms_settings": {
            "max_results": config.PMS_DEFAULT_MAX_RESULTS,
            "section_name": config.PMS_DEFAULT_SECTION_NAME,
        },
        "playback_setting": {
            "loop": False,
            "shuffle": False,
        },
        "playback_info": {
            "playlist": {},
            "playlist_name": "",
            "play_order": [],
            "index": 0,
            "offset_in_ms": 0,
            "playback_index_changed": False,
            "next_stream_enqueued": False,
            "in_playback_session": False,
            "artist_radio_started": False,
            "playlist_truncated": False,
        },
    }


def _merge_missing_defaults(attributes, defaults, path=""):
    for key, default_value in defaults.items():
        attribute_path = f"{path}.{key}" if path else key
        if key not in attributes:
            attributes[key] = deepcopy(default_value)
        elif isinstance(default_value, dict):
            current_value = attributes[key]
            if not isinstance(current_value, dict):
                raise PersistenceSchemaError(
                    f"Cannot migrate persisted attribute {attribute_path!r}: "
                    "expected a map"
                )
            _merge_missing_defaults(current_value, default_value, attribute_path)


logger.info('Starting AskPlex...')


#
# Handler Classes
#
class CheckAudioInterfaceHandler(AbstractRequestHandler):
    """
    Check if device supports audio play.
    This can be used as the first handler to be checked, before invoking
    other handlers, thus making the skill respond to unsupported devices
    without doing much processing.
    Returns:
        Response: The response object with the spoken output for unsupported devices.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        if handler_input.request_envelope.context.system.device:
            # Since skill events won't have device information
            return handler_input.request_envelope.context.system.device.supported_interfaces.audio_player is None
        else:
            return False

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In CheckAudioInterfaceHandler()')

        # get localization data
        data = handler_input.attributes_manager.request_attributes["_"]

        speak_output = data[prompts.SKILL_DEVICE_NOT_SUPPORTED]
        logger.info(speak_output)

        handler_input.response_builder.speak(speak_output).set_should_end_session(True)
        return handler_input.response_builder.response


class SessionEndedRequestHandler(AbstractRequestHandler):
    """
    Handler for the session ended request.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In SessionEndedRequestHandler()")
        logger.info("Session ended with reason: {}".format(handler_input.request_envelope.request.reason))
        return handler_input.response_builder.response


class ExceptionEncounteredHandler(AbstractRequestHandler):
    """
    Handler for the 'System.ExceptionEncountered' request.
    Logs the error details reported by Alexa and returns an empty response.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("System.ExceptionEncountered")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        request = handler_input.request_envelope.request
        error = getattr(request, "error", None)
        cause = getattr(request, "cause", None)
        logger.error(
            "Received System.ExceptionEncountered (error.type=%s, cause.request_id=%s)",
            getattr(error, "type", None) or "unknown",
            getattr(cause, "request_id", None) or "unknown",
        )
        return handler_input.response_builder.response


class LaunchRequestHandler(AbstractRequestHandler):
    """
    Handler for a launch request" and "AMAZON.NavigateHomeIntent" intent.
    This method checks if the audioplayer is currently playing a track provided
    by this skill. If so, it replies with the current track details. Otherwise, it will
    check if there is a previous playback session and ask the used for resuming.
    Returns:
        Response: The response object with the spoken current track information
        if it is already playing music, a question for resuming the playback of
        previous session, or the welcome message.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return (
            is_request_type('LaunchRequest')(handler_input) or
            is_intent_name('AMAZON.NavigateHomeIntent')(handler_input)
        )

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In LaunchRequestHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")
        player_controller = controller.Controller(logger, handler_input)
        current_track = None

        # Check if there is a previous playback currently playing
        if playback_info.get("in_playback_session"):
            current_track = player_controller.get_current_track()
            audio_player = getattr(
                handler_input.request_envelope.context, "audio_player", None
            )
            if current_track is not None and audio_player is not None:
                player_activity = getattr(audio_player, "player_activity", None)
                player_token = getattr(audio_player, "token", None)
                current_track_id = current_track.get("id")

                if player_activity == PlayerActivity.PLAYING and player_token == current_track_id:
                    return player_controller.retrieve_track_details()

        # get localization data
        data = handler_input.attributes_manager.request_attributes["_"]

        persistence_attr = handler_input.attributes_manager.persistent_attributes
        session_attr = handler_input.attributes_manager.session_attributes
        playback_info = persistence_attr.get("playback_info")

        if (
            not playback_info.get("in_playback_session")
            or playback_info.get("artist_radio_started")
        ):
            speak_output = data[prompts.SKILL_WELCOME]
            reprompt = data[prompts.SKILL_WELCOME_REPROMPT]
            session_attr["request"]="action"
        else:
            current_track_title = (
                current_track.get("title") if current_track else None
            )
            current_track_artist = (
                current_track.get("artist") if current_track else None
            )
            if current_track_title and current_track_artist:
                resume_label = data[prompts.PMS_PLNAME_SONG].format(
                    song=controller.escape_ssml_text(current_track_title),
                    artist=controller.escape_ssml_text(current_track_artist),
                )
            else:
                resume_label = controller.escape_ssml_text(
                    playback_info.get("playlist_name")
                )
            speak_output = data[prompts.SKILL_WELCOME_PLAYBACK].format(
                resume_label
            )
            reprompt = data[prompts.SKILL_WELCOME_PLAYBACK_REPROMPT]
            session_attr["request"]="resume"

        logger.info(speak_output)

        handler_input.response_builder.speak(speak_output).ask(reprompt)
        return handler_input.response_builder.response


class YesHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.YesIntent' intent.
    This method answers the question "Would you like to resume?", so it
    resumes the playback.
    Returns:
        Response: The response object with the play directive and the current track
        in audio item format. If there is no current track, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.YesIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In YesHandler()')
        session_attr = handler_input.attributes_manager.session_attributes

        if session_attr.get("request") == "resume":
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.resume_playback()

        return handler_input.response_builder.response


class NoHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.NoIntent' intent.
    This method answers the question "Would you like to resume?", so it
    ask the user for the next action.
    Returns:
        Response: The response object containing the spoken question for the next action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.NoIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In NoHandler()')
        session_attr = handler_input.attributes_manager.session_attributes

        if session_attr.get("request") == "resume":
            # get localization data
            data = handler_input.attributes_manager.request_attributes["_"]
            persistence_attr = handler_input.attributes_manager.persistent_attributes
            playback_info = persistence_attr.get("playback_info")

            player_controller = controller.Controller(logger, handler_input)
            player_controller.clear_playlist()
            if playback_info.get("in_playback_session") is not False:
                playback_info["in_playback_session"] = False
                controller.mark_persistent_attributes_dirty(handler_input)

            session_attr["request"]="action"
            speak_output = data[prompts.SKILL_WELCOME_REPROMPT]
            handler_input.response_builder.speak(speak_output).ask(speak_output)

        return handler_input.response_builder.response


class HelpIntentHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.HelpIntent' intent.
    This method provides a help message to the user.
    Returns:
        Response: The response object containing the spoken help message.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.HelpIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In HelpIntentHandler()')

        # get localization data
        data = handler_input.attributes_manager.request_attributes["_"]

        speak_output = data[prompts.SKILL_HELP]
        logger.info(speak_output)

        handler_input.response_builder.speak(speak_output).set_should_end_session(True)
        return handler_input.response_builder.response


#
# AudioPlayer Handlers
#
class ResumePlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.ResumeIntent' intent and PlayCommand from player controls,
    such as a button on a device, a remote control, or tap controls on an Alexa-enabled
    device with a screen
    Returns:
        Response: The response object with the play directive and the current track
        in audio item format. If there are no more tracks, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return (is_intent_name('AMAZON.ResumeIntent')(handler_input) or
                is_request_type('PlaybackController.PlayCommandIssued')(handler_input))

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In ResumePlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.resume_playback()

        return handler_input.response_builder.response


class StartOverPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.StartOverIntent' intent.
    Returns:
        Response: The response object with the play directive and the current track
        in audio item format. If there are no more tracks, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.StartOverIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In StartOverPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.start_playback()

        return handler_input.response_builder.response


class PausePlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.StopIntent', 'AMAZON.CancelIntent' or 'AMAZON.PauseIntent' intents
    and PlayCommand from player controls, such as a button on a device, a remote control, or
    tap controls on an Alexa-enabled device with a screen
    Returns:
        Response: The response object with the stop directive.
    """

    def can_handle(self, handler_input: HandlerInput) -> bool:
        # type: (HandlerInput) -> bool
        return (is_intent_name('AMAZON.StopIntent')(handler_input) or
                is_intent_name('AMAZON.CancelIntent')(handler_input) or
                is_intent_name('AMAZON.PauseIntent')(handler_input) or
                is_request_type('PlaybackController.PauseCommandIssued')(handler_input))

    def handle(self, handler_input: HandlerInput) -> Response:
        # type: (HandlerInput) -> Response
        logger.debug('In PausePlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.pause_playback()

        return handler_input.response_builder.response


class PreviousPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.PreviousIntent' intent and PreviousCommand from player controls,
    such as a button on a device, a remote control, or tap controls on an Alexa-enabled
    device with a screen
    Returns:
        Response: The response object with the play directive and the previous track
        in audio item format. If there are no more tracks, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return (is_intent_name('AMAZON.PreviousIntent')(handler_input) or
                is_request_type('PlaybackController.PreviousCommandIssued')(handler_input))

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PreviousPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.previous_playback()

        return handler_input.response_builder.response


class NextPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.NextIntent' intent and NextCommand from player controls,
    such as a button on a device, a remote control, or tap controls on an Alexa-enabled
    device with a screen
    Returns:
        Response: The response object with the play directive and the next track
        in audio item format. If there are no more tracks, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return (is_intent_name('AMAZON.NextIntent')(handler_input) or
                is_request_type('PlaybackController.NextCommandIssued')(handler_input))

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In NextPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.next_playback()

        return handler_input.response_builder.response


class ShuffleOnPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.ShuffleOnIntent' intent.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.ShuffleOnIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In ShuffleOnPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.shuffle_playback(True)

        return handler_input.response_builder.response


class ShuffleOffPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.ShuffleOffIntent' intent.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.ShuffleOffIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In ShuffleOffPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.shuffle_playback(False)

        return handler_input.response_builder.response


class LoopOnPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.LoopOnIntent' intent.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.LoopOnIntent')(handler_input)
    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In LoopOnPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.loop_playback(True)

        return handler_input.response_builder.response


class LoopOffPlaybackHandler(AbstractRequestHandler):
    """
    Handler for the 'AMAZON.LoopOffIntent' intent.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('AMAZON.LoopOffIntent')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In LoopOffPlaybackHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            return player_controller.loop_playback(False)

        return handler_input.response_builder.response


class PlaybackStartedHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackStarted' event.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type('AudioPlayer.PlaybackStarted')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info('Received AudioPlayer.PlaybackStarted')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.playback_started()


class PlaybackStoppedHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackStopped' event.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type('AudioPlayer.PlaybackStopped')(handler_input)

    def handle(self, handler_input: HandlerInput) -> Response:
        # type: (HandlerInput) -> Response
        logger.info('Received AudioPlayer.PlaybackStopped')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.playback_stopped()


class PlaybackNearlyFinishedHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackNearlyFinished' event.
    Returns:
        Response: The response object with the enqueue directive and the next track
        in audio item format. If there are no more tracks, the response object is empty.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type('AudioPlayer.PlaybackNearlyFinished')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info('Received AudioPlayer.PlaybackNearlyFinished')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.playback_nearly_finished()


class PlaybackFinishedHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackFinished' event.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type('AudioPlayer.PlaybackFinished')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info('Received AudioPlayer.PlaybackFinished')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.playback_finished()


class PlaybackFailedEventHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackFailed' event.
    Returns:
        Response: The response object with no output speech.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type('AudioPlayer.PlaybackFailed')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        request = handler_input.request_envelope.request
        error = getattr(request, "error", None)
        error_type = getattr(error, "type", None) or "unknown"
        logger.error(
            "Received AudioPlayer.PlaybackFailed (error.type=%s)",
            error_type,
        )
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.playback_failed()


#
# Custom Intents
#
class PlaybackSongDetailsHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaybackSongDetails' intent.
    Returns:
        Response: The response object containing the spoken output with the track details.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlaybackSongDetails')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlaybackSongDetailsHandler()')
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        playback_info = persistence_attr.get("playback_info")

        if playback_info.get("in_playback_session"):
            player_controller = controller.Controller(logger, handler_input)
            current_track = player_controller.get_current_track()

            audio_player = getattr(
                handler_input.request_envelope.context, "audio_player", None
            )
            if current_track is not None and audio_player is not None:
                player_activity = getattr(audio_player, "player_activity", None)
                player_token = getattr(audio_player, "token", None)
                current_track_id = current_track.get("id")

                if player_activity == PlayerActivity.PLAYING and player_token == current_track_id:
                    return player_controller.retrieve_track_details()

        return handler_input.response_builder.response


class PlayRandomMusicHandler(AbstractRequestHandler):
    """
    Handler for the 'PlayRandomMusic' intent.
    Returns:
        Response: The response object containing the result of the playback action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlayRandomMusic')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlayRandomMusicHandler()')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.play_random_music()


class PlayMusicByArtistHandler(AbstractRequestHandler):
    """
    Handler for the 'PlayMusicByArtist' intent.
    Returns:
        Response: The response object containing the result of the playback action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlayMusicByArtist')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlayMusicByArtistHandler()')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.play_music_by_artist()


class PlaySongByArtistHandler(AbstractRequestHandler):
    """
    Handler for the 'PlaySongByArtist' intent.
    Returns:
        Response: The response object containing the result of the playback action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlaySongByArtist')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlaySongByArtistHandler()')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.play_song_by_artist()


class PlayAlbumByArtistHandler(AbstractRequestHandler):
    """
    Handler for the 'PlayAlbumByArtist' intent.
    Returns:
        Response: The response object containing the result of the playback action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlayAlbumByArtist')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlayAlbumByArtistHandler()')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.play_album_by_artist()


class PlayPlaylistHandler(AbstractRequestHandler):
    """
    Handler for the 'PlayPlaylist' intent.
    Returns:
        Response: The response object containing the result of the playback action.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name('PlayPlaylist')(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.debug('In PlayPlaylistHandler()')
        player_controller = controller.Controller(logger, handler_input)
        return player_controller.play_playlist()


#
# Exception Handers
#
class CatchAllExceptionHandler(AbstractExceptionHandler):
    """
    Handler for the exceptions.
    Returns:
        None.
    """

    def can_handle(self, handler_input, exception):
        # type: (HandlerInput, Exception) -> bool
        return True

    def handle(self, handler_input, exception):
        # type: (HandlerInput, Exception) -> Response
        logger.info("In CatchAllExceptionHandler()")
        logger.error(exception, exc_info=True)

        request = getattr(
            getattr(handler_input, "request_envelope", None), "request", None
        )
        request_type = getattr(request, "object_type", None) or ""
        if isinstance(request_type, str) and (
            request_type.startswith(("AudioPlayer.", "PlaybackController."))
            or request_type in {"System.ExceptionEncountered", "SessionEndedRequest"}
        ):
            return handler_input.response_builder.response

        # get localization data
        request_attributes = getattr(
            getattr(handler_input, "attributes_manager", None),
            "request_attributes",
            None,
        ) or {}
        data = request_attributes.get("_") or _LANGUAGE_DATA["en"]

        speak_output = data[prompts.SKILL_EXCEPTION]
        handler_input.response_builder.speak(speak_output).set_should_end_session(True)

        return handler_input.response_builder.response


#
# Request Interceptors
#
class LocalizationInterceptor(AbstractRequestInterceptor):
    """
    Interceptor for loading the locale specific data.
    Returns:
        None.
    """

    def process(self, handler_input):
        locale = getattr(handler_input.request_envelope.request, "locale", None)
        if not isinstance(locale, str) or not locale:
            locale = "en-US"
        logger.info("Locale is: {}".format(locale))
        
        data = _LANGUAGE_DATA.get(locale)
        if data is None:
            language = locale.split("-", 1)[0].lower()
            data = _LANGUAGE_DATA.get(language)
        if data is None:
            data = _LANGUAGE_DATA["en"]

        handler_input.attributes_manager.request_attributes["_"] = data


class RequestLogger(AbstractRequestInterceptor):
    """
    Interceptor for logging the alexa requests.
    Returns:
        None.
    """

    def process(self, handler_input):
        # type: (HandlerInput) -> None
        request = handler_input.request_envelope.request
        logger.debug("Alexa Request received (type=%s)", type(request).__name__)


class LoadPersistenceAttributesRequestInterceptor(AbstractRequestInterceptor):
    """
    Interceptor for checking the database schema and loading default data if needed.
    Returns:
        None.
    """

    def process(self, handler_input):
        # type: (HandlerInput) -> None
        persistence_attr = handler_input.attributes_manager.persistent_attributes
        request_attributes = handler_input.attributes_manager.request_attributes
        request_attributes[controller.PERSISTENT_ATTRIBUTES_DIRTY_KEY] = False

        defaults = _default_persistent_attributes()
        if not persistence_attr:
            persistence_attr.update(defaults)
            persistence_attr["schema"] = DYNAMODB_SCHEMA
            controller.mark_persistent_attributes_dirty(handler_input)
            logger.debug("Controller's default settings loaded")
            return

        if "schema" not in persistence_attr:
            migrated_attributes = deepcopy(persistence_attr)
            _merge_missing_defaults(migrated_attributes, defaults)
            controller.strip_plex_tokens_from_playlist(
                migrated_attributes["playback_info"]["playlist"]
            )
            migrated_attributes["schema"] = DYNAMODB_SCHEMA
            persistence_attr.update(migrated_attributes)
            controller.mark_persistent_attributes_dirty(handler_input)
            logger.info(
                "Migrated unversioned persistence attributes to schema %s",
                DYNAMODB_SCHEMA,
            )
            return

        schema = persistence_attr["schema"]
        try:
            schema_version = int(schema)
        except (TypeError, ValueError, OverflowError) as exception:
            raise PersistenceSchemaError(
                f"Invalid persistence schema {schema!r}"
            ) from exception

        is_supported_schema = (
            not isinstance(schema, bool)
            and schema_version == DYNAMODB_SCHEMA
            and (isinstance(schema, str) or schema == schema_version)
        )
        if not is_supported_schema:
            raise PersistenceSchemaError(
                f"Unsupported persistence schema {schema!r}; "
                f"expected {DYNAMODB_SCHEMA}"
            )

        playback_info = persistence_attr.get("playback_info", {})
        playlist = playback_info.get("playlist", {})
        if controller.strip_plex_tokens_from_playlist(playlist):
            controller.mark_persistent_attributes_dirty(handler_input)


class ResponseLogger(AbstractResponseInterceptor):
    """
    Interceptor for logging the alexa responses.
    Returns:
        None.
    """

    def process(self, handler_input, response):
        # type: (HandlerInput, Response) -> None
        directives = getattr(response, "directives", None) or []
        play_directives = [
            directive
            for directive in directives
            if getattr(directive, "object_type", None) == "AudioPlayer.Play"
        ]
        if not play_directives:
            logger.info("Alexa response contains no AudioPlayer.Play directive")
        else:
            for directive in play_directives:
                audio_item = getattr(directive, "audio_item", None)
                stream = getattr(audio_item, "stream", None)
                url = getattr(stream, "url", None)
                if isinstance(url, str):
                    parsed_url = urlsplit(url)
                    scheme = parsed_url.scheme or "missing"
                    path = parsed_url.path.lower()
                    stream_source = (
                        "transcode"
                        if "/:/transcode/" in path
                        else "direct"
                    )
                    media_format = (
                        "mp3"
                        if path.endswith(".mp3")
                        else "hls"
                        if path.endswith(".m3u8")
                        else "other"
                    )
                else:
                    scheme = "missing"
                    media_format = "missing"
                    stream_source = "missing"
                logger.info(
                    "Alexa response includes AudioPlayer.Play (scheme=%s, format=%s, source=%s)",
                    scheme,
                    media_format,
                    stream_source,
                )


class SavePersistenceAttributesResponseInterceptor(AbstractResponseInterceptor):
    """
    Interceptor for saving the persistance data to the database.
    Returns:
        None.
    """

    def process(self, handler_input, response):
        # type: (HandlerInput, Response) -> None
        request_attributes = handler_input.attributes_manager.request_attributes
        dirty_key = controller.PERSISTENT_ATTRIBUTES_DIRTY_KEY
        if dirty_key not in request_attributes:
            logger.warning(
                "Persistent-attribute dirty flag missing; skipping automatic save"
            )
            return

        attributes_changed = request_attributes.pop(dirty_key)
        if attributes_changed:
            handler_input.attributes_manager.save_persistent_attributes()
        else:
            logger.debug("Persistent attributes unchanged; skipping DynamoDB write")


# Create custom skill
sb = CustomSkillBuilder(persistence_adapter = dynamodb_adapter)
# Register Intent Handlers
sb.add_request_handler(CheckAudioInterfaceHandler())
sb.add_request_handler(SessionEndedRequestHandler())
sb.add_request_handler(ExceptionEncounteredHandler())
sb.add_request_handler(LaunchRequestHandler())
sb.add_request_handler(YesHandler())
sb.add_request_handler(NoHandler())
sb.add_request_handler(HelpIntentHandler())
sb.add_request_handler(ResumePlaybackHandler())
sb.add_request_handler(StartOverPlaybackHandler())
sb.add_request_handler(PausePlaybackHandler())
sb.add_request_handler(PreviousPlaybackHandler())
sb.add_request_handler(NextPlaybackHandler())
sb.add_request_handler(ShuffleOnPlaybackHandler())
sb.add_request_handler(ShuffleOffPlaybackHandler())
sb.add_request_handler(LoopOnPlaybackHandler())
sb.add_request_handler(LoopOffPlaybackHandler())
sb.add_request_handler(PlaybackStartedHandler())
sb.add_request_handler(PlaybackStoppedHandler())
sb.add_request_handler(PlaybackNearlyFinishedHandler())
sb.add_request_handler(PlaybackFinishedHandler())
sb.add_request_handler(PlaybackFailedEventHandler())
sb.add_request_handler(PlaybackSongDetailsHandler())
sb.add_request_handler(PlayRandomMusicHandler())
sb.add_request_handler(PlayMusicByArtistHandler())
sb.add_request_handler(PlayAlbumByArtistHandler())
sb.add_request_handler(PlaySongByArtistHandler())
sb.add_request_handler(PlayPlaylistHandler())
sb.add_exception_handler(CatchAllExceptionHandler())
# Register Interceptors
sb.add_global_request_interceptor(LocalizationInterceptor())
sb.add_global_request_interceptor(RequestLogger())
sb.add_global_request_interceptor(LoadPersistenceAttributesRequestInterceptor())
sb.add_global_response_interceptor(ResponseLogger())
sb.add_global_response_interceptor(SavePersistenceAttributesResponseInterceptor())


lambda_handler = sb.lambda_handler()
logger.info('AskPlex Ready!')