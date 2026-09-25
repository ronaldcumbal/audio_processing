# pip install speechmatics-rt
# Requires the SPEECHMATICS_API_KEY environment variable.
#
# Example CLI commands:
# ros2 run audio_processing stt_speechmatics --ros-args -p language:=en

import asyncio
import logging
import os
import threading
import traceback

import rclpy
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from std_msgs.msg import String
from audio_common_msgs.msg import AudioStamped

from audio_processing.audio_helper import to_int16_array, to_pcm_s16le


class TranscriptCache:
    def __init__(self, node):
        self.node = node
        self.transcript_latest = ""
        self.transcript_buffer = []
        self.lock = threading.Lock()

    def update(self, utterance: str):
        with self.lock:
            self.transcript_latest = utterance
            self.transcript_buffer.append(utterance)

    def get_last_utterance(self):
        with self.lock:
            return self.transcript_latest

    def validate_completeness(self) -> str:
        with self.lock:
            if self.transcript_buffer:
                if "." in self.transcript_latest[-2:]: 
                    utts_str = " ".join(self.transcript_buffer)
                    self.transcript_buffer.clear()
                    return utts_str
                else:
                    return None
            else:
                # self.node.get_logger().warn("No user utterances available")
                return None


class SpeechmaticsNode(Node):

    def __init__(self):
        super().__init__('stt_speechmatics')

        # publishers
        self.speech_final_pub = self.create_publisher(String, '/user_speech', 0)
        self.speech_partial_pub = self.create_publisher(String, '/user_speech_partial', 0)

        # subscribers
        self.create_subscription(AudioStamped, 'audio', self.audio_callback,
                                 qos_profile_sensor_data)

        self.declare_parameter('url', '')
        self.declare_parameter('language', 'en')
        self.declare_parameter('model', 'enhanced')
        self.declare_parameter('enable_partials', True)
        self.declare_parameter('sample_rate', 16000)
        self.declare_parameter('chunk_size', 4096)
        self.declare_parameter('sdk_log_level', 'INFO')

        self._api_key = os.getenv('SPEECHMATICS_API_KEY')
        if not self._api_key:
            self.get_logger().warn("SPEECHMATICS_API_KEY is not set")
        self._url = self.get_parameter('url').value or None
        self._language = self.get_parameter('language').value
        self._model = self.get_parameter('model').value
        self._enable_partials = self.get_parameter('enable_partials').value
        self._sample_rate = self.get_parameter('sample_rate').value
        self._chunk_size = self.get_parameter('chunk_size').value
        # The SDK logs server rejections to a silent logger by default.
        logging.getLogger('speechmatics.rt').setLevel(
            self.get_parameter('sdk_log_level').value)

        self._loop = None
        self._queue = None
        self._dropped = 0

        self._validated = False
        self._stream_ok = False

        self.transcript_cache = TranscriptCache(self)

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
            self.get_logger().info(f"  [{d['index']}] {d['name']} (channels={d['channels']})")

    def _validate_stream(self, info) -> bool:
        """Check the incoming stream against the configured parameters."""
        self.get_logger().info(
            f"Audio stream: rate={info.rate} channels={info.channels} format={info.format}")

        ok = True
        if info.rate != self._sample_rate:
            self.get_logger().error(
                f"Sample rate mismatch: stream={info.rate} configured={self._sample_rate}")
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
        self._loop.call_soon_threadsafe(self._enqueue, chunk)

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
        # The capturer sends 512 frames every 32 ms, so ~31 msgs/sec:
        # maxsize=32 is roughly one second of buffer.
        self._queue = asyncio.Queue(maxsize=32)

        from speechmatics.rt import (
            AsyncClient, AudioEncoding, AudioFormat, AuthenticationError,
            Model, ServerMessageType, TranscriptionConfig, TranscriptionError,
            TranscriptResult,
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
        )

        try:
            async with AsyncClient(api_key=self._api_key, url=self._url) as client:

                @client.on(ServerMessageType.ADD_TRANSCRIPT)
                def handle_final(message):
                    transcript = TranscriptResult.from_message(message).metadata.transcript
                    if transcript:
                        self.transcript_cache.update(transcript)
                        cached_transcript = self.transcript_cache.validate_completeness()
                        if cached_transcript:
                            self.publish_final(cached_transcript)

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
            f"stt_speechmatics failed: {type(exc).__name__}: {exc}\n"
            f"{traceback.format_exc()}")
    finally:
        rclpy.shutdown()
        spin_thread.join(timeout=2.0)
        node.destroy_node()


if __name__ == '__main__':
    main()
