"""Chat-side management, scoped to the requesting user and conversation."""

import asyncio

from .dashboard import SHARED_KEY
from .errors import PluginError
from .models import format_model_catalog, model_label
from .openai_images import API_JOB_KEY
from .quota import format_quota


class Controls:
    async def _login(self, event, caller):
        try:
            async for step in self.service.login(caller):
                if step["kind"] == "code":
                    # Never pass a device code to the LLM or to a group.
                    text = (
                        f"请打开官方登录页面 {step['url']}\n设备码 {step['code']}\n"
                        "请在自己的浏览器完成登录，不要把密码或令牌发给我。凭据将保存在机器人所在服务器。"
                    )
                else:
                    text = "你的绘图账号已登录。"
                await event.send(event.plain_result(text))
        except Exception:
            await event.send(event.plain_result("没有完成绘图账号登录，可稍后重新申请。"))
        finally:
            if self.logins.get(caller) is asyncio.current_task():
                self.logins.pop(caller, None)

    async def _models(self, event, caller, key, action, number):
        api = key == API_JOB_KEY
        scope = (event.unified_msg_origin, caller, key)
        pref = f"drawing_model:{caller}:{key}"
        if action == "reset_model":
            await self.put_kv_data(pref, "")
            return "已恢复管理员默认绘图模型。"
        if key in self.image_owners or (key == SHARED_KEY and self.dashboard.login_pending):
            raise PluginError("绘图账号正在忙，请稍后再查询模型。")
        if api:
            self._require_api()
            models = [{"model": m} for m in (await self.dashboard.list_openai_models())["models"]]
        else:
            models = await self.service.list_models(key)
        self._check(event)
        if not models:
            raise PluginError("没有找到可用的绘图模型。")
        if action == "set_model":
            previous = self.model_catalogs.get(scope, [])
            if not 1 <= number <= len(previous):
                raise PluginError("请先查看绘图模型列表，再指定其中的编号。")
            selected = previous[number - 1]["model"]
            if not any(m["model"] == selected for m in models):
                raise PluginError("可选模型已变更，请刷新列表。")
            await self.put_kv_data(pref, selected)
            return f"已切换到 {model_label(selected)}。"
        current = await self._drawing_model(caller, key)
        message = format_model_catalog(models, number or 1, current, use_api=api)
        self.model_catalogs.pop(scope, None)
        if len(self.model_catalogs) >= 128:
            del self.model_catalogs[next(iter(self.model_catalogs))]
        self.model_catalogs[scope] = models
        return message

    async def _control(self, event, action, number, backend):
        caller = self._check(event, private=action in ("login", "logout", "status"))
        if type(number) is not int or not 0 <= number < 2**63:
            raise PluginError("编号不正确。")
        if action == "help":
            return (
                "群聊每次都要真正 @我。可以请我画图、改一张附图或引用图、继续上次的作品、重画、"
                "查看进度、取消自己的任务、查额度、查看或切换模型和绘图模式。登录和退出仅限私聊。"
            )
        if action in ("tasks", "cancel"):
            rows = self.jobs.active(caller, event.unified_msg_origin)
            if action == "tasks":
                labels = dict(queued="等待中", running="正在画", reviewing="正在检查", sending="正在发送")
                return (
                    ("自己的任务：" + "，".join(f"第{r['id']}号 {labels[r['state']]}" for r in rows[:20]))
                    if rows
                    else "本会话没有进行中的绘图。"
                )
            if number:
                rows = [r for r in rows if r["id"] == number]
            if not rows:
                if not number and event.is_private_chat() and caller in self.logins:
                    self.logins.pop(caller).cancel()
                    return "已停止个人账号登录。"
                raise PluginError("没有找到你在这个会话中的待取消任务。")
            if len(rows) > 1:
                return "你有多项任务，请先指定要取消的编号：" + "、".join(str(r["id"]) for r in rows[:20])
            self.jobs.cancel(rows[0]["id"])
            return "这项绘图已经停止。"
        if action in ("login", "logout"):
            if self.account_mode == "shared":
                return "统一账号由管理员在后台管理。"
            if action == "logout":
                if self.jobs.active(caller):
                    raise PluginError("请先取消或等待你所有会话中的任务结束。")
                if caller in self.logins:
                    task = self.logins.pop(caller)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                await self.service.logout(caller)
                return "个人绘图账号已退出。"
            if caller not in self.logins:
                self.logins[caller] = asyncio.create_task(self._login(event, caller))
            return "正在私聊处理绘图登录，设备码由插件单独发送。请勿索取任何凭据。"
        if action == "set_mode":
            if backend not in ("api", "codex"):
                raise PluginError("请选择使用订阅或者按量计费的 API。")
            if backend == "api":
                self._require_api()
            await self.put_kv_data(f"drawing_backend:{caller}", backend)
            return "已切换至 API，出图将按量计费。" if backend == "api" else "已切换至订阅绘图。"
        api = await self._backend(caller) == "api"
        if action == "mode":
            return ("当前使用按量计费的 API。" if api else "当前使用订阅额度。") + (
                "可选 API 或订阅。" if self.config.get("openai_api_enabled") else "管理员未开放 API。"
            )
        key = API_JOB_KEY if api else self._account_key(caller)
        if action in ("models", "set_model", "reset_model"):
            return await self._models(event, caller, key, action, number)
        if action == "status":
            if api:
                self._require_api()
                return "已配置绘图 API。"
            data = await self.service.status(key)
            if data.get("busy"):
                return "账号正在忙。"
            return "绘图账号已登录。" if data.get("logged_in") else "绘图账号未登录。"
        if action == "quota":
            if api:
                return "当前使用 API，请管理员访问 https://platform.openai.com/usage 查看用量。"
            if key in self.image_owners or (key == SHARED_KEY and self.dashboard.login_pending):
                raise PluginError("绘图账号正在忙，请稍后再查询额度。")
            quota = await self.service.read_quota(key)
            return format_quota(quota, "统一账号" if key == SHARED_KEY else "我的账号")
        raise PluginError("没有这项绘图操作。")
