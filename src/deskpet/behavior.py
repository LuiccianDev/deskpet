"""Pure Qt-free behavior state machine and autonomous mood controller."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass

from deskpet.models import ANIMATIONS, AnimationVariant, PetState

WALK_SPEED_PX = 3
SCREEN_MARGIN_PX = 12
STARTLE_DELTA_PX = 32
DEFAULT_BUSY_TIMEOUT_S = 90.0

HAPPY_MESSAGES: tuple[str, ...] = ("Yay~!", "Hehe~!", "Mew~!", "Thank you!")
SCARED_MESSAGES: tuple[str, ...] = ("Eek!", "Too fast!", "Whoa!!")

_MOOD_CHOICES: tuple[PetState, ...] = (
    PetState.IDLE,
    PetState.RUNNING_LEFT,
    PetState.RUNNING_RIGHT,
    PetState.CODING,
    PetState.WAITING,
    PetState.WAVING,
)
_MOOD_WEIGHTS: tuple[int, ...] = (3, 2, 2, 2, 2, 1)


@dataclass(frozen=True)
class WalkStep:
    """Updated horizontal position after a single walk tick."""

    x: int
    state_changed: bool


class PetController:
    """Manages animation state, speech bubbles, reactions, and autonomous moods."""

    def __init__(
        self,
        *,
        auto_life: bool = True,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
        busy_timeout_s: float = DEFAULT_BUSY_TIMEOUT_S,
    ) -> None:
        self.auto_life = auto_life
        self._rng = rng or random.Random()  # noqa: S311 - non-crypto RNG for mood selection
        self._clock = clock or time.monotonic
        self._busy_timeout_s = busy_timeout_s
        self._state = PetState.IDLE
        self._frame_index = 0
        self._bubble_text = ""
        self._startled = False
        self._agent_busy = False
        self._busy_since: float | None = None
        self._variants: dict[str, tuple[AnimationVariant, ...]] = {}
        self._active_variant: str | None = None
        self._variant_cursor: dict[str, int] = {}

    @property
    def state(self) -> PetState:
        return self._state

    @property
    def agent_busy(self) -> bool:
        return self._agent_busy

    @property
    def frame_index(self) -> int:
        return self._frame_index

    @property
    def bubble_text(self) -> str:
        return self._bubble_text

    @property
    def active_variant(self) -> str | None:
        return self._active_variant

    def set_variants(self, variants: dict[str, tuple[AnimationVariant, ...]]) -> None:
        self._variants = dict(variants)
        self._active_variant = None
        self._variant_cursor.clear()

    def current_frame_count(self) -> int:
        if self._active_variant is not None:
            for var in self._variants.get(self._state.value, ()):
                if var.id == self._active_variant:
                    return var.frames
        return len(ANIMATIONS[self._state].frame_times_ms)

    def _pick_variant(self, state: PetState, trigger: str = "") -> str | None:
        variants = self._variants.get(state.value, ())
        if not variants:
            return None
        trig_lower = trigger.strip().lower()
        if trig_lower:
            for var in variants:
                for pattern in var.triggers:
                    pat = pattern.lower()
                    if trig_lower == pat or trig_lower.startswith(pat) or pat in trig_lower:
                        return var.id
        options: list[str | None] = [None, *(var.id for var in variants)]
        idx = self._variant_cursor.get(state.value, 0) % len(options)
        self._variant_cursor[state.value] = (idx + 1) % len(options)
        return options[idx]

    @property
    def walk_velocity(self) -> int:
        if self._state == PetState.RUNNING_RIGHT:
            return WALK_SPEED_PX
        if self._state == PetState.RUNNING_LEFT:
            return -WALK_SPEED_PX
        return 0

    def current_frame_duration_ms(self) -> int:
        times = ANIMATIONS[self._state].frame_times_ms
        return times[self._frame_index % len(times)]

    def advance_frame(self) -> int:
        count = self.current_frame_count()
        self._frame_index = (self._frame_index + 1) % max(1, count)
        return self.current_frame_duration_ms()

    def set_state(self, state: PetState, message: str | None = None, *, trigger: str = "") -> None:
        self._state = state
        self._frame_index = 0
        self._active_variant = self._pick_variant(state, trigger)
        resolved = ANIMATIONS[state].default_message if message is None else message
        self._bubble_text = resolved

    def set_manual_state(self, state: PetState, message: str | None = None) -> None:
        self._startled = False
        self._agent_busy = False
        self._busy_since = None
        self.set_state(state, message)

    def apply_external_event(
        self,
        state: PetState,
        message: str | None = None,
        *,
        agent_busy: bool = False,
        trigger: str = "",
    ) -> None:
        self._startled = False
        self._agent_busy = agent_busy
        self._busy_since = self._clock() if agent_busy else None
        self.set_state(state, message, trigger=trigger)

    def clear_bubble(self) -> None:
        self._bubble_text = ""
        if self._startled:
            self._startled = False
            self.set_state(PetState.IDLE, "")

    def on_click(self) -> None:
        self._startled = False
        next_state = PetState.WAVING if self._state == PetState.JUMPING else PetState.JUMPING
        self.set_state(next_state, self._rng.choice(HAPPY_MESSAGES), trigger="click")

    def on_double_click(self) -> None:
        self._startled = False
        self.set_state(PetState.CODING, "Focus mode!")

    def on_drag_speed(self, manhattan_delta: int) -> bool:
        if manhattan_delta > STARTLE_DELTA_PX and not self._startled:
            self._startled = True
            self.set_state(PetState.FAILED, self._rng.choice(SCARED_MESSAGES))
            return True
        return False

    def next_mood_delay_ms(self) -> int:
        return self._rng.randint(5500, 10500)

    def pick_autonomous_mood(self, *, is_dragging: bool = False) -> PetState | None:
        if (
            self._agent_busy
            and self._busy_since is not None
            and (self._clock() - self._busy_since) >= self._busy_timeout_s
        ):
            self._agent_busy = False
            self._busy_since = None
        if not self.auto_life or is_dragging or self._startled or self._agent_busy:
            return None
        if self._state in (PetState.RUNNING_LEFT, PetState.RUNNING_RIGHT):
            chosen = self._rng.choice((PetState.IDLE, PetState.CODING, PetState.WAITING))
        else:
            chosen = self._rng.choices(_MOOD_CHOICES, weights=_MOOD_WEIGHTS, k=1)[0]
        self.set_state(chosen)
        return chosen

    def step_walk(self, x: int, width: int, min_x: int, max_x: int) -> WalkStep:
        velocity = self.walk_velocity
        if velocity == 0:
            return WalkStep(x=x, state_changed=False)

        left_limit = min_x + SCREEN_MARGIN_PX
        right_limit = max_x - SCREEN_MARGIN_PX - width
        if right_limit <= left_limit:
            self.set_state(PetState.IDLE)
            return WalkStep(x=left_limit, state_changed=True)

        nx = x + velocity

        if nx <= left_limit:
            self.set_state(PetState.RUNNING_RIGHT)
            return WalkStep(x=left_limit, state_changed=True)
        if nx >= right_limit:
            self.set_state(PetState.RUNNING_LEFT)
            return WalkStep(x=right_limit, state_changed=True)
        return WalkStep(x=nx, state_changed=False)
