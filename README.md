# OCI A1 Provisioner

oci-a1 是运行在 Windows、macOS 和 Linux 上的 OCI Ampere A1 命令行工具。它可以监控库存、创建实例，或对已有实例原地缩配。手动操作和 Agent 共用同一套命令。

## 安装

需要 Python 3.11 或更高版本，以及本机 ~/.oci/config 中可用的 OCI API profile。建机用本机 SSH 公钥。私钥仅用于可选的本机 SSH 验证。 [OCI SDK 配置文件](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm)

~~~sh
git clone https://github.com/ShawnSiao/oci-a1-provisioner.git
cd oci-a1-provisioner
python -m venv .venv
~~~

在 Windows PowerShell 中激活虚拟环境并安装。

~~~powershell
.\.venv\Scripts\Activate.ps1
python -m pip install .
~~~

在 macOS 和 Linux 上使用以下命令。

~~~sh
source .venv/bin/activate
python -m pip install .
~~~

## 预检

~~~sh
oci-a1 inspect --profile DEFAULT --json
~~~

预检返回主区域、可用子网、已有 A1、可读取的用量和缺项。信息可由用户提供，也可由 Agent 通过这个命令或已登录的 OCI 控制台核对。选择区域时使用完整 ID，例如 ap-tokyo-1。省略区域时使用租户主区域。

常用配置可保存在本地 JSON 文件中，由 --config 读取。参数优先于配置中的同名字段。参考 [配置示例](config.example.json) 和 [Agent 指南](AGENT_GUIDE.md)。

## 库存

~~~sh
oci-a1 capacity --profile DEFAULT --region ap-tokyo-1 --watch
oci-a1 capacity --profile DEFAULT --region ap-tokyo-1 --size 2c12g --size 4c24g --json
oci-a1 summary --region ap-tokyo-1 --since 2026-01-01
~~~

capacity 默认单次查询所选区域的各可用域，规格默认为 2C12G 和 4C24G。--watch 持续轮询，按 Ctrl+C 退出。结果写入本地 CSV，并生成北京时间的 Markdown 摘要。摘要列出见货时刻、规格、可用域和查询失败。容量报告反映采样时点。 [OCI 容量报告](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report/create.html)

## 创建和缩配

~~~sh
oci-a1 prepare --profile DEFAULT --ssh-public-key ~/.ssh/id_ed25519.pub --ssh-source 192.0.2.14/32
oci-a1 status --task-id TASK_ID --json
oci-a1 run --task-id TASK_ID --billing-evidence ./billing-evidence.json --watch
~~~

将示例 SSH 来源替换成获准登录的真实 IPv4 /32。建机默认 2C12G，可用 --size 4c24g 或其他有效的 A1 规格覆盖。使用 OCI 提供的 Ubuntu 24.04 ARM64 平台镜像、50 GB 启动盘和临时公网 IPv4。已有单一合适子网时复用。需要建立网络时，预检展示专用 VCN、公网子网、互联网网关和 SSH 来源。--subnet-id 可用于选定已有子网。

prepare 保存计划和任务编号。核对计划后，run 才能创建网络和实例。省略 --watch 执行一轮，下一轮可用同一任务编号继续。请求结果不确定时先在同一区域核对同一任务，复用原请求令牌。已有同规格实例计入额度。OCI Notifications 可选，配置专用主题和已确认邮箱即可。本地状态始终可查看。

~~~sh
oci-a1 resize --profile DEFAULT --region ap-tokyo-1 --instance-id INSTANCE_OCID --size 2c12g
oci-a1 run --task-id RESIZE_TASK_ID --watch
~~~

resize 预检已有 4 OCPU A1 的实例 OCID、区域和目标规格，默认目标为 2C12G。确认后使用 run 提交原地缩配。运行中的实例可能重启。成功时会核对实例以目标规格回到 RUNNING。 [OCI 原地变配](https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/resizinginstances.htm)

## 免费额度检查

建机仅在租户主区域放行。默认使用 Free 档额度 1,500 OCPU 小时和 9,000 GB 小时。确认账号为 PAYG 后，可在预检指定 --billing-tier payg，使用 3,000 OCPU 小时和 18,000 GB 小时的共享额度。主区域的启动卷和块卷合计按 200 GB 核对。 [OCI 免费资源](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm) · [Oracle PAYG 价目表](https://www.oracle.com/cloud/price-list/)

用量数据可能延迟 48 小时。用量依据可以提供本月至 as_of 的完整保守上界，或提供已记录用量和当前资源清单尚未覆盖的用量上界。后一种情况包括账单空档内已删除的资源或此前配置更高的实例。依据可由用户核对，也可由 Agent 从已登录的控制台读取。示例文件如下。

~~~json
{
  "kind": "unmetered_extra",
  "as_of": "2026-01-15T00:00:00Z",
  "ocpu_hours": 0,
  "gb_hours": 0
}
~~~

执行前把时间和数量替换为现有证据。使用 month_upper_bound 时，两项数值代表自 UTC 月初至 as_of 的全部用量上界。核对已确认没有额外未入账用量时，也可使用 --confirm-no-extra-lag-usage 生成零值依据。工具还会核对可见的账号资源、用量和按月底及 31 天估算的占用。清单读不全或预计超过额度时，任务暂停在提交前。依据过期后可为同一任务提供新文件。 [OCI 用量数据延迟](https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/costanalysisoverview.htm)

## 状态和兼容

默认数据目录为 ~/.oci-a1，也可用 --data-dir 或 OCI_A1_HOME 指定。状态包含容量采样、计划、执行进度和恢复所需的请求令牌。每轮执行和重试都会追加到任务目录里的 attempts.jsonl，含北京时间、结果，以及可读取的失败原因。status 会给出日志路径。保留状态目录可续跑已有任务。

旧版 oci_a1.py 仍支持已准备的任务和东京的 capacity --watch --resize-state ... --resize-instance-id ...。它沿用原有本地目录、启动参数和状态。新任务使用 oci-a1 入口和免费额度检查。

## 测试

~~~sh
python -m unittest discover
~~~

离线测试使用模拟 OCI 客户端和临时状态目录。GitHub Actions 在 Windows、macOS 和 Linux 上执行安装及测试。

[MIT 许可证](LICENSE)
