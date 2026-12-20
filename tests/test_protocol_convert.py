import json
import unittest

from sht.protocols import convert

# 与线上真实故障同形：参数串被引号错位/截断破坏，整串无法 json.loads
BAD_ARGS = '{"options": [{"label": "未闭合的错误参数串}]'
VALID_ARGS = '{"command": "echo hi"}'


class TestSanitize(unittest.TestCase):
    def test_valid_string_kept(self):
        self.assertEqual(convert.sanitize_tool_arguments(VALID_ARGS), VALID_ARGS)

    def test_bad_string_becomes_empty_object(self):
        self.assertRaises(ValueError, json.loads, BAD_ARGS)
        self.assertEqual(convert.sanitize_tool_arguments(BAD_ARGS), "{}")

    def test_dict_and_list_serialized(self):
        self.assertEqual(json.loads(convert.sanitize_tool_arguments({"a": 1})), {"a": 1})
        self.assertEqual(json.loads(convert.sanitize_tool_arguments([1, 2])), [1, 2])

    def test_other_types(self):
        self.assertEqual(convert.sanitize_tool_arguments(None), "{}")
        self.assertEqual(convert.sanitize_tool_arguments(123), "{}")

    def test_sanitize_output_items_does_not_mutate_input(self):
        items = [
            {"type": "reasoning", "content": []},
            {"type": "function_call", "call_id": "c1", "name": "ask_user",
             "arguments": BAD_ARGS},
            {"type": "function_call", "call_id": "c2", "name": "x", "arguments": VALID_ARGS},
        ]
        out = convert.sanitize_output_items(items)
        self.assertEqual(out[0], items[0])
        self.assertEqual(out[1]["arguments"], "{}")
        self.assertEqual(out[2]["arguments"], VALID_ARGS)
        self.assertEqual(items[1]["arguments"], BAD_ARGS)


class TestResponsesConvert(unittest.TestCase):
    def test_message_items_carry_type(self):
        items = convert.to_responses_input([
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "ok"},
        ])
        self.assertEqual(items, [
            {"type": "message", "role": "user", "content": "hi"},
            {"type": "message", "role": "assistant", "content": "ok"},
        ])

    def test_insert_user_maps_to_user(self):
        items = convert.to_responses_input([
            {"role": convert.INSERT_USER_ROLE, "content": "injected"},
            {"role": "tool", "tool_call_id": "c1", "content": "res"},
        ])
        self.assertEqual(items[0], {"type": "message", "role": "user", "content": "injected"})
        self.assertEqual(items[1], {"type": "function_call_output",
                                    "call_id": "c1", "output": "res"})

    def test_output_items_take_priority_and_are_sanitized(self):
        output_items = [
            {"type": "reasoning", "content": []},
            {"type": "function_call", "call_id": "c1", "name": "ask_user",
             "arguments": BAD_ARGS},
        ]
        msgs = [{"role": "assistant", "content": "should be ignored",
                 "tool_calls": [{"id": "t1", "function": {"name": "x", "arguments": VALID_ARGS}}],
                 "output_items": output_items}]
        items = convert.to_responses_input(msgs)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["type"], "function_call")
        self.assertEqual(items[1]["arguments"], "{}")

    def test_fallback_tool_calls_split_message_reasoning_and_calls(self):
        msgs = [{"role": "assistant", "content": "checking",
                 "reasoning_content": "thinking",
                 "tool_calls": [
                     {"id": "c1", "type": "function",
                      "function": {"name": "ask_user", "arguments": BAD_ARGS}},
                     {"id": "c2", "type": "function",
                      "function": {"name": "x", "arguments": VALID_ARGS}},
                 ]}]
        items = convert.to_responses_input(msgs)
        self.assertEqual(items[0], {"type": "message", "role": "assistant",
                                    "content": "checking"})
        self.assertEqual(items[1], {"type": "reasoning",
                                    "content": [{"type": "reasoning_text", "text": "thinking"}]})
        self.assertEqual([it["type"] for it in items[2:]], ["function_call", "function_call"])
        self.assertEqual([it["arguments"] for it in items[2:]], ["{}", VALID_ARGS])
        self.assertEqual([it["call_id"] for it in items[2:]], ["c1", "c2"])

    def test_to_responses_tools(self):
        tools = [
            {"type": "function", "function": {
                "name": "skill", "description": "d",
                "parameters": {"type": "object", "properties": {}}}},
            {"type": "web_search"},
        ]
        out = convert.to_responses_tools(tools)
        self.assertEqual(out, [
            {"type": "function", "name": "skill", "description": "d",
             "parameters": {"type": "object", "properties": {}}},
            {"type": "web_search"},
        ])

    def test_split_instructions(self):
        messages = [
            {"role": "system", "content": "sys prompt"},
            {"role": "user", "content": "hi"},
        ]
        instructions, items = convert.split_instructions(messages)
        self.assertEqual(instructions, "sys prompt")
        self.assertEqual(items, [{"type": "message", "role": "user", "content": "hi"}])
        instructions, items = convert.split_instructions([{"role": "user", "content": "hi"}])
        self.assertIsNone(instructions)
        self.assertEqual(len(items), 1)


class TestChatConvert(unittest.TestCase):
    def test_chat_messages_structure_and_sanitize(self):
        msgs = [
            {"role": "system", "content": "sys"},
            {"role": convert.INSERT_USER_ROLE, "content": "injected"},
            {"role": "assistant", "content": "", "reasoning_content": "think",
             "output_items": [{"type": "reasoning"}],
             "tool_calls": [
                 {"id": "c1", "type": "function",
                  "function": {"name": "ask_user", "arguments": BAD_ARGS}},
                 {"id": "c2", "type": "function",
                  "function": {"name": "x", "arguments": VALID_ARGS}},
             ]},
            {"role": "tool", "tool_call_id": "c1", "content": "res"},
        ]
        out = convert.to_chat_messages(msgs)
        self.assertEqual(out[0], {"role": "system", "content": "sys"})
        self.assertEqual(out[1], {"role": "user", "content": "injected"})
        assistant = out[2]
        self.assertEqual(assistant["role"], "assistant")
        self.assertEqual(assistant["reasoning_content"], "think")
        self.assertNotIn("output_items", assistant)
        self.assertEqual([tc["function"]["arguments"] for tc in assistant["tool_calls"]],
                         ["{}", VALID_ARGS])
        self.assertEqual(out[3], {"role": "tool", "tool_call_id": "c1", "content": "res"})

    def test_to_chat_tools_drops_web_search(self):
        tools = [{"type": "function", "function": {"name": "skill"}}, {"type": "web_search"}]
        self.assertEqual(convert.to_chat_tools(tools), [tools[0]])


class TestMessagesConvert(unittest.TestCase):
    def test_to_messages_tools(self):
        schema = {"type": "object", "properties": {"x": {"type": "string"}}}
        tools = [
            {"name": "neutral", "description": "d", "parameters": schema},
            {"type": "function", "function": {"name": "fn", "description": "d2",
                                              "parameters": schema}},
            {"name": "native", "description": "raw", "input_schema": schema},
            {"name": "noschema"},
            {"description": "no name"},
        ]
        out = convert.to_messages_tools(tools)
        self.assertEqual([t["name"] for t in out], ["neutral", "fn", "native", "noschema"])
        self.assertEqual(out[0], {"name": "neutral", "description": "d", "input_schema": schema})
        self.assertEqual(out[1], {"name": "fn", "description": "d2", "input_schema": schema})
        self.assertEqual(out[2], tools[2])
        self.assertEqual(out[3]["input_schema"], {"type": "object", "properties": {}})


class TestExtractOutputItems(unittest.TestCase):
    def test_keeps_only_replayable_types_and_drops_none_fields(self):
        output = [
            {"type": "message", "id": "m1", "role": "assistant", "content": []},
            {"type": "reasoning", "id": "r1", "content": None},
            {"type": "web_search_call", "id": "w1", "status": "completed"},
            {"type": "function_call", "call_id": "c1", "name": "x", "arguments": "{}",
             "extra": None},
            {"type": "unknown", "id": "u1"},
        ]
        out = convert.extract_output_items(output)
        self.assertEqual([it["type"] for it in out],
                         ["message", "reasoning", "web_search_call", "function_call"])
        self.assertNotIn("content", out[1])
        self.assertNotIn("extra", out[3])
        self.assertEqual(out[0], output[0])


if __name__ == "__main__":
    unittest.main()
