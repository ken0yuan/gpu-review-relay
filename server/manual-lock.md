# AI_LOOP 共享工作区锁

AI_LOOP 的分发包包含 `SKILL.md` 和 `scripts/workspace_lock.py`。不需要给 Claude 或其他 agent 安装账号级钩子。

本仓库中的 [入口补丁](skill-entry/skill-entry.patch) 对应 AI_LOOP 的 `SKILL.md`，将 [workspace_lock.py](skill-entry/scripts/workspace_lock.py) 放入同一 skill 的 `scripts/`。已经包含这两处修改的 skill 可以直接分发。脚本按自己的位置找到 `data/.pr-review-cycle.lock`，运行环境为 Linux 和 Python 3。

主控进入共享工作区前执行 `python3 -B scripts/workspace_lock.py enter`，保存返回的任务票据；结束本次工作或准备等待外部结果时，在使用该工作区的子任务结束后执行 `python3 -B scripts/workspace_lock.py leave <票据>`。定时或回传入口已经持锁时返回 `inherited`，由外层释放锁。

宿主能提供稳定的任务进程 PID 且支持 pidfd 时，可传 `--owner-pid <PID>`，进程退出时自动释放。其他情况下，任务异常中断后由恢复者确认原任务已停止，再用保存的票据释放。直接运行工作区命令的自定义调用方也需要遵守同一把锁。
