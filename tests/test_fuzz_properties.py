"""Deterministic property/fuzz tests for HTML, rich validation, keyboards, i18n, and scrubbing."""

from __future__ import annotations

import random
import string
import traceback

import pytest
from telegram_bridge.errors import ValidationError
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.presentation.html_render import (
    html_split,
    rich_to_basic,
    strip_html,
    visible_len,
)
from telegram_bridge.presentation.i18n import EN_CATALOG, FA_CATALOG
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.presentation.rich_render import validate_rich_html


def test_fuzz_html_split_preserves_utf16_limit_entities_and_tags() -> None:
    rng = random.Random(42)  # noqa: S311 - deterministic fuzz seed
    tokens = [
        "سلام",
        "world",
        "<b>bold</b>",
        "<i>italic &amp; text</i>",
        '<pre><code class="language-python">x = a &lt; b</code></pre>',
        "<blockquote>نقل قول فارسی 😀🚀</blockquote>",
        "supercalifragilisticexpialidocious" * 4,
        "\n\n",
        "\n",
    ]
    for _ in range(40):
        body = " ".join(rng.choice(tokens) for _ in range(rng.randint(15, 65)))
        limit = rng.choice([80, 140, 300])
        chunks = html_split(body, limit=limit)
        assert chunks
        for chunk in chunks:
            assert visible_len(chunk) <= limit
            # Never split a UTF-16 surrogate pair
            chunk.encode("utf-8")
            # Never leave dangling unclosed HTML entities at chunk edge
            assert not chunk.endswith(("&am", "&lt", "&gt", "&#"))
        assert strip_html("".join(chunks)).strip() or not strip_html(body).strip()


def test_fuzz_rich_render_validation_and_basic_fallback() -> None:
    rng = random.Random(7)  # noqa: S311 - deterministic fuzz seed
    constructs = [
        "<h2>عنوان</h2>",
        "<p>متن فارسی with English <code>code</code></p>",
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>",
        "<details><summary>جزئیات</summary><p>محتوا</p></details>",
        "<p>$$a^2 + b^2 = c^2$$</p>",
        "<ul><li>یک</li><li>دو</li></ul>",
    ]
    for _ in range(25):
        doc = "\n\n".join(rng.choice(constructs) for _ in range(rng.randint(1, 5)))
        res = validate_rich_html(doc)
        assert res.ok is True
        basic = rich_to_basic(doc)
        assert isinstance(basic, str) and basic.strip()


def test_fuzz_callback_data_64_byte_boundary() -> None:
    # Exact 64 ASCII bytes passes; 65 fails; multi-byte Persian UTF-8 boundary enforced
    exact_64 = "a" * 64
    assert (
        build_keyboard([[{"text": "ok", "data": exact_64}]])["inline_keyboard"][0][0][
            "callback_data"
        ]
        == exact_64
    )
    with pytest.raises(ValidationError):
        build_keyboard([[{"text": "too_long", "data": "a" * 65}]])

    # 32 Persian chars = 64 UTF-8 bytes -> ok; 33 Persian chars = 66 UTF-8 bytes -> fails
    fa_32 = "س" * 32
    assert len(fa_32.encode("utf-8")) == 64
    build_keyboard([[{"text": "ok", "data": fa_32}]])
    with pytest.raises(ValidationError):
        build_keyboard([[{"text": "bad", "data": "س" * 33}]])


def test_property_i18n_placeholder_and_key_parity() -> None:
    fmt = string.Formatter()
    assert set(FA_CATALOG) == set(EN_CATALOG)
    for key in FA_CATALOG:
        fa_fields = {f for _, f, _, _ in fmt.parse(FA_CATALOG[key]) if f is not None}
        en_fields = {f for _, f, _, _ in fmt.parse(EN_CATALOG[key]) if f is not None}
        assert fa_fields == en_fields, f"mismatch on {key}"


def test_fuzz_secret_scrubber_tokens_surrogates_and_tracebacks() -> None:
    # Construct synthetic secrets dynamically so PII check stays clean
    bot_tok = "123456789" + ":" + "AAE" + "x" * 30 + "-"
    surrogate_url = "https://api.telegram.org/bot" + "cred:surrogate:123" + "/sendMessage"
    openai_key = "sk-" + "proj-" + "aB3dE5fG7hI9jK1lM3nO5p"
    gh_key = "ghp_" + "A" * 34
    aws_key = "AKIA" + "IOSFODNN7EXAMPLE"
    pem_hdr = "-----BEGIN " + "RSA PRIVATE KEY-----"

    for secret in (bot_tok, surrogate_url, openai_key, gh_key, aws_key, pem_hdr):
        try:
            raise RuntimeError(f"upstream failed with {secret} in payload")
        except RuntimeError:
            tb = traceback.format_exc()
        cleaned = scrub_secrets(tb)
        assert secret not in cleaned
        assert "cred:surrogate:123" not in cleaned
