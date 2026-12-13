"""Adapter tests with minimal AstrBot doubles; no running bot required."""

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import Mock, patch


class Image:
    def __init__(self, file="base64://fixture", url=""):
        self.file, self.url = file, url


class Plain:
    def __init__(self, text):
        self.text = text


class Reply:
    def __init__(self, chain=None, message_str=None):
        self.chain = chain
        self.message_str = message_str


class Config(dict):
    def save_config(self):
        self.saved = dict(self)


class FakeStar:
    def __init__(self, context):
        self.context = context
        self.kv = {}

    async def get_kv_data(self, key, default):
        return self.kv.get(key, default)

    async def put_kv_data(self, key, value):
        self.kv[key] = value


def load_plugin(data_path):
    api = types.ModuleType("astrbot.api")
    api.AstrBotConfig = dict
    api.logger = Mock()
    event_module = types.ModuleType("astrbot.api.event")
    event_module.AstrMessageEvent = object
    event_module.filter = types.SimpleNamespace(on_llm_request=lambda *a, **k: lambda f: f)
    star = types.ModuleType("astrbot.api.star")
    star.Star = FakeStar
    star.Context = object
    paths = types.ModuleType("astrbot.core.utils.astrbot_path")
    paths.get_astrbot_data_path = lambda: data_path
    components = types.ModuleType("astrbot.api.message_components")
    components.At = type("At", (), {})
    components.Image, components.Plain, components.Reply = Image, Plain, Reply
    root = Path(__file__).resolve().parents[1]
    package = types.ModuleType("plugin_under_test")
    package.__path__ = [str(root)]
    modules = {
        "astrbot.api": api,
        "astrbot.api.event": event_module,
        "astrbot.api.star": star,
        "astrbot.core.star.session_plugin_manager": types.SimpleNamespace(SessionPluginManager=None),
        "astrbot.core.utils.astrbot_path": paths,
        "astrbot.api.message_components": components,
        "plugin_under_test": package,
    }
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location("plugin_under_test.main", root / "main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        plugin_modules = {
            key: value for key, value in sys.modules.items() if key.startswith("plugin_under_test")
        }
    sys.modules.update(plugin_modules)
    return module.CodexImagesPlugin(None, Config(account_mode="personal"))


class Event:
    def __init__(self, text="", private=True, sender="1", platform="qq", messages=None, group="group"):
        self.text, self.private, self.sender, self.platform = text, private, sender, platform
        self.sent = []
        self.messages = messages or []
        self.unified_msg_origin = (
            f"{platform}:private:{sender}" if private else f"{platform}:group:{group}"
        )

    def is_private_chat(self):
        return self.private

    def is_admin(self):
        return self.sender == "admin"

    def get_platform_id(self):
        return self.platform

    def get_sender_id(self):
        return self.sender

    def get_message_str(self):
        return self.text

    def get_messages(self):
        return self.messages

    def get_group_id(self):
        return "" if self.private else "group"

    def get_self_id(self):
        return "bot"
