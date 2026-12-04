# pip install speechmatics-rt
# Requires the SPEECHMATICS_API_KEY environment variable.
#
# Example CLI commands:
# ros2 run audio_processing asr_speechmatics --ros-args -p language:=en

import asyncio
import logging
import math
import os
import threading
import traceback

import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
from std_msgs.msg import Bool, String
from audio_common_msgs.msg import AudioStamped

from audio_processing.audio_helper import to_int16_array, to_pcm_s16le


class SpeechmaticsNode(Node):

    def __init__(self):
        super().__init__('asr_speechmatics')

        # publishers
        self.speech_final_pub = self.create_publisher(String, '/user_speech', 0)
        self.speech_partial_pub = self.create_publisher(String, '/user_speech_partial', 0)

        # subscribers
        self.create_subscription(AudioStamped, 'audio', self.audio_callback,
                                 qos_profile_sensor_data)
        # TRANSIENT_LOCAL: receive the current /robot_speaking state even if
        # tts_speechmatics published it before this node started.
        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.create_subscription(Bool, '/robot_speaking', self.robot_speaking_callback, latched)

        self.declare_parameter('url', '')
        self.declare_parameter('language', 'en')
        self.declare_parameter('model', 'standard')
        self.declare_parameter('enable_partials', True)
        self.declare_parameter('sample_rate', 16000)
        self.declare_parameter('chunk_size', 4096)
        self.declare_parameter('sdk_log_level', 'INFO')
        self.declare_parameter('end_of_utterance_silence_trigger', 0.8)
        self.declare_parameter('max_delay', 4.0)
        self.declare_parameter('max_delay_mode', 'flexible')
        self.declare_parameter('buffer_seconds', 2.0)
        self.declare_parameter('self_speech_gate', 'mute')  # mute | off (Acoustic Echo Cancellation -AEC- mic)

        self._api_key = os.getenv('SPEECHMATICS_API_KEY')
        if not self._api_key:
            self.get_logger().warn("SPEECHMATICS_API_KEY is not set")
        self._url = self.get_parameter('url').value or None
        self._language = self.get_parameter('language').value
        self._model = self.get_parameter('model').value
        self._enable_partials = self.get_parameter('enable_partials').value
        self._sample_rate = self.get_parameter('sample_rate').value
        self._chunk_size = self.get_parameter('chunk_size').value
        self._eou_trigger = self.get_parameter('end_of_utterance_silence_trigger').value
        self._max_delay = self.get_parameter('max_delay').value
        self._max_delay_mode = self.get_parameter('max_delay_mode').value
        self._buffer_seconds = self.get_parameter('buffer_seconds').value
        self._self_speech_gate = self.get_parameter('self_speech_gate').value
        if self._self_speech_gate not in ('mute', 'off'):
            raise ValueError(
                f"self_speech_gate must be 'mute' or 'off', got {self._self_speech_gate!r}")
        self._robot_speaking = False
        # The SDK logs server rejections to a silent logger by default.
        logging.getLogger('speechmatics.rt').setLevel(
            self.get_parameter('sdk_log_level').value)

        self._loop = None
        self._queue = None
        self._dropped = 0

        self._validated = False
        self._stream_ok = False

        self._log_input_devices()
        self.get_logger().info("Speechmatics client initialized")

    def _log_input_devices(self):
        try:
            from speechmatics.rt import Microphone
        except Exception:
            self.get_logger().warn("speechmatics-rt not available, cannot list input devices")
            return

        self.get_logger().info("Available input devices:")
        for d in Microphone.list_devices():
            virtual = "  <-- virtual, may capture silence" if d['channels'] > 8 else ""
            self.get_logger().info(
                f"  [{d['index']}] {d['name']} (channels={d['channels']}){virtual}")

    def _validate_stream(self, info) -> bool:
        """Check the incoming stream against the configured parameters."""
        self.get_logger().info(
            f"Audio stream: rate={info.rate} channels={info.channels} "
            f"chunk={info.chunk} format={info.format}")

        ok = True
        if info.rate != self._sample_rate:
            self.get_logger().error(
                f"Sample rate mismatch: stream={info.rate} configured={self._sample_rate}")
            ok = False
        if info.chunk != self._chunk_size:
            self.get_logger().error(
                f"Chunk mismatch: stream={info.chunk} configured={self._chunk_size}; "
                "the audio queue is sized for the configured value")
            ok = False
        if info.channels != 1:
            self.get_logger().error(
                "Speechmatics accepts mono only; audio_capturer_node with -p channels:=1")
            ok = False

        if not ok:
            self.get_logger().error("Audio stream rejected, no transcription will be sent")
        return ok

    def audio_callback(self, msg):
        if self._loop is None:
            return  # event loop not running yet — drop

        if not self._validated:
            self._validated = True  # set first so validation runs exactly once
            self._stream_ok = self._validate_stream(msg.audio.info)
        if not self._stream_ok:
            return

        samples = to_int16_array(msg.audio.audio_data, msg.audio.info.format)
        chunk = to_pcm_s16le(samples)
        if self._robot_speaking and self._self_speech_gate == 'mute':
            # Silence, not a dropped chunk: keeps the stream continuous for the ASR.
            chunk = bytes(len(chunk))
        self._loop.call_soon_threadsafe(self._enqueue, chunk)

    def robot_speaking_callback(self, msg: Bool):
        self._robot_speaking = msg.data

    def _enqueue(self, chunk):
        """Queue one chunk. Runs on the asyncio loop thread only."""
        if self._queue.full():
            self._queue.get_nowait()  # drop oldest, stay near real time
            self._dropped += 1
            self.get_logger().warn(
                f"Audio queue full, dropped {self._dropped} chunks",
                throttle_duration_sec=5.0)
        self._queue.put_nowait(chunk)

    def publish_final(self, text):
        self.speech_final_pub.publish(String(data=text))
        self.get_logger().info(f"Topic: {self.speech_final_pub.topic_name} msg: {text}")

    def publish_partial(self, text):
        self.speech_partial_pub.publish(String(data=text))
        self.get_logger().debug(f"Topic: {self.speech_partial_pub.topic_name} msg: {text}")

    async def run(self):
        self._loop = asyncio.get_running_loop()
        # Size the queue by duration: each message holds chunk_size frames,
        # so buffer_seconds of audio is (buffer_seconds * rate / chunk_size) messages.
        maxsize = max(1, math.ceil(
            self._buffer_seconds * self._sample_rate / self._chunk_size))
        self._queue = asyncio.Queue(maxsize=maxsize)
        self.get_logger().info(
            f"Audio queue: {maxsize} chunks = {self._buffer_seconds:.1f} s "
            f"at {self._chunk_size} frames/chunk, {self._sample_rate} Hz")

        from speechmatics.rt import (
            AsyncClient, AudioEncoding, AudioFormat, AuthenticationError,
            ConversationConfig, Model, ServerMessageType, TranscriptionConfig,
            TranscriptionError, TranscriptResult,
        )

        audio_format = AudioFormat(
            encoding=AudioEncoding.PCM_S16LE,
            sample_rate=self._sample_rate,
            chunk_size=self._chunk_size,
        )
        transcription_config = TranscriptionConfig(
            language=self._language,
            model=Model(self._model),
            enable_partials=self._enable_partials,
            max_delay=self._max_delay,
            max_delay_mode=self._max_delay_mode,
            conversation_config=ConversationConfig(
                end_of_utterance_silence_trigger=self._eou_trigger),
        )

        try:
            async with AsyncClient(api_key=self._api_key, url=self._url) as client:

                @client.on(ServerMessageType.ADD_TRANSCRIPT)
                def handle_final(message):
                    transcript = TranscriptResult.from_message(message).metadata.transcript
                    if transcript:
                        self.publish_final(transcript)

                @client.on(ServerMessageType.END_OF_UTTERANCE)
                def handle_eou(message):
                    # Debug only: shows where the server segments utterances.
                    self.get_logger().debug(f"EndOfUtterance: {message}")

                @client.on(ServerMessageType.ADD_PARTIAL_TRANSCRIPT)
                def handle_partial(message):
                    transcript = TranscriptResult.from_message(message).metadata.transcript
                    if transcript:
                        self.publish_partial(transcript)

                await client.start_session(
                    transcription_config=transcription_config, audio_format=audio_format)

                while rclpy.ok():
                    try:
                        chunk = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue  # silent topic — loop back and recheck rclpy.ok()
                    await client.send_audio(chunk)

        except AuthenticationError as exc:
            self.get_logger().error(f"Speechmatics authentication failed, check api_key: {exc}")
        except TranscriptionError as exc:
            # The server accepted the socket then rejected StartRecognition,
            # e.g. a bad key or an endpoint the account cannot use.
            self.get_logger().error(
                f"Speechmatics rejected the session: {exc} "
                f"(endpoint: {self._url or 'SDK default'})")
        except (asyncio.TimeoutError, TimeoutError) as exc:
            # Distinct types before Python 3.11, so both are listed.
            self.get_logger().error(
                f"Timed out reaching Speechmatics: {type(exc).__name__}: {exc} "
                f"(endpoint: {self._url or 'SDK default'})")


def main(args=None):
    logging.basicConfig(
        level=logging.INFO, format='[speechmatics] %(levelname)s: %(message)s')
    rclpy.init(args=args)
    node = SpeechmaticsNode()
    spin_thread = threading.Thread(target=rclpy.spin, args=(node,), daemon=True)
    spin_thread.start()

    try:
        asyncio.run(node.run())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        node.get_logger().error(
            f"asr_speechmatics failed: {type(exc).__name__}: {exc}\n"
            f"{traceback.format_exc()}")
    finally:
        rclpy.shutdown()
        spin_thread.join(timeout=2.0)
        node.destroy_node()


if __name__ == '__main__':
    main()
