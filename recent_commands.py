"""Count explicitly delivered preset batches per project, without saving command text."""
from dataclasses import dataclass, field
import hashlib
import json
import os
import time

from app_config import read_config, update_config_with
from local_command_categories import category_name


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


def _body(commands):
    return "v2:" + _preset_key(None, commands)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _bucket(config, field):
    if not isinstance(config.get(field), dict):
        config[field] = {}
    return config[field]


def remember_local_command(directory, name, commands):
    if not directory or not commands or not any(cmd.strip() for cmd in commands):
        return
    directory = _directory_key(directory)
    key = _body(commands)
    alias = _preset_key(name, commands)

    def update(config):
        history = _bucket(config, 'recent_local_commands')
        counts = _usage_counts(history.get(directory))
        counts[key] = counts.pop(key, 0) + counts.pop(alias, 0) + 1
        history[directory] = counts
        missing = _mapping(_mapping(config.get('missing_commands')).get(directory))
        missing.pop(key, None)
        missing.pop(alias, None)
        _bucket(_bucket(config, 'command_aliases'), directory)[key] = alias

    return update_config_with(update, description='project quick command')


def migrate_preset_history(presets, directory=None):
    """Resolve legacy name hashes before an editor removes or renames a preset."""
    aliases = {_preset_key(p.get('name'), p['commands']): _body(p['commands'])
               for p in presets if isinstance(p, dict) and isinstance(p.get('commands'), list)}
    scope = _directory_key(directory) if directory else None

    def update(config):
        changed = False
        for project, stored in _mapping(config.get('recent_local_commands')).items():
            if scope is not None and project != scope:
                continue
            counts = _usage_counts(stored)
            if aliases.keys().isdisjoint(counts):
                continue
            merged = {}
            names = _bucket(_bucket(config, 'command_aliases'), project)
            previous = names.copy()
            for key, value in counts.items():
                body = aliases.get(key, key)
                merged[body] = merged.pop(body, 0) + value
                if key in aliases:
                    names[body] = key
                elif key in previous:
                    names[body] = previous[key]
            config['recent_local_commands'][project] = merged
            changed = True
        return changed

    return update_config_with(update, description='migrate project command history')


def _remove(config, project, keys=None):
    for field_name in ('recent_local_commands', 'command_aliases', 'command_pins', 'missing_commands'):
        projects = _mapping(config.get(field_name))
        if keys is None:
            projects.pop(project, None)
            continue
        entries = (_usage_counts(projects.get(project)) if field_name == 'recent_local_commands'
                   else _mapping(projects.get(project)))
        for key in keys:
            entries.pop(key, None)
        if entries:
            projects[project] = entries
        else:
            projects.pop(project, None)


def forget_local_command(directory, name, commands, aliases=()):
    keys = {_preset_key(alias, commands) for alias in (name, *aliases)}
    keys.add(_body(commands))
    return update_config_with(lambda cfg: _remove(cfg, _directory_key(directory), keys),
                              description='forget frequent command')


def clear_project_commands(directory):
    return update_config_with(lambda cfg: _remove(cfg, _directory_key(directory)),
                              description='clear project command history')


def pin_command(directory, commands, pinned, aliases):
    project = _directory_key(directory)
    key = _body(commands)
    # Keep the pin and its counter under the same key, including on upgrades.
    if pinned and not migrate_preset_history(
            [{'name': name, 'commands': list(commands)} for name in aliases], directory):
        return False

    def update(config):
        counts = _usage_counts(_mapping(config.get('recent_local_commands')).get(project))
        if key not in counts:
            return False
        pins = _bucket(_bucket(config, 'command_pins'), project)
        if pinned:
            pins[key] = True
        else:
            pins.pop(key, None)

    return update_config_with(update, description='pin project command')


@dataclass
class PresetGroup:
    preset: dict
    local: bool
    names: list = field(default_factory=list)
    categories: set = field(default_factory=set)
    scopes: set = field(default_factory=set)
    count: int = 0
    last: int = 0
    pinned: bool = False

    @property
    def usage(self):
        return self.count, self.last


def project_presets(config, directory, local, global_presets=(), *, maintain=False, used_only=False):
    """Combine legacy name-based counters and current content-based counters once."""
    project = _directory_key(directory) if directory else None
    stored = _mapping(config.get('recent_local_commands')).get(project)
    counts = _usage_counts(stored)
    order = {key: i for i, key in enumerate(counts, 1)} if isinstance(stored, dict) else {}
    names = _mapping(_mapping(config.get('command_aliases')).get(project))
    pins = _mapping(_mapping(config.get('command_pins')).get(project))
    groups = {}
    valid = set()
    legacy = any(not key.startswith('v2:') for key in counts)
    for presets, is_local in ((local, True), (global_presets, False)):
        for preset in presets:
            commands = preset.get('commands') if isinstance(preset, dict) else None
            if not isinstance(commands, list) or not commands or not all(isinstance(c, str) for c in commands):
                continue
            name = preset.get('name')
            body = _body(commands)
            if used_only and not legacy and body not in counts:
                continue
            key = _preset_key(name, commands)
            batch = tuple(commands)
            if batch not in groups:
                groups[batch] = PresetGroup(preset, is_local, count=counts.get(body, 0),
                                            last=order.get(body, 0), pinned=pins.get(body) is True)
            group = groups[batch]
            group.scopes.add(is_local)
            category = category_name(preset.get('category'))
            if category:
                group.categories.add(category)
            if key in valid:
                continue
            valid.update((body, key))
            group.names.append(name)
            group.count += counts.get(key, 0)
            rank = order.get(key, 0)
            last_alias = names.get(body) == key
            if last_alias:
                rank = max(rank, order.get(body, 0))
            if rank > group.last or (last_alias and rank == group.last):
                group.last = rank
                group.preset, group.local = preset, is_local
    if maintain and project:
        _prune_missing(config, project, counts, valid)
    return groups


def _prune_missing(config, project, counts, valid):
    # Only a complete project menu may flag unavailable presets. Never expire
    # a valid command just because it has not been used recently.
    missing = counts.keys() - valid
    previous = _mapping(_mapping(config.get('missing_commands')).get(project))
    now = int(time.time())
    cutoff = now - 90 * 86400
    if missing == previous.keys() and all(type(v) is int and v > cutoff for v in previous.values()):
        return

    def update(cfg):
        history = _usage_counts(_mapping(cfg.get('recent_local_commands')).get(project))
        pending = _mapping(_mapping(cfg.get('missing_commands')).get(project))
        tracked = {}
        expired = set()
        for key in missing.intersection(history):
            since = pending.get(key)
            if type(since) is not int or history[key] != counts[key]:
                since = now
            if since <= cutoff:
                expired.add(key)
            else:
                tracked[key] = since
        _remove(cfg, project, expired)
        if tracked:
            _bucket(cfg, 'missing_commands')[project] = tracked
        else:
            _mapping(cfg.get('missing_commands')).pop(project, None)

    update_config_with(update, description='prune unavailable commands')


def frequent_presets(directory, local, global_presets=(), *, maintain=False):
    groups = project_presets(read_config(), directory, local, global_presets, maintain=maintain, used_only=True)
    return sorted((g for g in groups.values() if g.count),
                  key=lambda group: (group.pinned, group.usage), reverse=True)[:20]


def recent_local_presets(directory, presets):
    return [g.preset for g in frequent_presets(directory, presets)]


def palette_usage(config, directory, presets):
    groups = project_presets(config, directory, presets)
    return {id(g.preset): g.usage for g in groups.values() if g.count}
