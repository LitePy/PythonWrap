from __future__ import annotations

from pathlib import Path

import pytest
import tomllib

from python_wrap import genai, logs
from python_wrap.doctor import init_policies_toml, main
from python_wrap.policies import PolicyRegistry

ACTION = Path(__file__).resolve().parent.parent / ".github/actions/doctor/action.yml"


def test_structlog_processor_context_no_clobber_redact() -> None:
    proc = logs.structlog_processor()
    with logs.log_context(user="u1", trace="t"):
        out = proc(None, "info", {"event": "x", "trace": "mine", "password": "p"})
    assert out["user"] == "u1"
    assert out["trace"] == "mine"
    assert out["password"] == "***"
    assert "run_id" not in out


def test_structlog_no_redact_and_run_id() -> None:
    proc = logs.structlog_processor(redact=False)
    with genai.context(run_id="r1"):
        out = proc(None, "info", {"token": "t"})
    assert out["run_id"] == "r1"
    assert out["token"] == "t"
    with genai.context(run_id="r1"):
        assert "run_id" not in logs.structlog_processor(include_run_id=False)(None, "i", {})


def test_loguru_patcher() -> None:
    patch = logs.loguru_patcher()
    record: dict[str, object] = {"extra": {"api_key": "k"}}
    with logs.log_context(user="u2"), genai.context(run_id="r2"):
        patch(record)  # type: ignore[arg-type]
    assert record["extra"] == {"api_key": "***", "user": "u2", "run_id": "r2"}
    bare: dict[str, object] = {}
    patch(bare)  # type: ignore[arg-type]
    assert bare == {"extra": {}}


@pytest.mark.parametrize("profile", ["web", "fastapi", "celery", "llm", "all"])
def test_init_policies_toml_loads(profile: str, tmp_path: Path) -> None:
    text = init_policies_toml(profile)
    assert tomllib.loads(text)["tool"]["python-wrap"]["policies"]
    path = tmp_path / "pyproject.toml"
    path.write_text(text)
    assert PolicyRegistry().load_from_toml(path)


def test_init_unknown_profile() -> None:
    with pytest.raises(ValueError):
        init_policies_toml("nope")


def test_doctor_init_cli(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--init", "web"]) == 0
    assert capsys.readouterr().out == init_policies_toml("web")
    assert main(["--init"]) == 0


def test_action_yml() -> None:
    text = ACTION.read_text()
    for key in (
        "targets:",
        "format:",
        "multiprocess:",
        "python-version:",
        "sarif-file:",
        "upload-sarif:",
        "github/codeql-action/upload-sarif@v3",
        "python_wrap doctor",
    ):
        assert key in text
