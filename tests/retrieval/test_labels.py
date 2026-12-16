from pathlib import Path

from memory_hub.retrieval.labels import (
    cursor_slug,
    cursor_transcript_candidates,
    meaningful_line,
    session_title,
)


def test_session_title_skips_injected_preamble_and_keeps_one_line():
    title = session_title([
        ("user", "# AGENTS.md instructions for D:\\work\n<INSTRUCTIONS>\nrules", ""),
        ("user", '<external_codex_apps_open_page>{"page_id":null}</external_codex_apps_open_page>', ""),
        ("user", "我还要完成 Tutorial 3\n后面的说明不进入标题", ""),
    ])
    assert title == ("我还要完成 Tutorial 3", "user")


def test_session_title_ignores_internal_history_and_tool_traffic():
    assert session_title([
        ("user", "[2] tool exec call: text(await tools.exec_command({cmd:\"dir\"}))", ""),
        ("assistant", "[47] assistant: Notebook 会把讲解和练习交替安排。", ""),
        ("tool", "tool call", "a"),
        ("tool", "tool output", "a"),
        ("tool", "another output", ""),
    ]) == ("工具执行记录（2 次调用）", "fallback")


def test_session_title_uses_subagent_resume_and_assistant_in_order():
    history = [
        ("user", "The following is the Codex agent history\n[1] user: 第一件事\n"
         "[2] assistant: 收到\n[3] user: 最新请求\n[4] user: <environment_context>", ""),
        ("assistant", "已开始检查。", ""),
    ]
    assert session_title(history, kind="subagent", agent_label="/root/reviewer") == ("子任务：reviewer", "subagent")
    assert session_title(history) == ("续：最新请求", "resume")
    assert session_title(history[1:]) == ("已开始检查。", "assistant")
    assert session_title([*history, ("user", "新请求", "")], kind="subagent") == ("新请求", "user")


def test_meaningful_line_rejects_injected_text_and_keeps_the_request():
    assert meaningful_line("The following is the Codex agent history whose request action") is None
    assert meaningful_line("[48] tool exec call: text(await tools.apply_patch())") is None
    assert meaningful_line("<external_codex_apps_open_page>{}</external_codex_apps_open_page>") is None
    assert meaningful_line("帮我看看这个项目\n后面的说明不进入标题") == "帮我看看这个项目"


def test_session_title_shortens_a_long_first_line():
    assert session_title([("user", "问" * 100, "")]) == ("问" * 80 + "…", "user")


def test_cursor_candidates_match_project_slug_and_nested_workspaces(tmp_path):
    projects = tmp_path / "projects"
    exact = projects / "d-nuscq311-EEC4400" / "agent-transcripts"
    nested = projects / "d-nuscq311-EEC4400-Tutorials-Tut1" / "agent-transcripts"
    other = projects / "e-Example-memory-hub" / "agent-transcripts"
    for path in (exact, nested, other):
        path.mkdir(parents=True)
    found = cursor_transcript_candidates([r"d:/nuscq311/eec4400"], projects)
    assert [Path(item["path"]) for item in found] == [exact, nested]
    assert found[0]["exists"] is True and found[0]["label"] == "这个项目目录"
    assert found[1]["label"] == "单独打开的子目录"
    missing = cursor_transcript_candidates([r"D:\not-opened\app"], projects)
    assert missing[0]["exists"] is False
    assert Path(missing[0]["path"]) == projects / "d-not-opened-app" / "agent-transcripts"
    assert cursor_slug(r"E:/Example/memory-hub") == "e-Example-memory-hub"
