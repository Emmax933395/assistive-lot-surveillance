# 周转辅具的批次质量信号与现场暂停

站点周转辅具资料。部件和整椅编号独立，foot 是脚垫，frame 是座架。时间为北京时间，区间左闭右开，日期空值表示尚无结束凭证。安装冲突依据后续的维修确认，candidate 为仅可能的安装位置。报修组由质控编号认定。

资料均为合成记录，采用 UTF-8 编码。交换字段、标识和状态见[资料说明](docs/data.md)。

项目使用 Python 3.11.2，资料查看与检测只依赖标准库。在项目目录运行以下命令，可查看各集合的记录数，并检查字段、重复键与跨表引用。

```sh
python3 inspect_records.py
python3 -m unittest discover -s tests -v
```

## 分析口径

`quality` 包把交换资料整理成质控与仓库两个视图，口径写在
[业务口径](docs/analysis.md)。常用命令：

```sh
# 每批的质控结论与支持范围敏感性
python3 -m quality --view quality

# 已收足观察、等待复检、缺失批次凭证的分别数量
python3 -m quality --view status

# 今天哪些整椅应暂停出借（用当下部件与未了检查判断）
python3 -m quality --view chairs

# 每个暂停批准范围对应的库存、在借与无法定位部件
python3 -m quality --view holds

# 分析员每周视图：批次/站点/负荷证据、下周分母、单件危险
python3 -m quality --view weekly

# 一次换件对剩余暂停范围、通知和分母的影响
python3 -m quality --swap C02 H20 2026-06-26 --as-of 2026-07-02

# 一条装卸补录对定位与统计信号的影响
python3 -m quality --backfill H02 C03 2026-05-04 2026-06-24
```

默认分析时点为 2026-11-22，可用 `--as-of` 指定更早的时点复看当时的判断。
