# audio_processing

ROS 2 speech nodes built on the hosted [Speechmatics](https://www.speechmatics.com/) APIs:
real-time speech recognition (ASR) and text-to-speech (TTS). Audio enters and
leaves as `audio_common_msgs/AudioStamped` topics, so capture and playback are
handled by [audio_common](https://github.com/mgonzs13/audio_common) (tested with 4.0.10).

```
audio_capturer_node → /audio → asr_speechmatics → /user_speech, /user_speech_partial

/robot_speech → tts_speechmatics → /robot_audio → audio_player_node → speaker
                                 └→ /robot_speaking ──→ asr_speechmatics (self-speech gate)
```

## Setup

```bash
pip install -r requirements.txt
export SPEECHMATICS_API_KEY=...   # environment variable
```

`audio_common` must be in the same workspace (it provides `audio_common_msgs` and the
capturer/player nodes).

## asr_speechmatics

Streams `/audio` to Speechmatics and publishes transcripts.

| Topic | Type | Direction |
|---|---|---|
| `audio` | `AudioStamped` (sensor-data QoS) | in — remappable |
| `/robot_speaking` | `std_msgs/Bool` (transient local) | in |
| `/user_speech` | `std_msgs/String` | out — final utterances |
| `/user_speech_partial` | `std_msgs/String` | out — interim text |

| Parameter | Default | Notes |
|---|---|---|
| `language` | `en` | |
| `model` | `standard` | `standard` or `enhanced` |
| `enable_partials` | `true` | |
| `sample_rate` | `16000` | must match the capturer |
| `chunk_size` | `4096` | frames per message; must match the capturer's `chunk` |
| `buffer_seconds` | `2.0` | audio queue length; the oldest chunk is dropped when full |
| `end_of_utterance_silence_trigger` | `0.8` | s of silence that ends an utterance (0–2) |
| `max_delay` | `4.0` | s, upper bound on transcript latency |
| `max_delay_mode` | `flexible` | |
| `self_speech_gate` | `mute` | `mute`: send silence while `/robot_speaking` is true. `off`: for a microphone with echo cancellation |
| `url` | `''` | empty uses the SDK default endpoint |
| `sdk_log_level` | `INFO` | log level of the Speechmatics SDK |

The stream is checked once against the first message's `AudioInfo`: it must be mono and
match `sample_rate` and `chunk_size`, otherwise nothing is transcribed. Any PortAudio
sample format is converted to `pcm_s16le` (`audio_helper.py`).

**Choosing a microphone.** The node lists input devices at startup. Pass the index to
`audio_capturer_node` as `device`. Devices marked *virtual* (ALSA plug devices such as
`default` or `sysdefault`) can capture silence intermittently; prefer the hardware device.

## tts_speechmatics

Synthesises text from `/robot_speech` and publishes it as audio, paced at real time.
Utterances are queued and spoken in order.

| Topic | Type | Direction |
|---|---|---|
| `/robot_speech` | `std_msgs/String` | in |
| `/robot_audio` | `AudioStamped` (sensor-data QoS), 16 kHz mono int16 | out |
| `/robot_speaking` | `std_msgs/Bool` (transient local) | out — true while speaking |

| Parameter | Default | Notes |
|---|---|---|
| `voice` | `theo` | `sarah`, `theo` or `megan` |
| `chunk` | `1024` | samples per `/robot_audio` message |
| `playback_latency` | `0.3` | s `/robot_speaking` stays true after the last chunk, to cover speaker lag |
| `url` | `''` | empty uses the SDK default endpoint |

Play `/robot_audio` with `audio_player_node`, remapping its `audio` input and setting
`channels:=1`.

## Example

```bash
ros2 run audio_common audio_capturer_node --ros-args -p device:=1 -p chunk:=1024
ros2 run audio_processing asr_speechmatics --ros-args -p chunk_size:=1024
ros2 run audio_processing tts_speechmatics
ros2 run audio_common audio_player_node --ros-args -r audio:=/robot_audio -p channels:=1

ros2 topic echo /user_speech
ros2 topic pub --once /robot_speech std_msgs/String "data: 'hello there'"
```
