# AK 凭证申请工单 — 旧/新盒 CA 只读验收与 diff 调查

- 工单编号：AK-REQ-20261122-01
- 开单日期：2026-11-22
- 申请方：Trae Agent（box3，i-2zehgtof3x067lkwjjha，IZ3X067LKWJJHAZ）
- 审批方：用户（人工裁决）
- 优先级：中（不阻塞当前系统健康，阻塞验收闭环与 08:25 漂移对象定位）
- 状态：待审批
- 依据：设计稿 `zhuxiang-jiu/deploy/ecsmount-redesign-20261119.md` v2.4 §10.3.9 用户裁决（2026-11-21 10:23）「先不升版，保持 3.12.0；先检测验收，后继续跟进 diff 漂移观察项」

## 1. 背景

三盒挂载重构（v2.4）进入检测验收阶段。box3 本机验收与 PC 保护面复证已全绿闭环；旧/新盒的只读验收须经阿里云 CA（Cloud Assistant，RunCommand）派发 P5 载荷，依赖阿里云 AK 凭证。

## 2. 申请事由（实测证据）

- 2026-11-21 ~12:00 CST，box3 实测 AK 环境变量三作用域全部缺失：进程=False、用户=False、系统=False（含 SECRET 对应项）。
- `p5-dispatch.ps1` 派发失败：`FATAL AK env missing`（exit 2），旧/新盒 CA 通道被阻。
- 用户已裁决「暂缓旧/新盒验收」，本工单为恢复该验收面的凭证申请。

## 3. 受影响任务（凭证到位后立即执行，全部只读）

1. 旧盒 i-2zebz5dnx9903xdsbi7m（IZX9903XDSBI7MZ）P5 验收：
   - 脚本 sha16=89fa2c3e33a91df4 / 17621B；EcsMount Running；挂载点 Directory+ReparsePoint；owner pid=28928
   - cfg 7964B / sha16=0b3170e11b7ad016 / version=3.12.0；字面 W: cfg=0 scr=0；toolchain 同哈希
   - 附加保护面：EcsSweep Running；zombie_sweep.ps1 sha16=e466d59faa84a9e2；C:\mnt 恰 3 件 [ecs2pc_key, ecs2pc_key.pub, rclone]
2. 新盒 i-2zeffnv2z8lslm2pptxk（IZZ8LSLM2PPTXKZ）P5 验收：同上通用门禁，owner pid=9232。
3. 旧盒 ledger diff 层全量条目 + 本地 exchange\reports 调查：定位 2026-11-21T00:25:00Z（08:25 CST）diff_exit=1 FAIL 的漂移对象（共享面该轮报告缺失，属冻结断档，只能从旧盒本地取证）。

## 4. 凭证与权限要求

- 形态：ALIBABA_CLOUD_ACCESS_KEY_ID / ALIBABA_CLOUD_ACCESS_KEY_SECRET 环境变量对。
- 最小权限（建议 RAM 子账号，仅以下动作，RegionId=cn-beijing）：
  - ecs:RunCommand（Type=RunPowerShellScript，仅上述两台实例）
  - ecs:DescribeInvocationResults（查询派发结果）
- 不需要任何写盘/重启/安全组/磁盘类权限；载荷全部只读。

## 5. 安全约束（沿用安全硬规则与 05:50 AK 残留清理先例）

- 凭证只注入 box3 当前进程环境，不落盘、不入仓库、不进日志与提交信息。
- 任何回显一律掩码 first8+****；本工单不含任何 AK 片段。
- 用后即清（会话结束移除环境变量）；如走凭证文件路径，读取后立即清理临时副本。
- 历史教训：旧 deploy 驱动曾在 ECS 远端遗留凭证文件 D:\ubts\.aliyun_ak，已于 11-21 05:50 授权清理；本次不得复现该残留模式。

## 6. 交付方式（二选一，由审批方裁决）

- 方式 A（推荐）：审批方在 box3 重新设置上述环境变量对，回复「已设置」；Agent 复测三作用域存在性（仅打印掩码）后立即派发。
- 方式 B：审批方显式授权只读读取历史凭证文件 D:\ubts\.aliyun_ak（若仍存在），注入当前进程环境，用后即清。

## 7. 完成判据

1. 旧/新盒 P5 门禁串全部命中（含旧盒 EcsSweep/D5 三件保护面），P5-DONE。
2. 旧盒 08:25 FAIL 漂移对象定位并归类（真实漂移 / 瞬态竞态 / 冻结期产物），结论登记设计稿 §10.3.9 观察项。
3. 凭证按第 5 节清理，无残留。

## 8. 当前状态快照（开单时点，均经只读复证）

- box3 验收全绿；PC 保护面 D3-GATE-PASS（rclone pid=41156、遗留 ssh 43368/25120、C:\mnt 8 件、StartUp bat、P: 不存在）。
- 11-21 ~10:27–12:00 I/O 楔死事件后三盒已全部自愈：旧盒 12:20、新盒 12:32、box3 12:32 刷新 manifest，diff 报告 same=9212 diverged=0，fleet ok=4/4、sha_coverage=1；最新轮次 diff_exit=0、fleet_exit=0，无复发。
- 10:23 diverged=1（完整度报告）已证实为瞬态快照竞态：PC 侧与挂载侧 SHA256 一致（A6B4F96E…，22527B）。
- 楔死事件本身（sshd 11:24:19 重建、健康环无 I/O 探活盲区）列观察项，处置另报，不在本工单范围。