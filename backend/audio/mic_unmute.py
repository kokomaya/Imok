"""Windows 麦克风端点静音检测与解除。

调用 Windows Core Audio COM API (pycaw) 检查/解除指定采集端点的静音状态。
用于解决 sounddevice 无法采集被系统静音的麦克风的问题。

注：通信软件（Teams、Zoom）可绕过系统端点静音，但 sounddevice/PyAudio 不行。
"""

from __future__ import annotations

import logging
from typing import Optional

logger = logging.getLogger(__name__)

# HRESULT: Cannot change thread mode after it is set（线程已用其他套间模式初始化 COM）
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106

_PYCAW_AVAILABLE = False
try:
    import comtypes
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import (
        AudioUtilities,
        IAudioEndpointVolume,
        EDataFlow,
        DEVICE_STATE,
    )
    _PYCAW_AVAILABLE = True
except ImportError:
    pass


def ensure_mic_unmuted(device_name: Optional[str] = None) -> bool:
    """检查并解除麦克风端点静音。

    遍历所有 Active 的采集端点，如果检测到静音则自动解除。

    Args:
        device_name: 可选的设备名称关键字过滤，None 表示所有采集端点。

    Returns:
        True 如果有端点被解除静音，False 如果没有或不可用。
    """
    if not _PYCAW_AVAILABLE:
        logger.debug("pycaw not available, skipping mic mute check")
        return False

    # 显式初始化 COM（MTA 模式），确保当前线程 COM 就绪，并配对 CoUninitialize。
    # 注意：import comtypes 时会把「导入线程」（通常是主线程）初始化为 STA，
    # 此时再以 MTA 初始化会返回 RPC_E_CHANGED_MODE。这种情况下当前线程的 COM
    # 其实已经可用，直接沿用即可（且不能 CoUninitialize 别人的初始化）。
    # 旧实现在这里直接抛异常，被调用方吞掉，导致「自动解除麦克风静音」从未生效。
    owns_com = True
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
    except OSError as exc:
        if getattr(exc, "winerror", None) != _RPC_E_CHANGED_MODE:
            raise
        owns_com = False
    try:
        return _do_unmute(device_name)
    finally:
        if owns_com:
            comtypes.CoUninitialize()


def _do_unmute(device_name: Optional[str]) -> bool:
    unmuted_any = False
    try:
        enumerator = AudioUtilities.GetDeviceEnumerator()
        collection = enumerator.EnumAudioEndpoints(
            EDataFlow.eCapture.value, DEVICE_STATE.ACTIVE.value
        )
        for i in range(collection.GetCount()):
            dev = collection.Item(i)
            vol = None
            try:
                # 用 QueryInterface 代替 ctypes.cast，
                # 确保 AddRef 正确计数，避免 double-free
                iface = dev.Activate(
                    IAudioEndpointVolume._iid_, CLSCTX_ALL, None
                )
                vol = iface.QueryInterface(IAudioEndpointVolume)
                if vol.GetMute():
                    vol.SetMute(0, None)
                    logger.info("Unmuted capture endpoint %d", i)
                    unmuted_any = True
            except Exception:
                logger.debug("Could not check/unmute endpoint %d", i, exc_info=True)
            finally:
                # 在同一线程上显式按序释放，避免 GC 跨线程释放
                del vol
                del iface
                del dev
        del collection
        del enumerator
    except Exception:
        logger.debug("Failed to enumerate capture endpoints", exc_info=True)

    return unmuted_any
