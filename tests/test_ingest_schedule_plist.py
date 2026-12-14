"""Weekday calendars written by the Mac ingest LaunchAgent installer."""

from __future__ import annotations

import plistlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INGEST_SCRIPT = ROOT / "scripts" / "install_ingest_schedule_mac.sh"

_HEREDOC = re.compile(
    r'cat > "\$PLIST(?:_AFTER)?_PATH" <<EOF\n(.*?)\nEOF',
    re.DOTALL,
)

_SUBST = (
    ("${PLIST_AFTER}", "com.investment-agent.ingest.afterclose"),
    ("${PLIST_LABEL}", "com.investment-agent.ingest"),
    ("${SCHEDULE_SCRIPT}", "/tmp/repo/scripts/run_ingest_scheduled_mac.sh"),
    ("${LOG_DIR}", "/tmp/logs"),
    ("${ROOT}", "/tmp/repo"),
)


def _render(xml: str) -> dict:
    for token, value in _SUBST:
        xml = xml.replace(token, value)
    return plistlib.loads(xml.encode("utf-8"))


def _generated_plists() -> list[dict]:
    text = INGEST_SCRIPT.read_text(encoding="utf-8")
    blocks = _HEREDOC.findall(text)
    assert len(blocks) == 2, "expected morning and afterclose plist templates"
    return [_render(block) for block in blocks]


def _assert_weekdays(interval: object, *, hour: int, minute: int) -> None:
    assert isinstance(interval, list)
    assert len(interval) == 5
    weekdays: list[int] = []
    for entry in interval:
        assert isinstance(entry, dict)
        assert set(entry) == {"Weekday", "Hour", "Minute"}
        assert entry["Hour"] == hour
        assert entry["Minute"] == minute
        weekdays.append(entry["Weekday"])
    assert weekdays == [1, 2, 3, 4, 5]


def test_install_script_syntax() -> None:
    proc = subprocess.run(
        ["bash", "-n", str(INGEST_SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_morning_and_afterclose_run_monday_through_friday() -> None:
    morning, after = _generated_plists()

    assert morning["Label"] == "com.investment-agent.ingest"
    assert morning["ProgramArguments"] == [
        "/bin/bash",
        "/tmp/repo/scripts/run_ingest_scheduled_mac.sh",
        "morning",
    ]
    assert morning["StandardOutPath"] == "/tmp/logs/ingest-morning.out.log"
    assert morning["StandardErrorPath"] == "/tmp/logs/ingest-morning.err.log"
    _assert_weekdays(morning["StartCalendarInterval"], hour=6, minute=30)

    assert after["Label"] == "com.investment-agent.ingest.afterclose"
    assert after["ProgramArguments"][-1] == "afterclose"
    assert after["StandardOutPath"] == "/tmp/logs/ingest-afterclose.out.log"
    assert after["StandardErrorPath"] == "/tmp/logs/ingest-afterclose.err.log"
    _assert_weekdays(after["StartCalendarInterval"], hour=16, minute=30)
