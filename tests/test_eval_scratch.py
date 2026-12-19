import os
import sys
from pathlib import Path

import pytest

from video_report_agent.report_eval.scratch import main, scratch_env


@pytest.mark.parametrize("code", [0, 7])
def test_eval_scratch_lifetime(tmp_path, monkeypatch, code):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".local/evals"
    root.mkdir(parents=True)
    frozen = root / "source.mp4"
    frozen.write_bytes(b"keep")
    command = """
import os, tempfile, sys
from pathlib import Path
d = Path(os.environ['VREPORT_EVAL_TMP'])
assert d == Path(tempfile.gettempdir())
(d / 'source.mp4').write_bytes(b'temp')
Path('.local/evals/result.txt').write_text(str(d))
sys.exit(int(sys.argv[1]))
"""
    assert main(["--", sys.executable, "-c", command, str(code)]) == code
    assert not Path((root / "result.txt").read_text()).exists()
    assert frozen.read_bytes() == b"keep"


def test_parallel_scratch_and_links(tmp_path):
    keep = tmp_path / "keep"
    keep.write_text("safe")
    old = os.getenv("VREPORT_EVAL_TMP")
    with scratch_env(tmp_path) as a:
        one = Path(a["VREPORT_EVAL_TMP"])
        with pytest.raises(RuntimeError), scratch_env(tmp_path) as b:
            two = Path(b["VREPORT_EVAL_TMP"])
            assert two != one
            (two / "link").symlink_to(keep)
            raise RuntimeError
        assert one.exists() and not two.exists()
    assert keep.read_text() == "safe" and os.getenv("VREPORT_EVAL_TMP") == old


def test_linked_eval_root_is_rejected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".local").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(SystemExit):
        main(["--", sys.executable, "-c", "pass"])
