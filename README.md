# CSC-Calibration-Intelligence-Platform

统一的校准与运营管理平台，首个试点为客户板卡和实验室内部设备的校准管理。

当前仓库处于需求与数据模型设计阶段，尚未实现应用、采集器或业务表结构。

## 本地开发环境

已提供项目隔离的 PostgreSQL 安装与管理脚本，参见[本地环境说明](docs/local-development.md)。

```bash
bash scripts/install-postgres.sh
bash scripts/db.sh setup
bash scripts/db.sh status
```

## 设计文档

- [Phase 1 数据模型与试点范围](docs/phase-1-data-model.md)
- [Phase 1 草案逻辑模型与样本清单](docs/phase-1-logical-model-draft.md)
