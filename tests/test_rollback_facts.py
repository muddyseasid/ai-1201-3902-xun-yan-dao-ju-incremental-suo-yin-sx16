"""回退后按当前业务事实重判的回归测试。

覆盖任务陈述中的硬约束：
- 回滚只切换内容代际，撤回令/停办令/签核台账不被抹掉；
- 撤回令覆盖 through 修订及更早版本；
- 停办与实时冻结在回滚后继续拦截；
- 放行签核必须精确覆盖当前修订；
- 检索清单的逐件台账能看出每件被哪条事实拦住；
- 事实台账跨进程重启保留。
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.request import Request as Call, urlopen

from propreturn.http_api import Server
from propreturn.model import Conflict
from tests.fixture import Base, DATA


DRILL = DATA / 'drill'
SRC = Path(__file__).resolve().parents[1] / 'src'


def prop(key, revision=1, title=None, *, region='central', roles=None, **attributes):
    return {
        'key': key, 'revision': revision,
        'title': title or f'护栏道具-{key}',
        'body': f'{title or key} 巡演道具卡，含护栏与复验记录。',
        'region': region, 'group': 'drill', 'roles': list(roles or []),
        'tags': ['护栏', '道具'], 'facets': {'class': '护栏'},
        'starts': 10000, 'ends': 20000,
        'attributes': {'disposition': 'released', 'clearance_revision': revision, **attributes},
    }


def request_payload(request_id='rollback-test', at=12000, roles=None, region='central', query='护栏'):
    return {'query': query, 'actor': 'pre-show-desk', 'at': at, 'region': region,
            'roles': roles or [], 'limit': 10, 'request_id': request_id}


class RollbackFactScenario(Base):
    """搭出叙事中的四件道具并完成 误发→回退→登记当前事实 的班次。"""

    def catalog_publish(self, epoch, records, policy=None):
        return self.desk.catalog.promote({
            'expected_epoch': epoch, 'operator': 'duty-desk', 'records': records,
            'policy': policy or {'guard': {'review_roles': ['inspector']}}})

    def build_versions(self):
        self.catalog_publish(0, [
            prop('hazard-rail', 1, '折叠护栏隐患件'),
            prop('stopped-lamp', 1, '八孔灯架护栏停办件'),
            prop('frozen-board', 1, '月台备用护栏板'),
            prop('signed-good', 1, '复检合格护栏推车',
                 reinstatements=[{'revision': 1, 'by': 'inspector', 'window': [0, 10000]}]),
        ])  # epoch 1 / version 1
        bad = self.catalog_publish(1, [
            prop('hazard-rail', 2, '折叠护栏隐患件（误发修订）'),
            prop('signed-good', 2, '复检合格护栏推车（误发修订）',
                 reinstatements=[{'revision': 2, 'by': 'inspector', 'window': [0, 10**12]}]),
            {'key': 'bad-row', 'revision': 1, 'title': '坏行', 'starts': 15001, 'ends': 15000},
        ])  # epoch 2 / version 2
        self.assertEqual(bad['rejected'][0]['row'], 2)
        rolled = self.desk.catalog.restore(
            {'expected_epoch': 2, 'version': 1, 'operator': 'duty-desk'})
        self.assertEqual((rolled['epoch'], rolled['version'], rolled['previous']), (3, 1, 2))
        return rolled['epoch']

    def register_current_facts(self, epoch, *, good_revision=1, good_window=(10000, 20000)):
        recall = self.desk.catalog.register_recall({
            'expected_epoch': epoch, 'operator': 'recall-office', 'key': 'hazard-rail',
            'through': 2, 'window': [10000, 20000], 'region': 'all', 'reason': '撤回令 RC-1'})
        stop = self.desk.catalog.register_discontinuation({
            'expected_epoch': recall['epoch'], 'operator': 'operations-desk',
            'key': 'stopped-lamp', 'window': [10000, 20000], 'reason': '停办令 ST-1'})
        hold = self.desk.catalog.hold({
            'expected_epoch': stop['epoch'], 'key': 'frozen-board', 'revision': 1,
            'blocked': True, 'reason': '实时冻结 HLD-1', 'operator': 'handover-desk'})
        signoff = self.desk.catalog.register_signoff({
            'expected_epoch': hold['epoch'], 'operator': 'quality-desk', 'key': 'signed-good',
            'revision': good_revision, 'by': 'inspector', 'window': list(good_window),
            'reason': '当前修订签核 SG-1'})
        return {'recall': recall, 'stop': stop, 'hold': hold, 'signoff': signoff,
                'epoch': signoff['epoch']}

    def find_list(self, request_id='final-list'):
        return self.desk.find(request_payload(request_id))

    def blocked_by_key(self, decision):
        return {item['key']: item for item in decision['blocked']}


class TestRollbackRejudgment(RollbackFactScenario):
    def test_rollback_restores_old_revisions_but_keeps_fact_layer(self):
        self.build_versions()
        snapshot = self.desk.catalog.read()
        self.assertEqual(snapshot.version, 1)
        self.assertEqual({k: r['revision'] for k, r in snapshot.rows.items()
                         if k in ('hazard-rail', 'signed-good')},
                         {'hazard-rail': 1, 'signed-good': 1})
        # 回滚不触碰事实台账（此时尚无事实，台账为空但结构可用）。
        self.assertEqual(snapshot.facts.summary(),
                         {'recalls': 0, 'discontinuations': 0, 'signoffs': 0})

    def test_each_item_is_blocked_by_the_specific_current_fact(self):
        epoch = self.build_versions()
        facts = self.register_current_facts(epoch)
        decision = self.find_list()
        self.assertEqual((decision['epoch'], decision['version']), (facts['epoch'], 1))
        self.assertEqual([i['key'] for i in decision['items']], ['signed-good'])
        self.assertEqual(decision['items'][0]['revision'], 1)

        blocked = self.blocked_by_key(decision)
        self.assertEqual(set(blocked), {'hazard-rail', 'stopped-lamp', 'frozen-board'})

        hazard = blocked['hazard-rail']
        self.assertEqual(hazard['reason'], 'RECALL_NOTICE')
        self.assertEqual(hazard['revision'], 1)  # 回退后的当前修订
        self.assertEqual(hazard['fact']['fact_kind'], 'recall_order')
        self.assertEqual(hazard['fact']['fact_id'], facts['recall']['fact_id'])
        self.assertEqual(hazard['fact']['covers_revisions_up_to'], 2)
        self.assertIn('RC-1', hazard['fact']['order_reason'])
        self.assertTrue(any(f['code'] == 'RECALL_NOTICE' for f in hazard['facts']))

        stopped = blocked['stopped-lamp']
        self.assertEqual(stopped['reason'], 'DISCONTINUED')
        self.assertEqual(stopped['fact']['fact_kind'], 'discontinuation_order')
        self.assertEqual(stopped['fact']['fact_id'], facts['stop']['fact_id'])
        self.assertIn('ST-1', stopped['fact']['order_reason'])

        frozen = blocked['frozen-board']
        self.assertEqual(frozen['reason'], 'LIVE_HOLD')
        self.assertEqual(frozen['fact']['fact_kind'], 'live_freeze')
        self.assertIn('HLD-1', frozen['fact']['reason'])

        self.assertEqual(decision['filtered'],
                         {'DISCONTINUED': 1, 'LIVE_HOLD': 1, 'RECALL_NOTICE': 1})
        self.assertEqual(decision['adjudication'], {
            'catalog_rows': 4, 'visible_rows': 4, 'borrowable_rows': 1, 'blocked_rows': 3,
            'facts': {'recalls': 1, 'discontinuations': 1, 'signoffs': 1}})

    def test_facts_registered_before_rollback_survive_the_rollback(self):
        # 先在误发代际上登记全部当前事实，再回退：台账不得被回退抹掉。
        self.catalog_publish(0, [
            prop('hazard-rail', 1, '折叠护栏隐患件'),
            prop('stopped-lamp', 1, '停办件'),
            prop('frozen-board', 1, '冻结板'),
            prop('signed-good', 1, '合格推车',
                 reinstatements=[{'revision': 1, 'by': 'inspector', 'window': [0, 10000]}]),
        ])
        self.catalog_publish(1, [prop('hazard-rail', 2, '误发隐患修订')])
        recall = self.desk.catalog.register_recall({
            'expected_epoch': 2, 'key': 'hazard-rail', 'through': 2,
            'window': [10000, 20000], 'reason': '撤回令'})
        stop = self.desk.catalog.register_discontinuation({
            'expected_epoch': recall['epoch'], 'key': 'stopped-lamp', 'reason': '停办'})
        hold = self.desk.catalog.hold({
            'expected_epoch': stop['epoch'], 'key': 'frozen-board', 'revision': 1,
            'blocked': True, 'reason': '冻结'})
        signoff = self.desk.catalog.register_signoff({
            'expected_epoch': hold['epoch'], 'key': 'signed-good', 'revision': 1,
            'by': 'inspector', 'window': [10000, 20000], 'reason': '当前修订签核'})
        epoch_before = signoff['epoch']
        rolled = self.desk.catalog.restore({'expected_epoch': epoch_before, 'version': 1})
        snapshot = self.desk.catalog.read()
        self.assertEqual(snapshot.version, 1)
        self.assertEqual(snapshot.facts.summary(),
                         {'recalls': 1, 'discontinuations': 1, 'signoffs': 1})
        self.assertTrue(snapshot.holds['frozen-board']['blocked'])
        decision = self.desk.find(request_payload('survive-rollback'))
        blocked = self.blocked_by_key(decision)
        self.assertEqual(set(blocked), {'hazard-rail', 'stopped-lamp', 'frozen-board'})
        self.assertEqual(blocked['hazard-rail']['fact']['fact_id'], recall['fact_id'])
        self.assertEqual([i['key'] for i in decision['items']], ['signed-good'])
        self.assertEqual(rolled['epoch'], epoch_before + 1)

    def test_recall_covers_named_revision_and_earlier_but_not_newer(self):
        self.catalog_publish(0, [prop('rail', 1, '护栏')])
        self.desk.catalog.register_recall({
            'expected_epoch': 1, 'key': 'rail', 'through': 1,
            'window': [10000, 20000], 'reason': '撤回第 1 修订'})  # epoch 2
        blocked = self.blocked_by_key(self.find_list('recall-r1'))
        self.assertEqual(blocked['rail']['reason'], 'RECALL_NOTICE')

        # 发布更新的第 2 修订：超出 through=1 的覆盖上限，不再被该撤回令拦截。
        self.catalog_publish(2, [prop('rail', 2, '护栏新修订')])  # epoch 3 / v2
        decision = self.find_list('recall-r2')
        self.assertEqual([i['key'] for i in decision['items']], ['rail'])
        self.assertNotIn('rail', self.blocked_by_key(decision))

        # 对第 2 修订补登记撤回令（through=2 同样覆盖更早的第 1 修订）。
        self.desk.catalog.register_recall({
            'expected_epoch': 3, 'key': 'rail', 'through': 2,
            'window': [10000, 20000], 'reason': '撤回第 2 修订及更早'})  # epoch 4
        blocked = self.blocked_by_key(self.find_list('recall-r2-covered'))
        self.assertEqual(blocked['rail']['reason'], 'RECALL_NOTICE')
        self.assertEqual(blocked['rail']['revision'], 2)

    def test_signoff_must_match_the_current_revision(self):
        self.catalog_publish(0, [prop('good', 1, '合格护栏推车',
                                     reinstatements=[{'revision': 2, 'by': 'inspector',
                                                      'window': [0, 10**12]}])])
        # 签核覆盖的是第 2 修订；回退后当前修订为 1，不能放行。
        wrong = self.desk.catalog.register_signoff({
            'expected_epoch': 1, 'key': 'good', 'revision': 2, 'by': 'inspector',
            'window': [0, 10**12], 'reason': '旧修订签核'})
        decision = self.find_list('wrong-revision-signoff')
        self.assertEqual([i['key'] for i in decision['items']], [])
        blocked = self.blocked_by_key(decision)
        self.assertEqual(blocked['good']['reason'], 'UNSIGNED_REINSTATEMENT')
        self.assertEqual(blocked['good']['fact']['fact_kind'], 'release_signoff_required')
        self.assertEqual(blocked['good']['fact']['required_revision'], 1)

        # 覆盖当前第 1 修订且在有效期内的签核才放行。
        self.desk.catalog.register_signoff({
            'expected_epoch': wrong['epoch'], 'key': 'good', 'revision': 1,
            'by': 'inspector', 'window': [10000, 20000], 'reason': '当前修订签核'})
        decision = self.find_list('current-revision-signoff')
        self.assertEqual([(i['key'], i['revision']) for i in decision['items']], [('good', 1)])

    def test_expired_signoff_window_does_not_release(self):
        self.catalog_publish(0, [prop('good', 1, '合格护栏推车',
                                     reinstatements=[{'revision': 1, 'by': 'inspector',
                                                      'window': [0, 10000]}])])
        self.desk.catalog.register_signoff({
            'expected_epoch': 1, 'key': 'good', 'revision': 1, 'by': 'inspector',
            'window': [0, 10000], 'reason': '已过期签核'})
        decision = self.find_list('expired-signoff')
        self.assertEqual([i['key'] for i in decision['items']], [])
        self.assertEqual(self.blocked_by_key(decision)['good']['reason'],
                         'UNSIGNED_REINSTATEMENT')

    def test_region_and_role_restricted_items_stay_out_of_ledger(self):
        self.catalog_publish(0, [
            prop('internal-rail', 1, '内部护栏', roles=['internal']),
            prop('remote-rail', 1, '外地护栏', region='remote'),
            prop('visible-stopped', 1, '可见停办护栏'),
        ])
        self.desk.catalog.register_discontinuation({
            'expected_epoch': 1, 'key': 'visible-stopped', 'reason': '停办'})
        decision = self.desk.find(request_payload('audience', roles=[]))
        blocked = self.blocked_by_key(decision)
        self.assertEqual(set(blocked), {'visible-stopped'})
        self.assertEqual([i['key'] for i in decision['items']], [])
        self.assertNotIn('internal-rail', json.dumps(decision['blocked'], ensure_ascii=False))

    def test_fact_writes_require_fresh_epoch_and_unknown_rollback_fails(self):
        self.catalog_publish(0, [prop('rail', 1, '护栏')])
        with self.assertRaisesRegex(Conflict, 'STALE_EPOCH'):
            self.desk.catalog.register_recall(
                {'expected_epoch': 99, 'key': 'rail', 'through': 1})
        with self.assertRaisesRegex(Conflict, 'STALE_EPOCH'):
            self.desk.catalog.register_signoff(
                {'expected_epoch': 99, 'key': 'rail', 'revision': 1})
        with self.assertRaises(Exception):
            self.desk.catalog.restore({'expected_epoch': 1, 'version': 99})
        self.assertEqual([h['operation'] for h in self.desk.catalog.history()], ['publish'])

    def test_facts_and_ledger_survive_process_restart(self):
        epoch = self.build_versions()
        self.register_current_facts(epoch)
        restarted = self.restart()
        snapshot = restarted.catalog.read()
        self.assertEqual(snapshot.facts.summary(),
                         {'recalls': 1, 'discontinuations': 1, 'signoffs': 1})
        self.assertTrue(snapshot.holds['frozen-board']['blocked'])
        decision = restarted.find(request_payload('after-restart'))
        blocked = {b['key']: b['reason'] for b in decision['blocked']}
        self.assertEqual(blocked, {'frozen-board': 'LIVE_HOLD',
                                   'hazard-rail': 'RECALL_NOTICE',
                                   'stopped-lamp': 'DISCONTINUED'})
        self.assertEqual([i['key'] for i in decision['items']], ['signed-good'])

    def test_drill_cli_reproduces_story_and_reports_facts(self):
        env = dict(os.environ, PYTHONPATH=str(SRC))
        output = subprocess.check_output(
            [sys.executable, '-m', 'propreturn', 'drill', '--samples', str(DRILL)],
            text=True, env=env, cwd=str(DATA.parents[0]))
        report = json.loads(output)
        final = report['decision']
        self.assertEqual([i['key'] for i in final['items']], ['signed-good'])
        reasons = {b['key']: b['reason'] for b in final['blocked']}
        self.assertEqual(reasons, {'frozen-board': 'LIVE_HOLD',
                                    'hazard-rail': 'RECALL_NOTICE',
                                    'stopped-lamp': 'DISCONTINUED'})
        rolled = report['checkpoints']['rolled_back_to_v1_before_facts']['items']
        self.assertEqual([(i['key'], i['revision'], i['title']) for i in rolled], [
            ('frozen-board', 1, '月台备用护栏板'),
            ('stopped-lamp', 1, '八孔灯架护栏停办件'),
            ('hazard-rail', 1, '折叠护栏隐患件')])


class TestFactCliAndHttp(Base):
    def test_cli_file_commands_sequence_against_state_dir(self):
        env = dict(os.environ, PYTHONPATH=str(SRC))
        root = DATA.parents[0]
        with tempfile.TemporaryDirectory(prefix='propreturn-cli-') as state:
            def run(verb, packet):
                return subprocess.check_output(
                    [sys.executable, '-m', 'propreturn', '--state', state,
                     verb, str(packet)], text=True, env=env, cwd=str(root))

            run('publish', DRILL / '01_register.json')
            run('publish', DRILL / '02_bad_publish.json')
            run('rollback', DRILL / '03_rollback.json')
            run('recall', DRILL / '04_recall.json')
            run('discontinue', DRILL / '05_stop.json')
            run('hold', DRILL / '06_hold.json')
            run('signoff', DRILL / '07_signoff.json')
            decision = json.loads(run('find-prop', DRILL / '08_request.json'))
            self.assertEqual([i['key'] for i in decision['items']], ['signed-good'])
            self.assertEqual({b['key']: b['reason'] for b in decision['blocked']},
                             {'frozen-board': 'LIVE_HOLD',
                              'hazard-rail': 'RECALL_NOTICE',
                              'stopped-lamp': 'DISCONTINUED'})
            activity_raw = subprocess.check_output(
                [sys.executable, '-m', 'propreturn', '--state', state, 'activity'],
                text=True, env=env, cwd=str(root))
            self.assertEqual(json.loads(activity_raw)['facts'],
                             {'recalls': 1, 'discontinuations': 1, 'signoffs': 1, 'freezes': 1})

    def test_http_fact_routes_replay_drill_packets(self):
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def call(path, payload=None, method='POST'):
                    body = json.dumps(payload).encode() if payload is not None else None
                    req = Call(base + path, data=body,
                               headers={'Content-Type': 'application/json'}, method=method)
                    with urlopen(req, timeout=3) as res:
                        return json.load(res)

                routes = call('/routes', method='GET')['POST']
                self.assertIn('/recalls', routes)
                self.assertIn('/discontinuations', routes)
                self.assertIn('/sign-offs', routes)

                def packet(name):
                    return json.loads((DRILL / name).read_text(encoding='utf-8'))

                call('/releases', packet('01_register.json'))
                call('/releases', packet('02_bad_publish.json'))
                call('/rollback', packet('03_rollback.json'))
                recall = call('/recalls', packet('04_recall.json'))
                stop = call('/discontinuations', packet('05_stop.json'))
                hold = call('/holds', packet('06_hold.json'))
                signoff = call('/sign-offs', packet('07_signoff.json'))
                self.assertEqual((recall['epoch'], stop['epoch'], hold['epoch'], signoff['epoch']),
                                 (4, 5, 6, 7))
                decision = call('/find-prop', packet('08_request.json'))
                self.assertEqual([i['key'] for i in decision['items']], ['signed-good'])
                reasons = {b['key']: b['reason'] for b in decision['blocked']}
                self.assertEqual(reasons, {'frozen-board': 'LIVE_HOLD',
                                            'hazard-rail': 'RECALL_NOTICE',
                                            'stopped-lamp': 'DISCONTINUED'})
            finally:
                server.shutdown()
                runner.join(timeout=3)
