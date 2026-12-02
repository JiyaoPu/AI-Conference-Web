"""One typed JSON proposal from a real reply; surrounding text is never executed."""
import json
import re


def parse_single_object(reply, *, allow_multiline_strings=False):
    text=reply.strip()
    fenced=re.findall(r"```(?:json)?\s*\n(.*?)\n```",text,re.S)
    if fenced:
        if len(fenced)!=1:raise ValueError("Return exactly one JSON action, not multiple blocks")
        outside=re.sub(r"```(?:json)?\s*\n.*?\n```","",text,flags=re.S)
        if "{" in outside or "}" in outside:raise ValueError("Multiple actions outside the JSON block")
        text=fenced[0].strip()
    else:
        start=text.find("{")
        if start<0:raise ValueError("Missing JSON action; return JSON only, no XML invoke tags")
        if len(text[:start])>4096:raise ValueError("Excessive non-JSON response prefix")
        text=text[start:]
    if allow_multiline_strings and re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        raise ValueError("Unexpected control character in the JSON action")
    value,end=json.JSONDecoder(strict=not allow_multiline_strings).raw_decode(text)
    trailing=text[end:].strip()
    if trailing and ("{" in trailing or len(trailing)>1024):
        raise ValueError("Return exactly one JSON action, not multiple objects")
    if not isinstance(value,dict):raise ValueError("Action must be a JSON object")
    return value
