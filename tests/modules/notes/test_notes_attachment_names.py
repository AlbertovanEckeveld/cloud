"""What an attachment is and what it may be called (N5a): no I/O."""

import secrets

import pytest

from cloud.modules.notes import attachments, screen

PNG = b"\x89PNG\r\n\x1a\n" + secrets.token_bytes(500)
JPEG = b"\xff\xd8\xff\xe0" + secrets.token_bytes(500)
GIF = b"GIF89a" + secrets.token_bytes(500)
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + secrets.token_bytes(500)
HTML = b"<html><script>alert(1)</script></html>"


# --- what a file is, and what it is called -----------------------------------------


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (GIF, "image/gif"),
        (b"GIF87a" + b"x" * 10, "image/gif"),
        (WEBP, "image/webp"),
        (HTML, "application/octet-stream"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "application/octet-stream"),
        (b"%PDF-1.7", "application/octet-stream"),
        (b"RIFF\x10\x00\x00\x00WAVEfmt ", "application/octet-stream"),
        (b"", "application/octet-stream"),
    ],
)
def test_the_type_comes_from_the_first_bytes(data: bytes, kind: str) -> None:
    assert attachments.content_type(data[: attachments.SNIFF_BYTES]) == kind


@pytest.mark.parametrize(
    ("written", "cleaned"),
    [
        ("schets.png", "schets.png"),
        ("  schets.png  ", "schets.png"),
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\a\\plan.pdf", "plan.pdf"),
        ("a[b]#c^d|e.png", "a-b--c-d-e.png"),
        ("tab\there\x00.txt", "tabhere.txt"),
        ("foto\u202egnp.exe", "fotognp.exe"),  # no right-to-left override
        ("", None),
        ("   ", None),
        ("../", None),
    ],
)
def test_a_name_is_cleaned(written: str, cleaned: str | None) -> None:
    assert attachments.clean_name(written) == cleaned


def test_a_long_name_keeps_its_extension() -> None:
    cleaned = attachments.clean_name("x" * 300 + ".png")

    assert cleaned is not None
    assert len(cleaned) == attachments.MAX_NAME_LENGTH and cleaned.endswith(".png")


@pytest.mark.parametrize(
    ("name", "number", "result"),
    [
        ("schets.png", 2, "schets (2).png"),
        ("README", 3, "README (3)"),
        (".env", 2, ".env (2)"),
        ("x" * 196 + ".png", 2, "x" * 192 + " (2).png"),
    ],
)
def test_a_taken_name_gets_a_number(name: str, number: int, result: str) -> None:
    assert attachments.numbered(name, number) == result


@pytest.mark.parametrize(
    ("size", "text"),
    [(0, "0 B"), (999, "999 B"), (3400, "3,4 kB"), (12_000_000, "12,0 MB")],
)
def test_a_size_reads_as_people_write_it(size: int, text: str) -> None:
    assert screen.size_text(size) == text
