# P0 验收契约与数据源记录

版本：`fixture-v1`；核查日期：2026-12-06（Asia/Shanghai）。读者：P1/P2 开发与评测人员。
本阶段依据用户“完成 P0”及交通供应商、酒店固定数据的决定执行；不启动 P1 服务实现。
复用 [三屏草图](../../../frontend/wireframes.html)，不新增产品页面。评测随目录整理迁至 `backend/evals/p0/`，本文件作为契约与评测入口。

## 1. 输入与交互契约

首期为国内单人、单目的城市、单工作地点、往返任务。金额币种 CNY，存储为非负整数分；日期为 YYYY-MM-DD，时间为带 `+08:00` 的 ISO 8601，显示用北京时间。未知用 null，不用 0、空字符串或推断值代替。自然语言抽取结果必须先展示供用户确认。

| 字段 | 类型与必填条件 |
| --- | --- |
| user_id / thread_id / trip_id / run_id / version_id | 非空字符串，各自独立；P1 分配，不以用户名代替会话 ID |
| origin / return_to | 可定位地点字符串，生成前必填；返回地可由用户明确同意沿用起点 |
| destination / work_address | 城市、唯一可定位工作地点，生成前必填；地址歧义必须补齐 |
| earliest_departure / latest_return | 明确的出发下限、回到返回地点的上限，生成前必填，前者小于后者 |
| work_slots | 非空数组，每项 start/end 为同日递增时间；跨日工作按日列出，期间所有工作均须参加 |
| budget_cents / budget_hard | 整数或 null、布尔；金额与是否硬上限须确认；null 表示明确不设预算，不表示未询问 |
| policy | `{status: unknown\|none\|provided, hotel_cap_cents: int|null, version: str|null, source: str|null}`；unknown 可以展示草案，不能确认合规；provided 要保留版本与出处 |
| preferences / trip_overrides | 长期与当次偏好对象：transport=rail/air/any/null；ranking=cost/time/commute/any/null；品牌可选。null 未知，any 明确不限 |
| buffers | 非负整数分钟：work=30、rail_entry=45、air_entry=120、rail_exit=15、air_exit=30；这些是需确认的规划默认值，不代表站点保证 |
| hotel_cap_cents | 当次每晚硬上限，可为空；与政策上限并存，取更严格者 |
| locked_ids | 候选 ID 数组；只能锁定已有方案中的交通或酒店产品 |

缺必要字段进入 needs_input，保留其他字段，不查询候选；未知政策进入待核实。输入非法进入 invalid_input，不静默修正。固定评测输入均已确认预算及缓冲。

时间约束包含起点至车站/机场、进站缓冲、城际运行、出站、工作地通勤和工作前缓冲；返程从工作结束开始检查到站缓冲，最终检查回到返回地点。所有相等边界允许通过。门到门及会前等候耗时是从起点出发至首次工作开始，加最后工作结束至回到返回点，不计工作本身；跨日明确包含过夜等待，不与纯交通时间混称。

跨日任务按实际到达目的地的日期入住，最后工作日离店；每晚必须有价格，入住必须早于离店、住宿覆盖每个离家工作夜。P0 固定酒店接待时段约定 14:00–23:59，离店日 12:00 前退房，最后工作前退房；真实条件后续单独核验。工作日间需回酒店并留足次日到会时间。

## 2. 费用、排序与修改规则

已知小计=已知交通票价及税费+逐晚房价+已知市内费用。市内估价计入估算总预算，并标明 estimated；机票缺 tax/oilfee、酒店缺某晚价等列入 unknown_costs，完整总价为 null，不能据此断言满足硬预算，不能参与最低总价排序。固定交通测试价格视为含税，酒店价格仅为合成房费；不包含餐饮、个人消费，页面须显示此预算范围。

只有完整快照通过时间、硬预算、政策与锁定项后才是 feasible；政策超标为 awaiting_approval，不算批准，也不自动放宽。软偏好仅排序：当次覆盖 > 长期 > 无偏好；交通偏好优先，其后按 ranking（cost 默认、time 或 commute），再按稳定 ID 打破平局。不得用软偏好剔除唯一可行方案。偏好抽取与持久化仍由 P1 实现，P0 只验证合并后的行为及不改写长期对象。

修改创建新版本、使原确认失效；仅刷新受影响候选，锁定 ID 及其内容必须保持。失败时保留旧版本与确认状态，列出冲突和可放宽项，等待用户选择。固定全集有完整数据且全部违反硬约束才为 infeasible（仅表示该快照内无解）；超时、未知费用、过期或查询不全为 data_unavailable。无库存、未到售票窗口也要保留各自原因，不能宣称现实无解。

方案展示：分项费用与未知项、去返程站点和舱位、所有工作时段、逐晚酒店价格及地址、门到门时间与缓冲、政策出处、锁定项、候选来源/查询时间/有效期、方案版本及取舍。合成方案只允许评审选择；真实确认前复查供应商可复查的报价/库存。跳转状态与 user_reported_booked 分开。普通入口标记需重新搜索，候选深链须核对日期和产品；固定酒店不生成真实可订链接。

## 3. 固定数据规范与复现

采用少量手工样本，不抓取个人信息、不调用模型生成数据。全部为 synthetic，来源 `wireframe-manual`，不伪装供应商响应；真实查询结果以后另存快照，不混进 v1。初始核对草图当天往返 A=300 元与跨日=1970 元，再复用候选扩展场景。

`fixtures.json` 顶层字段均必填：version、data_kind、source、queried_at、valid_until（null，合成数据无真实有效期）、defaults、snapshots、cases。

| 对象 | 必填字段与单位 |
| --- | --- |
| snapshot | transport[]、hotels[]、routes 对象、complete 布尔；城市与站点 ID 为测试命名，不能用于真实定位 |
| transport | id、direction(outbound/return)、mode(rail/air)、from/to、depart/arrive、class、price_cents(int/null)、unknown_costs(string[]) |
| hotel | id、address、room、checkin/checkout(date)、nightly_cents(date→int/null)、unknown_costs[]；产品仅用于固定测试 |
| route | minutes(int)、cost_cents(int/null)、uses(int)；费用为每次，cost_kind=estimated；时间对两个方向对称是固定样本约定 |
| case | id、snapshot、request、expected；request 继承 defaults，字典字段整体替换；expected 状态和允许的方案 ID 集合/必检字段 |

2 组快照：当天 6 条交通（A/B 高铁与参考机票，各往返）、跨日 4 条交通与 2 个固定酒店；11 个场景覆盖正常、缺字段、当次偏好、局部重排、锁定失败、未知费用、数据不全、硬预算无解及政策待批。交通笛卡尔组合，不强制唯一解。通勤均使用明确的测试分钟数和估价，不由城市距离猜测。

在项目根目录运行：`python -B backend/evals/p0/verify.py`（Python 标准库，无新依赖、无需网络、模型或数据库）。`verify.py` 是固定样本的参考判定器与断言，不是 P1 的生产规划器。P1 可复用样本及 expected，将输出接入相同约束验收。断言包括金额、到会、进站/返家、逐晚政策、偏好不变、锁定 ID 与内容、失败保留版本，以及相等边界与一分钟越界。

`fixtures.json` 用于评测，不是运行时数据库或 Redis 缓存。其 preferences、request、previous 分别模拟长期偏好、会话输入和行程版本；P1 再实现按 user_id、thread_id、trip_id 读取的持久化。生产固定酒店数据后续独立于评测场景维护。

## 4. 供应商核查（文档确认与实测分开）

### 飞常准：跨城高铁与机票

用户选定的[文档入口](https://ai.variflight.com/zh/docs)实际对应 Aviation 文档；铁路须使用 [Tripmatch 文档](https://ai.variflight.com/zh/docs/tripmatch)，机票亦可在 Tripmatch 查询，首期优先一个服务。

* 端点 `https://ai.variflight.com/servers/tripmatch/mcp`，Streamable HTTP；使用本地 `VARIFLIGHT_API_KEY` 传 `X-API-Key`，不写入前端。Aviation 可补充航空工具，不需首期同时连接。
* 火车：`searchTrainTickets(from_city,to_city,date)`，中文城市和 YYYY-MM-DD；`searchTrainStations(query)` 用于站点消歧。用户最小实测已返回车次、站点、时刻、历时、座席价格与余票字段；售票窗口、余票特殊编码及更多城市覆盖仍待核验。
* 航班：`searchFlightsByDepArr(date,depcity,arrcity)` 查询时刻，城市/机场使用 IATA 三字码；`getFlightPriceByCities(dep_city,arr_city,dep_date)` 查询舱位价。文档明确 tax、oilfee 为人民币元字符串或 null，归一化用 Decimal 转分，null 保留未知。响应完整 schema、库存、产品 ID、有效期和退改规则尚未实测。
* 文档单价：火车与机票报价各 25 积分/次，航班列表 50，车站搜索 5；1 积分=0.01 元，协议发现免费。新账户标示赠 50 元；账号实际余额、限流/QPS 和权限未验证，不当作已获额度。
* [官方首页](https://ai.variflight.com/)宣称覆盖国内航空、铁路时刻/余票/票价；不据宣传覆盖率保证每条路线可售。未找到已核实的候选预订深链契约，普通入口也不算产品预订验证。

### 高德：定位与市内接驳

依据[能力概述](https://lbs.amap.com/api/mcp-server/summary)和[快速接入](https://lbs.amap.com/api/mcp-server/gettingstarted)，端点 `https://mcp.amap.com/mcp?key=<本地 AMAP_MAPS_API_KEY>`。需申请适用 Key，密钥 URL 不进入日志。接入后以 tools/list 的 schema 为准选择地理编码、POI、公交/驾车/步行路径工具，不猜工具参数。

经纬度用高德坐标（GCJ-02，longitude,latitude）；跨城公交须同时传起终城市。候选保存路线距离、耗时与费用；缺出租车价不能把道路距离当可售车费。它不承担高铁余票或机票报价，也不提供固定酒店真实售价。导航/打车唤端链接存在，不等于车票/酒店候选预订深链。

[公开定价页](https://lbs.amap.com/upgrade)列基础 LBS/搜索标准价各 30 元/万次，个人非商业认证基础 LBS 月配额 15 万、搜索 5000，附认证与免费期限条件；这是基础服务口径，不能直接保证 MCP 每次调用计费相同。实际账号套餐、MCP 配额扣减、QPS 和商用权限须控制台核对。

### 酒店：固定数据

采用本目录跨日快照的房型、地址、逐晚价格与通勤；不需要酒店供应商权限或额度。用 fixed/synthetic 标签贯穿展示，固定房价可计入模拟预算，库存、退改、真实报价、真实预订能力均不作承诺。本次取消酒店真实供应商接入作为 P0/P2 的前置条件。

### 验证记录与后续验收

2026-12-06 先完成上述官方文档核查，初次核查时缺凭据。随后用户自行配置 Key 并执行 `backend/test_transport_apis.py`，提供真实返回片段；本轮依据片段复核，不重新调用接口、不读取或上传 Key。此前“两个服务均未完成认证查询”的阻塞记录由下列结果更新：

| 实测项 | 返回证据 | 结论 |
| --- | --- | --- |
| 飞常准火车查询 | `isError=false`；C2349 上海南→杭州东，21:58–22:44，useTime=46，二等座 seatPrice=77.0；响应 timestamp=`2026-12-06T14:02:52.323566+08:00`，request_id=`7535222207056711680` | 认证、连接、工具调用及火车业务结果返回通过 |
| 高德地理编码 | `isError=false`；上海市／闵行区，adcode=310112，location=`121.320081,31.193964`，level=兴趣点 | 认证、连接、工具调用及地址转坐标通过 |

两者数据均位于 `content[].text`，`structuredContent=null` 不影响本次成功。适配器应解析文本中的业务内容并判断业务错误／空结果，不能只依赖 isError；飞常准文本呈现为 Python 字典样式，不能假定所有 text 都可直接 json.loads，更不能用 eval。字段归一化留在 P2，不改写 fixture-v1。seatPrice 作为人民币元报价转换为整数分；ticketLeft=99 的特殊编码含义未核实，暂不展示精确张数，也不凭本次查询保证下单时仍有库存。

P2 继续执行：① 保存脱敏 tools/list schema，核实实际字段与单位；② 查询一次上海—北京机票报价，核对 tax/oilfee、舱位／库存与有效期；③ 查询一次站点—工作地市内路线，确认耗时、距离与成本口径；④ 核对火车余票编码、账号扣费／额度和限流；⑤ 如接口返回深链，打开核对日期与产品，无法核实则只提供普通入口并说明需重新搜索；⑥ 确认前按接口能力复查交通价格／库存。在线日期按运行时北京时间计算，不将 v1 的 2026-12-10 永久用于真实查询。酒店继续采用固定数据。

## 5. 验收结果

2026-12-06 在目录迁移后重新运行 `python -B backend/evals/p0/verify.py`：11/11 场景通过；相等边界、出发/到会/返程/回家一分钟越界、预算一分越界、缺逐晚价和非法工作区间探针通过。当天 A=30000 分、跨日高铁+固定酒店=197000 分；当次飞机覆盖=187000 分；降酒店上限后车票保持，成功生成版本 2，失败保留版本 1 和原确认状态。

P0 全部完成并由用户确认验收：契约与固定样本已就绪，离线断言通过，用户执行的火车查询和地理编码最小实测通过，剩余接口验收范围已明确。P1 可使用固定快照开展后端与存储实现；P2 继续验收机票、市内路线、计费、有效期及交通深链；酒店使用固定数据。未启动 P1 实施。
