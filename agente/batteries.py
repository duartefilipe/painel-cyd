"""Bateria de perifericos sem fio (HID 2.4 GHz e Bluetooth).

Consulta em segundo plano a cada 30 s para nao acordar mouse/fone a cada segundo
nem atrasar o envio de CPU/RAM do agente.

Suporta no Windows (sem pacotes extras, direto via hid.dll e setupapi.dll):
  - Fone HyperX Cloud Flight Wireless (0951:1723 / 0951:16C4) via pacote HID 0x21 FF 05
  - Mouses/teclados sem fio Compx/Areson 2.4G (E-Yooso / Redragon, 25A7:FA07/FA08 e 3554:*)
    via Feature Report 0x08 04 (GetPower)
  - Qualquer teclado, mouse ou fone Bluetooth que exponha DEVPKEY_Device_BatteryLife no Windows
  - Detecta receptores 2.4G sem telemetria de bateria (ex.: teclado Redragon/MosArt 062A:38B3)
    como conectado ("na"), para deixar claro no painel por que nao ha porcentagem.
"""
import os
import re
import struct
import threading
import time
from pathlib import Path

POLL_EVERY = 30.0
SLEEP_HOLD_SEC = 7200  # mantem a ultima % conhecida enquanto o mouse dorme (dongle plugado)


def _hyperx_pct(b3: int, b4: int) -> tuple[int, int]:
    """Curva de tensao do HyperX Cloud Flight: (b3, b4) -> (pct, charging)."""
    if b3 > 0x10 or (b3 == 0x10 and b4 >= 20):
        return 100, 1
    mv = (b3 << 8) | b4
    # Pontos calibrados (HeadsetControl / PowerRing):
    # 0x0D80=0%, 0x0E59=10%, 0x0EEF=60%, 0x0EFF=65%, 0x0F13=70%, 0x0F81=95%, 0x0FFF=100%
    pts = [(3456, 0), (3673, 10), (3823, 60), (3839, 65), (3859, 70), (3969, 95), (4095, 100)]
    if mv <= pts[0][0]:
        return 5, 0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if mv <= x1:
            return round(y0 + (mv - x0) * (y1 - y0) / (x1 - x0)), 0
    return 100, 0


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _setupapi = ctypes.windll.setupapi
    _hid = ctypes.windll.hid
    _k32 = ctypes.windll.kernel32

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _DEVPROPKEY(ctypes.Structure):
        _fields_ = [("fmtid", _GUID), ("pid", wintypes.ULONG)]

    class _SP_DEVINFO_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("ClassGuid", _GUID),
            ("DevInst", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
        ]

    class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", _GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.c_size_t),
        ]

    class _HIDD_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Size", wintypes.ULONG),
            ("VendorID", wintypes.USHORT),
            ("ProductID", wintypes.USHORT),
            ("VersionNumber", wintypes.USHORT),
        ]

    class _HIDP_CAPS(ctypes.Structure):
        _fields_ = [
            ("Usage", wintypes.USHORT),
            ("UsagePage", wintypes.USHORT),
            ("InputReportByteLength", wintypes.USHORT),
            ("OutputReportByteLength", wintypes.USHORT),
            ("FeatureReportByteLength", wintypes.USHORT),
            ("Reserved", wintypes.USHORT * 17),
            ("NumberLinkCollectionNodes", wintypes.USHORT),
            ("NumberInputButtonCaps", wintypes.USHORT),
            ("NumberInputValueCaps", wintypes.USHORT),
            ("NumberInputDataIndices", wintypes.USHORT),
            ("NumberOutputButtonCaps", wintypes.USHORT),
            ("NumberOutputValueCaps", wintypes.USHORT),
            ("NumberOutputDataIndices", wintypes.USHORT),
            ("NumberFeatureButtonCaps", wintypes.USHORT),
            ("NumberFeatureValueCaps", wintypes.USHORT),
            ("NumberFeatureDataIndices", wintypes.USHORT),
        ]

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_size_t),
            ("InternalHigh", ctypes.c_size_t),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", ctypes.c_void_p),
        ]

    _setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    _setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, ctypes.c_void_p, wintypes.DWORD]
    _setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    _setupapi.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), wintypes.DWORD, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)]
    _setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_SP_DEVINFO_DATA)]
    _setupapi.SetupDiEnumDeviceInfo.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_SP_DEVINFO_DATA)]
    _setupapi.SetupDiGetDevicePropertyW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SP_DEVINFO_DATA), ctypes.POINTER(_DEVPROPKEY), ctypes.POINTER(wintypes.ULONG), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD]

    _k32.CreateFileW.restype = ctypes.c_void_p
    _k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [ctypes.c_void_p]
    _k32.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    _k32.CreateEventW.restype = ctypes.c_void_p
    _k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    _k32.GetOverlappedResult.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    _k32.CancelIo.argtypes = [ctypes.c_void_p]

    _hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(_GUID)]
    _hid.HidD_GetAttributes.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDD_ATTRIBUTES)]
    _hid.HidD_GetProductString.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
    _hid.HidD_GetPreparsedData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    _hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]
    _hid.HidD_GetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]
    _hid.HidD_SetFeature.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wintypes.ULONG]

    _INVALID = ctypes.c_void_p(-1).value
    _RW = 0x80000000 | 0x40000000
    _SHARE = 3
    _OPEN = 3
    _OVERLAPPED_FLAG = 0x40000000

    _PKEY_BATT = _DEVPROPKEY(_GUID(0x104EA319, 0x6EE2, 0x4701, (ctypes.c_ubyte * 8)(0xBD, 0x47, 0x8D, 0xDB, 0xF4, 0x25, 0xBB, 0xE5)), 2)
    _PKEY_NAME = _DEVPROPKEY(_GUID(0xB725F130, 0x47EF, 0x101A, (ctypes.c_ubyte * 8)(0xA5, 0xF1, 0x02, 0x60, 0x8C, 0x9E, 0xEB, 0xAC)), 10)
    _PKEY_CLASS = _DEVPROPKEY(_GUID(0xA45C254E, 0xDF1C, 0x4EFD, (ctypes.c_ubyte * 8)(0x80, 0x20, 0x67, 0xD1, 0x46, 0xA8, 0x50, 0xE0)), 9)
    _PKEY_INST = _DEVPROPKEY(_GUID(0x78C34FC8, 0x104A, 0x4ACA, (ctypes.c_ubyte * 8)(0x9E, 0xA4, 0x52, 0x4D, 0x52, 0x99, 0x6E, 0x57)), 256)

    def _read_ov(h, length: int, timeout_ms: int = 500) -> bytes | None:
        ev = _k32.CreateEventW(None, True, False, None)
        ov = _OVERLAPPED(hEvent=ev)
        buf = ctypes.create_string_buffer(length)
        n = wintypes.DWORD(0)
        ok = _k32.ReadFile(h, buf, length, ctypes.byref(n), ctypes.byref(ov))
        if not ok:
            if _k32.GetLastError() == 997 and _k32.WaitForSingleObject(ev, timeout_ms) == 0:
                _k32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False)
                _k32.CloseHandle(ev)
                return buf.raw[: n.value]
            _k32.CancelIo(h)
            _k32.CloseHandle(ev)
            return None
        _k32.CloseHandle(ev)
        return buf.raw[: n.value]

    def _write_ov(h, data: bytes, timeout_ms: int = 400) -> bool:
        ev = _k32.CreateEventW(None, True, False, None)
        ov = _OVERLAPPED(hEvent=ev)
        buf = ctypes.create_string_buffer(data, len(data))
        n = wintypes.DWORD(0)
        ok = _k32.WriteFile(h, buf, len(data), ctypes.byref(n), ctypes.byref(ov))
        if not ok:
            if _k32.GetLastError() == 997 and _k32.WaitForSingleObject(ev, timeout_ms) == 0:
                _k32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False)
                _k32.CloseHandle(ev)
                return True
            _k32.CancelIo(h)
            _k32.CloseHandle(ev)
            return False
        _k32.CloseHandle(ev)
        return True

    def _enum_hid() -> list[dict]:
        guid = _GUID()
        _hid.HidD_GetHidGuid(ctypes.byref(guid))
        hdev = _setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x12)
        if not hdev or hdev == _INVALID:
            return []
        out = []
        cb_detail = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        idx = 0
        try:
            while True:
                did = _SP_DEVICE_INTERFACE_DATA(cbSize=ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA))
                if not _setupapi.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), idx, ctypes.byref(did)):
                    break
                idx += 1
                req = wintypes.DWORD(0)
                _setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), None, 0, ctypes.byref(req), None)
                if not req.value:
                    continue
                buf = ctypes.create_string_buffer(req.value)
                ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = cb_detail
                if not _setupapi.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), buf, req.value, None, None):
                    continue
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                h = _k32.CreateFileW(path, 0, _SHARE, None, _OPEN, 0, None)
                if h == _INVALID:
                    continue
                try:
                    attr = _HIDD_ATTRIBUTES(Size=ctypes.sizeof(_HIDD_ATTRIBUTES))
                    if not _hid.HidD_GetAttributes(h, ctypes.byref(attr)):
                        continue
                    wbuf = ctypes.create_unicode_buffer(128)
                    prod = wbuf.value if _hid.HidD_GetProductString(h, wbuf, 256) else ""
                    up = usage = in_len = out_len = feat_len = 0
                    ppd = ctypes.c_void_p()
                    if _hid.HidD_GetPreparsedData(h, ctypes.byref(ppd)):
                        caps = _HIDP_CAPS()
                        if _hid.HidP_GetCaps(ppd, ctypes.byref(caps)) == 0x00110000:
                            up, usage = caps.UsagePage, caps.Usage
                            in_len, out_len, feat_len = caps.InputReportByteLength, caps.OutputReportByteLength, caps.FeatureReportByteLength
                        _hid.HidD_FreePreparsedData(ppd)
                    out.append({
                        "path": path, "vid": attr.VendorID, "pid": attr.ProductID,
                        "prod": prod, "up": up, "usage": usage,
                        "in": in_len, "out": out_len, "feat": feat_len,
                    })
                finally:
                    _k32.CloseHandle(h)
        finally:
            _setupapi.SetupDiDestroyDeviceInfoList(hdev)
        return out

    def _query_hyperx(dev: dict) -> dict:
        h = _k32.CreateFileW(dev["path"], _RW, _SHARE, None, _OPEN, _OVERLAPPED_FLAG, None)
        if h == _INVALID:
            return {"pct": -1, "chg": 0, "st": "off"}
        try:
            pkt = bytes([0x21, 0xFF, 0x05] + [0x00] * max(0, dev["out"] - 3))
            if not _write_ov(h, pkt, 400):
                return {"pct": -1, "chg": 0, "st": "off"}
            # Descarta possiveis pacotes de volume/mute anteriores ate achar 0x21 FF 05
            for _ in range(3):
                resp = _read_ov(h, max(20, dev["in"]), 500)
                if not resp:
                    break
                if len(resp) >= 5 and resp[0] == 0x21 and resp[1] == 0xFF and resp[2] == 0x05:
                    if resp[3] < 0x0C:
                        return {"pct": -1, "chg": 0, "st": "off"}
                    pct, chg = _hyperx_pct(resp[3], resp[4])
                    return {"pct": pct, "chg": chg, "st": "ok"}
            return {"pct": -1, "chg": 0, "st": "off"}
        finally:
            _k32.CloseHandle(h)

    def _query_compx(feat_dev: dict, in_dev: dict | None, wired: bool) -> dict | None:
        hf = _k32.CreateFileW(feat_dev["path"], _RW, _SHARE, None, _OPEN, 0, None)
        if hf == _INVALID:
            return None
        hi = _INVALID
        if in_dev:
            hi = _k32.CreateFileW(in_dev["path"], _RW, _SHARE, None, _OPEN, _OVERLAPPED_FLAG, None)
        try:
            q = bytes([0x08, 0x04] + [0x00] * 14 + [0x49])
            if not _hid.HidD_SetFeature(hf, q, 17):
                return None
            resp = None
            if hi != _INVALID:
                for _ in range(3):
                    r = _read_ov(hi, max(17, in_dev["in"]), 350)
                    if not r:
                        break
                    if len(r) >= 8 and r[1] == 0x04:
                        resp = r
                        break
            if not resp:
                time.sleep(0.04)
                fbuf = ctypes.create_string_buffer(17)
                fbuf[0] = 0x08
                if _hid.HidD_GetFeature(hf, fbuf, 17) and fbuf.raw[1] == 0x04:
                    resp = fbuf.raw
            if not resp or resp[2] != 0x00:
                return {"pct": -1, "chg": 1 if wired else 0, "st": "sleep"}
            raw = resp[6]
            if raw == 0:
                return {"pct": -1, "chg": 1 if wired else 0, "st": "sleep"}
            pct = raw * 10 if raw <= 10 else min(100, raw)
            chg = 1 if wired or (resp[5] >= 4 and resp[7] == 1) else 0
            return {"pct": pct, "chg": chg, "st": "ok"}
        finally:
            if hi != _INVALID:
                _k32.CloseHandle(hi)
            _k32.CloseHandle(hf)

    def _pnp_str(hdev, devinfo, pkey) -> str:
        ptype = wintypes.ULONG()
        req = wintypes.DWORD()
        buf = ctypes.create_unicode_buffer(512)
        if _setupapi.SetupDiGetDevicePropertyW(hdev, ctypes.byref(devinfo), ctypes.byref(pkey), ctypes.byref(ptype), buf, 1024, ctypes.byref(req), 0):
            return buf.value
        return ""

    def _enum_bt_batteries(include_phones: bool = False) -> list[dict]:
        hdev = _setupapi.SetupDiGetClassDevsW(None, None, None, 0x06)
        if not hdev or hdev == _INVALID:
            return []
        bt_names: dict[str, str] = {}
        raw_bats: list[tuple[str, str, str, int]] = []
        idx = 0
        try:
            while True:
                di = _SP_DEVINFO_DATA(cbSize=ctypes.sizeof(_SP_DEVINFO_DATA))
                if not _setupapi.SetupDiEnumDeviceInfo(hdev, idx, ctypes.byref(di)):
                    break
                idx += 1
                inst = _pnp_str(hdev, di, _PKEY_INST)
                if not inst:
                    continue
                up_inst = inst.upper()
                # Guarda o nome amigavel do no principal Bluetooth (DEV_<MAC>)
                m = re.search(r"DEV_([0-9A-F]{12})", up_inst)
                if m:
                    nm = _pnp_str(hdev, di, _PKEY_NAME)
                    if nm:
                        bt_names[m.group(1)] = nm
                bbuf = ctypes.c_ubyte(0)
                ptype = wintypes.ULONG()
                req = wintypes.DWORD()
                if _setupapi.SetupDiGetDevicePropertyW(hdev, ctypes.byref(di), ctypes.byref(_PKEY_BATT), ctypes.byref(ptype), ctypes.byref(bbuf), 1, ctypes.byref(req), 0):
                    pct = int(bbuf.value)
                    if 0 <= pct <= 100:
                        nm = _pnp_str(hdev, di, _PKEY_NAME)
                        cls = _pnp_str(hdev, di, _PKEY_CLASS)
                        raw_bats.append((inst, nm, cls, pct))
        finally:
            _setupapi.SetupDiDestroyDeviceInfoList(hdev)

        out = []
        seen = set()
        for inst, nm, cls, pct in raw_bats:
            up_inst = inst.upper()
            # 0000111F = Handsfree Audio Gateway (celular pareado no Phone Link)
            if not include_phones and "{0000111F-" in up_inst:
                continue
            m = re.search(r"(?:DEV_|&|_)([0-9A-F]{12})(?:[\\&_]|$)", up_inst)
            mac = m.group(1) if m else up_inst
            if mac in seen:
                continue
            seen.add(mac)
            label = bt_names.get(mac) or nm or "Bluetooth"
            label = re.sub(r"\s*(Hands-Free.*|Avrcp.*|BLE|LE)$", "", label, flags=re.I).strip() or label
            low = (label + " " + cls).lower()
            if any(w in low for w in ("keyb", "teclado", "k596", "k6", "k5")):
                icon = "keyboard"
            elif any(w in low for w in ("mouse", "m913", "yooso")):
                icon = "mouse"
            elif any(w in low for w in ("head", "fone", "audio", "media", "airpod", "buds", "hyperx", "v8", "jbl", "sony", "qcy")):
                icon = "headset"
            else:
                icon = "battery"
            out.append({
                "id": f"bt_{mac.lower()}",
                "name": label[:18],
                "detail": f"{label} (Bluetooth)",
                "icon": icon,
                "pct": pct,
                "chg": 0,
                "st": "ok",
            })
        return out


class BatteryReader:
    def __init__(self, opts: dict | None = None):
        opts = opts or {}
        self._names: dict[str, str] = {str(k): str(v) for k, v in (opts.get("names") or {}).items()}
        self._hide: set[str] = {str(x).lower() for x in (opts.get("hide") or [])}
        self._include_phones = bool(opts.get("include_phones", False))
        self._show_unsupported_24g = bool(opts.get("show_unsupported_24g", True))
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self._cache: dict[str, tuple[int, int, float]] = {}  # id -> (pct, chg, ts)
        self._refresh()
        threading.Thread(target=self._loop, daemon=True, name="batteries").start()

    def _loop(self):
        while True:
            time.sleep(POLL_EVERY)
            try:
                self._refresh()
            except Exception:
                pass

    def get(self) -> list[dict]:
        with self._lock:
            return list(self._items)

    def _apply_prefs(self, items: list[dict]) -> list[dict]:
        out = []
        for it in items:
            if it["id"].lower() in self._hide or it["name"].lower() in self._hide:
                continue
            if it["id"] in self._names:
                it = {**it, "name": self._names[it["id"]][:18]}
            out.append(it)
        return out

    def _refresh(self):
        items = self._scan_windows() if os.name == "nt" else self._scan_linux()
        items = self._apply_prefs(items)
        with self._lock:
            self._items = items

    def _scan_windows(self) -> list[dict]:
        hids = _enum_hid()
        items: list[dict] = []
        now = time.monotonic()

        # 1. Mouses / teclados sem fio Compx/Areson (E-Yooso / Redragon 25A7:FA07/FA08, 3554:*)
        compx_feats = [d for d in hids if d["vid"] in (0x25A7, 0x3554) and d["up"] == 0xFF02 and d["feat"] == 17]
        wired_pids = {(d["vid"], d["pid"]) for d in hids if (d["vid"], d["pid"]) in ((0x25A7, 0xFA08),)}
        seen_compx = set()
        has_kb = False
        for fd in compx_feats:
            key = (fd["vid"], fd["pid"])
            if key in seen_compx:
                continue
            seen_compx.add(key)
            # Quando ligado no cabo (FA08) e com o dongle plugado (FA07), prefere consultar pelo cabo
            if key == (0x25A7, 0xFA07) and (0x25A7, 0xFA08) in wired_pids:
                continue
            in_dev = next((d for d in hids if d["vid"] == fd["vid"] and d["pid"] == fd["pid"] and d["up"] == 0xFF01 and d["in"] >= 17), None)
            is_kb = fd["pid"] in (0xFA09,) or "keyboard" in fd["prod"].lower()
            dev_id = f"compx_{fd['vid']:04x}_{'kb' if is_kb else 'mouse'}"
            res = _query_compx(fd, in_dev, wired=(fd["pid"] == 0xFA08))
            if not res:
                continue
            if res["pct"] >= 0:
                self._cache[dev_id] = (res["pct"], res["chg"], now)
            elif dev_id in self._cache and now - self._cache[dev_id][2] < SLEEP_HOLD_SEC:
                # Mouse em repouso: mantem a ultima porcentagem lida enquanto o receptor segue no USB
                pct, chg, _ = self._cache[dev_id]
                res = {"pct": pct, "chg": chg, "st": "ok"}
            if is_kb:
                has_kb = True
            items.append({
                "id": dev_id,
                "name": "Teclado" if is_kb else "Mouse",
                "detail": f"{'Teclado' if is_kb else 'Mouse E-Yooso / Redragon'} ({fd['vid']:04X}:{fd['pid']:04X})",
                "icon": "keyboard" if is_kb else "mouse",
                **res,
            })

        # 2. Fone HyperX Cloud Flight Wireless (0951:1723 / 0951:16C4)
        hx_devs = [d for d in hids if d["vid"] == 0x0951 and d["pid"] in (0x1723, 0x16C4) and d["up"] == 0xFF90 and d["out"] >= 20]
        for hd in hx_devs[:1]:
            res = _query_hyperx(hd)
            items.append({
                "id": "hyperx_flight",
                "name": "HyperX",
                "detail": hd["prod"] or f"HyperX Wireless ({hd['vid']:04X}:{hd['pid']:04X})",
                "icon": "headset",
                **res,
            })

        # 3. Perifericos Bluetooth com servico de bateria no Windows
        for bt in _enum_bt_batteries(self._include_phones):
            if bt["icon"] == "keyboard":
                has_kb = True
            items.append(bt)

        # 4. Teclado 2.4G sem telemetria de bateria no receptor USB (ex.: Redragon/MosArt 062A:38B3 ou Sinowealth 258A:010C)
        if self._show_unsupported_24g and not has_kb:
            kb_dongle = next(
                (d for d in hids if (d["vid"], d["pid"]) in ((0x062A, 0x38B3), (0x062A, 0x8519), (0x258A, 0x010C))),
                None,
            )
            if kb_dongle:
                items.append({
                    "id": "kb_24g",
                    "name": "Teclado",
                    "detail": f"Teclado 2.4G ({kb_dongle['vid']:04X}:{kb_dongle['pid']:04X} — receptor nao envia % ao PC)",
                    "icon": "keyboard",
                    "pct": -1,
                    "chg": 0,
                    "st": "na",
                })

        return items

    def _scan_linux(self) -> list[dict]:
        base = Path("/sys/class/power_supply")
        if not base.exists():
            return []
        items = []
        for p in sorted(base.iterdir()):
            try:
                scope = (p / "scope").read_text().strip() if (p / "scope").exists() else ""
                if scope != "Device" and not p.name.startswith(("hid-", "sony_controller", "ulli")):
                    continue
                cap = int((p / "capacity").read_text().strip())
                model = (p / "model_name").read_text().strip() if (p / "model_name").exists() else p.name
                status = (p / "status").read_text().strip().lower() if (p / "status").exists() else ""
                low = model.lower()
                icon = "keyboard" if "keyb" in low else "mouse" if "mouse" in low else "headset" if ("head" in low or "hyperx" in low) else "battery"
                items.append({
                    "id": p.name,
                    "name": model[:14],
                    "detail": model,
                    "icon": icon,
                    "pct": max(0, min(100, cap)),
                    "chg": 1 if status == "charging" else 0,
                    "st": "ok",
                })
            except (OSError, ValueError):
                continue
        return items
