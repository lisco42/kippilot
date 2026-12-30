"""kp: the progress display must read real git output and must never change whether an update succeeds."""
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from openpilot.common.test import OpenpilotTestCase
from openpilot.sunnypilot.system.updated import progress as progress_module
from openpilot.sunnypilot.system.updated.progress import UpdateProgress


class FakeParams:
  def __init__(self, broken=False):
    self.shown, self.unpacked, self.broken = [], [], broken

  def put(self, key, value):
    if self.broken:
      raise OSError("disk full")
    {progress_module.DOWNLOAD: self.shown, progress_module.UNPACK: self.unpacked}[key].append(value)


def git(*args, cwd):
  subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, check=True, capture_output=True)


class TestUpdateProgress(OpenpilotTestCase):
  def setUp(self):
    super().setUp()
    directory = tempfile.TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    self.dir = Path(directory.name)
    interval = progress_module.WRITE_INTERVAL
    progress_module.WRITE_INTERVAL = 0.0
    self.addCleanup(lambda: setattr(progress_module, "WRITE_INTERVAL", interval))

  def test_real_git_fetch(self):
    src, dst = self.dir / "src", self.dir / "dst"
    for d in (src, dst):
      d.mkdir()
      git("init", "-q", "-b", "main", cwd=d)
    for i in range(300):
      (src / f"f{i}").write_bytes(os.urandom(20000))
    git("add", ".", cwd=src)
    git("commit", "-qm", "x", cwd=src)
    params = FakeParams()
    out = UpdateProgress(params, str(dst)).run(["git", "fetch", "--progress", f"file://{src}", "main"], str(dst))
    assert "FETCH_HEAD" in out and "Receiving objects" not in out.split("done.")[-1]
    assert any(s.startswith("1/3 code 100%") and s.endswith(" 6 MB so far") for s in params.shown), params.shown[-3:]

  def test_downloads_add_up_across_repositories(self):
    params = FakeParams()
    p = UpdateProgress(params, str(self.dir))
    for line in ("Receiving objects: 100% (9/9), 50.00 MiB | 9 MiB/s, done.", "Receiving objects:   1% (1/90)",
                 "Receiving objects:  50% (45/90), 10.00 MiB | 9 MiB/s"):
      p._on_git(line)
    assert params.shown[-1] == "1/3 code 50%, 63 MB so far"

  def test_failure_and_output_match_check_output(self):
    p = UpdateProgress(FakeParams(), str(self.dir))
    cmd = ["bash", "-c", "echo one; echo two >&2; printf 'no newline'; exit 3"]
    with self.assertRaises(subprocess.CalledProcessError) as e:
      p.run(cmd, str(self.dir))
    assert e.exception.returncode == 3 and e.exception.output == "one\ntwo\nno newline"
    assert p.run(["bash", "-c", "echo ok"], str(self.dir)) == "ok\n"
    with self.assertRaises(FileNotFoundError):
      p.run(["/no/such/program"], str(self.dir))

  def test_broken_params_do_not_matter(self):
    p = UpdateProgress(FakeParams(broken=True), str(self.dir))
    assert p.run(["bash", "-c", "echo 'Receiving objects: 5% (1/20), 1.00 MiB'"], str(self.dir)).startswith("Receiving")
    with p.models(), p.system("/no/such/manifest"):
      print("Installing boot: 50")

  def test_models(self):
    git("init", "-q", cwd=self.dir)
    (self.dir / ".gitattributes").write_text("*.onnx filter=lfs\n")
    (self.dir / ".lfsconfig").write_text("[lfs]\n\tfetchexclude = big.onnx\n")
    oids = {}
    for name, size in (("a.onnx", 3_000_000), ("b.onnx", 1_000_000), ("big.onnx", 700_000_000)):
      oids[name] = hashlib.sha256(name.encode()).hexdigest()
      (self.dir / name).write_text(f"version https://git-lfs.github.com/spec/v1\noid sha256:{oids[name]}\nsize {size}\n")
    git("-c", "filter.lfs.required=false", "add", ".", cwd=self.dir)
    params = FakeParams()
    p = UpdateProgress(params, str(self.dir))
    assert sum(p._model_sizes()[0].values()) == 4_000_000  # without the excluded one
    with p.models():
      done = self.dir / ".git/lfs/objects" / oids["a.onnx"][:2] / oids["a.onnx"][2:4]
      done.mkdir(parents=True)
      (done / oids["a.onnx"]).touch()
      partial = self.dir / ".git/lfs/objects" / oids["b.onnx"][:2] / oids["b.onnx"][2:4] / f"{oids['b.onnx']}-tmp"
      partial.mkdir(parents=True)
      with (partial / "object").open("wb") as f:
        f.truncate(1_000_000)  # preallocated, nothing downloaded yet
      time.sleep(0.8)
    assert params.shown[-1] == "2/3 models 75%, 3 of 4 MB"
    with p.models():
      (partial.parent / oids["b.onnx"]).touch()
      time.sleep(0.8)
      (self.dir / "a.onnx").write_bytes(bytes(3_000_000))
      time.sleep(0.8)
    assert params.unpacked[-2:] == ["2/3 models 0%", "2/3 models 75%"]

  def test_system(self):
    manifest = self.dir / "agnos.json"
    manifest.write_text(json.dumps([{"name": "boot", "size": 10**9}, {"name": "system", "size": 4 * 10**9}]))
    params = FakeParams()
    with UpdateProgress(params, str(self.dir)).system(str(manifest)):
      print("Installing boot: 100", flush=True)
      print("Installing system: 50", flush=True)
      print("Installing unknown: 7")
    assert params.unpacked == ["", "3/3 system 0%", "3/3 system 20%, 1.0 of 5.0 GB", "3/3 system 60%, 3.0 of 5.0 GB"]

  def test_odd_manifests_do_not_matter(self):
    manifest = self.dir / "agnos.json"
    for size in (0, "big", None):
      manifest.write_text(json.dumps([{"name": "boot", "size": size}]))
      with UpdateProgress(FakeParams(), str(self.dir)).system(str(manifest)):
        print("Installing boot: 50")

  def test_system_download_counts_and_restores(self):
    from openpilot.common.hardware.comma import agnos

    class Response:
      headers = {"Content-Length": "4000000"}

      def iter_content(self, chunk_size):
        yield from (bytes(1_000_000),) * 2
        raise agnos.requests.exceptions.ConnectionError

    params, original, get = FakeParams(), agnos.StreamingDecompressor, agnos.requests.get
    agnos.requests.get = lambda *a, **k: Response()  # ty: ignore[invalid-assignment]
    self.addCleanup(lambda: setattr(agnos.requests, "get", get))
    with self.assertRaises(ValueError), UpdateProgress(params, str(self.dir)).system("/no/such/manifest"):
      download = agnos.StreamingDecompressor("url")
      assert [len(next(download.it)) for _ in range(2)] == [1_000_000] * 2
      with self.assertRaises(agnos.requests.exceptions.ConnectionError):  # the flasher retries on this
        next(download.it)
      raise ValueError
    assert params.shown[-1] == "3/3 system 2 of 4 MB"
    assert agnos.StreamingDecompressor is original

  def test_copy(self):
    source = self.dir / "a"
    (source / "sub").mkdir(parents=True)
    for i in range(50):
      (source / "sub" / f"f{i}").write_text(str(i))
    (source / "sub/f0").chmod(0o755)
    (source / "link").symlink_to("sub/f1")
    params = FakeParams()
    copy = UpdateProgress(params, str(self.dir)).copier(str(source))
    time.sleep(0.2)
    shutil.copytree(source, self.dir / "b", symlinks=True, copy_function=copy)
    shutil.copytree(source, self.dir / "c", symlinks=True)
    assert subprocess.run(["diff", "-r", "--no-dereference", self.dir / "b", self.dir / "c"], check=False).returncode == 0
    assert (self.dir / "b/sub/f0").stat().st_mode == (self.dir / "c/sub/f0").stat().st_mode
    assert params.unpacked[-1] == "preparing install 100%"
