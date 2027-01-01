import json

import pytest

from app.extractors.page_state import decode_state, page_state


def test_decode_state_accepts_js_constructors_seen_in_xhs_state():
    # Xiaohongshu 2026-12 SSR: noteFeedback.pendingNoteIds is emitted as `new Set([])`.
    raw = (
        '{"noteFeedback":{"records":{},"pendingNoteIds":new Set([]),"errors":{}},'
        '"seen":new Set(["a","b"]),"byId":new Map([["k",{"v":1}]]),'
        '"emptySet":new Set(),"emptyMap":new Map( ),"when":new Date(1700000000000),'
        '"nan":NaN,"inf":Infinity,"ninf":-Infinity,"u":undefined,'
        '"keep":"new Set([1]) undefined NaN","trail":[1,2,],}'
    )
    assert decode_state(raw) == {
        "noteFeedback": {"records": {}, "pendingNoteIds": [], "errors": {}},
        "seen": ["a", "b"],
        "byId": [["k", {"v": 1}]],
        "emptySet": [],
        "emptyMap": [],
        "when": 1700000000000,
        "nan": None,
        "inf": None,
        "ninf": None,
        "u": None,
        "keep": "new Set([1]) undefined NaN",
        "trail": [1, 2],
    }


def test_decode_state_keeps_escaped_quotes_and_unicode_escapes():
    raw = r'{"t":"say \"new Set(\" ok\\","u":"\u4e2d","n":-1.5e3}'
    assert decode_state(raw) == {"t": 'say "new Set(" ok\\', "u": "中", "n": -1500.0}


@pytest.mark.parametrize("raw", [
    '{"a":new Set([1]}',           # unbalanced constructor
    '{"a":alert(1)}',              # arbitrary call is not a literal
    '{"a":new Function("x")}',     # only data constructors are accepted
    '{"a":window.x}',
])
def test_decode_state_rejects_code(raw):
    assert decode_state(raw) is None


def test_page_state_reads_xhs_state_with_set_after_note():
    note = {"noteId": "n1", "type": "video"}
    html = (
        '<script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{"n1":{"note":'
        + json.dumps(note)
        + '}}},"noteFeedback":{"pendingNoteIds":new Set([])}}</script>'
    )
    state = page_state(html, "window.__INITIAL_STATE__")
    assert state["note"]["noteDetailMap"]["n1"]["note"] == note
    assert state["noteFeedback"]["pendingNoteIds"] == []
