"""回退重判班次演练：整批误发 → 回退上一代际 → 按当前业务事实逐件重判。

数据包位于 ``sample_data/drill``，序号即执行顺序；每个写包自带与全新临时库
对应的 ``expected_epoch``。演练在临时目录中完成，不触碰正式状态库。
"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .flow import Desk


WRITE_STEPS = (
    ('01_register.json', 'promote'),
    ('02_bad_publish.json', 'promote'),
    ('03_rollback.json', 'restore'),
    ('04_recall.json', 'register_recall'),
    ('05_stop.json', 'register_discontinuation'),
    ('06_hold.json', 'hold'),
    ('07_signoff.json', 'register_signoff'),
)


def load_packet(directory, name):
    return json.loads((Path(directory) / name).read_text(encoding='utf-8'))


def summarize(decision):
    return {
        'epoch': decision.get('epoch'),
        'version': decision.get('version'),
        'status': decision.get('status'),
        'items': [{'key': item['key'], 'revision': item['revision'],
                   'score': item['score'], 'title': item['title']}
                  for item in decision.get('items', [])],
        'blocked': [{'key': block['key'], 'revision': block['revision'],
                     'reason': block['reason'], 'fact_kind': block['fact']['fact_kind'],
                     'fact_id': block['fact'].get('fact_id'),
                     'fact_detail': block['fact']}
                    for block in decision.get('blocked', [])],
        'filtered': decision.get('filtered', {}),
        'adjudication': decision.get('adjudication'),
    }


def run_drill(samples):
    directory = Path(samples)
    request = load_packet(directory, '08_request.json')
    steps, checkpoints = [], {}
    with TemporaryDirectory(prefix='propreturn-drill-') as workdir:
        desk = Desk(workdir)
        for index, (filename, method) in enumerate(WRITE_STEPS):
            packet = load_packet(directory, filename)
            receipt = getattr(desk.catalog, method)(packet)
            steps.append({'packet': filename, 'operation': method, 'receipt': receipt})
            if filename == '01_register.json':
                checkpoints['baseline_generation_v1'] = summarize(
                    desk.find(dict(request, request_id='drill-baseline')))
            elif filename == '02_bad_publish.json':
                checkpoints['bad_batch_generation_v2'] = summarize(
                    desk.find(dict(request, request_id='drill-bad-batch')))
            elif filename == '03_rollback.json':
                checkpoints['rolled_back_to_v1_before_facts'] = summarize(
                    desk.find(dict(request, request_id='drill-rollback')))
        # 全部当前事实登记完毕后，用样本中的原始请求（含固定 request_id）出正式清单。
        decision = desk.find(dict(request))
        activity = desk.activity()
        report = {
            'story': '回退只换回内容版本；撤回令、停办令、实时冻结与放行签核作为当前业务事实继续裁决。',
            'steps': steps,
            'checkpoints': checkpoints,
            'decision': decision,
            'facts': activity['facts'],
            'history': activity['history'],
        }
    return report
