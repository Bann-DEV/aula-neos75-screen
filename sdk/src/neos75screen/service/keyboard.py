"""The keyboard part of the service (in place of Aula Hub): keymap, both knobs written into the keyboard, lighting,
system settings, macros, advanced keys (tap dance), battery. Talks VIA to the keyboard's main controller (`neos75screen.via`); the screen is not
involved. The USB interface is opened for each request and closed again, so Aula Hub (or VIA) can still be used.

On the first successful read a backup of everything this can change is saved (`keyboard_backup.json` next to
the settings); `restore()` writes it back. The backup may hold keycodes that are otherwise never written (the
factory Fn+PrtSc screen reset): restoring them is allowed because they are the keyboard's own values.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .. import keycodes, via
from ..live import library

SENTINELS = range(0x68, 0x70)  # F13..F20 in preference order
KNOB_LABELS = {"cw": "音量旋钮顺时针", "ccw": "音量旋钮逆时针", "press": "音量旋钮按下"}

DEFINITION = "AULA-Neos75_via_v3.json"


@dataclass(frozen=True)
class ScreenPresetSlot:
    """One idle/redundant Fn-layer position filled by the reversible screen-control keymap preset."""

    id: str
    kind: str  # "key" | "encoder"
    layer: int
    keycode: int
    action: str
    combo: str
    row: int | None = None
    col: int | None = None
    encoder: int | None = None
    gesture: str | None = None  # "cw" | "ccw"
    safe_originals: tuple[int, ...] = (0x0001, 0x0000)


SCREEN_CONTROL_PRESET: tuple[ScreenPresetSlot, ...] = (
    ScreenPresetSlot("fn_round", "key", 1, 0x6B, "screen:primary", "Fn + 圆键",
                     row=5, col=9, safe_originals=(0x0001, 0x0000)),
    ScreenPresetSlot("fn_scr_press", "key", 1, 0x6C, "screen:secondary", "Fn + 屏幕旋钮按下",
                     row=5, col=8, safe_originals=(0x0001, 0x0000, 0x00A8)),
    ScreenPresetSlot("fn_scr_ccw", "encoder", 1, 0x6D, "screen:prev", "Fn + 屏幕旋钮逆转",
                     encoder=1, gesture="ccw", safe_originals=(0x0001, 0x0000, 0x7E10)),
    ScreenPresetSlot("fn_scr_cw", "encoder", 1, 0x6E, "screen:next", "Fn + 屏幕旋钮顺转",
                     encoder=1, gesture="cw", safe_originals=(0x0001, 0x0000, 0x7E0F)),
    ScreenPresetSlot("fn_home", "key", 1, 0x6F, "screen:up", "Fn + Home",
                     row=1, col=14, safe_originals=(0x0001, 0x0000)),
    ScreenPresetSlot("fn_end", "key", 1, 0x70, "screen:down", "Fn + End",
                     row=2, col=14, safe_originals=(0x0001, 0x0000)),
    ScreenPresetSlot("fn_comma", "key", 1, 0x71, "screen:left", "Fn + ,",
                     row=4, col=8, safe_originals=(0x0001, 0x0000)),
    ScreenPresetSlot("fn_dot", "key", 1, 0x72, "screen:right", "Fn + .",
                     row=4, col=9, safe_originals=(0x0001, 0x0000)),
)
_SCREEN_PRESET_BY_ID: dict[str, ScreenPresetSlot] = {slot.id: slot for slot in SCREEN_CONTROL_PRESET}


def definition_paths() -> list[Path]:
    return [library.ROOT / "design" / "official" / DEFINITION]


class KeyboardControl:
    _CATALOG: dict | None = None

    def __init__(self, data_dir: Path, opener=None, log=None, simulated: bool = False,  # noqa: ANN001
                 on_summary_change: Callable[[dict | None], None] | None = None) -> None:
        self.backup_path = data_dir / "keyboard_backup.json"
        self.knob_enhance_path = data_dir / "knob_via_tx.json"
        self.screen_preset_path = data_dir / "screen_preset_tx.json"
        self.names_path = data_dir / "keyboard_names.json"     # our own labels for macros and advanced keys
        self.definition = via.load_definition(*definition_paths())
        self._layout_cache: list[dict] | None | bool = False
        self._opener = opener or (lambda: via.Keyboard.open(self.definition))
        self._log = log or (lambda message: None)
        self._lock = threading.RLock()
        self.last_error: str | None = None
        self.simulated = simulated          # --fake: a simulated keyboard, never the user's
        self._via_cache: dict | None = None
        self._on_summary_change = on_summary_change

    def set_on_summary_change(self, callback: Callable[[dict | None], None] | None) -> None:
        with self._lock:
            self._on_summary_change = callback

    def cached_summary_input(self) -> dict | None:
        """Read-only copy of the last observed VIA state (macro bodies omitted). Never touches HID."""
        with self._lock:
            return copy.deepcopy(self._via_cache) if self._via_cache is not None else None

    def _emit_summary(self) -> None:
        with self._lock:
            cb = self._on_summary_change
            snap = copy.deepcopy(self._via_cache) if self._via_cache is not None else None
        if cb is not None:
            cb(snap)

    def _cache_from_state(self, data: dict) -> None:
        macros = data.get("macros")
        macro_counts = [len(m) for m in macros] if isinstance(macros, list) else []
        with self._lock:
            self._via_cache = {
                "keymap": copy.deepcopy(data.get("keymap") or []),
                "encoders": copy.deepcopy(data.get("encoders") or []),
                "macro_counts": macro_counts,
                "tap_dances": copy.deepcopy(data.get("tap_dances") or []),
                "labels": copy.deepcopy(data.get("labels") or self.labels()),
            }

    def _mutate_via_cache(self, fn: Callable[[dict], None]) -> None:
        with self._lock:
            if self._via_cache is None:
                return
            fn(self._via_cache)
        self._emit_summary()

    @staticmethod
    def _cache_set_key(cache: dict, layer: int, row: int, col: int, code: int) -> None:
        km = cache["keymap"]
        if 0 <= layer < len(km) and 0 <= row < len(km[layer]) and 0 <= col < len(km[layer][row]):
            km[layer][row][col] = code
        encs = cache["encoders"]
        for enc_idx, coords in via.KNOB_PRESS.items():
            if coords == (row, col) and 0 <= layer < len(encs) and 0 <= enc_idx < len(encs[layer]):
                encs[layer][enc_idx]["press"] = code

    @staticmethod
    def _cache_set_encoder(cache: dict, layer: int, encoder: int, gesture: str, code: int) -> None:
        encs = cache["encoders"]
        if 0 <= layer < len(encs) and 0 <= encoder < len(encs[layer]):
            encs[layer][encoder][gesture] = code
        if gesture == "press":
            row, col = via.KNOB_PRESS[encoder]
            KeyboardControl._cache_set_key(cache, layer, row, col, code)

    def _with(self, fn):  # noqa: ANN001, ANN202
        with self._lock:
            kb = self._opener()
            try:
                result = fn(kb)
                self.last_error = None
                return result
            finally:
                kb.close()

    # --- reads ---

    def state(self) -> dict:
        backup_info: list[tuple[bool, str | None]] = []

        def read(kb: via.Keyboard) -> dict:
            layers = kb.layer_count()
            km = kb.keymap(layers)
            data = {"connection": kb.connection, "protocol": kb.protocol(), "layers": layers,
                    "rows": kb.rows, "cols": kb.cols, "keymap": km, "encoders": kb.encoders(layers, keymap=km),
                    "lighting": kb.lighting(), "system": kb.system(), "battery": kb.battery()}
            data.update(self._extras(kb))
            backup_info.append(self._ensure_backup(data))
            data.pop("macro_bytes", None)
            return data
        data = self._with(read)
        codes = {c for layer in data["keymap"] for row in layer for c in row}
        codes |= {v for layer in data["encoders"] for knob in layer for v in knob.values()}
        codes |= {td[f] for td in data.get("tap_dances") or [] for f in via.TD_FIELDS}
        data["names"] = {str(c): keycodes.describe(c) for c in sorted(codes)}
        data["layout"] = self.layout()
        data["backup"], data["backup_time"] = backup_info[0] if backup_info else (self.backup_path.exists(), None)
        data["labels"] = self.labels()
        data["simulated"] = self.simulated
        data["screen_preset"] = self._screen_preset_from_state(data)
        self._cache_from_state(data)
        self._emit_summary()
        return data

    @staticmethod
    def _extras(kb: via.Keyboard) -> dict:
        """Macros and advanced keys; None each when the keyboard does not answer them (they are not essential)."""
        out: dict = {"macros": None, "macro_space": None, "macro_bytes": None, "tap_dances": None}
        try:
            count, size = kb.macro_info()
            raw = kb.macro_bytes()
            out["macros"] = via.parse_macros(raw, count)
            out["macro_bytes"] = raw.hex()
            out["macro_space"] = {"count": count, "size": size, "used": len(via.encode_macros(out["macros"]))}
        except (via.ViaError, ValueError):
            pass
        try:
            out["tap_dances"] = kb.tap_dances()
        except (via.ViaError, ValueError):
            pass
        return out

    def labels(self) -> dict:
        try:
            data = json.loads(self.names_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        return {"macros": dict(data.get("macros") or {}), "tap_dances": dict(data.get("tap_dances") or {})}

    def set_label(self, kind: str, index: int, name: str) -> dict:
        if kind not in ("macros", "tap_dances"):
            raise ValueError("kind is macros or tap_dances")
        data = self.labels()
        name = str(name).strip()[:24]
        if name:
            data[kind][str(index)] = name
        else:
            data[kind].pop(str(index), None)
        self.names_path.parent.mkdir(parents=True, exist_ok=True)
        self.names_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self._mutate_via_cache(lambda c: c.__setitem__("labels", copy.deepcopy(data)))
        return data

    def layout(self) -> list[dict] | None:
        """Key positions from the official definition (KLE rows): [{row, col, x, y, w, h, encoder?}]."""
        if not self.definition:
            return None
        if self._layout_cache is False:
            self._layout_cache = kle_keys(self.definition["layouts"]["keymap"])
        return self._layout_cache  # type: ignore[return-value]

    def battery(self) -> dict | None:
        return self._with(lambda kb: kb.battery())

    @classmethod
    def catalog(cls) -> dict:
        if cls._CATALOG is None:
            cls._CATALOG = {
                "keycodes": keycodes.catalog(),
                "effects": [{"id": k, "name": v, "speed": k not in via.NO_SPEED, "color": k not in via.NO_COLOR}
                            for k, v in via.EFFECTS.items()],
                "system": [{"item": item, "label": label, "options": [{"value": v, "label": t} for v, t in opts.items()]}
                           for item, (label, opts) in via.SYSTEM_ITEMS.items()],
                "knobs": [{"encoder": 1, "label": "屏幕旋钮"}, {"encoder": 0, "label": "音量旋钮"}],
            }
        return cls._CATALOG

    # --- writes ---

    def set_key(self, layer: int, row: int, col: int, keycode: int) -> dict:
        self._backup_first()
        value = self._with(lambda kb: kb.set_keycode(layer, row, col, keycode))
        self._mutate_via_cache(lambda c: self._cache_set_key(c, layer, row, col, value))
        self._log(f"keyboard: layer {layer} key {row},{col} = {keycodes.describe(value)['label']}")
        return keycodes.describe(value)

    def swap_keys(self, layer: int, first: dict, second: dict) -> dict:
        """Exchange two previewed bindings on one handle, never trusting client keycodes."""
        slots = []
        for item in (first, second):
            if not all(type(item.get(k)) is int for k in ("row", "col", "code")):
                raise ValueError("键位信息不完整")
            slots.append((item["row"], item["col"], item["code"]))
        if slots[0][:2] == slots[1][:2] or slots[0][2] == slots[1][2]:
            raise ValueError("请选择两个功能不同的键位")

        def swap(kb: via.Keyboard) -> dict:
            if not 0 <= layer < kb.layer_count():
                raise ValueError("键盘层无效")
            tx = self._knob_tx()
            for row, col, expected in slots:
                if not (0 <= row < kb.rows and 0 <= col < kb.cols):
                    raise ValueError("键位无效")
                if keycodes.forbidden(expected):
                    raise ValueError("不能交换复位或引导键")
                if tx and tx["layer"] == layer and any(s["sentinel"] == expected for s in tx["slots"]):
                    raise ValueError("请先还原旋钮增强模式")
                if kb.keycode(layer, row, col) != expected:
                    raise ValueError("键位已变化，请刷新后重试")

            attempted = []
            try:
                for (row, col, original), (_, _, new) in zip(slots, reversed(slots)):
                    attempted.append((row, col, original, new))
                    if kb.set_keycode(layer, row, col, new) != new:
                        raise via.ViaError("写入后校验失败")
            except Exception as exc:
                restored = True
                for row, col, original, new in reversed(attempted):
                    try:
                        current = kb.keycode(layer, row, col)
                        if current == new:
                            current = kb.set_keycode(layer, row, col, original)
                        if current != original:
                            restored = False
                    except Exception:
                        restored = False
                note = "已还原原键位" if restored else "未能确认还原，请重新连接并检查两个键位"
                raise via.ViaError(f"交换失败，{note}") from exc
            return {"ok": True}

        self._backup_first()
        res = self._with(swap)
        (r0, c0, code0), (r1, c1, code1) = slots
        self._mutate_via_cache(lambda c: (self._cache_set_key(c, layer, r0, c0, code1), self._cache_set_key(c, layer, r1, c1, code0)))
        return res

    def set_knob(self, layer: int, encoder: int, gesture: str, keycode: int) -> dict:
        """gesture: cw, ccw (the encoder) or press (its matrix key)."""
        self._backup_first()
        if gesture == "press":
            row, col = via.KNOB_PRESS[encoder]
            value = self._with(lambda kb: kb.set_keycode(layer, row, col, keycode))
        elif gesture in ("cw", "ccw"):
            value = self._with(lambda kb: kb.set_encoder(layer, encoder, gesture == "cw", keycode))
        else:
            raise ValueError("gesture is cw, ccw or press")
        self._log(f"keyboard: layer {layer} knob {encoder} {gesture} = {keycodes.describe(value)['label']}")
        self._mutate_via_cache(lambda c: self._cache_set_encoder(c, layer, encoder, gesture, value))
        return keycodes.describe(value)

    # --- reversible volume-knob bindings ---

    @staticmethod
    def _save_tx_file(path: Path, tx: dict | None) -> None:
        if not tx or not tx.get("slots"):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(tx, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)

    def _knob_tx(self) -> dict | None:
        try:
            return json.loads(self.knob_enhance_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def _save_knob_tx(self, tx: dict) -> None:
        self._save_tx_file(self.knob_enhance_path, tx)

    @staticmethod
    def _knob_read(kb, layer: int, slot: str) -> int:
        if slot == "press":
            return kb.keycode(layer, *via.KNOB_PRESS[0])
        return kb.encoder(layer, 0, slot == "cw")

    @staticmethod
    def _knob_write(kb, layer: int, slot: str, code: int) -> None:
        # Both VIA setters read the same slot back through SafeApi.
        if slot == "press":
            actual = kb.set_keycode(layer, *via.KNOB_PRESS[0], code)
        elif slot in ("cw", "ccw"):
            actual = kb.set_encoder(layer, 0, slot == "cw", code)
        else:
            raise ValueError(f"未知旋钮位置 {slot}")
        if actual != code:
            raise via.ViaError(f"{KNOB_LABELS[slot]} 校验失败，期望 {code:#06x}，读到 {actual:#06x}")

    def _knob_status(self, tx: dict | None, kb=None) -> dict:
        tx = tx or {}
        active = tx.get("status") == "active"
        slots = []
        for row in tx.get("slots", []):
            slot, original, sentinel = row["slot"], row["original"], row["sentinel"]
            item = dict(row, label=KNOB_LABELS[slot], original_desc=keycodes.describe(original),
                        sentinel_desc=keycodes.describe(sentinel))
            if kb is not None:
                current = self._knob_read(kb, tx["layer"], slot)
                item.update(current=current, current_desc=keycodes.describe(current),
                            matches_sentinel=current == sentinel, conflict=current not in (original, sentinel, row.get("previous_sentinel")))
            slots.append(item)
        return {"active": active, "status": tx.get("status", "inactive"), "layer": tx.get("layer"),
                "include_press": tx.get("include_press", False), "slots": slots, "created_at": tx.get("created_at"),
                "via_keys": {s["slot"]: s["sentinel_desc"]["label"].lower() for s in slots} if active else {},
                "simulated": self.simulated}

    def knob_enhance_status(self, live: bool = False) -> dict:
        with self._lock:
            tx = self._knob_tx()
            if live and tx:
                return self._with(lambda kb: self._knob_status(tx, kb))
            return self._knob_status(tx)

    @staticmethod
    def _knob_layout(kb, layer):
        layers = kb.layer_count()
        if type(layer) is not int or not 0 <= layer < layers:
            raise ValueError("键盘层号超出范围")
        km = kb.keymap(layers)
        encoders = kb.encoders(layers, keymap=km)
        press_row, press_col = via.KNOB_PRESS[0]
        knob = encoders[layer][0].copy()
        occupied = {}
        fingerprint_codes = []
        for index, matrix in enumerate(km):
            for r, row in enumerate(matrix):
                for c, code in enumerate(row):
                    if (index, r, c) == (layer, press_row, press_col):
                        continue
                    fingerprint_codes.append(code)
                    if code in SENTINELS:
                        occupied[code] = f"层 {index} 按键 ({r}, {c})"
            for encoder, slots in enumerate(encoders[index]):
                if (index, encoder) == (layer, 0):
                    continue
                for direction in ("cw", "ccw"):
                    code = slots[direction]
                    fingerprint_codes.append(code)
                    if code in SENTINELS:
                        occupied[code] = f"层 {index} 旋钮 {encoder} {direction}"
        fingerprint = hashlib.sha256(json.dumps(fingerprint_codes).encode("ascii")).hexdigest()
        return {"connection": kb.connection, "serial": kb.serial, "fingerprint": fingerprint}, knob, occupied

    @staticmethod
    def _check_knob_device(tx, live, knob):
        saved = tx.get("device")
        if not saved:  # Journals created before device identities used per-slot comparisons.
            return
        if saved.get("serial") and live["serial"]:
            mismatch = saved["serial"] != live["serial"]
        else:
            mismatch = (saved["fingerprint"] != live["fingerprint"]
                        and not all(knob[r["slot"]] in (r["sentinel"], r.get("previous_sentinel"))
                                    for r in tx["slots"]))
        if mismatch:
            raise ValueError("当前键盘与旋钮事务记录的设备不匹配，请连接原键盘。")

    def enable_knob_enhance(self, *, layer: int = 0, include_press: bool = False) -> dict:
        def enable(kb):
            if type(include_press) is not bool:
                raise ValueError("include_press 应为布尔值")
            previous = self._knob_tx()
            if previous and (previous["status"] != "active" or previous["layer"] != layer):
                raise ValueError("已有旋钮增强事务，请先还原")
            rows = {row["slot"]: row for row in previous["slots"]} if previous else {}
            device, knob, occupied = self._knob_layout(kb, layer)
            if previous:
                self._check_knob_device(previous, device, knob)
            if not include_press:
                press = rows["press"]["original"] if "press" in rows else knob["press"]
                if press in SENTINELS:
                    occupied[press] = KNOB_LABELS["press"]
            wanted_slots = ("cw", "ccw", "press") if include_press else ("cw", "ccw")
            assigned = {slot: rows[slot]["sentinel"] for slot in wanted_slots
                        if slot in rows and rows[slot]["sentinel"] not in occupied}
            missing = [slot for slot in wanted_slots if slot not in assigned]
            free = [code for code in SENTINELS if code not in occupied and code not in assigned.values()]
            if len(free) < len(missing):
                conflicts = "，".join(f"F{k - 0x68 + 13}（{v}）" for k, v in sorted(occupied.items()))
                raise ValueError(f"可用增强功能键不足，已占用：{conflicts}")
            assigned.update(zip(missing, free))
            selected, changes = [], []
            for slot in KNOB_LABELS:
                wanted = slot != "press" or include_press
                if not wanted and slot not in rows:
                    continue
                current = knob[slot]
                if slot not in rows:
                    if keycodes.forbidden(current):
                        raise ValueError(f"{KNOB_LABELS[slot]} 包含受保护键码 {current:#06x}")
                    rows[slot] = {"slot": slot, "original": current, "sentinel": assigned[slot]}
                elif current != rows[slot]["sentinel"] and (wanted or current != rows[slot]["original"]):
                    raise ValueError(f"{KNOB_LABELS[slot]} 已被修改，请先还原")
                if wanted:
                    active = dict(rows[slot], sentinel=assigned[slot])
                    if active["sentinel"] != rows[slot]["sentinel"]:
                        # Either mapping may be live after an interrupted reassignment.
                        rows[slot] = dict(active, previous_sentinel=rows[slot]["sentinel"])
                    selected.append(active)
                target = assigned[slot] if wanted else rows[slot]["original"]
                if current != target:
                    changes.append((slot, current, target))

            if previous and previous["include_press"] == include_press and not changes:
                return self._knob_status(previous)
            created = previous["created_at"] if previous else time.strftime("%Y-%m-%d %H:%M:%S")
            tx = {"layer": layer, "include_press": include_press, "created_at": created,
                  "device": (previous or {}).get("device", device), "status": "pending", "slots": list(rows.values())}
            self._save_knob_tx(tx)  # include the press until its restoration has been verified
            attempted = []
            try:
                for slot, current, target in changes:
                    attempted.append((slot, current, target))
                    self._knob_write(kb, layer, slot, target)
                tx.update(status="active", slots=selected)
                self._save_knob_tx(tx)
                self._sync_cached_encoder(layer, [(slot, target) for slot, _, target in changes])
            except Exception:
                # Include the failed write: it may have reached EEPROM before the read-back failed.
                unresolved = set()
                for slot, current, target in reversed(attempted):
                    try:
                        if self._restore_slot(kb, layer, slot, current, target):
                            continue
                    except Exception:
                        pass  # keep the original in the journal for a subsequent restore
                    unresolved.add(slot)
                if unresolved:
                    unresolved.update(row["slot"] for row in (previous or {}).get("slots", []))
                    self._save_knob_tx(dict(tx, status="pending", slots=[rows[s] for s in rows if s in unresolved]))
                else:
                    self._save_knob_tx(previous or {"slots": []})
                raise
            return self._knob_status(tx)

        with self._lock:
            self._backup_first()
            return self._with(enable)

    def _sync_cached_encoder(self, layer: int, updates: list[tuple[str, int]]) -> None:
        if self._via_cache is None or not updates:
            return
        for slot, code in updates:
            self._cache_set_encoder(self._via_cache, layer, 0, slot, code)

    def _restore_slot(self, kb, layer: int, slot: str, original: int, sentinel: int,
                      force: bool = False, previous_sentinel: int | None = None) -> bool:
        current = self._knob_read(kb, layer, slot)
        if current == original:
            return True
        if current not in (sentinel, previous_sentinel) and not force:
            return False
        self._knob_write(kb, layer, slot, original)
        return True

    def _restore_knob_slots(self, kb, tx: dict, force: bool) -> dict:
        if not force and tx.get("device"):
            device, knob, _ = self._knob_layout(kb, tx["layer"])
            self._check_knob_device(tx, device, knob)
        tx["status"] = "pending"
        self._save_knob_tx(tx)
        remaining, conflicts, errors = [], [], []
        restored_slots: list[tuple[str, int]] = []
        layer = tx["layer"]
        for row in tx["slots"]:
            slot, original = row["slot"], row["original"]
            try:
                if self._restore_slot(kb, layer, slot, original, row["sentinel"], force, row.get("previous_sentinel")):
                    restored_slots.append((slot, original))
                    continue
                conflicts.append(slot)
            except Exception as exc:  # continue restoring independent slots; retain unknown outcomes for a retry
                errors.append(f"{slot}: {exc}")
            remaining.append(row)
        self._sync_cached_encoder(layer, restored_slots)
        tx.update(slots=remaining, status="pending" if errors else "conflict")
        self._save_knob_tx(tx)
        if errors:
            raise via.ViaError("还原未完成：" + "，".join(errors))
        return {**self._knob_status(tx if remaining else None), "conflicts": conflicts}

    def restore_knob_enhance(self, *, force: bool = False) -> dict:
        if type(force) is not bool:
            raise ValueError("force 应为布尔值")
        with self._lock:
            tx = self._knob_tx()
            if not tx:
                return {**self._knob_status(None), "conflicts": []}
            return self._with(lambda kb: self._restore_knob_slots(kb, tx, force))

    # --- reversible Fn-layer screen-control keymap preset ---

    def _preset_tx(self) -> dict | None:
        try:
            data = json.loads(self.screen_preset_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def _save_preset_tx(self, tx: dict | None) -> None:
        self._save_tx_file(self.screen_preset_path, tx)

    @staticmethod
    def _preset_read(kb: via.Keyboard, slot: ScreenPresetSlot) -> int:
        if slot.kind == "key":
            assert slot.row is not None and slot.col is not None
            return kb.keycode(slot.layer, slot.row, slot.col)
        assert slot.encoder is not None and slot.gesture in ("cw", "ccw")
        return kb.encoder(slot.layer, slot.encoder, slot.gesture == "cw")

    @staticmethod
    def _preset_write(kb: via.Keyboard, slot: ScreenPresetSlot, code: int) -> None:
        if slot.kind == "key":
            assert slot.row is not None and slot.col is not None
            actual = kb.set_keycode(slot.layer, slot.row, slot.col, code)
        else:
            assert slot.encoder is not None and slot.gesture in ("cw", "ccw")
            actual = kb.set_encoder(slot.layer, slot.encoder, slot.gesture == "cw", code)
        if actual != code:
            raise via.ViaError(f"{slot.combo} 校验失败，期望 {code:#06x}，读到 {actual:#06x}")

    @staticmethod
    def _preset_current_from_maps(slot: ScreenPresetSlot, keymap: list, encoders: list) -> int | None:
        if slot.kind == "key":
            if slot.row is not None and slot.col is not None and 0 <= slot.layer < len(keymap) and 0 <= slot.row < len(keymap[slot.layer]) and 0 <= slot.col < len(keymap[slot.layer][slot.row]):
                return int(keymap[slot.layer][slot.row][slot.col])
            return None
        if slot.encoder is not None and slot.gesture in ("cw", "ccw") and 0 <= slot.layer < len(encoders) and 0 <= slot.encoder < len(encoders[slot.layer]):
            return int(encoders[slot.layer][slot.encoder][slot.gesture])
        return None

    def _sync_cached_preset(self, updates: list[tuple[ScreenPresetSlot, int]]) -> None:
        if self._via_cache is None or not updates:
            return
        for slot, code in updates:
            if slot.kind == "key":
                assert slot.row is not None and slot.col is not None
                self._cache_set_key(self._via_cache, slot.layer, slot.row, slot.col, code)
            else:
                assert slot.encoder is not None and slot.gesture in ("cw", "ccw")
                self._cache_set_encoder(self._via_cache, slot.layer, slot.encoder, slot.gesture, code)

    def _build_preset_status(self, current_map: dict[str, int | None], tx: dict | None) -> dict:
        tx_rows = {row["id"]: row for row in (tx or {}).get("slots", []) if isinstance(row, dict) and "id" in row}
        slots = []
        applied_count = available_count = custom_count = 0
        for slot in SCREEN_CONTROL_PRESET:
            cur = current_map.get(slot.id)
            rec = tx_rows.get(slot.id)
            if cur is None:
                state = "unknown"
            elif cur == slot.keycode:
                state = "applied"
                applied_count += 1
            elif cur in slot.safe_originals:
                state = "available"
                available_count += 1
            else:
                state = "custom"
                custom_count += 1
            item: dict = {
                "id": slot.id,
                "kind": slot.kind,
                "layer": slot.layer,
                "combo": slot.combo,
                "action": slot.action,
                "keycode": slot.keycode,
                "target_desc": keycodes.describe(slot.keycode),
                "state": state,
            }
            if slot.kind == "key":
                item["row"], item["col"] = slot.row, slot.col
            else:
                item["encoder"], item["gesture"] = slot.encoder, slot.gesture
            if cur is not None:
                item["current"] = cur
                item["current_desc"] = keycodes.describe(cur)
            if rec is not None and isinstance(rec.get("original"), int):
                item["original"] = rec["original"]
                item["original_desc"] = keycodes.describe(rec["original"])
            slots.append(item)
        if applied_count > 0 and available_count == 0:
            status = "active"
        elif applied_count > 0:
            status = "partial"
        else:
            status = "inactive"
        return {
            "status": status,
            "active": status == "active",
            "can_restore": bool(tx_rows),
            "applied_count": applied_count,
            "available_count": available_count,
            "custom_count": custom_count,
            "created_at": (tx or {}).get("created_at"),
            "slots": slots,
            "simulated": self.simulated,
        }

    def _screen_preset_from_state(self, data: dict) -> dict:
        keymap = data.get("keymap") or []
        encoders = data.get("encoders") or []
        current_map = {
            slot.id: self._preset_current_from_maps(slot, keymap, encoders)
            for slot in SCREEN_CONTROL_PRESET
        }
        return self._build_preset_status(current_map, self._preset_tx())

    def screen_preset_status(self, *, live: bool = True) -> dict:
        with self._lock:
            tx = self._preset_tx()
            if not live:
                snap = self._via_cache or {}
                current_map = {
                    slot.id: self._preset_current_from_maps(slot, snap.get("keymap") or [], snap.get("encoders") or [])
                    for slot in SCREEN_CONTROL_PRESET
                }
                return self._build_preset_status(current_map, tx)

            def read(kb: via.Keyboard) -> dict:
                if kb.layer_count() < 2:
                    raise ValueError("键盘不支持 Fn 层")
                current_map = {slot.id: self._preset_read(kb, slot) for slot in SCREEN_CONTROL_PRESET}
                return self._build_preset_status(current_map, tx)

            return self._with(read)

    def apply_screen_preset(self, *, force: bool = False) -> dict:
        if type(force) is not bool:
            raise ValueError("force 应为布尔值")

        def apply(kb: via.Keyboard) -> tuple[dict, list[tuple[ScreenPresetSlot, int]]]:
            if kb.layer_count() < 2:
                raise ValueError("键盘不支持 Fn 层")
            previous = self._preset_tx()
            rows = {row["id"]: dict(row) for row in (previous or {}).get("slots", [])
                    if isinstance(row, dict) and row.get("id") in _SCREEN_PRESET_BY_ID}
            current_map: dict[str, int | None] = {}
            planned: list[tuple[ScreenPresetSlot, int, int]] = []
            skipped: list[str] = []
            for slot in SCREEN_CONTROL_PRESET:
                cur = self._preset_read(kb, slot)
                current_map[slot.id] = cur
                if cur == slot.keycode:
                    continue
                if keycodes.forbidden(cur):
                    skipped.append(slot.id)
                    continue
                if cur in slot.safe_originals or force:
                    planned.append((slot, cur, slot.keycode))
                else:
                    skipped.append(slot.id)

            if not planned:
                return {**self._build_preset_status(current_map, previous), "applied": [], "skipped": skipped}, []

            created = (previous or {}).get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")
            next_rows = dict(rows)
            for slot, original, target in planned:
                if slot.id not in next_rows:
                    next_rows[slot.id] = {"id": slot.id, "original": original, "keycode": target}
                else:
                    next_rows[slot.id]["keycode"] = target
            tx = {"created_at": created, "status": "pending",
                  "slots": [next_rows[s.id] for s in SCREEN_CONTROL_PRESET if s.id in next_rows]}
            self._save_preset_tx(tx)

            attempted: list[tuple[ScreenPresetSlot, int, int]] = []
            try:
                for slot, original, target in planned:
                    attempted.append((slot, original, target))
                    self._preset_write(kb, slot, target)
                    current_map[slot.id] = target
                tx["status"] = "active"
                self._save_preset_tx(tx)
            except Exception:
                unresolved: set[str] = set()
                for slot, original, target in reversed(attempted):
                    try:
                        now_code = self._preset_read(kb, slot)
                        if now_code == original:
                            continue
                        if now_code == target:
                            self._preset_write(kb, slot, original)
                            continue
                    except Exception:
                        pass
                    unresolved.add(slot.id)
                if unresolved:
                    keep = set(rows) | unresolved
                    self._save_preset_tx({
                        "created_at": created,
                        "status": "pending",
                        "slots": [next_rows[s.id] for s in SCREEN_CONTROL_PRESET if s.id in keep and s.id in next_rows],
                    })
                else:
                    self._save_preset_tx(previous)
                raise

            updates = [(slot, target) for slot, _, target in planned]
            status = self._build_preset_status(current_map, tx)
            return {**status, "applied": [slot.id for slot, _, _ in planned], "skipped": skipped}, updates

        with self._lock:
            self._backup_first()
            result, updates = self._with(apply)
            self._sync_cached_preset(updates)
            notify = self._via_cache is not None and bool(updates)
        if notify:
            self._emit_summary()
        if updates:
            self._log(f"keyboard: applied Fn screen control preset ({len(updates)} slots)")
        return result

    def restore_screen_preset(self, *, force: bool = False) -> dict:
        if type(force) is not bool:
            raise ValueError("force 应为布尔值")

        def restore_slots(kb: via.Keyboard, tx: dict) -> tuple[dict, list[tuple[ScreenPresetSlot, int]]]:
            if kb.layer_count() < 2:
                raise ValueError("键盘不支持 Fn 层")
            tx["status"] = "pending"
            self._save_preset_tx(tx)
            remaining, conflicts, errors = [], [], []
            restored: list[str] = []
            updates: list[tuple[ScreenPresetSlot, int]] = []
            for row in tx.get("slots", []):
                slot = _SCREEN_PRESET_BY_ID.get(row.get("id", ""))
                if slot is None or not isinstance(row.get("original"), int):
                    continue
                original = row["original"]
                written = row.get("keycode", slot.keycode)
                try:
                    cur = self._preset_read(kb, slot)
                    if cur == original:
                        restored.append(slot.id)
                        continue
                    if cur != written and not force:
                        conflicts.append(slot.id)
                        remaining.append(row)
                        continue
                    self._preset_write(kb, slot, original)
                    restored.append(slot.id)
                    updates.append((slot, original))
                except Exception as exc:
                    errors.append(f"{slot.combo}: {exc}")
                    remaining.append(row)
            if remaining:
                self._save_preset_tx({
                    "created_at": tx.get("created_at"),
                    "status": "pending" if errors else "conflict",
                    "slots": remaining,
                })
            else:
                self._save_preset_tx(None)
            if errors:
                raise via.ViaError("还原未完成：" + "，".join(errors))
            current_map = {slot.id: self._preset_read(kb, slot) for slot in SCREEN_CONTROL_PRESET}
            status = self._build_preset_status(current_map, self._preset_tx())
            return {**status, "restored": restored, "conflicts": conflicts}, updates

        with self._lock:
            tx = self._preset_tx()
            if not tx or not tx.get("slots"):
                status = self.screen_preset_status(live=True)
                return {**status, "restored": [], "conflicts": []}
            result, updates = self._with(lambda kb: restore_slots(kb, tx))
            self._sync_cached_preset(updates)
            notify = self._via_cache is not None and bool(updates)
        if notify:
            self._emit_summary()
        if updates:
            self._log(f"keyboard: restored Fn screen control preset ({len(updates)} slots)")
        return result

    def set_lighting(self, changes: dict, *, sleep_record: dict | None = None) -> dict:
        allowed = {k: changes[k] for k in ("brightness", "effect", "speed", "hue", "saturation") if k in changes}
        self._backup_first()

        def write(kb: via.Keyboard) -> dict:
            if sleep_record:
                self._check_sleep_device(kb, sleep_record)
                # VIA saves the entire lighting channel, even for an effect-only edit.
                if allowed.get("brightness") is None and kb.lighting()["brightness"] == 0:
                    allowed["brightness"] = sleep_record["lighting"]["brightness"]
            return kb.set_lighting(**allowed)
        return self._with(write)

    def set_system(self, item: int, value: int) -> int:
        self._backup_first()
        return self._with(lambda kb: kb.set_system(item, value))

    # --- wired sleep (desktop-side execution of the vendor timer; see wired_sleep.py) ---
    @staticmethod
    def _sleep_device(kb: via.Keyboard) -> str:
        # A receiver can enumerate even after the wired keyboard was unplugged. Never
        # assume a matching RGB configuration identifies a device. For firmware with
        # no serial, use a keymap fingerprint as for knob enhancement.
        if kb.serial:
            return "serial:" + hashlib.sha256(str(kb.serial).encode()).hexdigest()
        return "map:" + hashlib.sha256(json.dumps(kb.keymap(1)).encode()).hexdigest()

    @classmethod
    def _check_sleep_device(cls, kb: via.Keyboard, record: dict) -> None:
        if cls._sleep_device(kb) != record.get("device"):
            raise via.ViaError("请连接原键盘以恢复休眠前的灯光")

    @classmethod
    def _sleep_state(cls, kb: via.Keyboard) -> dict:
        return {"connection": kb.connection, "minutes": kb.system_item(7),
                "device": cls._sleep_device(kb), "lighting": kb.lighting()}

    def wired_sleep_read(self) -> dict:
        """Only the timer and connection are needed during background polling."""
        return self._with(lambda kb: {"connection": kb.connection, "minutes": kb.system_item(7)})

    def wired_sleep_inspect(self, record: dict) -> dict:
        def read(kb: via.Keyboard) -> dict:
            self._check_sleep_device(kb, record)
            return {"connection": kb.connection, "minutes": kb.system_item(7), "lighting": kb.lighting()}
        return self._with(read)

    def wired_sleep_enter(self, before_dark: Callable[[dict], None]) -> dict:
        """Snapshot the lighting, let the caller persist it, then dim brightness to 0 temporarily.

        One VIA session, so the snapshot cannot go stale between read and write. `before_dark`
        receives {connection, minutes, device, lighting} and may raise to abort before any
        write. Returns the same dict plus the verified dark lighting."""
        # The first backup must never see the temporary zero (e.g. enabled via CLI).
        self._backup_first()

        def enter(kb: via.Keyboard) -> dict:
            state = self._sleep_state(kb)
            before_dark(state)
            dark = kb.set_lighting(brightness=0, save=False)
            if dark["brightness"] != 0:
                raise via.ViaError("键盘灯亮度未能临时设为 0")
            return {**state, "dark": dark}
        return self._with(enter)

    def wired_sleep_wake(self, record: dict) -> dict:
        """Restore the snapshotted brightness unless the lighting was changed by hand meanwhile.

        Manual change = current brightness is not the 0 we wrote, or effect/speed/color differ
        from the snapshot; then nothing is overwritten. Returns {restored, manual, lighting}."""
        def wake(kb: via.Keyboard) -> dict:
            self._check_sleep_device(kb, record)
            snapshot = record["lighting"]
            now = kb.lighting()
            manual = now["brightness"] != 0 or any(
                now[k] != snapshot.get(k) for k in ("effect", "speed", "hue", "saturation"))
            if manual:
                return {"restored": False, "manual": True, "lighting": now, "connection": kb.connection}
            target = int(snapshot.get("brightness") or 0)
            if target:
                now = kb.set_lighting(brightness=target, save=False)
                if now["brightness"] != target:
                    raise via.ViaError("键盘灯亮度未能恢复")
            return {"restored": True, "manual": False, "lighting": now, "connection": kb.connection}
        return self._with(wake)

    def set_macros(self, macros: list) -> dict:
        if not isinstance(macros, list) or not all(isinstance(m, list) for m in macros):
            raise ValueError("macros is a list of action lists")
        self._backup_first()

        def write(kb: via.Keyboard) -> dict:
            result = kb.set_macros(macros)
            count, size = kb.macro_info()
            return {"macros": result, "macro_space": {"count": count, "size": size,
                                                       "used": len(via.encode_macros(result))}}
        out = self._with(write)
        self._mutate_via_cache(lambda c: c.__setitem__("macro_counts", [len(m) for m in out["macros"]]))
        self._log(f"keyboard: macros written ({out['macro_space']['used']} of {out['macro_space']['size']} bytes)")
        return out

    def set_tap_dance(self, index: int, entry: dict) -> dict:
        self._backup_first()
        args = {f: int(entry.get(f) or 0) for f in via.TD_FIELDS}
        args["term"] = int(entry.get("term", 200))
        td = self._with(lambda kb: kb.set_tap_dance(index, **args))

        def _update_td(cache: dict) -> None:
            tds = [item for item in cache["tap_dances"] if item.get("index") != td["index"]]
            tds.append(copy.deepcopy(td))
            tds.sort(key=lambda item: item.get("index", 0))
            cache["tap_dances"] = tds

        self._mutate_via_cache(_update_td)
        self._log(f"keyboard: advanced key {index + 1} written")
        names = {str(td[f]): keycodes.describe(td[f]) for f in via.TD_FIELDS}
        return {**td, "names": names}

    def restore(self, *, sleep_record: dict | None = None) -> dict:
        """Write the backup back: keymap, knobs, lighting and system settings."""
        backup = json.loads(self.backup_path.read_text(encoding="utf-8"))

        def write(kb: via.Keyboard) -> int:
            if sleep_record:
                self._check_sleep_device(kb, sleep_record)
            changed = 0
            now = kb.keymap(len(backup["keymap"]))
            for l, layer in enumerate(backup["keymap"]):
                for r, row in enumerate(layer):
                    for c, code in enumerate(row):
                        if now[l][r][c] != code:
                            allow = {code} if keycodes.forbidden(code) else set()
                            kb.set_keycode(l, r, c, code, allow=allow)
                            changed += 1
            for l, layer in enumerate(backup["encoders"]):
                for e, knob in enumerate(layer):
                    for gesture in ("cw", "ccw"):
                        if kb.encoder(l, e, gesture == "cw") != knob[gesture]:
                            kb.set_encoder(l, e, gesture == "cw", knob[gesture])
                            changed += 1
            light = backup["lighting"]
            kb.set_lighting(**light)
            for item, value in backup["system"].items():
                if int(item) in via.SYSTEM_ITEMS:
                    kb.set_system(int(item), value)
            if backup.get("macro_bytes") is not None and kb.macro_bytes().hex() != backup["macro_bytes"]:
                kb.set_macro_bytes(bytes.fromhex(backup["macro_bytes"]).rstrip(b"\x00"))
                changed += 1
            for td in backup.get("tap_dances") or []:
                if kb.tap_dance(td["index"]) != td:
                    kb.set_tap_dance(td["index"], **{k: td[k] for k in (*via.TD_FIELDS, "term")})
                    changed += 1
            return changed
        changed = self._with(write)
        self._save_preset_tx(None)
        parsed_macros: list = []
        if backup.get("macro_bytes") is not None:
            try:
                parsed_macros = via.parse_macros(bytes.fromhex(backup["macro_bytes"]), 16)
            except ValueError:
                parsed_macros = []
        self._cache_from_state({**backup, "macros": parsed_macros})
        self._emit_summary()
        self._log(f"keyboard: restored the backup ({changed} keys/knob slots changed)")
        return {"changed": changed}

    # --- backup ---

    def _ensure_backup(self, data: dict) -> tuple[bool, str | None]:
        if self.backup_path.exists():
            # backups from before macros and advanced keys: add them the first time they can be read
            try:
                backup = json.loads(self.backup_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return True, None
            missing = {k: data[k] for k in ("macro_bytes", "tap_dances") if k not in backup and data.get(k) is not None}
            if missing:
                backup.update(missing)
                self._write_backup(backup)
            return True, backup.get("time")
        backup = {k: data[k] for k in ("keymap", "encoders", "lighting", "system")}
        backup.update({k: data[k] for k in ("macro_bytes", "tap_dances") if data.get(k) is not None})
        backup["time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        self._write_backup(backup)
        self._log(f"keyboard: backup saved to {self.backup_path}")
        return True, backup["time"]

    def _write_backup(self, backup: dict) -> None:
        self.backup_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.backup_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(backup, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.backup_path)

    def _backup_first(self) -> None:
        if not self.backup_path.exists():
            self.state()


def kle_keys(rows: list) -> list[dict]:
    """Key rectangles with their matrix position from the KLE rows of a VIA definition, parsed with pykle_serial
    (MIT, a port of keyboard-layout-editor's kle-serial, which the VIA app uses too). As in VIA, the top-left
    label is "row,col" and label 4 is "e<n>" for an encoder."""
    import pykle_serial
    keys = []
    for key in pykle_serial.deserialize(rows).keys:
        labels = key.labels
        pos = (labels[0] or "").strip()
        if "," not in pos:
            continue
        r, c = (int(v) for v in pos.split(",")[:2])
        item = {"row": r, "col": c, "x": key.x, "y": key.y, "w": key.width, "h": key.height}
        encoder = labels[4] if len(labels) > 4 else None
        if encoder and encoder.startswith("e"):
            item["encoder"] = int(encoder[1:] or 0)
        keys.append(item)
    return keys
