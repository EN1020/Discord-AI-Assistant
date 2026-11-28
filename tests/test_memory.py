import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from discord_ai_bot.memory import ConversationKey, ConversationMemory


class ConversationMemoryTests(unittest.TestCase):
    def test_memory_is_scoped_and_trimmed(self):
        memory = ConversationMemory(max_messages=3)
        key_a = ConversationKey(guild_id=1, channel_id=2, user_id=3)
        key_b = ConversationKey(guild_id=1, channel_id=2, user_id=4)

        memory.add_user(key_a, "one")
        memory.add_assistant(key_a, "two")
        memory.add_user(key_a, "three")
        memory.add_assistant(key_a, "four")
        memory.add_user(key_b, "other")

        self.assertEqual(
            memory.snapshot(key_a),
            [
                {"role": "assistant", "content": "two"},
                {"role": "user", "content": "three"},
                {"role": "assistant", "content": "four"},
            ],
        )
        self.assertEqual(memory.snapshot(key_b), [{"role": "user", "content": "other"}])

    def test_clear_removes_only_that_key(self):
        memory = ConversationMemory(max_messages=4)
        key = ConversationKey(guild_id=1, channel_id=1, user_id=1)
        memory.add_user(key, "hello")
        memory.clear(key)
        self.assertEqual(memory.snapshot(key), [])

    def test_persistent_memory_survives_restart_and_clear(self):
        key = ConversationKey(guild_id=1, channel_id=2, user_id=3)
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "conversations.sqlite"
            memory = ConversationMemory(max_messages=3, db_path=db_path)
            memory.add_user(key, "one")
            memory.add_assistant(key, "two")
            memory.add_user(key, "three")
            memory.add_assistant(key, "four")

            restarted = ConversationMemory(max_messages=3, db_path=db_path)
            self.assertEqual(
                restarted.snapshot(key),
                [
                    {"role": "assistant", "content": "two"},
                    {"role": "user", "content": "three"},
                    {"role": "assistant", "content": "four"},
                ],
            )
            restarted.clear(key)
            self.assertEqual(ConversationMemory(db_path=db_path).snapshot(key), [])

    def test_checkpoint_registry_is_scoped_and_can_be_cleared(self):
        key_a = ConversationKey(guild_id=1, channel_id=2, user_id=3)
        key_b = ConversationKey(guild_id=1, channel_id=2, user_id=4)
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "conversations.sqlite"
            memory = ConversationMemory(db_path=db_path)
            memory.register_checkpoint(key_a, "run-a")
            memory.register_checkpoint(key_b, "run-b")

            self.assertEqual(memory.checkpoint_threads(key_a), ["run-a"])
            memory.unregister_checkpoint(key_a, "run-a")
            self.assertEqual(memory.checkpoint_threads(key_a), [])
            self.assertEqual(memory.checkpoint_threads(key_b), ["run-b"])


if __name__ == "__main__":
    unittest.main()
