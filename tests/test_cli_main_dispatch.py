"""Keep the CLI parser and its handler registry in sync."""

import pytest

from mozaiks_cli.main import _command_handlers, create_parser, gen_command, main


def test_every_top_level_command_has_one_handler():
    subparsers = next(action for action in create_parser()._actions if action.dest == "command")
    assert subparsers.choices.keys() == _command_handlers().keys()


@pytest.mark.parametrize(
    ("argv", "handler_name"),
    [(["gen"], "run_interactive"), (["gen", "app"], "run_interactive"), (["gen", "app", "-p", "Notes"], "run")],
)
def test_gen_dispatch_preserves_interactive_mode_and_exit_code(monkeypatch, argv, handler_name):
    calls = []

    def run(args):
        calls.append(args)
        return 7

    def unexpected(_):
        pytest.fail("The CLI called the wrong generation handler")

    monkeypatch.setattr(gen_command, "run_interactive", unexpected)
    monkeypatch.setattr(gen_command, "run", unexpected)
    monkeypatch.setattr(gen_command, handler_name, run)
    monkeypatch.setattr("sys.argv", ["mozaiks", *argv])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 7
    assert len(calls) == 1


def test_missing_command_prints_help_and_returns_failure(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["mozaiks"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert "usage: mozaiks" in capsys.readouterr().out


@pytest.mark.parametrize(("error", "status"), [(KeyboardInterrupt(), 130), (RuntimeError("test error"), 1)])
def test_handler_exceptions_keep_cli_exit_codes(monkeypatch, capsys, error, status):
    def fail(_):
        raise error

    monkeypatch.setattr("sys.argv", ["mozaiks", "gen"])
    monkeypatch.setattr(gen_command, "run_interactive", fail)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == status
    captured = capsys.readouterr()
    assert "Aborted." in captured.out if status == 130 else "Error: test error" in captured.err
