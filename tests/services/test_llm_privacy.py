"""ASI-001: llm_privacy — llm-ignore и маскировка секретов перед LLM."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

from cod_doc.services import llm_privacy as lp
from tests._json import as_json

_SECRETS = {
    "pem_private_key": "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJB\n-----END RSA PRIVATE KEY-----",
    "bearer": "Authorization: Bearer abcdefghijklmnop1234567890",
    "openai_key": "key sk-abcdefghijklmnopqrstuvwx",
    "github_pat": "ghp_" + "a" * 36,
    "aws_access_key": "AKIAABCDEFGHIJKLMNOP",
    "slack_token": "xoxb-1234567890-abcdef",
    "jwt": "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4",
    "assignment": 'db_password = "hunter2hunter2"',
    "dsn_password": "postgres://app:s3cr3tpass@db.local/main",
}
# что именно не должно остаться в тексте
_NEEDLE = {
    "pem_private_key": "MIIBOgIBAAJB",
    "bearer": "abcdefghijklmnop1234567890",
    "openai_key": "abcdefghijklmnopqrstuvwx",
    "github_pat": "a" * 36,
    "aws_access_key": "AKIAABCDEFGHIJKLMNOP",
    "slack_token": "1234567890-abcdef",
    "jwt": "SflKxwRJSMeKKF2QT4",
    "assignment": "hunter2hunter2",
    "dsn_password": "s3cr3tpass",
}


@pytest.mark.parametrize("kind", list(_SECRETS))
def test_mask_replaces_each_builtin_kind(kind: str) -> None:
    res = lp.mask(lp.load_policy(None), _SECRETS[kind])
    assert _NEEDLE[kind] not in res.text
    assert f"[masked:{kind}]" in res.text
    assert res.hits == 1


def test_mask_is_idempotent() -> None:
    policy = lp.load_policy(None)
    text = "\n".join(_SECRETS.values())
    once = lp.mask(policy, text)
    assert once.hits >= len(_SECRETS)
    assert lp.mask(policy, once.text).hits == 0


def test_mask_skips_doc_placeholders() -> None:
    text = 'password: "<your-password>"\ntoken: ${TOKEN}\nsecret: null\napi_key: {{ key }}'
    assert lp.mask(lp.load_policy(None), text).hits == 0


def test_is_ignored_gitignore_semantics() -> None:
    policy = lp.load_policy(
        None,
        extra_ignore=[
            "# comment",
            "",
            "src/secrets/**",
            "*.pem",
            "!src/secrets/README.md",
            "doc:adr/ADR-007*",
        ],
    )
    for ref in ("code:src/secrets/a/b.py", "src/secrets/a/b.py", "deploy/key.pem"):
        assert lp.is_ignored(policy, ref), ref
    assert not lp.is_ignored(policy, "src/secrets/README.md")
    assert not lp.is_ignored(policy, "src/app.py")
    # design: — файл репозитория, правила путей к нему применяются
    assert lp.is_ignored(policy, "design:src/secrets/ui.pen#n1")
    assert not lp.is_ignored(policy, "design:design/ui.pen#n1")
    assert lp.is_ignored(policy, "doc:adr/ADR-007-keys")
    assert lp.is_ignored(policy, "doc:adr/ADR-007-keys#rotation")
    assert not lp.is_ignored(policy, "doc:adr/ADR-008")
    assert not lp.is_ignored(policy, "task:ASI-001")
    # fail-closed: вне корня проекта
    assert lp.is_ignored(policy, "/etc/passwd")
    assert lp.is_ignored(policy, "../x.py")


def test_is_ignored_normalizes_before_matching() -> None:
    """Другое написание того же пути или вида не обходит правило."""
    policy = lp.load_policy(None, extra_ignore=["src/secrets/**", "doc:adr/ADR-007*"])
    for ref in (
        "code:src//secrets/a.py",
        "code:./src/./secrets/a.py",
        "code:lib/../src/secrets/a.py",
        "src\\secrets\\a.py",
        "Code:src/secrets/a.py",
        "CODE:src/secrets/a.py",
        "DOC:adr/ADR-007-keys",
        "doc:adr//ADR-007-keys",
    ):
        assert lp.is_ignored(policy, ref), ref
    assert lp.is_ignored(policy, "code:src/../../etc/passwd")
    assert lp.is_ignored(policy, "doc:../outside")
    # `..` внутри дерева тоже закрыт: через симлинк он указывает не туда, куда normpath
    assert lp.is_ignored(policy, "code:lib/../src/app.py")
    assert not lp.is_ignored(policy, "code:src/./app.py")


def test_assignment_mask_is_linear_on_long_identifier() -> None:
    """Длинный идентификатор без `=` не даёт квадратичного перебора (ReDoS)."""
    import time

    text = "TOKEN" + "a" * 50_000 + " no assignment here"
    start = time.perf_counter()
    lp.mask(lp.load_policy(None), text)
    assert time.perf_counter() - start < 1.0


def test_load_policy_without_root_or_file(tmp_path: Path) -> None:
    for root in (None, tmp_path, Path("/nonexistent/x")):
        policy = lp.load_policy(root)
        assert policy.ignore == ()
        assert policy.mask


def test_load_policy_reads_file_and_follows_changes(tmp_path: Path) -> None:
    f = tmp_path / lp.IGNORE_FILE
    f.parent.mkdir()
    f.write_text("*.key\n", encoding="utf-8")
    assert lp.is_ignored(lp.load_policy(tmp_path), "a/b.key")
    f.write_text("*.crt\n!x.crt\n", encoding="utf-8")
    policy = lp.load_policy(tmp_path)
    assert not lp.is_ignored(policy, "a/b.key")
    assert lp.is_ignored(policy, "a/b.crt")


def test_extra_mask_invalid_regex_is_reported() -> None:
    with pytest.raises(lp.PrivacyConfigError, match=r"ACME-\[0-9"):
        lp.load_policy(None, extra_mask=["ACME-[0-9"])


def test_extra_mask_custom() -> None:
    policy = lp.load_policy(None, extra_mask=["ACME-[0-9]{6}"])
    res = lp.mask(policy, "ref ACME-123456")
    assert res.text == "ref [masked:custom]"
    assert res.hits == 1


def test_guard_messages_masks_content_and_tool_arguments() -> None:
    policy = lp.load_policy(None)
    gh = "ghp_" + "b" * 36
    messages = [
        {"role": "user", "content": f"a {gh}"},
        {"role": "user", "content": [{"type": "text", "text": f"b {gh}"}, {"type": "image"}]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "1", "function": {"name": "f", "arguments": json.dumps({"k": gh})}}
            ],
        },
    ]
    snapshot = json.loads(json.dumps(messages))
    out, n = lp.guard_messages(policy, as_json(messages))
    assert n == 3
    assert messages == snapshot
    assert gh not in json.dumps(out)
    assert json.loads(out[2]["tool_calls"][0]["function"]["arguments"]) == {
        "k": "[masked:github_pat]"
    }


def test_module_is_stdlib_leaf() -> None:
    tree = ast.parse(Path(lp.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        for name in names:
            assert (
                name == "cod_doc.services.sensitivity_scanner"
                or name.split(".")[0] in sys.stdlib_module_names
            ), name


def test_unknown_kind_is_closed_and_section_follows_doc_rules() -> None:
    """Ревью #322: незнакомый вид — отказ; section:KEY#a подчиняется правилам doc:."""
    policy = lp.load_policy(None, extra_ignore=["doc:adr/ADR-007*"])
    assert lp.is_ignored(policy, "docs:adr/ADR-007-keys")  # опечатка вида
    assert lp.is_ignored(policy, "note:secrets/x.md")
    assert lp.is_ignored(policy, "section:adr/ADR-007-keys#rotation")
    assert not lp.is_ignored(policy, "section:adr/ADR-008#ctx")
    for ref in ("task:ASI-001", "question:Q-12", "adr:ADR-020", "url:https://x.y"):
        assert not lp.is_ignored(policy, ref), ref


def test_policy_reloads_same_size_rewrite(tmp_path: Path) -> None:
    """Ревью #322: перезапись тем же размером не оставляет прежние правила (ключ — содержимое)."""
    import os

    f = tmp_path / lp.IGNORE_FILE
    f.parent.mkdir()
    f.write_text("*.key\n", encoding="utf-8")
    st = f.stat()
    assert lp.is_ignored(lp.load_policy(tmp_path), "a/b.key")
    f.write_text("*.crt\n", encoding="utf-8")  # тот же размер
    os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))  # и тот же mtime
    policy = lp.load_policy(tmp_path)
    assert lp.is_ignored(policy, "a/b.crt")
    assert not lp.is_ignored(policy, "a/b.key")


def test_dsn_password_with_at_sign_is_masked_whole() -> None:
    """Ревью #322: пароль DSN с `@` маскируется целиком, а не хвостом после первого `@`."""
    res = lp.mask(lp.load_policy(None), "url = postgres://app:p@ss@db.local:5432/x")
    assert "p@ss" not in res.text
    assert "ss@db" not in res.text
    assert "@db.local" in res.text


def test_empty_code_path_is_closed() -> None:
    """Ревью #322: пустой путь `code:` — fail-closed."""
    policy = lp.load_policy(None)
    assert lp.is_ignored(policy, "code:")
    assert lp.is_ignored(policy, "code:#symbol")


@pytest.mark.parametrize("unit", ["a.", "a-", "token_a."])
def test_masks_stay_linear_on_a_whole_file(unit: str) -> None:
    """DEBT-100: генераторы маскируют текст до обрезки, до 100 тыс. символов на файл."""
    import time

    policy = lp.load_policy(None)

    def cost(size: int) -> float:
        text = unit * (size // len(unit))
        runs = []
        for _ in range(3):
            start = time.process_time()
            lp.mask(policy, text)
            runs.append(time.process_time() - start)
        return min(runs)

    # Рост, а не секунды: предел по часам падал на загруженной машине. Текст длиннее вчетверо:
    # линейный перебор — ×4, квадратичный — ×16.
    assert cost(40_000) < 8 * cost(10_000)


def test_dsn_password_is_masked_for_a_compound_scheme() -> None:
    """Предел длины схемы не мешает `postgresql+psycopg2`."""
    res = lp.mask(lp.load_policy(None), "postgresql+psycopg2://app:s3cr3tpass@db/x")
    assert "s3cr3tpass" not in res.text
