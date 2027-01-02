"""Timers, services and cron jobs that use a folder (units.py), and what
archiving the folder says about them."""
from __future__ import annotations

from ccpipe import archive, units


def test_paths_in_a_unit_file(monkeypatch):
    monkeypatch.setenv("HOME", "/home/me")
    text = ("ExecStart=/usr/bin/env %h/Projects/a/tool.sh --days 3\nWorkingDirectory=~/Projects/b/\n"
            "Environment=\"PATH=$HOME/bin:/usr/bin\"\nExecStart=-/opt/x --url=https://host/path --in=/srv/data\n")
    assert units.paths_in(text) == {"/usr/bin/env", "/home/me/Projects/a/tool.sh", "/home/me/Projects/b",
                                    "/home/me/bin", "/usr/bin", "/opt/x", "/srv/data"}


def _fake(monkeypatch, tmp_path, state):
    home = tmp_path / "home"
    conf = home / ".config" / "systemd" / "user"
    conf.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(units, "_dirs", lambda: [("user", conf)])
    monkeypatch.setattr(units, "_cron", lambda: [])
    monkeypatch.setattr(units, "show", lambda scope, names, *p: {n: state[n] for n in names if n in state})
    return home, conf


def test_only_units_that_will_run_count(monkeypatch, tmp_path):
    home, conf = _fake(monkeypatch, tmp_path, {
        "gc.service": {"ActiveState": "failed", "UnitFileState": "static", "TriggeredBy": "gc.timer"},
        "gc.timer": {"ActiveState": "active", "UnitFileState": "enabled"},
        "old.service": {"ActiveState": "inactive", "UnitFileState": "disabled"},
        "web.service": {"ActiveState": "active", "SubState": "running", "UnitFileState": "enabled"}})
    proj = home / "proj"
    (proj / "deploy").mkdir(parents=True)
    for n in ("gc", "old"):
        (conf / f"{n}.service").write_text("[Service]\nExecStart=%h/proj/gc.sh\n# /home/commented/out\n")
    (conf / "gc.timer").write_text("[Timer]\nOnCalendar=daily\n")
    (proj / "deploy" / "web.service").write_text("[Service]\nExecStart=/usr/bin/web\n")
    (conf / "web.service").symlink_to(proj / "deploy" / "web.service")
    found = {u.name: u for u in units.look()}
    assert set(found) == {"gc.service", "web.service"}
    assert found["gc.service"].uses(str(proj)) == str(proj / "gc.sh")
    assert found["gc.service"].uses(str(home / "pro")) is None
    assert found["web.service"].uses(str(proj)) == str(proj / "deploy" / "web.service")      # the file is a link into it


def test_archiving_warns_about_a_timer_and_stops_for_a_running_service():
    timer = units.Unit("gc.service", "user", {"/p/tools/gc.sh"}, "Nightly clean-up", triggers=["gc.timer"])
    service = units.Unit("web.service", "system", {"/p"}, running=True, enabled=True)
    cron = units.Unit("5 4 * * * /p/x.sh", "cron", {"/p/x.sh"}, enabled=True)
    found = archive._busy_all("/p", archive._Snapshot([], [], [], 0.0, [timer, service, cron]))
    assert [(x.code, x.level) for x in found] == [("timer", "note"), ("service", "block"), ("timer", "note")]
    assert found[0].command == "systemctl --user disable --now gc.timer" and "tools/gc.sh" in found[0].detail
    assert found[1].command == "sudo systemctl disable --now web.service"
    assert archive._busy_all("/q", archive._Snapshot([], [], [], 0.0, [timer, service, cron])) == []
