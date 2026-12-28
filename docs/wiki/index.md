<!-- 由 python3 scripts/wiki_index.py --write 自动生成，勿手改；不收录日期与统计数以消除合并冲突 -->

# software-factory 项目知识索引

## 架构与治理

- [架构分层与机器守卫](./architecture-and-guards.md)：L0–L4 五层单向 DAG、外部工具收口边界、零第三方依赖与 ARCH-001–009 机器守卫

## 工程与门禁

- [本地验证、双钩子与 CI 门禁](./verification-and-ci.md)：check.py / verify.py 验证体系、verify-pass-tree 印章、Git 双钩子与 3 分钟 CI 预算

## 常青契约与操作手册

- [开发宪章与架构红线](../../AGENTS.md)：L0–L4 分层地图、风险分级验证、标准命令入口与不可编码红线
- [项目总览与快速开始](../../README.md)：系统定位、安装配置、CLI 调用入口与常用维护命令
- [多仓默认配置模板](../../config/repos.example.json)：Runner、技能绑定、四路预算、红线与四仓命令配置模板
