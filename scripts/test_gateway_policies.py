"""Gateway tests: what is changed in a request."""
import json
import unittest

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.policies import IDENTITY_HINT, LANG_HINT, date_hint, prepare_request, with_system_hint


# ── Request rules (policies) ───────────────────────────────────
TOOLS = [{"type": "function", "function": {"name": f"t{i}", "parameters": {"type": "object"}}} for i in range(3)]


class TestPrepareRequest(unittest.TestCase):
    def test_sets_real_model_id_and_sampling_defaults(self):
        out = prepare_request({"model": "qwen-auto", "messages": []}, "daily").body
        self.assertEqual(out["model"], config.DAILY.hf_id)
        for k, v in config.DAILY.request_sampling.items():
            self.assertEqual(out[k], v)

    def test_background_task_without_thinking(self):
        body = {"messages": [{"role": "user", "content": "### Task: Titel"}], "chat_template_kwargs": {"x": 1}}
        out = prepare_request(body, "daily", thinking=False).body
        self.assertEqual(out["chat_template_kwargs"], {"enable_thinking": False, "x": 1})
        self.assertEqual(body["chat_template_kwargs"], {"x": 1})                    # original unchanged
        self.assertNotIn("chat_template_kwargs", prepare_request({"messages": []}, "daily").body)   # Chats denken
        forced = prepare_request({"messages": [], "chat_template_kwargs": {"enable_thinking": True}}, "daily",
                                 thinking=False)
        self.assertTrue(forced.body["chat_template_kwargs"]["enable_thinking"])    # client setting wins

    def test_client_sampling_wins(self):
        out = prepare_request({"messages": [], "temperature": 0.1}, "coder").body
        self.assertEqual(out["temperature"], 0.1)
        self.assertEqual(out["presence_penalty"], config.CODER.request_sampling["presence_penalty"])

    def test_coder_gets_language_hint_and_loses_tools(self):
        p = prepare_request({"messages": [{"role": "user", "content": "x"}], "tools": TOOLS, "tool_choice": "auto"}, "coder")
        self.assertEqual(p.tools_stripped, 3)
        self.assertNotIn("tools", p.body)
        self.assertNotIn("tool_choice", p.body)
        self.assertEqual(p.body["messages"][0]["role"], "system")
        self.assertTrue(p.body["messages"][0]["content"].endswith("\n\n" + LANG_HINT))

    def test_coder_keeps_only_research_tools(self):
        owui = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
                for n in ("search_web", "fetch_url", "create_tool", "add_memory", "write_note", "view_file")]
        p = prepare_request({"messages": [], "tools": owui, "tool_choice": "auto"}, "coder")
        self.assertEqual([t["function"]["name"] for t in p.body["tools"]], ["search_web", "fetch_url", "view_file"])
        self.assertEqual(p.tools_stripped, 3)
        self.assertEqual(p.body["tool_choice"], "auto")

    def test_coder_tools_can_be_enabled(self):
        p = prepare_request({"messages": [], "tools": TOOLS}, "coder", coder_tools=True)
        self.assertEqual(p.tools_stripped, 0)
        self.assertEqual(len(p.body["tools"]), 3)

    def test_daily_keeps_tools_and_messages(self):
        msgs = [{"role": "user", "content": "x"}]
        p = prepare_request({"messages": msgs, "tools": TOOLS}, "daily")
        self.assertEqual(p.body["tools"], TOOLS)
        self.assertEqual(p.body["messages"][1:], msgs)

    def test_date_hint_in_system_message(self):
        import datetime
        day = datetime.date(2026, 12, 5)
        self.assertTrue(date_hint(day).startswith("Heute ist Samstag, der 5. Dezember 2026. "))
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "x"}]
        p = prepare_request({"messages": msgs}, "daily", today=day)
        self.assertEqual(p.body["messages"][0]["content"], "S\n\n" + IDENTITY_HINT + "\n\n" + date_hint(day))
        self.assertEqual(msgs[0]["content"], "S", "Eingabe darf nicht verändert werden")
        again = prepare_request({"messages": msgs}, "daily", today=day)
        self.assertEqual(again.body["messages"], p.body["messages"], "gleicher Tag → gleicher Prompt (Cache)")

    def test_identity_hint_for_every_model(self):
        for target in ("daily", "coder", "vision"):
            p = prepare_request({"messages": [{"role": "user", "content": "Woher kommst du?"}]}, target)
            system = p.body["messages"][0]["content"]
            self.assertIn("lokal auf diesem Rechner", system, target)
            self.assertNotIn("Cloud-Dienst nutzt", system)

    def test_input_is_not_mutated(self):
        body = {"model": "qwen-auto", "messages": [{"role": "system", "content": "S"}], "tools": TOOLS}
        snapshot = json.dumps(body, sort_keys=True)
        prepare_request(body, "coder")
        self.assertEqual(json.dumps(body, sort_keys=True), snapshot)

    def test_system_hint_appended_once(self):
        msgs = with_system_hint(with_system_hint([{"role": "system", "content": "S"}], "H"), "H")
        self.assertEqual(msgs[0]["content"].count("H"), 1)


if __name__ == "__main__":
    unittest.main()
