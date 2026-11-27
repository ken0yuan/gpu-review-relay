# GPU Relay 使用说明

## 1. 连接服务器

用将来运行计划任务的 Windows 账号打开 PowerShell。以下示例使用当前服务器的 SSH 别名 `y00981897-npu-support-test`。首次先运行 `ssh y00981897-npu-support-test`，核对主机指纹，登录后输入 `exit` 回到 Windows。

```powershell
cd D:\workspace\gpu-review-relay

# 免密码（已配置 SSH 密钥）
python relay.py --ssh-host y00981897-npu-support-test --remote-skill-root /home/workspace-ycy/SKILLS

# 有密码（直连服务器）
python -m pip install paramiko  # 首次使用密码模式时安装一次
python relay.py --ssh-host y00981897-npu-support-test --remote-skill-root /home/workspace-ycy/SKILLS --password
```

两种方式选一种。有密码时，在 `SSH password:` 提示处输入服务器密码。执行 `relay.py` 会实际处理一轮 GPU 请求。

## 2. 设置 Windows 无窗口定时任务

1. 在刚才的 PowerShell 运行 `(Get-Command pythonw.exe).Source`，记下完整路径，例如 `D:\anaconda\pythonw.exe`。**使用同一 Python 环境的 `pythonw.exe` 就能无窗口运行。**
2. 打开 **任务计划程序 → 创建任务**。名称填 `AI_LOOP-GPU-Review-Relay`，账号选刚才连接服务器的 Windows 账号。需要注销后也能运行时，选 **不管用户是否登录都要运行**，保存时按提示输入 Windows 账号密码。
3. 在 **触发器 → 新建** 中选 **每天**，勾选 **重复任务间隔**，设为 **5 分钟**，持续 **1 天**。
4. 在 **操作 → 新建 → 启动程序** 中填写下表，然后保存。

| 字段 | 填写内容 |
| --- | --- |
| 程序或脚本 | 第 1 步得到的 `pythonw.exe` 完整路径 |
| 起始于 | `D:\workspace\gpu-review-relay` |
| 添加参数（免密码） | `relay.py --ssh-host y00981897-npu-support-test --remote-skill-root /home/workspace-ycy/SKILLS` |
| 添加参数（有密码） | `relay.py --ssh-host y00981897-npu-support-test --remote-skill-root /home/workspace-ycy/SKILLS --password-env AI_LOOP_SSH_PASSWORD` |

**有密码的定时任务**：先在 Windows 搜索 **编辑账户的环境变量**，为任务账号新建用户变量 `AI_LOOP_SSH_PASSWORD`，值填服务器密码。该值以明文保存在用户配置中。上表的“添加参数”只选对应的一行。

保存后可右键任务选 **运行**，再查看 `D:\workspace\gpu-review-relay\relay.log`。
