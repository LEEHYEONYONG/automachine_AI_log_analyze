"""app/llm.py: Ollama 모양 대화를 Bedrock Converse 모양으로 바꾸는 부분 (네트워크 없이)"""
import unittest

from app import llm

TOOLS = [{"type": "function", "function": {"name": "get_readings", "description": "수치", "parameters": {"type": "object", "properties": {}}}}]

HISTORY = [
    {"role": "system", "content": "너는 반장이다."},
    {"role": "user", "content": "사건 설명"},
    {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "get_readings", "arguments": {}}, "id": "a1"},
                                                         {"function": {"name": "get_defects", "arguments": {}}, "id": "a2"}]},
    {"role": "tool", "name": "get_readings", "content": "폭 0.75"},
    {"role": "tool", "name": "get_defects", "content": "불량 3"},
    # 모델이 부르지 않았는데 코드가 채운 결과 (foreman.run)
    {"role": "tool", "name": "get_alarms", "content": "알람 없음"},
    {"role": "user", "content": "JSON으로 답하라"},
]


class ToConverse(unittest.TestCase):
    def test_with_tools_pairs_results_and_texts_extra(self):
        system, msgs = llm._to_converse(HISTORY, keep_tools=True)
        self.assertEqual(system, "너는 반장이다.")
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])   # 번갈아
        uses = [b["toolUse"]["toolUseId"] for b in msgs[1]["content"] if "toolUse" in b]
        results = [b["toolResult"]["toolUseId"] for b in msgs[2]["content"] if "toolResult" in b]
        self.assertEqual(uses, ["a1", "a2"])
        self.assertEqual(results, ["a1", "a2"])
        texts = " ".join(b.get("text", "") for b in msgs[2]["content"])
        self.assertIn("get_alarms", texts)          # 짝 없는 결과는 글로
        self.assertIn("JSON으로 답하라", texts)

    def test_without_tools_has_no_tool_blocks(self):
        _, msgs = llm._to_converse(HISTORY, keep_tools=False)
        blocks = [b for m in msgs for b in m["content"]]
        self.assertFalse(any("toolUse" in b or "toolResult" in b for b in blocks))
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user"])
        self.assertIn("get_readings", msgs[1]["content"][0]["text"])

    def test_tool_spec(self):
        spec = llm._tool_spec(TOOLS[0])["toolSpec"]
        self.assertEqual(spec["name"], "get_readings")
        self.assertEqual(spec["inputSchema"]["json"]["type"], "object")

    def test_json_object(self):
        self.assertEqual(llm._json_object('```json\n{"a": [1]}\n```'), '{"a": [1]}')
        with self.assertRaises(ValueError):
            llm._json_object("모르겠습니다")


if __name__ == "__main__":
    unittest.main()
