# OCI A1 Provisioner

在 Windows 上为 OCI 租户已订阅的区域创建 Ampere A1 实例。每次任务固定一个区域和一个可用域，目标是一台 `VM.Standard.A1.Flex`，规格为 4 OCPU、24 GB 内存和 50 GB 引导卷。默认使用 Ubuntu 24.04 ARM64 标准镜像，并分配临时公网 IPv4。

明确无容量时按间隔重试，创建响应丢失时在原区域核对并使用同一重试令牌恢复。通过 OCI Notifications 报告创建结果，通过 `status` 查看本机保存的任务状态。

## 使用条件

- Windows、Python 3.11 和 Windows OpenSSH Client。加密的 SSH 私钥需要先载入 `ssh-agent`。
- `~/.oci/config` 中有可用的 OCI profile。该身份需要能查询区域订阅和相关隔离区资源、创建目标实例并使用通知主题。 [OCI SDK 配置文件](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/sdkconfig.htm)
- 租户已订阅目标区域。区域内已有可用的 VCN 和公网子网，子网通过 Internet Gateway 出网，安全列表只允许当前出口 IPv4 的单一 `/32` 访问 SSH。 [OCI 区域订阅](https://docs.oracle.com/en-us/iaas/Content/Identity/Tasks/managingregions.htm)
- 目标区域的根隔离区已有专用 OCI Notifications 主题，其中只有一个已确认的 `EMAIL` 订阅。 [OCI Notifications](https://docs.oracle.com/en-us/iaas/Content/Notification/Concepts/notificationoverview.htm)

## 安装和配置

~~~powershell
git clone https://github.com/ShawnSiao/oci-a1-provisioner.git
Set-Location -LiteralPath oci-a1-provisioner
python -m venv .venv
$ociPython = '.\.venv\Scripts\python.exe'
& $ociPython -m pip install -r requirements.txt
Copy-Item -LiteralPath .\config.example.json -Destination .\config.json
~~~

在本机的 `config.json` 中填写以下字段。模板以东京为例。OCI API 签名和 SSH 使用各自的密钥，密钥文件应存放在仓库目录之外。

- `oci_profile` 填本机 OCI 配置的 profile 名称，默认 `TOKYO`。`region` 填目标区域 ID，例如 `ap-osaka-1`，默认 `ap-tokyo-1`。
- `availability_domain` 可填 `AD-1`、不带租户前缀的可用域名或完整名称。区域只有一个可用域时可以留空。
- `vcn_name` 和 `subnet_name` 填目标区域内已有的网络名称。示例值 `tokyo-vcn`、`tokyo-public` 对应东京的默认配置。
- `ssh_public_key_file` 和 `ssh_private_key_file` 填一对本机 SSH 密钥的文件路径。JSON 路径可用正斜杠。
- `notification_topic_id` 填目标区域专用通知主题的 ID，`notification_email` 填该主题已确认订阅的邮箱地址。
- `image_type` 默认是 `standard`。需要 Ubuntu 24.04 Minimal ARM64 时可设为 `minimal`。

## 预检和运行

~~~powershell
& $ociPython -B -X utf8 oci_a1.py prepare
& $ociPython -B -X utf8 oci_a1.py status
~~~

`prepare` 通过只读 OCI 请求检查区域订阅、可用域、机型与镜像、网络、邮件订阅和目标区域内已有的同规格实例。预检把区域、可用域和 OCI profile 写入本机的 `.local`，也可用 `prepare --config <文件>` 指定配置文件。`status` 只读本机状态并显示保存的区域。

**`run` 会提交真实的 OCI 创建请求，所用资源可能产生费用。** 完成预检后，在 PowerShell 中启动。

~~~powershell
& $ociPython -B -X utf8 oci_a1.py run
~~~

`run` 使用预检保存的区域、可用域和 OCI profile，在前台提交创建请求。配置文件中的改动在新任务预检时读取。明确无容量时通常间隔 3～5 分钟再尝试。东京任务在北京时间 03:00 至 04:00 之间、等待结束时间仍在该时段内时，使用 2～3 分钟的间隔。收到 HTTP 429 时至少等待 2 分钟，并遵循 OCI 给出的更长 `Retry-After`。

## 恢复和通知

- 用 `Ctrl+C` 停止前台任务。重启电脑后可用原目录的 `run` 恢复。保留 `.local` 中的任务状态和令牌，尤其是创建结果尚不明确时。
- 同规格 A1 实例检查覆盖目标区域内当前身份可见的隔离区。本机进程锁保护单个脚本目录。开始另一个区域的任务前，先确认原请求结果，再到独立检出目录预检。
- 创建结果不明时，先在原区域依任务标记查找实例。查找成功但尚未发现实例时，使用原参数和原令牌重试。令牌失效或达到恢复上限时暂停。 [OCI 重试令牌](https://docs.oracle.com/en-us/iaas/Content/API/Concepts/usingapi.htm#RetryToken)
- 请求受理后跟踪该实例。实例在首次运行前终止时，只有核实创建工作请求属于已识别的配置阶段错误、关联引导卷均已终止，才会发起新的创建尝试。
- 首次观察到 `RUNNING` 时提交成功邮件，随后验证实例规格、引导卷、网络和 SSH。用 `status` 查看检查结果。SSH 验证使用 `.local/known_hosts` 记录首次连接的主机密钥。
- 结果邮件可包含请求受理后的容量快照。邮件提交状态表示 OCI 已接收通知请求，投递结果以收件箱为准。明确无容量的尝试仅记入程序输出。 [OCI 容量报告](https://docs.oracle.com/en-us/iaas/tools/oci-cli/latest/oci_cli_docs/cmdref/compute/compute-capacity-report/create.html)

## 离线测试

~~~powershell
& $ociPython -B -X utf8 -m unittest
~~~

测试使用模拟 OCI 客户端和临时状态目录，覆盖区域与可用域选择、创建响应超时、重试令牌复用、重复创建保护、网络预检和邮件订阅。

## 许可证

[MIT](LICENSE)
