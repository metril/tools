import importlib.machinery
import importlib.util
import pathlib
import subprocess
from unittest import mock

import pytest

P = pathlib.Path(__file__).resolve().parents[1] / "bin" / "rrun"
_l = importlib.machinery.SourceFileLoader("rrun", str(P))
rrun = importlib.util.module_from_spec(importlib.util.spec_from_loader("rrun", _l))
_l.exec_module(rrun)


def cp(rc=0, out=""):
    return subprocess.CompletedProcess([], rc, out, "")


def fake_probe(table):
    def run(cmd, **kw):
        h = cmd[cmd.index("cat /proc/loadavg; nproc") - 1]
        v = table[h]
        return cp(255) if v is None else cp(0, f"{v[0]} 0 0 1/2 3\n{v[1]}\n")
    return run


def test_probe_picks_lowest_load_per_core_and_skips_down():
    t = {"a": (2.0, 4), "b": (3.0, 16), "c": None}
    with mock.patch.object(rrun.subprocess, "run", fake_probe(t)):
        assert rrun.probe_all(["a", "b", "c"]) == [(3.0 / 16, "b"), (0.5, "a")]
        assert rrun.probe_all(["c"]) == []


def test_probe_timeout_is_unreachable():
    with mock.patch.object(rrun.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 1)):
        assert rrun.probe("x") is None


def test_remote_dir_stable_and_hashed():
    d = rrun.remote_dir("/home/u/proj")
    assert d == rrun.remote_dir("/home/u/proj")
    assert d.startswith("/work/proj-") and len(d.split("-")[-1]) == 8


def test_rsync_cmds():
    mk, rs = rrun.rsync_cmds("h", "/nonexistent/p", "/work/p-1")
    assert "mkdir -p /work/p-1" in mk[-1]
    assert "--delete" in rs and "--filter=:- .gitignore" in rs
    for e in (".venv", "node_modules", ".git"):
        assert f"--exclude={e}" in rs
    assert rs[-2:] == ["/nonexistent/p/", "h:/work/p-1/"]


def test_script_uv_and_plain():
    s = rrun.remote_script("/work/p", ["pytest", "-k", "a b"], True, True)
    assert s == "cd /work/p && { uv sync --all-extras --dev || echo 'rrun: uv sync failed, continuing' >&2; } && uv run pytest -k 'a b'"
    assert rrun.remote_script("/work/p", ["make", "x y"], False, True) == "cd /work/p && make 'x y'"
    assert "uv sync" not in rrun.remote_script("/w", ["pytest"], True, False)


def test_ssh_cmd_tty():
    assert "-t" in rrun.ssh_cmd("h", "echo", True)
    assert "-t" not in rrun.ssh_cmd("h", "echo", False)
    assert rrun.ssh_cmd("h", "echo 'a'", False)[-1] == "bash -lc 'echo '\"'\"'a'\"'\"''"


def test_shard_args():
    assert rrun.shard_cmd(["pytest", "-q"], 3, 2) == ["pytest", "-q", "--splits", "3", "--group", "2", "-n", "auto"]
    assert "auto" not in rrun.shard_cmd(["pytest", "-n", "2"], 2, 1)
    assert "auto" not in rrun.shard_cmd(["pytest", "-n2"], 2, 1)


def test_is_pytest():
    assert rrun.is_pytest(["pytest", "x"]) and rrun.is_pytest(["python", "-m", "pytest"])
    assert not rrun.is_pytest(["make"])


def run_main(argv, tmp_path, monkeypatch, runner):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("")
    monkeypatch.setattr(rrun, "project_root", lambda: str(tmp_path))
    with mock.patch.object(rrun.subprocess, "run", runner):
        return rrun.main(argv)


def test_dry_run_output(tmp_path, monkeypatch, capsys):
    rc = run_main(["--dry-run", "-H", "h1", "--", "pytest", "-x"], tmp_path, monkeypatch, mock.Mock())
    out = capsys.readouterr().out
    assert rc == 0 and "rsync" in out and "uv run pytest -x" in out and "h1" in out


def test_single_run_picks_host_and_passes_exit_code(tmp_path, monkeypatch):
    t = {"a": (4.0, 4), "b": (0.1, 4)}
    calls = []
    monkeypatch.setattr(rrun.subprocess, "call", lambda c: calls.append(c) or 7)
    base = fake_probe(t)

    def runner(cmd, **kw):
        return cp(0) if cmd[0] == "rsync" or "mkdir" in cmd[-1] else base(cmd, **kw)
    rc = run_main(["--hosts", "a,b", "--", "make", "test"], tmp_path, monkeypatch, runner)
    assert rc == 7 and "b" in calls[0] and "make test" in calls[0][-1]


def test_no_reachable_hosts(tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        run_main(["--hosts", "a", "--", "ls"], tmp_path, monkeypatch, fake_probe({"a": None}))


class FakeProc:
    def __init__(self, lines, rc):
        self.stdout, self._rc = iter(lines), rc

    def wait(self):
        return self._rc


def test_split_aggregates_exit_codes_and_summary(tmp_path, monkeypatch, capsys):
    t = {"a": (0, 4), "b": (0, 4)}
    base = fake_probe(t)
    monkeypatch.setattr(rrun.subprocess, "Popen", lambda argv, **kw: FakeProc(
        ["x\n", "== 5 passed in 1.0s ==\n"], 1 if "--group 2" in argv[-1] else 0))
    monkeypatch.setattr(rrun, "PROCS", [])

    def runner(cmd, **kw):
        return cp(0) if cmd[0] == "rsync" or "mkdir" in cmd[-1] else base(cmd, **kw)
    rc = run_main(["--hosts", "a,b", "--split", "--", "pytest"], tmp_path, monkeypatch, runner)
    out = capsys.readouterr().out
    assert rc == 1
    assert "[a] exit=0 == 5 passed in 1.0s ==" in out and "[b] exit=1" in out


def test_split_rejects_non_pytest(tmp_path, monkeypatch):
    with pytest.raises(SystemExit):
        run_main(["--split", "--dry-run", "--", "make"], tmp_path, monkeypatch, mock.Mock())


def test_split_dry_run_local(tmp_path, monkeypatch, capsys):
    rc = run_main(["--split", "--local", "--dry-run", "--hosts", "a,b", "--", "pytest"], tmp_path, monkeypatch, mock.Mock())
    out = capsys.readouterr().out
    assert rc == 0 and "--splits 3 --group 3" in out and "pytest-split" in out


def test_script_subdir_env_hook():
    s = rrun.remote_script("/work/p", ["pytest"], True, True, rel="api", env=["A=b c"], hook=True)
    assert s.startswith("cd /work/p && export RRUN_ENV_FILE=")
    assert s.index("bash .rrun.sh") < s.index("cd /work/p/api") < s.index("export A='b c'") < s.index("uv sync")
    assert ". \"$RRUN_ENV_FILE\"" in s


def test_find_pyproject_walks_up(tmp_path):
    (tmp_path / "pyproject.toml").write_text("")
    (tmp_path / "a" / "b").mkdir(parents=True)
    assert rrun.find_pyproject(tmp_path / "a" / "b", tmp_path)
    assert not rrun.find_pyproject(tmp_path / "a" / "b", tmp_path / "a")


def test_main_subdir_env_hook_dry_run(tmp_path, monkeypatch, capsys):
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "pyproject.toml").write_text("")
    (tmp_path / ".rrun.sh").write_text("true")
    monkeypatch.chdir(tmp_path / "api")
    monkeypatch.setattr(rrun, "project_root", lambda: str(tmp_path))
    rc = rrun.main(["--dry-run", "-H", "h", "-e", "X=1", "--", "pytest"])
    out = capsys.readouterr().out
    assert rc == 0 and "/api" in out and "export X=1" in out and ".rrun.sh" in out and "uv sync" in out


def test_split_local_setup_flag(tmp_path, monkeypatch, capsys):
    (tmp_path / ".rrun.sh").write_text("true")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(rrun, "project_root", lambda: str(tmp_path))
    rrun.main(["--split", "--local", "--dry-run", "--hosts", "a", "--", "pytest"])
    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("+ bash -c")]
    assert lines and ".rrun.sh" not in lines[0]
    rrun.main(["--split", "--local", "--local-setup", "--dry-run", "--hosts", "a", "--", "pytest"])
    assert ".rrun.sh" in [l for l in capsys.readouterr().out.splitlines() if l.startswith("+ bash -c")][0]
