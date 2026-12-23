# Protocol codec primitives (`packages/mc_proto/src/codec`)

Pure Blood (no C glue, no crypto) wire primitives for the Minecraft Java 26.1
(protocol 775) framing and data types. Everything here decodes untrusted bytes
from `[u8]` slices with an explicit offset and returns `(value, next)` or a
typed `mc_proto.Error`; nothing traps on malformed input, and every length
prefix is checked against a caller limit before memory is reserved for it.

The package depends only on the Blood standard library (`std.text`,
`std.rand`, `std.Tape`, `std.compress.deflate`) and the codegen tables in
`packages/mc_proto/src/generated/protocol.blood` (used by the id tests only).

## Modules

| File | What it provides |
| --- | --- |
| `error.blood` | `Error`, the one fail-closed error enum every decoder uses |
| `varint.blood` | `put/get_var_u32`, `put/get_var_i32`, `put/get_var_u64`, `put/get_var_i64` |
| `primitive.blood` | Big-endian u8/i8, bool, u16/i16, u32/i32, u64/i64, f32, f64, `get_bytes` |
| `string.blood` | Protocol String (VarInt byte length + UTF-8), byte array, code point cap |
| `bitset.blood` | Length-prefixed BitSet (VarInt word count + big-endian 64-bit words) |
| `frame.blood` | Length-prefixed frames, compressed frames (zlib, RFC 1950), caps |
| `nbt.blood` | Network NBT: unnamed root, all 13 tags, modified UTF-8 strings, depth and size caps |
| `slot.blood` | Slot in the 26.1 data component format, supported component table |

## Slot wire format (types.Slot)

The layout is read straight off `types.Slot` in
`tools/codegen/spec/26.1/protocol.json`:

1. VarInt `itemCount`.
2. Zero ends the slot (air) — nothing follows.
3. Otherwise VarInt `itemId`.
4. VarInt `addedComponentCount`.
5. VarInt `removedComponentCount`.
6. `addedComponentCount` component patches, each a VarInt component id followed
   by that component's payload.
7. `removedComponentCount` VarInt component ids.

Both counts come **before** either array, so a reader knows the length of both
lists up front. `SLOT_MAX_ADDED` / `SLOT_MAX_REMOVED` (1024 each) and
`COMPONENT_LIST_MAX` (1024) cap all of them, and a signed count that is
negative is `NegativeLength` rather than a huge `u64`.

## Supported data components

Component ids are the `types.SlotComponentType` mappings of the pinned 26.1
protocol table, and each payload is the branch `types.SlotComponent` selects
for that component. `slot.blood` carries the same table as
`COMPONENT_*` id constants plus `supported_components()`; the
`supported component ids match the generated protocol table` test checks every
row against `TYPE_MAPPINGS` / `PROTOCOL_STRINGS` in the generated
`protocol.blood`, so a renumbered or renamed component fails the build.

| Id | Component | Payload |
| --- | --- | --- |
| 0 | `custom_data` | network NBT |
| 1 | `max_stack_size` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 2 | `max_damage` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 3 | `damage` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 4 | `unbreakable` | none |
| 5 | `use_effects` | bool can_sprint, bool interact_vibrations, f32 speed_multiplier |
| 6 | `custom_name` | network NBT |
| 7 | `minimum_attack_charge` | f32 |
| 9 | `item_name` | network NBT |
| 10 | `item_model` | String |
| 11 | `lore` | VarInt count, then that many network NBT values |
| 12 | `rarity` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 19 | `repair_cost` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 20 | `creative_slot_lock` | none |
| 21 | `enchantment_glint_override` | bool |
| 22 | `intangible_projectile` | network NBT |
| 27 | `damage_resistant` | String |
| 31 | `enchantable` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 34 | `glider` | none |
| 35 | `tooltip_style` | String |
| 40 | `swing_animation` | VarInt animation, VarInt duration |
| 41 | `additional_trade_cost` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 43 | `dye` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 44 | `dyed_color` | i32 |
| 45 | `map_color` | i32 |
| 46 | `map_id` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 47 | `map_decorations` | network NBT |
| 48 | `map_post_processing` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 52 | `potion_duration_scale` | f32 |
| 57 | `debug_stick_state` | network NBT |
| 59 | `bucket_entity_data` | network NBT |
| 63 | `ominous_bottle_amplifier` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 65 | `provides_banner_patterns` | String |
| 66 | `recipes` | network NBT |
| 71 | `note_block_sound` | String |
| 73 | `base_color` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 74 | `pot_decorations` | VarInt count, then that many VarInts |
| 76 | `block_state` | VarInt count, then that many name/value Strings |
| 78 | `lock` | network NBT |
| 79 | `container_loot` | network NBT |
| 81 | `villager/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 82 | `wolf/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 83 | `wolf/sound_variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 84 | `wolf/collar` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 85 | `fox/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 86 | `salmon/size` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 87 | `parrot/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 88 | `tropical_fish/pattern` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 89 | `tropical_fish/base_color` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 90 | `tropical_fish/pattern_color` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 91 | `mooshroom/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 92 | `rabbit/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 93 | `pig/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 94 | `pig/sound_variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 95 | `cow/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 96 | `cow/sound_variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 100 | `frog/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 101 | `horse/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 103 | `llama/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 104 | `axolotl/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 105 | `cat/variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 106 | `cat/sound_variant` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 107 | `cat/collar` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 108 | `sheep/color` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |
| 109 | `shulker/color` | VarInt (also covers the DyeColor, rarity and mob variant mappers) |

Unsupported ids (45 of 110) return `Error.ComponentUnsupported`: `damage_type` (8), `enchantments` (13), `can_place_on` (14), `can_break` (15), `attribute_modifiers` (16), `custom_model_data` (17), `tooltip_display` (18), `food` (23), `consumable` (24), `use_remainder` (25), `use_cooldown` (26), `tool` (28), `weapon` (29), `attack_range` (30), `equippable` (32), `repairable` (33), `death_protection` (36), `blocks_attacks` (37), `piercing_weapon` (38), `kinetic_weapon` (39), `stored_enchantments` (42), `charged_projectiles` (49), `bundle_contents` (50), `potion_contents` (51), `suspicious_stew_effects` (53), `writable_book_content` (54), `written_book_content` (55), `trim` (56), `entity_data` (58), `block_entity_data` (60), `instrument` (61), `provides_trim_material` (62), `jukebox_playable` (64), `lodestone_tracker` (67), `firework_explosion` (68), `fireworks` (69), `profile` (70), `banner_patterns` (72), `container` (75), `bees` (77), `break_sound` (80), `chicken/variant` (97), `chicken/sound_variant` (98), `zombie_nautilus/variant` (99), `painting/variant` (102).

`SUPPORTED_COMPONENT_COUNT = 65`. A component id with no layout — including
every id in the unsupported list above — fails at the component boundary (right
after its id byte) with `Error.ComponentUnsupported { at, id }` instead of
guessing a payload length. The removed-component list needs no per-component
layout, so it accepts any VarInt id.

Adding a component means adding its id constant and layout to
`component_layout`, a row to `supported_components()`, the encoder and decoder
arms in `put_component`/`get_component`, and a hand-computed byte vector in
`slot_tests.blood`.

## Limits and boundaries

* VarInt: at most 5 bytes, last byte only 4 value bits; VarLong: at most 10
  bytes, last byte only 1 value bit. A set continuation bit on the last byte or
  value bits past the width is `VarTooLong`.
* Signed length prefixes are read as two's complement i32; a negative value is
  `NegativeLength`, never a huge `u64`.
* Protocol String: the byte length may not exceed `max_chars * 4` (four UTF-8
  bytes per code point), the UTF-8 is validated, and the decoded text may not
  hold more than `max_chars` code points (`LengthLimit`, `BadUtf8`,
  `StringTooLong`).
* BitSet, byte arrays, NBT arrays/lists, slot component lists and slice reads
  all refuse a declared length past their cap (`LengthLimit`) or past the
  buffer (`Truncated`) before allocating.
* Frames: `PACKET_MAX_BYTES = 2097151` (2^21 - 1, the vanilla packet cap).
  Compressed frames additionally check the declared uncompressed length against
  `max_bytes` and inflate with `max_out = max_bytes`, so a stream that lies
  about its size stops at the cap (`DecompressedTooLarge`) instead of
  inflating. A short or over-long inflate is `DecompressedLength`; a stream
  the inflater rejects is `DecompressFailed`.
* NBT: depth is capped at `NBT_MAX_DEPTH = 512`, compounds at 65536 entries,
  lists and arrays at 1048576 elements. Unknown tag ids are `BadNbtTag`;
  `End` is refused both as a root and as a list element type with a non-zero
  count (`NbtElement`).

## Wire formats: source of each claim

Where the pinned 26.1 snapshot defines the layout, the layout follows it and the
tests check it against the generated tables. Where the snapshot only names a
primitive, the layout is protocol knowledge that the snapshot cannot confirm;
those rows say so.

| Format | Source | Status |
| --- | --- | --- |
| Slot field order | `types.Slot` in `protocol.json` | checked against the snapshot |
| Component ids and payload layout | `types.SlotComponentType`, `types.SlotComponent` | checked by the id test against `TYPE_MAPPINGS` |
| VarInt / VarLong | `protocol.json` declares `varint`/`varlong` as `native` primitives; only 5/10 byte caps and the 4/1 last-byte bits come from the published protocol notes | not confirmable from the snapshot |
| Protocol String, protocol booleans, big-endian fixed widths | `string`, `bool`, `u8`..`f64` are `native` in `protocol.json`; the 32767 code point cap is the vanilla default | not confirmable from the snapshot |
| Network NBT | `anonymousNbt` is `native` in `protocol.json`; unnamed root, 13 tags, modified UTF-8 strings are the published 1.21.5+/26.1 note | not confirmable from the snapshot |
| Modified UTF-8 | Java `DataOutput.writeUTF`: U+0000 is `C0 80`, supplementary characters are a surrogate pair of two 3-byte units | fixed byte vectors in `nbt_tests.blood` (`"😀"` = `ED A0 BD ED B8 80`) |
| Framing and compression | not described by `protocol.json` at all; the VarInt length prefix + zlib stream is the published framing note | not confirmable from the snapshot |
| zlib stream shape | `std.compress.deflate.deflate_zlib`/`inflate_zlib` (RFC 1950) | cross-checked against `zlib.compress` output from Python's standard library in `frame_tests.blood` |
| BitSet | `protocol.json` 26.1 has no length-prefixed BitSet type at all (`IDSet` is a registry holder set, `topBitSetTerminatedArray` is a different primitive) | unverified; provided for the codec surface the task asked for and used by no packet of this snapshot |

## Tests

Every primitive has a `std.Tape` round-trip sweep (seeded `std.rand` draws,
replayed through `std.Tape.replaying`, with the decoded value re-encoded and
compared byte for byte), hand-computed byte vectors, and one test per typed
error boundary: truncation, over-long VarInt/VarLong, negative and over-cap
lengths, invalid UTF-8, non-boolean bytes, NBT depth, unknown NBT tags,
unsupported components, decompression bombs and trailing bytes.

`slot_tests.blood` adds the two checks that keep the hardcoded table honest:
fixed byte vectors worked out by hand from `types.Slot` and
`types.SlotComponent` (so the suite is not only "encode then decode the same
bytes"), and a cross-check of every supported id against the generated
`TYPE_MAPPINGS` table. A tape draw outside the range it was recorded with is
clamped to zero, so every tape-driven helper masks its draws into a legal range
before using them.
