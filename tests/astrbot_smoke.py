"""Exercise the installed AstrBot SDK with fake QQ, chat, and image services."""

import asyncio
import functools
import importlib
import itertools
import json
import os
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image as PILImage

tmp = tempfile.TemporaryDirectory(prefix="astrbot-chat-test-")
os.environ["ASTRBOT_ROOT"] = tmp.name
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import At, Image, Plain, Reply
from astrbot.core.agent.message import Message, TextPart
from astrbot.core.pipeline.context_utils import call_event_hook
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import EventType
from astrbot.core.star.star_handler import star_handlers_registry as reg
from astrbot.core.star.updater import _PluginUpdater

try:
    from astrbot.core.astr_agent_runtime.tool_executor import FunctionToolExecutor
except ModuleNotFoundError:  # AstrBot 4.29
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

try:
    from astrbot.core.agent.message import dump_messages
except ImportError:  # AstrBot 4.29
    from astrbot.core.agent.message import dump_messages_with_checkpoints as dump_messages

seq = itertools.count(100)


class Event(AstrMessageEvent):
    def __init__(self, text, at=True, extra=None, private=False):
        m = AstrBotMessage()
        m.type = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
        m.group_id = "" if private else "200"
        m.self_id = "10"
        m.sender = MessageMember("11", "user")
        m.message = ([At(qq="10" if at is True else at)] if at else []) + [Plain(text)] + (extra or [])
        m.message_str = text
        m.message_id = str(next(seq))
        m.raw_message = {}
        m.session_id = "200"
        super().__init__(text, m, PlatformMetadata("aiocqhttp", "test", "local"), "200")
        self.sent = []

    async def send(self, result):
        self._has_send_oper = True
        self.sent.append(result)


async def wait_done(plugin):
    async with asyncio.timeout(3):
        while plugin.jobs.active() or plugin.jobs.live:
            await asyncio.sleep(0.01)


async def main():
    name = "astrbot_plugin_codex_draw"
    mod = importlib.import_module(name + ".main")
    md = star_map[mod.__name__]
    md.name = name
    _PluginUpdater.inspect_plugin_directory(Path(__file__).resolve().parents[1])
    fakebot = SimpleNamespace(
        send_group_msg=AsyncMock(), send_private_msg=AsyncMock(), _wsr_api_clients={"10": 1}
    )
    adapter = SimpleNamespace(meta=lambda: SimpleNamespace(id="local"), get_client=lambda: fakebot)
    routes = []

    async def send(umo, chain):
        assert umo == "local:GroupMessage:200", umo
        await AiocqhttpMessageEvent.send_message(fakebot, chain, None, True, "200")
        return True

    ctx = SimpleNamespace(
        get_config=lambda *a, **kw: {"plugin_set": ["*"]},
        get_current_chat_provider_id=AsyncMock(return_value="mock"),
        persona_manager=SimpleNamespace(get_persona_v3_by_id=lambda _: {"prompt": "测试人格"}),
        platform_manager=SimpleNamespace(platform_insts=[adapter]),
        send_message=send,
        register_web_api=lambda *args: routes.append(args),
    )

    async def llm(**kw):
        if kw.get("image_urls"):
            assert "测试人格" in kw["system_prompt"]
            assert Path(kw["image_urls"][0]).is_file()
            return SimpleNamespace(completion_text="红色方块")
        msg = json.loads(kw["prompt"])["current"]
        decision = "no" if msg == "能画画吗" else "ask" if msg == "定制一组贺卡" else "draw"
        return SimpleNamespace(
            completion_text=json.dumps(
                {
                    "decision": decision,
                    "continue": msg.startswith(("第一张", "我也")),
                    "topic": "苹果包装和贺卡" if decision == "ask" else "",
                }
            )
        )

    ctx.llm_generate = llm
    settings = {
        "account_mode": "shared",
        "allow_group_images": True,
        "allow_all_users": True,
        "gallery_enabled": True,
    }
    p = md.star_cls = md.star_cls_type(ctx, settings)
    for h in reg.get_handlers_by_module_name(md.module_path):
        assert h.event_type != EventType.AdapterMessageEvent
        h.handler = functools.partial(h.handler, p)
    p.get_kv_data = AsyncMock(side_effect=lambda k, d: d)
    p.put_kv_data = AsyncMock()
    await p.initialize()
    assert len(routes) == 14
    refs = []

    async def generate(key, prompt, **kwargs):
        if kwargs.get("reference_loader"):
            refs.append(await kwargs["reference_loader"]())
        path = Path(tmp.name) / "mock" / "img.png"
        path.parent.mkdir(exist_ok=True)
        PILImage.new("RGB", (20, 20), "red").save(path)
        return [path]

    p.service.generate = AsyncMock(side_effect=generate)
    p.service.generate_api = AsyncMock(side_effect=AssertionError)

    async def hook(event):
        req = ProviderRequest(prompt=event.get_message_str(), system_prompt="persona", func_tool=None)
        existing = TextPart(text="其他插件的内容")
        req.extra_user_content_parts.append(existing)
        event.set_extra("_trace_persona_id", "mock")
        await call_event_hook(event, EventType.OnLLMRequestEvent, req)
        assert req.system_prompt == "persona" and req.prompt == event.get_message_str()
        assert req.extra_user_content_parts[0] is existing
        if req.func_tool:
            assert len(req.extra_user_content_parts) == 2
            part = req.extra_user_content_parts[-1]
            assert isinstance(part, TextPart) and part.text.startswith(mod.GUIDE)
            assert part.model_dump_for_context()["_no_save"] is True
            # Round-trip the SDK's actual request into the next turn's context.
            message = Message.model_validate(await req.assemble_context())
            assert dump_messages([message])[0]["content"] == [
                {"type": "text", "text": req.prompt},
                existing.model_dump(),
            ]
        else:
            assert req.extra_user_content_parts == [existing]
        return req

    def drawing_context(req):
        return json.loads(req.extra_user_content_parts[-1].text.removeprefix(mod.GUIDE))

    async def run(event, action, **params):
        req = await hook(event)
        assert req.func_tool and req.func_tool.get_tool("draw_picture"), "no hook"
        name = "draw_picture" if action in ("create", "redo", "prepare", "edit") else "drawing_control"
        tool = req.func_tool.get_tool(name)
        rc = SimpleNamespace(context=SimpleNamespace(event=event, context=ctx), tool_call_timeout=5)
        results = [r async for r in FunctionToolExecutor.execute(tool, rc, action=action, **params)]
        return results[0].content[0].text

    session_store = (
        patch(
            "astrbot.core.star.session_plugin_manager.sp.get_async", new=AsyncMock(return_value={})
        )
        if mod.SessionPluginManager is not None
        else nullcontext()
    )
    try:
        with session_store:
            for event in [
                Event("画只猫", False),
                Event("画只猫", "all"),
                Event("画只猫", "99"),
                Event("/codex画图 猫"),
                Event("水彩", False, [Reply(id="11", sender_id="10")]),
            ]:
                assert not (await hook(event)).func_tool
            settings["allow_group_images"] = False
            assert not (await hook(Event("画只猫"))).func_tool
            settings["allow_group_images"] = True
            for config in (
                {"plugin_set": ["*"], "disabled_plugins": [name]},
                {"plugin_set": []},
                {"plugin_set": ["other"]},
            ):
                with patch.object(ctx, "get_config", return_value=config):
                    assert not (await hook(Event("画只猫"))).func_tool
            with patch.object(ctx, "get_config", return_value={"plugin_set": [name]}):
                assert (await hook(Event("画只猫"))).func_tool
            if mod.SessionPluginManager is not None:
                with patch.object(
                    mod.SessionPluginManager, "is_plugin_enabled_for_session", return_value=False
                ):
                    assert not (await hook(Event("画只猫"))).func_tool
            assert "没有明确" in await run(Event("能画画吗"), "create")
            assert "尚未生图" in await run(Event("定制一组贺卡"), "prepare")
            assert p.service.generate.await_count == 0
            other = Event("我也来一张")
            other.message_obj.sender.user_id = "25"
            assert drawing_context(await hook(other)) == {
                "current": "我也来一张",
                "series": "苹果包装和贺卡",
                "pending": "",
                "recent": "",
            }
            assert drawing_context(await hook(Event("继续")))["pending"] == "定制一组贺卡"
            othergroup = Event("我也来一张")
            othergroup.message_obj.group_id = "301"
            othergroup.session_id = "301"
            assert not drawing_context(await hook(othergroup))["series"]
            event = Event("第一张写小鱼，祝你开心")
            assert "已收到" in await run(event, "create", prompt="苹果贺卡", ratio="9:16")
            assert "已收到" not in await run(event, "create", prompt="苹果贺卡")
            await wait_done(p)
            assert (
                p.service.generate.await_count == 1
                and p.service.generate.call_args.kwargs["ratio"] == "9:16"
            )
            assert "祝你开心" in p.service.generate.call_args.args[1]
            assert drawing_context(await hook(Event("再来一张")))["recent"] == event.get_message_str()
            assert not drawing_context(await hook(other))["recent"]
            assert fakebot.send_group_msg.await_count == 2
            caption, picture = fakebot.send_group_msg.await_args_list
            assert caption.kwargs["group_id"] == picture.kwargs["group_id"] == 200
            msg = caption.kwargs["message"]
            assert [m["type"] for m in msg] == ["reply", "text"], msg
            assert [m["type"] for m in picture.kwargs["message"]] == ["image"]
            assert (
                msg[0]["data"]["id"] == event.message_obj.message_id
                and "红色方块" in msg[1]["data"]["text"]
            )
            assert p.gallery.list(1, "", "")["total"] == 1
            _, delivered = p.jobs.recent(event.unified_msg_origin, p._check(event))
            settings["quote_reply"] = False
            sample = Path(tmp.name) / "delivery.png"
            PILImage.new("RGB", (20, 20), "red").save(sample)
            await p._send(delivered, "无引用", sample)
            await p._send(delivered, "单独通知")
            assert [
                [m["type"] for m in call.kwargs["message"]]
                for call in fakebot.send_group_msg.await_args_list[2:]
            ] == [["text"], ["image"], ["text"]]
            settings["quote_reply"] = True
            # Force a context switch after each send to expose interleaved deliveries.
            async def delayed_send(umo, chain):
                await asyncio.sleep(0)
                return await send(umo, chain)

            with patch.object(ctx, "send_message", delayed_send):
                await asyncio.gather(p._send(delivered, "甲", sample), p._send(delivered, "乙", sample))
            assert [
                [m["type"] for m in call.kwargs["message"]]
                for call in fakebot.send_group_msg.await_args_list[5:]
            ] == [["reply", "text"], ["image"]] * 2
            assert "没有你" in await run(other, "edit", prompt="改图")
            assert "已收到" in await run(Event("改成水彩"), "edit")
            await wait_done(p)
            assert refs[0].startswith(b"\x89PNG")
            assert "已收到" in await run(Event("再来一张"), "redo")
            await wait_done(p)
            assert refs[1] == refs[0]
            image = Image.fromBytes(refs[0])
            assert "只附带" in await run(Event("画图", extra=[image, image]), "create")
            assert "已收到" in await run(Event("引用改图", extra=[Reply(id="7", chain=[image])]), "edit")
            await wait_done(p)
            assert refs[2] == refs[0]
            assert "尚未生图" in await run(Event("定制一组贺卡", extra=[image]), "prepare")
            stranger = Event("我也要一张")
            stranger.message_obj.sender.user_id = "35"
            assert "已收到" in await run(stranger, "create")
            await wait_done(p)
            assert len(refs) == 3
            assert "已收到" in await run(Event("第一张请写小鱼"), "create")
            await wait_done(p)
            assert refs[3] == refs[0]
            p.service.list_models = AsyncMock(
                return_value=[{"model": "gpt-5.5", "is_default": True, "input_modalities": ["image"]}]
            )
            assert "先查看" in await run(Event("切换到第一个模型"), "set_model", number=1)
            assert "5.5" in await run(Event("列出绘图模型"), "models")
            assert "已切换" in await run(Event("使用第一个"), "set_model", number=1)
            assert "已恢复" in await run(Event("改回默认模型"), "reset_model")
            p.jobs.action(dict(action="pause"))
            assert "已收到" in await run(Event("画只猫"), "create")
            other = Event("停一下")
            other.message_obj.sender.user_id = "21"
            assert "没有找到" in await run(other, "cancel")
            assert "停止" in await run(Event("取消我这张"), "cancel")
            assert not p.jobs.active()
            assert "私聊" in await run(Event("退出账号"), "logout")
            assert "订阅" in await run(Event("当前模式"), "mode")
            assert p.service.generate_api.await_count == 0
            print(
                "PASS: AstrBot hooks, tools, access, scope, private cache, edit, redo, cancellation, separate QQ text/image delivery, ordering and review"
            )
    finally:
        await p.terminate()


if __name__ == "__main__":
    asyncio.run(main())
