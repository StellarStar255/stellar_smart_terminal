"""Count explicitly delivered preset batches per project, without saving command text."""
from dataclasses import dataclass, field
import hashlib
import json
import os

from app_config import read_config, update_config_with


def _directory_key(directory):
    return os.path.normcase(os.path.realpath(directory))


def _preset_key(name, commands):
    payload = json.dumps([name, commands], ensure_ascii=True).encode('ascii')
    return hashlib.sha256(payload).hexdigest()


def _usage_counts(history):
    if isinstance(history, list):
        # Older versions stored each used preset once, without a count.
        return {key: 1 for key in history if isinstance(key, str)}
    if isinstance(history, dict):
        return {key: count for key, count in history.items()
                if type(count) is int and count > 0}
    return {}


def remember_local_command(directory, name, commands):
    if not directory or not commands or not any(cmd.strip() for cmd in commands):
        return
    directory = _directory_key(directory)
    key = _preset_key(name, commands)

    def update(config):
        by_directory = config.get('recent_local_commands')
        if not isinstance(by_directory, dict):
            by_directory = config['recent_local_commands'] = {}
        counts = _usage_counts(by_directory.get(directory))
        counts[key] = counts.pop(key, 0) + 1
        by_directory[directory] = counts

    update_config_with(update, description='project quick command')


def forget_local_command(directory, name, commands, aliases=()):
    """Forget all names contributing to this row, in this directory only."""
    directory = _directory_key(directory)
    keys = {_preset_key(alias, commands) for alias in (name, *aliases)}

    def update(config):
        by_directory = config.get('recent_local_commands')
        if not isinstance(by_directory, dict):
            return False
        counts = _usage_counts(by_directory.get(directory))
        if keys.isdisjoint(counts):
            return False
        for key in keys:
            counts.pop(key, None)
        if counts:
            by_directory[directory] = counts
        else:
            del by_directory[directory]

    return update_config_with(update, description='forget frequent command')


@dataclass
class PresetGroup:
    preset: dict
    local: bool
    names: list = field(default_factory=list)
    count: int = 0
    last: int = 0

    @property
    def usage(self):
        return self.count, self.last


def project_presets(config, directory, local, global_presets=()):
    """Group exact command sequences, preserving the original preset for execution.

    History keys still include names for backwards compatibility. An identical
    name and body appearing in both scopes represents one counter, not two.
    Dict insertion order records the last delivery. Legacy lists lack counts
    and reliable ordering, so retain preset order for their ties.
    """
    history = config.get('recent_local_commands')
    stored = history.get(_directory_key(directory)) if directory and isinstance(history, dict) else None
    counts = _usage_counts(stored)
    order = {key: i for i, key in enumerate(counts, 1)} if isinstance(stored, dict) else {}
    groups = {}
    seen = set()
    for presets, is_local in ((local, True), (global_presets, False)):
        for preset in presets:
            commands = preset.get('commands') if isinstance(preset, dict) else None
            if not isinstance(commands, list) or not commands or not all(isinstance(c, str) for c in commands):
                continue
            name = preset.get('name')
            key = _preset_key(name, commands)
            if key in seen:
                continue
            seen.add(key)
            group = groups.setdefault(tuple(commands), PresetGroup(preset, is_local))
            group.names.append(name)
            group.count += counts.get(key, 0)
            if order.get(key, 0) > group.last:
                group.last = order[key]
                group.preset, group.local = preset, is_local
    return groups


def frequent_presets(directory, local, global_presets=()):
    groups = project_presets(read_config(), directory, local, global_presets)
    return sorted((g for g in groups.values() if g.count),
                  key=lambda group: group.usage, reverse=True)[:20]


def recent_local_presets(directory, presets):
    return [g.preset for g in frequent_presets(directory, presets)]


def palette_usage(config, directory, presets):
    groups = project_presets(config, directory, presets)
    return {id(g.preset): g.usage for g in groups.values() if g.count}
