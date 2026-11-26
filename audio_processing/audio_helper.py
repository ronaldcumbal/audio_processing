import numpy as np

# PortAudio sample format constants (see portaudio.h).
PA_FLOAT32 = 1
PA_INT32 = 2
PA_INT16 = 8
PA_INT8 = 16
PA_UINT8 = 32


def to_int16_array(audio_data, pa_format: int) -> np.ndarray:
    """
    Read the field matching pa_format and normalise it to int16 samples.

    Parameters
    ----------
    audio_data : audio_common_msgs.msg.AudioData
        Message holding the samples.
    pa_format : int
        PortAudio format constant from AudioInfo.format.

    Returns
    -------
    np.ndarray
        int16 samples, still interleaved across channels.

    """
    if pa_format == PA_FLOAT32:
        samples = np.asarray(audio_data.float32_data, dtype=np.float32)
        # Clip first: a sample above 1.0 would wrap to a negative int16.
        samples = np.round(np.clip(samples, -1.0, 1.0) * 32767.0)
    elif pa_format == PA_INT32:
        samples = np.asarray(audio_data.int32_data, dtype=np.int32) >> 16
    elif pa_format == PA_INT16:
        samples = np.asarray(audio_data.int16_data, dtype=np.int16)
    elif pa_format == PA_INT8:
        samples = np.asarray(audio_data.int8_data, dtype=np.int8).astype(np.int16) << 8
    elif pa_format == PA_UINT8:
        # 8-bit PCM is offset binary: 128 is silence, not 0.
        samples = np.asarray(audio_data.uint8_data, dtype=np.uint8).astype(np.int16)
        samples = (samples - 128) << 8
    else:
        raise ValueError(f"Unsupported audio format: {pa_format}")

    return samples.astype(np.int16)


def select_channels(samples: np.ndarray, channels: int, index: int = 0) -> np.ndarray:
    """
    De-interleave one channel out of a multichannel sample array.

    Parameters
    ----------
    samples : np.ndarray
        Interleaved samples, length frames * channels.
    channels : int
        Channel count from AudioInfo.channels.
    index : int
        Channel to keep; 0 is left by convention.

    Returns
    -------
    np.ndarray
        Only the requested channel.

    """
    if channels <= 1:
        return samples
    if not 0 <= index < channels:
        raise ValueError(f"Channel {index} out of range for {channels} channels")

    return samples.reshape(-1, channels)[:, index]


def to_pcm_s16le(samples: np.ndarray) -> bytes:
    """
    Pack int16 samples as raw little-endian bytes for the wire.

    Parameters
    ----------
    samples : np.ndarray
        int16 sample array.

    Returns
    -------
    bytes
        pcm_s16le layout, no container header.

    """
    return np.asarray(samples, dtype='<i2').tobytes()
