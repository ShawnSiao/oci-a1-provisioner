# 交给 Agent 操作 OCI A1

Agent 与手动操作使用同一个 `oci-a1`。执行机器需要已有 OCI API profile。用户可登录 OCI 控制台，由 Agent 读取有关账号和资源的信息。

## 收集输入

1. 运行 `oci-a1 inspect --profile DEFAULT --json`。核对输出中的 OCI 账号、主区域、已订阅区域、子网和实例。
2. 确定目标。建机需要规格、公钥文件、可信 SSH 来源以及免费额度依据。缺省规格为 2C12G。缩配需要实例 OCID，缺省目标为 2C12G。
3. 对 CLI 缺少的信息，可询问用户或读取其已登录的控制台。只引用字段、路径和核对结果。OCI 签名私钥、SSH 私钥和登录验证码由用户保留。

## 生成计划和执行

- 只查询库存时使用 `oci-a1 capacity --region REGION --json`。持续轮询需要 `--watch`。
- 建机使用 `oci-a1 prepare ... --json`。缩配使用 `oci-a1 resize --instance-id INSTANCE_OCID ... --json`。
- 把任务编号、账号、目标区域、规格、网络变动和重启影响交给用户核对。取得该任务的明确执行授权后，使用 `oci-a1 run --task-id TASK_ID --json`。仅在同一任务授权包含等待库存时加 `--watch`。
- 读取 `status`、`task_id`、`missing_fields`、`checks`、`result`、`paths`。用 `status --task-id TASK_ID --json` 获取后续状态。一条输出代表一个状态，持续轮询使用逐行 JSON。paths.attempts 指向按北京时间追加的执行记录。
- `needs_input` 和 `billing_blocked` 需要完成缺项核对再继续。保持原任务编号续跑。同规格实例和计量空档都纳入额度判断，缺少证据时保留预检。

建机和缩配的命令、可选参数及额度依据格式见 [README](README.md)。
