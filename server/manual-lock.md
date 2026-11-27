# AI_LOOP 手动入口共锁

服务器需要 Linux、可读的 /proc、Python 3.9+（支持 pidfd_open），以及支持 UserPromptSubmit、PreToolUse 和 onFailure 的 Claude Code。本机验收版本为 Claude Code 2.1.301。

将本目录放在服务器的稳定位置后，为运行 AI_LOOP 的每个 Claude Code 账号安装一次。在本目录执行：

```bash
python3 ai_loop_lock.py --root /home/workspace-ycy/SKILLS/AI_LOOP --install "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/settings.json"
```

安装命令把两个 hook 合并进所选账号的设置，保留已有配置。它记录脚本和 skill 根目录的绝对路径。安装后重新打开 Claude Code，并在 `/hooks` 中确认这两个钩子已启用。部署时确认组织的受管设置允许账号级 hook。

- 在普通会话输入 `/ai-loop` 时，UserPromptSubmit 钩子先尝试获取 `data/.pr-review-cycle.lock`；模型通过 Skill 工具发起调用时由 PreToolUse 做同一检查。单独打开 Claude 或输入无关提示不会取锁。
- 锁忙时，手动调用立即显示占用信息，释放后重新发起即可。GPU 回传继续沿用 relay 的持久队列。
- 定时、回传或手动包装入口已持有同一把排他锁时，钩子核对内核的锁记录，复用该入口的持锁期。
- 普通交互会话首次成功进入 AI_LOOP 后，锁一直持有到这个 Claude 进程退出，涵盖后续交互和该进程内的子任务。完成后用 `/exit` 释放给其他任务。进程被终止也会释放；无需删除锁文件。

这个钩子保护按上述设置启动的 Claude Code 入口。独立执行的适配脚本仍应通过同一把锁运行。
