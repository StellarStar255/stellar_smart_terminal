"""Remember local quick-command presets by project, ranked by usage count."""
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
    directory = _directory_key(directory)
    key = _preset_key(name, commands)

    def update(config):
        by_directory = config.get('recent_local_commands')
        if not isinstance(by_directory, dict):
            by_directory = config['recent_local_commands'] = {}
        counts = _usage_counts(by_directory.get(directory))
        counts[key] = counts.pop(key, 0) + 1
        by_directory[directory] = counts

    update_config_with(update, description='recent local quick command')


def forget_local_command(directory, name, commands):
    """Remove one preset's usage count without editing the local preset."""
    directory = _directory_key(directory)
    key = _preset_key(name, commands)

    def update(config):
        by_directory = config.get('recent_local_commands')
        if not isinstance(by_directory, dict):
            return False
        counts = _usage_counts(by_directory.get(directory))
        if key not in counts:
            return False
        del counts[key]
        if counts:
            by_directory[directory] = counts
        else:
            del by_directory[directory]

    return update_config_with(update, description='forget frequent local command')


def recent_local_presets(directory, presets):
    by_directory = read_config().get('recent_local_commands')
    if not isinstance(by_directory, dict):
        return []
    counts = _usage_counts(by_directory.get(_directory_key(directory)))
    current = {_preset_key(p.get('name'), p['commands']): p for p in presets
               if isinstance(p, dict) and isinstance(p.get('commands'), list)}
    # Stable sorting keeps equally used commands in local preset order.
    ranked = sorted((key for key in current if key in counts), key=counts.__getitem__, reverse=True)
    return [current[key] for key in ranked[:20]]

def palette_usage(config, directory, presets):
    """Return frequency and last-use order without storing command text."""
    history = config.get('recent_local_commands')
    if not directory or not isinstance(history, dict):
        return {}
    counts = _usage_counts(history.get(_directory_key(directory)))
    order = {key: i for i, key in enumerate(counts, 1)}
    result = {}
    for preset in presets:
        if isinstance(preset, dict) and isinstance(preset.get('commands'), list):
            key = _preset_key(preset.get('name'), preset['commands'])
            if key in counts:
                result[id(preset)] = (counts[key], order[key])
    return result
