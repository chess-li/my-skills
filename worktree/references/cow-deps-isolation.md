# Worktree 依赖仓库与并发环境隔离参考

读取条件：多个 worktree 并发构建并修改共享本地依赖仓库（如 `~/.m2`），或为单个 worktree 拉起专属 `docker-compose` 测试栈时读取本文件。普通单 worktree 作业不读。

## 1. 独立依赖仓库（优先 APFS CoW 克隆）

多 worktree 同时执行 `mvn install` 等写共享本地仓库的操作会互相覆盖 SNAPSHOT 构件。建 worktree 后按文件系统能力隔离：

- **macOS（APFS）**：使用 Copy-on-Write 克隆基线仓库，毫秒级完成且几乎零额外磁盘空间：

  ```bash
  mkdir -p "<worktree>/.m2"
  cp -cR "$HOME/.m2/repository" "<worktree>/.m2/repository"
  ```

  随后在该 worktree 的测试/构建命令中显式指定 `-Dmaven.repo.local=<worktree>/.m2/repository`。
- **非 CoW 文件系统（Linux ext4 等）**：直接指定独立 `-Dmaven.repo.local=<worktree>/.m2/repository`（或结合硬链/只读基础层），避免覆盖宿主全局缓存。

## 2. 清理 worktree 时的联带回收

执行 worktree 移除（合回基线或丢弃）前，一并清理该 worktree 关联的隔离资源，避免长期占用内存与磁盘：

1. 若该 worktree 启动过专属多服务 compose 栈，先执行 `docker compose -p wt-<worktree名> down -v`；
2. 确认 `<worktree>/.m2` 等临时依赖副本随 worktree 目录一并移除，不留孤儿目录。
