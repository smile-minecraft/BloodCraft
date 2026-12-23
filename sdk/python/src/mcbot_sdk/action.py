"""The McActionFrame SDK object.

Action is the policy's answer to one observation: 16 fixed-width words, no
packing, the layout of ffi-thin/include/mcbot_shm.h. to_words() produces the
uint64 words the env writes straight into a reserved act slot through a
zero-copy view; from_words() decodes the words back.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from . import abi

#: Normalized look input [-1, 1] maps to milli-degrees with this scale:
#: [-1, 1] <-> [-180000, 180000] milli-degrees, i.e. +/- 180 degrees.
LOOK_LIMIT_MILLI = 180 * abi.UNITS_PER_DEGREE
#: Hard bound accepted by validation for a relative look delta.
MAX_LOOK_MILLI = 360 * abi.UNITS_PER_DEGREE


def _to_signed(word: int) -> int:
    word &= abi.UINT64_MASK
    if word >= (1 << 63):
        return word - (1 << 64)
    return word


def _signed_to_word(value: int) -> int:
    return int(value) & abi.UINT64_MASK


def _clamp_unit(value: float) -> float:
    if value < -1.0:
        return -1.0
    if value > 1.0:
        return 1.0
    return value


@dataclass
class Action:
    """One McActionFrame: movement, view, keys and intent."""

    seq: int = 0
    tick_ms: int = 0
    move_forward_milli: int = 0
    move_strafe_milli: int = 0
    look_yaw_milli: int = 0
    look_pitch_milli: int = 0
    buttons: int = 0
    action_code: int = abi.ACTION_NONE
    flags: int = abi.ACTION_FLAG_NONE
    hotbar_slot: int = 0
    target_entity: int = 0
    target_x: int = 0
    target_y: int = 0
    target_z: int = 0

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not -1000 <= self.move_forward_milli <= 1000:
            raise ValueError(f"move_forward_milli {self.move_forward_milli} outside [-1000, 1000]")
        if not -1000 <= self.move_strafe_milli <= 1000:
            raise ValueError(f"move_strafe_milli {self.move_strafe_milli} outside [-1000, 1000]")
        if not -MAX_LOOK_MILLI <= self.look_yaw_milli <= MAX_LOOK_MILLI:
            raise ValueError(f"look_yaw_milli {self.look_yaw_milli} outside +/-{MAX_LOOK_MILLI}")
        if not -MAX_LOOK_MILLI <= self.look_pitch_milli <= MAX_LOOK_MILLI:
            raise ValueError(f"look_pitch_milli {self.look_pitch_milli} outside +/-{MAX_LOOK_MILLI}")
        if not 0 <= self.buttons <= 0xFF:
            raise ValueError(f"buttons {self.buttons} outside 0..0xFF")
        if not 0 <= self.action_code < abi.NUM_ACTIONS:
            raise ValueError(f"action_code {self.action_code} outside 0..{abi.NUM_ACTIONS - 1}")
        if self.flags not in (abi.ACTION_FLAG_NONE, abi.ACTION_FLAG_SAFE_DEFAULT):
            raise ValueError(f"flags {self.flags} is not an MCBOT_SHM_ACTION_FLAG_* value")
        if not 0 <= self.hotbar_slot < abi.NUM_HOTBAR_SLOTS:
            raise ValueError(f"hotbar_slot {self.hotbar_slot} outside 0..{abi.NUM_HOTBAR_SLOTS - 1}")
        if not 0 <= self.seq <= abi.UINT64_MASK:
            raise ValueError("seq outside u64")
        if not 0 <= self.tick_ms <= abi.UINT64_MASK:
            raise ValueError("tick_ms outside u64")
        if not 0 <= self.target_entity <= abi.UINT64_MASK:
            raise ValueError("target_entity outside u64")
        for name in ("target_x", "target_y", "target_z"):
            value = getattr(self, name)
            if not abi.INT64_MIN <= value <= abi.INT64_MAX:
                raise ValueError(f"{name} {value} outside i64")

    @classmethod
    def safe_default(cls, *, seq: int = 0, tick_ms: int = 0) -> "Action":
        """The action the core applies itself when the policy misses a deadline."""
        return cls(seq=seq, tick_ms=tick_ms, flags=abi.ACTION_FLAG_SAFE_DEFAULT)

    @classmethod
    def from_space_action(
        cls,
        action: Mapping[str, object],
        *,
        seq: int = 0,
        tick_ms: int = 0,
    ) -> "Action":
        """Build an Action from one sample of the gymnasium action space."""
        missing = {"move", "look", "buttons", "action_code", "hotbar_slot"} - set(action)
        if missing:
            raise KeyError(f"action is missing keys: {sorted(missing)}")
        move = action["move"]
        look = action["look"]
        if len(move) != 2 or len(look) != 2:
            raise ValueError("move and look must each have two components")
        buttons_values = list(action["buttons"])
        if len(buttons_values) != abi.NUM_BUTTONS:
            raise ValueError(f"buttons must have {abi.NUM_BUTTONS} bits")
        buttons = 0
        for index, bit in enumerate(buttons_values):
            if int(bit) not in (0, 1):
                raise ValueError(f"button bit {index} is {bit!r}, expected 0 or 1")
            if int(bit) == 1:
                buttons |= abi.BUTTON_BITS[index]
        forward = int(round(_clamp_unit(float(move[0])) * abi.UNITS_PER_UNIT))
        strafe = int(round(_clamp_unit(float(move[1])) * abi.UNITS_PER_UNIT))
        yaw = int(round(_clamp_unit(float(look[0])) * LOOK_LIMIT_MILLI))
        pitch = int(round(_clamp_unit(float(look[1])) * LOOK_LIMIT_MILLI))
        return cls(
            seq=seq,
            tick_ms=tick_ms,
            move_forward_milli=forward,
            move_strafe_milli=strafe,
            look_yaw_milli=yaw,
            look_pitch_milli=pitch,
            buttons=buttons,
            action_code=int(action["action_code"]),
            flags=abi.ACTION_FLAG_NONE,
            hotbar_slot=int(action["hotbar_slot"]),
        )

    def to_words(self):
        """The 16 uint64 words of this action frame as a numpy array."""
        import numpy as np

        words = np.zeros(abi.ACT_WORDS, dtype=np.uint64)
        words[abi.ACT_WORD_SEQ] = np.uint64(self.seq & abi.UINT64_MASK)
        words[abi.ACT_WORD_TICK_MS] = np.uint64(self.tick_ms & abi.UINT64_MASK)
        words[abi.ACT_WORD_MOVE_FORWARD_MILLI] = np.uint64(_signed_to_word(self.move_forward_milli))
        words[abi.ACT_WORD_MOVE_STRAFE_MILLI] = np.uint64(_signed_to_word(self.move_strafe_milli))
        words[abi.ACT_WORD_LOOK_YAW_MILLI] = np.uint64(_signed_to_word(self.look_yaw_milli))
        words[abi.ACT_WORD_LOOK_PITCH_MILLI] = np.uint64(_signed_to_word(self.look_pitch_milli))
        words[abi.ACT_WORD_BUTTONS] = np.uint64(self.buttons & abi.UINT64_MASK)
        words[abi.ACT_WORD_ACTION_CODE] = np.uint64(self.action_code & abi.UINT64_MASK)
        words[abi.ACT_WORD_FLAGS] = np.uint64(self.flags & abi.UINT64_MASK)
        words[abi.ACT_WORD_HOTBAR_SLOT] = np.uint64(self.hotbar_slot & abi.UINT64_MASK)
        words[abi.ACT_WORD_TARGET_ENTITY] = np.uint64(self.target_entity & abi.UINT64_MASK)
        words[abi.ACT_WORD_TARGET_X] = np.uint64(_signed_to_word(self.target_x))
        words[abi.ACT_WORD_TARGET_Y] = np.uint64(_signed_to_word(self.target_y))
        words[abi.ACT_WORD_TARGET_Z] = np.uint64(_signed_to_word(self.target_z))
        # words 14 and 15 stay the reserved zeros.
        return words

    @classmethod
    def from_words(cls, words) -> "Action":
        """Decode 16 raw words (u64 or i64) back into an Action."""
        if len(words) != abi.ACT_WORDS:
            raise ValueError(f"an action frame is {abi.ACT_WORDS} words, got {len(words)}")
        raw = [int(word) & abi.UINT64_MASK for word in words]
        return cls(
            seq=raw[abi.ACT_WORD_SEQ],
            tick_ms=raw[abi.ACT_WORD_TICK_MS],
            move_forward_milli=_to_signed(raw[abi.ACT_WORD_MOVE_FORWARD_MILLI]),
            move_strafe_milli=_to_signed(raw[abi.ACT_WORD_MOVE_STRAFE_MILLI]),
            look_yaw_milli=_to_signed(raw[abi.ACT_WORD_LOOK_YAW_MILLI]),
            look_pitch_milli=_to_signed(raw[abi.ACT_WORD_LOOK_PITCH_MILLI]),
            buttons=raw[abi.ACT_WORD_BUTTONS],
            action_code=raw[abi.ACT_WORD_ACTION_CODE],
            flags=raw[abi.ACT_WORD_FLAGS],
            hotbar_slot=raw[abi.ACT_WORD_HOTBAR_SLOT],
            target_entity=raw[abi.ACT_WORD_TARGET_ENTITY],
            target_x=_to_signed(raw[abi.ACT_WORD_TARGET_X]),
            target_y=_to_signed(raw[abi.ACT_WORD_TARGET_Y]),
            target_z=_to_signed(raw[abi.ACT_WORD_TARGET_Z]),
        )
