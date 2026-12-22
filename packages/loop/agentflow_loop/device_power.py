"""Passive NVIDIA power-state evidence for the nvidia-smi probe gate.

`nvidia-smi` powers up a sleeping NVIDIA dGPU just by querying it. This module
reads the devnode's most-recent power state instead - a passive property read -
so laptop callers can skip the probe while the device is asleep. Everything is
stdlib ctypes, everything fails soft, and nothing here ever invokes nvidia-smi.
"""

from __future__ import annotations

import ctypes
import os
import struct
import uuid
from ctypes import wintypes

_DIGCF_PRESENT = 0x00000002
_SPDRP_HARDWAREID = 0x00000001
_CR_SUCCESS = 0
_CR_BUFFER_SMALL = 1
_DEVPROP_TYPE_BINARY = 0x00000009
_POWER_DEVICE_D0 = 1
_NVIDIA_HWID = "VEN_10DE"


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_ulong)]


class _SP_DEVINFO_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD),
                ("ClassGuid", _GUID),
                ("DevInst", wintypes.DWORD),
                ("Reserved", ctypes.c_void_p)]


def _guid(text: str) -> _GUID:
    value = uuid.UUID(text)
    return _GUID(value.time_low, value.time_mid,
                 value.time_hi_version,
                 (ctypes.c_ubyte * 8)(*value.bytes[8:]))


_GUID_DEVCLASS_DISPLAY = _guid("4d36e968-e325-11ce-bfc1-08002be10318")
_DEVPKEY_DEVICE_POWERDATA = _DEVPROPKEY(
    _guid("a45c254e-df1c-4efd-8020-67d146a850e0"), 32)


def _setupapi():
    api = ctypes.windll.setupapi
    api.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_wchar_p, ctypes.c_void_p, wintypes.DWORD]
    api.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    api.SetupDiEnumDeviceInfo.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    api.SetupDiEnumDeviceInfo.restype = wintypes.BOOL
    api.SetupDiGetDeviceRegistryPropertyW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD)]
    api.SetupDiGetDeviceRegistryPropertyW.restype = wintypes.BOOL
    api.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    api.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
    return api


def _hardware_ids(api, handle, data) -> list[str]:
    """One devnode's REG_MULTI_SZ hardware ids, upper-cased; [] on any API or
    decode failure. This is passive SetupAPI evidence - never a device start."""
    try:
        prop = api.SetupDiGetDeviceRegistryPropertyW
        kind = wintypes.DWORD()
        needed = wintypes.DWORD()
        prop(handle, ctypes.byref(data), _SPDRP_HARDWAREID, ctypes.byref(kind),
             None, 0, ctypes.byref(needed))
        if needed.value == 0:
            return []
        buf = ctypes.create_string_buffer(needed.value)
        ok = prop(handle, ctypes.byref(data), _SPDRP_HARDWAREID,
                  ctypes.byref(kind), ctypes.cast(buf, ctypes.c_void_p),
                  needed.value, ctypes.byref(needed))
        if not ok:
            return []
        raw = bytes(buf)[:needed.value]
        return [part.upper()
                for part in raw.decode("utf-16-le", errors="ignore").split("\0")
                if part]
    except Exception:                                                    # noqa: BLE001
        return []


def _display_devnodes() -> list[int]:
    """DevInst values for present NVIDIA display-class devices. An empty list
    means either no NVIDIA devnode or unreadable SetupAPI evidence; callers do
    not need to tell those apart because both are an unknown power state."""
    if os.name != "nt":
        return []
    try:
        api = _setupapi()
        handle = api.SetupDiGetClassDevsW(
            ctypes.byref(_GUID_DEVCLASS_DISPLAY), None, None, _DIGCF_PRESENT)
        invalid = ctypes.c_void_p(-1).value
        if not handle or handle == invalid:
            return []
        try:
            nodes = []
            index = 0
            while True:
                data = _SP_DEVINFO_DATA()
                data.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
                if not api.SetupDiEnumDeviceInfo(handle, index, ctypes.byref(data)):
                    break
                ids = _hardware_ids(api, handle, data)
                if any(_NVIDIA_HWID in hwid for hwid in ids):
                    nodes.append(int(data.DevInst))
                index += 1
            return nodes
        finally:
            api.SetupDiDestroyDeviceInfoList(handle)
    except Exception:                                                    # noqa: BLE001
        return []


def _devnode_most_recent_power_state(devinst) -> int | None:
    """PD_MostRecentPowerState for one devinst (PowerDeviceD0=1 ... D3=4), or
    None when the passive CM_Get_DevNode_PropertyW read cannot answer."""
    if os.name != "nt":
        return None
    try:
        prop = ctypes.windll.cfgmgr32.CM_Get_DevNode_PropertyW
        prop.argtypes = [
            wintypes.DWORD, ctypes.POINTER(_DEVPROPKEY),
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_ulong]
        prop.restype = ctypes.c_ulong
        ptype = ctypes.c_ulong()
        size = ctypes.c_ulong()
        rc = prop(int(devinst), ctypes.byref(_DEVPKEY_DEVICE_POWERDATA),
                  ctypes.byref(ptype), None, ctypes.byref(size), 0)
        if rc not in (_CR_SUCCESS, _CR_BUFFER_SMALL) or size.value < 8:
            return None
        buf = ctypes.create_string_buffer(size.value)
        size = ctypes.c_ulong(size.value)
        rc = prop(int(devinst), ctypes.byref(_DEVPKEY_DEVICE_POWERDATA),
                  ctypes.byref(ptype), ctypes.cast(buf, ctypes.c_void_p),
                  ctypes.byref(size), 0)
        if rc != _CR_SUCCESS or size.value < 8:
            return None
        if ptype.value != _DEVPROP_TYPE_BINARY:
            return None
        return int(struct.unpack("<II", buf.raw[:8])[1])
    except Exception:                                                    # noqa: BLE001
        return None


def nvidia_d0() -> bool | None:
    """True when every present NVIDIA display devnode's most-recent power
    state is D0; False when any is in a known non-D0 state; None when no
    NVIDIA devnode exists, the platform is not Windows, or a passive read
    fails. nvidia-smi queries every GPU, so one sleeping devnode closes the
    gate even when another is awake."""
    if os.name != "nt":
        return None
    try:
        nodes = _display_devnodes()
    except Exception:                                                    # noqa: BLE001
        return None
    if not nodes:
        return None
    states = []
    unknown = False
    for node in nodes:
        try:
            state = _devnode_most_recent_power_state(node)
            states.append(int(state))
        except (TypeError, ValueError):
            unknown = True
        except Exception:                                                # noqa: BLE001
            unknown = True
    if any(state != _POWER_DEVICE_D0 for state in states):
        return False
    if unknown or not states:
        return None
    return True


def _laptop_hardware() -> bool:
    """The existing laptop evidence, read lazily to avoid the circular import:
    a portable Win32_SystemEnclosure chassis type or an answering battery."""
    from agentflow_loop import hardware_health_io, hardware_profile

    try:
        chassis = hardware_health_io.read_chassis_types()
    except Exception:                                                    # noqa: BLE001
        chassis = None
    if isinstance(chassis, (list, tuple)):
        portable_chassis = any(
            isinstance(value, int) and not isinstance(value, bool)
            and value in hardware_profile.LAPTOP_CHASSIS
            for value in chassis)
        if portable_chassis:
            return True
    try:
        battery = hardware_health_io.read_battery(None)
    except Exception:                                                    # noqa: BLE001
        battery = None
    return isinstance(battery, dict)


_PORTABLE_UNREAD = object()
_portable_cache = _PORTABLE_UNREAD


def portable() -> bool:
    """True on laptop-class hardware, False otherwise - including non-Windows
    and read failure, so desktops keep today's behavior. The answer is cached
    because chassis/battery identity is fixed for the life of the process and
    the evidence itself is collected through PowerShell."""
    global _portable_cache
    if _portable_cache is not _PORTABLE_UNREAD:
        return bool(_portable_cache)
    found = False
    if os.name == "nt":
        try:
            found = _laptop_hardware()
        except Exception:                                                # noqa: BLE001
            found = False
    _portable_cache = found
    return found


def gpu_probe_allowed() -> bool:
    """The call-site gate: laptops probe only while the NVIDIA devnode is
    known-D0; desktops and non-Windows hosts keep the old probe behavior."""
    return not (portable() and nvidia_d0() is not True)
