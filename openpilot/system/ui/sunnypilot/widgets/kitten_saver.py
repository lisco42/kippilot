"""
kp: kitten screen saver. An ASCII kitten chases a ball of yarn around the screen, pounces on it,
bats it away, and naps now and then. Everything keeps moving over black, so nothing burns in.
"""
import math
import random
from collections import deque
from itertools import pairwise

import raylib_nb as rl

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.sunnypilot.widgets.screen_saver import ScreenSaverSP

KITTEN_COLOR = rl.Color(255, 255, 255, 230)
MAX_DT = 0.1  # a stalled frame must not teleport anything
YARN_POINTS = 48
NAP_TIME = 7.0
CROUCH_TIME = 0.45
BAT_COOLDOWN = 0.7  # one swat per catch, even while the ball rolls past the kitten


def kitten_lines(facing_left: bool, eyes: str, stride: bool, tail_up: bool) -> tuple[str, ...]:
  """All poses are 4 lines of 11 columns, so the block never shifts between frames."""
  paws = "(_/ \\_)" if stride else "(__ __)"
  if facing_left:
    tail = ("//", "// ") if tail_up else ("\\\\", "// ")
    return ("  /\\_/\\    ", f"=( {eyes} )=  ", f" )'   '( {tail[0]}", f" {paws}{tail[1]}")
  tail = ("\\\\", " \\\\") if tail_up else ("//", " \\\\")
  return ("    /\\_/\\  ", f"  =( {eyes} )=", f"{tail[0]} )'   '( ", f"{tail[1]}{paws} ")


class KittenSaver(ScreenSaverSP):
  def __init__(self, params: Params | None = None):
    super().__init__(params)
    s = 0.4 if self._is_mici else 1.0
    self._scale = s
    self._font_size = int(64 * s)
    self._line_h = int(70 * s)
    self._block_w = 0.6 * 11 * self._font_size  # measured once the font is there
    self._block_h = self._line_h * 4
    self._ball_r = 34 * s
    self.failed = False
    self._font: rl.Font | None = None
    self._reset_scene()

  @property
  def covers_screen(self) -> bool:
    return True  # don't draw the road view underneath

  def _reset_scene(self):
    w, h = self.rect.width, self.rect.height
    self._t = 0.0
    self._cat = [w * 0.2, h * 0.6]
    self._cat_v = [0.0, 0.0]
    self._ball = [w * 0.6, h * 0.4]
    self._ball_v = [700.0 * self._scale, 320.0 * self._scale]
    self._ball_hue = 330.0
    self._ball_spin = 0.0
    self._yarn: deque[tuple[float, float]] = deque(maxlen=YARN_POINTS)
    self._mode = "chase"
    self._mode_until = 0.0
    self._happy_until = 0.0
    self._next_bat = 0.0
    self._bats_until_nap = random.randint(10, 16)
    self._facing_left = False

  def initialize(self, run_forever: bool = False):
    # with the car off it runs for ScreenSaverTimeout, then the screen turns off. In Park the screen stays on, so it keeps going
    try:
      if self._font is None:  # ui_state creates this widget before the fonts are loaded
        self._font = gui_app.font(FontWeight.MONO)
        self._block_w = measure_text_cached(self._font, "0" * 11, self._font_size).x
      if not self.is_active:
        self._reset_scene()
    except Exception:
      cloudlog.exception("kitten screen saver failed to start; disabling for this session")
      self.failed = True
    super().initialize()
    if run_forever:
      self._screensaver_timeout = math.inf

  def render(self, rect=None):
    # it covers the driving screen in Park: a fault here must end the screen saver, never crash-loop the ui
    if self.failed:
      return None
    try:
      return super().render(rect)
    except Exception:
      cloudlog.exception("kitten screen saver failed; disabling for this session")
      self.failed = True
      return None

  def _update_state(self):
    self._update_timeout()
    self._step(min(rl.get_frame_time(), MAX_DT))

  def _step(self, dt: float):
    self._t += dt
    self._move_ball(dt)
    self._move_cat(dt)

  def _move_ball(self, dt: float):
    r, size = self._ball_r, (self.rect.width, self.rect.height)
    drag = math.exp(-0.45 * dt)
    for i in (0, 1):
      self._ball[i] += self._ball_v[i] * dt
      self._ball_v[i] *= drag
      if self._ball[i] < r or self._ball[i] > size[i] - r:
        self._ball_v[i] = math.copysign(self._ball_v[i], size[i] / 2 - self._ball[i])
        self._ball[i] = min(max(self._ball[i], r), size[i] - r)
    self._ball_spin += self._ball_v[0] * dt / r
    if not self._yarn or math.dist(self._yarn[-1], self._ball) > 14 * self._scale:
      self._yarn.append((self._ball[0], self._ball[1]))

  def _move_cat(self, dt: float):
    dx, dy = self._ball[0] - self._cat[0], self._ball[1] - self._cat[1]
    dist = math.hypot(dx, dy) or 1.0
    reach = self._block_w * 0.45 + self._ball_r
    speed = 0.0

    if self._mode == "nap":
      if self._t > self._mode_until:
        self._kick_ball(dx, dy)  # the ball rolls off and wakes it
        self._mode = "chase"
    elif self._mode == "crouch":
      if self._t > self._mode_until:
        self._mode, self._mode_until = "pounce", self._t + 0.8
    else:
      pouncing = self._mode == "pounce"
      speed = (1150.0 if pouncing else 430.0) * self._scale
      if dist < reach:
        if self._t > self._next_bat:
          self._bat()
        speed = 0.0
      elif pouncing and self._t > self._mode_until:
        self._mode = "chase"
      elif not pouncing and dist < reach * 2.1 and math.hypot(*self._ball_v) < 520 * self._scale:
        self._mode, self._mode_until = "crouch", self._t + CROUCH_TIME
        speed = 0.0

    ease = 1 - math.exp(-7.0 * dt)
    half = (self._block_w / 2, self._block_h / 2)
    size = (self.rect.width, self.rect.height)
    for i, d in enumerate((dx, dy)):
      self._cat_v[i] += (d / dist * speed - self._cat_v[i]) * ease
      self._cat[i] = min(max(self._cat[i] + self._cat_v[i] * dt, half[i]), size[i] - half[i])
    if self._mode != "nap" and abs(dx) > 40 * self._scale:
      self._facing_left = dx < 0

  def _bat(self):
    self._bats_until_nap -= 1
    self._happy_until = self._t + 0.7
    self._next_bat = self._t + BAT_COOLDOWN
    self._ball_hue = (self._ball_hue + random.uniform(70, 160)) % 360
    if self._bats_until_nap <= 0:
      self._bats_until_nap = random.randint(10, 16)
      self._mode, self._mode_until = "nap", self._t + NAP_TIME
      self._kick_ball(self._ball[0] - self._cat[0], self._ball[1] - self._cat[1], strength=0.35)  # rolls clear of the kitten
    else:
      self._mode = "chase"
      self._kick_ball(self._ball[0] - self._cat[0], self._ball[1] - self._cat[1])

  def _kick_ball(self, dx: float, dy: float, strength: float = 1.0):
    # away from the kitten, or towards the middle when it is pinned against an edge
    w, h = self.rect.width, self.rect.height
    margin = 2.5 * self._ball_r
    if not (margin < self._ball[0] < w - margin and margin < self._ball[1] < h - margin):
      dx, dy = w / 2 - self._ball[0], h / 2 - self._ball[1]
    angle = math.atan2(dy, dx) + random.uniform(-0.7, 0.7)
    speed = random.uniform(950, 1450) * self._scale * strength
    self._ball_v = [math.cos(angle) * speed, math.sin(angle) * speed]

  def _pose(self) -> tuple[tuple[str, ...], float, float]:
    """the kitten's lines and its x, y offset"""
    moving = math.hypot(*self._cat_v) > 60 * self._scale
    step = int(self._t * 9) % 2 == 0
    if self._mode == "nap":
      return kitten_lines(self._facing_left, "-.-", False, True), 0.0, math.sin(self._t * 2) * 3 * self._scale
    if self._mode == "crouch":  # the wiggle before a pounce
      return kitten_lines(self._facing_left, "O.O", False, step), math.sin(self._t * 45) * 6 * self._scale, 8 * self._scale
    eyes = "^.^" if self._t < self._happy_until else "-.-" if self._t % 4.0 < 0.15 else "o.o"
    hop = -abs(math.sin(self._t * 14)) * 16 * self._scale if moving else 0.0
    return kitten_lines(self._facing_left, eyes, moving and step, int(self._t * 4) % 2 == 0), 0.0, hop

  def _render(self, rect: rl.Rectangle):
    assert self._font is not None  # set by initialize
    self.set_rect(rect)
    rl.clear_background(rl.BLACK)

    # the yarn trailing behind the ball, fading out
    points = [*self._yarn, (self._ball[0], self._ball[1])]
    for i, (a, b) in enumerate(pairwise(points)):
      color = rl.color_from_hsv(self._ball_hue, 0.45, 0.75 * (i + 1) / len(points))
      rl.draw_line_ex(rl.Vector2(*a), rl.Vector2(*b), 4 * self._scale, color)

    lines, ox, oy = self._pose()
    x, y = self._cat[0] - self._block_w / 2 + ox, self._cat[1] - self._block_h / 2 + oy
    for i, line in enumerate(lines):
      rl.draw_text_ex(self._font, line, rl.Vector2(int(x), int(y + i * self._line_h)), self._font_size, 0, KITTEN_COLOR)
    if self._mode == "nap":
      for i in range(1 + int(self._t * 1.5) % 3):
        rl.draw_text_ex(self._font, "z", rl.Vector2(int(x + self._block_w * (0.75 + 0.1 * i)), int(y - (20 + 45 * i) * self._scale)),
                        int((36 + 10 * i) * self._scale), 0, rl.Color(170, 190, 255, 200))

    self._draw_ball()
    return -1

  def _draw_ball(self):
    center, r = rl.Vector2(self._ball[0], self._ball[1]), self._ball_r
    rl.draw_circle_v(center, r, rl.color_from_hsv(self._ball_hue, 0.6, 0.95))
    strand = rl.color_from_hsv(self._ball_hue, 0.75, 0.6)
    for k in (-0.55, 0.0, 0.55):  # wound strands: chords across the ball that turn as it rolls
      half = math.sqrt(1 - k * k) * 0.92
      c, s = math.cos(self._ball_spin), math.sin(self._ball_spin)
      ends = [rl.Vector2(center.x + (e * c - k * s) * r, center.y + (e * s + k * c) * r) for e in (-half, half)]
      rl.draw_line_ex(ends[0], ends[1], 4 * self._scale, strand)
