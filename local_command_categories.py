"""Names shared by the local preset editor and command menus."""


def category_name(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def category_names(categories, presets):
    """Preserve display order and recover names from older or imported lists."""
    names = {}
    candidates = list(categories) if isinstance(categories, list) else []
    candidates.extend(preset.get("category") for preset in presets if isinstance(preset, dict))
    for value in candidates:
        name = category_name(value)
        if name:
            names.setdefault(name.casefold(), name)
    return list(names.values())
