import asyncio
import tempfile
import unittest
from pathlib import Path

from storage import Database


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp_dir.name) / "test.sqlite3")
        self.db = Database(self.db_path)
        await self.db.connect()

    async def asyncTearDown(self):
        await self.db.close()
        self.temp_dir.cleanup()

    async def test_permanent_ban_and_unban(self):
        self.assertFalse(await self.db.is_banned(123))
        await self.db.add_ban(123, "test reason", 999)
        self.assertTrue(await self.db.is_banned(123))
        ban = await self.db.get_ban(123)
        self.assertEqual(ban["reason"], "test reason")
        self.assertTrue(await self.db.remove_ban(123))
        self.assertFalse(await self.db.is_banned(123))

    async def test_submission_lifecycle_claims_only_once(self):
        class FakeUser:
            id = 321
            full_name = "Test User"
            username = "test_user"

        submission_id = await self.db.create_submission(FakeUser(), [10, 11])
        submission = await self.db.get_submission(submission_id)
        self.assertEqual(submission["message_ids"], [10, 11])
        self.assertEqual(submission["status"], "pending")
        self.assertTrue(await self.db.change_status_if_pending(submission_id, "publishing"))
        self.assertFalse(await self.db.change_status_if_pending(submission_id, "rejected"))
        await self.db.set_status(submission_id, "approved")
        self.assertEqual((await self.db.get_submission(submission_id))["status"], "approved")

    async def test_admin_preview_ids_are_stored(self):
        class FakeUser:
            id = 456
            full_name = "Preview User"
            username = None

        submission_id = await self.db.create_submission(FakeUser(), [7])
        await self.db.save_admin_preview_ids(submission_id, [90])
        submission = await self.db.get_submission(submission_id)
        self.assertEqual(submission["admin_preview_ids"], [90])

    async def test_data_survives_database_reopen(self):
        class FakeUser:
            id = 777
            full_name = "Persistent User"
            username = "persistent_user"

        submission_id = await self.db.create_submission(FakeUser(), [22])
        await self.db.add_ban(777, "persistent ban", 999)
        await self.db.close()

        self.db = Database(self.db_path)
        await self.db.connect()
        self.assertTrue(await self.db.is_banned(777))
        stored = await self.db.get_submission(submission_id)
        self.assertEqual(stored["message_ids"], [22])
        self.assertEqual(stored["status"], "pending")


if __name__ == "__main__":
    unittest.main()
