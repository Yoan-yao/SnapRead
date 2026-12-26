"""Windows 原生 WASAPI 音频采集模块（零第三方音频库依赖）。

支持：
- 电脑内部系统声音回采（WASAPI Loopback，支持扬声器/耳机/蓝牙，无需开启“立体声混音”）
- 麦克风录音（WASAPI Capture，支持指定麦克风设备或跟随系统默认）
- 枚举当前可用麦克风设备列表与一键测麦电平检测
- 静默渲染保活 + 单调时钟对齐，确保无声音时段也保持严格音画同步
- 暂停/继续期间自动丢弃缓冲包，避免恢复后出现旧音频残留
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import logging
import math
import tempfile
import threading
import time
import uuid
import wave
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

# ---- Windows COM / WASAPI 常量与结构体 ----

COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17  # INPROC_SERVER | INPROC_HANDLER | LOCAL_SERVER | REMOTE_SERVER

E_RENDER = 0
E_CAPTURE = 1
E_CONSOLE = 0
DEVICE_STATE_ACTIVE = 0x00000001
STGM_READ = 0x00000000

AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2

WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE

S_OK = 0
S_FALSE = 1
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106
AUDCLNT_S_BUFFER_EMPTY = 0x08890001


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.wintypes.DWORD),
        ("Data2", ctypes.wintypes.WORD),
        ("Data3", ctypes.wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [
        ("fmtid", GUID),
        ("pid", ctypes.wintypes.DWORD),
    ]


class PROPVARIANT(ctypes.Structure):
    _fields_ = [
        ("vt", ctypes.wintypes.WORD),
        ("wReserved1", ctypes.wintypes.WORD),
        ("wReserved2", ctypes.wintypes.WORD),
        ("wReserved3", ctypes.wintypes.WORD),
        ("pwszVal", ctypes.c_wchar_p),
        ("pad", ctypes.c_uint64),
    ]


def _make_guid(guid_str: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(guid_str).bytes_le)


CLSID_MMDeviceEnumerator = _make_guid("{BCDE0395-E52F-467C-8E3D-C4579291692E}")
IID_IMMDeviceEnumerator = _make_guid("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
IID_IAudioClient = _make_guid("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
IID_IAudioCaptureClient = _make_guid("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
IID_IAudioRenderClient = _make_guid("{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}")

PKEY_Device_FriendlyName = PROPERTYKEY(
    _make_guid("{A45C254E-DF1C-4EFD-8020-67D146A850E0}"),
    14,
)

SUBTYPE_PCM_BYTES = uuid.UUID("{00000001-0000-0010-8000-00AA00389B71}").bytes_le
SUBTYPE_IEEE_FLOAT_BYTES = uuid.UUID("{00000003-0000-0010-8000-00AA00389B71}").bytes_le


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", ctypes.wintypes.WORD),
        ("nChannels", ctypes.wintypes.WORD),
        ("nSamplesPerSec", ctypes.wintypes.DWORD),
        ("nAvgBytesPerSec", ctypes.wintypes.DWORD),
        ("nBlockAlign", ctypes.wintypes.WORD),
        ("wBitsPerSample", ctypes.wintypes.WORD),
        ("cbSize", ctypes.wintypes.WORD),
    ]


class WAVEFORMATEXTENSIBLE(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("Format", WAVEFORMATEX),
        ("wValidBitsPerSample", ctypes.wintypes.WORD),
        ("dwChannelMask", ctypes.wintypes.DWORD),
        ("SubFormat", GUID),
    ]


_ole32 = ctypes.WinDLL("ole32", use_last_error=True)
_ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.wintypes.DWORD]
_ole32.CoInitializeEx.restype = ctypes.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoUninitialize.restype = None
_ole32.CoCreateInstance.argtypes = [
    ctypes.POINTER(GUID),
    ctypes.c_void_p,
    ctypes.wintypes.DWORD,
    ctypes.POINTER(GUID),
    ctypes.POINTER(ctypes.c_void_p),
]
_ole32.CoCreateInstance.restype = ctypes.c_long
_ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
_ole32.CoTaskMemFree.restype = None
_ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
_ole32.PropVariantClear.restype = ctypes.c_long


def _vtable_call(
    com_ptr: ctypes.c_void_p,
    index: int,
    restype,
    argtypes: list,
    *args,
):
    vtable = ctypes.cast(com_ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    func_ptr = ctypes.cast(vtable, ctypes.POINTER(ctypes.c_void_p))[index]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(func_ptr)(com_ptr, *args)


def _com_release(com_ptr: ctypes.c_void_p | None) -> None:
    if com_ptr and com_ptr.value:
        try:
            _vtable_call(com_ptr, 2, ctypes.c_ulong, [])
        except Exception:
            pass


def _check_hr(hr: int, action: str) -> None:
    if hr < 0:
        raise OSError(f"{action} 失败 (HRESULT=0x{hr & 0xFFFFFFFF:08X})")


def _get_device_id(dev_ptr: ctypes.c_void_p) -> str:
    did = ctypes.c_wchar_p()
    hr = _vtable_call(dev_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_wchar_p)], ctypes.byref(did))
    if hr < 0 or not did.value:
        return ""
    val = str(did.value)
    _ole32.CoTaskMemFree(did)
    return val


def _get_device_friendly_name(dev_ptr: ctypes.c_void_p) -> str:
    store = ctypes.c_void_p()
    hr = _vtable_call(
        dev_ptr,
        4,  # OpenPropertyStore
        ctypes.c_long,
        [ctypes.wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
        STGM_READ,
        ctypes.byref(store),
    )
    if hr < 0 or not store.value:
        return "未知麦克风"
    pv = PROPVARIANT()
    try:
        hr2 = _vtable_call(
            store,
            5,  # IPropertyStore::GetValue
            ctypes.c_long,
            [ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT)],
            ctypes.byref(PKEY_Device_FriendlyName),
            ctypes.byref(pv),
        )
        if hr2 >= 0 and pv.vt == 31 and pv.pwszVal:
            return str(pv.pwszVal)
        return "未知麦克风"
    finally:
        _ole32.PropVariantClear(ctypes.byref(pv))
        _com_release(store)


def list_capture_devices() -> list[tuple[str, str, bool]]:
    """枚举当前系统所有可用的麦克风设备，返回 [(device_id, friendly_name, is_default), ...]。"""
    com_inited = False
    enumerator = ctypes.c_void_p()
    collection = ctypes.c_void_p()
    devices: list[tuple[str, str, bool]] = []
    try:
        hr = _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        if hr in (S_OK, S_FALSE):
            com_inited = True
        elif hr != RPC_E_CHANGED_MODE:
            return devices

        hr = _ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enumerator),
        )
        if hr < 0:
            return devices

        default_id = ""
        def_dev = ctypes.c_void_p()
        if (
            _vtable_call(
                enumerator,
                4,  # GetDefaultAudioEndpoint
                ctypes.c_long,
                [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                E_CAPTURE,
                E_CONSOLE,
                ctypes.byref(def_dev),
            )
            >= 0
        ):
            default_id = _get_device_id(def_dev)
            _com_release(def_dev)

        hr = _vtable_call(
            enumerator,
            3,  # EnumAudioEndpoints
            ctypes.c_long,
            [ctypes.c_int, ctypes.wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
            E_CAPTURE,
            DEVICE_STATE_ACTIVE,
            ctypes.byref(collection),
        )
        if hr < 0:
            return devices

        count = ctypes.c_uint32(0)
        _vtable_call(collection, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)], ctypes.byref(count))
        for i in range(int(count.value)):
            dev = ctypes.c_void_p()
            hr_i = _vtable_call(
                collection,
                4,  # Item
                ctypes.c_long,
                [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.c_uint32(i),
                ctypes.byref(dev),
            )
            if hr_i >= 0 and dev.value:
                did = _get_device_id(dev)
                name = _get_device_friendly_name(dev)
                if did:
                    devices.append((did, name, did == default_id))
                _com_release(dev)

        # 默认设备排在最前面
        devices.sort(key=lambda item: (not item[2], item[1].lower()))
    except Exception as exc:
        logger.debug("枚举麦克风设备失败: %s", exc)
    finally:
        _com_release(collection)
        _com_release(enumerator)
        if com_inited:
            _ole32.CoUninitialize()
    return devices


def test_mic_level(
    device_id: str = "",
    mic_gain: float = 3.2,
    duration_sec: float = 1.8,
) -> tuple[bool, float, float, str]:
    """录制一小段麦克风样本并返回 (ok, raw_peak_db, boosted_peak_db, 提示文案)。"""
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "mic_test.wav"
        start_ev = threading.Event()
        pause_ev = threading.Event()
        stop_ev = threading.Event()
        rec = WasapiWavRecorder(
            output_wav=wav_path,
            loopback=False,
            start_event=start_ev,
            pause_event=pause_ev,
            stop_event=stop_ev,
            device_id=device_id,
        )
        if not rec.start(ready_timeout=2.0):
            return False, -90.0, -90.0, f"无法打开麦克风：{rec.error_msg or '请检查设备连接'}"

        start_ev.set()
        time.sleep(max(0.5, duration_sec))
        stop_ev.set()
        rec.join(timeout=3.0)

        if not wav_path.exists() or wav_path.stat().st_size <= 44:
            return False, -90.0, -90.0, "未采到任何麦克风数据，请检查系统麦克风权限或是否静音。"

        with wave.open(str(wav_path), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        if arr.size == 0:
            return False, -90.0, -90.0, "未采到有效音频。"

        peak = float(np.max(np.abs(arr)))
        raw_db = 20.0 * math.log10(max(peak, 1e-5))
        boosted_peak = min(1.0, peak * max(0.5, mic_gain))
        boosted_db = 20.0 * math.log10(max(boosted_peak, 1e-5))

        if raw_db < -42.0:
            msg = f"原始电平很低 ({raw_db:.1f} dB，增益后 {boosted_db:.1f} dB)：请确认选对麦克风、发射器已开机，或调大系统麦克风音量/增益。"
        elif boosted_db < -22.0:
            msg = f"检测到声音但偏小（原始 {raw_db:.1f} dB，增益后 {boosted_db:.1f} dB）：建议把「麦克风增益」调到 强力(+14dB) 或 超强(+18dB)。"
        else:
            msg = f"正常清晰！原始 {raw_db:.1f} dB → 增益后 {boosted_db:.1f} dB（录屏时人声会清晰突出）。"
        return True, raw_db, boosted_db, msg


def _parse_wave_format(fmt_ptr: ctypes.c_void_p) -> tuple[int, int, int, int, bool]:
    """解析 WASAPI MixFormat，返回 (sample_rate, channels, bits_per_sample, block_align, is_float)。"""
    wfx = WAVEFORMATEX.from_address(fmt_ptr.value)
    is_float = False
    if wfx.wFormatTag == WAVE_FORMAT_IEEE_FLOAT:
        is_float = True
    elif wfx.wFormatTag == WAVE_FORMAT_PCM:
        is_float = False
    elif wfx.wFormatTag == WAVE_FORMAT_EXTENSIBLE and wfx.cbSize >= 22:
        wfxe = WAVEFORMATEXTENSIBLE.from_address(fmt_ptr.value)
        sub_bytes = bytes(wfxe.SubFormat)
        if sub_bytes == SUBTYPE_IEEE_FLOAT_BYTES:
            is_float = True
        elif sub_bytes == SUBTYPE_PCM_BYTES:
            is_float = False
        else:
            raise RuntimeError("不支持的音频子格式（非 PCM/Float）")
    else:
        raise RuntimeError(f"不支持的音频格式标签: 0x{wfx.wFormatTag:04X}")

    return (
        int(wfx.nSamplesPerSec),
        int(wfx.nChannels),
        int(wfx.wBitsPerSample),
        int(wfx.nBlockAlign),
        is_float,
    )


def _decode_to_stereo_int16(
    data_ptr: int,
    num_frames: int,
    flags: int,
    channels: int,
    bits_per_sample: int,
    block_align: int,
    is_float: bool,
) -> bytes:
    """将任意 WASAPI 音频包统一转为 16-bit 立体声 PCM 字节流。"""
    if num_frames <= 0:
        return b""

    if (flags & AUDCLNT_BUFFERFLAGS_SILENT) or not data_ptr:
        return b"\x00" * (num_frames * 4)  # 2 channels * 2 bytes

    raw = ctypes.string_at(data_ptr, num_frames * block_align)

    if is_float and bits_per_sample == 32:
        arr = np.frombuffer(raw, dtype=np.float32).reshape(-1, channels)
    elif (not is_float) and bits_per_sample == 16:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32).reshape(-1, channels) / 32768.0
    elif (not is_float) and bits_per_sample == 32:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32).reshape(-1, channels) / 2147483648.0
    elif (not is_float) and bits_per_sample == 24:
        b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        v = (
            b[:, 0].astype(np.int32)
            | (b[:, 1].astype(np.int32) << 8)
            | (b[:, 2].astype(np.int32) << 16)
        )
        v = np.where(v & 0x800000, v - 0x1000000, v)
        arr = (v.astype(np.float32) / 8388608.0).reshape(-1, channels)
    else:
        return b"\x00" * (num_frames * 4)

    if channels == 2:
        stereo = arr
    elif channels == 1:
        stereo = np.repeat(arr, 2, axis=1)
    elif channels >= 6:
        left = arr[:, 0] + 0.7071 * arr[:, 2] + 0.5 * arr[:, 4]
        right = arr[:, 1] + 0.7071 * arr[:, 2] + 0.5 * arr[:, 5]
        if channels >= 8:
            left = left + 0.5 * arr[:, 6]
            right = right + 0.5 * arr[:, 7]
        stereo = np.stack([left, right], axis=1)
    else:
        left = arr[:, 0::2].mean(axis=1)
        right = arr[:, 1::2].mean(axis=1)
        stereo = np.stack([left, right], axis=1)

    pcm16 = np.round(np.clip(stereo, -1.0, 1.0) * 32767.0).astype(np.int16)
    return pcm16.tobytes()


class WasapiWavRecorder:
    """单路 WASAPI 音频录制线程（支持系统内录 loopback 或麦克风 capture）。"""

    def __init__(
        self,
        output_wav: Path,
        loopback: bool,
        start_event: threading.Event,
        pause_event: threading.Event,
        stop_event: threading.Event,
        device_id: str = "",
    ) -> None:
        self.output_wav = output_wav
        self.loopback = loopback
        self._device_id = (device_id or "").strip()
        self._start_event = start_event
        self._pause_event = pause_event
        self._stop_event = stop_event

        self.ready_event = threading.Event()
        self.started_ok = False
        self.error_msg = ""
        self.sample_rate = 48000
        self.frames_written = 0

        self._thread = threading.Thread(
            target=self._run,
            name=f"Wasapi{'Loopback' if loopback else 'Mic'}",
            daemon=True,
        )

    def start(self, ready_timeout: float = 1.5) -> bool:
        self._thread.start()
        self.ready_event.wait(timeout=ready_timeout)
        return self.started_ok

    def join(self, timeout: float = 3.0) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _top_up_silent_render(
        self,
        render_client: ctypes.c_void_p | None,
        render_service: ctypes.c_void_p | None,
        render_buf_frames: int,
    ) -> None:
        if not render_client or not render_service or render_buf_frames <= 0:
            return
        try:
            padding = ctypes.c_uint32(0)
            hr = _vtable_call(
                render_client,
                6,  # GetCurrentPadding
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_uint32)],
                ctypes.byref(padding),
            )
            if hr < 0:
                return
            avail = render_buf_frames - int(padding.value)
            if avail <= 0:
                return
            buf_ptr = ctypes.c_void_p()
            hr = _vtable_call(
                render_service,
                3,  # GetBuffer
                ctypes.c_long,
                [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)],
                ctypes.c_uint32(avail),
                ctypes.byref(buf_ptr),
            )
            if hr >= 0:
                _vtable_call(
                    render_service,
                    4,  # ReleaseBuffer
                    ctypes.c_long,
                    [ctypes.c_uint32, ctypes.wintypes.DWORD],
                    ctypes.c_uint32(avail),
                    ctypes.wintypes.DWORD(AUDCLNT_BUFFERFLAGS_SILENT),
                )
        except Exception:
            pass

    def _run(self) -> None:
        com_inited = False
        enumerator = ctypes.c_void_p()
        device = ctypes.c_void_p()
        audio_client = ctypes.c_void_p()
        capture_client = ctypes.c_void_p()
        fmt_ptr = ctypes.c_void_p()

        silent_client = ctypes.c_void_p()
        silent_render = ctypes.c_void_p()
        silent_fmt_ptr = ctypes.c_void_p()
        silent_buf_frames = 0
        silent_started = False

        wav_file = None
        client_started = False

        try:
            hr = _ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
            if hr in (S_OK, S_FALSE):
                com_inited = True
            elif hr != RPC_E_CHANGED_MODE:
                _check_hr(hr, "CoInitializeEx")

            hr = _ole32.CoCreateInstance(
                ctypes.byref(CLSID_MMDeviceEnumerator),
                None,
                CLSCTX_ALL,
                ctypes.byref(IID_IMMDeviceEnumerator),
                ctypes.byref(enumerator),
            )
            _check_hr(hr, "创建音频设备枚举器")

            got_device = False
            if self._device_id:
                hr_dev = _vtable_call(
                    enumerator,
                    5,  # GetDevice
                    ctypes.c_long,
                    [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)],
                    self._device_id,
                    ctypes.byref(device),
                )
                if hr_dev >= 0 and device.value:
                    got_device = True
                else:
                    logger.warning("指定音频设备不可用，自动回退系统默认设备")

            if not got_device:
                flow = E_RENDER if self.loopback else E_CAPTURE
                hr = _vtable_call(
                    enumerator,
                    4,  # GetDefaultAudioEndpoint
                    ctypes.c_long,
                    [ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                    flow,
                    E_CONSOLE,
                    ctypes.byref(device),
                )
                _check_hr(hr, "获取默认音频设备")

            hr = _vtable_call(
                device,
                3,  # Activate
                ctypes.c_long,
                [
                    ctypes.POINTER(GUID),
                    ctypes.wintypes.DWORD,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                ],
                ctypes.byref(IID_IAudioClient),
                CLSCTX_ALL,
                None,
                ctypes.byref(audio_client),
            )
            _check_hr(hr, "激活 IAudioClient")

            hr = _vtable_call(
                audio_client,
                8,  # GetMixFormat
                ctypes.c_long,
                [ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(fmt_ptr),
            )
            _check_hr(hr, "读取混音格式 GetMixFormat")

            sample_rate, channels, bits_per_sample, block_align, is_float = _parse_wave_format(fmt_ptr)
            self.sample_rate = sample_rate

            stream_flags = AUDCLNT_STREAMFLAGS_LOOPBACK if self.loopback else 0
            hns_buffer_duration = 5_000_000
            hr = _vtable_call(
                audio_client,
                3,  # Initialize
                ctypes.c_long,
                [
                    ctypes.c_int,
                    ctypes.wintypes.DWORD,
                    ctypes.c_longlong,
                    ctypes.c_longlong,
                    ctypes.c_void_p,
                    ctypes.POINTER(GUID),
                ],
                AUDCLNT_SHAREMODE_SHARED,
                stream_flags,
                hns_buffer_duration,
                0,
                fmt_ptr,
                None,
            )
            _check_hr(hr, "初始化 IAudioClient")

            hr = _vtable_call(
                audio_client,
                14,  # GetService
                ctypes.c_long,
                [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                ctypes.byref(IID_IAudioCaptureClient),
                ctypes.byref(capture_client),
            )
            _check_hr(hr, "获取 IAudioCaptureClient")

            if self.loopback:
                try:
                    hr_s = _vtable_call(
                        device,
                        3,  # Activate
                        ctypes.c_long,
                        [
                            ctypes.POINTER(GUID),
                            ctypes.wintypes.DWORD,
                            ctypes.c_void_p,
                            ctypes.POINTER(ctypes.c_void_p),
                        ],
                        ctypes.byref(IID_IAudioClient),
                        CLSCTX_ALL,
                        None,
                        ctypes.byref(silent_client),
                    )
                    if hr_s >= 0:
                        hr_s = _vtable_call(
                            silent_client,
                            8,
                            ctypes.c_long,
                            [ctypes.POINTER(ctypes.c_void_p)],
                            ctypes.byref(silent_fmt_ptr),
                        )
                    if hr_s >= 0:
                        hr_s = _vtable_call(
                            silent_client,
                            3,
                            ctypes.c_long,
                            [
                                ctypes.c_int,
                                ctypes.wintypes.DWORD,
                                ctypes.c_longlong,
                                ctypes.c_longlong,
                                ctypes.c_void_p,
                                ctypes.POINTER(GUID),
                            ],
                            AUDCLNT_SHAREMODE_SHARED,
                            0,
                            2_000_000,
                            0,
                            silent_fmt_ptr,
                            None,
                        )
                    if hr_s >= 0:
                        buf_sz = ctypes.c_uint32(0)
                        _vtable_call(
                            silent_client,
                            4,
                            ctypes.c_long,
                            [ctypes.POINTER(ctypes.c_uint32)],
                            ctypes.byref(buf_sz),
                        )
                        silent_buf_frames = int(buf_sz.value)
                        hr_s = _vtable_call(
                            silent_client,
                            14,
                            ctypes.c_long,
                            [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                            ctypes.byref(IID_IAudioRenderClient),
                            ctypes.byref(silent_render),
                        )
                    if hr_s >= 0 and silent_buf_frames > 0:
                        self._top_up_silent_render(silent_client, silent_render, silent_buf_frames)
                        hr_s = _vtable_call(silent_client, 10, ctypes.c_long, [])
                        silent_started = hr_s >= 0
                except Exception as exc:
                    logger.debug("静默保活渲染流启动跳过（将使用时钟补静音兜底）: %s", exc)

            wav_file = wave.open(str(self.output_wav), "wb")
            wav_file.setnchannels(2)
            wav_file.setsampwidth(2)
            wav_file.setframerate(sample_rate)

            self.started_ok = True
            self.ready_event.set()

            while not self._start_event.is_set() and not self._stop_event.is_set():
                time.sleep(0.005)
            if self._stop_event.is_set():
                return

            hr = _vtable_call(audio_client, 10, ctypes.c_long, [])  # Start
            _check_hr(hr, "启动音频采集 Start")
            client_started = True

            active_elapsed = 0.0
            last_t = time.monotonic()

            while not self._stop_event.is_set():
                now = time.monotonic()
                dt = now - last_t
                last_t = now
                paused = self._pause_event.is_set()
                if not paused:
                    active_elapsed += dt

                if silent_started:
                    self._top_up_silent_render(silent_client, silent_render, silent_buf_frames)

                got_any = False
                while True:
                    pkt_frames = ctypes.c_uint32(0)
                    hr = _vtable_call(
                        capture_client,
                        5,  # GetNextPacketSize
                        ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_uint32)],
                        ctypes.byref(pkt_frames),
                    )
                    if hr < 0 or pkt_frames.value == 0:
                        break

                    data_ptr = ctypes.c_void_p()
                    num_frames = ctypes.c_uint32(0)
                    flags = ctypes.wintypes.DWORD(0)
                    hr = _vtable_call(
                        capture_client,
                        3,  # GetBuffer
                        ctypes.c_long,
                        [
                            ctypes.POINTER(ctypes.c_void_p),
                            ctypes.POINTER(ctypes.c_uint32),
                            ctypes.POINTER(ctypes.wintypes.DWORD),
                            ctypes.POINTER(ctypes.c_uint64),
                            ctypes.POINTER(ctypes.c_uint64),
                        ],
                        ctypes.byref(data_ptr),
                        ctypes.byref(num_frames),
                        ctypes.byref(flags),
                        None,
                        None,
                    )
                    if hr == AUDCLNT_S_BUFFER_EMPTY or hr < 0:
                        break

                    n = int(num_frames.value)
                    try:
                        if n > 0 and not paused:
                            pcm_bytes = _decode_to_stereo_int16(
                                data_ptr.value or 0,
                                n,
                                int(flags.value),
                                channels,
                                bits_per_sample,
                                block_align,
                                is_float,
                            )
                            wav_file.writeframesraw(pcm_bytes)
                            self.frames_written += n
                            got_any = True
                    finally:
                        _vtable_call(
                            capture_client,
                            4,  # ReleaseBuffer
                            ctypes.c_long,
                            [ctypes.c_uint32],
                            ctypes.c_uint32(n),
                        )

                if (not paused) and (not got_any):
                    threshold_s = 0.25 if silent_started else 0.04
                    expected = int(active_elapsed * sample_rate)
                    deficit = expected - self.frames_written
                    if deficit > int(sample_rate * threshold_s):
                        wav_file.writeframesraw(b"\x00" * (deficit * 4))
                        self.frames_written += deficit

                time.sleep(0.008)

        except Exception as exc:
            self.error_msg = str(exc)
            logger.warning(
                "WASAPI %s音频采集初始化或运行异常: %s",
                "系统内录" if self.loopback else "麦克风",
                exc,
            )
            self.ready_event.set()
        finally:
            if client_started and audio_client.value:
                try:
                    _vtable_call(audio_client, 11, ctypes.c_long, [])
                except Exception:
                    pass
            if silent_started and silent_client.value:
                try:
                    _vtable_call(silent_client, 11, ctypes.c_long, [])
                except Exception:
                    pass

            if wav_file is not None:
                try:
                    wav_file.close()
                except Exception:
                    pass

            if fmt_ptr.value:
                _ole32.CoTaskMemFree(fmt_ptr)
            if silent_fmt_ptr.value:
                _ole32.CoTaskMemFree(silent_fmt_ptr)

            _com_release(silent_render)
            _com_release(silent_client)
            _com_release(capture_client)
            _com_release(audio_client)
            _com_release(device)
            _com_release(enumerator)

            if com_inited:
                _ole32.CoUninitialize()
