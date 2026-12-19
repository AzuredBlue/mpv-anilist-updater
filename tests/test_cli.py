import json
import os
import sys

from anilist_updater import cli


def test_a_path_that_is_not_utf8_still_gets_an_answer(monkeypatch, capfdbinary):
    request = json.dumps({"action": "info", "path": "/anime/@/Show - 05.mkv"}).encode().replace(b"@", b"\xe9t\xe9")
    paths = []
    monkeypatch.setattr(sys, "argv", ["anilistUpdater.py", os.fsdecode(request)])
    monkeypatch.setattr(cli, "handle", lambda r: paths.append(r["path"]) or {"message": r["path"]})
    cli.main()
    assert json.loads(capfdbinary.readouterr().out)["message"] == paths[0] == "/anime/\ufffdt\ufffd/Show - 05.mkv"
