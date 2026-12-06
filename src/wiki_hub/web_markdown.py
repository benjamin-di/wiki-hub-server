"""XSS-safe Markdown rendering for Wiki Hub browser views."""

import posixpath
import re
import unicodedata
from urllib.parse import quote, unquote, urlsplit

from markdown_it import MarkdownIt

from .gitstore import CONTENT_DIRS, ContentError, content_path

SAFE_SCHEMES = {"http", "https", "mailto"}


HEADING_ID_PREFIX = "md-"


def _slug_base(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    chars = [ch if unicodedata.category(ch)[0] in ("L", "N", "M") else "-" for ch in normalized]
    slug = re.sub(r"-+", "-", "".join(chars)).strip("-")
    return HEADING_ID_PREFIX + (slug or "section")


def _heading_slug(text: str, used: set[str], next_suffix: dict[str, int]) -> str:
    base = _slug_base(text)
    if base not in used:
        used.add(base)
        return base
    suffix = next_suffix.get(base, 1)
    while f"{base}-{suffix}" in used:
        suffix += 1
    candidate = f"{base}-{suffix}"
    next_suffix[base] = suffix + 1
    used.add(candidate)
    return candidate


def _inline_text(children) -> str:
    parts: list[str] = []
    for child in children or ():
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "image":
            label = child.content.strip() or "image"
            parts.append(f"[{label}]")
    return "".join(parts)


def _rewrite_fragment(fragment: str) -> str:
    cleaned = unquote(fragment).strip()
    if not cleaned:
        return ""
    return quote(_slug_base(cleaned), safe="-_")


def _rewrite_href(href: str, slug: str, current_path: str) -> str | None:
    href = (href or "").strip()
    if not href:
        return None
    if href.startswith("#"):
        frag = _rewrite_fragment(href[1:])
        return "#" + frag if frag else None
    parsed = urlsplit(href)
    if parsed.scheme:
        if parsed.scheme.lower() in SAFE_SCHEMES:
            return href
        return None
    if parsed.netloc:
        return None
    base_dir = posixpath.dirname(current_path)
    raw_target = unquote(parsed.path)
    if raw_target.startswith("/"):
        return None
    if not raw_target.startswith(("./", "../")) and raw_target.split("/", 1)[0] in CONTENT_DIRS:
        try:
            normalized = content_path(posixpath.normpath(raw_target))
        except ContentError:
            return None
    else:
        candidate = posixpath.normpath(posixpath.join(base_dir, raw_target) if base_dir else raw_target)
        try:
            normalized = content_path(candidate)
        except ContentError:
            try:
                normalized = content_path(posixpath.normpath(raw_target))
            except ContentError:
                return None
    if normalized.startswith("raw/"):
        return None
    url = f"/wikis/{quote(slug, safe='')}/view?path={quote(normalized, safe='/')}"
    if parsed.fragment:
        frag = _rewrite_fragment(parsed.fragment)
        if frag:
            url += "#" + frag
    return url


def _sanitize_tokens(tokens, slug: str, current_path: str, used_ids: set[str],
                     next_suffix: dict[str, int]) -> None:
    for idx, token in enumerate(tokens):
        if token.type == "heading_open":
            inline = tokens[idx + 1] if idx + 1 < len(tokens) and tokens[idx + 1].type == "inline" else None
            heading_text = _inline_text(inline.children) if inline else ""
            token.attrSet("id", _heading_slug(heading_text, used_ids, next_suffix))
        elif token.type == "link_open":
            href = token.attrGet("href")
            safe = _rewrite_href(href or "", slug, current_path)
            if safe is None:
                token.attrs = {}
            else:
                token.attrSet("href", safe)
                if safe.startswith(("http://", "https://")):
                    token.attrSet("rel", "noopener noreferrer")
        elif token.type == "image":
            # Prevent remote tracking pixels or javascript/data image URIs.
            token.type = "text"
            token.tag = ""
            token.attrs = {}
            label = token.content.strip() or "image"
            token.content = f"[{label}]"
            token.children = None
        if token.children:
            _sanitize_tokens(token.children, slug, current_path, used_ids, next_suffix)


def _render_table_open(self, tokens, idx, options, env):
    return '<div class="table-wrap" tabindex="0">' + self.renderToken(tokens, idx, options, env)


def _render_table_close(self, tokens, idx, options, env):
    return self.renderToken(tokens, idx, options, env) + "</div>"


def render_markdown(text: str, slug: str, current_path: str = "wiki/index.md") -> str:
    """Render Markdown to inert HTML with raw HTML disabled and safe wiki links."""
    md = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table").enable("strikethrough")
    md.add_render_rule("table_open", _render_table_open)
    md.add_render_rule("table_close", _render_table_close)
    tokens = md.parse(text or "")
    _sanitize_tokens(tokens, slug, current_path, set(), {})
    return md.renderer.render(tokens, md.options, {})
