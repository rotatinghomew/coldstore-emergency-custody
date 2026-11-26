# 食品代存的应急承诺与隔离领回

《代存交换记录》说明对接方已有的资料字段及业务口径。`data/source_records.json` 保存可供本地使用的合成记录,无真实机构数据和凭据。
使用 Python 3.11,资料读取、联调及测试只用标准库。用 `python3 -m json.tool data/source_records.json` 查阅本地交换记录。

在项目根目录运行 `python3 -m unittest discover -s tests -v` 检查合成资料的关联关系及已有的联调行为。

## 应急托管服务(custody 包)

供几家值班室和承运车队共用。所有班组在同一本事件账上报失败、补记录、
接班续办;状态由事件重放得出,交班不需要额外交接单。

- `custody/records.py` — 《代存交换记录》字段解析与校验;时刻必须带时区。
- `custody/events.py` — 事件账:每个事件带时刻与经办人,可导出/重放。
- `custody/temperature.py` — 车辆温度片段的覆盖与超限判断;缺段不可假定
  恒温,修订按 (instrument, seq) 替代并保留原件。
- `custody/planning.py` — 空位分派:先到申请不保证优先,已查明可在窗口内
  救援的货中剩余时间短者优先,时间相同按登记顺序。
- `custody/service.py` — 服务本体:报到、授权、申请、承诺、重排、提货、
  接收、隔离、领回、查询。
- `python3 -m custody data/source_records.json` — 用合成记录走一遍
  重排 → 接收 → 补传温度 → 解除隔离与领回,并打印托盘状态、
  库位占用原因与值班通知。

### 业务口径

- 代存不等于转让处置权。换站须货主授权(allow_move);途中撤回时车辆可按
  原授权约定的应急保管条件(emergency_keep)卸货,该库位只接收保管,
  不取得代发或转库权。
- 接收库和承运人未确认的计划可以重排;双方已确认的运送承诺留住,除非
  原一方明确无法履约,或新的事实使原路线违反货主授权或温度要求。
- 提货时车队可能只拿到承诺中的一部分,没提的仍由原库负责。
- 缺段与超限都不得按正常售货入库,接收人员仍能为实物办理隔离保管;
  证据齐全后只能由当前实物保管人按货主权限解除隔离。
- 补传资料若证明同趟已正常入库的托盘也受影响,通知当前保管方重新限制,
  并保留此前实际交出或代发的事实。
- 领取人与货权方当前提供的授权要相符,以实际领走的托盘解除保管;
  拒绝出库与拒绝正常入库不会把货从保管清单中删掉。

### 主要操作与查询

变更操作都需要经办人(actor)与时刻(at),便于三个班组交接:

- 登记:`publish_offer`、`report_lot`、`grant_permission`、
  `revoke_permission`、`announce_route`、`ingest`(接入交换记录)。
- 调度:`request_move`、`allocate`、`confirm`、`replan`。
- 运输:`record_loading`、`report_temperature`、`reassess_trip`、`receive`。
- 保管:`lift_quarantine`、`release_to_retriever`、`refuse_outbound`、
  `refuse_normal_intake`、`report_failure`。
- 查询:`pallet_status`(当前实际保管方、仍有效的承诺、复电后谁可以领回)、
  `slot_explanation`(空位为什么被占用)、`custody_list`、`commitment_list`、
  `notice_list`。
- 交接:`dump_events` / `CustodyService.load_events` 重放后继续办理。
