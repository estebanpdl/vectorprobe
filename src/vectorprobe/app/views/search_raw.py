"""Prepare and render recorded search evidence as a text-only tree."""

import json
import re

import streamlit as st


_FOLD_AFTER = 160
_PREVIEW_LENGTH = 72


def _path_order(path: str) -> list:
    parts = re.split(r"([0-9]+)", path)
    for index in range(1, len(parts), 2):
        digits = parts[index].lstrip("0")
        parts[index] = (len(digits), digits)
    return parts


def _count(size: int, unit: str) -> str:
    return f"{size:,}\N{NO-BREAK SPACE}{unit}{'' if size == 1 else 's'}"


def _node(key: str, value, *, expanded: bool = False) -> dict:
    if isinstance(value, (dict, list)):
        is_object = isinstance(value, dict)
        entries = value.items() if is_object else enumerate(value)
        node = {
            "key": key,
            "value": "{}" if is_object else "[]",
            "count": _count(len(value), "key" if is_object else "item"),
        }
        if value:
            node.update(
                value="{…}" if is_object else "[…]",
                children=[_node(str(name), item) for name, item in entries],
                expanded=expanded,
            )
        return node

    text = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and len(value) > _FOLD_AFTER:
        return {
            "key": key,
            "value": json.dumps(value[:_PREVIEW_LENGTH] + "…", ensure_ascii=False),
            "count": _count(len(value), "character"),
            "full_text": text,
            "expanded": expanded,
        }
    return {"key": key, "value": text}


def build_nodes(raw: str) -> list[dict] | None:
    """Sort response paths naturally and retain the recorded order below them."""
    try:
        value = json.loads(raw)
        if isinstance(value, dict):
            return [_node(path, value[path], expanded=len(value) == 1) for path in sorted(value, key=_path_order)]
    except (TypeError, ValueError, RecursionError):
        return None
    return None


_tree = st.components.v2.component(
    "search_raw_tree",
    html='<div class="tree" data-testid="search-raw-tree"></div>',
    css="""
.tree {
    color: var(--st-text-color);
    font-family: var(--st-code-font);
    font-size: var(--st-code-font-size);
    line-height: 1.6;
    white-space: break-spaces;
    overflow-wrap: anywhere;
}
.tree summary {
    display: grid;
    grid-template-columns: 1.1em minmax(0, 1fr);
    list-style: none;
    cursor: pointer;
}
.tree summary::-webkit-details-marker {
    display: none;
}
.tree summary::before {
    content: "▸";
    color: var(--st-gray-text-color);
}
.tree details[open] > summary::before {
    content: "▾";
}
.tree summary:focus-visible {
    outline: 2px solid var(--st-primary-color);
    outline-offset: 1px;
}
.tree details[open] > summary .preview {
    display: none;
}
.tree .muted {
    color: var(--st-gray-text-color);
}
.tree .leaf {
    padding-inline-start: 1.1em;
}
.tree .children {
    border-inline-start: 1px solid var(--st-border-color);
    margin-inline-start: 0.35em;
    padding-inline-start: 0.75em;
}
""",
    js="""
function span(text, className = "") {
    const element = document.createElement("span");
    element.className = className;
    element.textContent = text;
    return element;
}

function renderNode(node) {
    const hasFullText = node.full_text !== undefined;
    const expandable = Boolean(node.children) || hasFullText;
    const label = document.createElement("span");
    label.append(span(node.key), span(": ", "muted"));

    if (node.count) {
        const hint = span(node.value, hasFullText ? "" : "muted");
        if (expandable) {
            hint.classList.add("preview");
        }
        label.append(hint, span(hasFullText ? " · " : " ", "muted preview"), span(node.count, "muted"));
    } else {
        label.append(span(node.value));
    }

    if (!expandable) {
        const leaf = document.createElement("div");
        leaf.className = "leaf";
        leaf.append(label);
        return leaf;
    }

    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.append(label);
    details.append(summary);

    function populate() {
        if (!details.open) {
            return;
        }
        const content = document.createElement("div");
        content.className = "children";
        if (hasFullText) {
            content.textContent = node.full_text;
        } else {
            content.append(...node.children.map(renderNode));
        }
        details.append(content);
        details.removeEventListener("toggle", populate);
    }

    if (node.expanded) {
        details.open = true;
        populate();
    } else {
        details.addEventListener("toggle", populate);
    }
    return details;
}

export default function ({parentElement, data}) {
    parentElement.querySelector(".tree").replaceChildren(...data.nodes.map(renderNode));
}
""",
)


def show(nodes: list[dict], *, key: str) -> None:
    _tree(data={"nodes": nodes}, key=key)
