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
        else:
            parts.append(format_html('<em>{}</em>', token[1:-1]))
        position = match.end()
    parts.append(conditional_escape(text[position:]))
    return mark_safe(''.join(str(part) for part in parts))


@register.filter(name='readable_chat')
def readable_chat(value):
    """Render common Markdown from chat replies without trusting model-provided HTML."""
    if value is None:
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

    text = str(value).replace('\r\n', '\n').replace('\r', '\n')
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
