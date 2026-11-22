# 资料说明

各集合保存在 `data/`，JSON 对象的 `fields` 为字段列表，`key` 为集合主键，`rows` 为记录数组。各记录值均为字符串，空串含义以各集合的说明为准。

分析口径（归属、事件合并、暴露分母、可比性、暂停与换件）见[业务口径](analysis.md)。

## parts

采购归批和部件角色。

主键为 `part`，字段为 `part`、`kind`、`lot`。

## installations

同一椅身可装不同角色的部件。valid_to 为空指仍有效或结束未知，见 evidence。

主键为 `id`，字段为 `id`、`chair`、`part`、`valid_from`、`valid_to`、`evidence`。

## loans

每次实际出借周期，包含家庭联络登记号、使用条件与承接站点。

主键为 `id`，字段为 `id`、`chair`、`station`、`household`、`start`、`end`、`load`。

## inspection

例检或复检发现，尚未送来的结果不存在。

主键为 `id`，字段为 `id`、`loan`、`at`、`finding`、`reason`。

## repair

报修、分析包容和单件危险。repeat_group 是同一问题的关联号。

主键为 `id`，字段为 `id`、`loan`、`repeat_group`、`symptom`、`confirmed_kind`、`at`、`status`。

## holds

已签批的暂停记录及已通知的个案。范围 lot 和 chair 分别指批次和整椅。

主键为 `id`，字段为 `id`、`scope`、`key`、`affected_part`、`notified_household`、`active_from`。

## quality_plan

可比观察期、最少可比周期数、每批最大复看次数、统计误报预算和单件危险的处理界限。

主键为 `id`，字段为 `id`、`followup_days`、`min_supported`、`review_limit`、`false_alarm_budget`、`unit_action`。
