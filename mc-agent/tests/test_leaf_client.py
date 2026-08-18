import sys
import textwrap
from pathlib import Path

import pytest

from mc_agent.leaf_client import LeafClient, LeafTimeoutError, LeafError

FAKE_LEAF = textwrap.dedent("""
    import sys, json
    for line in sys.stdin:
        msg = json.loads(line)
        if msg["method"] == "slow":
            import time; time.sleep(5)
        if msg["method"] == "boom":
            raise SystemExit(1)
        print(json.dumps({"id": msg["id"], "result": {"echo": msg["params"]}}), flush=True)
""")

@pytest.fixture
def fake_leaf_dir(tmp_path):
    script = tmp_path / "index.py"
    script.write_text(FAKE_LEAF)
    return tmp_path, script

def test_call_returns_result(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    result = client.call("echo", {"x": 1}, timeout=5)
    assert result == {"echo": {"x": 1}}
    client.stop()

def test_call_times_out(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafTimeoutError):
        client.call("slow", {}, timeout=1)
    client.stop()

def test_crash_raises_leaf_error_and_respawns(fake_leaf_dir):
    leaf_dir, script = fake_leaf_dir
    client = LeafClient(leaf_dir, command=[sys.executable, str(script)])
    client.start()
    with pytest.raises(LeafError):
        client.call("boom", {}, timeout=5)
    # after a crash, the client should respawn transparently on the next call
    result = client.call("echo", {"y": 2}, timeout=5)
    assert result == {"echo": {"y": 2}}
    client.stop()
