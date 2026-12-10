"""Grammar and pre-session checks owned by parser.py and preflight.py.

`--confirm` and `--write` are only gates if they have to be typed in full, and
a `--params` typo is a purely local mistake that must never cost a session
open. Both are decided before anything reaches the network.
"""

from tgcli.cli import main


def test_confirm_must_be_spelled_in_full(config_env, capsys):
    assert main(["accounts", "remove", "main", "--c", "--json"]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "unrecognized arguments: --c" in captured.err
