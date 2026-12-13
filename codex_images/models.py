from .errors import PluginError

MODELS_PER_PAGE = 10


def model_label(model: str) -> str:
    return " ".join(model.split())[:100]


def format_model_catalog(models: list[dict], page: int, active: str, *, use_api: bool) -> str:
    pages = (len(models) + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE
    if page > pages:
        raise PluginError(f"模型列表只有 {pages} 页。")
    if not active and not use_api:
        active = next((item["model"] for item in models if item["is_default"]), "")
    title = "OpenAI API 图像模型" if use_api else "Codex 调度模型"
    lines = [f"{title}（{page}/{pages} 页，共 {len(models)} 个）"]
    start = (page - 1) * MODELS_PER_PAGE
    page_models = models[start:start + MODELS_PER_PAGE]
    for number, item in enumerate(page_models, start + 1):
        model = item["model"]
        line = f"{number}. {model_label(model)}"
        if not use_api:
            flags = ["默认"] if item["is_default"] else []
            flags.append("图片输入" if "image" in item["input_modalities"] else "无图片输入")
            line += f" · {' / '.join(flags)}"
        if model == active:
            line += " ✓"
        lines.append(line)
    if active and not any(item["model"] == active for item in page_models):
        active_number = next((number for number, item in enumerate(models, 1) if item["model"] == active), None)
        if active_number is None:
            lines.append(f"当前选择 {model_label(active)}（目录未返回）")
        else:
            lines.append(f"当前模型 {active_number}. {model_label(active)} ✓")
    elif not active:
        lines.append("当前使用 Codex 默认模型。")
    if page < pages:
        lines.append(f"下一页可说“查看绘图模型第 {page + 1}页”")
    if page > 1:
        lines.append(f"上一页可说“查看绘图模型第 {page - 1}页”")
    lines.append("可说“绘图模型换成第二个”或“恢复默认绘图模型”。")
    lines.append("实际出图权限以调用结果为准。")
    return "\n".join(lines)
