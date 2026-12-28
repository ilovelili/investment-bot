# 自动交易

[图解自动交易策略](docs/strategy/README.zh-CN.md)

[English](README.md) · [日本語](README.ja.md) · [简体中文](README.zh-CN.md)

这是一个面向单一所有者的美股与ETF自动交易网站。网站显示关注名单排名、股价、新闻和订单控制。独立的交易进程执行风控规则，并向Alpaca Paper提交模拟订单。

## 在本地启动

1. 将 `.env.example` 复制为 `.env`，然后运行 `chmod 600 .env`。使用 `openssl rand -hex 32` 为每个密码和令牌分别生成随机值。填写专用Alpaca **模拟交易**账户的API凭证、以逗号分隔的股票代码白名单，以及大于零的美元限额。运行机器人期间，请将此账户专用于本机器人，以便交易进程执行账户级限额。
2. 运行 `docker compose up --build -d`。PostgreSQL会在首次启动时创建服务角色。之后如果修改 `.env` 中的角色密码，也要修改PostgreSQL中对应的角色密码。
3. 打开[本地交易网站](http://localhost:8766/trading)，使用 `OWNER_USERNAME` 和 `OWNER_PASSWORD` 登录。新建数据库默认暂停提交订单。准备好进行模拟交易测试后即可恢复提交。

## 部署到Lightsail

请参阅[基础设施指南（英文）](infra/README.md)，了解东京区域的Pulumi堆栈、公开HTTPS仪表盘和SSH隧道。登录公开仪表盘后即可暂停或恢复订单提交。MCP和订单恢复操作通过SSH隧道访问。

## 投资MCP

本地MCP端点为 `http://127.0.0.1:8765/mcp`，使用 `MCP_TOKEN` 作为Bearer令牌，可查询报价、投资组合、市场简报排名和订单提案状态。端点仅绑定到回环地址，订单审核通过交易网站完成。

## 每日股票简报

交易进程根据最近一个已结束交易时段的IEX成交量，对最多100只纽约证券交易所上市股票进行排名。排名反映IEX的数据覆盖范围。运行 `uv run --locked python -m scripts.daily_briefing` 可查看带有触发条件的美元价格区间、公司信息和近期新闻。网站使用同样的价格解读和新闻筛选。公司名称来自Alpaca。

仅用于研究时，配置Alpaca模拟交易API凭证，将 `SYMBOLS` 留空，并设置 `AUTO_PAPER_ENABLED=false`。此模式会读取市场数据以及模拟账户的持仓。若使用由所有者逐笔审批的订单提案流程，请配置股票代码白名单和三个美元限额。

## 每小时模拟交易策略

使用专用Alpaca Paper账户，将 `SYMBOLS` 留空并设置 `AUTO_PAPER_ENABLED=true`。交易进程和网站均使用Alpaca的Python SDK。如果数据库已经存在，请先应用以下增量架构，再重新创建容器。

```sh
docker compose exec -T db psql -v ON_ERROR_STOP=1 -U postgres -d trading < hourly.sql
```

从纽约市场常规交易开盘起，每过一小时，策略都会检查推荐股票和机器人持仓。策略使用已完成的IEX常规时段小时K线，计算20周期与50周期简单移动平均线的交叉信号。短期均线上穿时，若当前没有该股票的仓位则买入。每小时检查一次。若20小时均线低于50小时均线，或小时收盘价相对机器人实际成交的加权平均买入成本上涨至少5%（止盈）或下跌至少5%（止损），则尝试卖出全部剩余持仓。多个条件同时满足时优先记录均线信号。按当前买价提交IOC限价单，实际成交价可能超出5%的阈值，也可能只成交部分或未成交。推荐列表过期或缺失时暂停买入，继续检查持仓。买入需要完整的51小时数据，使用当日有效限价单。卖出使用最近50小时的收盘价和立即成交否则取消（IOC）限价单。每小时取最后一根可用的半小时K线收盘价，若两根都缺失则仅在均线计算中沿用前一次收盘价，暂停本小时的止盈止损检查。上一笔卖单结束后，下一小时重新检查剩余持仓。出现多个买入信号时，交易进程会在剩余买入信号之间分配可用资金。

钱包补充买入资金的上限为纽约时间**每个交易日3,000美元，每个自然月10,000美元**。由本小时策略建立的仓位，其卖出成交款可结转，并优先于钱包资金用于后续买入。账户现金和购买力也会限制买入金额。旧策略仓位及手动交易的卖出款不计入可复用额度。切换前已提交给Alpaca的订单仍由Alpaca处理。

在 `/trading` 打开 **Order History & Monitoring**，可查看订单事件、策略运行记录和钱包余额。**Account P&L** 显示整个Alpaca模拟账户的盈亏，支持1小时、1天、1周及30天范围，也可以选择图表的数据间隔。在 **Order controls** 中可以暂停或恢复订单提交。

提交结果不确定时，机器人会暂停后续自动订单，并通过客户端订单ID与Alpaca核对。请通过SSH隧道打开该订单，并在Alpaca中核对相同的ID。如果再次查询返回404，所有者可以清除该笔未确认订单。系统会释放相应的预留资金，并将操作写入审计日志。

## 订单执行规则

订单提案在5分钟后失效，已审批但尚未提交的订单也适用。订单数量为整数股，采用常规交易时段内提交的当日有效限价单。买入受账户现金和已有订单的资金预留约束，卖出数量以未被其他订单占用的持仓为限。每日限额按纽约时间统计已提交订单的限价名义金额。报价来自Alpaca的IEX行情源。买卖双边报价的更新时间都必须在60秒以内。对于所有者审批的提案，限价还必须落在以买卖报价为基准的2%容许区间内。

暂停后系统会停止提交新订单。已开始提交的订单仍可能完成提交。已在Alpaca挂出的订单会持续有效，直到成交、到期或撤销。暂停期间，交易进程仍会核对订单状态。如果提交结果不确定，系统会查询已记录的客户端订单ID，避免重复提交。未确认的订单会阻止后续提交。执行恢复操作前，请先在Alpaca核对相同的ID。单次查询未找到订单，无法证明Alpaca从未接收该订单。

使用 `docker compose logs worker` 查看Alpaca连接错误。PostgreSQL的 `audit` 表记录所有者操作、风控规则版本以及订单状态变化。当前实现支持模拟交易。实盘交易需要独立部署和经过验证的券商适配器。

## 测试

安装 uv 后，在仓库根目录运行 `uv sync --locked` 和 `uv run --locked python -m unittest discover -s tests -v`。要在一次性 PostgreSQL 容器中运行完整测试，请执行 `bash scripts/test-postgres.sh`。使用 `uv add` 或 `uv remove` 修改依赖，并同时提交 `pyproject.toml` 和 `uv.lock`。数据库集成测试需要使用 `init-db.sh` 和 `hourly.sql` 初始化独立的 `trading_test` 数据库，并将测试密码设为 `test-db`。设置 `TEST_PG=1`、`PGDATABASE=trading_test`，以及测试PostgreSQL的主机和端口。测试使用模拟券商，并在测试之间清理该数据库的表。

[Alpaca订单指南](https://docs.alpaca.markets/us/docs/working-with-orders) · [Alpaca最新报价API](https://docs.alpaca.markets/us/reference/stocklatestquotes-1)
