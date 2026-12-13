"""Durable, single-process job scheduling. Only the event loop changes job state."""

import asyncio
import contextvars
import json
import logging
import sqlite3
import time
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .errors import PluginError

log = logging.getLogger("astrbot")
ACTIVE = ("queued", "running", "reviewing", "sending")
RETRYABLE = ("failed", "interrupted")


@dataclass(frozen=True)
class Request:
    umo: str
    platform: str
    adapter: str
    group: str
    sender: str
    nickname: str
    message: str
    owner: str
    key: str
    backend: str
    model: str
    quality: str
    ratio: str
    action: str
    original: str
    prompt: str
    persona: str = ""
    topic: str = ""
    bot: str = ""


class JobQueue:
    def __init__(self, path: Path, execute, failed, available, config):
        self.config = config
        self.execute, self.failed, self.available = execute, failed, available
        self.live = {}
        self.wake = asyncio.Event()
        self.scheduler = None
        self.closed = False
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=2)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
          PRAGMA journal_mode=WAL;
          PRAGMA secure_delete=ON;
          CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, state TEXT NOT NULL,
            created REAL, started REAL, ended REAL, priority INTEGER DEFAULT 0,
            owner TEXT, umo TEXT, payload TEXT NOT NULL, error TEXT DEFAULT '',
            dedup TEXT UNIQUE, reference BLOB, result BLOB, has_ref INTEGER,
            gallery TEXT DEFAULT '', caption TEXT DEFAULT '');
          CREATE INDEX IF NOT EXISTS queue_order ON jobs(state,priority,id);
          CREATE INDEX IF NOT EXISTS recent ON jobs(umo,owner,ended);
          CREATE TABLE IF NOT EXISTS prefs(k TEXT PRIMARY KEY, v TEXT);
          CREATE TABLE IF NOT EXISTS topics(k TEXT PRIMARY KEY, v TEXT, updated REAL);
          CREATE TABLE IF NOT EXISTS drafts(k TEXT PRIMARY KEY, image BLOB,
              FOREIGN KEY(k) REFERENCES topics(k) ON DELETE CASCADE);
          PRAGMA foreign_keys=ON;
        """)
        with self.db:
            self.db.execute(
                """UPDATE jobs SET state='interrupted',ended=?,error=?
                              WHERE state IN ('running','reviewing','sending')""",
                (time.time(), "服务重启，未自动重试。请先核对是否已经发送。"),
            )
            if not config.get("resume_queue", True):
                self.db.execute(
                    "UPDATE jobs SET state='cancelled', ended=? WHERE state='queued'", (time.time(),)
                )
        self.prune()
        self.paused = bool(self.db.execute("SELECT 1 FROM prefs WHERE k='paused'").fetchone())

    @property
    def cutoff(self):
        return time.time() - self.config.get("context_minutes", 60) * 60

    def prune(self):
        now = time.time()
        with self.db:
            self.db.execute(
                "DELETE FROM jobs WHERE ended < ?", (now - self.config.get("history_days", 7) * 86400,)
            )
            self.db.execute("DELETE FROM topics WHERE updated < ?", (self.cutoff,))
            self.db.execute(
                """UPDATE jobs SET result=NULL, reference=NULL
                               WHERE ended < ? AND (result IS NOT NULL OR reference IS NOT NULL)""",
                (self.cutoff,),
            )
            # Bound completed image caches independently of the gallery. Never evict pending input.
            size = 0
            for row in self.db.execute("""SELECT id,coalesce(length(result),0)+coalesce(length(reference),0) AS n
                  FROM jobs WHERE ended IS NOT NULL AND (result IS NOT NULL OR reference IS NOT NULL)
                  ORDER BY ended DESC""").fetchall():
                size += row["n"]
                if size > 256 * 1024**2:
                    self.db.execute(
                        "UPDATE jobs SET result=NULL, reference=NULL WHERE id=?", (row["id"],)
                    )

    def remember(self, scope, value, image=None):
        with self.db:
            if value:
                self.db.execute(
                    "INSERT OR REPLACE INTO topics VALUES (?,?,?)", (scope, value, time.time())
                )
                if image:
                    self.db.execute("INSERT OR REPLACE INTO drafts VALUES (?,?)", (scope, image))
            else:
                self.db.execute("DELETE FROM topics WHERE k=?", (scope,))

    def draft_image(self, scope):
        row = self.db.execute(
            "SELECT image FROM drafts JOIN topics USING(k) WHERE k=? AND updated>?", (scope, self.cutoff)
        ).fetchone()
        return row[0] if row else None

    def recall(self, scope):
        row = self.db.execute(
            "SELECT v FROM topics WHERE k=? AND updated>?", (scope, self.cutoff)
        ).fetchone()
        return row[0] if row else ""

    def recent(self, umo, owner, number=0):
        row = self.db.execute(
            """SELECT id,payload FROM jobs WHERE umo=? AND owner=? AND state='done'
                 AND ended>? AND (?=0 OR id=?) ORDER BY ended DESC LIMIT 1""",
            (umo, owner, self.cutoff, number, number),
        ).fetchone()
        return (row["id"], Request(**json.loads(row["payload"]))) if row else (None, None)

    def image(self, number, kind):
        if kind not in {"reference", "result"}:
            raise PluginError("未知的图片类型。")
        row = self.db.execute(f"SELECT {kind},has_ref,ended FROM jobs WHERE id=?", (number,)).fetchone()
        if not row or (row["ended"] and row["ended"] <= self.cutoff):
            raise PluginError("图片已过期，请重新附图。")
        if row[kind] is None and (kind == "result" or row["has_ref"]):
            raise PluginError("图片已释放，请重新附图。")
        return row[kind]

    def enqueue(self, req, reference=None, retry=False):
        if self.closed:
            raise PluginError("绘图服务正在重启。")
        token = json.dumps([req.umo, req.sender, req.message]) if req.message and not retry else None
        with self.db:
            cur = self.db.execute(
                """INSERT OR IGNORE INTO jobs
              (state,created,owner,umo,payload,dedup,reference,has_ref) VALUES ('queued',?,?,?,?,?,?,?)""",
                (
                    time.time(),
                    req.owner,
                    req.umo,
                    json.dumps(asdict(req), ensure_ascii=False),
                    token,
                    reference,
                    int(reference is not None),
                ),
            )
            if not cur.rowcount:
                raise PluginError("这条消息已处理过，不重复生成。")
        self.wake.set()
        return cur.lastrowid

    def active(self, owner=None, umo=None):
        return self.db.execute(
            """SELECT id,state,payload FROM jobs WHERE ended IS NULL
               AND (? IS NULL OR owner=?) AND (? IS NULL OR umo=?)
               ORDER BY (state='queued'), priority DESC,id""",
            (owner, owner, umo, umo),
        ).fetchall()

    def start(self):
        if not self.scheduler and not self.closed:
            self.scheduler = asyncio.create_task(self._schedule(), context=contextvars.Context())

    async def _schedule(self):
        while not self.closed:
            self.wake.clear()
            try:
                if not self.paused:
                    keys = {key for key, _ in self.live.values()}
                    for row in self.active():
                        if row["state"] != "queued":
                            continue
                        if len(keys) >= self.config.get("max_sessions", 4):
                            break
                        req = Request(**json.loads(row["payload"]))
                        if req.key in keys or not self.available(req):
                            continue
                        n = row["id"]
                        with self.db:
                            self.db.execute(
                                "UPDATE jobs SET state='running',started=? WHERE id=?", (time.time(), n)
                            )
                        task = asyncio.create_task(self._work(n, req))
                        self.live[n] = (req.key, task)
                        keys.add(req.key)
                        task.add_done_callback(lambda t, number=n: self._finished(number, t))
            except Exception as exc:
                log.error("绘图排队异常 (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self.wake.wait(), 2)
            except TimeoutError:
                pass

    def _finished(self, n, task):
        self.live.pop(n, None)
        if not task.cancelled() and task.exception():
            log.error("绘图任务异常 #%s (%s)", n, type(task.exception()).__name__)
        self.wake.set()

    def state(self, n):
        row = self.db.execute("SELECT state FROM jobs WHERE id=?", (n,)).fetchone()
        if not row:
            raise PluginError("找不到这项任务。")
        return row[0]

    def phase(self, n, state):
        if self.closed or self.state(n) not in ("running", "reviewing"):
            raise asyncio.CancelledError
        with self.db:
            self.db.execute("UPDATE jobs SET state=? WHERE id=?", (state, n))

    def finish(self, n, state, error="", result=None, gallery="", caption=""):
        with self.db:
            self.db.execute(
                """UPDATE jobs SET state=?, ended=?, error=?,result=?,gallery=?,caption=?,
                        reference=CASE WHEN ?='cancelled' THEN NULL ELSE reference END
                        WHERE id=? AND ended IS NULL""",
                (state, time.time(), error, result, gallery, caption, state, n),
            )

    async def _work(self, n, req):
        try:
            data, gallery, caption = await self.execute(n, req, self.image(n, "reference"))
            self.finish(n, "done", result=data, gallery=gallery, caption=caption)
            self.prune()
        except asyncio.CancelledError:
            self.finish(n, "interrupted" if self.closed else "cancelled")
            raise
        except Exception as exc:
            if self.state(n) not in ACTIVE:
                return
            reason = (
                str(exc) if isinstance(exc, PluginError) else "任务未完成，请检查服务连接和绘图配置。"
            )
            log.warning("绘图 #%s 未完成 (%s)", n, type(exc).__name__)
            self.finish(n, "failed", reason)
            try:
                await asyncio.wait_for(self.failed(req, reason), 15)
            except Exception:
                log.warning("绘图失败通知未送达 #%s", n)

    def cancel(self, n):
        state = self.state(n)
        if state == "sending":
            raise PluginError("图片已经开始发送，无法撤回。")
        if state not in ACTIVE:
            raise PluginError("任务已经结束。")
        # Mark first. Even if the upstream call ignores cancellation, phase() prevents delivery.
        self.finish(n, "cancelled", "已取消")
        if n in self.live:
            self.live[n][1].cancel()
        self.wake.set()

    def action(self, body):
        if not isinstance(body, dict):
            raise PluginError("无效的操作。")
        op, n = body.get("action"), body.get("id")
        if op in ("clear", "stop_all") and body.get("confirm") is not True:
            raise PluginError("请先确认批量操作。")
        if op in ("pause", "resume", "stop_all"):
            self.paused = op != "resume"
            with self.db:
                self.db.execute(
                    "INSERT OR REPLACE INTO prefs VALUES ('paused','1')"
                    if self.paused
                    else "DELETE FROM prefs WHERE k='paused'"
                )
        if op in ("clear", "stop_all"):
            for row in self.active():
                if row["state"] == "queued" or (op == "stop_all" and row["state"] != "sending"):
                    self.cancel(row["id"])
        elif op in ("pause", "resume"):
            pass
        elif type(n) is not int or not 0 < n < 2**63:
            raise PluginError("请选择有效任务。")
        elif op == "cancel":
            self.cancel(n)
        elif op == "first" and self.state(n) == "queued":
            with self.db:
                self.db.execute(
                    "UPDATE jobs SET priority=(SELECT max(priority)+1 FROM jobs) WHERE id=?", (n,)
                )
        elif op == "retry" and self.state(n) in RETRYABLE:
            if body.get("confirm") is not True:
                raise PluginError("重试可能产生额外用量，请先确认。")
            row = self.db.execute("SELECT payload,has_ref FROM jobs WHERE id=?", (n,)).fetchone()
            req = Request(**json.loads(row[0]))
            self.enqueue(
                replace(req, topic=""), self.image(n, "reference") if row[1] else None, retry=True
            )
        else:
            raise PluginError("任务状态已改变，请刷新后重试。")
        self.wake.set()

    def snapshot(self, page=1):
        today = time.mktime((*time.localtime()[:3], 0, 0, 0, 0, 0, -1))
        stats = dict(
            self.db.execute("SELECT state,count(*) FROM jobs WHERE ended>=? GROUP BY state", (today,))
        )
        total = self.db.execute("SELECT count(*) FROM jobs WHERE ended IS NOT NULL").fetchone()[0]
        pages = max(1, (total + 19) // 20)
        page = min(pages, max(1, page))
        rows = self.db.execute(
            """SELECT id,state,created,started,ended,payload,error,has_ref,
           reference IS NOT NULL AS ref_available, result IS NOT NULL AS output_available,caption,gallery FROM jobs
           WHERE ended IS NULL OR id IN (SELECT id FROM jobs WHERE ended IS NOT NULL ORDER BY ended DESC LIMIT 20 OFFSET ?)
           ORDER BY ended IS NOT NULL, ended DESC,(state='queued'),priority DESC,id""",
            ((page - 1) * 20,),
        ).fetchall()
        jobs = []
        for row in rows:
            item = dict(row)
            req = json.loads(item.pop("payload"))
            item.update(
                {
                    k: req[k]
                    for k in (
                        "nickname",
                        "group",
                        "adapter",
                        "original",
                        "prompt",
                        "model",
                        "ratio",
                        "backend",
                        "action",
                    )
                }
            )
            jobs.append(item)
        return dict(jobs=jobs, paused=self.paused, stats=stats, page=page, pages=pages, total=total)

    async def close(self):
        self.closed = True
        if self.scheduler:
            self.scheduler.cancel()
            await asyncio.gather(self.scheduler, return_exceptions=True)
        tasks = [t for _, t in self.live.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with self.db:
            self.db.execute(
                """UPDATE jobs SET state='interrupted',ended=? WHERE state IN
                              ('running','reviewing','sending')""",
                (time.time(),),
            )
        self.db.close()
