"""kp: the road view goes wide at low speed and close at high speed, whether or not openpilot controls the speed."""
from types import SimpleNamespace

from openpilot.common.test import OpenpilotTestCase
from openpilot.selfdrive.ui.onroad.augmented_road_view import NARROW_ROAD_CAM, WIDE_CAM, AugmentedRoadView


class TestWideView(OpenpilotTestCase):
  def drive(self, speeds_mph, streams=(NARROW_ROAD_CAM, WIDE_CAM)):
    view = SimpleNamespace(available_streams=list(streams), stream_type=NARROW_ROAD_CAM, switches=0)

    def switch(target):
      view.stream_type = target
      view.switches += 1
    view.switch_stream = switch
    seen = []
    for mph in speeds_mph:
      AugmentedRoadView._switch_stream_if_needed(view, {"carState": SimpleNamespace(vEgo=mph * 0.44704)})  # ty: ignore[invalid-argument-type]
      seen.append("wide" if view.stream_type == WIDE_CAM else "close")
    return seen, view.switches

  def test_follows_speed(self):
    assert self.drive([0, 20, 28, 36, 50, 28, 20]) == (["wide", "wide", "wide", "close", "close", "close", "wide"], 3)

  def test_no_flicker_between_the_limits(self):
    assert self.drive([40] + [24, 32] * 20)[1] == 0

  def test_without_a_wide_camera(self):
    assert self.drive([0, 50, 10], streams=(NARROW_ROAD_CAM,)) == (["close"] * 3, 0)
