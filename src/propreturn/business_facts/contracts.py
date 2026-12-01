"""业务事实的结构与入参校验。

三类事实都按业务键 ``key`` 挂在道具上，与发版代际解耦：

- ``RecallOrder`` 撤回令：``through`` 是被覆盖的最高修订号，``revision <= through``
  的当前修订及更早版本一律拦截，并受有效区间与区域约束。
- ``StopOrder`` 停办令：道具业务状态停办，默认拦截该键的全部修订；
  给定 ``through`` 时按同样的“覆盖及更早”口径收窄。
- ``SignOff`` 放行签核：只覆盖登记时写明的那一个修订（精确相等），
  并受签核有效区间约束。
"""
from dataclasses import dataclass, field
from typing import Mapping, Tuple

from ..model import ContractError, identifier, integer, mapping, text

MAX_CLOCK = 2 ** 53 - 1


def parse_span(raw, label):
    if raw is None:
        return 0, MAX_CLOCK
    if isinstance(raw, dict):
        raw = [raw.get('start', raw.get('starts', 0)), raw.get('end', raw.get('ends', MAX_CLOCK))]
    if not isinstance(raw, list) or len(raw) != 2:
        raise ContractError(f'{label}: INVALID_WINDOW')
    start = integer(raw[0], f'{label} beginning')
    end = integer(raw[1], f'{label} end')
    if start >= end:
        raise ContractError(f'{label}: INVERTED_WINDOW')
    return start, end


def span_from(data, label):
    raw = data.get('window')
    if raw is None and ('starts' in data or 'start' in data):
        raw = [data.get('starts', data.get('start', 0)),
               data.get('ends', data.get('end', MAX_CLOCK))]
    return parse_span(raw, label)


def parse_recall(body):
    data = mapping(body, 'recall order')
    key = identifier(data.get('key'), 'recall key')
    through = integer(data.get('through', data.get('max_revision', data.get('revision', 1))),
                       'recall through revision', 1)
    start, end = span_from(data, 'recall window')
    region = identifier(data.get('region', 'all'), 'recall region')
    reason = text(data.get('reason', ''), 'recall reason', 200, blank=True)
    operator = identifier(data.get('operator', 'desk'), 'recall operator')
    return {'key': key, 'through': through, 'start': start, 'end': end,
            'region': region, 'reason': reason, 'operator': operator}


def parse_stop(body):
    data = mapping(body, 'stop order')
    key = identifier(data.get('key'), 'stop key')
    raw_through = data.get('through', data.get('revision'))
    through = None if raw_through is None else integer(raw_through, 'stop through revision', 1)
    start, end = span_from(data, 'stop window')
    reason = text(data.get('reason', ''), 'stop reason', 200, blank=True)
    operator = identifier(data.get('operator', 'desk'), 'stop operator')
    return {'key': key, 'through': through, 'start': start, 'end': end,
            'reason': reason, 'operator': operator}


def parse_signoff(body):
    data = mapping(body, 'release sign-off')
    key = identifier(data.get('key'), 'sign-off key')
    revision = integer(data.get('revision'), 'sign-off revision', 1)
    signer = (data.get('by') or data.get('signed_by') or data.get('signer')
              or data.get('authority') or 'inspector')
    by = identifier(signer, 'signing office')
    start, end = span_from(data, 'sign-off window')
    reason = text(data.get('reason', ''), 'sign-off reason', 200, blank=True)
    operator = identifier(data.get('operator', 'desk'), 'sign-off operator')
    return {'key': key, 'revision': revision, 'by': by, 'start': start, 'end': end,
            'reason': reason, 'operator': operator}


@dataclass(frozen=True)
class RecallOrder:
    fact_id: int
    key: str
    through: int
    start: int
    end: int
    region: str
    reason: str
    operator: str
    epoch: int

    def matches(self, row, request):
        if self.key != row['key']:
            return False
        if self.region not in ('all', request.region):
            return False
        if not (self.start <= request.at < self.end):
            return False
        # 撤回令覆盖 through 所指修订以及更早的全部版本。
        return row['revision'] <= self.through

    def descriptor(self):
        return {'fact_kind': 'recall_order', 'fact_id': self.fact_id, 'key': self.key,
                'code': 'RECALL_NOTICE', 'covers_revisions_up_to': self.through,
                'window': [self.start, self.end], 'region': self.region,
                'order_reason': self.reason, 'registered_by': self.operator, 'epoch': self.epoch}


@dataclass(frozen=True)
class StopOrder:
    fact_id: int
    key: str
    start: int
    end: int
    reason: str
    operator: str
    epoch: int
    through: int = None

    def matches(self, row, request):
        if self.key != row['key']:
            return False
        if not (self.start <= request.at < self.end):
            return False
        if self.through is not None and row['revision'] > self.through:
            return False
        return True

    def descriptor(self):
        return {'fact_kind': 'discontinuation_order', 'fact_id': self.fact_id, 'key': self.key,
                'code': 'DISCONTINUED', 'covers_revisions_up_to': self.through,
                'window': [self.start, self.end], 'order_reason': self.reason,
                'registered_by': self.operator, 'epoch': self.epoch}


@dataclass(frozen=True)
class SignOff:
    fact_id: int
    key: str
    revision: int
    by: str
    start: int
    end: int
    reason: str
    operator: str
    epoch: int

    def covers(self, row, at):
        # 放行签核必须精确覆盖“当前修订”：旧修订的签核不能放行回退后的新当前修订，
        # 反之亦然。
        return (self.key == row['key'] and self.revision == row['revision']
                and self.start <= at < self.end)

    def descriptor(self):
        return {'fact_kind': 'release_signoff', 'fact_id': self.fact_id, 'key': self.key,
                'covers_revision': self.revision, 'signed_by': self.by,
                'window': [self.start, self.end], 'order_reason': self.reason,
                'registered_by': self.operator, 'epoch': self.epoch}


@dataclass(frozen=True)
class BusinessFacts:
    recalls: Tuple[RecallOrder, ...] = field(default_factory=tuple)
    stops: Tuple[StopOrder, ...] = field(default_factory=tuple)
    signoffs: Tuple[SignOff, ...] = field(default_factory=tuple)

    @classmethod
    def empty(cls):
        return cls()

    def recall_blockers(self, row, request):
        return [order for order in self.recalls if order.matches(row, request)]

    def stop_blockers(self, row, request):
        return [order for order in self.stops if order.matches(row, request)]

    def valid_signoff(self, row, at):
        for seal in self.signoffs:
            if seal.covers(row, at):
                return seal
        return None

    def summary(self):
        return {'recalls': len(self.recalls), 'discontinuations': len(self.stops),
                'signoffs': len(self.signoffs)}


def facts_from_rows(recall_rows, stop_rows, signoff_rows):
    recalls = tuple(RecallOrder(*row) for row in recall_rows)
    stops = tuple(StopOrder(*row) for row in stop_rows)
    signoffs = tuple(SignOff(*row) for row in signoff_rows)
    return BusinessFacts(recalls=recalls, stops=stops, signoffs=signoffs)


def as_mapping(facts):
    """供快照/序列化使用的只读映射形态。"""
    if not isinstance(facts, BusinessFacts):
        return facts if isinstance(facts, Mapping) else BusinessFacts.empty()
    return {'recalls': facts.recalls, 'stops': facts.stops, 'signoffs': facts.signoffs}
