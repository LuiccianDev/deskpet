import random

from deskpet.behavior import PetController
from deskpet.models import PetState


def test_click_toggles_between_jumping_and_waving():
    ctrl = PetController(rng=random.Random(0))
    ctrl.on_click()
    assert ctrl.state == PetState.JUMPING
    assert ctrl.bubble_text != ""
    ctrl.on_click()
    assert ctrl.state == PetState.WAVING


def test_double_click_sets_coding_focus_mode():
    ctrl = PetController(rng=random.Random(0))
    ctrl.on_double_click()
    assert ctrl.state == PetState.CODING
    assert ctrl.bubble_text == "Focus mode!"


def test_fast_drag_startles_and_recovers():
    ctrl = PetController(rng=random.Random(0))
    assert ctrl.on_drag_speed(10) is False
    assert ctrl.on_drag_speed(40) is True
    assert ctrl.state == PetState.FAILED
    ctrl.clear_bubble()
    assert ctrl.state == PetState.IDLE
    assert ctrl.bubble_text == ""


def test_step_walk_bounces_at_screen_edges():
    ctrl = PetController(rng=random.Random(0))
    ctrl.set_state(PetState.RUNNING_RIGHT)
    step = ctrl.step_walk(x=790, width=240, min_x=0, max_x=1000)
    assert step.x == 748
    assert step.state_changed is True
    assert ctrl.state == PetState.RUNNING_LEFT


def test_step_walk_clamps_safely_on_narrow_screen():
    ctrl = PetController(rng=random.Random(0))
    ctrl.set_state(PetState.RUNNING_LEFT)
    step = ctrl.step_walk(x=50, width=240, min_x=0, max_x=200)
    assert step.x == 12
    assert step.state_changed is True
    assert ctrl.state == PetState.IDLE


def test_autonomous_mood_respects_flags():
    ctrl = PetController(auto_life=False, rng=random.Random(1))
    assert ctrl.pick_autonomous_mood() is None
    ctrl.auto_life = True
    assert ctrl.pick_autonomous_mood(is_dragging=True) is None
    chosen = ctrl.pick_autonomous_mood(is_dragging=False)
    assert chosen in set(PetState)
