# OpenCode 操作手册（worktree）

用 OpenCode 时读本文；其他 harness 有各自 reference 时读各自的。

- **建 worktree**：用 `worktree_create`，名称 = 任务短名 kebab-case。
- **迁入会话**：会话开在主 checkout 时，用 `session.move` 把当前会话迁入 worktree 目录。
