import re

from django import template
from django.utils.html import conditional_escape, format_html, mark_safe

register = template.Library()


@register.filter(name='custom_abs')
def custom_abs(value):
    try:
        return abs(value)
    except (TypeError, ValueError):
        return value


_INLINE_MARKUP = re.compile(r'(\*\*.+?\*\*|__.+?__|`[^`]+`|\*[^*\n]+\*|_[^_\n]+_)')
_HEADING = re.compile(r'^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
_UNORDERED_ITEM = re.compile(r'^\s*[-*+]\s+(.+)$')
_ORDERED_ITEM = re.compile(r'^\s*\d+[.)]\s+(.+)$')
_DANGEROUS_HTML = re.compile(
    r'<(script|style|iframe|object|embed|form|input|button|svg|math|link|meta|iframe|frame|frameset)[^>]*>.*?</\1>|<[^>]*\b(on\w+|javascript:|data:|vbscript:)\s*=[^>]*>',
    re.I | re.DOTALL
)

# Remove any non-whitelisted tags. Whitelist now includes headings, lists
# and inline tags so that ##, **, - lists etc. survive in text around tables.
_NON_SAFE_TAG = re.compile(
    r'<(?!/?(?:table|thead|tbody|tfoot|tr|th|td|caption|colgroup|col|br|strong|em|code|p|h[1-6]|ul|ol|li))[^>]*>',
    re.I
)

# Normalize safe table tags by stripping all attributes (prevents injection)
_SAFE_TABLE_TAGS = re.compile(
    r'<(/?(?:table|thead|tbody|tfoot|tr|th|td|caption|colgroup|col))[^>]*>',
    re.I
)


def _format_chat_inline(text):
    parts = []
    position = 0
    for match in _INLINE_MARKUP.finditer(text):
        parts.append(conditional_escape(text[position:match.start()]))
        token = match.group()
        if token.startswith(('**', '__')):
            parts.append(format_html('<strong>{}</strong>', token[2:-2]))
        elif token.startswith('`'):
            parts.append(format_html('<code>{}</code>', token[1:-1]))
        elif token.startswith(('##')):
            parts.append(format_html('<h2>{}</h2>', token[2:-2]))
        else:
            parts.append(format_html('<em>{}</em>', token[1:-1]))
        position = match.end()
    parts.append(conditional_escape(text[position:]))
    return mark_safe(''.join(str(part) for part in parts))


def _markdown_to_html(text):
    """Convert headings (## etc), lists, paragraphs, **bold** etc. to safe HTML.
    Used for non-table sections (and pure-markdown replies). This ensures
    ##, **, - lists etc. are also handled when a response contains tables.
    """
    if not text or not text.strip():
        return ''
    output = []
    paragraph = []
    list_items = []
    list_tag = None

    def flush_paragraph():
        if paragraph:
            content = mark_safe(
                '<br>'.join(str(_format_chat_inline(line)) for line in paragraph)
            )
            output.append(format_html('<p>{}</p>', content))
            paragraph.clear()

    def flush_list():
        nonlocal list_tag
        if list_items:
            items = mark_safe(''.join(
                str(format_html('<li>{}</li>', item)) for item in list_items
            ))
            output.append(format_html('<{}>{}</{}>', list_tag, items, list_tag))
            list_items.clear()
        list_tag = None

    for line in text.split('\n'):
        heading = _HEADING.match(line)
        if heading:
            flush_paragraph()
            flush_list()
            level = min(len(heading.group(1)), 4)
            output.append(format_html(
                '<h{0}>{1}</h{0}>',
                level,
                _format_chat_inline(heading.group(2)),
            ))
            continue

        unordered_item = _UNORDERED_ITEM.match(line)
        ordered_item = _ORDERED_ITEM.match(line)
        if unordered_item or ordered_item:
            flush_paragraph()
            item_match = unordered_item or ordered_item
            item_tag = 'ul' if unordered_item else 'ol'
            if list_tag and list_tag != item_tag:
                flush_list()
            list_tag = item_tag
            list_items.append(_format_chat_inline(item_match.group(1)))
            continue

        flush_list()
        if line.strip():
            paragraph.append(line)
        else:
            flush_paragraph()

    flush_paragraph()
    flush_list()
    return mark_safe(''.join(str(block) for block in output))


@register.filter(name='readable_chat')
def readable_chat(value):
    """Render common Markdown from chat replies without trusting model-provided HTML.
    If reply contains HTML <table>, sanitize dangerous content, remove non-whitelisted
    tags (now expanded for h1-6/ul/ol/li), normalize table tags (no attrs), split
    content around tables, apply full markdown conversion (_markdown_to_html) to
    non-table sections so that ## headings, **bold**, lists, paragraphs etc. are
    also handled, then wrap tables responsively. Pure-markdown replies skip to
    markdown path.
    """
    if value is None:
        return ''

    text = str(value).replace('\r\n', '\n').replace('\r', '\n')
    if '<table' in text.lower():
        # Safe HTML path for tables + markdown for surrounding content (handles
        # ##, ** etc per request). Strip dangerous first, then non-safe tags,
        # normalize tables, split, process segments.
        cleaned = _DANGEROUS_HTML.sub('', text)
        cleaned = _NON_SAFE_TAG.sub('', cleaned)
        # Normalize table tags: strip attributes (safe by construction)
        def _safe_table_tag(match):
            tag = match.group(1).lower()
            return f'<{tag}>'
        cleaned = _SAFE_TABLE_TAGS.sub(_safe_table_tag, cleaned)

        # Split on table blocks (capturing) so we can process markdown sections
        # separately while preserving order. This lets ##, **, lists etc. render
        # correctly alongside safe tables.
        segments = re.split(
            r'(<table>.*?</table>)', cleaned, flags=re.I | re.DOTALL
        )
        result_parts = []
        for i, segment in enumerate(segments):
            if i % 2 == 1:  # table segment (odd indices after split with groups)
                # Wrap for responsive horizontal scroll (CSS handles styling)
                wrapped = re.sub(
                    r'(<table>.*?</table>)',
                    r'<div class="table-wrapper">\1</div>',
                    segment,
                    flags=re.I | re.DOTALL
                )
                result_parts.append(wrapped)
            elif segment.strip():  # non-table markdown text
                result_parts.append(_markdown_to_html(segment))
        return mark_safe(''.join(result_parts))

    return _markdown_to_html(text)
