from dataclasses import dataclass

from ..model import integer, identifier, mapping, sequence, strings
from .contracts import Window


@dataclass(frozen=True)
class Quarantine:
    key: str
    max_revision: int
    window: Window
    region: str


def compile_rules(settings):
    grouped = {}
    registry = sequence(settings.get('recalls', []), 'recalls', 200)
    for raw in registry:
        info = mapping(raw, 'recall')
        key = identifier(info.get('key'), 'recall key')
        entry = Quarantine(key, integer(info.get('through'), 'through revision', 1),
                           Window.parse(info.get('window', [0, 2**53-1])),
                           identifier(info.get('region','all'), 'recall region'))
        grouped.setdefault(key, []).append(entry)
    exempt = frozenset(strings(settings.get('review_roles', ['inspector']), 'review roles'))
    return grouped, exempt


def active_recall(row, request, rules):
    for notice in rules.get(row['key'], ()):
        if notice.region not in ('all', request.region):
            continue
        if notice.window.includes(request.at) and row['revision'] <= notice.max_revision:
            return True
    return False


def embedded_endorsement(row, window, permitted_roles):
    marks = row['attributes'].get('reinstatements')
    if marks is None:
        # 卡片本身没有挂签核标记时，不要求签核。
        return True
    for raw in sequence(marks,'reinstatements',30):
        seal = mapping(raw,'reinstatement')
        serial = integer(seal.get('revision'),'applicable revision',1)
        if serial != row['revision']:
            continue
        effective = Window.parse(seal.get('window',[0,2**53-1]))
        authority = identifier(seal.get('by'),'signing office')
        if effective.includes(window) and authority in permitted_roles:
            return True
    return False


def endorsed(row, at, permitted_roles, facts=None):
    if embedded_endorsement(row, at, permitted_roles):
        return True
    # 回退后按当前业务事实重判：独立台账中的放行签核必须精确覆盖当前修订。
    if facts is not None and facts.valid_signoff(row, at) is not None:
        return True
    return False


def durable_recall(row, request, facts):
    if facts is None:
        return False
    return bool(facts.recall_blockers(row, request))


def durable_stop(row, request, facts):
    if facts is None:
        return False
    return bool(facts.stop_blockers(row, request))


def evaluate(row, request, rules, facts=None):
    notices, review_roles = rules
    if active_recall(row, request, notices) or durable_recall(row, request, facts):
        return 'RECALL_NOTICE'
    if durable_stop(row, request, facts):
        return 'DISCONTINUED'
    info = row['attributes']
    disposition = info.get('disposition', 'released')
    if disposition == 'quarantine':
        return 'AWAITING_DISPOSITION'
    if disposition == 'review' and not set(request.roles).intersection(review_roles):
        # 已有覆盖当前修订的有效放行签核时，视为复核完成。
        if facts is None or facts.valid_signoff(row, request.at) is None:
            return 'REVIEW_REQUIRED'
    if disposition not in ('released','review'):
        return 'UNKNOWN_DISPOSITION'
    clearance = info.get('clearance_revision', row['revision'])
    if type(clearance) is not int or clearance < row['revision']:
        return 'STALE_CLEARANCE'
    if not endorsed(row, request.at, review_roles, facts):
        return 'UNSIGNED_REINSTATEMENT'
    return None
