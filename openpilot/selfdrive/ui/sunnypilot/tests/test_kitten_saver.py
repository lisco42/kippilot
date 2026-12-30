"""kp: the kitten screen saver may cover the driving screen in Park only, and must get out of the way at once."""
import math
from types import SimpleNamespace
from unittest import mock

from openpilot.cereal import custom, log
from opendbc.car.structs import car
from openpilot.common.parameterized import parameterized
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.sunnypilot import ui_state as ui_state_sp
from openpilot.selfdrive.ui.sunnypilot.ui_state import DeviceSP
from openpilot.system.ui.sunnypilot.widgets import kitten_saver
from openpilot.system.ui.sunnypilot.widgets.kitten_saver import KittenSaver, kitten_lines

Gear = car.CarState.GearShifter
AlertSize = log.SelfdriveState.AlertSize
SERVICES = ("carState", "selfdriveState", "selfdriveStateSP")


class FakeSM(SimpleNamespace):
  def __getitem__(self, service):
    return self.data[service]


class FakeApp:
  def __init__(self):
    self._nav_stack: list = ["main"]

  def widget_in_stack(self, w):
    return w in self._nav_stack

  def push_widget(self, w):
    self._nav_stack.append(w)

  def pop_widget(self, idx=None):
    self._nav_stack.pop(len(self._nav_stack) - 1 if idx is None else idx).hide_event()


class FakeSaver:
  failed = was_dismissed = is_active = False
  forever = None

  def initialize(self, run_forever=False):
    self.is_active, self.forever = True, run_forever

  def hide_event(self):
    self.is_active = False


class ParkCase(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.app = FakeApp()
    patcher = mock.patch.object(ui_state_sp, "gui_app", self.app)
    patcher.start()
    self.addCleanup(patcher.stop)
    self.sm = FakeSM(alive=dict.fromkeys(SERVICES, True), valid=dict.fromkeys(SERVICES, True), data={
      "carState": car.CarState.new_message(gearShifter=Gear.park),
      "selfdriveState": log.SelfdriveState.new_message(),
      "selfdriveStateSP": custom.SelfdriveStateSP.new_message(),
    })
    self.ui = SimpleNamespace(ignition=True, started=True, sm=self.sm, received_since_started=lambda s: True, screensaver=FakeSaver(),
                              screensaver_enabled=True, screensaver_delay=30, screensaver_allowed=lambda: True)
    self.device = DeviceSP()
    self.now = 100.0

  def step(self, seconds=0.0, touched=False, awake=True):
    self.now += seconds
    return self.device.update_screensaver(self.ui, touched, awake, self.now)

  @property
  def showing(self):
    return self.app.widget_in_stack(self.ui.screensaver)

  def start(self):
    self.step()
    self.step(30.1)
    assert self.showing


class TestKittenSaverTrigger(ParkCase):
  def test_starts_after_the_delay_in_park(self):
    self.step()
    self.step(29)
    assert not self.showing
    self.step(1.1)
    assert self.showing and self.ui.screensaver.forever

  def test_delay_setting(self):
    self.ui.screensaver_delay = 10
    self.step()
    self.step(10.1)
    assert self.showing

  def test_touch_restarts_the_delay(self):
    self.step()
    self.step(29, touched=True)
    self.step(29)
    assert not self.showing

  @parameterized.expand([("drive", Gear.drive), ("reverse", Gear.reverse), ("neutral", Gear.neutral), ("unknown", Gear.unknown)])
  def test_only_park(self, _, gear):
    self.start()
    self.sm.data["carState"].gearShifter = gear
    self.step(0.05)
    assert not self.showing
    self.step(600)
    assert not self.showing

  def test_moving_ends_it(self):
    self.start()
    self.sm.data["carState"].vEgo = 0.5
    self.step(0.05)
    assert not self.showing

  def test_alert_ends_it_and_restarts_the_delay(self):
    self.start()
    self.sm.data["selfdriveState"].alertSize = AlertSize.small
    self.step(0.05)
    assert not self.showing
    self.sm.data["selfdriveState"].alertSize = AlertSize.none
    self.step(0.05)
    self.step(29)
    assert not self.showing

  @parameterized.expand([("enabled",), ("active",)])
  def test_engaged_ends_it(self, field):
    self.start()
    setattr(self.sm.data["selfdriveState"], field, True)
    self.step(0.05)
    assert not self.showing

  def test_lateral_only_ends_it(self):
    self.start()
    self.sm.data["selfdriveStateSP"].mads.active = True
    self.step(0.05)
    assert not self.showing

  @parameterized.expand([(s, k) for s in SERVICES for k in ("alive", "valid")])
  def test_lost_data_ends_it(self, service, kind):
    self.start()
    getattr(self.sm, kind)[service] = False
    self.step(0.05)
    assert not self.showing

  def test_removed_from_under_a_dialog(self):
    self.start()
    self.app.push_widget("dialog")
    self.sm.data["carState"].gearShifter = Gear.drive
    self.step(0.05)
    assert self.app._nav_stack == ["main", "dialog"]

  def test_not_over_settings_or_when_off(self):
    self.ui.screensaver_allowed = lambda: False
    self.step()
    self.step(60)
    assert not self.showing
    self.ui.screensaver_allowed, self.ui.screensaver_enabled = lambda: True, False
    self.step(60)
    assert not self.showing

  def test_failure_ends_it_for_good(self):
    self.start()
    self.ui.screensaver.failed = True
    self.step(0.05)
    self.step(60)
    assert not self.showing

  def test_car_off(self):
    self.ui.ignition = False
    assert not self.step(awake=False)
    self.step(touched=True)
    assert self.step(29)  # holds the screen on until the screen saver starts
    assert not self.step(1.1)
    assert self.showing and not self.ui.screensaver.forever
    self.ui.ignition = True
    self.sm.data["carState"].gearShifter = Gear.drive
    self.step(0.05)
    assert not self.showing


class TestParkUpdate(ParkCase):
  def setUp(self):
    super().setUp()
    self.ui.params, self.ui.park_update_active = mock.Mock(), False

  def test_starts_and_exits_in_park(self):
    DeviceSP.set_park_update(self.ui, True)
    assert self.ui.park_update_active
    self.ui.params.put_bool.assert_called_once_with("OffroadMode", True)
    DeviceSP.track_park_update(self.ui)
    assert self.ui.park_update_active  # the car is still on
    DeviceSP.set_park_update(self.ui, False)
    assert not self.ui.park_update_active
    self.ui.params.put_bool.assert_called_with("OffroadMode", False)

  @parameterized.expand([("drive",), ("moving",), ("enabled",), ("lateral",), ("stale",), ("not_started",)])
  def test_refuses_outside_park(self, case):
    if case == "drive":
      self.sm.data["carState"].gearShifter = Gear.drive
    elif case == "moving":
      self.sm.data["carState"].vEgo = 1.0
    elif case == "enabled":
      self.sm.data["selfdriveState"].enabled = True
    elif case == "lateral":
      self.sm.data["selfdriveStateSP"].mads.active = True
    elif case == "stale":
      self.sm.alive["carState"] = False
    else:
      self.ui.started = False
    DeviceSP.set_park_update(self.ui, True)
    assert not self.ui.park_update_active
    self.ui.params.put_bool.assert_not_called()

  def test_turning_the_car_off_ends_it(self):
    DeviceSP.set_park_update(self.ui, True)
    self.ui.ignition = False
    DeviceSP.track_park_update(self.ui)
    assert not self.ui.park_update_active
    self.ui.params.put_bool.assert_called_with("OffroadMode", False)

  def test_leaving_always_offroad_elsewhere_ends_it(self):
    DeviceSP.set_park_update(self.ui, True)
    DeviceSP.track_park_update(self.ui)
    assert self.ui.park_update_active  # still on its way offroad
    for self.ui.started, active in ((False, True), (True, False)):
      DeviceSP.track_park_update(self.ui)
      assert self.ui.park_update_active == active
    self.ui.params.put_bool.assert_called_once_with("OffroadMode", True)  # the user's own setting is left alone
    self.ui.ignition = False
    DeviceSP.track_park_update(self.ui)
    self.ui.params.put_bool.assert_called_once()

  def test_settings_keep_the_screen_on(self):
    self.ui.ignition, self.ui.settings_open, self.ui.updater_busy = False, lambda: True, False
    self.step(touched=True)
    assert self.device.settings_hold_screen(self.ui, self.now + 599)
    assert not self.device.settings_hold_screen(self.ui, self.now + 601)
    self.ui.updater_busy = True
    assert self.device.settings_hold_screen(self.ui, self.now + 6000)
    self.ui.settings_open = lambda: False
    assert not self.device.settings_hold_screen(self.ui, self.now)

  def test_leaves_the_users_own_always_offroad_alone(self):
    self.ui.ignition = False
    DeviceSP.track_park_update(self.ui)
    self.ui.params.put_bool.assert_not_called()


class TestKittenSaver(OpenpilotTestCase):
  def saver(self):
    s = KittenSaver()  # must work before any font is loaded, as in ui_state
    s.set_rect(kitten_saver.rl.Rectangle(0, 0, 2160, 1080))
    s._reset_scene()
    return s

  def test_poses_keep_their_size(self):
    for left in (True, False):
      for tail in (True, False):
        lines = kitten_lines(left, "o.o", tail)
        assert [len(line) for line in lines] == [11] * 4
        assert "(__ __)" in lines[3]  # the feet never change

  def test_an_hour_stays_on_screen_and_keeps_playing(self):
    s = self.saver()
    modes, last_bat, bats, napping = set(), 0.0, 0, 0
    for i in range(3600 * 20):
      s._step(0.05)
      modes.add(s._mode)
      napping += s._mode == "nap"
      if s._happy_until - 0.7 > last_bat + 1e-6:
        last_bat, bats = s._happy_until - 0.7, bats + 1
      assert s._t - last_bat < 60, f"kitten stuck at {i}"
      assert 0 <= s._ball[0] <= 2160 and 0 <= s._ball[1] <= 1080
      assert s._block_w / 2 <= s._cat[0] <= 2160 - s._block_w / 2 and s._block_h / 2 <= s._cat[1] <= 1080 - s._block_h / 2
    assert modes == {"chase", "crouch", "pounce", "nap"}
    assert bats > 300
    assert napping < 0.25 * 3600 * 20

  def test_park_has_no_time_limit(self):
    s = self.saver()
    with mock.patch.object(kitten_saver.gui_app, "font"), mock.patch.object(kitten_saver, "measure_text_cached", return_value=SimpleNamespace(x=420.0)):
      s.initialize(run_forever=True)
      assert s._screensaver_timeout == math.inf
      s.hide_event()
      s.initialize()
    assert s._screensaver_timeout < math.inf and not s.failed

  def test_a_missing_font_disables_it(self):
    s = self.saver()
    with mock.patch.object(kitten_saver.gui_app, "font", side_effect=KeyError):
      s.initialize()
    assert s.failed

  def test_a_fault_disables_it(self):
    s = self.saver()
    with mock.patch.object(KittenSaver, "_update_state", side_effect=RuntimeError):
      s.render(s.rect)
    assert s.failed
