"""
title: anonymize.py
description: "Filter for anonymizing and deanonymizing text and files using an external API. The filter can be toggled on/off and configured via valves."
author: Mathias Gisch
version: 1.9.5
"""

import asyncio
import aiohttp
import fnmatch
import functools
import inspect
import json
import os
import re
import sys
import types
import logging
from collections import OrderedDict
from pydantic import BaseModel, Field
from typing import Callable, Optional, Dict, List, Any, Tuple

from open_webui.config import UPLOAD_DIR

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Tool result interception
#
# Filters only wrap the chat boundary. The result of a tool call never passes
# inlet(), stream() or outlet(): Open WebUI runs the tool inside
# utils/middleware.py, normalizes the result in process_tool_result(), appends
# a role="tool" message and calls the model again without re-entering the
# filter chain. A tool that reads a case file, a database or a mailbox would
# therefore hand PII to the model in clear text even with this filter active.
#
# process_tool_result(request, tool_function_name, tool_result, tool_type,
#                     metadata=None, user=None, truncate=True)
#     -> (tool_result, tool_result_files, tool_result_embeds)
#
# Up to 0.13.3 direct_tool=False stood before metadata; truncate came with
# 0.14.0. The wrapper binds the arguments by name, see _bind_call().
#
# It is defined at module level in middleware and called through the module
# global, so replacing middleware.process_tool_result covers every call site
# (native and prompt-based function calling, MCP, direct tools). From 0.14.0
# on two more callers import it at call time and therefore get the wrapper as
# well: run_program() for each tool a Programmatic Tool Calling script calls
# (tools/builtin.py, truncate=False), and the MCP server Open WebUI offers to
# agents on a machine (routers/mcp.py).
#
# The wrapper runs AFTER the original: by then dict, list, tuple, HTMLResponse
# and MCP items are already normalized to a string, so Filter.tool() only ever
# sees text.
#
# Why this is still a patch and not the request() hook: since 0.11.2 the body
# of every provider call passes request(), tool results included — but by then
# the result is a <source> block or a role="tool" message, and the name of the
# tool that produced it is either gone (legacy, prompt-based function calling)
# or only recoverable over tool_call_id. tool_filter_exclude works on that name,
# as does the status message and the withholding of a single result. The patch
# is the only place where all three are in hand. request() masks whatever comes
# through it on top of that.
#
# PROTOTYPE. This is a monkey patch of Open WebUI internals and can break on
# any upgrade. If process_tool_result is missing, the filter keeps working
# without tool anonymization and says so in the log.
# --------------------------------------------------------------------------

# Logged when the patch is installed. Open WebUI shows no version anywhere, so
# this is the only way to tell from a log which source is actually running.
_VERSION = "1.9.5"

# The oldest Open WebUI this filter is built for. 0.11.2 added the "request"
# filter hook that Filter.request() lives on; before it, everything Open WebUI
# puts into the body after inlet() — the conversation rebuilt after a tool
# approval, the <source> blocks of RAG and of legacy tool calls — reached the
# model unmasked, with no hook in between.
_MIN_OWUI_VERSION = (0, 11, 2)

# Marks a function this module has already wrapped, so that reloading the
# filter in Open WebUI does not stack wrapper upon wrapper.
_PATCH_FLAG = "_anymize_tool_wrapped"

# Where a wrapper keeps the function it replaced. Open WebUI re-execs the whole
# function module whenever its valves are edited or the source is updated, and
# everything the previous module object installed stays in place — wrappers
# that read the valves of the previous instance. Nothing is therefore ever
# skipped because it is "already wrapped": the wrapper is peeled off along this
# attribute first and rebuilt by the module loaded last.
_PATCH_ORIGINAL = "_anymize_tool_original"

# The Filter instance whose valves the wrapper reads. Open WebUI keeps one
# instance per function, and the wrapper lives outside the class, so the
# instance registers itself here in __init__.
_active_filter = None


def _function_id_from_module_name(name: str) -> Optional[str]:
    """The function ID Open WebUI loaded a module under, or None.

    utils/plugin.py names the module after the ID the user chose on import, so
    the module name is the only place that ID can be read from:

        up to 0.11.x   f"function_{function_id}"
        from 0.12.0    f"function_{function_id}_{uuid4().hex}"

    The 32 hex digits 0.12.0 appends have to come off again. Taking the rest
    as the ID would yield one that is never in metadata["filter_ids"] or
    metadata["enabled_filter_ids"], and _filter_enabled() would then report
    the filter as switched off for every request — every tool result would
    reach the model in clear text.

    Outside Open WebUI — tests, a direct import — the name does not match and
    the ID stays None.
    """

    match = re.fullmatch(r"function_(.+?)(?:_[0-9a-f]{32})?", name or "")
    return match.group(1) if match else None


# The function ID this module was imported under, needed to recognize its own
# entry in metadata["enabled_filter_ids"] / metadata["filter_ids"] — see
# _filter_enabled().
_OWN_FUNCTION_ID = _function_id_from_module_name(__name__)

# Shape of a placeholder in the masked text: [[Type-HASH]], e.g.
# [[Person-HGCVVW]]. _PLACEHOLDER_MAX_LEN is the point at which an unclosed
# `[[` in a stream chunk is treated as ordinary text instead of the beginning
# of a placeholder — see _split_pending().
_PLACEHOLDER_OPEN = "[["
_PLACEHOLDER_CLOSE = "]]"
_PLACEHOLDER_MAX_LEN = 64

# One whole placeholder in a finished text. Used to keep the masking out of
# placeholders that are already there — see _mask_text() — and to find the ones
# nothing can resolve any more, see _orphan_placeholders().
_PLACEHOLDER_RE = re.compile(
    r"\[\[[^\[\]]{1,%d}\]\]" % _PLACEHOLDER_MAX_LEN
)

# An original shorter than this is never masked locally. The mapping is applied
# as plain text replacement, and a two-letter original ("de", "AG") would hit
# every other word of the conversation.
_MIN_MASK_LEN = 3

# Fallback cap on the number of chats kept in memory, used when the valve
# cannot be read (no filter instance registered yet).
_CHAT_PAIRS_MAX_CHATS = 200

# --------------------------------------------------------------------------
# Process-wide state
#
# Open WebUI re-execs the whole function module whenever its valves are edited
# or its source is updated, so a plain module global would drop the mapping of
# every open chat on each edit. The state therefore lives on a module of its
# own that this file only ever looks up in sys.modules: the loader replaces
# `function_anonymize`, never this one.
#
# It holds, per chat_id, the hash pairs collected in that chat:
#
#     {"pairs": [{original, hash, prefix_name, placeholder}, ...],
#      "rebuilt": bool}
#
# "rebuilt" marks a chat whose mapping was already rebuilt from the history
# once, so a conversation without any PII does not pay for that job per turn.
#
# The originals in there are PII, in clear text, in the memory of the Open WebUI
# process. That is the price of holding the local context de-anonymized while
# still masking it on the way out; it is bounded by the cap below and dies with
# the process.
# --------------------------------------------------------------------------
_STATE = sys.modules.setdefault(
    "_anymize_shared_state", types.ModuleType("_anymize_shared_state")
)
if not hasattr(_STATE, "chat_pairs"):
    _STATE.chat_pairs = OrderedDict()


def _unwrap(fn):
    """Strip wrappers of this module, including those of an older version."""

    seen = set()
    while callable(fn) and getattr(fn, _PATCH_FLAG, False):
        if id(fn) in seen:
            break
        seen.add(id(fn))
        inner = getattr(fn, _PATCH_ORIGINAL, None) or getattr(fn, "__wrapped__", None)
        if inner is None:
            break
        fn = inner

    return fn


def _bind_call(original, args, kwargs) -> Dict[str, Any]:
    """Resolve the arguments of a patched Open WebUI call by name.

    Open WebUI calls positionally, but binding against the signature of the
    original keeps this working if it reorders or adds parameters. Used by both
    monkey patches of this module.
    """

    try:
        bound = inspect.signature(original).bind(*args, **kwargs)
        bound.apply_defaults()
        return dict(bound.arguments)
    except Exception as e:
        logging.warning(f"Anymize could not read the call arguments: {e}")
        return {}


def _describe_argument(name: str, value: Any) -> str:
    """One `name=value` pair for the call log, compact enough for a log line.

    The full payload of the parameters that can carry PII — the tool result
    and the metadata — is only written when the valve log_tool_payload is on.
    """

    payload = bool(_active_filter is not None and _active_filter.valves.log_tool_payload)

    if name == "tool_result" and not payload:
        # The result is exactly what this filter exists to keep out of places
        # like the log — type and size only, however short it is.
        size = f" len={len(value)}" if hasattr(value, "__len__") else ""
        return f"{name}=<{type(value).__name__}{size}>"

    if isinstance(value, (str, bool, int, float)) or value is None:
        if isinstance(value, str) and not payload and len(value) > 200:
            return f"{name}=<str len={len(value)}>"
        return f"{name}={value!r}"

    if isinstance(value, dict):
        if payload:
            return f"{name}={value!r}"
        # Enough to correlate a call with the inlet/outlet lines of the same
        # request without writing the whole dict into the log.
        known = {
            key: value.get(key)
            for key in ("chat_id", "message_id", "session_id", "user_id", "id")
            if key in value
        }
        return f"{name}={{{', '.join(f'{k}={v!r}' for k, v in known.items())}}} keys={len(value)}"

    if payload:
        return f"{name}={value!r}"

    size = f" len={len(value)}" if hasattr(value, "__len__") else ""
    return f"{name}=<{type(value).__name__}{size}>"


def _log_tool_call(arguments: Dict[str, Any]) -> None:
    """Log one call of process_tool_result() with all of its parameters.

    Driven by the bound arguments rather than a fixed list, so parameters
    added by a future Open WebUI version show up on their own.
    """

    try:
        fields = " ".join(
            _describe_argument(name, value) for name, value in arguments.items()
        )
        logging.warning(f"Anymize process_tool_result: {fields}")
    except Exception as e:
        logging.warning(f"Anymize process_tool_result logging failed: {e}")


async def _event_emitter_for(metadata: Optional[Dict[str, Any]]):
    """Build an event emitter for a request from its metadata dict.

    process_tool_result() gets no emitter: it lives in the caller as a closure
    variable and cannot be reached from here. Open WebUI builds its own the
    same way, from the very dict that is handed to process_tool_result() —
    get_event_emitter() reads user_id, chat_id and message_id from it and
    returns None when one of them is missing.

    Never raises: a broken status display must not break the anonymization.
    """

    if not metadata:
        return None

    try:
        from open_webui.socket.main import get_event_emitter

        return await get_event_emitter(metadata)
    except Exception as e:
        logging.warning(f"Anymize could not build an event emitter: {e}")
        return None


def _parse_tool_patterns(raw: Optional[str]) -> List[str]:
    """Split a comma-separated valve into normalized match patterns."""

    if not raw:
        return []

    return [part.strip().lower() for part in raw.split(",") if part.strip()]


def _parse_label_ids(raw: Optional[str]) -> List[str]:
    """Split the comma-separated label_ids valve into single label IDs.

    Unlike _parse_tool_patterns() the entries keep their case: they are sent
    to the backend as they are, and label IDs may well be case-sensitive.
    """

    if not raw:
        return []

    return [part.strip() for part in raw.split(",") if part.strip()]


def _placeholder_map(
    metadata: Optional[Dict[str, Any]], for_json: bool = False
) -> List[Tuple[str, str]]:
    """Placeholder -> original from the pairs collected during this request.

    for_json escapes the original with json.dumps(), quotes stripped. stream()
    needs that: function.arguments is JSON *text*, and an original containing a
    quote, a backslash or a newline would break it. ensure_ascii stays off, so
    an umlaut reaches the tool as itself instead of as an escape sequence.
    outlet() works on the answer text and takes the value raw — an escaped `\\"`
    in the middle of a sentence would be plain wrong there.

    Sorted by placeholder length, longest first, so that no placeholder is
    destroyed by the replacement of another one that is a prefix of it.

    Empty unless output_filter is "deanonymized" — that mode is what fetches
    the mapping in the first place.
    """

    if not isinstance(metadata, dict):
        return []

    # The pairs of this request first, then everything else the chat has
    # collected so far: the model may repeat a placeholder from an earlier turn,
    # and its job is long gone by then. Same placeholder, same original — the
    # order only decides who writes the entry.
    pairs = (metadata.get(Filter.METADATA_HASH_PAIRS_KEY) or []) + _chat_pairs(
        metadata.get("chat_id")
    )

    mapping = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            continue

        placeholder = pair.get("placeholder")
        original = pair.get("original")
        if not placeholder or original is None:
            continue

        original = str(original)
        mapping[str(placeholder)] = (
            json.dumps(original, ensure_ascii=False)[1:-1] if for_json else original
        )

    return sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True)


def _replace_placeholders(
    text: str, mapping: List[Tuple[str, str]]
) -> Tuple[str, List[str]]:
    """Replace every known placeholder in text. Returns the ones actually hit."""

    replaced = []
    for placeholder, original in mapping:
        if placeholder in text:
            text = text.replace(placeholder, original)
            replaced.append(placeholder)

    return text, replaced


def _chat_entry(chat_id: Optional[str], create: bool = False):
    """The state of one chat, or None when there is no chat to key it on.

    Without a chat_id — a temporary chat, or a direct call of
    /api/chat/completions — nothing is kept: the mapping would have no owner and
    would leak from one conversation into the next.
    """

    if not chat_id:
        return None

    store = _STATE.chat_pairs
    entry = store.get(chat_id)

    if entry is None:
        if not create:
            return None
        entry = {"pairs": [], "rebuilt": False}
        store[chat_id] = entry

    store.move_to_end(chat_id)

    max_chats = _CHAT_PAIRS_MAX_CHATS
    try:
        if _active_filter is not None:
            max_chats = max(1, int(_active_filter.valves.chat_mapping_max_chats))
    except Exception:
        pass

    while len(store) > max_chats:
        dropped, _ = store.popitem(last=False)
        logging.warning(
            f"Anymize chat mapping: chat {dropped} dropped, more than "
            f"{max_chats} chats in memory"
        )

    return entry


def _chat_pairs(chat_id: Optional[str]) -> List[Dict[str, Any]]:
    """The hash pairs collected in this chat so far. Never raises."""

    try:
        entry = _chat_entry(chat_id)
        return list(entry["pairs"]) if entry else []
    except Exception as e:
        logging.warning(f"Anymize chat mapping unreadable: {e}")
        return []


def _remember_pairs(chat_id: Optional[str], pairs: List[Dict[str, Any]]) -> int:
    """Add the pairs of one job to the chat. Returns how many were new.

    Deduplicated over (original, placeholder): the same entity is masked again
    in every job, and an alias — a second placeholder for a known original — is
    kept on purpose, so the reverse direction can still resolve it if it ever
    reaches the model.

    Never raises: a mapping that cannot be kept costs the re-masking of the
    history, not the request.
    """

    if not pairs:
        return 0

    try:
        entry = _chat_entry(chat_id, create=True)
        if entry is None:
            return 0

        known = {
            (str(pair.get("original")), str(pair.get("placeholder")))
            for pair in entry["pairs"]
        }

        added = 0
        for pair in pairs:
            if not isinstance(pair, dict):
                continue

            key = (str(pair.get("original")), str(pair.get("placeholder")))
            if pair.get("placeholder") is None or pair.get("original") is None:
                continue
            if key in known:
                continue

            known.add(key)
            entry["pairs"].append(pair)
            added += 1

        return added

    except Exception as e:
        logging.warning(f"Anymize chat mapping could not be updated: {e}")
        return 0


def _alias_placeholders(
    chat_id: Optional[str], pairs: List[Dict[str, Any]]
) -> List[Tuple[str, str]]:
    """New placeholder -> the one this chat already uses for the same original.

    Every job assigns its own placeholders, so the same person becomes
    [[Person-HGCVVW]] in turn 1 and [[Person-QWERTZ]] in turn 3 — two entities
    as far as the model is concerned. The canonical placeholder is the one
    assigned first; the fresh text is rewritten onto it.

    Must run before the new pairs are remembered, otherwise every placeholder is
    its own alias.
    """

    canonical: Dict[str, str] = {}
    for pair in _chat_pairs(chat_id):
        original = pair.get("original")
        placeholder = pair.get("placeholder")
        if original is None or not placeholder:
            continue
        canonical.setdefault(str(original), str(placeholder))

    if not canonical:
        return []

    aliases = {}
    for pair in pairs:
        if not isinstance(pair, dict):
            continue

        original = pair.get("original")
        placeholder = pair.get("placeholder")
        if original is None or not placeholder:
            continue

        known = canonical.get(str(original))
        if known and known != str(placeholder):
            aliases[str(placeholder)] = known

    return sorted(aliases.items(), key=lambda item: len(item[0]), reverse=True)


def _canonical_placeholders(
    chat_id: Optional[str], extra_pairs: Optional[List[Dict[str, Any]]] = None
) -> List[Tuple[str, str]]:
    """Original -> placeholder for this chat, longest original first.

    The direction the outgoing history is masked in. First entry wins, so an
    alias never overwrites the canonical placeholder — and the pairs of the
    chat come before extra_pairs, the ones of the running request.

    Originals shorter than _MIN_MASK_LEN are left out, see there.

    Longest first for the same reason as in _placeholder_map(): a shorter
    original that is part of a longer one must not cut it in half.
    """

    mapping: Dict[str, str] = {}
    for pair in _chat_pairs(chat_id) + list(extra_pairs or []):
        if not isinstance(pair, dict):
            continue
        original = pair.get("original")
        placeholder = pair.get("placeholder")
        if original is None or not placeholder:
            continue

        original = str(original).strip()
        if len(original) < _MIN_MASK_LEN:
            continue

        mapping.setdefault(original, str(placeholder))

    return sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True)


def _mask_text(text: str, mask_map: List[Tuple[str, str]]) -> Tuple[str, List[str]]:
    """Replace every known original in text with its placeholder.

    Runs on the parts of the text between the placeholders that are already
    there: an original such as "Person" would otherwise mask the inside of
    [[Person-HGCVVW]]. Replacements go in as markers first and become
    placeholders at the end, so a later, shorter original cannot match inside a
    placeholder that has just been inserted.

    Idempotent: what is masked no longer contains its original.
    """

    if not text or not mask_map:
        return text, []

    hits: List[str] = []
    markers: List[str] = []

    def mask_chunk(chunk: str) -> str:
        for original, placeholder in mask_map:
            if original not in chunk:
                continue

            marker = f"\x00{len(markers)}\x00"
            markers.append(placeholder)
            chunk = chunk.replace(original, marker)
            hits.append(placeholder)

        return chunk

    parts = []
    last = 0
    for match in _PLACEHOLDER_RE.finditer(text):
        parts.append(mask_chunk(text[last : match.start()]))
        parts.append(match.group(0))
        last = match.end()
    parts.append(mask_chunk(text[last:]))

    masked = "".join(parts)
    for index, placeholder in enumerate(markers):
        masked = masked.replace(f"\x00{index}\x00", placeholder)

    return masked, hits


def _json_mask_map(mask_map: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """The mask map for JSON text: every original in the forms JSON writes it.

    The arguments of a tool call are JSON text, so an original holding a quote,
    a backslash, a newline or — with ensure_ascii — an umlaut is in there only
    escaped. Under the call_tool dispatcher of Tool Search (0.13.0) the real
    arguments are a JSON string inside that JSON, escaped twice. Both levels and
    both escaping styles are covered; for an original of plain ASCII letters all
    of them are the original itself.

    The placeholders need no escaping at any level, so they go in as they are.
    Longest first, for the same reason as in _canonical_placeholders().
    """

    mapping: Dict[str, str] = {}
    for original, placeholder in mask_map:
        for outer_ascii in (False, True):
            once = json.dumps(original, ensure_ascii=outer_ascii)[1:-1]
            mapping.setdefault(once, placeholder)
            for inner_ascii in (False, True):
                twice = json.dumps(once, ensure_ascii=inner_ascii)[1:-1]
                mapping.setdefault(twice, placeholder)

    return sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True)


# Keys under which a tool call keeps its arguments as JSON text. Open WebUI
# 0.13.2 added "original_arguments": prepare_tool_call() normalizes the
# arguments (labels and approval flags stripped, types coerced, re-serialized)
# and keeps the text as the model streamed it — i.e. as stream() returned it,
# with the original values put back in. From 0.13.3 on get_provider_function()
# replays that text instead of "arguments" whenever it is there, so it has to
# be masked too.
TOOL_CALL_ARGUMENT_KEYS = ("arguments", "original_arguments")


def _tool_call_argument_holders(message: Dict[str, Any]):
    """Yield (dict, key) for every tool call argument text of one message.

    stream() puts the original values into the arguments of a tool call so the
    tool can find what it is asked for — and Open WebUI keeps exactly those
    arguments. They come back with the next provider call of the tool loop, and
    with every later turn, in two shapes:

      * message["tool_calls"][i]["function"] — the assistant message built for
        the provider (convert_output_to_messages()),
      * message["output"][i] of type "function_call", plus its
        "provider_function" — the call_tool dispatcher as the model wrote it,
        kept for the replay (0.13.0).

    Each of them may carry the text under every key of TOOL_CALL_ARGUMENT_KEYS.
    Only string values are yielded: a dict of arguments is serialized by Open
    WebUI later and would need a walk of its own.
    """

    def keys_of(holder):
        if isinstance(holder, dict):
            for key in TOOL_CALL_ARGUMENT_KEYS:
                if isinstance(holder.get(key), str):
                    yield holder, key

    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for tool_call in tool_calls:
            if isinstance(tool_call, dict):
                yield from keys_of(tool_call.get("function"))

    output = message.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict) or item.get("type") != "function_call":
                continue
            yield from keys_of(item)
            yield from keys_of(item.get("provider_function"))


def _apply_to_message_text(
    message: Dict[str, Any],
    transform: Callable[[str], Tuple[str, List[str]]],
    json_transform: Optional[Callable[[str], Tuple[str, List[str]]]] = None,
) -> List[str]:
    """Run transform over every piece of text of one message. Returns the hits.

    Covers the three shapes a message text arrives in: "content" as a string,
    "content" as a list of parts (multimodal messages), and the structured
    output blocks the frontend renders from — the same ones outlet() writes to,
    see Filter._output_text_items().

    json_transform, when given, runs over the arguments of every tool call of
    the message, see _tool_call_argument_holders(). It is a transform of its
    own because the arguments are JSON text, see _json_mask_map().
    """

    hits: List[str] = []

    if json_transform is not None:
        for holder, key in _tool_call_argument_holders(message):
            holder[key], hit = json_transform(holder[key])
            hits.extend(hit)

    content = message.get("content")
    if isinstance(content, str):
        message["content"], hit = transform(content)
        hits.extend(hit)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part["text"], hit = transform(part["text"])
                hits.extend(hit)

    for item in Filter._output_text_items(message):
        item["text"], hit = transform(item["text"])
        hits.extend(hit)

    return hits


def _message_text(message: Dict[str, Any]) -> str:
    """Everything of one message that is text, joined. Read only."""

    texts = []

    content = message.get("content")
    if isinstance(content, str):
        texts.append(content)
    elif isinstance(content, list):
        texts.extend(
            part["text"]
            for part in content
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        )

    texts.extend(item["text"] for item in Filter._output_text_items(message))

    # The arguments as well: a rebuilt mapping has to know the originals that
    # only ever reached a tool, and a placeholder in there is as orphaned as
    # one in the text.
    texts.extend(
        holder[key] for holder, key in _tool_call_argument_holders(message)
    )

    return "\n\n".join(text for text in texts if text)


def _last_user_message_text(messages: List[Dict[str, Any]]) -> Optional[str]:
    """The whole text of the last user message, every text part in order.

    Read here instead of through open_webui.utils.misc.get_last_user_message(),
    because process_input() replaces the whole content of that message with
    what comes back from the API — so everything the content holds as text has
    to go there, not just the part the helper of the running Open WebUI
    version considers typed by the user:

      * from 0.14.0 on the helper skips the <attached_files> block that
        add_file_context() puts in front of the message under native function
        calling — the references the model needs to reach the attached files.
        Overwriting the content with the masked rest dropped them; and the
        file names in there are as much PII as the text.
      * up to 0.13.x it returned only the first text part of a list content,
        which with attachments is that very block — the typed text never
        reached the API and was dropped from the message.

    Parts are joined with a blank line. None when there is no user message or
    it holds no text.
    """

    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue

        content = message.get("content")
        if isinstance(content, str):
            return content or None
        if isinstance(content, list):
            texts = [
                part["text"].strip("\n")
                for part in content
                if isinstance(part, dict)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
                and part["text"].strip()
            ]
            return "\n\n".join(texts) or None
        return None

    return None


def _orphan_placeholders(text: str, known: set) -> List[str]:
    """Placeholders in text that no pair can resolve any more.

    Happens when the mapping of a chat is gone — filter reload, restart, another
    worker — while the conversation still carries its placeholders. Nothing can
    be done about it at that point; it is worth a line in the log because the
    user sees [[Person-HGCVVW]] in the answer and nothing else explains it.
    """

    return sorted(
        {
            match.group(0)
            for match in _PLACEHOLDER_RE.finditer(text)
            if match.group(0) not in known
        }
    )


def _split_pending(text: str) -> Tuple[str, str]:
    """Split into the part that can be emitted and the tail to hold back.

    A placeholder arrives in fragments during streaming, so the tail of a chunk
    may be the beginning of one: `[[Per` now, `son-HGCVVW]]` in the next chunk.
    Emitting it right away would hand the model's placeholder to the tool.

    Held back is therefore the last unclosed `[[`, and a single trailing `[`
    whose second bracket may still follow. _PLACEHOLDER_MAX_LEN caps this: an
    unclosed `[[` that long is ordinary text, not a placeholder, and must not
    be held for the rest of the stream.
    """

    start = text.rfind(_PLACEHOLDER_OPEN)
    if (
        start != -1
        and text.find(_PLACEHOLDER_CLOSE, start + len(_PLACEHOLDER_OPEN)) == -1
        and len(text) - start <= _PLACEHOLDER_MAX_LEN
    ):
        return text[:start], text[start:]

    if text.endswith("["):
        return text[:-1], "["

    return text, ""


def _tool_excluded(tool_name: str, raw: Optional[str]) -> bool:
    """True when tool_name matches an entry of the exclusion valve.

    Case-insensitive; entries may use shell wildcards (`*`, `?`, `[...]`) so
    that a whole MCP server can be excluded with one line, e.g. `enaio_*`.
    fnmatchcase() rather than fnmatch(), because the latter additionally
    normalizes by platform rules — both sides are lowercased here already.

    Never raises: a broken pattern must not withhold a tool result.
    """

    name = (tool_name or "").strip().lower()
    if not name:
        return False

    try:
        return any(
            fnmatch.fnmatchcase(name, pattern)
            for pattern in _parse_tool_patterns(raw)
        )
    except Exception as e:
        logging.warning(f"Anymize tool_filter_exclude could not be evaluated: {e}")
        return False


def _filter_enabled(metadata: Optional[Dict[str, Any]]) -> bool:
    """True unless this filter is provably switched off for this request.

    self.toggle only *declares* the filter toggleable; Open WebUI reads it once
    and never writes it back, so the instance attribute cannot tell the state.
    The switch in the chat instead controls which function IDs the frontend
    sends along, and those arrive as metadata["filter_ids"]. Open WebUI applies
    the same rule to decide whether inlet()/outlet() run at all:

        if getattr(function_module, "toggle", None):
            return filter_id in (enabled_filter_ids or set())

    Up to 0.14.0 enabled_filter_ids was metadata["filter_ids"]. From 0.14.1 on
    it is metadata["enabled_filter_ids"]: the switches of the composer plus,
    in a chat with a router model, the default filters (defaultFilterIds) of
    the model the router chose. With such a router the filter runs although
    "filter_ids" does not name it — reading only that key passed every tool
    result through in clear text. Both keys are read; the filter counts as on
    if either names it.

    The tool result never passes through that pipeline — it reaches this module
    through the monkey patch, which is global and knows nothing about the
    request — so the rule has to be applied here a second time.

    Fails closed: an unknown own ID, missing metadata, an Open WebUI version
    without either key or a broken evaluation all count as "on". Anonymizing
    while switched off is a nuisance; handing PII to the model in clear text is
    not.
    """

    if _OWN_FUNCTION_ID is None:
        return True

    try:
        keys = [
            key
            for key in ("enabled_filter_ids", "filter_ids")
            if isinstance(metadata, dict) and key in metadata
        ]
        if not keys:
            return True

        return any(_OWN_FUNCTION_ID in (metadata.get(key) or []) for key in keys)
    except Exception as e:
        logging.warning(f"Anymize could not read the toggle state: {e}")
        return True


async def _anonymize_tool_result(tool_result, arguments: Dict[str, Any]):
    """Hand one tool result to Filter.tool(). Fails closed."""

    if _active_filter is None:
        # No filter instance registered yet — nothing can be anonymized, and
        # withholding the result here would break tool calling for a filter
        # that is not even loaded.
        return tool_result

    try:
        return await _active_filter.tool(
            tool_result,
            __tool_name__=arguments.get("tool_function_name") or "?",
            __metadata__=arguments.get("metadata"),
            __user__=arguments.get("user"),
        )
    except Exception as e:
        # Fail closed: the raw result must never reach the model just because
        # the wrapper itself broke.
        logging.warning(f"Anymize tool interception failed: {e}")
        return (
            f"❌ Anonymization of the result of "
            f"{arguments.get('tool_function_name') or 'the tool'} failed: {e}. "
            f"The result was withheld."
        )


def _check_owui_version() -> None:
    """Log the Open WebUI version, and warn when it is older than supported.

    Open WebUI shows nothing about an installed filter's expectations, so this
    line is the only place an admin can see that the two fit — or do not. Never
    raises: a version that cannot be read is worth a log line, not a dead
    filter.
    """

    try:
        from open_webui.env import VERSION

        parts = tuple(int(n) for n in re.findall(r"\d+", str(VERSION))[:3])
    except Exception as e:
        logging.warning(f"Anymize could not read the Open WebUI version: {e}")
        return

    floor = ".".join(str(n) for n in _MIN_OWUI_VERSION)
    if parts < _MIN_OWUI_VERSION:
        logging.warning(
            f"Anymize {_VERSION}: Open WebUI {VERSION} is older than the "
            f"{floor} this filter needs — there is no request() hook there, and "
            f"a resumed tool approval as well as RAG context would reach the "
            f"model in clear text"
        )
    else:
        logging.warning(
            f"Anymize {_VERSION}: running on Open WebUI {VERSION} "
            f"(needs {floor} or newer)"
        )


def _install_process_tool_result_patch() -> bool:
    """Patch middleware.process_tool_result. Idempotent across reloads."""

    try:
        from open_webui.utils import middleware
    except Exception as e:
        logging.warning(f"Anymize: no tool result interception ({e})")
        return False

    installed = getattr(middleware, "process_tool_result", None)
    if installed is None:
        logging.warning(
            "Anymize: middleware.process_tool_result not found — this Open "
            "WebUI is not supported by this filter (0.11.2 or newer is "
            "required); tool results are NOT anonymized"
        )
        return False

    # Rebuild from the untouched function, so a patch of an earlier module
    # object is replaced instead of wrapped a second time.
    original = _unwrap(installed)

    @functools.wraps(original)
    async def patched(*args, **kwargs):
        # Logged before the original runs, so a call that hangs downstream is
        # still visible in the log.
        arguments = _bind_call(original, args, kwargs)
        _log_tool_call(arguments)

        tool_result, tool_result_files, tool_result_embeds = await original(
            *args, **kwargs
        )
        tool_result = await _anonymize_tool_result(tool_result, arguments)
        return tool_result, tool_result_files, tool_result_embeds

    setattr(patched, _PATCH_FLAG, True)
    setattr(patched, _PATCH_ORIGINAL, original)
    middleware.process_tool_result = patched

    if installed is not original:
        logging.warning(
            "Anymize: replaced the process_tool_result patch of an older version"
        )

    # The ID decides whether the chat switch is read correctly on this path —
    # see _filter_enabled(). It belongs in the log next to the patch it guards.
    logging.warning(
        f"Anymize {_VERSION}: process_tool_result patch installed "
        f"(function id {_OWN_FUNCTION_ID!r})"
    )
    return True


class Filter:
    # Fields kept from each entry of GET /api/status/{job_id}/strings
    HASH_PAIR_FIELDS = (
        "original",
        "hash",
        "prefix_name",
        "placeholder",
    )

    # Fields of a hash pair that may be written to the log. "original" is
    # deliberately not among them: the log line runs on every request in mode
    # "deanonymized", and the original value is exactly the PII this filter
    # keeps away from everything else.
    HASH_PAIR_LOG_FIELDS = (
        "placeholder",
        "hash",
        "prefix_name",
    )

    # Roles whose text is masked again before the conversation goes out. The
    # system prompt is left alone: it comes from the configuration, not from the
    # conversation, and this filter never put anything into it.
    REMASK_ROLES = ("user", "assistant", "tool")

    # Keys used to hand the hash pairs from inlet() to outlet() via __metadata__
    METADATA_HASH_PAIRS_KEY = "_anymize_hash_pairs"
    METADATA_JOB_ID_KEY = "_anymize_job_id"

    # Job IDs of the tool results anonymized during this request, in call
    # order. Kept apart from METADATA_JOB_ID_KEY, which stays the job of the
    # input anonymization done in inlet().
    METADATA_TOOL_JOB_IDS_KEY = "_anymize_tool_job_ids"

    # Per request state of stream(): the tail of every tool call held back
    # because it may still grow into a placeholder, keyed by tool call index.
    METADATA_TOOL_CALL_BUFFER_KEY = "_anymize_tool_call_buffer"

    # Set once stream() has reported that no mapping is available, so the
    # warning is written once per request instead of once per chunk.
    METADATA_NO_PAIRS_LOGGED_KEY = "_anymize_tool_call_no_pairs_logged"

    class Valves(BaseModel):
        backend_url: str = Field(
            default="https://app.anymize.ai",
            description=(
                "Base URL of the anymize backend, without trailing path. "
                "Change only to reach a self-hosted or staging instance."
            ),
        )

        anymize_api_key: str = Field(
            default="",
            description="Your anymize API key (format: anymize_xxxxxxxxxxxxx)",
        )

        language: str = Field(
            default="de",
            description="Language used for anonymization and OCR",
            json_schema_extra={
                "enum": [
                    "de",
                    "en",
                    "fr",
                    "es",
                    "it",
                ]
            },
        )

        label_ids: str = Field(
            default="",
            description=(
                "Comma-separated label IDs sent as 'label_ids' with every "
                "POST /api/anonymize call, restricting which entity types are "
                "detected and masked, e.g. 'PERSON, IBAN'. Values are sent "
                "unchanged, case-sensitive. Empty means the field is omitted "
                "and the backend applies its own default set of labels."
            ),
        )

        input_filter: str = Field(
            "text_anonymization",
            description="Controls how sensitive data in the input is processed before analysis",
            json_schema_extra={
                "enum": [
                    "text_anonymization",
                    "file_anonymization",
                    "text_file_anonymization",
                ]
            },
        )
        output_filter: str = Field(
            "deanonymized",
            description=(
                "Controls how sensitive data is handled in the response output, "
                "and with it everything the original values are needed for: "
                "'deanonymized' fetches the placeholder-to-original mapping after "
                "every anonymization, puts the originals back into the arguments "
                "of a streamed tool call before the tool runs, and back into the "
                "answer. 'anonymized' fetches nothing and leaves every placeholder "
                "in place — including in the tool call arguments."
            ),
            json_schema_extra={
                "enum": [
                    "anonymized",
                    "deanonymized",
                ]
            },
        )

        tool_filter: bool = Field(
            default=True,
            description=(
                "Anonymize the result of every tool call before it reaches the "
                "model. Needs the monkey patch of middleware.process_tool_result "
                "that is installed when this filter loads; tool results never "
                "reach inlet/stream/outlet. If the anonymization fails, the "
                "result is withheld from the model."
            ),
        )

        tool_filter_exclude: str = Field(
            default="",
            description=(
                "Comma-separated tool names whose result is NOT anonymized and "
                "is handed to the model unchanged. Matched against "
                "tool_function_name, case-insensitive, with shell wildcards: "
                "'get_time, enaio_*'. Only effective while tool_filter is on. "
                "WARNING: the result of an excluded tool reaches the model in "
                "clear text. Empty means every tool result is anonymized."
            ),
        )

        history_remasking: bool = Field(
            default=True,
            description=(
                "Mask the whole conversation on the way out, not just the newest "
                "user message. The local context is held de-anonymized, so every "
                "older turn would otherwise reach the model in clear text. Uses "
                "the mapping the chat has collected, without any further API "
                "call; a chat whose mapping is missing is rebuilt with one job. "
                "Off restores the old behaviour: only the last user message is "
                "masked."
            ),
        )

        chat_mapping_max_chats: int = Field(
            default=200,
            description=(
                "How many chats keep their placeholder mapping in memory. The "
                "least recently used chat is dropped first; its old placeholders "
                "can then no longer be resolved and its clear text can no longer "
                "be re-masked. The mapping holds the original values, so this is "
                "also the cap on the PII kept in the process."
            ),
        )

        log_tool_payload: bool = Field(
            default=False,
            description=(
                "Log the result of each tool call before and after anonymization. "
                "WARNING: writes the raw tool result in clear text into the server "
                "log. Off means one compact line per tool result with lengths only."
            ),
        )

        priority: int = Field(
            default=10, description="Filter execution order, Lower values run first"
        )
        pass

    def __init__(self):
        global _active_filter

        # Declares the filter switchable in the chat. Open WebUI reads the
        # attribute once when it builds the filter pipeline and never writes it
        # back, so it stays True even while the filter is switched off — the
        # state of the switch is only readable from metadata["enabled_filter_ids"]
        # and metadata["filter_ids"], see _filter_enabled().
        self.toggle = True
        self.valves = self.Valves()

        # The tool result wrapper lives at module level and reads the valves
        # from here.
        _active_filter = self
        _install_process_tool_result_patch()
        _check_owui_version()
        self.icon = """data:image/svg+xml,%3Csvg%20xmlns%3D%22http%3A%2F%2Fwww.w3.org%2F2000%2Fsvg%22%20viewBox%3D%220%200%20155%20145%22%20role%3D%22img%22%20aria-labelledby%3D%22title%20desc%22%3E%20%3Ctitle%20id%3D%22title%22%3ESchwarze%20Silhouette%20aus%20Hut%20und%20Sonnenbrille%3C%2Ftitle%3E%20%3Cdesc%20id%3D%22desc%22%3ESkalierbare%20SVG-Vektorgrafik%20nach%20der%20Bildvorlage%20mit%20transparentem%20Hintergrund%2C%20schwarzem%20Hut%2C%20breiter%20Krempe%20und%20Sonnenbrille.%3C%2Fdesc%3E%20%3Cg%20fill%3D%22%23000000%22%3E%20%3Cpath%20d%3D%22M42.8%2053.6%20L51.1%2022.0%20C60.2%2020.3%2067.8%2015.2%2076.0%2015.4%20C83.0%2015.6%2091.3%2018.1%2099.1%2021.8%20L107.0%2053.5Z%22%2F%3E%20%3Cpath%20d%3D%22M7.0%2080.2%20C26.8%2072.8%2046.1%2066.7%2065.9%2064.6%20C74.9%2063.6%2083.0%2063.6%2091.8%2064.6%20C110.2%2066.7%20127.7%2072.8%20146.0%2080.1%20Z%22%2F%3E%20%3Cpath%20d%3D%22M32.9%2088.1%20C43.8%2085.0%2056.2%2085.5%2070.1%2088.0%20C69.1%2096.4%2068.0%20106.7%2064.0%20111.0%20C60.2%20115.2%2046.1%20114.9%2041.4%20112.3%20C36.9%20109.8%2035.3%20100.8%2032.9%2088.1Z%22%2F%3E%20%3Cpath%20d%3D%22M121.9%2088.1%20C111.0%2085.0%2098.6%2085.5%2084.7%2088.0%20C85.7%2096.4%2086.8%20106.7%2090.8%20111.0%20C94.6%20115.2%20108.7%20114.9%20113.4%20112.3%20C117.9%20109.8%20119.5%20100.8%20121.9%2088.1Z%22%2F%3E%20%3Cpath%20d%3D%22M68.7%2088.1%20C72.7%2086.8%2077.8%2086.8%2082.0%2088.1%20L82.1%2093.1%20C78.1%2091.7%2073.0%2091.7%2068.9%2093.1Z%22%2F%3E%20%3C%2Fg%3E%20%3C%2Fsvg%3E"""
        pass

    @property
    def base_url(self) -> str:
        """Backend base URL from the valve, trailing slashes removed.

        Resource paths are joined as f"{base_url}{resource}" and already
        start with "/", so a trailing slash in the valve would produce
        "//api/...". A valve emptied in the UI falls back to the default
        rather than sending the requests to a relative path.
        """

        return self.valves.backend_url.strip().rstrip("/") or "https://app.anymize.ai"

    @property
    def _deanonymize(self) -> bool:
        """True when this request needs the original values back.

        output_filter is the single switch: it decides whether the mapping is
        fetched at all, whether stream() restores the arguments of a tool call,
        and whether outlet() restores the answer. Anything else would let the
        two drift apart — a tool called with [[Person-HGCVVW]] because the
        mapping was never fetched is exactly the case this avoids.
        """

        return self.valves.output_filter == "deanonymized"

    async def _anymize_api_request(
        self,
        method: str,
        resource: str,
        body: Dict[str, Any] = {},
        qs: Dict[str, Any] = {},
    ) -> Dict[str, Any]:

        headers = {
            "Authorization": f"Bearer {self.valves.anymize_api_key}",
            "Content-Type": "application/json",
        }

        url = f"{self.base_url}{resource}"

        async with aiohttp.ClientSession() as session:
            if method == "POST":
                async with session.post(
                    url, headers=headers, json=body, params=qs
                ) as response:
                    return await response.json()
            elif method == "GET":
                async with session.get(url, headers=headers, params=qs) as response:
                    return await response.json()

    async def _poll_status(
        self,
        job_id: str,
        max_retries: int = 150,
        retry_interval: int = 500,
        error_message: str = "Anonymization timeout: Process did not complete within expected time",
    ) -> Dict[str, Any]:

        for i in range(max_retries):
            response = await self._get_anonymization_status(job_id)
            if response["status"] == "completed":
                return response
            await asyncio.sleep(retry_interval / 1000)  # Convert ms to seconds

        raise Exception(error_message)

    async def _anonymize_text(
        self,
        text: str,
        language: str = "de",
        label_ids: Optional[List[str]] = None,
    ) -> Dict[str, Any]:

        body: Dict[str, Any] = {
            "text": text,
            "language": language,
        }

        # An empty selection stays out of the body entirely, so the backend
        # keeps applying its own default set of labels.
        if label_ids:
            body["label_ids"] = label_ids

        return await self._anymize_api_request("POST", "/api/anonymize", body)

    async def _get_anonymization_status(self, job_id: str) -> Dict[str, Any]:

        return await self._anymize_api_request("GET", f"/api/status/{job_id}")

    async def _get_hash_pairs(self, job_id: str) -> Dict[str, Any]:

        return await self._anymize_api_request("GET", f"/api/status/{job_id}/strings")

    async def _store_hash_pairs(
        self,
        job_id: str,
        metadata: Optional[Dict[str, Any]] = None,
        is_tool_result: bool = False,
    ) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
        """Fetch the mapping of one job, keep it, and report the aliases.

        Returns the pairs of this job and the placeholders of this job that the
        chat already knows under another name — the caller rewrites the masked
        text onto those, see _alias_placeholders().
        """

        if not self._deanonymize:
            return [], []

        try:
            response = await self._get_hash_pairs(job_id)
        except Exception as e:
            logging.warning(f"Anonymize hash pairs for job {job_id} unavailable: {e}")
            return [], []

        hash_pairs = [
            {field: pair.get(field) for field in self.HASH_PAIR_FIELDS}
            for pair in response.get("hash_pairs", [])
        ]

        # Before the pairs are remembered, or every placeholder is its own alias.
        chat_id = metadata.get("chat_id") if isinstance(metadata, dict) else None
        aliases = _alias_placeholders(chat_id, hash_pairs)
        _remember_pairs(chat_id, hash_pairs)

        if metadata is not None:
            # Append instead of assign: a request runs one anonymization for the
            # user message and one more per tool result, and the pairs of the
            # earlier jobs must survive.
            metadata[self.METADATA_HASH_PAIRS_KEY] = (
                metadata.get(self.METADATA_HASH_PAIRS_KEY) or []
            ) + hash_pairs

            if is_tool_result:
                metadata[self.METADATA_TOOL_JOB_IDS_KEY] = (
                    metadata.get(self.METADATA_TOOL_JOB_IDS_KEY) or []
                ) + [job_id]
            else:
                metadata[self.METADATA_JOB_ID_KEY] = job_id

        if not hash_pairs:
            logging.warning(f"Anonymize hash pairs for job {job_id}: none returned")

        return hash_pairs, aliases

    def _log_hash_pairs(self, metadata: Optional[Dict[str, Any]]) -> None:
        """Log the mapping collected during this request, once, at the end.

        The pairs of every job of the request are written in one place instead
        of one block per anonymization. Nothing was collected in mode
        "anonymized", and then nothing is logged either.

        Without the original values: this line is not behind a valve of its own
        any more, so it would otherwise put the PII of every request into the
        server log — see HASH_PAIR_LOG_FIELDS.
        """

        if metadata is None:
            return

        hash_pairs = metadata.get(self.METADATA_HASH_PAIRS_KEY) or []
        if not hash_pairs:
            return

        job_id = metadata.get(self.METADATA_JOB_ID_KEY)
        tool_job_ids = metadata.get(self.METADATA_TOOL_JOB_IDS_KEY) or []

        pairs = "\n".join(
            "  "
            + ", ".join(
                f"{field}={pair.get(field)!r}"
                for field in self.HASH_PAIR_LOG_FIELDS
            )
            for pair in hash_pairs
        )
        logging.warning(
            f"Anonymize hash pairs of this request "
            f"(input job {job_id}, tool jobs {tool_job_ids}, "
            f"{len(hash_pairs)} entries):\n{pairs}"
        )

    # file anonymization methods
    async def upload_file_from_path_for_ocr(self, file_path: str) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {self.valves.anymize_api_key}"}
        file_name = os.path.basename(file_path)

        async with aiohttp.ClientSession() as session:
            data = aiohttp.FormData()

            with open(file_path, "rb") as file:
                data.add_field("file", file, filename=file_name)
                data.add_field("language", self.valves.language)

                async with session.post(
                    f"{self.base_url}/api/ocr", headers=headers, data=data
                ) as response:
                    return await response.json()

    def get_file_paths(self, body: Dict[str, Any]) -> List[str]:
        try:
            files = body.get("files", [])
            file_paths = []

            for file_entry in files:
                file_info = file_entry.get("file", {})
                file_id = file_info.get("id")
                file_name = file_info.get("filename")

                if file_id and file_name:
                    full_path = os.path.join(UPLOAD_DIR, f"{file_id}_{file_name}")
                    file_paths.append(full_path)
                else:
                    print(f"Missing file_id or filename for file: {file_info}")
            return file_paths
        except (KeyError, TypeError) as e:
            print(f"Error retrieving file paths: {e}")
            return []

    async def process_multiple_files_for_ocr(
        self, file_paths: List[str], event_emitter=None
    ) -> List[Dict[str, Any]]:

        if not file_paths:
            return []

        try:
            upload_tasks = [
                self.upload_file_from_path_for_ocr(file_path)
                for file_path in file_paths
            ]
            upload_responses = await asyncio.gather(
                *upload_tasks, return_exceptions=True
            )

            job_ids = []
            for i, response in enumerate(upload_responses):
                if isinstance(response, Exception):
                    print(f"Failed to upload file {file_paths[i]}: {response}")
                    continue

                job_id = response.get("job_id")
                if job_id:
                    job_ids.append(job_id)
                else:
                    print(f"No job_id returned for file {file_paths[i]}: {response}")

            # Step 3: Poll all job_ids concurrently
            if not job_ids:
                print("No valid job_ids to poll")
                return []

            polling_tasks = [self._poll_status(job_id) for job_id in job_ids]
            results = await asyncio.gather(*polling_tasks, return_exceptions=True)

            # Step 4: Handle polling results
            successful_results = []
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    print(f"Failed to poll job_id {job_ids[i]}: {result}")
                else:
                    successful_results.append(result)

            return successful_results

        except Exception as e:
            print(f"Error processing multiple files: {e}")
            if event_emitter:
                await event_emitter(
                    {
                        "type": "status",
                        "data": {
                            "description": f"❌ Anonymization failed: {str(e)}",
                            "done": True,
                            "hidden": False,
                        },
                    }
                )
            return []

    async def _anonymize_content(
        self,
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
        is_tool_result: bool = False,
        context: str = "",
    ) -> tuple:
        """Anonymize one piece of text end to end: submit, poll, mask.

        Returns the masked text and the completed status response, so the
        caller can still reach fields like "systemprompt". Shared by
        process_input() and tool() so both take the same path.
        """

        response = await self._anonymize_text(
            text,
            self.valves.language,
            _parse_label_ids(self.valves.label_ids),
        )
        job_id = response["job_id"]
        logging.warning(f"Anonymize JobID: {job_id}{context}")

        result = await self._poll_status(job_id)

        # Collects the mapping in __metadata__ and in the chat, and only in mode
        # "deanonymized". The masked text itself always comes from the API and
        # does not depend on it.
        _, aliases = await self._store_hash_pairs(job_id, metadata, is_tool_result)

        logging.warning(
            f"Anonymize job {job_id}: using the anonymized text from the API"
        )
        final_content = result["anonymized_text_raw"]

        # Onto the placeholders this chat already uses: the job knows nothing of
        # the earlier turns and hands out its own names for entities that are
        # long since masked in the history. Two names for one person is one
        # person too many as far as the model is concerned.
        if aliases:
            final_content, replaced = _replace_placeholders(final_content, aliases)
            if replaced:
                logging.warning(
                    f"Anonymize job {job_id}: {len(set(replaced))} placeholder(s) "
                    f"mapped onto the ones this chat already uses"
                )

        return final_content, result

    async def _rebuild_chat_mapping(
        self,
        messages: List[Dict[str, Any]],
        metadata: Optional[Dict[str, Any]],
        chat_id: Optional[str],
    ) -> None:
        """Learn the mapping of a running conversation from its history.

        The mapping lives in the memory of the process, so a filter reload, a
        restart or a second worker leaves a chat that is full of original values
        without one. The history is then sent through one job — not to use its
        masked text, which is thrown away, but for the pairs it returns. The
        masking itself stays local and per message afterwards, so no text has to
        be split apart again.

        Runs once per chat: a conversation that holds no PII at all returns no
        pairs, and that must not buy a job per turn.

        Does not catch: a failed rebuild means the history cannot be masked, and
        inlet() turns that into a failed request rather than a clear text one.
        """

        entry = _chat_entry(chat_id)
        if entry is not None and entry.get("rebuilt"):
            return

        text = "\n\n".join(
            part for part in (_message_text(message) for message in messages) if part
        )
        if not text.strip():
            return

        logging.warning(
            f"Anymize chat {chat_id}: no mapping for a conversation that is "
            f"already running — rebuilding it from {len(messages)} message(s)"
        )
        await self._anonymize_content(
            text, metadata, context=" (rebuilding the mapping of the chat)"
        )

        entry = _chat_entry(chat_id, create=True)
        if entry is not None:
            entry["rebuilt"] = True

    async def _remask_history(
        self,
        body: Dict[str, Any],
        metadata: Optional[Dict[str, Any]] = None,
        skip: Optional[Dict[str, Any]] = None,
        had_mapping: bool = True,
    ) -> None:
        """Mask every message of the conversation but the one just masked.

        outlet() puts the original values back and they stay in the local
        context, which is the point — but that context is sent along with the
        next question. Without this step every earlier turn would reach the
        model in clear text, and only the newest message would be masked at all.

        Works from the mapping of the chat, so it costs no API call and keeps
        the placeholders of every turn identical. Both directions are covered
        that way: a context that holds the original values is masked here, and
        one that still holds placeholders is left as it is and resolved by
        outlet() from the same mapping.
        """

        if not self.valves.history_remasking:
            return

        if not self._deanonymize:
            # Mode "anonymized" never puts anything back, so the stored
            # conversation still carries its placeholders — nothing to mask, and
            # no mapping that could do it.
            return

        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list):
            return

        targets = [
            message
            for message in messages
            if isinstance(message, dict)
            and message is not skip
            and message.get("role") in self.REMASK_ROLES
        ]
        if not targets:
            return

        chat_id = metadata.get("chat_id") if isinstance(metadata, dict) else None
        if not chat_id:
            logging.warning(
                "Anymize: no chat_id for this request — the history keeps "
                "whatever it holds and is not masked again"
            )
            return

        if not had_mapping:
            await self._rebuild_chat_mapping(targets, metadata, chat_id)

        self._mask_messages(targets, metadata, chat_id, "inlet")

    def _mask_messages(
        self,
        targets: List[Dict[str, Any]],
        metadata: Optional[Dict[str, Any]],
        chat_id: str,
        where: str,
        log_orphans: bool = True,
    ) -> None:
        """Mask every known original in targets, in place, from the chat mapping.

        Shared by the two places that hold a conversation which may carry the
        original values: _remask_history() for the history sent along with the
        next question, and request() for everything Open WebUI adds to the body
        afterwards. `where` only names the caller in the log.

        log_orphans belongs to the caller that runs once per request. request()
        runs before every provider call, several times per answer in a tool call
        loop, and would repeat the same line each time.
        """

        # The pairs of this request as well: the chat mapping is the canonical
        # one, but a job of this request may have seen an entity that is not in
        # it yet.
        request_pairs = (
            metadata.get(self.METADATA_HASH_PAIRS_KEY) or []
            if isinstance(metadata, dict)
            else []
        )
        mask_map = _canonical_placeholders(chat_id, request_pairs)
        json_mask_map = _json_mask_map(mask_map)

        masked = 0
        hits: List[str] = []
        if mask_map:
            for message in targets:
                hit = _apply_to_message_text(
                    message,
                    lambda text: _mask_text(text, mask_map),
                    lambda text: _mask_text(text, json_mask_map),
                )
                if hit:
                    masked += 1
                    hits.extend(hit)

            if hits:
                logging.warning(
                    f"Anonymize {where}: {len(set(hits))} value(s) masked again in "
                    f"{masked} message(s) of the history"
                )

        if not log_orphans:
            return

        # What no pair can resolve any more stays visible in the answer, so it
        # is worth a line — this is what a lost mapping looks like from outside.
        known = {placeholder for placeholder, _ in _placeholder_map(metadata)}
        orphans = _orphan_placeholders(
            "\n\n".join(_message_text(message) for message in targets), known
        )
        if orphans:
            logging.warning(
                f"Anonymize {where}: {len(orphans)} placeholder(s) in the history "
                f"that no pair resolves any more: {', '.join(orphans[:10])}"
            )

    async def request(
        self,
        body: dict,
        __metadata__: Optional[Dict[str, Any]] = None,
        __user__: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """Mask the conversation again, right before it goes to the provider.

        From Open WebUI 0.11.2 on this hook runs before every single provider
        call (utils/middleware.py): at the end of process_chat_payload(), when a
        tool approval is resumed — inside drain_approved_tool_calls() up to
        0.11.x, inside resume_tool_calls() before the approved tools run from
        0.12.0 on — and before each continuation of the native tool call and of
        the code interpreter loop. inlet() is none of those places — it runs
        earlier, and a great deal is added to the body after it:

          * the conversation of a resumed tool approval: up to 0.11.x rebuilt
            from the stored chat, with the de-anonymized answer and the user's
            own message in clear text; from 0.12.0 on the paused assistant
            message, appended after inlet(),
          * the <source> blocks of RAG, of knowledge files, of web search and of
            legacy (prompt-based) tool calls,
          * the messages assembled from the output blocks for the next round of
            a tool call — including the arguments of the tool calls, which
            carry the original values stream() put in for the tool, see
            _tool_call_argument_holders(). The tool itself runs on the stored
            output; request() only ever gets copies of these.

        This is therefore the last point at which any of it can still be masked,
        and the reason the monkey patch of drain_approved_tool_calls() this
        filter used to install is gone.

        Local and idempotent: the replacement works from the mapping of the chat
        without an API call, and a message that is already masked stays as it
        is. What the mapping does not know — a name that only ever appeared in a
        RAG document — it cannot mask; see the README.

        The chat switch is not checked here: Open WebUI resolves the filter
        pipeline for "request" through the same get_filter_functions() it uses
        for inlet(), so a filter switched off in the chat is never called.

        Fails closed: the body may hold clear text at this point, so an error
        has to end the request instead of passing it on. Open WebUI turns the
        exception into an error in the chat.
        """

        if not self.valves.history_remasking:
            return body

        if not self._deanonymize:
            # Mode "anonymized" never puts an original value back, so nothing in
            # the body carries one that a mapping could mask.
            return body

        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list):
            return body

        targets = [
            message
            for message in messages
            if isinstance(message, dict) and message.get("role") in self.REMASK_ROLES
        ]

        chat_id = (
            __metadata__.get("chat_id") if isinstance(__metadata__, dict) else None
        )
        if not targets or not chat_id:
            # No chat means no mapping, so there is nothing to mask — a
            # temporary chat and a direct API call end up here.
            return body

        self._mask_messages(
            targets, __metadata__, chat_id, "request", log_orphans=False
        )

        return body

    async def process_input(
        self,
        body,
        input_filter: str,
        event_emitter,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        content_to_anonymize = ""
        system_prompt = ""

        # Read before the first job of this request stores its pairs, otherwise
        # the mapping of a chat that has just lost its own would look complete.
        had_mapping = bool(
            _chat_pairs(metadata.get("chat_id") if isinstance(metadata, dict) else None)
        )

        # Collect content based on input_filter
        if input_filter in ["file_anonymization", "text_file_anonymization"]:
            # Process files
            file_paths = self.get_file_paths(body)
            if file_paths:
                await event_emitter(
                    {
                        "type": "status",
                        "data": {
                            "description": "Processing files...",
                            "done": False,
                            "hidden": False,
                        },
                    }
                )

                ocr_results = await self.process_multiple_files_for_ocr(
                    file_paths, event_emitter
                )
                if ocr_results:
                    file_texts = [
                        result.get("anonymized_text_raw", "")
                        for result in ocr_results
                        if result.get("anonymized_text_raw")
                    ]
                    content_to_anonymize += "\n\n".join(file_texts)
                    system_prompt = ocr_results[0].get("systemprompt", "")

        if input_filter in [
            "text_anonymization",
            "text_file_anonymization",
            "file_anonymization",
        ]:
            # Add text content — all of it, see _last_user_message_text().
            last_message = _last_user_message_text(body["messages"])
            if last_message:
                if content_to_anonymize:  # If we already have file content
                    content_to_anonymize += f"\n\n{last_message}"
                else:
                    content_to_anonymize = last_message

        if not content_to_anonymize:
            # Nothing new to mask, but the history still has to be: the local
            # context holds the original values, see _remask_history().
            await self._remask_history(body, metadata, had_mapping=had_mapping)
            return body

        # Anonymize combined content if we have any
        if content_to_anonymize and input_filter in [
            "text_anonymization",
            "text_file_anonymization",
        ]:
            await event_emitter(
                {
                    "type": "status",
                    "data": {
                        "description": "Anonymizing content...",
                        "done": False,
                        "hidden": False,
                    },
                }
            )

            final_content, result = await self._anonymize_content(
                content_to_anonymize, metadata
            )

            # Combine anonymized content with system prompt
            if result.get("systemprompt"):
                final_content += f"\n\n{result['systemprompt']}"
            elif system_prompt:  # Fallback to OCR system prompt if available
                final_content += f"\n\n{system_prompt}"
        else:
            final_content = content_to_anonymize
            if system_prompt:
                final_content += f"\n\n{system_prompt}"

        # Update the last user message
        masked_message = None
        for message in reversed(body["messages"]):
            if message["role"] == "user":
                message["content"] = final_content
                masked_message = message
                break

        # Everything before it: masked from the mapping of this chat, without
        # another API call.
        await self._remask_history(
            body, metadata, skip=masked_message, had_mapping=had_mapping
        )

        await event_emitter(
            {
                "type": "status",
                "data": {
                    "description": "",
                    "done": False,
                    "hidden": True,
                },
            }
        )

        return body

    async def inlet(
        self,
        body: Dict[str, Any],
        __event_emitter__,
        __metadata__: Optional[Dict[str, Any]] = None,
        __user__: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self.toggle:
            return body

        try:
            return await self.process_input(
                body,
                input_filter=self.valves.input_filter,
                event_emitter=__event_emitter__,
                metadata=__metadata__,
            )

        except Exception as e:

            await __event_emitter__(
                {
                    "type": "status",
                    "data": {
                        "description": f"❌ Anonymization failed: {str(e)}",
                        "done": True,
                        "hidden": False,
                    },
                }
            )

            raise Exception(f"Anonymization failed: {str(e)}")

    async def tool(
        self,
        tool_result: Optional[str],
        __tool_name__: str = "?",
        __metadata__: Optional[Dict[str, Any]] = None,
        __user__: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """Anonymize the result of one tool call before the model sees it.

        Not an Open WebUI hook: it is called from the monkey patch of
        middleware.process_tool_result() installed when this module loads,
        after the original has normalized the result to a string.

        Fails closed. If the anonymization fails, the raw result is replaced by
        an error message instead of being handed to the model in clear text —
        the model then sees a failed tool call and the chat keeps running.
        """

        # Checked first, before any valve: the switch in the chat has to reach
        # this path too, and it is not visible in self.toggle — see
        # _filter_enabled(). Placed before the emitter, so a switched-off filter
        # shows no status in the chat and makes no backend call.
        if not _filter_enabled(__metadata__):
            logging.warning(
                f"Anonymize tool_result skipped: name={__tool_name__} — filter "
                f"switched off for this request, handed to the model unchanged"
            )
            return tool_result

        if not self.toggle or not self.valves.tool_filter:
            return tool_result

        if not isinstance(tool_result, str) or not tool_result.strip():
            return tool_result

        # Checked before the emitter is built: an excluded tool produces no
        # status in the chat at all, exactly as if tool_filter were off.
        if _tool_excluded(__tool_name__, self.valves.tool_filter_exclude):
            if self.valves.log_tool_payload:
                logging.warning(
                    f"Anonymize tool_result skipped: name={__tool_name__} "
                    f"{tool_result!r}"
                )
            else:
                logging.warning(
                    f"Anonymize tool_result skipped: name={__tool_name__} "
                    f"len={len(tool_result)} — excluded by tool_filter_exclude, "
                    f"handed to the model unchanged"
                )
            return tool_result

        # Built from __metadata__ rather than passed in — see _event_emitter_for().
        # Stays None outside a live chat request; every status is then skipped.
        event_emitter = await _event_emitter_for(__metadata__)

        async def status(description: str, done: bool, hidden: bool) -> None:
            if event_emitter is None:
                return
            try:
                await event_emitter(
                    {
                        "type": "status",
                        "data": {
                            "description": description,
                            "done": done,
                            "hidden": hidden,
                        },
                    }
                )
            except Exception as e:
                logging.warning(f"Anonymize tool_result status failed: {e}")

        try:
            if self.valves.log_tool_payload:
                logging.warning(
                    f"Anonymize tool_result before: name={__tool_name__} "
                    f"{tool_result!r}"
                )

            await status(f"Anonymizing result of {__tool_name__}...", False, False)

            final_content, _ = await self._anonymize_content(
                tool_result,
                __metadata__,
                is_tool_result=True,
                context=f" (tool {__tool_name__})",
            )

            # The systemprompt of the status response is deliberately not
            # appended here: it belongs on the user message, where inlet()
            # already put it, not into a role="tool" message.

            if self.valves.log_tool_payload:
                logging.warning(
                    f"Anonymize tool_result after: name={__tool_name__} "
                    f"{final_content!r}"
                )
            else:
                logging.warning(
                    f"Anonymize tool_result: name={__tool_name__} "
                    f"len={len(tool_result)} -> {len(final_content)}"
                )

            await status("", False, True)

            return final_content

        except Exception as e:
            logging.warning(
                f"Anonymize tool_result failed: name={__tool_name__} "
                f"len={len(tool_result)}: {e} — result withheld from the model"
            )
            await status(
                f"❌ Anonymization of the result of {__tool_name__} failed: {e}",
                True,
                False,
            )
            return (
                f"❌ Anonymization of the result of {__tool_name__} failed: {e}. "
                f"The result was withheld."
            )

    def _log_missing_pairs(self, metadata: Optional[Dict[str, Any]]) -> None:
        """Report once per request that no mapping is available.

        Written from stream() and from outlet(), hence the shared one-time
        guard: both fail the same way and for the same reason.
        """

        if isinstance(metadata, dict):
            if metadata.get(self.METADATA_NO_PAIRS_LOGGED_KEY):
                return
            metadata[self.METADATA_NO_PAIRS_LOGGED_KEY] = True

        logging.warning(
            "Anonymize: no hash pairs available for this request — the "
            "placeholders stay in the answer and in the tool call arguments "
            "(the API returned no pairs, or the request for them failed)"
        )

    def _deanonymize_tool_calls(
        self, event: dict, metadata: Optional[Dict[str, Any]]
    ) -> dict:
        """Replace the placeholders in the tool call arguments of one chunk.

        The arguments of a tool call do not arrive at once: Open WebUI collects
        the fragments of delta.tool_calls[].function.arguments by index and only
        then runs the tool. A placeholder can therefore be split across two
        chunks, which is what the buffer is for — see _split_pending(). Moving
        text from one chunk into the next is safe exactly because Open WebUI
        concatenates the fragments; only the sum has to be right.
        """

        if not isinstance(event, dict):
            return event

        choices = event.get("choices")
        if not isinstance(choices, list):
            return event

        # The buffer belongs to the request, not to the instance: Open WebUI
        # keeps one Filter for all users and chats, so instance state would mix
        # up concurrent responses. Without metadata nothing can be carried to
        # the next chunk, and nothing is then held back either.
        can_buffer = isinstance(metadata, dict)
        buffers = (
            metadata.setdefault(self.METADATA_TOOL_CALL_BUFFER_KEY, {})
            if can_buffer
            else {}
        )

        for choice in choices:
            if not isinstance(choice, dict):
                continue

            delta = choice.get("delta")
            delta = delta if isinstance(delta, dict) else None
            raw_entries = delta.get("tool_calls") if delta else None
            entries = (
                [entry for entry in raw_entries if isinstance(entry, dict)]
                if isinstance(raw_entries, list)
                else []
            )

            # A finish reason ends the tool call, so nothing may stay held after
            # this chunk.
            flush = not can_buffer or choice.get("finish_reason") is not None

            if not entries and not (flush and buffers):
                # The ordinary text chunk: nothing to do, and no mapping is
                # built for it.
                continue

            mapping = _placeholder_map(metadata, for_json=True)
            if not mapping:
                # Holding fragments back would only delay them, so everything is
                # emitted as it is and the placeholders reach the tool.
                self._log_missing_pairs(metadata)
                flush = True

            replaced = []
            names = []
            for entry in entries:
                function = entry.get("function")
                if not isinstance(function, dict):
                    continue

                fragment = function.get("arguments")
                if not isinstance(fragment, str):
                    continue

                index = entry.get("index", 0)
                pending = buffers.pop(index, "") + fragment
                pending, hit = _replace_placeholders(pending, mapping)
                replaced.extend(hit)

                if function.get("name"):
                    names.append(str(function["name"]))

                emit, hold = (pending, "") if flush else _split_pending(pending)
                function["arguments"] = emit
                if hold:
                    buffers[index] = hold

            if flush and buffers:
                # A tail of an earlier chunk is still held while the stream ends
                # here. It is appended as its own delta entry, which Open WebUI
                # merges into the same tool call by index.
                leftovers = [
                    {"index": index, "function": {"arguments": buffers.pop(index)}}
                    for index in sorted(buffers, key=str)
                ]

                if delta is None:
                    delta = {}
                    choice["delta"] = delta

                existing = delta.get("tool_calls")
                delta["tool_calls"] = (
                    existing if isinstance(existing, list) else []
                ) + leftovers

            if replaced:
                logging.warning(
                    f"Anonymize tool_call: name={', '.join(names) or '?'} "
                    f"placeholders replaced with their original values: "
                    f"{', '.join(sorted(set(replaced)))}"
                )

        return event

    async def stream(
        self,
        event: dict,
        __event_emitter__=None,
        __metadata__: Optional[Dict[str, Any]] = None,
        __user__: Optional[Dict[str, Any]] = None,
    ) -> dict:
        """De-anonymize the arguments of a streamed tool call, pass on the rest.

        The model only ever sees masked text, so it puts placeholders into the
        arguments of a tool call as well — the tool would then be called with
        `[[Person-HGCVVW]]` instead of the real value. This is the last point
        before Open WebUI assembles the arguments and runs the tool.

        The de-anonymization of the visible answer stays in outlet(); the chunks
        of the answer text pass through here untouched.

        Fails open: on any error the chunk is passed on unchanged. A placeholder
        reaching the tool is a failed tool call, not a leak, while a raising
        stream filter would break every response.

        Every parameter but the event has a default because it is not
        guaranteed which extras Open WebUI injects on the stream path.
        """

        if not self.toggle or not self._deanonymize:
            return event

        try:
            return self._deanonymize_tool_calls(event, __metadata__)
        except Exception as e:
            logging.warning(
                f"Anonymize tool_call de-anonymization failed: {e} — chunk passed "
                f"on unchanged"
            )
            return event

    @staticmethod
    def _output_text_items(message: Dict[str, Any]):
        """Yield the text items of the structured output blocks of a message.

        The frontend renders an assistant message from message["output"] and
        falls back to message["content"] only when there are none
        (ContentRenderer.svelte: `{#if output?.length}`). A streamed answer
        always carries those blocks, so writing content alone leaves the
        placeholders on screen and only fixes the stored message. The backend
        compares and persists content and output separately, so both are
        written. Adapted from the proof of concept in hook_logger.py.

        Every layer is checked before it is entered: this structure comes from
        the frontend and changes between Open WebUI versions.
        """

        output = message.get("output")
        if not isinstance(output, list):
            return

        for block in output:
            if not isinstance(block, dict) or block.get("type") != "message":
                continue

            items = block.get("content")
            if not isinstance(items, list):
                continue

            for item in items:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "output_text"
                    and isinstance(item.get("text"), str)
                ):
                    yield item

    def _deanonymize_message(
        self, message: Dict[str, Any], mapping: List[Tuple[str, str]]
    ) -> Tuple[List[str], str]:
        """Replace the placeholders of one assistant message in place.

        Every text item is replaced for itself, so the blocks keep their order
        and their number — a tool or reasoning block between two message blocks
        stays where the frontend put it.

        content and the output blocks are both rewritten, and that is all this
        filter has to do: Open WebUI compares the outlet result against the
        stored message and writes back whatever changed — content, output and
        the previous text as originalContent (utils/middleware.py,
        outlet_filter_handler). The stored chat therefore holds the clear text
        from here on, which is the point — inlet() masks it again for the next
        turn, see _remask_history().

        Returns the placeholders that were hit and a note for the log line.
        """

        replaced = []

        content = message.get("content")
        if isinstance(content, str):
            message["content"], hit = _replace_placeholders(content, mapping)
            replaced.extend(hit)

        items = 0
        for item in self._output_text_items(message):
            item["text"], hit = _replace_placeholders(item["text"], mapping)
            replaced.extend(hit)
            items += 1

        return replaced, f"content + {items} output text item(s)"

    def _prefix_assistant_text(self, message: Dict[str, Any], prefix: str) -> None:
        """Put a prefix in front of the answer, in content and on screen.

        Only in front of the first text item: the prefix is one message about
        the whole answer, not one per block.
        """

        message["content"] = f"{prefix}{message.get('content') or ''}"

        item = next(self._output_text_items(message), None)
        if item is not None:
            item["text"] = f"{prefix}{item['text']}"

    async def outlet(
        self,
        body: dict,
        __event_emitter__,
        __metadata__: Optional[Dict[str, Any]] = None,
        __user__: Optional[dict] = None,
    ) -> dict:
        if not self.toggle:
            return body

        # Own try/except and placed before the de-anonymization: the table is
        # logged even when the replacement below fails, and a broken log line
        # never costs the response.
        try:
            self._log_hash_pairs(__metadata__)
        except Exception as e:
            logging.warning(f"Anonymize hash pair logging failed: {e}")

        try:
            if self._deanonymize:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": "De-anonymizing content....",
                            "done": False,
                            "hidden": False,
                        },
                    }
                )

                # Replaced locally from the pairs of this request, without
                # asking the backend: they hold every original value already,
                # the answer stays in the house, and the mapping still works
                # once the job itself is gone.
                mapping = _placeholder_map(__metadata__)
                if not mapping:
                    self._log_missing_pairs(__metadata__)

                for message in reversed(body["messages"]):
                    if message.get("role") != "assistant":
                        continue

                    replaced, note = self._deanonymize_message(message, mapping)
                    if replaced:
                        logging.warning(
                            f"Anonymize outlet: "
                            f"{len(set(replaced))} placeholder(s) restored in the "
                            f"answer ({note})"
                        )

                    break

                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": "",
                            "done": True,
                            "hidden": True,
                        },
                    }
                )

            return body

        except Exception as e:
            # Own try/except: the emitter may well be what raised above, and a
            # status that cannot be shown must not cost the answer as well.
            try:
                await __event_emitter__(
                    {
                        "type": "status",
                        "data": {
                            "description": f"❌ De-anonymization failed: {str(e)}",
                            "done": True,
                            "hidden": False,
                        },
                    }
                )
            except Exception as emitter_error:
                logging.warning(f"Anonymize outlet status failed: {emitter_error}")

            # .get(): a missing key may well be what raised above, and the
            # error path must not raise a second time.
            for message in reversed(body.get("messages", [])):
                if message.get("role") == "assistant":
                    self._prefix_assistant_text(
                        message,
                        f"❌ De-anonymization failed: {str(e)}\n\nOriginal response: ",
                    )
                    break

            return body
