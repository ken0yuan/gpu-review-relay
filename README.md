# GPU Relay 使用说明

## 1. 连接服务器

用将来运行计划任务的 Windows 账号打开 PowerShell。将下面的目录、SSH 别名和远端 Skill 路径换成自己的值。首次连接时核对主机指纹，登录后输入 `exit` 回到 Windows。

```powershell
Set-Location 'C:\path\to\gpu-review-relay'
$remoteHost = 'your-ssh-alias'
$remoteSkillRoot = '/path/to/SKILLS'
ssh $remoteHost

# 已配置 SSH 密钥
python relay.py --ssh-host $remoteHost --remote-skill-root $remoteSkillRoot --ssh-mode pipe

# 使用服务器密码
python -m pip install paramiko
python relay.py --ssh-host $remoteHost --remote-skill-root $remoteSkillRoot --ssh-mode pipe --password
```

两种方式选一种。使用密码时，在 `SSH password:` 提示处输入密码。执行 `relay.py` 会实际处理一轮 GPU 请求。

`--ssh-mode pipe` 适用于支持无 PTY 命令的服务器。要求交互终端的入口用 `--ssh-mode pty`。`auto` 可以从本地 `relay.local.json` 的 `pipe_hosts` 读取应使用 pipe 的 SSH 别名或地址，其他服务器使用 PTY。该文件由 Git 忽略。

```json
{
  "pipe_hosts": ["your-ssh-alias"],
  "github_repo": "your-org/your-gpu-workflows"
}
```

将 `github_repo` 填为你有权限运行 GPU 工作流的 GitHub 仓库，并用 `gh auth login` 登录。单独执行 GPU 发布脚本时也可以通过 `AI_LOOP_GPU_REPO` 指定仓库。

## 2. 设置 Windows 无窗口定时任务

1. 在 PowerShell 运行 `(Get-Command pythonw.exe).Source`，记下实际完整路径。使用同一 Python 环境的 `pythonw.exe` 启动无窗口任务。
2. 打开 **任务计划程序 → 创建任务**。名称填 `AI_LOOP-GPU-Review-Relay`，账号选择刚才连接服务器的 Windows 账号。需要在注销时运行的话，选择 **不管用户是否登录都要运行**。
3. 在 **触发器 → 新建** 中选 **每天**，勾选 **重复任务间隔**，设为 **5 分钟**，持续 **1 天**。
4. 在 **操作 → 新建 → 启动程序** 中填写下表，把示例值替换成自己的值，然后保存。

| 字段 | 填写内容 |
| --- | --- |
| 程序或脚本 | 第 1 步得到的 `pythonw.exe` 完整路径 |
| 起始于 | 自己的 `gpu-review-relay` 目录 |
| 添加参数（密钥） | `relay.py --ssh-host your-ssh-alias --remote-skill-root /path/to/SKILLS --ssh-mode pipe` |
| 添加参数（密码） | `relay.py --ssh-host your-ssh-alias --remote-skill-root /path/to/SKILLS --ssh-mode pipe --password-env AI_LOOP_SSH_PASSWORD` |

密码模式从任务账号的 `AI_LOOP_SSH_PASSWORD` 用户环境变量读取密码。该值以明文保存在此账号的环境配置中。

保存后可在任务计划程序选择 **运行**，再查看仓库目录下的 `relay.log`。
