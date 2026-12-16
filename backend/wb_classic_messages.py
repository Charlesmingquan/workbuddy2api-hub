"""Messages protocol conversion and streaming. See wb_proxy for runtime composition."""

import json
import wb_workers
import uuid
import wb_settings
import wb_webtools


def initialize(runtime):
    global app
    app = runtime



# ---------------------------------------------------------------------------
# Anthropic Messages API (/v1/messages) <-> Chat Completions
# ---------------------------------------------------------------------------
def anthropic_error_type(status):
    """Map an HTTP status to the Anthropic error.type vocabulary."""
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = 500
    if status in (400, 422):
        return "invalid_request_error"
    if status == 401:
        return "authentication_error"
    if status == 403:
        return "permission_error"
    if status == 404:
        return "not_found_error"
    if status == 429:
        return "rate_limit_error"
    if status in (503, 529):
        return "overloaded_error"
    return "api_error"


def anthropic_error_obj(status, message, error_type=None):
    return {
        "type": "error",
        "error": {
            "type": error_type or app.anthropic_error_type(status),
            "message": str(message or "upstream error"),
        },
    }


def anthropic_sse_frame(event, payload):
    body = dict(payload or {})
    body["type"] = event
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return ("event: %s\ndata: %s\n\n" % (event, raw)).encode("utf-8")


def _anthropic_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    return ""


def _anthropic_json_text(value):
    if value is None:
        return "{}"
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        return "{}"


def _anthropic_parse_tool_input(value):
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        if not value:
            return {}
        try:
            parsed = json.loads(value)
        except Exception:
            return {"raw": value}
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    return {"value": value}


def _anthropic_content_to_text(value, is_error=None):
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        parts = []
        for item in value:
            if not isinstance(item, dict):
                continue
            typ = str(item.get("type") or "")
            if typ == "image":
                part = app._anthropic_image_part(item)
                parts.append(app._anthropic_text((part.get("image_url") or {}).get("url")))
            elif typ == "document":
                parts.append(app._anthropic_document_text(item))
            else:
                parts.append(app._anthropic_block_text(item))
        text = "".join(parts)
    elif isinstance(value, dict):
        text = app._anthropic_block_text(value)
    else:
        text = app._anthropic_text(value)
    if is_error is True:
        return "error: " + text
    return text


def _anthropic_block_text(block):
    if not isinstance(block, dict):
        return ""
    if "text" in block:
        return app._anthropic_text(block.get("text"))
    if "content" in block:
        return app._anthropic_content_to_text(block.get("content"))
    return ""


def _anthropic_tool_result_content(value, is_error=None):
    """Build a tool body without flattening images into base64 text.

    A tool_result containing an image must keep the structured image_url
    part: upstream bills a data URL as text at roughly one token per
    character, so one screenshot can push a long context past the limit
    (code 11115). Pure-text results still collapse to one string, which is
    the cheapest form and the existing behaviour.
    """
    if not isinstance(value, list):
        return app._anthropic_content_to_text(value, is_error)
    parts = []
    has_image = False
    for item in value:
        if not isinstance(item, dict):
            if isinstance(item, str):
                parts.append({"type": "text", "text": item})
            continue
        typ = str(item.get("type") or "")
        if typ == "image":
            part = app._anthropic_image_part(item)
            url = (part.get("image_url") or {}).get("url")
            if url:
                has_image = True
                parts.append(part)
            else:
                parts.append({"type": "text", "text": "[image omitted: no data]"})
        elif typ == "document":
            parts.append({"type": "text", "text": app._anthropic_document_text(item)})
        else:
            text = app._anthropic_block_text(item)
            if text:
                parts.append({"type": "text", "text": text})
    if not has_image:
        joined = "".join(p.get("text", "") for p in parts
                         if p.get("type") == "text")
        return ("error: " + joined) if is_error is True else joined
    if is_error is True:
        parts.insert(0, {"type": "text", "text": "error:"})
    return parts


def _anthropic_image_part(block):
    source = block.get("source") if isinstance(block, dict) else None
    url = ""
    if isinstance(source, dict):
        stype = str(source.get("type") or "")
        if stype == "base64":
            media = app._anthropic_text(source.get("media_type") or "image/png")
            data = app._anthropic_text(source.get("data"))
            url = "data:%s;base64,%s" % (media, data)
        elif stype == "url":
            url = app._anthropic_text(source.get("url"))
        elif stype == "file":
            url = app._anthropic_text(source.get("file_id") or source.get("url"))
    return {"type": "image_url", "image_url": {"url": url}}


def _anthropic_document_text(block):
    if not isinstance(block, dict):
        return ""
    title = app._anthropic_text(block.get("title"))
    source = block.get("source") if isinstance(block.get("source"), dict) else {}
    stype = str(source.get("type") or "")
    body = ""
    if stype == "text":
        body = app._anthropic_text(source.get("data"))
    elif stype == "content":
        body = app._anthropic_content_to_text(source.get("content"))
    elif stype == "base64":
        media = app._anthropic_text(source.get("media_type") or "application/octet-stream")
        body = "[document %s omitted]" % media
    elif stype == "url":
        body = app._anthropic_text(source.get("url"))
    elif stype == "file":
        body = app._anthropic_text(source.get("file_id") or source.get("url"))
    if title:
        return title + "\n" + body
    return body


def _anthropic_system_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if not isinstance(item, dict):
                continue
            text = app._anthropic_text(item.get("text"))
            if text:
                parts.append(text)
        return "\n".join(parts)
    return ""


def _anthropic_tool_choice(value):
    if isinstance(value, str):
        val = value.strip().lower()
        return {"auto": "auto", "any": "required", "none": "none",
                "required": "required"}.get(val, val)
    if isinstance(value, dict):
        typ = str(value.get("type") or "").strip().lower()
        if typ == "auto":
            return "auto"
        if typ == "any":
            return "required"
        if typ == "none":
            return "none"
        if typ == "tool":
            return {"type": "function",
                    "function": {"name": app._anthropic_text(value.get("name"))}}
    return None


def anthropic_tools_to_chat(tools):
    out = []
    skipped = []
    if not isinstance(tools, list):
        return out, skipped
    for item in tools:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("function"), dict):
            out.append(item)
            continue
        name = app._anthropic_text(item.get("name") or item.get("type"))
        schema = item.get("input_schema")
        if schema is None:
            schema = item.get("parameters")
        if schema is None:
            if name:
                skipped.append(name)
            continue
        fn = {"name": name}
        if item.get("description") is not None:
            fn["description"] = item.get("description")
        fn["parameters"] = schema
        out.append({"type": "function", "function": fn})
    return out, skipped


def anthropic_effort_from_messages(payload):
    if not isinstance(payload, dict):
        return None
    output_config = payload.get("output_config")
    if isinstance(output_config, dict):
        effort = app._anthropic_text(output_config.get("effort")).strip()
        if effort:
            return effort
    thinking = payload.get("thinking")
    if not isinstance(thinking, dict):
        return None
    typ = app._anthropic_text(thinking.get("type")).strip().lower()
    if typ == "disabled":
        return "none"
    if typ != "enabled":
        return None
    try:
        budget = int(thinking.get("budget_tokens") or 0)
    except (TypeError, ValueError):
        return None
    if budget <= 0:
        return None
    if budget >= 32000:
        return "xhigh"
    if budget >= 16000:
        return "high"
    if budget >= 8000:
        return "medium"
    return "low"


def _anthropic_blocks_to_messages(role, blocks):
    tool_calls = []
    tool_messages = []
    content_parts = []
    texts = []
    has_non_text = False
    for block in blocks:
        if not isinstance(block, dict):
            continue
        typ = str(block.get("type") or "")
        if typ in ("thinking", "redacted_thinking"):
            continue
        if typ in ("tool_use", "server_tool_use"):
            tool_calls.append({
                "id": app._anthropic_text(block.get("id")),
                "type": "function",
                "function": {
                    "name": app._anthropic_text(block.get("name")),
                    "arguments": app._anthropic_json_text(block.get("input")),
                },
            })
            continue
        if typ == "tool_result":
            tool_messages.append({
                "role": "tool",
                "tool_call_id": app._anthropic_text(block.get("tool_use_id")),
                "content": app._anthropic_tool_result_content(block.get("content"),
                                                          block.get("is_error")),
            })
            continue
        if typ == "image":
            part = app._anthropic_image_part(block)
            if not (part.get("image_url") or {}).get("url"):
                continue
            has_non_text = True
            content_parts.append(part)
            continue
        if typ == "document":
            has_non_text = True
            content_parts.append({"type": "text", "text": app._anthropic_document_text(block)})
            continue
        text = app._anthropic_block_text(block)
        texts.append(text)
        content_parts.append({"type": "text", "text": text})
    out = list(tool_messages)
    if not tool_calls and not texts and not has_non_text:
        return out
    msg = {"role": role or "user"}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    if has_non_text:
        msg["content"] = content_parts
    elif texts:
        msg["content"] = "".join(texts)
    else:
        msg["content"] = ""
    out.append(msg)
    return out


def messages_to_chat(payload):
    """Translate an Anthropic Messages request into Chat Completions."""
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    model = app._anthropic_text(payload.get("model")).strip()
    if not model:
        raise ValueError("model is required")
    messages_in = payload.get("messages")
    if not isinstance(messages_in, list):
        raise ValueError("messages must be a list")
    if not messages_in:
        raise ValueError("messages must not be empty")
    chat = {"model": model, "messages": []}
    for key in ("temperature", "top_p"):
        if payload.get(key) is not None:
            chat[key] = payload[key]
    if payload.get("max_tokens") is not None:
        chat["max_tokens"] = payload["max_tokens"]
    else:
        default_max = app.model_default_max_output_tokens(model)
        if default_max:
            chat["max_tokens"] = default_max
    if payload.get("stream") is not None:
        chat["stream"] = bool(payload.get("stream"))
    stops = payload.get("stop_sequences")
    if isinstance(stops, list) and stops:
        chat["stop"] = stops
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and metadata.get("user_id") is not None:
        chat["user"] = metadata.get("user_id")
    tools, skipped = app.anthropic_tools_to_chat(payload.get("tools"))
    if tools:
        chat["tools"] = tools
    choice = app._anthropic_tool_choice(payload.get("tool_choice"))
    if choice is not None:
        chat["tool_choice"] = choice
    raw_choice = payload.get("tool_choice")
    if isinstance(raw_choice, dict) and raw_choice.get("disable_parallel_tool_use") is True:
        chat["parallel_tool_calls"] = False
    effort = app.anthropic_effort_from_messages(payload)
    if effort:
        chat["reasoning_effort"] = effort
    elif wb_settings.has_explicit_reasoning(payload):
        chat["_explicit_reasoning"] = True
    messages = []
    system = app._anthropic_system_text(payload.get("system"))
    if skipped:
        note = ("These Anthropic server tools are not available here: "
                + ", ".join(skipped) + ". Do not call them.")
        system = (system + "\n" + note) if system else note
    if system:
        messages.append({"role": "system", "content": system})
    messages.extend(wb_workers.task("messages", _convert_message_items, messages_in))
    chat["messages"] = messages
    return chat


def _convert_message_items(messages_in):
    messages = []
    for index, item in enumerate(messages_in):
        if not isinstance(item, dict):
            continue
        role = app._anthropic_text(item.get("role")).strip() or "user"
        content = item.get("content")
        if role in ("system", "developer"):
            # Claude Code >= 2.1.286 turns on Anthropic's mid-conversation
            # system beta and carries system messages inside `messages`. The
            # upstream knows the system role, so keep the message where the
            # client put it rather than failing the whole request.
            text = app._anthropic_system_text(content) or app._anthropic_content_to_text(content)
            if text:
                messages.append({"role": "system", "content": text})
            continue
        if role not in ("user", "assistant"):
            raise ValueError(
                "messages[%d].role %r must be user or assistant; "
                "pass a system prompt in the top-level system field" % (index, role))
        if isinstance(content, str):
            messages.append({"role": role, "content": content})
        elif isinstance(content, list):
            messages.extend(app._anthropic_blocks_to_messages(role, content))
        elif content is not None:
            text = app._anthropic_text(content)
            if text:
                messages.append({"role": role, "content": text})
    return messages


def _anthropic_usage(usage):
    out = {
        "input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "output_tokens": 0,
    }
    if not isinstance(usage, dict):
        return out

    def _as_int(value):
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    prompt_tokens = _as_int(usage.get("prompt_tokens"))
    out["output_tokens"] = _as_int(usage.get("completion_tokens"))
    cached = usage.get("prompt_cache_hit_tokens")
    if cached is None:
        cached = app._best_cached_tokens(usage)
    cache_read = _as_int(cached)
    cache_creation = _as_int(usage.get("prompt_cache_write_tokens"))
    out["cache_read_input_tokens"] = cache_read
    out["cache_creation_input_tokens"] = cache_creation
    # The upstream reports an OpenAI-style prompt_tokens that already counts the
    # cached prefix (cache hits are billed as part of the input). Anthropic
    # clients size the context window as
    # input_tokens + cache_read_input_tokens + cache_creation_input_tokens, so
    # echoing that total as input_tokens counts the cache twice and makes the
    # window look fuller than it is. Report the real, uncached input instead.
    out["input_tokens"] = max(0, prompt_tokens - cache_read - cache_creation)
    service_tier = usage.get("service_tier")
    if service_tier:
        out["service_tier"] = service_tier
    return out


def _anthropic_message_id(value):
    value = app._anthropic_text(value)
    if not value:
        return app._new_id("msg_")
    return value if value.startswith("msg_") else "msg_" + value


def _anthropic_stop_reason(finish_reason):
    value = str(finish_reason or "").strip().lower()
    if value == "length":
        return "max_tokens"
    if value in ("tool_calls", "function_call"):
        return "tool_use"
    if value in ("content_filter", "refusal"):
        return "refusal"
    return "end_turn"


def chat_to_messages(obj):
    """Fold one Chat Completions object into an Anthropic Messages object."""
    if not isinstance(obj, dict):
        obj = {}
    choices = obj.get("choices") if isinstance(obj.get("choices"), list) else []
    message = {}
    finish = ""
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
        finish = choices[0].get("finish_reason") or ""
    content = []
    # The upstream thinking trace becomes a native thinking block so clients
    # such as Claude Code can render it; the request side drops incoming
    # thinking blocks, so nothing unsigned ever reaches the upstream.
    reasoning = app._anthropic_text(message.get("reasoning_content"))
    if reasoning:
        content.append({"type": "thinking", "thinking": reasoning})
    text = message.get("content")
    if isinstance(text, list):
        text = "".join(app._anthropic_block_text(part) for part in text if isinstance(part, dict))
    text = app._anthropic_text(text)
    if text:
        content.append({"type": "text", "text": text})
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list):
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            content.append({
                "type": "tool_use",
                "id": app._anthropic_text(call.get("id")) or app._new_id("toolu_"),
                "name": app._anthropic_text(fn.get("name")),
                "input": app._anthropic_parse_tool_input(fn.get("arguments")),
            })
    return {
        "id": app._anthropic_message_id(obj.get("id")),
        "type": "message",
        "role": "assistant",
        "model": app._anthropic_text(obj.get("model")),
        "content": content,
        "stop_reason": app._anthropic_stop_reason(finish),
        "stop_sequence": None,
        "usage": app._anthropic_usage(obj.get("usage")),
    }


def _anthropic_estimate_chat_tokens(chat):
    values = []
    if isinstance(chat, dict):
        for msg in chat.get("messages") or []:
            if isinstance(msg, dict):
                values.append(app._anthropic_json_text(msg.get("content")))
                for call in msg.get("tool_calls") or []:
                    if isinstance(call, dict):
                        values.append(app._anthropic_json_text(call))
        for tool in chat.get("tools") or []:
            values.append(app._anthropic_json_text(tool))
    return sum(app.estimate_tokens(value) for value in values if value)


def _parse_gemini_path(path):
    """``/v1beta/models/{model}:{action}`` → (model, action)。"""
    prefix = "/v1beta/models/"
    if not isinstance(path, str) or not path.startswith(prefix):
        return "", ""
    rest = path[len(prefix):]
    model, _, action = rest.partition(":")
    return model.strip(), action.strip()


def _web_blocks_from_call(call, result):
    """一次工具执行 → server_tool_use + web_search_tool_result 两个原生块。"""
    try:
        args = json.loads(call.get("arguments") or "{}")
    except Exception:
        args = {}
    if not isinstance(args, dict):
        args = {}
    tool_id = "srvtoolu_%s" % uuid.uuid4().hex[:24]
    use = {
        "type": "server_tool_use",
        "id": tool_id,
        "name": call.get("name") or "web_search",
        "input": args,
    }
    rows = wb_webtools.sources_from_result(result)
    content = [{"type": "web_search_result", "title": row.get("title") or "",
                "url": row.get("url") or ""} for row in rows]
    result_block = {"type": "web_search_tool_result", "tool_use_id": tool_id,
                    "content": content}
    return [use, result_block]


def _execute_web_tool(name, arguments, ctx=None):
    """优先走 web 网关的 registry；未接管时回退到 wb_webtools 的本地执行器。

    识别与接管条件都在 wb_webgateway.execute_tool 里判断（含旧开关
    ``local_web_tools``），这里只负责回退，保证未启用时行为与 v2.1.3 一致。
    """
    try:
        import wb_webgateway

        handled = wb_webgateway.execute_tool(name, arguments, ctx)
        if handled is not None:
            return handled
    except Exception as exc:
        try:
            app.log("web gateway: execute_tool failed: %s" % exc, level="WARN",
                tag="webgateway")
        except Exception:
            pass
    return wb_webtools.execute(name, arguments)


def _web_meta_frames(meta):
    """预检索的两个原生块（server_tool_use / web_search_tool_result）。"""
    try:
        import wb_webgateway.protocols.anthropic as web_anthropic

        return web_anthropic.stream_prefix_frames(meta, app.anthropic_sse_frame)
    except Exception:
        return []


def stream_messages_events(raw_iter, model, holder=None, web_meta=None):
    """Yield Anthropic Messages SSE frames from a chat-completions SSE stream.

    ``web_meta`` 非空时，在 message_start 之后先补出 server_tool_use 与
    web_search_tool_result 两个块，并把后续块的起始索引推到 2。
    """
    holder = holder if isinstance(holder, dict) else {}
    state = {
        "started": False,
        "done": False,
        "failed": False,
        "id": "",
        "model": model,
        "stop": "end_turn",
        "thinking_open": False,
        "thinking_idx": None,
        "text_open": False,
        "text_idx": None,
        "next": 2 if web_meta else 0,
        "tools": {},
        "tool_order": [],
        "usage": None,
    }

    def usage_payload():
        return app._anthropic_usage(state.get("usage"))

    def ensure_start(chunk=None):
        if state["started"]:
            return []
        state["started"] = True
        if isinstance(chunk, dict):
            state["id"] = app._anthropic_text(chunk.get("id"))
            # `model` is the client-facing id. Do not let the outbound intl
            # alias (-sg) leak into the Anthropic response.
            state["model"] = model
        frames = [app.anthropic_sse_frame("message_start", {
            "message": {
                "id": app._anthropic_message_id(state["id"]),
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": state["model"],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
        })]
        if web_meta:
            frames.extend(app._web_meta_frames(web_meta))
        return frames

    def ensure_thinking():
        frames = []
        if not state["thinking_open"]:
            state["thinking_idx"] = state["next"]
            state["next"] += 1
            state["thinking_open"] = True
            frames.append(app.anthropic_sse_frame("content_block_start", {
                "index": state["thinking_idx"],
                "content_block": {"type": "thinking", "thinking": ""},
            }))
        return frames

    def ensure_text():
        frames = []
        if not state["text_open"]:
            if state["thinking_open"]:
                state["thinking_open"] = False
                frames.append(app.anthropic_sse_frame(
                    "content_block_stop", {"index": state["thinking_idx"]}))
            state["text_idx"] = state["next"]
            state["next"] += 1
            state["text_open"] = True
            frames.append(app.anthropic_sse_frame("content_block_start", {
                "index": state["text_idx"],
                "content_block": {"type": "text", "text": ""},
            }))
        return frames

    for line in app.iter_sse_lines(raw_iter):
        if state["done"] or state["failed"]:
            break
        data = app.strip_data_prefix(line.decode("utf-8", "replace"))
        if not data:
            continue
        if data == "[DONE]":
            break
        try:
            chunk = wb_workers.decode_event(data)
        except Exception:
            continue
        failure = app._sse_error_fields(chunk)
        if failure:
            message, code = failure
            status = app._sse_error_status(code)
            state["failed"] = True
            if isinstance(holder, dict):
                holder["failed"] = True
                holder["error_status"] = status
            yield app.anthropic_sse_frame("error", {
                "error": {
                    "type": app.anthropic_error_type(status),
                    "message": ("%s (code %s)" % (message, code)) if status == 400 else message,
                }
            })
            return
        for frame in ensure_start(chunk):
            yield frame
        # Capture usage before the choices guard: the final upstream frame
        # carries both the usage block and the finish_reason (and no delta),
        # so skipping it here would zero out every streaming usage row.
        if isinstance(chunk.get("usage"), dict):
            state["usage"] = chunk["usage"]
        choices = chunk.get("choices") if isinstance(chunk.get("choices"), list) else []
        if not choices:
            continue
        choice = choices[0] if isinstance(choices[0], dict) else {}
        delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
        # Upstream thinking trace (deepseek-style reasoning_content) becomes
        # native thinking blocks so the client can display the reasoning.
        reason = delta.get("reasoning_content")
        if isinstance(reason, str) and reason:
            for frame in ensure_thinking():
                yield frame
            yield app.anthropic_sse_frame("content_block_delta", {
                "index": state["thinking_idx"],
                "delta": {"type": "thinking_delta", "thinking": reason},
            })
        text = delta.get("content")
        if isinstance(text, str) and text:
            for frame in ensure_text():
                yield frame
            yield app.anthropic_sse_frame("content_block_delta", {
                "index": state["text_idx"],
                "delta": {"type": "text_delta", "text": text},
            })
        for call in delta.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            try:
                idx = int(call.get("index") or 0)
            except (TypeError, ValueError):
                idx = 0
            entry = state["tools"].get(idx)
            if entry is None:
                entry = {"idx": idx, "block": None, "id": "", "name": "", "opened": False}
                state["tools"][idx] = entry
                state["tool_order"].append(idx)
            if call.get("id"):
                entry["id"] = app._anthropic_text(call.get("id"))
            fn = call.get("function") if isinstance(call.get("function"), dict) else {}
            if fn.get("name"):
                entry["name"] = app._anthropic_text(fn.get("name"))
            args = fn.get("arguments") if fn.get("arguments") is not None else ""
            if not entry["opened"] and (entry["id"] or entry["name"] or args):
                if state["thinking_open"]:
                    state["thinking_open"] = False
                    yield app.anthropic_sse_frame("content_block_stop", {"index": state["thinking_idx"]})
                if state["text_open"]:
                    state["text_open"] = False
                    yield app.anthropic_sse_frame("content_block_stop", {"index": state["text_idx"]})
                entry["opened"] = True
                entry["block"] = state["next"]
                state["next"] += 1
                if not entry["id"]:
                    entry["id"] = "toolu_" + str(idx)
                yield app.anthropic_sse_frame("content_block_start", {
                    "index": entry["block"],
                    "content_block": {
                        "type": "tool_use",
                        "id": entry["id"],
                        "name": entry["name"],
                        "input": {},
                    },
                })
            if entry["opened"] and args:
                yield app.anthropic_sse_frame("content_block_delta", {
                    "index": entry["block"],
                    "delta": {"type": "input_json_delta", "partial_json": app._anthropic_text(args)},
                })
        finish = choice.get("finish_reason")
        if finish:
            state["stop"] = app._anthropic_stop_reason(finish)
    if state["failed"]:
        if isinstance(holder, dict):
            holder["failed"] = True
        return
    if not state["started"]:
        for frame in ensure_start(None):
            yield frame
    if state["thinking_open"]:
        state["thinking_open"] = False
        yield app.anthropic_sse_frame("content_block_stop", {"index": state["thinking_idx"]})
    if state["text_open"]:
        state["text_open"] = False
        yield app.anthropic_sse_frame("content_block_stop", {"index": state["text_idx"]})
    for idx in state["tool_order"]:
        entry = state["tools"][idx]
        if not entry["opened"]:
            continue
        yield app.anthropic_sse_frame("content_block_stop", {"index": entry["block"]})
    state["done"] = True
    # Hand the raw upstream usage block back to the caller: the stream
    # response records it on the usage row, and without this every streamed
    # Messages request was logged as usage_missing.
    holder["usage"] = state.get("usage")
    yield app.anthropic_sse_frame("message_delta", {
        "delta": {"stop_reason": state["stop"], "stop_sequence": None},
        "usage": usage_payload(),
    })
    yield app.anthropic_sse_frame("message_stop", {})
