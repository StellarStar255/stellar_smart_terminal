"""Count explicitly delivered preset batches per project, without saving command text."""
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import date
import hashlib
import json
import os
import time
import uuid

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


def _today():
    return date.today().toordinal()


def _days(value, today):
    # JSON keys are strings. Ignore expired, future and invalid buckets.
    return {day: count for day, count in _mapping(value).items()
            if isinstance(day, str) and day.isascii() and day.isdigit() and len(day) <= 7
            and 0 <= today - int(day) < 30 and type(count) is int and count > 0}


def remember_local_command(directory, name, commands):
    if not directory or not commands or not any(cmd.strip() for cmd in commands):
        return
    directory = _directory_key(directory)
    key = _body(commands)
    alias = _preset_key(name, commands)

    def update(config):
        history = _bucket(config, 'recent_local_commands')
        counts = _usage_counts(history.get(directory))
        records = _mapping(_mapping(config.get('command_removals')).get(directory))
        # A new delivery moves this batch behind all pending undo positions.
        _release_slots(records, 'rank', counts, {key, alias}, {key})
        counts[key] = counts.pop(key, 0) + counts.pop(alias, 0) + 1
        history[directory] = counts
        today = _today()
        daily = _bucket(_bucket(config, 'command_days'), directory)
        days = _days(daily.get(key), today)
        days[str(today)] = days.get(str(today), 0) + 1
        daily[key] = days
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
            if len(merged) < len(counts):
                # The last alias retains the original recency of each batch.
                retained = {aliases.get(key, key): key for key in counts}
                records = _mapping(_mapping(config.get('command_removals')).get(project))
                _release_slots(records, 'rank', counts, counts.keys() - retained.values(), set())
            config['recent_local_commands'][project] = merged
            changed = True
        return changed

    return update_config_with(update, description='migrate project command history')


def _remove(config, project, keys=None):
    menus = _mapping(config.get('command_menu_order'))
    if keys is None:
        menus.pop(project, None)
    else:
        menu = _mapping(menus.get(project))
        if isinstance(menu.get('keys'), list):
            menu['keys'] = [k for k in menu['keys'] if isinstance(k, str) and k not in keys]
    for field_name in ('recent_local_commands', 'command_aliases', 'command_pins', 'missing_commands', 'command_days'):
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


@dataclass
class RemovedCommand:
    # Counts stay in memory. Only a generation token is shared with other writers.
    project: str
    key: str
    count: int
    alias: str
    rank: int
    pin_rank: int | None
    expires: float
    days: dict = field(default_factory=dict)
    menu_index: int | None = None
    token: str = field(default_factory=lambda: uuid.uuid4().hex)

    def valid(self, config, directory):
        records = _mapping(_mapping(config.get('command_removals')).get(self.project))
        return (time.monotonic() < self.expires and self.project == _directory_key(directory)
                and _mapping(records.get(self.key)).get('token') == self.token)


def remember_removal(history, item):
    # Each window owns its own stack. A new removal supersedes only the same
    # command in the same project. Never retain command text here.
    now = time.monotonic()
    live = [old for old in history if old.expires > now
            and (old.project, old.key) != (item.project, item.key)]
    same = [old for old in live if old.project == item.project]
    history[:] = [old for old in live if old.project != item.project] + same[-9:] + [item]


def latest_removal(history, config, directory):
    now = time.monotonic()
    history[:] = [old for old in history if old.expires > now]
    return next((item for item in reversed(history) if item.valid(config, directory)), None)


def saved_page(config, directory):
    page = _mapping(config.get('frequent_command_pages')).get(_directory_key(directory))
    return page if type(page) is int and page >= 0 else 0


def save_page(directory, page):
    def update(cfg):
        project = _directory_key(directory)
        pages = _bucket(cfg, 'frequent_command_pages')
        if page:
            pages[project] = page
        else:
            pages.pop(project, None)

    return update_config_with(update, description='frequent commands page')


def menu_state(config, directory):
    # Mapping equality ignores insertion order, which determines pin order
    # and breaks ties between counters.
    project = _directory_key(directory)
    return tuple(tuple(_mapping(value).items()) if isinstance(value, dict) else value
                 for value in (_mapping(config.get(field)).get(project)
                               for field in ('recent_local_commands', 'command_pins',
                                             'command_aliases', 'command_removals')))


def _reserved_slots(records, field):
    return sorted(value for record in records.values()
                  if type(value := _mapping(record).get(field)) is int and value >= 0)


def _reserve_position(records, field, index):
    # Keep gaps for commands removed by other windows. Their undo operations
    # can arrive in any order, including the same order as removal.
    for position in _reserved_slots(records, field):
        if position > index:
            break
        index += 1
    return index


def _visible_position(records, field, index):
    return index - sum(pos < index for pos in _reserved_slots(records, field))


def _release_slots(records, field, active, removed, discarded):
    """Close gaps in the shared order without invalidating other windows' undo.

    A reserved position includes both live entries and other reservations.
    Moving a live entry to the end or dropping an expired reservation shifts
    only the reservations that were after it.
    """
    if not records:
        return
    slots = sorted((pos, key) for key, record in records.items()
                   if type(pos := _mapping(record).get(field)) is int and pos >= 0)
    if not slots:
        return
    removed_indices = [i for i, key in enumerate(active) if key in removed]
    dropped = 0
    for offset, (pos, key) in enumerate(slots):
        if key in discarded:
            records[key][field] = None
            dropped += 1
        else:
            records[key][field] = pos - dropped - bisect_left(removed_indices, pos - offset)


def forget_local_command(directory, name, commands, aliases=(), *, removed=None):
    project = _directory_key(directory)
    body = _body(commands)
    keys = {_preset_key(alias, commands) for alias in (name, *aliases)}
    keys.add(body)
    pending = []

    def update(cfg):
        counts = _usage_counts(_mapping(cfg.get('recent_local_commands')).get(project))
        matches = [key for key in counts if key in keys]
        if not matches:
            return False
        pins = _mapping(_mapping(cfg.get('command_pins')).get(project))
        records = _mapping(_mapping(cfg.get('command_removals')).get(project))
        now = time.time()
        discarded = {body}
        for key, record in records.items():
            until = _mapping(record).get('until')
            if not isinstance(until, (int, float)) or until <= now:
                discarded.add(key)
        # Multiple old aliases collapse into the last used entry.
        _release_slots(records, 'rank', counts, set(matches[:-1] if removed is not None else matches), discarded)
        _release_slots(records, 'pin', pins, set() if removed is not None else {body}, discarded)
        for key in discarded:
            records.pop(key, None)
        if removed is not None:
            last = matches[-1]
            if last == body:
                last = _mapping(_mapping(cfg.get('command_aliases')).get(project)).get(body)
            item = RemovedCommand(project, body, sum(counts[k] for k in matches),
                                  last or _preset_key(name, commands),
                                  list(counts).index(matches[-1]) + 1 - len(matches),
                                  list(pins).index(body) if pins.get(body) is True else None,
                                  time.monotonic() + 10)
            item.days = _days(_mapping(_mapping(cfg.get('command_days')).get(project)).get(body), _today())
            order = _mapping(_mapping(cfg.get('command_menu_order')).get(project)).get('keys')
            if isinstance(order, list) and body in order:
                item.menu_index = order.index(body)
            pending.append(item)
            records = _bucket(_bucket(cfg, 'command_removals'), project)
            item.rank = _reserve_position(records, 'rank', item.rank)
            if item.pin_rank is not None:
                item.pin_rank = _reserve_position(records, 'pin', item.pin_rank)
            records[body] = {'token': item.token, 'until': now + 60,
                             'rank': item.rank, 'pin': item.pin_rank}
        _remove(cfg, project, keys)

    saved = update_config_with(update, description='forget frequent command')
    if saved and pending:
        removed.extend(pending)
    return saved


def _insert_at(mapping, index, key, value):
    items = list(mapping.items())
    items.insert(index, (key, value))
    return dict(items)


def restore_command(directory, item):
    applied = False

    def update(cfg):
        nonlocal applied
        if not item.valid(cfg, directory):
            return False
        project, key = item.project, item.key
        records = cfg["command_removals"][project]
        histories = _bucket(cfg, 'recent_local_commands')
        counts = _usage_counts(histories.get(project))
        if key in counts:
            # Another window has run it again. Keep its alias and recency.
            counts[key] += item.count
        else:
            rank = records[key].get('rank')
            if type(rank) is not int or rank < 0:
                return False
            index = _visible_position(records, 'rank', rank)
            counts = _insert_at(counts, index, key, item.count)
            _bucket(_bucket(cfg, 'command_aliases'), project)[key] = item.alias
        if item.days:
            daily = _bucket(_bucket(cfg, 'command_days'), project)
            today = _today()
            days = _days(daily.get(key), today)
            for day, count in _days(item.days, today).items():
                days[day] = days.get(day, 0) + count
            daily[key] = days
        order = _mapping(_mapping(cfg.get('command_menu_order')).get(project)).get('keys')
        if item.menu_index is not None and isinstance(order, list) and key not in order:
            order.insert(item.menu_index, key)
            del order[20:]
        histories[project] = counts
        pin_rank = records[key].get('pin')
        if type(pin_rank) is int and pin_rank >= 0:
            projects = _bucket(cfg, 'command_pins')
            pins = _mapping(projects.get(project))
            if key not in pins:
                index = _visible_position(records, 'pin', pin_rank)
                projects[project] = _insert_at(pins, index, key, True)
        records.pop(key)
        applied = True

    return update_config_with(update, description='undo frequent command removal') and applied


def clear_project_commands(directory):
    def update(cfg):
        project = _directory_key(directory)
        _remove(cfg, project)
        _mapping(cfg.get('frequent_command_pages')).pop(project, None)
        _mapping(cfg.get('command_removals')).pop(project, None)

    return update_config_with(update, description='clear project command history')


def has_command_history(config, directory):
    return bool(_usage_counts(_mapping(config.get('recent_local_commands')).get(_directory_key(directory))))


def move_pin(directory, commands, step, visible=None):
    project, key = _directory_key(directory), _body(commands)
    if visible is not None:
        visible = {_body(batch) for batch in visible}

    def update(cfg):
        projects = _mapping(cfg.get('command_pins'))
        pins = _mapping(projects.get(project))
        if pins.get(key) is not True:
            return False
        order = list(pins)
        shown = [k for k in order if pins[k] is True and (visible is None or k in visible)]
        if key not in shown:
            return False
        index = shown.index(key) + step
        if not 0 <= index < len(shown):
            return False
        first, second = order.index(key), order.index(shown[index])
        order[first], order[second] = order[second], order[first]
        projects[project] = {k: pins[k] for k in order}

    return update_config_with(update, description='reorder project command')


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
        records = _mapping(_mapping(config.get('command_removals')).get(project))
        # Explicit pin changes after a rerun supersede the previous pin.
        _release_slots(records, 'pin', pins, set() if pinned else {key}, {key})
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
    pin_order: int = 0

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
    pin_order = {key: i for i, key in enumerate(pins)}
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
                                            last=order.get(body, 0), pinned=pins.get(body) is True,
                                            pin_order=pin_order.get(body, 0))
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
        # An older window can have an incomplete snapshot of the global presets.
        # Recheck the latest persisted list inside the same lock before expiring.
        presets = cfg.get('presets', [])
        if not isinstance(presets, list):
            return False
        for preset in presets:
            commands = preset.get('commands') if isinstance(preset, dict) else None
            if not isinstance(commands, list) or not all(isinstance(c, str) for c in commands):
                return False
            missing.discard(_body(commands))
            missing.discard(_preset_key(preset.get('name'), commands))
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
        if not expired and pending == tracked:
            return False
        if expired:
            records = _mapping(_mapping(cfg.get('command_removals')).get(project))
            pins = _mapping(_mapping(cfg.get('command_pins')).get(project))
            _release_slots(records, 'rank', history, expired, set())
            _release_slots(records, 'pin', pins, expired, set())
            _remove(cfg, project, expired)
        if tracked:
            _bucket(cfg, 'missing_commands')[project] = tracked
        else:
            _mapping(cfg.get('missing_commands')).pop(project, None)

    update_config_with(update, description='prune unavailable commands')


def _menu_ranking(config, directory, ranked, frozen_order, maintain):
    """Preserve the first displayed order, then allow decisive changes once per local day."""
    project = _directory_key(directory)
    today = _today()
    previous = _mapping(_mapping(config.get('command_menu_order')).get(project))
    groups = {_body(g.preset['commands']): g for g in ranked}
    keys = previous.get('keys')
    if frozen_order is not None:
        # Live cross-window refresh can still remove rows and change pins.
        keys = [_body(batch) for batch in frozen_order]
    if not isinstance(keys, list):
        keys = []
    order = list(dict.fromkeys(k for k in keys if isinstance(k, str) and k in groups))[:20]
    daily = _mapping(_mapping(config.get('command_days')).get(project))

    def score(key):
        days = _days(daily.get(key), today)
        total = sum(days.values())
        # Integer quarter units: a delivery in the latest seven days weighs 1.25.
        return total, 4 * total + sum(n for d, n in days.items() if today - int(d) < 7)

    fresh = [key for key in groups if key not in order]
    if order and frozen_order is None and previous.get('day') != today:
        scores = {key: score(key) for key in groups}
        fresh.sort(key=lambda k: scores[k][1], reverse=True)
        # Only the top 20 incumbents matter. Never move past a near tie.
        candidates, order = order + fresh, []
        for key in candidates:
            uses, weight = scores[key]
            index = len(order)
            while index:
                ahead, baseline = scores[order[index - 1]]
                if uses < ahead + 3 or 5 * weight < 6 * baseline:
                    break
                index -= 1
            order.insert(index, key)
            del order[20:]
    else:
        order.extend(fresh[:20 - len(order)])

    state = {'day': today, 'keys': order}
    if maintain and order and frozen_order is None and previous != state:
        def save(cfg):
            # A stale window must not overwrite another window's first opening or a clear.
            if (_mapping(_mapping(cfg.get('command_menu_order')).get(project)) != previous
                    or menu_state(cfg, directory) != menu_state(config, directory)):
                return False
            _bucket(cfg, 'command_menu_order')[project] = state
        update_config_with(save, description='remember frequent command order')
    return [groups[key] for key in order]


def frequent_presets(directory, local, global_presets=(), *, maintain=False, config=None,
                     stable_menu=False, frozen_order=None):
    if config is None:
        config = read_config()
    groups = project_presets(config, directory, local, global_presets, maintain=maintain, used_only=True)
    pinned = sorted((g for g in groups.values() if g.count and g.pinned), key=lambda g: g.pin_order)
    ranked = sorted((g for g in groups.values() if g.count and not g.pinned),
                    key=lambda g: g.usage, reverse=True)
    if stable_menu and directory and ranked:
        ranked = _menu_ranking(config, directory, ranked, frozen_order, maintain)
    return pinned + ranked[:20]


def recent_local_presets(directory, presets):
    return [g.preset for g in frequent_presets(directory, presets)]


def palette_usage(config, directory, presets):
    groups = project_presets(config, directory, presets)
    return {id(g.preset): g.usage for g in groups.values() if g.count}
