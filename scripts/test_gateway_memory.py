"""Gateway tests: memory (MemPalace)."""
import os
import tempfile
import time
import unittest

import gateway_fakes  # noqa: F401  (first: language)
from gateway.memory import (
    BlockStore, MAX_CHAT_MEMORY_CHARS, MAX_DISTANCE, MEMORY_FOOTER, MEMORY_HEADER, Memory, MemoryClient,
    OFF_HEADER, USER_HEADER, WING, block_key, format_block, is_background_task, memory_wanted, memory_wing,
    with_memories,
)
from gateway_fakes import FakePalace, hit, img_msg


class TestMemory(unittest.TestCase):
    def setUp(self):
        self.palace = FakePalace()
        self.mem = MemoryClient(self.palace.url)

    def tearDown(self):
        self.palace.close()

    def test_recall_searches_last_user_message_in_chat_wing(self):
        self.palace.results = [hit("Nutzer: Was esse ich gern?\n\nAssistent: Linsensuppe.")]
        msgs = [{"role": "user", "content": "alt"}, {"role": "assistant", "content": "x"},
                {"role": "user", "content": "Welche Suppe mag ich?"}]
        hits = self.mem.recall(msgs)
        self.assertEqual(len(hits), 1)
        name, args = self.palace.calls[0]
        self.assertEqual(name, "mempalace_search")
        self.assertEqual(args["query"], "Welche Suppe mag ich?")
        self.assertEqual(args["wing"], WING)
        self.assertEqual(args["max_distance"], MAX_DISTANCE)

    def test_recall_drops_far_hits_and_hits_from_current_chat(self):
        self.palace.results = [hit("Nutzer: Frage A ist hier\n\nAssistent: a"),        # already in the history
                               hit("Nutzer: weit weg\n\nAssistent: b", distance=0.9),  # zu weit
                               hit("Nutzer: passend\n\nAssistent: c")]
        msgs = [{"role": "user", "content": "Frage A ist hier"}, {"role": "assistant", "content": "a"},
                {"role": "user", "content": "und weiter?"}]
        self.assertEqual([h.text for h in self.mem.recall(msgs)], ["Nutzer: passend\n\nAssistent: c"])

    def test_background_tasks_are_neither_searched_nor_saved(self):
        msgs = [{"role": "user", "content": "### Task:\nGenerate a concise title for the chat."}]
        self.assertTrue(is_background_task(msgs))
        self.assertEqual(self.mem.recall(msgs), [])
        self.assertFalse(self.mem.remember(msgs, "Titel", "daily"))
        self.assertEqual(self.palace.calls, [])

    def test_remember_files_exchange_verbatim(self):
        msgs = [{"role": "user", "content": "Mein Lieblingsessen ist Linsensuppe."}]
        self.assertTrue(self.mem.remember(msgs, "Notiert!", "daily"))
        self.mem.flush()
        name, args = self.palace.calls[0]
        self.assertEqual(name, "mempalace_add_drawer")
        self.assertEqual((args["wing"], args["room"]), (WING, "daily"))
        self.assertEqual(args["content"], "Nutzer: Mein Lieblingsessen ist Linsensuppe.\n\nAssistent: Notiert!")

    def test_trivial_messages_and_empty_answers_are_not_saved(self):
        self.assertFalse(self.mem.remember([{"role": "user", "content": "danke"}], "Gern!", "daily"))
        self.assertFalse(self.mem.remember([{"role": "user", "content": "Eine längere echte Frage?"}], " ", "daily"))

    def test_palace_down_means_no_memories_fast(self):
        self.palace.close()
        t0 = time.time()
        with self.assertLogs("gateway.memory", "WARNING"):
            self.assertEqual(self.mem.recall([{"role": "user", "content": "Hallo zusammen"}]), [])
        self.assertLess(time.time() - t0, 3)
        self.assertFalse(self.mem.healthy())

    def test_off_header_disables_memory(self):
        self.assertTrue(memory_wanted({}))
        self.assertFalse(memory_wanted({OFF_HEADER: "off"}))
        self.assertFalse(memory_wanted({OFF_HEADER: " OFF "}))

    def test_with_memories_prepends_block_to_user_message(self):
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}]
        block = format_block([Memory("Nutzer: a\n\nAssistent: b", 0.2, "2026-12-01T10:00")])
        out = with_memories(msgs, {1: block})
        self.assertEqual(out[0], {"role": "system", "content": "S"}, "System-Nachricht bleibt unangetastet")
        self.assertTrue(out[1]["content"].startswith(MEMORY_HEADER))
        self.assertIn("(2026-12-01) Nutzer: a", out[1]["content"])
        self.assertTrue(out[1]["content"].endswith(MEMORY_FOOTER + "\n\nq"))
        self.assertEqual(msgs[1]["content"], "q", "Eingabe darf nicht verändert werden")
        self.assertIs(with_memories(msgs, {}), msgs)
        self.assertIs(with_memories(msgs, {1: ""}), msgs)
        parts = with_memories([img_msg()], {0: block})[0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": block})


class TestMemoryPerUser(unittest.TestCase):
    """Memories of one Open WebUI user must never reach another (several people share the box)."""
    OWNER, OTHER = "8e922b82-aaaa", "1f00c0de-bbbb"

    def setUp(self):
        self.palace = FakePalace()
        self.dir = tempfile.TemporaryDirectory()
        self.mem = MemoryClient(self.palace.url, blocks=BlockStore(os.path.join(self.dir.name, "b.json")))

    def tearDown(self):
        self.palace.close()
        self.dir.cleanup()

    def test_wing_per_user(self):
        self.assertEqual(memory_wing({}, self.OWNER), WING)                        # ai-chat, scripts
        self.assertEqual(memory_wing({USER_HEADER: self.OWNER}, self.OWNER), WING)  # old memories stay
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, self.OWNER), "chats-" + self.OTHER)
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, ""), "chats-" + self.OTHER)
        self.assertIsNone(memory_wing({USER_HEADER: self.OTHER, OFF_HEADER: "off"}, self.OWNER))

    def test_require_user_means_no_memory_without_user(self):
        self.assertIsNone(memory_wing({}, self.OWNER, require_user=True))
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, "", require_user=True), "chats-" + self.OTHER)

    def test_user_id_is_sanitized(self):
        self.assertEqual(memory_wing({USER_HEADER: "../chats x;"}, ""), "chats-chatsx")
        self.assertEqual(memory_wing({USER_HEADER: "-- __ --"}, ""), WING)   # nothing usable left = no user

    def test_search_and_filing_use_the_users_wing(self):
        wing = "chats-" + self.OTHER
        self.mem.recall([{"role": "user", "content": "Welche Suppe mag ich?"}], wing)
        self.assertTrue(self.mem.remember([{"role": "user", "content": "Ich mag Linsensuppe sehr."}], "Ok", "daily", wing))
        self.mem.flush()
        self.assertEqual([a["wing"] for _, a in self.palace.calls], [wing, wing])

    def test_same_question_does_not_share_stored_block(self):
        msgs = [{"role": "user", "content": "Was habe ich letzte Woche erzählt?"}]
        self.palace.results = [hit("Nutzer: Projekt Müller\n\nAssistent: notiert")]
        out_a, _ = self.mem.enrich(msgs, "chats-a")
        self.palace.results = []
        out_b, _ = self.mem.enrich(msgs, "chats-b")
        self.assertIn("Müller", out_a[0]["content"])
        self.assertEqual(out_b, msgs, "Nutzer B darf den gespeicherten Block von A nicht bekommen")

    def test_owner_keeps_old_block_keys(self):
        import hashlib
        self.assertEqual(block_key(" Frage "), hashlib.sha256(b"Frage").hexdigest())
        self.assertNotEqual(block_key("Frage", "chats-x"), block_key("Frage"))


class TestMemoryBlocks(unittest.TestCase):
    """Memory blocks must come back byte-identical in later turns — otherwise mlx_lm reads the whole prompt again."""
    def setUp(self):
        self.palace = FakePalace()
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", "blocks.json")
        self.mem = MemoryClient(self.palace.url, blocks=BlockStore(self.path))

    def tearDown(self):
        self.palace.close()
        self.dir.cleanup()

    def searches(self):
        return sum(1 for name, _ in self.palace.calls if name == "mempalace_search")

    def test_earlier_block_is_resent_identically(self):
        self.palace.results = [hit("Nutzer: Was esse ich gern?\n\nAssistent: Linsensuppe.")]
        turn1 = [{"role": "system", "content": "S"}, {"role": "user", "content": "Welche Suppe mag ich?"}]
        out1, n1 = self.mem.enrich(turn1)
        self.assertEqual(n1, 1)
        self.palace.results = [hit("Nutzer: Wo wohne ich?\n\nAssistent: In Köln.")]
        turn2 = turn1 + [{"role": "assistant", "content": "Linsensuppe."}, {"role": "user", "content": "Und wo wohne ich?"}]
        out2, n2 = self.mem.enrich(turn2)
        self.assertEqual(n2, 1)
        self.assertEqual(out2[:2], out1, "Prompt von Runde 1 muss unverändert der Anfang von Runde 2 sein")
        self.assertIn("Köln", out2[3]["content"])

    def test_regenerate_reuses_block_without_search(self):
        self.palace.results = [hit("Nutzer: x y z\n\nAssistent: a")]
        msgs = [{"role": "user", "content": "Eine Frage"}]
        out1, _ = self.mem.enrich(msgs)
        self.palace.results = [hit("Nutzer: ganz anders\n\nAssistent: b")]
        out2, n = self.mem.enrich(msgs)
        self.assertEqual((out1, n, self.searches()), (out2, 0, 1))

    def test_nothing_found_stays_nothing(self):
        msgs = [{"role": "user", "content": "Erste Frage"}]
        self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.palace.results = [hit("Nutzer: spät\n\nAssistent: c")]
        later = msgs + [{"role": "assistant", "content": "a"}, {"role": "user", "content": "Zweite"}]
        out, _ = self.mem.enrich(later)
        self.assertEqual(out[0], msgs[0], "erste Frage bekommt nachträglich keinen Block")

    def test_hits_already_shown_are_not_repeated(self):
        same = hit("Nutzer: Lieblingsfarbe?\n\nAssistent: Blau.")
        self.palace.results = [same]
        msgs = [{"role": "user", "content": "Farbe?"}]
        self.mem.enrich(msgs)
        later = msgs + [{"role": "assistant", "content": "Blau"}, {"role": "user", "content": "Welche Farbe noch mal?"}]
        out, n = self.mem.enrich(later)
        self.assertEqual(n, 0)
        self.assertEqual(out[2]["content"], "Welche Farbe noch mal?")

    def test_chat_budget_limits_blocks(self):
        msgs = []
        for i in range(12):
            self.palace.results = [hit(f"Nutzer: Frage {i}-{j}\n\nAssistent: " + "x" * 800) for j in range(3)]
            msgs = msgs + [{"role": "user", "content": f"Frage Nummer {i}"}]
            out, _ = self.mem.enrich(msgs)
            msgs = msgs + [{"role": "assistant", "content": "ok"}]
        pairs = zip(out, msgs[:len(out)], strict=True)
        total = sum(len(m["content"]) - len(o["content"]) for m, o in pairs if m["role"] == "user")
        self.assertGreater(total, MAX_CHAT_MEMORY_CHARS // 2, "Budget wurde gar nicht ausgeschöpft")
        self.assertLessEqual(total, MAX_CHAT_MEMORY_CHARS + 2 * 12)

    def test_blocks_survive_restart(self):
        self.palace.results = [hit("Nutzer: q1 q2\n\nAssistent: a")]
        msgs = [{"role": "user", "content": "Frage vor dem Neustart"}]
        out1, _ = self.mem.enrich(msgs)
        restarted = MemoryClient(self.palace.url, blocks=BlockStore(self.path))
        self.palace.results = []
        self.assertEqual(restarted.enrich(msgs)[0], out1)

    def test_failed_search_is_not_stored(self):
        self.palace.close()
        msgs = [{"role": "user", "content": "Frage bei Ausfall"}]
        with self.assertLogs("gateway.memory", "WARNING"):
            self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.assertIsNone(self.mem.blocks.get("Frage bei Ausfall"))

    def test_background_tasks_untouched(self):
        msgs = [{"role": "user", "content": "### Task:\nGenerate a title"}]
        self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.assertEqual(self.palace.calls, [])

    def test_store_expires_and_bounds(self):
        store = BlockStore(None, max_entries=2, ttl_s=0.05)
        for k in ("a", "b", "c"):
            store.put(k, k.upper())
        self.assertIsNone(store.get("a"))
        self.assertEqual(store.get("c"), "C")
        time.sleep(0.06)
        self.assertIsNone(store.get("c"))


if __name__ == "__main__":
    unittest.main()
