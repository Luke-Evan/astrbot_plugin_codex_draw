import asyncio
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from test_plugin import load_plugin


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.plugin = load_plugin(self.temp.name)
        self.plugin.config["account_mode"] = "shared"
        self.controller = self.plugin.dashboard
        self.key = self.plugin._account_key("caller")

    async def asyncTearDown(self):
        await self.plugin.terminate()
        self.temp.cleanup()

    async def test_settings_save_updates_live_runtime_and_disk_config(self):
        state = await self.controller.save_settings({"generation_timeout": 400, "allowed_users": ["qq:1", "qq:1"], "allow_group_images": True})
        self.assertEqual(self.plugin.service.settings.generation_timeout, 400)
        self.assertEqual(state["settings"]["allowed_users"], ["qq:1"])
        self.assertTrue(self.plugin.config.saved["allow_group_images"])

    async def test_api_settings_and_secret_presence(self):
        self.assertFalse(self.controller.state()["openai_key_configured"])
        state = await self.controller.save_settings({
            "openai_api_enabled": True, "openai_image_model": "gpt-image-2", "openai_image_quality": "low",
            "openai_api_key": "  test-only-key  ",
        })
        self.assertTrue(state["openai_key_configured"])
        self.assertTrue(state["settings"]["openai_api_enabled"])
        self.assertEqual(self.plugin.service.settings.openai_image_model, "gpt-image-2")
        self.assertEqual(self.plugin.service.settings.openai_image_quality, "low")
        self.assertEqual(self.plugin.config.saved["openai_api_key"], "test-only-key")
        self.assertNotIn("openai_api_key", state["settings"])
        self.assertNotIn("test-only-key", str(state))
        self.assertNotIn("test-only-key", repr(self.plugin.service.settings))
        key_revision = state["openai_key_revision"]
        with self.assertRaisesRegex(Exception, "模型 ID"):
            await self.controller.save_settings({"openai_image_model": "sk-secret"})
        self.assertEqual(self.plugin.service.settings.openai_image_model, "gpt-image-2")

        await self.controller.save_settings({"openai_image_quality": "medium"})
        self.assertEqual(self.plugin.config.saved["openai_api_key"], "test-only-key")
        self.assertEqual(self.controller.state()["openai_key_revision"], key_revision)
        with patch.object(self.plugin.config, "save_config", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Exception, "保存失败"):
                await self.controller.save_settings({"openai_api_key": "replacement-key"})
        self.assertEqual(self.plugin.config["openai_api_key"], "test-only-key")
        self.assertEqual(self.plugin.service.settings.openai_api_key, "test-only-key")
        self.assertEqual(self.controller.state()["openai_key_revision"], key_revision)
        replacement = await self.controller.save_settings({"openai_api_key": "replacement-key"})
        self.assertEqual(self.plugin.service.settings.openai_api_key, "replacement-key")
        self.assertNotEqual(replacement["openai_key_revision"], key_revision)
        state = await self.controller.save_settings({"openai_api_key": ""})
        self.assertFalse(state["openai_key_configured"])
        self.assertEqual(self.plugin.config.saved["openai_api_key"], "")
        self.assertNotEqual(state["openai_key_revision"], replacement["openai_key_revision"])

    async def test_catalog_discards_results_if_key_was_replaced_during_lookup(self):
        plugin_error = sys.modules["plugin_under_test.codex_images.errors"].PluginError
        await self.controller.save_settings({"openai_api_key": "old-key"})
        started = asyncio.Event()
        finish = asyncio.Event()

        async def list_models(settings):
            self.assertEqual(settings.openai_api_key, "old-key")
            started.set()
            await finish.wait()
            return ["gpt-image-2"]

        self.plugin.service.api.list_models = list_models
        lookup = asyncio.create_task(self.controller.list_openai_models())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            await asyncio.wait_for(
                self.controller.save_settings({"openai_api_key": "new-key"}), timeout=5,
            )
            finish.set()
            with self.assertRaises(plugin_error):
                await lookup
        finally:
            lookup.cancel()
            await asyncio.gather(lookup, return_exceptions=True)

    async def test_invalid_settings_are_atomic(self):
        original = dict(self.plugin.config)
        for payload in [[], {"token": "secret"}, {"allow_group_images": "false"}, {"account_mode": "anything"},
                        {"allowed_users": ["bad"]}, {"allowed_users": ["qq:"]}, {"allowed_users": ["qq:1 2"]},
                        {"request_timeout": 0}, {"model": []}, {"allow_all_users": "true"}, {"allow_all_users": 1},
                        {"allow_all_users": None}, {"openai_api_key": None}, {"openai_api_key": "invalid\nheader"}]:
            with self.subTest(payload=payload), self.assertRaises(Exception):
                await self.controller.save_settings(payload)
            self.assertEqual(dict(self.plugin.config), original)

    async def test_all_users_default_save_rollback_and_allowlist_restoration(self):
        from test_plugin import Event
        self.assertFalse(self.controller.state()["settings"]["allow_all_users"])
        self.plugin.config["allowed_users"] = ["qq:allowed"]
        with patch.object(self.plugin.config, "save_config", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Exception, "保存失败"):
                await self.controller.save_settings({"allow_all_users": True})
        self.assertFalse(self.controller.state()["settings"]["allow_all_users"])
        await self.controller.save_settings({"allow_all_users": True})
        self.assertTrue(self.plugin.config.saved["allow_all_users"])
        self.assertTrue(self.plugin._check(Event(sender="visitor")))
        await self.controller.save_settings({"allow_all_users": False})
        self.assertFalse(self.plugin.config.saved["allow_all_users"])
        self.assertEqual(self.plugin.config.saved["allowed_users"], ["qq:allowed"])
        with self.assertRaisesRegex(Exception, "使用名单"):
            self.plugin._check(Event(sender="visitor"))
        self.assertTrue(self.plugin._check(Event(sender="allowed")))

    async def test_save_failure_rolls_back_memory(self):
        original = dict(self.plugin.config)
        with patch.object(self.plugin.config, "save_config", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(Exception, "保存失败"):
                await self.controller.save_settings({"model": "new"})
        self.assertEqual(dict(self.plugin.config), original)
        self.assertEqual(self.plugin.service.settings.model, "")

    async def test_active_task_blocks_settings_changes(self):
        self.plugin.image_owners[self.key] = "owner"
        with self.assertRaisesRegex(Exception, "任务正在运行"):
            await self.controller.save_settings({"account_mode": "personal"})

    async def test_background_login_survives_http_response_and_clears_code(self):
        gate = asyncio.Event()
        async def login(key):
            self.assertEqual(key, self.key)
            yield {"kind": "code", "url": "https://auth.openai.com/codex/device", "code": "TEST-1234"}
            await gate.wait()
            yield {"kind": "complete"}
        self.plugin.service.login = login
        state = await self.controller.start_login()
        self.assertTrue(state["login_pending"])
        await asyncio.sleep(0)
        self.assertEqual(self.controller.state()["account"]["code"], "TEST-1234")
        original_task = self.controller.login_task
        await self.controller.start_login()
        self.assertIs(self.controller.login_task, original_task)
        gate.set()
        await self.controller.login_task
        self.assertEqual(self.controller.state()["account"]["status"], "logged_in")
        self.assertNotIn("code", self.controller.state()["account"])

    async def test_cancel_closes_login_and_hides_device_code(self):
        cleaned = asyncio.Event()
        async def login(key):
            try:
                yield {"kind": "code", "url": "https://auth.openai.com/codex/device", "code": "SECRET"}
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        self.plugin.service.login = login
        await self.controller.start_login()
        await asyncio.sleep(0)
        state = await self.controller.cancel()
        self.assertTrue(cleaned.is_set())
        self.assertFalse(state["login_pending"])
        self.assertNotIn("SECRET", str(state))

    async def test_unexpected_login_failure_never_exposes_exception(self):
        async def login(key):
            raise RuntimeError("credential-secret")
            yield
        self.plugin.service.login = login
        await self.controller.start_login()
        await self.controller.login_task
        self.assertEqual(self.controller.state()["account"]["status"], "error")
        self.assertNotIn("credential-secret", str(self.controller.state()))

    async def test_logout_uses_shared_account(self):
        self.plugin.service.logout = AsyncMock()
        self.controller.quota = {"status": "ready", "data": {}}
        state = await self.controller.logout()
        self.plugin.service.logout.assert_awaited_once_with(self.key)
        self.assertEqual(state["account"]["status"], "signed_out")
        self.assertIsNone(state["quota"])

    async def test_quota_is_explicit_and_cached_only_for_state_polling(self):
        from codex_images.quota import normalize_quota
        snapshot = normalize_quota({"rateLimits": {"primary": {"usedPercent": 25}}})
        self.plugin.service.read_quota = AsyncMock(return_value=snapshot)
        state = await self.controller.refresh_quota()
        self.assertEqual(state["quota"]["data"], snapshot)
        self.assertEqual(self.controller.state()["quota"]["status"], "ready")
        self.plugin.service.read_quota.assert_awaited_once_with(self.key)
        state["quota"]["data"]["buckets"].clear()
        self.assertTrue(self.controller.state()["quota"]["data"]["buckets"])
        self.plugin.service.read_quota = AsyncMock(side_effect=RuntimeError("credential-secret"))
        state = await self.controller.refresh_quota()
        self.assertEqual(state["quota"]["status"], "error")
        self.assertNotIn("data", state["quota"])
        self.assertNotIn("credential-secret", str(state))

    async def test_quota_respects_mode_and_busy_and_clears_on_account_change(self):
        self.plugin.service.read_quota = AsyncMock()
        self.plugin.config["account_mode"] = "personal"
        with self.assertRaisesRegex(Exception, "独立账号"):
            await self.controller.refresh_quota()
        self.plugin.config["account_mode"] = "shared"
        self.plugin.image_owners[self.key] = "owner"
        with self.assertRaisesRegex(Exception, "任务"):
            await self.controller.refresh_quota()
        self.plugin.service.read_quota.assert_not_awaited()
        self.plugin.image_owners.clear()
        self.controller.quota = {"status": "ready", "data": {}}
        self.plugin.service.status = AsyncMock(return_value={"logged_in": False})
        self.assertIsNone((await self.controller.refresh())["quota"])
        self.controller.quota = {"status": "ready", "data": {}}
        self.assertIsNone((await self.controller.save_settings({"account_mode": "personal"}))["quota"])

    async def test_dashboard_routes_require_actual_dashboard_admin(self):
        self.plugin.config["allow_all_users"] = True
        web = types.ModuleType("astrbot.api.web")
        request = types.SimpleNamespace(username=None, json=AsyncMock(return_value={"model": "test"}))
        web.request = request
        web.json_response = lambda data, **kwargs: (200, data)
        web.error_response = lambda message, **kwargs: (kwargs.get("status_code", 400), message)
        web.stream_response = lambda data, **kwargs: (200, b"".join(data), kwargs["headers"])
        api = types.ModuleType("astrbot.api")
        api.logger = types.SimpleNamespace(error=lambda *args: None)
        source = Path(__file__).resolve().parents[1] / "codex_images" / "web_api.py"
        with patch.dict(sys.modules, {"astrbot.api.web": web, "astrbot.api": api}):
            spec = importlib.util.spec_from_file_location("plugin_under_test.codex_images.web_api", source)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        routes = []
        context = types.SimpleNamespace(get_config=lambda: {"dashboard": {"username": "owner"}},
                                        register_web_api=lambda *args: routes.append(args))
        endpoint = module.DashboardAPI(context, self.controller)
        endpoint.register()
        self.assertEqual(len(routes), 14)
        _, list_models, methods, _ = next(
            route for route in routes if route[0].endswith("/dashboard/openai-models")
        )
        self.assertEqual(methods, ["POST"])
        self.plugin.service.api.list_models = AsyncMock(return_value=["gpt-image-2"])
        for username in [None, "another-user", "api_key:123"]:
            request.username = username
            for _, handler, _, _ in routes:
                result = await handler()
                self.assertEqual(result[0], 403)
        request.json.assert_not_awaited()
        self.plugin.service.api.list_models.assert_not_awaited()
        request.username = "owner"
        self.assertEqual((await endpoint.state())[0], 200)
        self.assertEqual((await endpoint.settings())[0], 200)
        self.assertEqual(self.plugin.service.settings.model, "test")
        settings = await self.controller.save_settings({"openai_api_key": "stored-key"})
        self.assertFalse(settings["settings"]["openai_api_enabled"])
        request.json.reset_mock()
        request.json.return_value = {"openai_api_key": "unsaved-key"}
        self.assertEqual(await list_models(), (200, {"models": ["gpt-image-2"]}))
        self.plugin.service.api.list_models.assert_awaited_once_with(self.plugin.service.settings)
        self.assertEqual(self.plugin.service.settings.openai_api_key, "stored-key")
        request.json.assert_not_awaited()
        from PIL import Image

        path = Path(self.temp.name) / "generated.png"
        with Image.new("RGB", (32, 32), "blue") as image:
            image.save(path)
        self.plugin.gallery.save(path, backend="api", model="gpt-image-2", prompt="蓝色", max_image_bytes=4096)
        request.query = types.SimpleNamespace(get=lambda key, default="", **kwargs: default)
        listing = (await endpoint.gallery())[1]
        self.assertEqual(listing["total"], 1)
        item_id = listing["items"][0]["id"]
        request.query = {"id": item_id}
        self.assertTrue((await endpoint.gallery_preview())[1]["image"])
        status, data, headers = await endpoint.gallery_download()
        self.assertEqual(status, 200)
        self.assertEqual(data, path.read_bytes())
        self.assertEqual(headers["Cache-Control"], "no-store")
        request.query = {"id": "../auth.json"}
        self.assertEqual((await endpoint.gallery_download())[0], 400)
