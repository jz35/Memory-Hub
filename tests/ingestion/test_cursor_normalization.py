import json
import pytest

from memory_hub.ingestion.adapters import parse_cursor_text, parse_record


def event(text, role="user"):
    return parse_record(
        "cursor", json.dumps({"role": role, "message": {"content": [{"type": "text", "text": text}]}})
    )


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_verified_cursor_outer_wrapper_is_removed(newline):
    body = "登录验证码改为7分钟。\n发布要批准。"
    wrapped = (
        "<timestamp>Sunday, Oct 25, 2026, 10:07 AM (UTC+8)</timestamp>"
        + newline
        + "<user_query>"
        + newline
        + body
        + newline
        + "</user_query>"
    )
    assert event(wrapped).text == body


def test_only_outer_wrapper_removed_literal_tags_inside_body_preserved():
    body = "请解释这个示例：\n```xml\n<user_query>literal</user_query>\n<timestamp>literal</timestamp>\n```"
    assert event("<user_query>" + body + "</user_query>").text == body
    text_export = "user:\n<user_query>" + body + "</user_query>\n\nassistant:\n说明文字\n"
    assert parse_cursor_text(text_export)[0].text == body


def test_assistant_and_ordinary_user_markup_are_not_stripped():
    body = "文档示例：<timestamp>literal</timestamp> 与 <user_query>literal</user_query>。"
    assert event(body).text == body
    assert event("<user_query>literal</user_query>", "assistant").text == "<user_query>literal</user_query>"


def test_injected_context_remains_excluded_after_cursor_unwrapping():
    text = "<timestamp>now</timestamp>\n<user_query>\n<memory_hub_context>injected</memory_hub_context>\n</user_query>"
    assert event(text) is None
