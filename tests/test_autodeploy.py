import subprocess

import pytest

from sitefloor import autodeploy, update


def test_rebuild_steps():
    rs = autodeploy.rebuild_steps
    assert rs(None) == ["names", "stats", "export"]  # 不知道上次部署哪個 commit：重建便宜的那幾步
    assert rs([]) == []
    assert rs(["app/static/index.html", "README.md"]) == []  # 只改網頁：直接部署
    assert rs(["sitefloor/stats.py"]) == ["stats", "export"]
    assert rs(["sitefloor/risk.py"]) == ["risk", "stats", "export"]
    assert rs(["curated/building_names.csv"]) == ["names", "export"]
    got = rs(["curated/floor_corrections.csv", "curated/building_names.csv"])
    assert got[0] == "curated" and "osm" in got and "names" not in got and got[-1] == "export"  # osm 會一起建名稱表
    assert "smoke" not in got  # deploy.sh 會跑部署前檢查
    assert rs(["sitefloor/osm.py"]) == []  # 其他建庫程式：等每週更新重建
    assert rs(["sitefloor/road_pts.py"]) == ["road_pts", "export"]  # 路段概略位置：便宜，直接重建


def _setup(monkeypatch, tmp_path, now="c2", files=None):
    monkeypatch.setattr(autodeploy, "STATE", tmp_path / "deployed.json")
    monkeypatch.setattr(autodeploy, "LOCK", tmp_path / "pipeline.lock")
    monkeypatch.setattr(autodeploy, "SERVE_DIR", tmp_path)
    monkeypatch.setattr(autodeploy, "pull", lambda argv: None)
    monkeypatch.setattr(autodeploy, "head", lambda: now)
    monkeypatch.setattr(autodeploy, "changed_files", lambda old, new: files if old else None)
    monkeypatch.setattr(autodeploy, "subjects", lambda old, new: [f"{new} 改了東西"])
    monkeypatch.setattr(autodeploy, "commit_age", lambda rev: autodeploy.QUIET_S + 1)
    calls = {"steps": [], "deploys": 0, "notes": []}
    monkeypatch.setattr(update, "run_step", lambda s, log, counties=None: calls["steps"].append(s))
    monkeypatch.setattr(update, "notify", lambda title, msg, priority=3: calls["notes"].append(title))
    return calls


def test_deploys_new_commit_once(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, files=["sitefloor/stats.py"])
    autodeploy.save_state(commit="c1")

    def ok():
        calls["deploys"] += 1
        return True, "部署前檢查：通過"

    monkeypatch.setattr(autodeploy, "deploy", ok)
    assert autodeploy.main([]) == 0
    assert calls["steps"] == ["stats", "export"] and calls["deploys"] == 1
    assert autodeploy.load_state()["commit"] == "c2" and calls["notes"] == ["建物查詢平台：已部署"]
    assert autodeploy.main([]) == 0 and calls["deploys"] == 1  # 同一個 commit 不再部署
    assert autodeploy.main(["--force"]) == 0 and calls["deploys"] == 2


def test_failed_deploy_notifies_once(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, files=["app/static/index.html"])
    autodeploy.save_state(commit="c1")
    monkeypatch.setattr(autodeploy, "deploy", lambda: (False, "部署前檢查：失敗"))
    assert autodeploy.main([]) == 1
    st = autodeploy.load_state()
    assert st["commit"] == "c1" and st["failed"] == "c2"
    assert autodeploy.main([]) == 0  # 同一個失敗的 commit 不重試、不重複通知
    assert calls["notes"] == ["建物查詢平台：自動部署失敗"] and calls["steps"] == []


def test_skips_when_locked(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(autodeploy, "deploy", lambda: (True, ""))
    with autodeploy.pipeline_lock(wait=False) as got:
        assert got
        assert autodeploy.main([]) == 0  # 每週更新正在跑：略過
    assert calls["notes"] == []


def test_blocked_pull_notifies_once(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(autodeploy, "pull", lambda argv: "這台電腦的程式有未 commit 的修改")
    assert autodeploy.main([]) == 1
    assert autodeploy.main([]) == 1
    assert calls["notes"] == ["建物查詢平台：無法自動部署"]


def test_waits_for_quiet_period(monkeypatch, tmp_path):
    calls = _setup(monkeypatch, tmp_path, files=["app/static/index.html"])
    autodeploy.save_state(commit="c1")
    monkeypatch.setattr(autodeploy, "commit_age", lambda rev: 60)  # 剛 push

    def ok():
        calls["deploys"] += 1
        return True, ""

    monkeypatch.setattr(autodeploy, "deploy", ok)
    assert autodeploy.main([]) == 0
    assert calls["deploys"] == 0 and not calls["notes"]  # 先不部署，也不通知
    assert autodeploy.main(["--force"]) == 0
    assert calls["deploys"] == 1  # --force 不等


def _repos(tmp_path, monkeypatch):
    """GitHub（bare repo）與這台電腦的 clone；回傳 (遠端路徑, clone 路徑, 跑 git 的函式)。"""
    def g(cwd, *a):
        return subprocess.run(["git", *a], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()

    remote, work = tmp_path / "remote.git", tmp_path / "work"
    g(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    g(tmp_path, "clone", "-q", str(remote), str(work))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        g(work, "config", k, v)
    (work / "a.txt").write_text("1")
    g(work, "add", "a.txt")
    g(work, "commit", "-q", "-m", "c1")
    g(work, "push", "-q", "origin", "main")
    monkeypatch.setattr(autodeploy, "ROOT", work)
    monkeypatch.chdir(tmp_path)  # pull() 會 chdir 到 ROOT；測試結束時還原工作目錄
    monkeypatch.setattr(autodeploy.shutil, "which", lambda _: None)

    def execv(*a):
        raise SystemExit("execv")  # 有新程式時會重新執行自己

    monkeypatch.setattr(autodeploy.os, "execv", execv)
    return remote, work, g


def test_pull_reports_unreachable_remote(tmp_path, monkeypatch):
    remote, _, _ = _repos(tmp_path, monkeypatch)
    remote.rename(tmp_path / "gone.git")  # 等同網路斷線、金鑰失效
    got = autodeploy.pull([])
    assert got and got.startswith("git pull 失敗")


def test_pull_aligns_rewritten_history(tmp_path, monkeypatch):
    remote, work, g = _repos(tmp_path, monkeypatch)
    other = tmp_path / "other"
    g(tmp_path, "clone", "-q", str(remote), str(other))
    g(other, "-c", "user.email=new@t", "-c", "user.name=t", "commit", "-q", "--amend", "--no-edit", "--reset-author")
    g(other, "push", "-q", "-f", "origin", "main")  # 改作者、內容相同
    with pytest.raises(SystemExit, match="execv"):
        autodeploy.pull([])
    assert g(work, "rev-parse", "HEAD") == g(other, "rev-parse", "HEAD")


def test_idle_run_does_not_write_state(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    autodeploy.save_state(commit="c2", blocked="之前的問題")
    assert autodeploy.main([]) == 0 and autodeploy.load_state().get("blocked") is None  # 問題解決：清掉
    before = autodeploy.STATE.stat().st_mtime_ns
    assert autodeploy.main([]) == 0
    assert autodeploy.STATE.stat().st_mtime_ns == before  # 沒有新 commit：不寫檔


def test_permit_tables_rebuild_permits():
    from sitefloor.autodeploy import rebuild_steps
    for f in ("curated/landmark_permits.csv", "curated/door_permits.csv", "sitefloor/permits.py", "sitefloor/permit_split.py"):
        steps = rebuild_steps([f])
        assert steps.index("permits") < steps.index("osm") < steps.index("export")


def test_deploy_script_runs_tests_first():
    """部署腳本先跑測試，再做部署前檢查，最後才部署；任何一步失敗就停。"""
    sh = (autodeploy.ROOT / "scripts" / "deploy.sh").read_text()
    cmds = [line for line in sh.splitlines() if line.strip() and not line.startswith("#")]
    at = [next((i for i, line in enumerate(cmds) if k in line), -1) for k in ("set -e", "pytest", "sitefloor.smoke", "deploy --prod")]
    assert -1 not in at and at == sorted(at)


def test_deploy_summary_shows_failed_tests():
    """測試沒過時，推播內容要看得到是哪個測試。"""
    out = ["....F", "E  assert 1 == 2", "FAILED tests/test_x.py::test_y - boom", "1 failed, 9 passed in 1s"]
    assert "test_x.py::test_y" in autodeploy.summary(out) and "assert" not in autodeploy.summary(out)


def test_deploy_summary_shows_where_a_test_hung():
    """測試卡住時 faulthandler 會列出每個執行緒的幾十行呼叫紀錄：只留專案自己的檔案，看得出卡在哪個測試。"""
    lib = ['  File "/x/.venv/lib/python3.12/site-packages/pluggy/_manager.py", line 183 in _hookexec'] * 30
    other = ["Thread 0x1 (most recent call first):", *['  File "/py/lib/python3.12/threading.py", line 1012 in run'] * 15]
    out = ["....", "Timeout (0:02:00)!", *other, "Thread 0x2 (most recent call first):",
           '  File "/py/lib/python3.12/subprocess.py", line 550 in run',
           '  File "/x/tests/test_smoke.py", line 13 in test_parquet_smoke', *lib]
    got = autodeploy.summary(out)
    assert got.startswith("Timeout") and "test_smoke.py" in got and "pluggy" not in got and "threading" not in got


def test_failed_deploy_keeps_full_output(monkeypatch, capsys):
    """推播只放摘要；失敗時完整輸出要留在排程的紀錄檔。"""
    monkeypatch.setattr(autodeploy.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "第一行\nFAILED t.py::x", "細節"))
    ok, tail = autodeploy.deploy()
    printed = capsys.readouterr().out
    assert not ok and tail == "FAILED t.py::x" and "第一行" in printed and "細節" in printed
