import asyncio
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from codex_images.errors import PluginError

api = SimpleNamespace(logger=Mock())
with patch.dict(sys.modules, {"astrbot.api": api}):
    from codex_images.jobs import JobQueue, Request

BASE = Request(
    "group",
    "local",
    "aiocqhttp",
    "1",
    "2",
    "测试",
    "3",
    "owner",
    "shared",
    "codex",
    "",
    "medium",
    "",
    "create",
    "原话",
    "指令",
)


class Jobs(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "queue.db"
        self.work = AsyncMock(return_value=(b"png", "galleryId", "caption"))
        self.fail = AsyncMock()
        self.q = JobQueue(self.path, self.work, self.fail, lambda req: True, {})

    async def asyncTearDown(self):
        await self.q.close()
        self.tmp.cleanup()

    async def wait(self, predicate):
        async with asyncio.timeout(3):
            while not predicate():
                await asyncio.sleep(0.01)

    async def test_restore_and_dedup(self):
        self.q.action({"action": "pause"})
        n = self.q.enqueue(BASE, b"ref")
        with self.assertRaises(PluginError):
            self.q.enqueue(BASE)
        await self.q.close()
        self.q = JobQueue(self.path, self.work, self.fail, lambda req: True, {})
        self.assertTrue(self.q.paused)
        self.q.start()
        self.q.action({"action": "resume"})
        await self.wait(lambda: self.q.state(n) == "done")
        self.work.assert_awaited_once_with(n, BASE, b"ref")
        self.assertEqual(self.q.recent("group", "owner"), (n, BASE))
        self.assertFalse(self.q.recent("group", "other")[0])
        self.assertFalse(self.q.recent("other", "owner")[0])
        self.assertEqual(self.q.image(n, "result"), b"png")
        self.assertEqual(self.q.snapshot()["stats"]["done"], 1)

    async def test_stop_even_if_backend_ignores_cancel(self):
        running = asyncio.Event()
        sent = []

        async def execute(n, r, b):
            running.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass
            self.q.phase(n, "sending")
            sent.append(n)
            return b"data", "", ""

        self.work.side_effect = execute
        n = self.q.enqueue(BASE, b"ref")
        self.q.start()
        await asyncio.wait_for(running.wait(), 2)
        self.q.cancel(n)
        await self.wait(lambda: not self.q.live)
        self.assertEqual(self.q.state(n), "cancelled")
        self.assertFalse(sent)
        self.fail.assert_not_called()
        with self.assertRaises(PluginError):
            self.q.image(n, "reference")

    async def test_serial_and_priority_and_pause(self):
        order = []
        release = asyncio.Event()

        async def execute(n, *args):
            order.append(n)
            await release.wait()
            return b"img", "", ""

        self.work.side_effect = execute
        first, b, c, d = [self.q.enqueue(replace(BASE, message=str(i))) for i in range(4)]
        self.q.start()
        await self.wait(lambda: order)
        self.assertEqual(order, [first])
        self.q.action(dict(action="pause"))
        self.q.action(dict(action="first", id=d))
        self.q.action(dict(action="cancel", id=b))
        release.set()
        await self.wait(lambda: not self.q.live)
        self.assertEqual(order, [first])
        self.q.action(dict(action="resume"))
        await self.wait(lambda: not self.q.active())
        self.assertEqual(order, [first, d, c])
        self.assertEqual(self.q.state(b), "cancelled")

    async def test_clear_and_emergency(self):
        self.work.side_effect = lambda *args: None

        async def blocked(*args):
            await asyncio.Event().wait()

        self.work.side_effect = blocked
        n = self.q.enqueue(BASE)
        wait = self.q.enqueue(replace(BASE, message="4"))
        self.q.start()
        await self.wait(lambda: bool(self.q.live))
        with self.assertRaises(PluginError):
            self.q.action(dict(action="clear"))
        self.q.action(dict(action="clear", confirm=True))
        self.assertEqual(self.q.state(wait), "cancelled")
        self.assertEqual(self.q.state(n), "running")
        self.q.action(dict(action="stop_all", confirm=True))
        await self.wait(lambda: not self.q.live)
        self.assertTrue(self.q.paused)
        self.assertEqual(self.q.state(n), "cancelled")

    async def test_restart_never_replays_running(self):
        self.q.enqueue(BASE)
        self.q.db.execute("UPDATE jobs SET state='running'").connection.commit()
        another = JobQueue(self.path, self.work, self.fail, lambda req: True, {})
        self.assertEqual(another.state(1), "interrupted")
        self.assertFalse(another.active())
        await another.close()

    async def test_expiry(self):
        self.q.remember("public", "theme")
        n = self.q.enqueue(BASE, b"input")
        self.q.finish(n, "done", result=b"output")
        self.q.db.execute("UPDATE jobs SET ended=ended-3660")
        self.q.db.execute("UPDATE topics SET updated=updated-3660")
        self.q.prune()
        self.assertFalse(self.q.recent("group", "owner")[0])
        self.assertFalse(self.q.recall("public"))
        self.assertEqual(
            self.q.db.execute("SELECT reference,result FROM jobs").fetchone()[:], (None, None)
        )

    async def test_retry_explicit_only(self):
        self.work.side_effect = [ValueError("sensitive error"), (b"result", "", "")]
        api.logger.reset_mock()
        n = self.q.enqueue(BASE)
        self.q.start()
        await self.wait(lambda: self.q.state(n) == "failed")
        api.logger.warning.assert_called_once_with("绘图 #%s 未完成 (%s)", n, "ValueError")
        self.assertNotIn("sensitive", str(self.q.snapshot()))
        self.work.assert_awaited_once()
        with self.assertRaises(PluginError):
            self.q.action(dict(action="retry", id=n))
        self.q.action(dict(action="retry", id=n, confirm=True))
        await self.wait(lambda: self.q.state(n + 1) == "done")
        self.assertEqual(self.work.await_count, 2)
