"""kp: settings and dialogs must never keep hiding the road or a warning once the car leaves Park."""
from types import SimpleNamespace
from unittest import mock

from openpilot.cereal import log
from opendbc.car.structs import car
from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.layouts import main
from openpilot.selfdrive.ui.layouts.main import MainLayout, MainState

Gear = car.CarState.GearShifter
Status = log.SelfdriveState.AlertStatus


class TestUncoverRoad(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    self.car_state = SimpleNamespace(gearShifter=Gear.park)
    self.alert = None
    self.layout = mock.Mock(_out_of_park=False, _prev_alert=None, _current_mode=MainState.SETTINGS)
    self.stack: list = [self.layout]
    self.ui = SimpleNamespace(started=True, received_since_started=lambda s: True, sm={"carState": self.car_state})
    gui = mock.Mock(widget_in_stack=lambda w: w in self.stack, get_active_widget=lambda: self.stack[-1],
                    pop_widgets_to=lambda w, instant: self.stack.__delitem__(slice(1, None)))
    for name, value in (("ui_state", self.ui), ("gui_app", gui), ("get_alert", lambda sm: self.alert)):
      patch = mock.patch.object(main, name, value)
      patch.start()
      self.addCleanup(patch.stop)

  def closed(self) -> bool:
    self.layout._set_mode_for_state.reset_mock()
    MainLayout._uncover_road(self.layout)
    return self.layout._set_mode_for_state.called

  def warn(self, kind, status=Status.critical):
    self.alert = SimpleNamespace(status=status, alert_type=kind, text1=kind)

  def test_leaving_park_closes_settings_and_dialogs(self):
    self.stack.append("dialog")
    assert not self.closed() and len(self.stack) == 2
    self.car_state.gearShifter = Gear.drive
    assert self.closed() and self.stack == [self.layout]
    assert not self.closed()  # opened again on purpose while driving: left alone

  def test_new_warnings_close_them_while_driving(self):
    self.car_state.gearShifter = Gear.drive
    self.closed()
    self.warn("info", Status.normal)
    assert not self.closed()
    self.warn("steerUnavailable")
    assert self.closed()
    assert not self.closed()  # once per warning
    self.warn("canError")
    assert self.closed()

  def test_nothing_closes_them_in_park(self):
    self.stack.append("dialog")
    for gear in (Gear.park, Gear.unknown):
      self.car_state.gearShifter = gear
      self.warn("cameraError")
      assert not self.closed() and len(self.stack) == 2

  def test_onboarding_stays(self):
    self.stack.append(self.layout._onboarding_window)
    self.car_state.gearShifter = Gear.drive
    assert not self.closed() and len(self.stack) == 2
