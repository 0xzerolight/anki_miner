"""A node's top-level style shortcuts render in Yomitan's order, the same in every process.

The shortcut keys were a frozenset, so a node with two or more of them got its
declarations in hash-seed order: one per process, and every spawn worker of an
import is its own process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import anki_miner
from anki_miner.services.dictionary.yomitan_renderer import structured_content_to_html

# Four shortcut keys given in an order that is not Yomitan's.
_NODE = {"tag": "span", "marginTop": "1em", "color": "red", "fontWeight": "bold", "fontStyle": "italic", "content": "x"}
_RENDERED = (
    '<span class="gloss-sc-span" style="font-style: italic; font-weight: bold; color: red; margin-top: 1em">x</span>'
)


def test_the_order_holds_every_shortcut_key_once() -> None:
    from anki_miner.services.dictionary.yomitan_renderer import _STYLE_SHORTCUT_KEYS, _STYLE_SHORTCUT_ORDER

    assert len(_STYLE_SHORTCUT_ORDER) == len(set(_STYLE_SHORTCUT_ORDER)) == 31
    assert set(_STYLE_SHORTCUT_ORDER) == _STYLE_SHORTCUT_KEYS


def test_shortcuts_follow_yomitans_assignment_order() -> None:
    assert structured_content_to_html(_NODE) == _RENDERED


def test_every_process_renders_the_same_order(tmp_path: Path) -> None:
    tree = str(Path(anki_miner.__file__).resolve().parents[1])
    code = (
        "import json, sys\n"
        "from anki_miner.services.dictionary.yomitan_renderer import structured_content_to_html\n"
        "print(structured_content_to_html(json.loads(sys.argv[1])))\n"
    )
    for seed in range(8):
        env = {**os.environ, "PYTHONHASHSEED": str(seed), "PYTHONPATH": tree, "ANKI_MINER_HOME": str(tmp_path)}
        done = subprocess.run(
            [sys.executable, "-c", code, json.dumps(_NODE)],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert done.stdout.strip() == _RENDERED, f"PYTHONHASHSEED={seed}"


def test_the_nested_style_block_comes_first_and_wins() -> None:
    node = {
        "tag": "span",
        "style": {"fontSize": "small", "color": "blue"},
        "paddingLeft": "2px",
        "color": "red",
        "fontSize": "large",
        "fontWeight": "bold",
        "content": "x",
    }
    # Nested in its own source order; a shortcut for a property it set is
    # dropped; the other shortcuts follow in Yomitan's order.
    assert structured_content_to_html(node) == (
        '<span class="gloss-sc-span" style="font-size: small; color: blue; font-weight: bold; padding-left: 2px">'
        "x</span>"
    )
