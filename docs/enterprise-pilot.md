# CloudPilot 企业服务台试点

## 本机验收

在 PowerShell 进入项目目录。以下命令初始化独立的企业数据库，适用于本机演练。

```powershell
Set-Location cloud-support-agent
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m alembic -c portal-alembic.ini upgrade head
.\.venv\Scripts\python.exe -m app.portal_bootstrap --local-demo
$env:PORTAL_HTTPS = '0'
$env:PORTAL_KIMI_DAILY_CALLS = '20'
.\.venv\Scripts\python.exe -m uvicorn app.portal:app --host 127.0.0.1 --port 8020 --env-file .env
```

打开 [企业服务台](http://127.0.0.1:8020)。本机验收账号为用户 `user`、一级工作人员 `support`、二级工作人员 `support2` 和管理员 `admin`，初始密码均为 `123456`。以上启动方式从本地 `.env` 加载已有 Kimi Key。离线验收时把每日调用上限设为 `0`，并省略 `--env-file .env`。

| 步骤 | 操作 | 预期 |
|---|---|---|
| 1 | 用户选校园事务助手，问「我提交的请假申请到哪儿看处理进度？」 | 可展开请假进度章节。启用 Kimi 后生成回答并记录实际用量 |
| 2 | 用户点「未解决，交给工作人员」。一级点「待核实问题」，确认后填复现步骤、发生时间、分类和影响范围并上报 | 二级队列出现工单。重复点提交时返回同一编号 |
| 3 | 二级领取工单，写内部备注，再要求补充。用户在原问题页面提交补充 | 内部备注只出现在授权工作区。工单暂停后恢复计时 |
| 4 | 二级提交解决方案，用户从原问题点击确认关闭 | 同一张工单关闭，管理员的审计可回到详情 |
| 5 | 一级另外代报 P1，二级领取后登记当前不可用时段，管理员批准 | 工单出现在待交接。退回队列后显示待分派，当前不可用的账号无法重新领取 |
| 6 | 管理员按产品发布虚拟知识，用户输入同义问法 | 检索范围限于所选产品。下架后的条目退出检索 |
| 7 | 管理员创建测试账号，设为同角色或异部门，验收后停用 | 列表与详情按范围过滤，停用后已登录会话失效 |

职业成长导航可以用「我收藏了一个岗位，怎么把它设成目标，再看还缺哪些能力？」验收。演示条目位于 knowledge/portal_products.json。

休假审批状态和生效时段分别记录。时限以自然分钟计算，P1 首响 30 分钟、处理 240 分钟，P2 分别 240、1440，P3 分别 480、2880。处理时间在等待员工补充和等待结案确认时暂停。以上目标作为试点规则 PILOT-1 写入工单，历史工单沿用创建时的目标。

## 内网或 VPN 部署

在企业指定的 Linux 主机上使用 Docker Compose。设置内网域名的 DNS 记录，并让试点设备信任 Caddy 内部证书颁发机构，或由企业管理员用公司证书替换 Caddyfile 中的内部证书配置。代理只绑定指定内网 IP 的 443 端口。PostgreSQL 和门户容器走内部网络。

将以下内容保存为项目根目录的 .env.enterprise，填入交付环境对应的值。数据库密码用足够长的随机值。

```dotenv
PORTAL_HOSTNAME=helpdesk.example.internal
PORTAL_BIND_IP=企业内网IP
PORTAL_DB_PASSWORD=随机数据库密码
PORTAL_KIMI_DAILY_CALLS=0
```

```bash
docker compose --env-file .env.enterprise -f compose.enterprise.yml config --quiet
docker compose --env-file .env.enterprise -f compose.enterprise.yml up -d --build
docker compose --env-file .env.enterprise -f compose.enterprise.yml exec portal python -m app.portal_bootstrap
```

启动时会执行 Alembic 迁移。初始化命令为四个角色生成临时凭据，首次登录须改密。新企业数据从独立库开始，可先用账号与部门页登记业务资产和真实使用者。升级已有库时，旧工单保留原编号和时间线，由原一级工作人员持有的未关闭工单回到二级待分派队列。正式试点由企业分配内网地址、安排实际使用者验收并保管备份。

### 开启公开知识 Kimi 回答

在 .env.enterprise 为 PORTAL_KIMI_DAILY_CALLS 填每日调用上限，设置 KIMI_API_KEY、KIMI_MODEL 和 Key 对应站点的 KIMI_BASE_URL，再重建门户容器。计数按 UTC 日期记录，包括请求失败的调用。自然语言在本地检索所选产品的已发布虚拟条目，Kimi 接收标准问题及对应片段。达到上限、缺少 Key 或模型请求失败时，页面显示匹配的虚拟手册摘录及章节引用。依据不足时由用户选择交给一级核实。

### 备份与恢复验收

先备份，恢复到单独的 cloudpilot_restore 数据库。确认恢复库中存在测试工单、对应时间线和待交接记录，再安排切换。以下是 Linux 主机命令，备份文件应存入企业备份目录，且按企业制度设定留存和访问权限。

```bash
umask 077
docker compose --env-file .env.enterprise -f compose.enterprise.yml exec -T db pg_dump -U cloudpilot -d cloudpilot -Fc > cloudpilot.dump
docker compose --env-file .env.enterprise -f compose.enterprise.yml exec -T db createdb -U cloudpilot cloudpilot_restore
docker compose --env-file .env.enterprise -f compose.enterprise.yml exec -T db pg_restore --exit-on-error -U cloudpilot -d cloudpilot_restore < cloudpilot.dump
docker compose --env-file .env.enterprise -f compose.enterprise.yml exec -T db psql -U cloudpilot -d cloudpilot_restore -c "SELECT (SELECT count(*) FROM tickets) AS tickets, (SELECT count(*) FROM timeline_events) AS events;"
```

恢复库启用前撤销历史会话，要求使用者重新登录。检查代理证书、数据库地址、账号和待办数量，再由试点负责人确认切换。门户正式部署使用 compose.enterprise.yml，原 Streamlit 和 Swagger 适用于独立演示环境。
