# pip install speechmatics-tts
# Requires the SPEECHMATICS_API_KEY environment variable.
#
# Text on /robot_speech is synthesised and published as audio on /robot_audio,
# played by audio_common's audio_player_node (remapped from 'audio').
#
# Example CLI commands:
# ros2 run audio_processing tts_speechmatics --ros-args -p voice:=theo
# ros2 topic pub --once /robot_speech std_msgs/String "data: 'hello there'"

import asyncio
import os
import queue
import threading
import time

import numpy as np
import rclpy
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data
from std_msgs.msg import Bool, String
from audio_common_msgs.msg import AudioStamped

PA_INT16 = 8          # PortAudio paInt16, as in AudioInfo.format
RATE = 16000          # fixed by OutputFormat.RAW_PCM_16000
LEAD_SECONDS = 0.15   # publish this far ahead of playback; the player's queue holds ~5 chunks


class TTSNode(Node):

    def __init__(self):
        super().__init__('tts_speechmatics')

        self.declare_parameter('url', '')
        self.declare_parameter('voice', 'theo')      # sarah | theo | megan
        self.declare_parameter('chunk', 1024)        # samples per /robot_audio message
        self.declare_parameter('playback_latency', 0.3)  # s 'speaking' stays true after playback

        self._api_key = os.getenv('SPEECHMATICS_API_KEY')
        if not self._api_key:
            self.get_logger().warn('SPEECHMATICS_API_KEY is not set')
        self._url = self.get_parameter('url').value or None
        self._voice = self._parse_voice(self.get_parameter('voice').value)
        self._chunk = self.get_parameter('chunk').value
        self._playback_latency = self.get_parameter('playback_latency').value

        self.create_subscription(String, '/robot_speech', self.robot_speech_callback, 10)
        self.audio_pub = self.create_publisher(
            AudioStamped, '/robot_audio', qos_profile_sensor_data)
        # transient_local: the publisher keeps its last message and re-sends it to
        # any subscriber that connects later, so a late node still learns whether
        # the robot is speaking. Subscribers must request transient_local too.
        latched = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.speaking_pub = self.create_publisher(Bool, '/robot_speaking', latched)
        self.speaking_pub.publish(Bool(data=False))

        self._text_queue = queue.Queue()
        self.get_logger().info(f'TTS initialized, voice: {self._voice.value}')

    def _parse_voice(self, name: str):
        from speechmatics.tts import Voice
        try:
            return Voice(name)
        except ValueError:
            valid = [v.value for v in Voice]
            self.get_logger().error(f'Unknown voice {name!r}, expected one of {valid}')
            raise

    def robot_speech_callback(self, msg: String):
        if msg.data.strip():
            self._text_queue.put(msg.data)

    async def worker(self):
        from speechmatics.tts import AsyncClient

        async with AsyncClient(api_key=self._api_key, url=self._url) as client:
            while rclpy.ok():
                try:
                    text = await asyncio.to_thread(self._text_queue.get, timeout=1.0)
                except queue.Empty:
                    continue
                self.speaking_pub.publish(Bool(data=True))
                try:
                    await self._speak(client, text)
                except Exception as exc:
                    self.get_logger().error(f'Failed to speak {text!r}: {exc}')
                finally:
                    self.speaking_pub.publish(Bool(data=False))

    async def _speak(self, client, text: str):
        """Stream synthesised audio to /robot_audio at real-time pace."""
        from speechmatics.tts import OutputFormat

        self.get_logger().info(f'Speaking: {text}')
        chunk_bytes = self._chunk * 2   # int16 mono
        buffer = bytearray()
        start = None
        sent = 0                        # samples published so far

        async with await client.generate(
                text=text, voice=self._voice,
                output_format=OutputFormat.RAW_PCM_16000) as response:
            async for data in response.content.iter_chunked(chunk_bytes):
                buffer.extend(data)
                while len(buffer) >= chunk_bytes:
                    start = start or time.monotonic()
                    await self._pace(start, sent)
                    self._publish_chunk(bytes(buffer[:chunk_bytes]))
                    del buffer[:chunk_bytes]
                    sent += self._chunk

        if buffer:                      # pad the tail: the player needs whole chunks
            start = start or time.monotonic()
            await self._pace(start, sent)
            self._publish_chunk(bytes(buffer).ljust(chunk_bytes, b'\x00'))
            sent += self._chunk

        if start is not None:           # wait for playback to finish, plus speaker lag
            await asyncio.sleep(max(0.0, start + sent / RATE - time.monotonic()))
        await asyncio.sleep(self._playback_latency)

    async def _pace(self, start: float, sent: int):
        """Sleep until the next chunk is due, keeping LEAD_SECONDS ahead of playback."""
        due = start + sent / RATE - LEAD_SECONDS
        await asyncio.sleep(max(0.0, due - time.monotonic()))

    def _publish_chunk(self, pcm: bytes):
        msg = AudioStamped()
        msg.header.stamp = self.get_clock().now().to_msg()
        msg.audio.info.format = PA_INT16
        msg.audio.info.channels = 1
        msg.audio.info.rate = RATE
        msg.audio.info.chunk = self._chunk
        msg.audio.audio_data.int16_data = np.frombuffer(pcm, dtype='<i2').tolist()
        self.audio_pub.publish(msg)


def main(args=None):
    rclpy.init(args=args)
    node = TTSNode()
    spin_thread = threading.Thread(target=rclpy.spin, args=(node,), daemon=True)
    spin_thread.start()

    try:
        asyncio.run(node.worker())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        node.get_logger().error(f'tts_speechmatics failed: {type(exc).__name__}: {exc}')
    finally:
        rclpy.shutdown()
        spin_thread.join(timeout=2.0)
        node.destroy_node()


if __name__ == '__main__':
    main()
