"""
kp: shows how far an update is, in the UpdaterProgress (download) and UpdaterUnpackProgress (unpacking) params.
This only watches: nothing here may fail an update, so every progress step swallows its own errors and commands
behave exactly like updated.run().
"""
import contextlib
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from fnmatch import fnmatch
from pathlib import Path

from openpilot.common.swaglog import cloudlog

WRITE_INTERVAL = 2.0  # seconds; params are files on flash
MB = 1e6
DOWNLOAD, UNPACK = "UpdaterProgress", "UpdaterUnpackProgress"
UNITS = {"bytes": 1.0, "KiB": 2.**10, "MiB": 2.**20, "GiB": 2.**30}
GIT_RE = re.compile(r"(Receiving objects|Resolving deltas|Updating files):\s+(\d+)% \(\d+/\d+\)(?:, ([\d.]+) (bytes|KiB|MiB|GiB))?")
AGNOS_RE = re.compile(r"Installing (\S+): (\d+)")
POINTER_RE = re.compile(rb"\Aversion https://git-lfs\S+\noid sha256:([0-9a-f]{64})\nsize (\d+)\n\Z")


def _never_fails(f):
  @functools.wraps(f)
  def wrapper(*args):
    try:
      f(*args)
    except Exception:
      cloudlog.exception("update progress failed")
  return wrapper


class _Tee(io.TextIOBase):
  """stdout that also hands every line to a callback"""
  def __init__(self, out, on_text):
    self._out, self._on_text = out, on_text

  def write(self, text):
    self._on_text(text)
    return self._out.write(text)

  def flush(self):
    self._out.flush()


class UpdateProgress:
  def __init__(self, params, checkout: str):
    self._params = params
    self._checkout = Path(checkout)
    self._last_write = dict.fromkeys((DOWNLOAD, UNPACK), float("-inf"))
    self._last_text = dict.fromkeys((DOWNLOAD, UNPACK), "")
    self._git_done = 0.0  # bytes from git transfers that already finished
    self._git_current = 0.0
    try:
      for key in (DOWNLOAD, UNPACK):  # left over from an interrupted update
        self._params.put(key, "")
    except Exception:
      cloudlog.exception("update progress failed")

  def _show(self, text: str, key: str = DOWNLOAD, force: bool = False) -> None:
    try:
      now = time.monotonic()
      if text != self._last_text[key] and (force or now - self._last_write[key] >= WRITE_INTERVAL):
        self._params.put(key, text)
        self._last_write[key], self._last_text[key] = now, text
    except Exception:
      cloudlog.exception("update progress failed")

  # step 1: code. git knows the share of objects and the bytes so far, but not the total size
  @_never_fails
  def _on_git(self, text: str) -> None:
    m = GIT_RE.search(text)
    if m is None:
      return
    stage, percent, amount, unit = m.groups()
    if stage != "Receiving objects":
      self._show(f"1/3 code {percent}%", UNPACK)
      return
    received = float(amount) * UNITS[unit] if amount else 0.0
    if received < self._git_current:  # the next repository started
      self._git_done += self._git_current
    self._git_current = received
    self._show(f"1/3 code {percent}%, {(self._git_done + received) / MB:.0f} MB so far")

  def run(self, cmd: list[str], cwd: str) -> str:
    """updated.run(), reading the output as it comes"""
    lines: list[str] = []
    line = b""
    process = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert process.stdout is not None
    try:
      with process.stdout as out:
        while chunk := os.read(out.fileno(), 4096):
          for part in re.split(rb"(?<=[\r\n])", chunk):
            line += part
            if line.endswith((b"\r", b"\n")):
              text = line.decode("utf8", errors="replace")
              self._on_git(text)
              if text.endswith("\n"):  # \r lines are only progress
                lines.append(text)
              line = b""
      if line:
        lines.append(line.decode("utf8", errors="replace"))
      returncode = process.wait()
    except BaseException:
      process.kill()
      process.wait()
      raise
    output = "".join(lines)
    if returncode:
      raise subprocess.CalledProcessError(returncode, cmd, output=output)
    return output

  # step 2: models. the sizes are in the checkout, and the files grow on disk
  def _model_sizes(self) -> tuple[dict[str, int], dict[Path, int]]:
    """download size by object, and unpacked size by file"""
    def git(*args):
      return subprocess.run(["git", *args], cwd=self._checkout, capture_output=True, check=False).stdout.decode()
    exclude = [p for p in git("config", "-f", ".lfsconfig", "--get", "lfs.fetchexclude").strip().split(",") if p]
    sizes: dict[str, int] = {}
    files: dict[Path, int] = {}
    for name in git("ls-files", "-z", ":(attr:filter=lfs)").split("\0"):
      path = self._checkout / name
      if name and path.is_file() and path.stat().st_size < 1024 and not any(fnmatch(name, p) for p in exclude):
        if m := POINTER_RE.match(path.read_bytes()):
          sizes[m[1].decode()] = files[path] = int(m[2])
    return sizes, files

  def _model_bytes(self, sizes: dict[str, int]) -> int:
    done = 0
    for oid, size in sizes.items():
      directory = self._checkout / ".git/lfs/objects" / oid[:2] / oid[2:4]
      if (directory / oid).is_file():
        done += size
      else:  # preallocated while downloading, so count the blocks really written
        for partial in directory.glob(f"{oid}-*/object"):
          with contextlib.suppress(FileNotFoundError):
            done += min(size, partial.stat().st_blocks * 512)
    return done

  @contextlib.contextmanager
  def models(self):
    stop = threading.Event()

    def watch():
      try:
        sizes, files = self._model_sizes()
        total, unpacked_total = sum(sizes.values()), sum(files.values())
        while total and not stop.wait(0.5):
          done = self._model_bytes(sizes)
          self._show(f"2/3 models {100 * done // total}%, {done / MB:.0f} of {total / MB:.0f} MB")
          if done == total:  # now they are copied into place
            unpacked = sum(size for path, size in files.items() if path.stat().st_size == size)
            self._show(f"2/3 models {100 * unpacked // unpacked_total}%", UNPACK)
      except Exception:
        cloudlog.exception("update progress failed")

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
      yield
    finally:
      stop.set()
      thread.join(timeout=5)

  # step 3: system. agnos.py downloads, unpacks and writes at the same time, and prints how much of each partition it wrote
  @contextlib.contextmanager
  def system(self, manifest_path: str):
    from openpilot.common.hardware.comma import agnos
    progress = self

    class CountingDownload(agnos.StreamingDecompressor):
      """the same download, counting the compressed bytes as they arrive"""
      def __init__(self, url: str) -> None:
        super().__init__(url)
        self.it = self._counted(self.it)

      def _counted(self, chunks):
        done = 0
        for chunk in chunks:
          done += len(chunk)
          progress._on_system_download(done, self.req.headers.get("Content-Length"))
          yield chunk

    before, sizes, total = {}, {}, 0
    try:
      for partition in json.loads(Path(manifest_path).read_text()):
        before[partition["name"]], sizes[partition["name"]] = total, partition["size"]
        total += partition["size"]
    except Exception:
      cloudlog.exception("update progress failed")

    @_never_fails
    def on_text(text):
      m = AGNOS_RE.search(text)
      if m and m[1] in sizes:
        done = before[m[1]] + sizes[m[1]] * min(int(m[2]), 100) // 100
        self._show(f"3/3 system {100 * done // total}%, {done / 1e9:.1f} of {total / 1e9:.1f} GB", UNPACK)

    self._show("3/3 system", force=True)
    self._show("3/3 system 0%", UNPACK, force=True)
    original = agnos.StreamingDecompressor
    agnos.StreamingDecompressor = CountingDownload  # ty: ignore[invalid-assignment]
    try:
      with contextlib.redirect_stdout(_Tee(sys.stdout, on_text)):
        yield
    finally:
      agnos.StreamingDecompressor = original

  @_never_fails
  def _on_system_download(self, done: int, total: str | None) -> None:
    size = f"{done / MB:.0f} of {int(total) / MB:.0f} MB" if total and total.isdigit() else f"{done / MB:.0f} MB so far"
    self._show(f"3/3 system {size}")

  # last: the finished checkout is copied to where the next start picks it up
  def copier(self, source: str):
    """a copy function for shutil.copytree that counts the files"""
    done, total = 0, 0

    def count():
      nonlocal total
      try:
        total = sum(not os.path.islink(os.path.join(d, f)) for d, _, files in os.walk(source) for f in files)
      except Exception:
        cloudlog.exception("update progress failed")

    self._show("preparing install", UNPACK, force=True)
    threading.Thread(target=count, daemon=True).start()

    def copy(src, dst):
      nonlocal done
      result = shutil.copy2(src, dst)
      done += 1
      if total:
        self._show(f"preparing install {min(100, 100 * done // total)}%", UNPACK)
      return result
    return copy
