from collections import Counter

from ..business_facts.contracts import BusinessFacts
from ..model import ContractError, mapping
from .contracts import Window, has_role, region_visible
from .recall_rules import compile_rules, evaluate


def validate(policy):
    return compile_rules(mapping(policy.get('guard', {}), 'guard'))


def _policy_recall_facts(row, request, rules):
    notices, _ = rules
    descriptors = []
    for notice in notices.get(row['key'], ()):
        if notice.region not in ('all', request.region):
            continue
        if notice.window.includes(request.at) and row['revision'] <= notice.max_revision:
            descriptors.append({
                'fact_kind': 'policy_recall', 'fact_id': None, 'key': row['key'],
                'code': 'RECALL_NOTICE', 'covers_revisions_up_to': notice.max_revision,
                'window': [notice.window.start, notice.window.end], 'region': notice.region,
                'source': 'policy.guard.recalls'})
    return descriptors


def _row_gate_fact(reason, row, request, rules):
    info = row.get('attributes', {})
    _, review_roles = rules
    if reason == 'AWAITING_DISPOSITION':
        return {'fact_kind': 'record_disposition', 'code': reason, 'key': row['key'],
                'disposition': info.get('disposition', 'released')}
    if reason == 'REVIEW_REQUIRED':
        return {'fact_kind': 'review_roles', 'code': reason, 'key': row['key'],
                'required_roles': sorted(review_roles), 'request_roles': list(request.roles)}
    if reason == 'UNKNOWN_DISPOSITION':
        return {'fact_kind': 'record_disposition', 'code': reason, 'key': row['key'],
                'disposition': info.get('disposition')}
    if reason == 'STALE_CLEARANCE':
        return {'fact_kind': 'clearance_revision', 'code': reason, 'key': row['key'],
                'clearance_revision': info.get('clearance_revision', row['revision']),
                'current_revision': row['revision']}
    if reason == 'UNSIGNED_REINSTATEMENT':
        return {'fact_kind': 'release_signoff_required', 'code': reason, 'key': row['key'],
                'required_revision': row['revision'], 'signing_authorities': sorted(review_roles)}
    if reason == 'INVALID_ELIGIBILITY_DATA':
        return {'fact_kind': 'invalid_eligibility_data', 'code': reason, 'key': row['key']}
    return None


def review(snapshot, request):
    """按当前业务事实逐件裁决，返回 (可借行, 原因计数, 逐件拦截台账)。

    台账中每件被拦道具都带稳定原因码与具体事实描述；``facts`` 列出全部命中的
    拦截事实，``fact`` 是与计数口径一致的首要事实。
    """
    rules = validate(snapshot.policy)
    facts = getattr(snapshot, 'facts', None) or BusinessFacts.empty()
    eligible, denials, ledger = {}, Counter(), []
    for key, row in snapshot.rows.items():
        live = snapshot.holds.get(key, {})
        if not region_visible(row, request) or not has_role(row, request):
            # Keep restricted items out of counts, scored sets and candidate evidence.
            continue
        try:
            gate_reason = evaluate(row, request, rules, facts)
        except ContractError:
            gate_reason = 'INVALID_ELIGIBILITY_DATA'
        if gate_reason in ('AUDIENCE_DENIED', 'UNVERIFIED_DISCLOSURE'):
            continue
        in_window = Window(row['starts'], row['ends']).includes(request.at)
        if live.get('blocked'):
            reason = 'LIVE_HOLD'
        elif not in_window:
            reason = 'OUTSIDE_VALIDITY'
        else:
            reason = gate_reason
        if reason is None:
            eligible[key] = row
            continue
        denials[reason] += 1
        blockers = _policy_recall_facts(row, request, rules)
        blockers.extend(order.descriptor() for order in facts.recall_blockers(row, request))
        blockers.extend(order.descriptor() for order in facts.stop_blockers(row, request))
        gate_fact = _row_gate_fact(gate_reason, row, request, rules)
        if gate_fact is not None and gate_reason not in ('RECALL_NOTICE', 'DISCONTINUED'):
            blockers.append(gate_fact)
        if live.get('blocked'):
            blockers.append({'fact_kind': 'live_freeze', 'fact_id': None, 'code': 'LIVE_HOLD',
                             'key': key, 'revision': live.get('revision'),
                             'reason': live.get('reason', '')})
        if not in_window:
            blockers.append({'fact_kind': 'validity_window', 'code': 'OUTSIDE_VALIDITY',
                             'key': key, 'window': [row['starts'], row['ends']], 'at': request.at})
        primary = next((item for item in blockers if item.get('code') == reason), blockers[0] if blockers else None)
        ledger.append({'key': key, 'title': row.get('title', ''), 'revision': row['revision'],
                       'reason': reason, 'fact': primary, 'facts': blockers})
    ledger.sort(key=lambda entry: entry['key'])
    return eligible, dict(sorted(denials.items())), ledger


def available(snapshot, request):
    eligible, denials, _ = review(snapshot, request)
    return eligible, denials


def denial_total(denials):
    return sum(count for count in denials.values() if count>=0)


def eligible_revision(snapshot, request, key, revision):
    rows, _ = available(snapshot, request)
    item = rows.get(key)
    if item and item['revision'] == revision:
        return item
    return None
