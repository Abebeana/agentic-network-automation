"""Decode one model response without guessing between competing JSON documents."""
import json
import re


class ResponseFormatError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:raise ResponseFormatError('AI JSON repeats a field: '+key+'.')
        result[key] = value
    return result


def _invalid_constant(value):
    raise ResponseFormatError('AI JSON contains a non-JSON number: '+value+'.')


def response_object(content):
    """Allow a Markdown wrapper or plain trailing prose, while retaining a single root.

    Never scan for a nested object, merge documents, or discard structural delimiters.
    Callers still validate the decoded object against their full network contracts.
    """
    if not isinstance(content, str) or not content.strip():
        raise ResponseFormatError('AI returned an empty JSON response.')
    text = content.lstrip('\ufeff \t\r\n')
    fence = re.match(r'```(?:json)?[ \t]*\r?\n', text, re.IGNORECASE)
    if fence:text = text[fence.end():].lstrip()
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_invalid_constant)
    try:
        result, end = decoder.raw_decode(text)
    except json.JSONDecodeError as exc:
        raise ResponseFormatError(f'AI returned malformed JSON: {exc.msg} (line {exc.lineno}, column {exc.colno}).') from exc
    if not isinstance(result, dict):raise ResponseFormatError('AI must return one JSON object.')
    tail = text[end:].strip()
    if fence:
        closing = re.match(r'```(?:[ \t]*\r?\n|[ \t]*$)', tail)
        if not closing:raise ResponseFormatError('AI JSON has an incomplete Markdown wrapper or extra data before its closing fence.')
        tail = tail[closing.end():].strip()
    if tail:
        # Brackets and fences may be another document, a truncated document, or a
        # prematurely closed root. Even an invalid second document is ambiguous.
        if any(token in tail for token in ['{', '}', '[', ']', '```']):
            raise ResponseFormatError('AI returned extra JSON data. Return exactly one complete JSON object with one root closing brace and remove this trailing data: '+repr(tail[:120]))
        if re.match(r'(?:["\d,:\\-]|true\b|false\b|null\b)', tail):
            raise ResponseFormatError('AI returned extra JSON data. Return exactly one complete JSON object with one root closing brace and remove this trailing data: '+repr(tail[:120]))
    return result
