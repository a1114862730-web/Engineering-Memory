"""Read-scoped, byte-bound structural work; never a live authority cache.

The context dies on the outer validate return or its enclosing read. Closed V2 upgrade shapes are
eligible. Restart-policy physical bindings are rechecked on every reuse; active
relocation has a separate validator-private ledger. Setup and normal-authority
domains retain their original traversal.
"""
import asyncio
import hashlib
import json
import re
import threading
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

_ACTIVE = ContextVar('upgrade_shape_work', default=None)
_SEAL = object()


def _bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def _execution():
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    return threading.get_ident(), task


_COLD_CARD_VERSION = "EMH_COMMITTED_V2_COLD_SOURCE_CARD_V1"
_STRUCTURAL_CARD_TYPES = frozenset((
    "EMH_COMMITTED_V2_UPGRADE_CARD_V1", _COLD_CARD_VERSION,
    "EMH_UNBOUND_FIRST_REQUEST_CORRECTION_CARD_V1",
    "EMH_READ_READY_CORRECTION_CARD_V1", "EMH_TASKS_READY_SUCCESSOR_CARD_V1",
    "EMH_RESTART_BLOCKED_UPGRADE_CARD_V1"))
_COLD_RUNTIME_FIELDS = frozenset(("version", "controller", "application",
    "incarnation", "control_root", "selection_id", "launch_control_revision",
    "controller_artifact", "application_artifact"))


def _cold_runtime_metadata(value):
    return (set(value) == _COLD_RUNTIME_FIELDS
            and value.get('version') == 'EMH_INSTALLATION_SELECTION_V2'
            and all(type(value[name]) is dict for name in (
                'controller', 'application', 'controller_artifact', 'application_artifact'))
            and all(type(value[name]) is str and value[name] for name in (
                'incarnation', 'control_root', 'selection_id'))
            and type(value['launch_control_revision']) is int
            and value['launch_control_revision'] >= 0)


def _eligible(value):
    # Route state follows control history, never arbitrary card-looking facts or ids.
    stack = [(value, 'CONTROL')]
    while stack:
        row, route = stack.pop()
        if type(row) is dict:
            version = row.get('version')
            metadata = route == 'RUNTIME' and _cold_runtime_metadata(row)
            if route == 'RUNTIME' and not metadata:
                return False
            if version == 'EMH_INSTALLATION_SELECTION_V3':
                return False
            if version == 'EMH_INSTALLATION_SELECTION_V2' and not metadata:
                if any(key in row for key in ('root_relocation', 'migration', 'normal_source', 'setup_full_completion')):
                    return False
                if type(row.get('guard')) is not dict or 'local_write' in row['guard']:
                    return False
            if 'normal_source' in row:
                return False
            for name, child in row.items():
                following = None
                if route == 'CONTROL' and version == 'EMH_INSTALLATION_SELECTION_V2' and name == 'upgrade':
                    following = 'UPGRADE'
                elif route == 'UPGRADE' and name == 'card':
                    following = 'CARD'
                elif route == 'CARD' and row.get('schema') in _STRUCTURAL_CARD_TYPES:
                    if name == 'source_record':
                        following = 'CONTROL'
                    elif row.get('schema') == _COLD_CARD_VERSION and name == 'cold_source':
                        following = 'COLD'
                elif route == 'COLD' and name == 'lifecycle':
                    following = 'LIFECYCLE'
                elif route == 'LIFECYCLE' and name == 'controller-child.json':
                    following = 'LIFECYCLE_ROW'
                elif route == 'LIFECYCLE_ROW' and name == 'value':
                    following = 'RUNTIME'
                stack.append((child, following))
        elif type(row) is list:
            stack.extend((child, None) for child in row)
        elif type(row) not in (str, int, bool, type(None)):
            return False
    return True


def _freeze_rule(value):
    if value is None or type(value) in (str, int, bool):
        return (type(value), value)
    if type(value) is tuple:
        return (tuple, tuple(_freeze_rule(item) for item in value))
    if type(value) is list:
        return (list, tuple(_freeze_rule(item) for item in value))
    if type(value) is dict and all(type(k) is str for k in value):
        return (dict, tuple((k, _freeze_rule(value[k])) for k in sorted(value)))
    raise TypeError('fallback')


def _dependencies():
    from . import committed_upgrade as u, installation as i
    from . import unbound_first_request as c, upgrade_successor as s
    from . import restart_blocked_upgrade as rb
    from . import restart_policy as p, root_relocation as r, receipt_schema as receipt, receipt_gateway as gateway
    from runtime import jcs
    modules = (u, i, c, s, rb, p, r, receipt, gateway, i.generations, i.handoff,
               i.finalization, i.windows, i.artifacts, jcs, sys.modules[__name__])
    functions = []
    rules = []
    for module in modules:
        for name, value in vars(module).items():
            code = getattr(value, '__code__', None)
            if code is not None:
                functions.append((module.__name__, name, value, code))
            # Stable rule data includes versioned/private names, not a suffix subset.
            # Native cache context is live authority, checked at its original use.
            if name.isupper() and not (module is i.windows and name == '_CACHE_CONTEXT'):
                if isinstance(value, re.Pattern):
                    kind = 'REGEX_BYTES' if type(value.pattern) is bytes else 'REGEX_TEXT'
                    rules.append((module.__name__, name, (kind, value.pattern, value.flags)))
                    continue
                if value is None or type(value) in (str, int, bool):
                    rules.append((module.__name__, name, (type(value), value)))
                    continue
                if (type(value) is tuple
                        and all(item is None or type(item) in (str, int, bool) for item in value)):
                    rules.append((module.__name__, name,
                                  (tuple, tuple((type(item), item) for item in value))))
                    continue
                if isinstance(value, (set, frozenset)):
                    # Closed intent sets contain Enum members as well as text.
                    # Their definition is a dependency, never a public grant.
                    items = sorted((getattr(item, 'name', item) for item in value), key=str)
                    if all(item is None or type(item) in (str, int, bool) for item in items):
                        rules.append((module.__name__, name,
                                      (frozenset, tuple((type(item), item) for item in items))))
                    else:
                        try:
                            rules.append((module.__name__, name, _bytes(items)))
                        except (ValueError, TypeError):
                            pass
                    continue
                if isinstance(value, (tuple, list, dict)):
                    try:
                        rules.append((module.__name__, name, _freeze_rule(value)))
                    except TypeError:
                        try:
                            rules.append((module.__name__, name, _bytes(value)))
                        except (ValueError, TypeError):
                            pass
    for name in ('_validate_observation', '_bounded_observation_text', '_valid_rfc3339_datetime'):
        function = getattr(gateway.ReceiptGateway, name)
        function = getattr(function, '__func__', function)
        functions.append((gateway.__name__, name, function, function.__code__))
    for name in ('__init__', 'check'):
        function = getattr(_Work, name)
        functions.append((__name__, '_Work.' + name, function, function.__code__))
    reader = getattr(i.Installation, 'read', None)
    for name, function in (('Installation.read', reader),
                           ('Installation.read.original', getattr(reader, '__wrapped__', None))):
        code = getattr(function, '__code__', None)
        if code is not None:
            functions.append((i.__name__, name, function, code))
    return tuple(functions), tuple(rules)


def _image_limit():
    from .installation import MAX_CONTROL_RECORD_BYTES
    return MAX_CONTROL_RECORD_BYTES


def _physical(record):
    """Re-run the original historical native path binding, never cache it."""
    from . import restart_policy as p
    current = record
    while isinstance(current, dict) and isinstance(current.get('upgrade'), dict):
        card = current['upgrade']['card']
        source = card['source_record']
        if source.get('restart_policy') is not None:
            if card.get('schema') == 'EMH_RESTART_BLOCKED_UPGRADE_CARD_V1':
                rp = p.validate(source['restart_policy'])
                if p.binding(source, card['control_root']) != rp['binding']:
                    p.error('RESTART_BINDING_CHANGED')
            else:
                p.require_policy(source, card['control_root'])
        current = source


def _changed():
    from .installation import InstallationError
    raise InstallationError('UPGRADE_VALIDATION_CONTEXT_CHANGED')


class _Work:
    def __init__(self, root):
        self.seal = _SEAL
        self.execution = _execution()
        self.root = root
        self.image = _bytes(root)
        self.dependencies = _dependencies()
        self.entries = set()
        self.active = True

    def check(self):
        if (self.seal is not _SEAL or not self.active or self.execution != _execution()
                or self.dependencies != _dependencies() or self.image != _bytes(self.root)):
            _changed()



_READ = ContextVar('upgrade_shape_read', default=None)
_RELOCATION_SCOPE = ContextVar('relocation_validation_scope', default=None)


def _read_lifetime():
    # Mutable issuance and release state is closure-private, not caller-owned Work.
    states = {}
    relocation_scopes = {}

    def current():
        frame = _READ.get()
        if frame is None:
            return None
        if type(frame) is not object or frame not in states:
            _changed()
        state = states[frame]
        if state['execution'] != _execution():
            _changed()
        return state

    def control_read(function):
        if function.__name__ != 'read' or function.__qualname__ != 'Installation.read':
            raise ValueError('INSTALLATION_READ_SCOPE_ONLY')

        @wraps(function)
        def read(manager):
            if _READ.get() is not None or _ACTIVE.get() is not None:
                _changed()
            frame = object()
            state = dict(execution=_execution(), bound=False, enabled=False,
                         root=None, image=None, work=None, release=None, seal=None,
                         locator=manager.root, marker=object(), validator_entries={})
            states[frame] = state
            read_context, active_context = _READ, _ACTIVE
            token = read_context.set(frame)
            active_token = active_context.set(None)
            failed = False
            try:
                result = function(manager)
                if (_READ is not read_context or _ACTIVE is not active_context
                        or read_context.get() is not frame
                        or active_context.get() is not state['work']
                        or states.get(frame) is not state
                        or state['execution'] != _execution()
                        or manager.root != state['locator'] or not state['bound']):
                    _changed()
                if state['root'] is not None:
                    if result is not state['root'] or _bytes(state['root']) != state['image']:
                        _changed()
                    if state['seal'] is not None:
                        state['seal']()
                return result
            except BaseException:
                failed = True
                raise
            finally:
                states.pop(frame, None)
                try:
                    if state['release'] is not None:
                        try:
                            state['release']()
                        except BaseException:
                            if not failed:
                                raise
                finally:
                    try:
                        active_context.reset(active_token)
                    finally:
                        read_context.reset(token)
        return read

    def bind_control_read(record):
        state = current()
        if state is None:
            return  # Unwrapped original read retains standalone validation.
        if state['bound']:
            _changed()
        state['bound'] = True
        if (type(record) is not dict
                or record.get('version') != 'EMH_INSTALLATION_SELECTION_V2'
                or type(record.get('upgrade')) is not dict or not _eligible(record)):
            return
        try:
            image = _bytes(record)
        except (ValueError, TypeError):
            return
        if len(image) > _image_limit():
            return
        state.update(enabled=True, root=record, image=image)

    def borrow_control_work(record, create):
        state = current()
        if state is None or not state['enabled']:
            return None
        if _bytes(state['root']) != state['image']:
            _changed()
        if state['work'] is None:
            if record is not state['root']:
                state['enabled'] = False
                return None
            try:
                work, release, seal = create(record)
            except (ValueError, TypeError):
                state['enabled'] = False
                return None
            if work is None:
                state['enabled'] = False
                return None
            state['work'], state['release'], state['seal'] = work, release, seal
        if _ACTIVE.get() is not state['work']:
            _changed()
        return state['work']

    def relocation_state():
        state = current()
        if state is not None:
            return state
        scope_frame = _RELOCATION_SCOPE.get()
        if scope_frame is None:
            return None
        if type(scope_frame) is not object or scope_frame not in relocation_scopes:
            _changed()
        scope = relocation_scopes[scope_frame]
        if scope['execution'] != _execution():
            _changed()
        return scope

    def relocation_plan_cache():
        """Expose scope identity for diagnostics only."""
        state = relocation_state()
        return state['marker'] if state is not None else None

    def relocation_validated_cache():
        state = current()
        return state['marker'] if state is not None and state['bound'] else None

    def private_entries(scope, *, bound_read=False):
        owner = object()

        def entries():
            state = scope()
            if state is None or (bound_read and not state['bound']):
                return None
            return state['validator_entries'].setdefault(owner, {})
        return entries

    def bind_relocation_reader(factory):
        # Each constructed reader owns a distinct namespace in the active scope.
        reader = factory(private_entries(relocation_state))
        reader.__name__ = factory.__name__
        reader.__qualname__ = factory.__qualname__
        return reader

    def upgrade_shape(function):
        return _build_upgrade_shape(function, private_entries(current, bound_read=True))

    @contextmanager
    def relocation_validation_scope():
        if _READ.get() is not None or _RELOCATION_SCOPE.get() is not None:
            relocation_plan_cache()
            yield
            return
        frame = object()
        scope = dict(execution=_execution(), marker=object(), validator_entries={})
        relocation_scopes[frame] = scope
        scope_context = _RELOCATION_SCOPE
        token = scope_context.set(frame)
        try:
            yield
        finally:
            relocation_scopes.pop(frame, None)
            scope_context.reset(token)

    return (control_read, bind_control_read, borrow_control_work,
            relocation_plan_cache, relocation_validated_cache,
            relocation_validation_scope, bind_relocation_reader, upgrade_shape)


(control_read, bind_control_read, _borrow_control_work,
 relocation_plan_cache, relocation_validated_cache, relocation_validation_scope,
 bind_relocation_reader, upgrade_shape) = _read_lifetime()


def _build_upgrade_shape(function, relocated_entries):
    issued = {}
    trusted_code = function.__code__

    def create(record):
        work = _Work(record)
        if len(work.image) > _image_limit():
            return None, None, None
        active_context = _ACTIVE
        token = active_context.set(work)
        work.entries = set()  # Public diagnostics are never proof of successful work.
        issued[id(work)] = (work, (set(), work.seal, work.execution, work.root, work.image,
                        work.dependencies, _Work.check, _Work.check.__code__,
                        (_dependencies, _dependencies.__code__),
                        (_execution, _execution.__code__), (_bytes, _bytes.__code__)), active_context)

        def release():
            work.active = False
            try:
                work.entries.clear()
            finally:
                issued.pop(id(work), None)
                active_context.reset(token)
        def seal():
            if _ACTIVE.get() is not work or function.__code__ is not trusted_code:
                _changed()
            check(work)
        return work, release, seal

    def check(work):
        if (type(work) is not _Work or id(work) not in issued
                or issued[id(work)][0] is not work):
            _changed()
        if _ACTIVE is not issued[id(work)][2] or _ACTIVE.get() is not work:
            _changed()
        proof = issued[id(work)][1]
        if (work.seal is not proof[1] or work.execution != proof[2]
                or work.root is not proof[3] or work.image != proof[4]
                or work.dependencies != proof[5] or _Work.check is not proof[6]
                or _Work.check.__code__ is not proof[7]):
            _changed()
        for current, sealed in zip((_dependencies, _execution, _bytes), proof[8:]):
            if current is not sealed[0] or current.__code__ is not sealed[1]:
                _changed()
        proof[6](work)

    @wraps(function)
    def validate(record):
        if function.__code__ is not trusted_code:
            _changed()
        work = _ACTIVE.get()
        release = None
        owner = False
        if work is None:
            work = _borrow_control_work(record, create)
            if work is None:
                if not _eligible(record):
                    reloc_cache = relocated_entries()
                    if (reloc_cache is not None and type(record) is dict
                            and record.get('version') == 'EMH_INSTALLATION_SELECTION_V2'
                            and type(record.get('upgrade')) is dict
                            and isinstance(record.get('root_relocation'), dict)
                            and (record['root_relocation'].get('role'),
                                 record['root_relocation'].get('state')) == ('TARGET', 'ACTIVE')
                            and 'migration' not in record
                            and 'normal_source' not in record
                            and 'setup_full_completion' not in record
                            and type(record.get('guard')) is dict
                            and 'local_write' not in record['guard']):
                        try:
                            reloc_image = _bytes(record)
                        except (ValueError, TypeError):
                            reloc_image = None
                        if reloc_image is not None and len(reloc_image) <= _image_limit():
                            reloc_key = (len(reloc_image), hashlib.sha256(reloc_image).digest())
                            deps_before = _dependencies()
                            cached_deps = reloc_cache.get(reloc_key)
                            if cached_deps is not None:
                                if cached_deps != deps_before:
                                    _changed()
                                from . import root_relocation as _rr
                                _physical(record)
                                _rr.validate_active_binding(record, materialize=False)
                                if _dependencies() != deps_before or _bytes(record) != reloc_image:
                                    _changed()
                                return record['upgrade']
                            result = function(record)
                            if _dependencies() != deps_before or _bytes(record) != reloc_image:
                                _changed()
                            if len(reloc_cache) < 64:
                                reloc_cache[reloc_key] = deps_before
                            return result
                    return function(record)
                try:
                    work, release, _seal = create(record)
                except (ValueError, TypeError):
                    return function(record)
                if work is None:
                    return function(record)
                owner = True
        if (type(work) is not _Work or id(work) not in issued
                or issued[id(work)][0] is not work):
            _changed()
        try:
            check(work)
            image = _bytes(record)
            key = (len(image), hashlib.sha256(image).digest())
            if key in issued[id(work)][1][0]:
                _physical(record)
                check(work)
                return record['upgrade']
            result = function(record)
            check(work)
            if image != _bytes(record):
                _changed()
            if len(issued[id(work)][1][0]) < 32:
                issued[id(work)][1][0].add(key)
                work.entries = set(issued[id(work)][1][0])
            return result
        finally:
            if owner:
                release()
    return validate
