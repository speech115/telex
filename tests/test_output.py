import json

import pytest

from tgcli import output


def test_emit_json_escapes_del_and_c1_but_keeps_the_data(capsys):
    hostile = "a\x7fb\x9b2Kc\x9d8;;x\x9cd"
    output.emit_json({"s": hostile, "ru": "привет"})
    out = capsys.readouterr().out
    assert not any(0x7F <= ord(ch) <= 0x9F for ch in out)
    assert "\\u009b" in out and "привет" in out
    assert json.loads(out) == {"s": hostile, "ru": "привет"}


def test_emit_json_writes_nothing_when_encoding_fails_late(capsys):
    data = {"first": "written?"}
    data["loop"] = data
    with pytest.raises(ValueError):
        output.emit_json(data)
    assert capsys.readouterr().out == ""


def test_emit_readable_is_the_json_document_indented_and_escaped(capsys):
    hostile = "a\x7fb\x9bc"
    output.emit_readable({"s": hostile, "ru": "привет"})
    out = capsys.readouterr().out
    assert out.startswith('{\n  "s"')
    assert "\x7f" not in out and "\x9b" not in out
    assert json.loads(out) == {"s": hostile, "ru": "привет"}


def test_note_masks_phones_and_strips_controls_while_keeping_newlines(capsys):
    output.note("warning for +79991234567: \x1b[31mboom\r\nline2")
    err = capsys.readouterr().err
    assert "+79991234567" not in err
    assert "\x1b" not in err
    assert "\r" not in err
    assert "boom\nline2\n" in err


def test_control_escaping_and_sanitization_cover_all_c0_c1_codepoints(capsys):
    all_bytes = "".join(chr(c) for c in range(0x00, 0x100))
    expected_sanitized = "".join(
        chr(c) for c in range(0x00, 0x100) if 0x20 <= c < 0x7F or c >= 0xA0
    )
    assert output.sanitize(all_bytes) == expected_sanitized

    output.note(all_bytes)
    expected_note = "".join(
        chr(c) for c in range(0x00, 0x100) if c == 0x0A or 0x20 <= c < 0x7F or c >= 0xA0
    )
    assert capsys.readouterr().err == expected_note + "\n"

    line = output._json_line({"s": all_bytes})
    assert not any(0x7F <= ord(ch) <= 0x9F for ch in line)
    for code in range(0x7F, 0xA0):
        assert f"\\u{code:04x}" in line
    assert json.loads(line) == {"s": all_bytes}

    ascii_bytes = "".join(chr(c) for c in range(0x00, 0x80))
    assert output.sanitize(ascii_bytes) == "".join(chr(c) for c in range(0x20, 0x7F))
    output.note(ascii_bytes)
    assert (
        capsys.readouterr().err
        == "".join(chr(c) for c in range(0x00, 0x80) if c == 0x0A or 0x20 <= c < 0x7F)
        + "\n"
    )
    ascii_line = output._json_line({"s": ascii_bytes})
    assert "\x7f" not in ascii_line and "\\u007f" in ascii_line
    assert json.loads(ascii_line) == {"s": ascii_bytes}
