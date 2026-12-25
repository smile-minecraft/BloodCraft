"""gymnasium Env and VectorEnv over a shared-memory channel.

The Python side is the policy peer: it consumes observation frames the core
publishes and answers each with one action frame. Two execution modes are
supported:

* live  - the core paces at 20 Hz and enforces a per-tick action deadline.
  The policy keeps only the newest waiting observation (dropping stale ones,
  counted in info) and answers within the deadline.
* train - super-realtime and deterministic: the core runs ticks back to back,
  the policy consumes every frame in strict sequence order (a gap is a
  protocol error, never silently dropped), with no wall-clock dropping. The
  policy spins briefly on the non-blocking ready poll (TRAIN_SPIN_BUDGET_S)
  and then falls back to bounded C waits, so a back-to-back tick is picked up
  without the C wait's poll-backoff sleep.

Both modes use the same C ABI calls as mc_core.core_tick; safety decisions
(heartbeat, safe default when the deadline expires) belong to the core.
"""

from __future__ import annotations

import math
import time
from typing import Callable, Sequence

import numpy as np
import torch
from gymnasium import spaces
from gymnasium.core import Env

try:  # gymnasium 1.x exports VectorEnv from gymnasium.vector
    from gymnasium.vector import VectorEnv as _GymVectorEnv
except ImportError:  # pragma: no cover - older gymnasium layout
    from gymnasium.vector.vector_env import VectorEnv as _GymVectorEnv

try:  # AutoresetMode ships with the gymnasium 1.x VectorEnv contract
    from gymnasium.vector import AutoresetMode
except ImportError:  # pragma: no cover - older gymnasium layout
    from gymnasium.vector.vector_env import AutoresetMode

from gymnasium.vector.utils import batch_space, concatenate, create_empty_array, iterate

from . import abi
from .action import Action
from .channel import ShmChannel
from .library import ShmError, ShmTimeoutError, load_library
from .observation import FEATURE_DIM, ObservationView
from .zerocopy import action_view, observation_view

REWARD_SURVIVAL_BONUS = 0.01
REWARD_DEATH_PENALTY = -1.0

#: How long train mode spins on the non-blocking ready poll before falling
#: back to bounded C wait slices (seconds).
TRAIN_SPIN_BUDGET_S = 0.002

LIVE = "live"
TRAIN = "train"


class ShmProtocolError(RuntimeError):
    """The peer and the core disagree about frame order or framing."""


def _signed(word: int) -> int:
    word = int(word) & abi.UINT64_MASK
    return word - (1 << 64) if word >= (1 << 63) else word


def make_action_space() -> spaces.Dict:
    """The gymnasium action space the env accepts."""
    return spaces.Dict(
        {
            "move": spaces.Box(low=-1.0, high=1.0, shape=(2,), dtype=np.float32),
            "look": spaces.Box(low=-1.0, high=1.0, shape=(2,), dtype=np.float32),
            "buttons": spaces.MultiBinary(abi.NUM_BUTTONS),
            "action_code": spaces.Discrete(abi.NUM_ACTIONS),
            "hotbar_slot": spaces.Discrete(abi.NUM_HOTBAR_SLOTS),
        }
    )


def make_observation_space() -> spaces.Box:
    """The gymnasium observation space: the fixed feature vector."""
    return spaces.Box(low=-np.inf, high=np.inf, shape=(FEATURE_DIM,), dtype=np.float32)


def default_action() -> dict:
    """A neutral action dict (no movement, no buttons, idle)."""
    return {
        "move": np.zeros(2, dtype=np.float32),
        "look": np.zeros(2, dtype=np.float32),
        "buttons": np.zeros(abi.NUM_BUTTONS, dtype=np.int8),
        "action_code": abi.ACTION_NONE,
        "hotbar_slot": 0,
    }


class BloodCraftEnv(Env):
    """One policy peer attached to one token's shared-memory channel."""

    metadata = {"render_modes": []}

    def __init__(
        self,
        token: int | None = None,
        *,
        name: str | None = None,
        mode: str = LIVE,
        channel: ShmChannel | None = None,
        library_path: str | None = None,
        connect_timeout_ms: int = 20000,
        obs_timeout_ms: int | None = None,
        act_timeout_ms: int | None = None,
        max_steps: int | None = None,
        live_spin: bool = True,
    ):
        if mode not in (LIVE, TRAIN):
            raise ValueError(f"mode must be {LIVE!r} or {TRAIN!r}, got {mode!r}")
        if token is None and name is not None:
            token = abi.token_from_name(name)
        elif token is not None and name is not None and token != abi.token_from_name(name):
            raise ValueError("name token does not match the token argument")
        if token is None and channel is None:
            raise ValueError("BloodCraftEnv needs a token, a name, or an attached channel")
        if channel is not None and token is not None and channel.token not in (None, token):
            raise ValueError("channel token does not match the token argument")
        self.token = token
        self.mode = mode
        self.library_path = library_path
        self.connect_timeout_ms = connect_timeout_ms
        self.obs_timeout_ms = obs_timeout_ms if obs_timeout_ms is not None else (200 if mode == LIVE else 30000)
        self.act_timeout_ms = act_timeout_ms if act_timeout_ms is not None else (100 if mode == LIVE else 30000)
        self.max_steps = max_steps
        # Live mode spins on the non-blocking consume_ready poll so a policy
        # reaction stays well under the 1 ms round-trip budget; set False to
        # trade latency for CPU with short blocking C wait slices instead.
        self.live_spin = live_spin

        self.channel: ShmChannel | None = channel
        self.library = None
        if channel is not None:
            self.library = channel.library
            self.token = channel.token
        self.render_mode = None
        self.observation_space = make_observation_space()
        self.action_space = make_action_space()

        self._raw: np.ndarray | None = None
        self._seq: int | None = None
        self._prev_health: float = 0.0
        self._steps: int = 0
        self._step_dropped: int = 0
        self._last_action: Action | None = None

    # -- connection -----------------------------------------------------------

    def _ensure_channel(self) -> ShmChannel:
        if self.channel is None:
            if self.token is None:
                raise RuntimeError("no token and no channel")
            self.library = load_library(self.library_path)
            self.channel = ShmChannel.attach(
                self.token,
                timeout_ms=self.connect_timeout_ms,
                library=self.library,
            )
        if self.library is None:
            self.library = self.channel.library
        return self.channel

    # -- frame reads ----------------------------------------------------------

    def _wait_observation(self) -> None:
        channel = self._ensure_channel()
        deadline = time.monotonic() + self.obs_timeout_ms / 1000.0
        if self.mode == TRAIN:
            # A back-to-back tick arrives within well under the spin budget;
            # the bounded wait keeps a slow or paused core from spinning for
            # the whole timeout interval.
            spin_until = (
                min(deadline, time.monotonic() + TRAIN_SPIN_BUDGET_S)
                if self.live_spin
                else 0.0
            )
            while not channel.ready(abi.RING_OBS):
                now = time.monotonic()
                if now >= deadline:
                    raise ShmTimeoutError(
                        f"no observation frame ready within {self.obs_timeout_ms} ms"
                    )
                if now < spin_until:
                    time.sleep(0)
                else:
                    slice_ms = max(1, min(50, math.ceil((deadline - now) * 1000.0)))
                    if channel.wait_ready(abi.RING_OBS, slice_ms):
                        return
            return
        while not channel.ready(abi.RING_OBS):
            if time.monotonic() >= deadline:
                raise ShmTimeoutError(
                    f"no observation frame ready within {self.obs_timeout_ms} ms"
                )
            if self.live_spin:
                time.sleep(0)  # yield without parking behind the C wait backoff
            else:
                channel.wait_ready(abi.RING_OBS, 1)

    def _read_frame(self, *, first: bool) -> np.ndarray:
        channel = self._ensure_channel()
        self._wait_observation()
        if self.mode == TRAIN:
            address = channel.consume_address(abi.RING_OBS)
            if address == 0:
                raise ShmError("consume_address(obs) after wait_ready", abi.EMPTY)
            raw = observation_view(address).copy()
            channel.release(abi.RING_OBS)
            seq = int(raw[abi.OBS_WORD_SEQ])
            if not first and self._seq is not None and seq != self._seq + 1:
                raise ShmProtocolError(
                    f"train mode expects observation seq {self._seq + 1}, got {seq}"
                )
            self._step_dropped = 0
            return raw

        # live: drain whatever is already waiting and keep only the newest
        frames = 0
        raw = None
        while True:
            address = channel.consume_address(abi.RING_OBS)
            if address == 0:
                break
            raw = observation_view(address).copy()
            channel.release(abi.RING_OBS)
            frames += 1
            if not channel.ready(abi.RING_OBS):
                break
        if raw is None:
            raise ShmError("consume_address(obs) after wait_ready", abi.EMPTY)
        self._step_dropped = frames - 1
        return raw

    def _reserve_act(self) -> int:
        channel = self._ensure_channel()
        return channel.reserve(abi.RING_ACT, timeout_ms=self.act_timeout_ms)

    # -- gymnasium API --------------------------------------------------------

    def reset(self, *, seed: int | None = None, options: dict | None = None):
        super().reset(seed=seed)
        if seed is not None:
            self.action_space.seed(int(seed))
        self._ensure_channel()
        self._seq = None
        self._raw = None
        self._steps = 0
        self._step_dropped = 0
        self._last_action = None

        raw = self._read_frame(first=True)
        view = ObservationView(raw)
        self._seq = view.seq
        self._raw = raw
        self._prev_health = _signed(int(raw[abi.OBS_WORD_HEALTH_MILLI])) / float(abi.UNITS_PER_UNIT)
        info = {
            "seq": view.seq,
            "tick_ms": view.tick_ms,
            "mode": self.mode,
            "dropped": self._step_dropped,
            "dead": view.dead,
        }
        return view.features(), info

    def step(self, action):
        if self._seq is None or self._raw is None:
            raise RuntimeError("call reset() before step()")
        channel = self._ensure_channel()
        tick_ms = int(self.library.monotonic_ms())
        act = Action.from_space_action(action, seq=self._seq, tick_ms=tick_ms)

        address = self._reserve_act()
        view = action_view(address)
        view[:] = act.to_words()
        code = self.library.produce_commit(channel.handle, abi.RING_ACT)
        if code != abi.OK:
            self.library.produce_abort(channel.handle, abi.RING_ACT)
            raise ShmError("produce_commit(act)", code)
        self._last_action = act
        action_seq = act.seq

        raw_next = self._read_frame(first=False)
        next_view = ObservationView(raw_next)
        health = _signed(int(raw_next[abi.OBS_WORD_HEALTH_MILLI])) / float(abi.UNITS_PER_UNIT)
        dead = bool(int(raw_next[abi.OBS_WORD_OWN_FLAGS]) & abi.OWN_DEAD)
        reward = (health - self._prev_health) + (
            REWARD_DEATH_PENALTY if dead else REWARD_SURVIVAL_BONUS
        )

        self._steps += 1
        terminated = dead
        truncated = (
            self.max_steps is not None and self._steps >= self.max_steps and not terminated
        )
        self._prev_health = health
        self._seq = next_view.seq
        self._raw = raw_next

        info = {
            "seq": next_view.seq,
            "tick_ms": next_view.tick_ms,
            "mode": self.mode,
            "dropped": self._step_dropped,
            "action_seq": action_seq,
            "action_code": act.action_code,
            "dead": dead,
        }
        return next_view.features(), float(reward), bool(terminated), bool(truncated), info

    def close(self) -> None:
        if self.channel is not None:
            self.channel.close()
            self.channel = None

    # -- inspection helpers ---------------------------------------------------

    @property
    def last_action(self) -> Action | None:
        return self._last_action

    def last_raw_words(self) -> np.ndarray | None:
        """A copy of the newest decoded frame's 152 words, or None before reset."""
        return None if self._raw is None else self._raw.copy()

    def last_frame_tensor(self):
        """A torch tensor over the newest frame copy (int64 words)."""
        if self._raw is None:
            return None
        return torch.from_numpy(self._raw.view(np.int64))

    def control_snapshot(self) -> dict[str, int]:
        """One sequence-locked read of the core's control block."""
        return self._ensure_channel().control_snapshot()


class BloodCraftVectorEnv(_GymVectorEnv):
    """Synchronous VectorEnv over several BloodCraftEnv peers (one token each).

    Follows the gymnasium 1.x ``VectorEnv`` contract:

    * batched spaces: ``single_observation_space`` is one env's ``Box(131,)``
      and ``observation_space`` is ``Box(-inf, inf, (num_envs, 131), float32)``;
      ``single_action_space`` is one env's ``Dict`` action space and
      ``action_space`` is its batched form (``gymnasium.vector.utils.batch_space``).
      ``reset`` and ``step`` take and return batches shaped by those spaces.
    * ``info`` is a dictionary of batched arrays keyed by info name, with a
      boolean ``_<key>`` mask per key telling which sub-environments
      provided it (built with the base class ``_add_info``), not the
      pre-0.25 list of per-env dictionaries.
    * autoreset is ``AutoresetMode.NEXT_STEP`` (recorded in
      ``metadata["autoreset_mode"]``): the step where a sub-environment
      returns ``terminated or truncated`` reports that final observation,
      reward and True flag; the *next* ``step`` resets that sub-environment
      first and returns its reset observation with reward 0 and both flags
      False. Like gymnasium's NEXT_STEP mode, no ``final_obs``/``final_info``
      keys are added.
    * ``__init__`` closes every sub-environment it already built when a
      later factory or space check fails; ``close()`` releases every
      sub-environment through ``close_extras`` (idempotent via the base
      class ``closed`` flag).
    """

    def __init__(self, env_fns: Sequence[Callable[[], BloodCraftEnv]]):
        if not env_fns:
            raise ValueError("BloodCraftVectorEnv needs at least one env factory")
        super().__init__()
        self.env_fns = list(env_fns)
        self.envs: list[BloodCraftEnv] = []
        try:
            for factory in self.env_fns:
                env = factory()
                if not isinstance(env, BloodCraftEnv):
                    raise TypeError("BloodCraftVectorEnv factories must return BloodCraftEnv instances")
                self.envs.append(env)
            first = self.envs[0]
            for env in self.envs:
                if env.observation_space != first.observation_space:
                    raise ValueError(
                        "all BloodCraftVectorEnv sub-environments must share one observation space"
                    )
                if env.action_space != first.action_space:
                    raise ValueError(
                        "all BloodCraftVectorEnv sub-environments must share one action space"
                    )
            self.num_envs = len(self.envs)
            self.single_observation_space = first.observation_space
            self.observation_space = batch_space(self.single_observation_space, self.num_envs)
            self.single_action_space = first.action_space
            self.action_space = batch_space(self.single_action_space, self.num_envs)
            self.metadata = dict(first.metadata)
            self.autoreset_mode = AutoresetMode.NEXT_STEP
            self.metadata["autoreset_mode"] = self.autoreset_mode
            self.render_mode = first.render_mode
            self._env_obs = [None for _ in range(self.num_envs)]
            self._observations = create_empty_array(
                self.single_observation_space, n=self.num_envs, fn=np.zeros
            )
            self._rewards = np.zeros((self.num_envs,), dtype=np.float64)
            self._terminations = np.zeros((self.num_envs,), dtype=np.bool_)
            self._truncations = np.zeros((self.num_envs,), dtype=np.bool_)
            self._autoreset_envs = np.zeros((self.num_envs,), dtype=np.bool_)
        except BaseException:
            self._close_envs()
            raise

    def _close_envs(self):
        envs, self.envs = self.envs, []
        first_error = None
        for env in envs:
            try:
                env.close()
            except Exception as error:  # keep closing the remaining envs
                if first_error is None:
                    first_error = error
        return first_error

    def close_extras(self, **kwargs) -> None:
        error = self._close_envs()
        if error is not None:
            raise error

    def reset(self, *, seed=None, options=None):
        if seed is None:
            seeds = [None] * self.num_envs
        elif isinstance(seed, (list, tuple)):
            if len(seed) != self.num_envs:
                raise ValueError(f"seed list length must equal num_envs ({self.num_envs})")
            seeds = list(seed)
        elif isinstance(seed, (int, np.integer)):
            seeds = [int(seed) + index for index in range(self.num_envs)]
        else:
            raise TypeError("seed must be None, an int, or a list of int/None")
        if isinstance(options, (list, tuple)):
            if len(options) != self.num_envs:
                raise ValueError("options list length must equal num_envs")
            per_options = list(options)
        else:
            per_options = [options] * self.num_envs

        infos: dict = {}
        self._terminations[:] = False
        self._truncations[:] = False
        self._autoreset_envs[:] = False
        for index, (env, env_seed, env_options) in enumerate(
            zip(self.envs, seeds, per_options)
        ):
            self._env_obs[index], env_info = env.reset(seed=env_seed, options=env_options)
            infos = self._add_info(infos, env_info, index)
        self._observations = concatenate(
            self.single_observation_space, self._env_obs, self._observations
        )
        return self._observations.copy(), infos

    def step(self, actions):
        infos: dict = {}
        action_iter = iterate(self.action_space, actions)
        for index, (env, action) in enumerate(zip(self.envs, action_iter, strict=True)):
            if self._autoreset_envs[index]:
                self._env_obs[index], env_info = env.reset()
                self._rewards[index] = 0.0
                self._terminations[index] = False
                self._truncations[index] = False
            else:
                (
                    self._env_obs[index],
                    self._rewards[index],
                    self._terminations[index],
                    self._truncations[index],
                    env_info,
                ) = env.step(action)
            infos = self._add_info(infos, env_info, index)
        self._observations = concatenate(
            self.single_observation_space, self._env_obs, self._observations
        )
        self._autoreset_envs = np.logical_or(self._terminations, self._truncations)
        return (
            self._observations.copy(),
            self._rewards.copy(),
            self._terminations.copy(),
            self._truncations.copy(),
            infos,
        )
