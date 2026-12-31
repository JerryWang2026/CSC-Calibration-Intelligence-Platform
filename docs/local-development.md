# 本地开发环境

## 安装方式与范围

使用 PostgreSQL 17.12 官方源码，下载后核对固定的 SHA-256，再编译安装到当前工作树的 `.local/postgresql`，不修改全局 PATH 或其他项目数据库。

此方案是针对当前 Apple Silicon Mac 的本地环境：现有 Homebrew 不识别 macOS 27 的瓶装包，且更新遇到 Git 锁与网络错误。经用户确认，改用源码安装；没有删除 Homebrew 锁文件。

构建使用现有 Xcode Command Line Tools，以及 `/opt/homebrew/opt` 中的 `openssl@3`、`readline`、`icu4c@78`。缺少依赖时脚本明确报错，不自动修改全局工具。构建日志保存在 `.local/build/postgresql-build.log`。

Node.js、npm、Python 和 uv 已存在；尚未确定应用技术栈，因此不创建前后端工程或安装应用依赖。本地数据库环境不代表业务功能已实现。

## 首次配置

在本工作树根目录执行：

```bash
bash scripts/install-postgres.sh
bash scripts/db.sh setup
```

`setup` 初始化独立数据库集群、启动服务并创建空的项目数据库；不会创建业务表或推断样本字段。正常完成后可重复执行，不会重建现有数据库。

| 项目 | 配置 |
| --- | --- |
| 本机地址 | `127.0.0.1` |
| 端口 | `55432`，与常见的 `5432` 分开 |
| 数据库 | `csc_calibration` |
| 应用账户 | `csc_app`，不是超级用户，不能创建数据库或角色 |
| 管理账户 | `csc_admin`，仅供本地初始化与管理 |
| 编码、时区 | UTF-8、UTC；业务提醒时区仍待确认 |
| 数据目录 | `.local/postgresql/data` |
| 服务日志 | `.local/postgresql/server.log` |

服务仅监听 IPv4 回环地址，不接受局域网访问，也不创建 Unix socket。使用 SCRAM 密码认证；本方案仅用于本机开发，不是生产部署或正式用户授权方案。

## 凭据

首次配置自动生成两份独立的随机密码：

- 应用连接信息写入 `.env`。
- 管理员认证信息写入 `.local/postgresql/admin.pgpass`。

这两个文件默认仅当前系统用户可读写，并被 Git 忽略。不要提交、截图或分享它们。`.env.example` 只有字段示例，不含真实凭据；不要用其占位密码覆盖生成的 `.env`。

本地 `.env` 是受信任的 shell 配置，由管理脚本加载；不要使用他人提供的未知内容。已有数据库的密码不会因修改 `.env` 而自动更新。端口和身份配置需与已初始化集群保持一致，不应直接修改。

## 常用操作

```bash
bash scripts/db.sh status
bash scripts/db.sh psql
bash scripts/db.sh stop
bash scripts/db.sh start
```

`psql` 以应用账户连接，输入 `\q` 退出。检查状态和启动时均验证实际数据库连接，而不只检查进程或端口。

服务由 `pg_ctl` 管理；不注册 Homebrew 服务或开机自启动。Mac 重启后，在当前工作树运行 `start`。启动失败时检查服务日志；不要启动另一个集群去占用相同端口。

## 数据生命周期

`.env`、数据库和构建文件都只存在于这个工作树中，不随 Git 同步到其他会话。

**归档或删除此工作树可能移除全部本地数据库与凭据。** 保存真实或重要数据前应先确认保留政策；操作工作树生命周期前，使用 PostgreSQL `pg_dump` 备份到工作树之外，并验证恢复。当前不配置自动删除、备份或保留期限。

正式业务表、迁移、采集器、团队审批和生产部署仍需后续设计与实现。
