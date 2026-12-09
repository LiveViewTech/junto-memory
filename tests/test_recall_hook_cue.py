"""contrib/hooks/recall_prompt_hook.py cue mode: prompt-only query, routine skip."""

import importlib.util
import pathlib

_spec = importlib.util.spec_from_file_location(
    "recall_prompt_hook",
    pathlib.Path(__file__).resolve().parents[1] / "contrib/hooks/recall_prompt_hook.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)


def test_cue_is_just_the_prompt():
    assert hook.build_cue({"prompt": "  why does the idle nudge show 243K?  ",
                           "transcript_path": "/nonexistent"}) == "why does the idle nudge show 243K?"


def test_cue_skips_header_only_and_system_notices():
    hdr = '<channel source="plugin:junto-inbox:junto-inbox" mode="header" msg_id="m">x [info]: subj</channel>'
    sysn = '<channel source="x" mode="inject" is_system_notice="true">Server restarting</channel>'
    assert hook.build_cue({"prompt": hdr}) == ""
    assert hook.build_cue({"prompt": sysn}) == ""


def test_cue_keeps_inject_channel_bodies():
    body = '<channel source="x" mode="inject" is_system_notice="false">please review PR #31 task events</channel>'
    assert hook.build_cue({"prompt": body}) == body


def test_cue_caps_length():
    assert len(hook.build_cue({"prompt": "a" * 10_000})) == hook.PROMPT_CAP
