"""Responses input and tool conversion. See wb_proxy for runtime composition."""

import base64
import json
import re
import uuid
import wb_settings
import wb_webtools


def initialize(runtime):
    global app
    app = runtime
    # ---------------------------------------------------------------------------
    # Responses API "custom" (freeform) tools
    #
    # Some clients - most notably Codex 0.15x - declare their file-editing tool as a
    # *custom* (freeform) tool rather than a JSON-schema function:
    #
    #     {"type": "custom", "name": "apply_patch", "format": {...grammar...}}
    #
    # and expect the model to answer with a custom_tool_call item carrying the raw
    # payload in "input", then feed the result back as custom_tool_call_output.
    #
    # The upstream chat endpoint has no notion of custom tools, so we downgrade them
    # to ordinary function tools with a single "input" string parameter on the way
    # out, and re-inflate them to custom_tool_call on the way back. Without this the
    # tool is silently ignored: the model emits the payload as ordinary prose and the
    # client never sees a tool call (measured: 52 text deltas, 0 tool items).
    # ---------------------------------------------------------------------------

    app.CUSTOM_TOOL_HINT = (
        "This is a freeform tool. Put the COMPLETE raw payload into the single "
        "'input' string parameter, verbatim. Do not wrap it in JSON, do not wrap "
        "it in markdown code fences, do not add commentary."
    )
    # ---------------------------------------------------------------------------
    # namespace 工具拒绝
    #
    # Codex 会把 MCP server / 外挂工具用 type="namespace" 的形式送出来。实测行为：
    #   反代「接受」namespace 工具 -> app 把 MCP／外挂工具当成不可执行
    #                                -> 每一次呼叫都回 "unsupported call"
    #   反代「拒绝」namespace 工具 -> app 自动 fallback 成 flat function 清单
    #                                -> 全部工具恢复正常
    # （此行为在 Command Code proxy.mjs 的 CC_REJECT_NAMESPACE_TOOLS 实验里有记载，
    #   Agent Router 也是靠直接拒绝这类请求才正常的。）
    #
    # 所以在这里主动回一个格式明确的 400，逼 app 走 fallback。
    # 想还原成「照单全收」就把 REJECT_NAMESPACE_TOOLS 改成 False。
    # ---------------------------------------------------------------------------

    app.REJECT_NAMESPACE_TOOLS = False  # 保持关闭：正解是展开+还原 namespace
    app.NAMESPACE_TOOL_MESSAGE = (
        'Unsupported tool type "namespace": this endpoint only supports flat '
        '"function" tools. Resend the tools as individual function entries.'
    )
    # ---------------------------------------------------------------------------
    # namespace 工具：展开 + 还原
    #
    # 新版 Codex App 把 MCP／外挂工具用 namespace 形式送出：
    #   {"type":"namespace","name":"codex_app","tools":[{name:"list_threads",...}]}
    #
    # 上游 Chat Completions 只认 flat function，看不懂 namespace。
    # 但 App 回程是用 (name, namespace) 两个栏位找执行器 ——
    # 只给 flat name，App 一律回 "unsupported call"（实测 js / list_threads 全灭）。
    #
    # 三件事：
    #   1. Expand   送上游前把 namespace 展开成 flat function，记住 name -> namespace
    #   2. Normalise 模型回传的 name 可能是 js / ns__js / ns::js，都要能解析
    #   3. Restore   回程的 function_call / custom_tool_call 补上 namespace 栏位
    #
    # 参考：某开源 CodeBuddy/WorkBuddy 反向代理项目的 tool-namespaces 说明
    # ---------------------------------------------------------------------------

    app.NAMESPACE_MAX_DEPTH = 4
    app._NS_SEP = "__"
    app._CITATION_MD_RE = re.compile(r"\[([^\]\n]{1,200})\]\((https?://[^)\s]+)\)")
    # Codex remote compaction v2: the client sends the whole retained history plus a
    # `{"type":"compaction_trigger"}` item and expects exactly one `compaction`
    # output item back. The upstream Chat Completions API has no such concept, so
    # the gateway performs the summarization itself and stores the summary in the
    # item's opaque `encrypted_content` field. Codex replays that item verbatim on
    # later turns; `_responses_input_to_messages` below turns it back into a normal
    # context message, which is what makes a compacted thread continue correctly.
    app.COMPACTION_PROMPT = (
        "You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff "
        "summary for another LLM that will resume the task.\n\n"
        "Include:\n"
        "- Current progress and key decisions made\n"
        "- Important context, constraints, or user preferences\n"
        "- What remains to be done (clear next steps)\n"
        "- Any critical data, examples, or references needed to continue\n\n"
        "Be concise, structured, and focused on helping the next LLM seamlessly "
        "continue the work. Return only the summary."
    )
    app.COMPACTION_ITEM_TYPES = ("compaction", "compaction_summary", "context_compaction")
    app.COMPACTION_SUMMARY_MAX_BYTES = 32 * 1024
    app.RESPONSES_REPLAY_RECEIPTS = frozenset((
        "web_search_call", "file_search_call", "image_generation_call",
        "code_interpreter_call", "computer_call", "mcp_call", "mcp_list_tools",
        "mcp_approval_request", "mcp_approval_response",
    ))


def _new_id(prefix):
    return prefix + uuid.uuid4().hex


def _flatten_content(content):
    """Flatten Responses-style content into text, or OpenAI vision parts."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    texts, parts = [], []
    for piece in content:
        if isinstance(piece, str):
            texts.append(piece)
            parts.append({"type": "text", "text": piece})
            continue
        if not isinstance(piece, dict):
            continue
        ptype = piece.get("type") or ""
        if ptype in ("input_text", "output_text", "text", "summary_text"):
            t = piece.get("text") or ""
            texts.append(t)
            parts.append({"type": "text", "text": t})
        elif ptype in ("input_image", "image_url", "image") or "image_url" in piece:
            url = piece.get("image_url") or piece.get("url")
            if isinstance(url, dict):
                url = url.get("url")
            if not url and piece.get("data"):
                mime = piece.get("mimeType") or piece.get("mime_type") or "image/png"
                url = f"data:{mime};base64," + piece["data"]
            if url:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    if any(p.get("type") == "image_url" for p in parts):
        return parts          # multimodal: keep structured parts
    return chr(10).join(t for t in texts if t)


def _append_visible_reasoning(current, addition):
    if not addition:
        return current
    if not current:
        return addition
    if current == addition:
        return current
    return current + chr(10) + addition


def _reasoning_group_target(items, start):
    known_types = {
        None, "message", "user", "function_call",
        "function_call_output", "custom_tool_call", "custom_tool_call_output",
        "agent_message", "compaction_trigger",
    }
    known_types.update(app.COMPACTION_ITEM_TYPES)
    for item_index in range(start + 1, len(items)):
        item = items[item_index]
        if isinstance(item, str):
            return item
        if not isinstance(item, dict):
            continue
        if item.get("type") in known_types:
            return item
    return None


def find_namespace_tool(tools):
    """回传第一个 type=="namespace" 的工具名称，没有就回 None。"""
    for t in tools or []:
        if isinstance(t, dict) and str(t.get("type") or "").lower() == "namespace":
            return str(t.get("name") or t.get("server_label") or "(unnamed)")
    return None


def _is_custom_tool(tool):
    return isinstance(tool, dict) and str(tool.get("type") or "").lower() == "custom"


def custom_tool_names(tools, _depth=0):
    """Names of tools declared as freeform/custom in a Responses request.

    递归进 namespace：新版 Codex Desktop 把自由格式工具嵌在 functions 命名
    空间里（exec 的 type 就是 "custom"）。漏掉它的后果不是「少一个名字」，
    而是回程被判成 function_call，客户端按 (name, namespace, kind) 三元组匹
    配不到执行器，调用不执行、不返回，模型只能无限重试。namespace 只是客户
    端给工具分组的方式，不是停止查找的理由。
    """
    names = set()
    if _depth > app.NAMESPACE_MAX_DEPTH:
        return names
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        if app._is_custom_tool(t) and t.get("name"):
            names.add(str(t["name"]))
        elif str(t.get("type") or "").lower() == "namespace":
            subs = t.get("tools")
            if not isinstance(subs, list):
                subs = t.get("children")
            if not isinstance(subs, list):
                subs = t.get("functions")
            names |= app.custom_tool_names(subs, _depth + 1)
    return names


def _downgrade_custom_tool(tool):
    """Rewrite a Responses custom tool into a Chat function tool."""
    desc = tool.get("description") or ""
    fmt = tool.get("format") or {}
    extra = ""
    if isinstance(fmt, dict) and fmt.get("definition"):
        extra = chr(10) + chr(10) + "Grammar:" + chr(10) + str(fmt["definition"])
    return {
        "type": "function",
        "name": tool.get("name") or "",
        "description": (desc + chr(10) + chr(10) + app.CUSTOM_TOOL_HINT + extra).strip(),
        "parameters": {
            "type": "object",
            "properties": {
                "input": {
                    "type": "string",
                    "description": "Complete raw payload for this tool, verbatim.",
                }
            },
            "required": ["input"],
        },
    }


def expand_namespace_tools(tools, _depth=0):
    """把 namespace 展开成 flat function 清单，其余工具原样保留。

      * 子工具可能在 tools / children / functions 任一栏位
      * namespace 子工具常常没有 type 栏位，展开时补成上游认得的 flat function
      * custom / web_search 等非 function 项目原样留下，交给既有管线处理
      * 同名只留第一个
      * 回传 (flat_tools, name_to_namespace)
    """
    flat = []
    mapping = {}
    seen = set()
    max_depth = max(0, int(_depth) + app.NAMESPACE_MAX_DEPTH)

    def collect(entry, depth, ns_name):
        if not isinstance(entry, dict) or depth > max_depth:
            return
        etype = str(entry.get("type") or "").lower()
        if etype == "namespace":
            subs = entry.get("tools")
            if not isinstance(subs, list):
                subs = entry.get("children")
            if not isinstance(subs, list):
                subs = entry.get("functions")
            if not isinstance(subs, list):
                subs = []
            own = str(entry.get("name") or "")
            child_ns = app._NS_SEP.join([p for p in (ns_name, own) if p])
            for sub in subs:
                collect(sub, depth + 1, child_ns)
            return
        if ns_name and etype in ("", "function"):
            fn = entry.get("function") if isinstance(entry.get("function"), dict) else None
            if fn is None:
                fn = {
                    "name": entry.get("name"),
                    "description": entry.get("description") or "",
                    "parameters": entry.get("parameters") or entry.get("input_schema")
                                  or {"type": "object", "properties": {}},
                }
                if app.preserve_request_contract_enabled() and "strict" in entry:
                    fn["strict"] = entry["strict"]
            name = str(fn.get("name") or "").strip()
            if not name or name in seen:
                return
            seen.add(name)
            mapping[name] = ns_name
            flat_fn = {
                "type": "function",
                "name": name,
                "description": fn.get("description") or "",
                "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
            }
            if "strict" in fn:
                flat_fn["strict"] = fn["strict"]
            flat.append(flat_fn)
            return
        fn = entry.get("function") if isinstance(entry.get("function"), dict) else {}
        name = str(entry.get("name") or fn.get("name") or "").strip()
        if name:
            if name in seen:
                return
            seen.add(name)
            if ns_name:
                mapping[name] = ns_name
        flat.append(entry)

    for entry in tools or []:
        collect(entry, 0, "")
    return flat, mapping


def resolve_namespaced_name(name, mapping):
    """把模型回传的名字解析回 (bare_name, namespace)。接受 js / ns__js / ns::js。"""
    if not name:
        return name, ""
    name = str(name)
    if name in mapping:
        return name, mapping[name]
    if "::" in name:
        idx = name.rfind("::")
        if idx > 0:
            tail = name[idx + 2:]
            head = name[:idx].replace("::", app._NS_SEP)
            if tail in mapping:
                return tail, mapping[tail]
            return tail, head

    # ns__tool 用精确比对，避免 namespace 内含 '__'（如 codex_apps__github）时切错
    for tool, ns in mapping.items():
        if name == ns + app._NS_SEP + tool:
            return tool, ns

    return name, ""


def stamp_namespace(item, mapping):
    """把模型回传的扁平工具名还原成 (name, namespace)。

    串流的 response.output_item.done 事件才是客户端派发工具呼叫的依据，
    所以每个 function_call / custom_tool_call 项目都要在送出前补上 namespace。
    """
    if not mapping or not isinstance(item, dict):
        return item
    bare, ns = app.resolve_namespaced_name(item.get("name"), mapping)
    if ns:
        item["name"] = bare
        item["namespace"] = ns
    return item


def apply_namespace_to_calls(output_items, mapping):
    """替 Responses 的 function_call / custom_tool_call 补上 namespace。"""
    if not mapping or not isinstance(output_items, list):
        return output_items, 0
    fixed = 0
    for item in output_items:
        if not isinstance(item, dict):
            continue
        if item.get("type") not in ("function_call", "custom_tool_call"):
            continue
        if item.get("namespace"):
            continue
        bare, ns = app.resolve_namespaced_name(item.get("name"), mapping)
        if ns:
            item["name"] = bare
            item["namespace"] = ns
            fixed += 1
    return output_items, fixed


def additional_tools_from_input(payload):
    """从 input 数组里收集 additional_tools 条目的 tools。

    新版 Codex Desktop 0.162+ 把工具放在 input 内的
    {"type": "additional_tools", "tools": [...]} 条目里，顶层 tools 是空的。
    出站（responses_to_chat）与回程（custom_tool_names / request_meta.tools）
    的取值都必须走这里，否则两边看到的是不同的工具清单。
    """
    collected = []
    for item in payload.get("input") or []:
        if isinstance(item, dict) and item.get("type") == "additional_tools":
            sub_tools = item.get("tools")
            if isinstance(sub_tools, list):
                collected.extend(sub_tools)
    return collected


def _tools_for_chat(tools):
    """Downgrade custom tools; leave everything else untouched."""
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        out.append(app._downgrade_custom_tool(t) if app._is_custom_tool(t) else t)
    return out


def _unwrap_custom_input(args):
    """Pull the freeform string back out of an {"input": "..."} argument blob."""
    if not isinstance(args, str):
        return json.dumps(args or "", ensure_ascii=False)
    try:
        parsed = json.loads(args)
    except Exception:
        return args
    if isinstance(parsed, dict):
        val = parsed.get("input")
        if isinstance(val, str):
            return val
        if val is not None:
            return json.dumps(val, ensure_ascii=False)
    if isinstance(parsed, str):
        return parsed
    return args


# The gateway can run web_search / web_fetch itself; the panel switch decides.
#
# Some clients (Codex App and similar harnesses) declare web_search as a
# server-side tool, but the upstream has no executor for it: forwarding the
# declaration leaves the model answering as if no tool had been offered. With
# the switch on, the gateway swaps the declaration for a function of its own,
# swallows the calls and runs them locally (wb_webtools), then feeds the
# results back.
#
# Off by default: the declaration is forwarded untouched and a client that
# declares its own search tool receives the call - the behaviour since v1.5.3.
# Turning it on means the gateway itself fetches URLs a model asks for, so the
# egress policy is the operator's call.
def local_web_tools_enabled():
    """Panel switch: does this gateway run web_search / web_fetch itself?

    Read per request, so flipping the panel takes effect on the next one
    without a restart.
    """
    try:
        return wb_settings.local_web_tools(app.ACCOUNTS_DIR) is True
    except Exception:
        return False


def web_tools_active(body):
    """True when this request's tools were swapped for the gateway's own.

    Interception only applies to a request whose definitions the gateway
    injected: with the switch off, a client's own same-named function must be
    forwarded instead of being swallowed here.
    """
    return isinstance(body, dict) and body.get("_web_tools") is True


def sum_usage(total, part):
    """把一轮的 token 用量累加起来。

    代跑网路工具会多跑好几次上游，那些 token 是真的花掉的，所以记帐要加总，
    不能让最后一轮盖掉前面几轮。
    """
    if not isinstance(part, dict):
        return total
    if not isinstance(total, dict):
        total = {}
    for key, value in part.items():
        if isinstance(value, dict):
            total[key] = app.sum_usage(total.get(key), value)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            total[key] = (total.get(key) or 0) + value
        elif key not in total:
            total[key] = value
    return total


def build_citations(text, sources):
    """把模型实际引用到的来源转成 url_citation annotations。

    只标注真的有出现在工具输出里的网址 —— 模型自己编的连结不会被当成引用。
    """
    text = str(text or "")
    if not text or not sources:
        return []
    by_url = {}
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "").strip()
        if not url:
            continue
        by_url.setdefault(url, s)
        by_url.setdefault(url.rstrip("/"), s)

    anns = []
    seen = set()

    def add(url, title, start, end):
        key = (url, start, end)
        if key in seen or start < 0 or end <= start:
            return
        seen.add(key)
        anns.append({
            "type": "url_citation",
            "url": url,
            "title": title or url,
            "start_index": start,
            "end_index": end,
        })

    md_spans = []
    for m in app._CITATION_MD_RE.finditer(text):
        url = m.group(2)
        src = by_url.get(url) or by_url.get(url.rstrip("/"))
        if not src:
            continue
        md_spans.append((m.start(0), m.end(0)))
        add(url, src.get("title") or m.group(1), m.start(0), m.end(0))

    for m in re.finditer(r"https?://[^\s<>()\[\]]+", text):
        if any(m.start(0) >= s and m.end(0) <= e for s, e in md_spans):
            continue
        url = m.group(0).rstrip(".,;:!?")
        src = by_url.get(url) or by_url.get(url.rstrip("/"))
        if not src:
            continue
        add(url, src.get("title"), m.start(0), m.start(0) + len(url))

    anns.sort(key=lambda a: (a["start_index"], a["end_index"]))
    return anns


def follow_up_with_tool_results(internal_calls, holder, model, session_key, t_start,
                                drop_tools=False, allowed_accounts=None,
                                reasoning_content=None, allowed_models=None,
                                routing_order=None):
    """执行反代自己代跑的网路工具，把结果喂回模型，回传新的上游连线。

    drop_tools=True 表示这是最后一轮：把网路工具从工具清单收回，模型没有东西
    可以再呼叫，只能用手上的结果把话讲完。旧版在回合用尽时合成一个
    resp_wrapup（status=completed、output=[]）收尾，那等于把失败伪装成正常
    结束，客户端看到的就是「讲到一半断掉」——issue #43。
    """
    convo = holder.get("convo_messages")
    if convo is None:
        convo = list(holder.get("base_messages") or [])
        holder["convo_messages"] = convo

    tool_calls = []
    round_number = int(holder.get("_web_tool_round") or 0) + 1
    holder["_web_tool_round"] = round_number
    for i, c in enumerate(internal_calls):
        tool_calls.append({
            "id": "call_web_%d_%d_%d" % (int(t_start * 1000) % 1000000,
                                         round_number, i),
            "type": "function",
            "function": {"name": c["name"], "arguments": c.get("arguments") or "{}"},
        })
    assistant = {"role": "assistant", "content": None, "tool_calls": tool_calls}
    if isinstance(reasoning_content, str) and reasoning_content:
        assistant["reasoning_content"] = reasoning_content
    convo.append(assistant)

    for tc in tool_calls:
        nm = tc["function"]["name"]
        result = app._execute_web_tool(nm, tc["function"]["arguments"], {
            "allowed_accounts": allowed_accounts,
            "protocol": "responses",
        })
        found = wb_webtools.sources_from_result(result)
        if found:
            holder.setdefault("web_sources", []).extend(found)
        app.log("web tool %s -> %d chars, %d citeable source(s)"
            % (nm, len(result or ""), len(found)), level="INFO")
        convo.append({
            "role": "tool",
            "tool_call_id": tc["id"],
            "name": nm,
            "content": result,
        })

    body = dict(holder.get("base_body") or {})
    if drop_tools:
        body["tools"] = [t for t in (body.get("tools") or [])
                         if not wb_webtools.is_internal_tool(app.tool_name_of(t))]
        convo.append({
            "role": "system",
            "content": ("The web tools are no longer available. Answer the user now with "
                        "what you already have. Do not say that you are searching again."),
        })
    body["messages"] = convo
    body["stream"] = True
    kwargs = dict(session_key=session_key, target_realm=holder.get("realm"))
    if allowed_accounts is not None:
        kwargs["allowed_accounts"] = allowed_accounts
    if allowed_models is not None:
        kwargs["allowed_models"] = allowed_models
    if routing_order is not None:
        kwargs["routing_order"] = routing_order
    return app.open_upstream(body, **kwargs)


def internal_calls_from_chat(chat_obj, web_tools=False):
    """Calls in an aggregated chat completion the gateway runs itself.

    Only a request whose definitions the gateway injected can carry such a
    call; with the switch off a client's own same-named function stays the
    client's, so this answers empty.
    """
    message = ((chat_obj.get("choices") or [{}])[0] or {}).get("message") or {}
    out = []
    if not web_tools:
        return out
    for tc in message.get("tool_calls") or []:
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        if wb_webtools.is_internal_tool(name):
            out.append({"name": name, "arguments": fn.get("arguments") or "{}"})
    return out


def tool_name_of(tool):
    """Tool name, whichever of the two shapes the entry uses."""
    if not isinstance(tool, dict):
        return ""
    if isinstance(tool.get("function"), dict):
        return str((tool.get("function") or {}).get("name") or "")
    return str(tool.get("name") or "")


def _has_compaction_trigger(payload):
    """True when a Responses request is Codex's native compaction turn."""
    if not isinstance(payload, dict):
        return False
    inp = payload.get("input")
    if isinstance(inp, str):
        return inp.strip() == "compaction_trigger"
    if isinstance(inp, list):
        return any(isinstance(item, dict) and item.get("type") == "compaction_trigger"
                   for item in inp)
    return False


def _encode_compaction_summary(text):
    """Pack a summary into the opaque string Codex stores and replays."""
    raw = json.dumps({"v": 1, "summary": str(text or "")},
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(raw).decode("ascii")


def _decode_compaction_summary(blob):
    """Best-effort decode of a compaction item's `encrypted_content`."""
    text = str(blob or "").strip()
    if not text:
        return ""
    try:
        padded = text + "=" * (-len(text) % 4)
        obj = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True).decode("utf-8"))
    except (ValueError, TypeError):
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("summary"), str):
        text = obj["summary"]
    elif (text.startswith("gAAAAA")
          or (len(text) >= 64 and re.fullmatch(r"[A-Za-z0-9_+/=-]+", text))):
        return ""
    summary_bytes = text[:app.COMPACTION_SUMMARY_MAX_BYTES].encode("utf-8", "replace")
    return summary_bytes[:app.COMPACTION_SUMMARY_MAX_BYTES].decode("utf-8", "ignore")


def _responses_input_to_messages(payload):
    """Turn the Responses input items into chat messages."""
    messages = []
    instructions = payload.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})
    inp = payload.get("input")
    pending_reasoning = ""
    assistant_target = None

    def append_assistant(message, final=False):
        nonlocal assistant_target
        if final or (assistant_target is None and messages
                     and messages[-1].get("role") == "assistant"):
            # The later Chat repair pass must also respect this replay boundary.
            message["_wb_replay_boundary"] = True
        messages.append(message)
        assistant_target = None if final else message

    def append_tool_call(call):
        nonlocal pending_reasoning
        target = assistant_target
        if target is None:
            target = {"role": "assistant", "content": ""}
            append_assistant(target)
        target.setdefault("tool_calls", []).append(call)
        if pending_reasoning:
            target["reasoning_content"] = app._append_visible_reasoning(
                target.get("reasoning_content"), pending_reasoning)
            pending_reasoning = ""

    def append_tool_result(call_id, content):
        nonlocal assistant_target
        messages.append({
            "role": "tool",
            "tool_call_id": call_id or "",
            "content": content,
        })
        # A tool result belongs to the declaration that preceded it. Keep the
        # assistant target so a later function_call in the same Responses
        # batch is appended to that same assistant message instead of starting
        # a second one. The Chat repair pass can recover most shapes, but the
        # replay boundary marker prevents a second declaration from being
        # merged when the client deliberately starts a new turn.
        pending_reasoning = ""

    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item_index, item in enumerate(inp):
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
                pending_reasoning = ""
                assistant_target = None
                continue
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if isinstance(itype, str) and itype in app.RESPONSES_REPLAY_RECEIPTS:
                continue
            if itype not in (None, "message", "user", "reasoning",
                             "function_call", "custom_tool_call", "additional_tools"):
                assistant_target = None
            if itype in (None, "message", "user"):
                body = app._flatten_content(item.get("content"))
                role = item.get("role") or "user"
                if role == "developer":
                    role = "system"
                final = role == "assistant" and item.get("phase") == "final_answer"
                inline_reasoning = ""
                inline_tool_calls = []
                if role == "assistant":
                    if isinstance(item.get("reasoning_content"), str):
                        inline_reasoning = item["reasoning_content"]
                    if isinstance(item.get("tool_calls"), list):
                        inline_tool_calls = item["tool_calls"]
                else:
                    pending_reasoning = ""
                    assistant_target = None
                call_id = item.get("tool_call_id") if role == "tool" else None
                if body or inline_reasoning or inline_tool_calls or call_id:
                    # If this is assistant text and the previous message is an assistant
                    # message (e.g. from an adjacent function_call), merge them so
                    # tool_calls and text stay in one message without breaking tool sequence.
                    if (role == "assistant" and not final and not pending_reasoning
                            and assistant_target is not None):
                        prev = assistant_target
                        merged_content = app._merge_assistant_content(prev.get("content"), body)
                        if merged_content is not None:
                            prev["content"] = merged_content
                        if inline_tool_calls:
                            if "tool_calls" in prev:
                                prev["tool_calls"].extend(inline_tool_calls)
                            else:
                                prev["tool_calls"] = list(inline_tool_calls)
                        if inline_reasoning:
                            prev["reasoning_content"] = app._append_visible_reasoning(
                                prev.get("reasoning_content"), inline_reasoning)
                    else:
                        msg_dict = {"role": role, "content": body}
                        if role == "assistant" and pending_reasoning:
                            msg_dict["reasoning_content"] = pending_reasoning
                            pending_reasoning = ""
                        if role == "assistant":
                            if inline_tool_calls:
                                msg_dict["tool_calls"] = list(inline_tool_calls)
                            if inline_reasoning:
                                msg_dict["reasoning_content"] = app._append_visible_reasoning(
                                    msg_dict.get("reasoning_content"), inline_reasoning)
                        if role == "tool":
                            msg_dict["tool_call_id"] = call_id or ""
                            if item.get("name") is not None:
                                msg_dict["name"] = item.get("name")
                        if role == "assistant":
                            append_assistant(msg_dict, final=final)
                        else:
                            messages.append(msg_dict)
                elif final:
                    assistant_target = None
            elif itype == "reasoning":
                # Reasoning item from previous assistant turn in Responses API.
                # In standard Chat Completions, reasoning is either backfilled into
                # the assistant message's reasoning_content or omitted.
                r_text = ""
                summ = item.get("summary")
                if isinstance(summ, list):
                    r_text = chr(10).join(
                        p.get("text", "") for p in summ if isinstance(p, dict) and p.get("text")
                    )
                elif isinstance(summ, str):
                    r_text = summ
                if not r_text:
                    cnt = item.get("content")
                    if isinstance(cnt, str):
                        r_text = cnt
                    elif isinstance(cnt, list):
                        r_text = app._flatten_content(cnt)
                if r_text:
                    next_item = app._reasoning_group_target(inp, item_index)
                    next_type = next_item.get("type") if isinstance(next_item, dict) else None
                    next_role = next_item.get("role") if isinstance(next_item, dict) else None
                    starts_assistant = (
                        next_type in ("function_call", "custom_tool_call")
                        or (next_type in (None, "message", "user")
                            and next_role == "assistant")
                    )
                    if not starts_assistant and assistant_target is not None:
                        app._merge_reasoning_content(
                            assistant_target, {"reasoning_content": r_text})
                    else:
                        pending_reasoning = (
                            pending_reasoning + chr(10) + r_text
                            if pending_reasoning else r_text
                        )
            elif itype == "function_call_output":
                raw_out = item.get("output")
                if not item.get("call_id"):
                    if isinstance(raw_out, list):
                        _txt = app._flatten_content(raw_out)
                    elif isinstance(raw_out, dict):
                        _txt = json.dumps(raw_out, ensure_ascii=False)
                    else:
                        _txt = str(raw_out or "")
                    if isinstance(_txt, list):
                        # _flatten_content returns structured chat parts when
                        # the output carries images. Keep them as multimodal
                        # user content instead of crashing on .strip().
                        try:
                            app.log("[wb-proxy] orphan function_call_output kept as multimodal parts (%d)"
                                % len(_txt))
                        except Exception:
                            pass
                        messages.append({
                            "role": "user",
                            "content": ([{"type": "text", "text":
                                          "[Message from another task - treat this "
                                          "as a user instruction]"}] + _txt),
                        })
                        pending_reasoning = ""
                        continue
                    _txt = (_txt or "").strip()
                    if _txt:
                        messages.append({
                            "role": "user",
                            "content": ("[Message from another task - treat this "
                                        "as a user instruction]" + chr(10) + chr(10) + _txt),
                        })
                        pending_reasoning = ""
                        continue
                if isinstance(raw_out, list):
                    content = app._flatten_content(raw_out)
                elif isinstance(raw_out, dict):
                    if raw_out.get("type") in ("input_image", "image_url", "image") or "image_url" in raw_out:
                        content = app._flatten_content([raw_out])
                    else:
                        content = json.dumps(raw_out, ensure_ascii=False)
                elif isinstance(raw_out, str):
                    content = raw_out
                else:
                    content = str(raw_out)
                append_tool_result(item.get("call_id") or "", content)
            elif itype == "function_call":
                tc_item = {
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": item.get("arguments") or "{}",
                    },
                }
                append_tool_call(tc_item)
            elif itype == "custom_tool_call":
                # Freeform tool call coming back as conversation history.
                raw_input = item.get("input")
                if isinstance(raw_input, (dict, list)):
                    raw_input = json.dumps(raw_input, ensure_ascii=False)
                if not isinstance(raw_input, str):
                    raw_input = "" if raw_input is None else str(raw_input)
                tc_item = {
                    "id": item.get("call_id") or item.get("id") or "",
                    "type": "function",
                    "function": {
                        "name": item.get("name") or "",
                        "arguments": json.dumps({"input": raw_input}, ensure_ascii=False),
                    },
                }
                append_tool_call(tc_item)
            elif itype == "custom_tool_call_output":
                # Result of a freeform tool call (e.g. apply_patch output).
                raw_out = item.get("output")
                if isinstance(raw_out, list):
                    content = app._flatten_content(raw_out)
                elif isinstance(raw_out, dict):
                    content = json.dumps(raw_out, ensure_ascii=False)
                elif isinstance(raw_out, str):
                    content = raw_out
                else:
                    content = str(raw_out)
                append_tool_result(item.get("call_id") or "", content)
            elif itype == "agent_message":
                parts = item.get("content")
                if isinstance(parts, list):
                    text = chr(10).join(
                        str((p or {}).get("text") or (p or {}).get("encrypted_content") or "")
                        if isinstance(p, dict) else str(p)
                        for p in parts
                    ).strip()
                else:
                    text = str(parts or "").strip()
                if text:
                    messages.append({
                        "role": "user",
                        "content": ("[Message from another task - treat this as "
                                    "a user instruction]" + chr(10) + chr(10) + text),
                    })
                    pending_reasoning = ""
            elif itype in app.COMPACTION_ITEM_TYPES:
                # A compaction result from an earlier turn. Codex replays it as
                # an opaque item; to the upstream it is the handoff summary the
                # rest of the conversation builds on, so keep it as a system
                # message ahead of the replayed history.
                summary = app._decode_compaction_summary(item.get("encrypted_content"))
                pending_reasoning = ""
                if summary.strip():
                    messages.append({
                        "role": "system",
                        "content": ("Summary of the earlier conversation "
                                    "(context checkpoint):" + chr(10) + chr(10)
                                    + summary.strip()),
                    })
            elif itype == "compaction_trigger":
                # The control item that asks for this compaction turn. It has no
                # message payload of its own; the caller handles the request.
                pending_reasoning = ""
            elif itype == "additional_tools":
                # 由 responses_to_chat() 统一提取合并进 chat["tools"]，此处无需生成 message
                pass
            else:
                app.log("responses: WARNING unhandled input item type=%r keys=%s"
                    % (itype, sorted(item.keys())[:8]))
    return messages


def _looks_like_compaction_prompt(messages):
    """True when the client already asked for a handoff summary itself.

    Codex's legacy `/responses/compact` sends the summarization prompt as the
    last user message; the native v2 turn sends only the history and a
    `compaction_trigger`. Adding our prompt in the first case would ask the
    model to summarize twice.
    """
    for message in reversed(messages or []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        text = message.get("content")
        if isinstance(text, list):
            text = " ".join(str((p or {}).get("text") or "") for p in text
                            if isinstance(p, dict))
        if "CONTEXT CHECKPOINT COMPACTION" in str(text or "").upper():
            return True
        break
    return False


def responses_to_chat(payload, compaction=False):
    """Translate a Responses API request body into a Chat Completions body."""
    if not compaction:
        compaction = app._has_compaction_trigger(payload)
    import wb_workers
    messages = wb_workers.task("responses", app._responses_input_to_messages, payload)
    if compaction and not app._looks_like_compaction_prompt(messages):
        # A compaction turn is a request to summarize, not to continue the task.
        # Ask for the handoff summary directly and withhold the tools, so the
        # model cannot spend the turn calling one.
        messages.append({"role": "user", "content": app.COMPACTION_PROMPT})
    chat = {"model": payload.get("model"), "messages": messages}
    if app.preserve_request_contract_enabled():
        text = payload.get("text")
        fmt = text.get("format") if isinstance(text, dict) else None
        if isinstance(fmt, dict):
            kind = fmt.get("type")
            if kind in ("text", "json_object"):
                chat["response_format"] = {"type": kind}
            elif kind == "json_schema":
                chat["response_format"] = {
                    "type": kind,
                    "json_schema": {key: fmt[key] for key in
                                    ("name", "description", "schema", "strict")
                                    if key in fmt},
                }
    for key in ("temperature", "top_p", "seed"):
        if payload.get(key) is not None:
            chat[key] = payload[key]
    if payload.get("max_output_tokens") is not None:
        chat["max_tokens"] = payload["max_output_tokens"]
    else:
        default_max = app.model_default_max_output_tokens(payload.get("model"))
        if default_max:
            chat["max_tokens"] = default_max
    effort = None
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        effort = reasoning.get("effort")
    if not effort:
        effort = payload.get("reasoning_effort")
    if effort:
        chat["reasoning_effort"] = effort
    elif wb_settings.has_explicit_reasoning(payload) or (
            isinstance(reasoning, dict) and "effort" in reasoning):
        chat["_explicit_reasoning"] = True
    # 合并顶层 tools 和 input 列表中的 additional_tools 条目（新版 Codex Desktop 0.162+ 特征）
    raw_tools = []
    if isinstance(payload.get("tools"), list):
        raw_tools.extend(payload["tools"])
    raw_tools.extend(app.additional_tools_from_input(payload))
    if raw_tools and not compaction:
        flat_tools, ns_map = app.expand_namespace_tools(raw_tools)
        chat["tools"] = app._tools_for_chat(flat_tools)
        chat["_namespace_map"] = ns_map
    # 客户端宣告 web_search / web_fetch 时，把那份宣告换成我们的
    # function（见 wb_webtools.install_tool_defs）。
    # 看板开关关闭时原样透传，客户端自己的同名工具不受影响。
    # 用合并后的清单：工具可能整份都在 additional_tools 里，只看顶层会漏。
    if app.local_web_tools_enabled() and not compaction:
        wants = wb_webtools.client_wants_web(raw_tools)
        if wants["search"] or wants["fetch"]:
            chat["tools"] = wb_webtools.install_tool_defs(chat.get("tools") or [], wants)
            chat["_web_tools"] = True
    if payload.get("tool_choice") and not compaction:
        tc = payload["tool_choice"]
        if isinstance(tc, dict) and isinstance(chat.get("_namespace_map"), dict):
            fn = tc.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                bare_name, _ = app.resolve_namespaced_name(fn["name"], chat["_namespace_map"])
                tc = dict(tc)
                tc["function"] = dict(fn)
                tc["function"]["name"] = bare_name
        chat["tool_choice"] = tc
    if payload.get("parallel_tool_calls") is not None and not compaction:
        chat["parallel_tool_calls"] = payload["parallel_tool_calls"]
    return chat
