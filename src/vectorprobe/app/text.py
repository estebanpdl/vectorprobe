"""Neutralize destinations in model Markdown before sending it to Streamlit."""

import re
from urllib.parse import urlsplit


_START = re.compile(r"\\[^\n]|!?\[|<|\$")
_REFERENCE = re.compile(
    r"^ {0,3}\[([^\]\n]+)\]:[ \t]*(?:\n[ \t]*)?"
    r"(?:<([^<>\n]*)>|(\S+))(?:[ \t]+(?:\"[^\n\"]*\"|'[^\n']*'|\([^\n)]*\)))?[ \t]*$",
    re.MULTILINE,
)
_TAIL = re.compile(r"""\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\([^)]*\))?\s*\)""")
_ANGLE_URL = re.compile(r"(?<!\\)<(https?://[^\s<>]+)>", re.IGNORECASE)
_BARE_URL = re.compile(r"(?:https?://|www\.)[^\s\x60\\<>\[\]⟨⟩*]+", re.IGNORECASE)
_URL_PREFIX = re.compile(r"https?(?=://)|www(?=\.)", re.IGNORECASE)
_EMAIL_AT = re.compile(r"(?<=[\w.+-])@(?=[\w-]+(?:\.[\w-]+)+)")
_IMAGE_NOTICE = ":gray[&#91;image removed&#93;]"


def _balanced_end(text, start, opening, closing):
    depth = 1
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if not depth:
                return index
        index += 1
    return None


def _parenthesized_resource(text, start):
    index = start + 1
    while index < len(text) and text[index].isspace():
        index += 1
    begin = index
    if text[begin:begin + 1] == "<":
        end = text.find(">", begin + 1)
        if end < 0 or "\n" in text[begin:end]:
            return None
        destination = text[begin + 1:end]
        index = end + 1
    else:
        while index < len(text) and not text[index].isspace() and text[index] != ")":
            if text[index] == "\\":
                index += 2
                continue
            if text[index] == "(":
                end = _balanced_end(text, index, "(", ")")
                if end is None:
                    return None
                index = end
            index += 1
        destination = text[begin:index]
    tail = _TAIL.match(text, index)
    return (tail.end(), destination) if tail else None


def _label_key(label):
    return " ".join(label.split()).casefold()


def _resource(text, start, label, references):
    following = text[start:start + 1]
    if following == "(" and (resource := _parenthesized_resource(text, start)):
        return resource
    if following == "[":
        end = _balanced_end(text, start, "[", "]")
        if end is not None:
            key = _label_key(text[start + 1:end] or label)
            if key in references:
                return end + 1, references[key]
    key = _label_key(label)
    return (start, references[key]) if key in references else None


def _host(destination):
    try:
        host = urlsplit(destination).hostname
        return host if host and re.fullmatch(r"[\w.:%-]+", host) else None
    except ValueError:
        return None


def _neutralize(text, references, depth=0):
    cursor = 0
    parts = []
    while match := _START.search(text, cursor):
        parts.append(text[cursor:match.start()])
        token = match.group()
        cursor = match.end()
        if token.startswith("\\"):
            parts.append(token)
            continue
        if token.endswith("[") and depth < 4:
            end = _balanced_end(text, cursor - 1, "[", "]")
            if end is not None:
                label = text[cursor:end]
                if resource := _resource(text, end + 1, label, references):
                    cursor, destination = resource
                    if token == "[":
                        parts.append(_neutralize(label, references, depth + 1))
                        if host := _host(destination):
                            parts.append(f" ⟨{host}⟩")
                    else:
                        parts.append(_IMAGE_NOTICE)
                    continue
        # Escape any remaining opener so unsupported syntax cannot produce a link or image.
        parts.append(token[:-1] + "\\" + token[-1])
    parts.append(text[cursor:])
    return "".join(parts)


def _code_url(match):
    url = match.group()
    if match.start() and match.string[match.start() - 1] == "\\":
        return _URL_PREFIX.sub(lambda prefix: prefix.group() + "\u200b", url, count=1)
    bare = url.rstrip(".,;:!?")
    while bare.endswith(")") and bare.count(")") > bare.count("("):
        bare = bare[:-1]
    return f"`{bare}`{url[len(bare):]}"


def _neutralize_bare_links(text):
    blocks = re.split(r"(\n[ \t]*\n)", text)
    for index, block in enumerate(blocks):
        if "`" in block:
            # Inserting delimiters into existing code spans can expose a URL to autolinking.
            block = _URL_PREFIX.sub(lambda match: match.group() + "\u200b", block)
        else:
            block = _BARE_URL.sub(_code_url, block)
        blocks[index] = _EMAIL_AT.sub("@\u200b", block)
    return "".join(blocks)


def neutralize_markdown(text: str) -> str:
    """Keep prose formatting and link labels while removing images and link targets."""
    references = {}

    def remember(match):
        label, angle_url, bare_url = match.groups()
        references.setdefault(_label_key(label), angle_url if angle_url is not None else bare_url)
        return ""

    text = _REFERENCE.sub(remember, text)
    text = _ANGLE_URL.sub(r"\1", text)
    return _neutralize_bare_links(_neutralize(text, references))


def inline_text(value, *, verbatim: bool = False) -> str:
    """Display a metadata value verbatim inside a trusted Markdown sentence."""
    value = str(value)
    if verbatim:
        # A literal span stops Streamlit from autolinking the decoded text.
        if not value:
            return "&#32;"
        fence = "`" * (1 + max(map(len, re.findall(r"\x60+", value)), default=0))
        body = f" {value} " if value.strip(" ") else value
        return fence + body + fence
    value = " ".join(value.splitlines())
    return neutralize_markdown(re.sub(r"([\\*\x60_~\[\]<>|$])", r"\\\1", value))
