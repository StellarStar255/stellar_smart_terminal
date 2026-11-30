"""Remember local quick-command presets by project, in most-recent-first order."""
import hashlib
import json
import os

from app_config import read_config, update_config_with


def _directory_key(directory):
    return os.path.normcase(os.path.realpath(directory))


def _preset_key(name, commands):
    payload = json.dumps([name, commands], ensure_ascii=True).encode('ascii')
    return hashlib.sha256(payload).hexdigest()


def remember_local_command(directory, name, commands):
    directory = _directory_key(directory)
    key = _preset_key(name, commands)

    def update(config):
        by_directory = config.get('recent_local_commands')
        if not isinstance(by_directory, dict):
            by_directory = config['recent_local_commands'] = {}
        previous = by_directory.get(directory, [])
        keys = previous if isinstance(previous, list) else []
        by_directory[directory] = [key] + [item for item in keys if item != key][:19]

    update_config_with(update, description='recent local quick command')


def recent_local_presets(directory, presets):
    by_directory = read_config().get('recent_local_commands')
    if not isinstance(by_directory, dict):
        return []
    keys = by_directory.get(_directory_key(directory))
    if not isinstance(keys, list):
        return []
    current = {_preset_key(p.get('name'), p['commands']): p for p in presets
               if isinstance(p, dict) and isinstance(p.get('commands'), list)}
    return [current[key] for key in keys if isinstance(key, str) and key in current]
