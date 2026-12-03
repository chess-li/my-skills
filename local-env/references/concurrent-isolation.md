# 多 Agent 并发测试与多服务隔离参考

读取条件：同一项目存在多 Agent / 多 worktree 并发测试，或单个功能验证需要同时启动多个服务（含 `docker-compose`）时读取本文件。单服务单会话任务不读。

## 1. 多服务并发隔离三档

按改动面选择最小隔离成本，不默认全量复制整套服务栈：

1. **L1/L2 边界替身（日常单测主力）**：只启动被测的 1 个服务，上下游 N-1 个服务通过 HTTP/RPC 契约 Stub 隔离；不拉起 `docker-compose`，单测秒级完成且天然无限并发。
2. **模式 A：共享中间件 + 逻辑隔离 + 独占被测服务（跨服务联调推荐）**：本机只运行 1 套共享中间件（DB / Redis / 注册中心 / MQ）；各 worktree 用独立数据库 Schema、Redis Key 前缀或注册中心 namespace/group 隔离状态；未改动的服务共享基线实例，仅本 worktree 改动的服务用动态端口启动。
3. **模式 B：按链路裁剪的独立 `docker-compose`（高隔离 / L3 验收）**：改动公共契约或中间件配置时使用，须同时满足第 2 节四条硬规则。

## 2. 多服务 `docker-compose` 并发四条硬规则

1. **容器内固定端口，宿主机零固定端口**：用 `COMPOSE_PROJECT_NAME=wt-<worktree名>` 隔离网络与数据卷；容器间走内部服务名和固定端口互调，禁止写死 `container_name` 与宿主机固定端口；仅测试入口映射 `0:<容器端口>`，由测试脚本通过 `docker compose -p wt-<worktree名> port <服务> <端口>` 读取实际地址。
2. **健康检查替代 `sleep`**：配置 `healthcheck` 与 `depends_on: condition: service_healthy`，统一使用 `docker compose -p wt-<worktree名> --profile <链路> up -d --wait`，禁止靠 `sleep` 盲等启动。
3. **测试态服务轻量化**：为容器设置 `mem_limit` / `cpus`；Java/Spring 测试 profile 注入 `JAVA_TOOL_OPTIONS="-XX:TieredStopAtLevel=1 -Xmx512m"` 与 `SPRING_MAIN_LAZY_INITIALIZATION=true`，压低启动耗时与内存占用。
4. **按链路 `--profile` 启动 + 退出自动回收**：按业务链路拆分 `profiles`，只拉起当前验证所需的最小服务闭环；通过 `trap` 在测试退出（成功、失败或中断）时自动执行 `docker compose -p wt-<worktree名> down -v`，不留僵尸容器。

## 3. `.local-env/test` 并发槽位与动态降档

多 worktree 同时执行全量构建/重型测试会触发 CPU/内存颠簸与时间窗口测试雪崩。`.local-env/test` 可接入本 skill 目录的 `scripts/test_slot_gate.py`：

```bash
python3 "<local-env skill 目录>/scripts/test_slot_gate.py" \
  --lock-dir "/tmp/local-env-test-slots/<项目名>" \
  --slots 2 \
  --label "$(basename "$PWD")" \
  -- "$@"
```

- **快测直通**：携带定向单测参数（如 `-Dtest=` / `-Dit.test=`）或显式 `--fast` 时跳过排队直接执行。
- **重测限流与动态降档**：获取槽位后，脚本向子进程注入 `TEST_SLOT_INDEX`、`TEST_ACTIVE_SLOTS` 与 `TEST_SLOT_MAX`（均为启动时快照，后启槽位不会反向通知先启槽位）。高负载或时间窗口敏感项目建议直接按 `TEST_SLOT_MAX` 保守配置基线并行度（如 Maven 追加 `-DforkCount=1`、限制 JVM 堆上限）；常规项目也可在 `TEST_ACTIVE_SLOTS >= 2` 时降档。
- **零陈旧锁死锁与进程组回收**：基于内核级 `flock` 文件锁，持有者意外崩溃（含 `SIGKILL`）时由操作系统立即释放槽位；收到 `SIGINT`/`SIGTERM` 时先终止整个子进程组再释放槽位，不留孤儿 JVM。
