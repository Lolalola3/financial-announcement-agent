# AI 预标注评测集数据卡（v1）

## 定位

本数据集用于衡量公告解析系统与 AI 预标注参考的实现一致性，不是人工 gold、专家共识或生产事实准确率证明。标注对象均为公开 A 股公告；目标模型 DeepSeek 不参与参考标签生成。

## 数据与冻结

- 来源 manifest：`data/manifests/cninfo-0d6dafc2-f90e-4276-90a3-ed523c6d5059.json`。
- 候选池：100 条真实公告，四个类别各 25 条，原 PDF 均以 SHA-256 绑定。
- 正式集：40 条，`dev` 与 `frozen_test` 各 20 条；每个 split 中业绩预告、重大合同、分红送转、有限股权变动各 5 条。
- 冻结文件：`evals/frozen_split_v1.json`，SHA-256 `8cdda032b628cfc492a1e7341feebd9936f8c8d9bded641cfd151c0b6c72f5c1`。
- 拆分约束：内容哈希唯一，同一发行人、修订组和模板组不得跨 split。4 条曾用于早期 DeepSeek 合同验证的公告不进入 frozen test。
- `frozen_test` 在标签冻结后只运行一次；系统输入只包含记录 ID 与内容哈希，再从本地原件恢复公告，不读取类别标签、字段标签或 rubric 标签。

## 标注内容与检查

- 每条包含类别、适用字段、规范化值、单位、缺失原因、最短参考证据、四项 rubric anchor 与方向。
- 40 条共 470 个注册字段，389 个参考证据片段；全部通过 PDF 内容哈希、页码、页面文本哈希和连续可定位检查。
- 对预测中未与参考证据文字重合的 38 个事实，另做预测后 AI 语义裁决。裁决只判断该不可变证据片段能否支持预测事实，不修改标签值、预测、split 或阈值；22 个支持、16 个不支持。
- 裁决文件：`evals/ai_prelabel/evidence_adjudication_frozen_v1.json`，绑定 exact run、预测文件哈希与 split 哈希。

## 质量指标口径

- 分类：四类 Macro-F1；other、ambiguous、错误和无输出均保留在分母。
- 关键字段：值错误同时计 FP 与 FN；null 不等于 0；错类时参考 present 字段计 FN、错误 payload present 字段计 FP。
- 数值：金额误差不超过 1 元；ratio、股数、每 10 股数值误差不超过 0.0001；日期 exact；单位或币种错误视为错误。
- 证据支持：预测 present Fact 中，至少一个证据满足页/页面哈希/连续定位/实体、值、单位语义充分支持的比例。
- 不受支持率：不受 PDF 支持的 present Fact 与 SummaryClaim 数，除以全部预测 present Fact 与 SummaryClaim 数。
- schema-valid：对最终输出重新运行生产 Pydantic discriminator，不接受模型或管线自报结果。
- 评分：仅报告与 AI rubric anchor 的 exact、±1 anchor、quadratic weighted kappa、方向一致性和符合条件时的 Spearman；未设置评分通过门槛。

## 已知限制

- 没有人工复核、双人标注、隔日盲复标或真实 IAA。
- 样本来自单个短时间窗口，不能替代自然日期 holdout、历史极端案例或跨来源测试。
- 每类 frozen test 只有 5 条，分类点估计的置信区间很宽。
- 重大合同的多合同汇总、外币双重表达、预算上限和生效/终止状态存在较高语义歧义，也是本轮主要错误来源。
- 未执行 10 条样本、每条 3 次的无缓存稳定性测试。
