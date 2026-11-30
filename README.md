# OCI 东京 A1 自动创建工具

在 Windows 上为 OCI 东京区域创建一台 `VM.Standard.A1.Flex` 实例。目标规格是 4 OCPU、24 GB 内存、50 GB 引导卷，默认使用 Ubuntu 24.04 ARM64 标准镜像并分配临时公网 IPv4。

工具保存 OCI 重试令牌和任务状态。请求超时后，先查找该任务的实例，再用原令牌和原参数恢复请求。确认实例开始运行后，停止提交创建请求，并通过 OCI Notifications 报告结果。

## 使用条件

- Windows、Python 3.11 和 Windows OpenSSH Client。加密的 SSH 私钥需要先载入 `ssh-agent`。
- `~/.oci/config` 中的 `TOKYO` profile，`region` 为 `ap-tokyo-1`。该身份需要能读取相关隔离区的资源、创建目标实例，并使用指定的通知主题。 [OCI SDK 配置文件](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm)
- 东京区域已有唯一的 `tokyo-vcn` 和其下的 `tokyo-public` 公网子网。子网应有经启用的 Internet Gateway 出网的默认路由，安全列表中的 SSH 来源应是当前出口 IPv4 的单一 `/32`。工具复用网络，预检读取现有规则。
- 东京根隔离区已有专用 OCI Notifications 主题，其中只有一个已确认的 `EMAIL` 订阅。后续将用它接收创建结果。 [OCI Notifications](https://docs.oracle.com/en-us/iaas/Content/Notification/Concepts/notificationoverview.htm)

## 安装和配置

~~~powershell
git clone https://github.com/ShawnSiao/oci-tokyo-a1.git
Set-Location -LiteralPath oci-tokyo-a1
python -m venv .venv
$ociPython = '.\.venv\Scripts\python.exe'
& $ociPython -m pip install -r requirements.txt
Copy-Item -LiteralPath .\config.example.json -Destination .\config.json
~~~

在本机的 `config.json` 中填写以下字段。OCI API 签名和 SSH 使用各自的密钥，密钥文件应存放在仓库目录之外。

- `ssh_public_key_file` 和 `ssh_private_key_file` 填一对本机 SSH 密钥的文件路径。JSON 路径可用正斜杠。
- `notification_topic_id` 填专用通知主题的 ID，`notification_email` 填已确认订阅的邮箱地址。
- `image_type` 默认是 `standard`。需要 Ubuntu 24.04 Minimal ARM64 时可设为 `minimal`。

## 预检和运行

~~~powershell
& $ociPython -B -X utf8 oci_a1.py prepare
& $ociPython -B -X utf8 oci_a1.py status
~~~

`prepare` 通过只读 OCI 请求检查区域、镜像、网络、已有同规格实例和邮件订阅，并在 `.local` 保存任务状态。`status` 只读本机状态。

**`run` 会提交真实的 OCI 创建请求，所用资源可能产生费用。** 完成预检后，在 PowerShell 中启动。

~~~powershell
& $ociPython -B -X utf8 oci_a1.py run
~~~

程序在前台执行。明确无容量时，通常间隔 3～5 分钟再尝试。北京时间 03:00 至 04:00 中能在同一时段结束的等待缩短为 2～3 分钟。收到 HTTP 429 时至少等待 2 分钟，并遵循 OCI 给出的更长 `Retry-After`。

## 恢复和通知

- 用 `Ctrl+C` 停止前台任务。重启电脑后可用原目录的 `run` 恢复。保留 `.local` 中的任务状态和令牌，尤其是创建结果尚不明确时。
- 同规格 A1 实例检查覆盖当前身份可见的隔离区，本机进程锁保护同一任务目录。运行期间应由这一个工具进程管理创建。
- OCI 已受理请求时先检查已创建的实例。只有确认实例终止、创建工作请求显示已识别的配置阶段错误、关联引导卷均终止后，才会新发创建请求。请求或启动结果不明时优先核对资源，令牌临近过期且结果仍不明时暂停。 [OCI 重试令牌](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/usingapi.htm#RetryToken)
- 实例进入 `RUNNING` 时提交成功邮件，任务结束后可用 `status` 查看 SSH 验证结果。已受理后终止或因错误暂停时提交相应邮件。明确无容量的尝试仅记入程序输出。
- 创建结果邮件可包含请求受理后的容量快照。容量报告反映查询时的可用数量。 [OCI 容量报告](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report/create.html)
- 首次 SSH 验证使用 `.local/known_hosts`。实例公网地址、引导卷和子网就绪后，工具用配置的 SSH 密钥执行一次登录检查。

## 离线测试

~~~powershell
& $ociPython -B -X utf8 -m unittest
~~~

测试使用模拟 OCI 客户端和临时状态目录，覆盖创建响应超时、重试令牌复用、重复创建保护、网络预检和邮件订阅。

## 许可证

[MIT](LICENSE)
