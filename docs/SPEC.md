# 巡演道具增量索引接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 当前业务事实与回退重判

撤回令、停办令、放行签核与实时冻结是独立于发版内容快照的**当前业务事实**，存放在登记库的事实台账中；`rollback` 只切换 `switchboard` 指向的旧 `version`，不删除、不回退任何事实。事实登记与 `hold` 一样比较 `expected_epoch`，并追加 `switchboard` 事件使 `epoch` 前进，因此同一 `request_id` 在新代际下会按新状态重新求值。

- 撤回令 `POST /recalls`（CLI `recall`）：`{key, through, window:[start,end), region, reason, operator, expected_epoch}`。`through` 是被覆盖的最高修订号；当请求时点落在 `window`、区域匹配且**当前行修订 `revision <= through`** 时拦截，即撤回令覆盖所指修订及更早版本。
- 停办令 `POST /discontinuations`（CLI `discontinue`）：`{key, reason, window?, through?, ...}`。停办是键级业务状态，默认拦截该键的全部当前修订；给出 `through` 时按“覆盖及更早”收窄。回滚后继续拦截。
- 实时冻结 `POST /holds`（CLI `hold`）：既有 `exclusion` 台账，回滚不影响其 `blocked` 状态，继续拦截。
- 放行签核 `POST /sign-offs`（CLI `signoff`）：`{key, revision, by, window:[start,end), reason, ...}`。签核只在 `revision` 与**回退后/当前激活行的修订精确相等**、且请求时点落在有效区间时放行；旧修订的签核不能放行新当前修订，反之亦然。卡片 `attributes.reinstatements` 中的旧版标记仍按原规则校验，不能替代当前事实。

每次 `find-prop` 裁决都对每件通过区域与角色可见性过滤的行按上述事实重判，不依据旧版内容里的标记放行。

## 决策

- 撤回通知有期限和修订上限，历史版本受到实时隔离单约束；持久化撤回令与策略内撤回通知合并生效。
- 按变更键更新倒排项，打分使用可见集合内 BM25 统计量。
- 按半衰期折算观测信号，近期开场作小幅时效加成。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 按完整的扫描链核验转运、到站和复检。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 按分数和修订号稳定排序，翻页游标绑定代际与请求身份。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- `find-prop` 响应的 `items` 是检索入口给出的可借清单；`blocked` 是逐件拦截台账，每项含 `key`、`title`、`revision`、稳定原因码 `reason`、首要事实 `fact`（`fact_kind` 为 `recall_order`/`discontinuation_order`/`live_freeze`/`policy_recall`/`record_disposition`/`release_signoff_required`/`validity_window` 等，并带 `fact_id`、覆盖修订、区间、登记方与事由）以及 `facts`（全部命中的拦截事实）。`filtered` 仍是原因码聚合计数，`adjudication` 给出 `catalog_rows`、`visible_rows`、`borrowable_rows`、`blocked_rows` 与事实台账计数。区域/角色不可见的行按既有约定在召回前排除，不出现在 `blocked` 中。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效；撤回令、停办令与签核台账同样在回滚后保留并按当前修订重判。已提交的决定可以通过原来相同条件重试，当前登记代际变化后使用新状态重新求值。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放跨剧场移库与撤回的巡演道具卡，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。
