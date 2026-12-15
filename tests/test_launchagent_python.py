"""LaunchAgent shell jobs must not call bare python3.

launchd's PATH resolves `python3` to macOS /usr/bin/python3 (3.8 on Bob's Mac),
which cannot import zoneinfo. The jobs below are the shell scripts named in
ProgramArguments of scripts/install_*_mac.sh, plus the shell scripts those
jobs exec. They source scripts/_resolve_python_env.sh and run Python as $PY.

Paper worker, execution worker, and the dashboard are not shell scripts.
Their plists run ${PYTHON} from scripts/resolve_python.sh.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"

# Direct LaunchAgent programs (ProgramArguments → a shell script).
LAUNCHAGENT_SH = (
    "scripts/run_ingest_scheduled_mac.sh",
    "scripts/run_intraday_rhythm_mac.sh",
    "scripts/run_morning_health_mac.sh",
    "scripts/run_quote_refresh_mac.sh",
)

# Shell scripts those jobs exec. Not launchd programs themselves.
LAUNCHAGENT_CHILD_SH = (
    "scripts/run_ingest_mac.sh",
    "scripts/run_morning_prep_mac.sh",
)

# Plists that exec Python directly. The interpreter is resolved at install time.
LAUNCHAGENT_PYTHON_INSTALLERS = (
    "scripts/install_paper_worker_mac.sh",
    "scripts/install_execution_worker_mac.sh",
    "scripts/install_dashboard_service_mac.sh",
)

_BARE_PYTHON = re.compile(r"^python3?(?:\.\d+)?$")
_ASSIGN_SH = re.compile(
    r'^([A-Za-z_][A-Za-z0-9_]*)="\$ROOT/(scripts/[^"]+\.sh)"',
    re.M,
)
_PROGRAM_ARGS = re.compile(
    r"<key>ProgramArguments</key>\s*<array>(.*?)</array>",
    re.S,
)
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_HEREDOC = re.compile(r"<<-?\s*['\"]?(\w+)['\"]?")


def _strip_shell(text: str) -> list[str]:
    """Drop comments and heredoc bodies so Python source is not scanned."""
    kept: list[str] = []
    heredoc_end: str | None = None
    for line in text.splitlines():
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        code = _strip_trailing_comment(line)
        match = _HEREDOC.search(code)
        if match and "<<" in code:
            heredoc_end = match.group(1)
        kept.append(code)
    return kept


def _strip_trailing_comment(line: str) -> str:
    in_single = False
    in_double = False
    for index, char in enumerate(line):
        if char == "'" and not in_double:
            in_single = not in_single
        elif char == '"' and not in_single:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            return line[:index]
    return line


def _split_commands(line: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    index = 0
    while index < len(line):
        char = line[index]
        if char == "'" and not in_double:
            in_single = not in_single
            buf.append(char)
        elif char == '"' and not in_single:
            in_double = not in_double
            buf.append(char)
        elif not in_single and not in_double and line.startswith(("&&", "||"), index):
            parts.append("".join(buf))
            buf = []
            index += 2
            continue
        elif not in_single and not in_double and char in ";|&\n":
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(char)
        index += 1
    parts.append("".join(buf))
    return [part.strip() for part in parts if part.strip()]


def _tokenize(command: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    for char in command:
        if char == "'" and not in_double:
            in_single = not in_single
            buf.append(char)
        elif char == '"' and not in_single:
            in_double = not in_double
            buf.append(char)
        elif char.isspace() and not in_single and not in_double:
            if buf:
                tokens.append("".join(buf))
                buf = []
        else:
            buf.append(char)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        return token[1:-1]
    return token


def _bare_python_tokens(line: str) -> list[str]:
    found: list[str] = []
    for command in _split_commands(line):
        tokens = _tokenize(command)
        words = [_unquote(token) for token in tokens]
        index = 0
        while index < len(words) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[index]):
            index += 1
        interesting = words[index:]
        for offset, word in enumerate(interesting):
            base = word.rsplit("/", 1)[-1]
            previous = interesting[offset - 1] if offset else ""
            launched = previous in {"env", "command", "exec"} or offset == 0
            if launched and (_BARE_PYTHON.fullmatch(base) or base in {"python", "python3"}):
                if ".venv/" in word:
                    continue
                found.append(word)
            elif word.endswith(".py") and offset == 0:
                found.append(word)
    return found


def _launchagent_shell_scripts_from_installers() -> set[str]:
    found: set[str] = set()
    for installer in sorted(SCRIPTS.glob("install_*_mac.sh")):
        text = installer.read_text(encoding="utf-8")
        assigned = {name: path for name, path in _ASSIGN_SH.findall(text)}
        for block in _PROGRAM_ARGS.findall(text):
            for var in _VAR.findall(block):
                path = assigned.get(var)
                if path:
                    found.add(path)
    return found


def _child_shell_scripts(parents: tuple[str, ...]) -> set[str]:
    found: set[str] = set()
    for relative in parents:
        text = (ROOT / relative).read_text(encoding="utf-8")
        for match in re.findall(r"\$ROOT/scripts/(run_[\w.-]+\.sh)", text):
            path = f"scripts/{match}"
            if path not in parents:
                found.add(path)
    return found


def test_installer_program_arguments_match_the_audited_shell_scripts():
    assert _launchagent_shell_scripts_from_installers() == set(LAUNCHAGENT_SH)


def test_launchagent_children_match_the_audited_list():
    assert _child_shell_scripts(LAUNCHAGENT_SH) == set(LAUNCHAGENT_CHILD_SH)


def test_launchagent_shell_scripts_use_the_resolved_interpreter():
    bare: list[str] = []
    missing_source: list[str] = []
    for relative in LAUNCHAGENT_SH + LAUNCHAGENT_CHILD_SH:
        text = (ROOT / relative).read_text(encoding="utf-8")
        if 'source "$ROOT/scripts/_resolve_python_env.sh"' not in text:
            missing_source.append(relative)
        for line in _strip_shell(text):
            for token in _bare_python_tokens(line):
                bare.append(f"{relative}: {token}: {line.strip()}")
    assert missing_source == []
    assert bare == []


def test_launchagent_shell_scripts_pass_bash_syntax_check():
    bash = shutil.which("bash")
    assert bash
    for relative in LAUNCHAGENT_SH + LAUNCHAGENT_CHILD_SH:
        subprocess.run(
            [bash, "-n", str(ROOT / relative)],
            check=True,
            cwd=ROOT,
        )


def test_afterclose_logs_screener_failure_and_still_runs_daily_close():
    text = (ROOT / "scripts/run_ingest_scheduled_mac.sh").read_text(encoding="utf-8")
    screener = text.index('"$PY" "$ROOT/scripts/run_period_screener.py"')
    close = text.index('"$PY" "$ROOT/scripts/run_daily_close.py"')
    assert screener < close
    between = text[screener:close]
    assert "exit " not in between
    assert "|| screener_rc=$?" in text[screener:screener + 220]
    assert "|| close_rc=$?" in text[close:close + 180]
    assert 'echo "ERROR: scheduled screener exited $screener_rc"' in text
    assert 'echo "ERROR: scheduled daily close exited $close_rc"' in text
    assert 'echo "ERROR: after-close ingest exited $ingest_rc"' in text
    assert 'echo "ERROR: morning ingest exited $morning_rc"' in text


def test_afterclose_runs_overnight_funnel_before_daily_close():
    """Funnel sits between the screener and the daily close.

    A non-zero funnel exit is logged and sets FAILED. It does not `exit`
    before the daily close, so a funnel failure cannot skip that step.
    """
    text = (ROOT / "scripts/run_ingest_scheduled_mac.sh").read_text(encoding="utf-8")
    screener = text.index("── scheduled screener after ingest ──")
    funnel = text.index("── scheduled overnight funnel ──")
    close = text.index("── scheduled daily close ──")
    assert screener < funnel < close
    command = (
        'PYTHONNOUSERSITE=1 "$PY" "$ROOT/scripts/run_overnight_funnel.py"'
        " --universe r1000 || funnel_rc=$?"
    )
    assert command in text
    command_at = text.index(command)
    assert funnel < command_at < close
    between = text[command_at:close]
    assert "exit " not in between
    assert "FAILED=1" in between
    assert 'echo "ERROR: scheduled overnight funnel exited $funnel_rc"' in between


def test_python_launchagents_use_the_resolver_not_bare_python():
    for relative in LAUNCHAGENT_PYTHON_INSTALLERS:
        text = (ROOT / relative).read_text(encoding="utf-8")
        assert 'scripts/resolve_python.sh' in text
        assert "<string>${PYTHON}</string>" in text
        for block in _PROGRAM_ARGS.findall(text):
            assert ">python3<" not in block
            assert ">python<" not in block
            assert ">python3" not in block
