"""Minimal 26.x protocol client used by the live probes.

The shared Folia test server runs ``network-compression-threshold=-1``, so the
framing here is the uncompressed one; the compression branch stays because the
server is allowed to switch it on and a probe must not silently misparse then.

Only the packets the probes actually send or inspect are modelled. Every packet
id comes from ``packages/mc_proto/src/generated/protocol.blood`` (the same
generated table bloodcraft uses), never from a hand-typed number.
"""
import hashlib
import socket
import struct
import zlib

PROTOCOL_VERSION = 775
PROTOCOL_MC_VERSION = "26.1"

STATE_LOGIN = 2

HANDSHAKE_SET_PROTOCOL = 0x00

LOGIN_DISCONNECT = 0x00
LOGIN_SUCCESS = 0x02
LOGIN_COMPRESS = 0x03
LOGIN_PLUGIN_REQUEST = 0x04
LOGIN_ACKNOWLEDGED = 0x03

CFG_COOKIE_REQUEST = 0x00
CFG_DISCONNECT = 0x02
CFG_FINISH = 0x03
CFG_KEEP_ALIVE = 0x04
CFG_PING = 0x05
CFG_COD_OF_CONDUCT = 0x13
CFG_SELECT_KNOWN_PACKS = 0x0E

CFG_S_FINISH = 0x03
CFG_S_KEEP_ALIVE = 0x04
CFG_S_PONG = 0x05
CFG_S_SELECT_KNOWN_PACKS = 0x07

# serverbound (play)
S_TELEPORT_CONFIRM = 0x00
S_ATTACK = 0x01
S_CHUNK_BATCH_RECEIVED = 0x0B
S_CLIENT_COMMAND = 0x0C
S_SETTINGS = 0x0E
S_USE_ENTITY = 0x1A
S_KEEP_ALIVE = 0x1C
S_POSITION = 0x1E
S_POSITION_LOOK = 0x1F
S_LOOK = 0x20
S_FLYING = 0x21
S_BLOCK_DIG = 0x29
S_PLAYER_LOADED = 0x2C
S_ARM_ANIMATION = 0x3F
S_BLOCK_PLACE = 0x42
S_USE_ITEM = 0x43

# clientbound (play)
C_SPAWN_ENTITY = 0x01
C_ANIMATION = 0x02
C_ACK_PLAYER_DIGGING = 0x04
C_BLOCK_BREAK_ANIMATION = 0x05
C_BLOCK_CHANGE = 0x08
C_CHUNK_BATCH_FINISHED = 0x0B
C_CHUNK_BATCH_START = 0x0C
C_CLOSE_WINDOW = 0x11
C_SET_SLOT = 0x14
C_DAMAGE_EVENT = 0x19
C_ENTITY_STATUS = 0x22
C_GAME_STATE_CHANGE = 0x26
C_HURT_ANIMATION = 0x2A
C_KEEP_ALIVE = 0x2C
C_MAP_CHUNK = 0x2D
C_WORLD_EVENT = 0x2E
C_WORLD_PARTICLES = 0x2F
C_LOGIN = 0x31
C_POSITION = 0x48
C_ENTITY_VELOCITY = 0x65
C_SYSTEM_CHAT = 0x79
C_UPDATE_HEALTH = 0x68
C_ENTITY_ATTRIBUTES = 0x83

# clientbound dig ack codes (vanilla ServerboundPlayerActionPacket.Action)
DIG_STATUS_START = 0
DIG_STATUS_ABORT = 1
DIG_STATUS_STOP = 2

# world_event effect ids this project models
WORLD_EVENT_BLOCK_BREAK = 2001
WORLD_EVENT_PARTICLES_SPLASH = 2002
WORLD_EVENT_POTION_SPLASH = 2007


def varint(n):
    """Unsigned LEB128; negative inputs are encoded as two's-complement u32."""
    if n < 0:
        n += 1 << 32
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def varint_read(buf, i=0):
    n = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return (n - (1 << 32) if n >= (1 << 31) else n), i
        shift += 7
        if shift > 35:
            raise ValueError('varint too long')


def string(s):
    b = s.encode()
    return varint(len(b)) + b


def string_read(buf, i):
    n, i = varint_read(buf, i)
    return buf[i:i + n].decode('utf-8', 'replace'), i + n


def position(x, y, z):
    """Vanilla packed position: x 26 bits, z 26 bits, y 12 bits, low to high
    y then z then x. Values are masked into their fields and the 64-bit word is
    packed unsigned so a negative x or z cannot overflow the signed range."""
    v = ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF)
    return struct.pack('>Q', v & 0xFFFFFFFFFFFFFFFF)


def _sign26(v):
    return v - (1 << 26) if v & (1 << 25) else v


def position_read(buf, i):
    (v,) = struct.unpack('>Q', buf[i:i + 8])
    x = _sign26((v >> 38) & 0x3FFFFFF)
    y = v & 0xFFF
    z = _sign26((v >> 12) & 0x3FFFFFF)
    return (x, y, z), i + 8


def offline_uuid(name):
    h = bytearray(hashlib.md5(('OfflinePlayer:' + name).encode()).digest())
    h[6] = (h[6] & 0x0F) | 0x30
    h[8] = (h[8] & 0x3F) | 0x80
    return bytes(h)


class Conn:
    """One offline-mode play session with the packets the probes need."""

    def __init__(self, host='127.0.0.1', port=25565, user='piProbe', timeout=30.0):
        self.host = host
        self.port = port
        self.user = user
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        self.buf = b''
        self.comp_threshold = None
        self.entity_id = None
        self.x = self.y = self.z = 0.0
        self.on_ground = True
        self.particles = []
        self.world_events = []
        self.entity_status = []
        self.animations = []
        self.damage_events = []
        self.velocity = []
        self.hurt = []
        self.dig_acks = []
        self.block_changes = []
        self.health = 20.0
        self.keep_alives_answered = 0
        self.seq = 0
        self.attributes = {}
        self.last_spawn = None
        self.spawns = []
        self.unparsed = []
        self.game_mode = None
        self.raw_ids = {}

    # ---- framing -----------------------------------------------------------
    def _frame(self, payload):
        if self.comp_threshold is not None and len(payload) >= self.comp_threshold:
            payload = varint(len(payload)) + zlib.compress(payload)
        return varint(len(payload)) + payload

    def send(self, pid, body=b''):
        self.sock.sendall(self._frame(varint(pid) + body))

    def _fill(self):
        chunk = self.sock.recv(262144)
        if not chunk:
            raise EOFError('server closed the connection')
        self.buf += chunk

    def read(self):
        while True:
            try:
                blen, i = varint_read(self.buf, 0)
            except (IndexError, ValueError):
                self._fill()
                continue
            if len(self.buf) < i + blen:
                self._fill()
                continue
            body = self.buf[i:i + blen]
            self.buf = self.buf[i + blen:]
            if self.comp_threshold is not None:
                dlen, j = varint_read(body, 0)
                body = zlib.decompress(body[j:]) if dlen else body[j:]
            pid, k = varint_read(body, 0)
            return pid, body[k:]

    # ---- phases ------------------------------------------------------------
    def connect(self):
        self.send(HANDSHAKE_SET_PROTOCOL,
                  varint(PROTOCOL_VERSION) + string(self.host) +
                  struct.pack('>H', self.port) + varint(STATE_LOGIN))
        self.send(0x00, string(self.user) + offline_uuid(self.user))  # login_start
        while True:
            pid, body = self.read()
            if pid == LOGIN_COMPRESS:
                th, _ = varint_read(body, 0)
                self.comp_threshold = None if th < 0 else th
            elif pid == LOGIN_SUCCESS:
                self.send(LOGIN_ACKNOWLEDGED)
                break
            elif pid == LOGIN_PLUGIN_REQUEST:
                mid, _ = varint_read(body, 0)
                self.send(0x02, varint(mid) + b'\x00')
            elif pid == LOGIN_DISCONNECT:
                raise RuntimeError('login refused: ' + repr(body[:200]))
        while True:
            pid, body = self.read()
            if pid == CFG_FINISH:
                self.send(CFG_S_FINISH)
                break
            if pid == CFG_KEEP_ALIVE:
                self.send(CFG_S_KEEP_ALIVE, body[:8])
            elif pid == CFG_PING:
                self.send(CFG_S_PONG, body[:4])
            elif pid == CFG_SELECT_KNOWN_PACKS:
                self.send(CFG_S_SELECT_KNOWN_PACKS, varint(0))
            elif pid == CFG_COD_OF_CONDUCT:
                self.send(0x04)  # accept_code_of_conduct
            elif pid == CFG_DISCONNECT:
                raise RuntimeError('config refused: ' + repr(body[:200]))

    def login_play(self, expect_chunks=True, settle=1):
        """Reads until the play login packet, then announces player_loaded."""
        while True:
            pid, body = self.read()
            self.dispatch(pid, body)
            if pid == C_LOGIN:
                self.send(S_PLAYER_LOADED)
                break
        if expect_chunks and settle:
            self.pump(settle)

    # ---- per-packet handling ----------------------------------------------
    def dispatch(self, pid, body):
        """Parses one packet. A body this client cannot decode is recorded
        instead of raising: the probes must never mistake an unmodelled
        packet for a broken connection, and a packet id whose meaning drifted
        has to be visible in the output."""
        try:
            self._dispatch(pid, body)
        except (struct.error, IndexError, ValueError) as exc:
            self.unparsed.append((pid, len(body), body.hex()[:80], str(exc)))

    def _dispatch(self, pid, body):
        self.raw_ids[pid] = self.raw_ids.get(pid, 0) + 1
        if pid == C_LOGIN:
            self.entity_id, _ = struct.unpack('>i', body[:4])[0], 4
        elif pid == C_KEEP_ALIVE:
            (kid,) = struct.unpack('>q', body[:8])
            self.send(S_KEEP_ALIVE, struct.pack('>q', kid))
            self.keep_alives_answered += 1
        elif pid == C_POSITION:
            tid, i = varint_read(body, 0)
            x, y, z = struct.unpack('>ddd', body[i:i + 24])
            i += 24
            yaw, pitch = struct.unpack('>ff', body[i:i + 8])
            i += 8
            flags = body[i]
            self.send(S_TELEPORT_CONFIRM, varint(tid))
            self.x, self.y, self.z = x, y, z
            self._resync_position(flags)
        elif pid == C_CHUNK_BATCH_START:
            self.send(S_CHUNK_BATCH_RECEIVED, struct.pack('>f', 1.0))
        elif pid == C_WORLD_PARTICLES:
            self.particles.append(self._parse_particles(body))
        elif pid == C_WORLD_EVENT:
            self.world_events.append(self._parse_world_event(body))
        elif pid == C_SPAWN_ENTITY:
            # entityId, uuid(16), type, x, y, z, ...
            eid, i = varint_read(body, 0)
            i += 16
            etype, i = varint_read(body, i)
            x, y, z = struct.unpack('>ddd', body[i:i + 24])
            self.last_spawn = eid
            self.spawns.append({'entity': eid, 'type': etype,
                                'x': round(x, 2), 'y': round(y, 2), 'z': round(z, 2)})
        elif pid == C_ENTITY_STATUS:
            # entity_status is a fixed i32 entity id, not a varint.
            eid = struct.unpack('>i', body[:4])[0]
            self.entity_status.append((eid, struct.unpack('b', body[4:5])[0]))
        elif pid == C_ANIMATION:
            eid, i = varint_read(body, 0)
            self.animations.append((eid, body[i]))
        elif pid == C_DAMAGE_EVENT:
            self.damage_events.append(self._parse_damage(body))
        elif pid == C_ENTITY_VELOCITY:
            # entity_velocity carries velocity as lpVec3 (three i16 / 8000).
            eid, i = varint_read(body, 0)
            vx, vy, vz = struct.unpack('>hhh', body[i:i + 6])
            self.velocity.append((eid, vx / 8000.0, vy / 8000.0, vz / 8000.0))
        elif pid == C_HURT_ANIMATION:
            eid, _ = varint_read(body, 0)
            self.hurt.append(eid)
        elif pid == C_ACK_PLAYER_DIGGING:
            seq, _ = varint_read(body, 0)
            self.dig_acks.append(seq)
        elif pid == C_BLOCK_CHANGE:
            pos, i = position_read(body, 0)
            state, _ = varint_read(body, i)
            self.block_changes.append((pos, state))
        elif pid == C_UPDATE_HEALTH:
            (self.health,) = struct.unpack('>f', body[:4])
        elif pid == C_GAME_STATE_CHANGE:
            # reason 3 = change_game_mode; the value arrives as a f32.
            if body[0] == 3:
                self.game_mode = float(struct.unpack('>f', body[1:5])[0])
        elif pid == C_ENTITY_ATTRIBUTES:
            eid, attrs = self._parse_attributes(body)
            if eid == self.entity_id:
                self.attributes = attrs

    def _parse_particles(self, body):
        """world_particles: two bools, three f64, four f32, an **i32** amount and
        one Particle (a varint type plus variant-specific data). Reading the
        amount as a varint shifts every following field, which silently turns a
        20-particle burst into "amount 0" - the packet shape is fixed, so it is
        parsed as fixed."""
        long_distance = body[0]
        always_show = body[1]
        x, y, z = struct.unpack('>ddd', body[2:26])
        ox, oy, oz, vel = struct.unpack('>ffff', body[26:42])
        (amount,) = struct.unpack('>i', body[42:46])
        particle_id, i = varint_read(body, 46)
        # Particles that carry payload after the type id (block ids, dust RGB,
        # item stacks, ...) keep the raw tail so a probe can report it verbatim.
        return {
            'long_distance': bool(long_distance), 'always_show': bool(always_show),
            'x': x, 'y': y, 'z': z, 'offset': (ox, oy, oz), 'velocity': vel,
            'amount': amount, 'particle_id': particle_id, 'data': body[i:].hex(),
        }

    def _parse_world_event(self, body):
        effect, i = struct.unpack('>i', body[:4])[0], 4
        pos, i = position_read(body, i)
        data = struct.unpack('>i', body[i:i + 4])[0]
        return {'effect_id': effect, 'pos': pos, 'data': data,
                'global': bool(body[i + 4]) if len(body) > i + 4 else False}

    def _parse_damage(self, body):
        eid, i = varint_read(body, 0)
        src, i = varint_read(body, i)
        cause, i = varint_read(body, i)
        direct, i = varint_read(body, i)
        return {'entity': eid, 'source': src, 'cause': cause, 'direct': direct}

    def _parse_attributes(self, body):
        """entity_update_attributes: the attack speed the server says we have."""
        eid, i = varint_read(body, 0)
        count, i = varint_read(body, i)
        out = {}
        for _ in range(count):
            key, i = varint_read(body, i)
            (value,) = struct.unpack('>d', body[i:i + 8])
            i += 8
            nmod, i = varint_read(body, i)
            for _ in range(nmod):
                _uuid = body[i:i + 16]
                i += 16
                (amount,) = struct.unpack('>d', body[i:i + 8])
                i += 8
                op = body[i]
                i += 1
            out[key] = value
        return eid, out

    # ---- movement ----------------------------------------------------------
    def _resync_position(self, flags):
        self.send(S_POSITION, struct.pack('>dddB', self.x, self.y, self.z, flags & 1))

    def pump(self, seconds=1.0, move=True):
        """Reads and dispatches for a wall-clock window.

        ``move`` re-asserts the current position with the on-ground flag on
        every 50 ms tick. Without it the server's no-fly check counts the
        standing player as airborne and kicks the session.
        """
        import time
        end = time.time() + seconds
        next_move = time.time()
        self.sock.settimeout(0.05)
        try:
            while time.time() < end:
                if move and time.time() >= next_move:
                    self.send(S_POSITION,
                              struct.pack('>dddB', self.x, self.y, self.z, 1))
                    next_move = time.time() + 0.05
                try:
                    pid, body = self.read()
                except socket.timeout:
                    continue
                self.dispatch(pid, body)
        finally:
            self.sock.settimeout(30.0)

    def pump_until(self, predicate, timeout=10.0):
        import time
        end = time.time() + timeout
        self.sock.settimeout(0.05)
        try:
            while time.time() < end:
                try:
                    pid, body = self.read()
                except socket.timeout:
                    continue
                self.dispatch(pid, body)
                if predicate(self):
                    return True
            return False
        finally:
            self.sock.settimeout(30.0)

    def stand(self, on_ground=True):
        """Sends the ground-state-only update vanilla sends while standing."""
        self.send(S_FLYING, struct.pack('>B', 1 if on_ground else 0))

    def teleport(self, x, y, z):
        self.x, self.y, self.z = float(x), float(y), float(z)
        self.send(S_POSITION, struct.pack('>dddB', self.x, self.y, self.z, 1))

    def look(self, yaw, pitch):
        self.send(S_POSITION_LOOK, struct.pack('>dddff B', self.x, self.y, self.z, yaw, pitch, 1))

    def dig(self, x, y, z, status, face=1):
        seq = self.seq
        self.seq += 1
        self.send(S_BLOCK_DIG, varint(status) + position(x, y, z) +
                  struct.pack('b', face) + varint(seq))
        return seq

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass
