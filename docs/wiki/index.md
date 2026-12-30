<!-- 由 python3 scripts/wiki_index.py --write 自动生成，勿手改；不收录日期与统计数以消除合并冲突 -->

# software-factory 项目知识索引

## 架构与治理

- [架构分层与机器守卫](./architecture-and-guards.md)：L0–L4 五层单向 DAG、外部工具收口边界、零第三方依赖与 ARCH-001–009 机器守卫

## 状态机与编排

- [状态机、预算熔断与合入终检](./state-machine-and-gates.md)：16+4 状态拓扑、跨仓 DAG 队列、heavy-web 操作互斥与阶段等待、VERIFYING 四子步、五路正交预算、执行主体、关键步骤通知与轮次、阶段归档、NO_PROGRESS 判定、6 项 fail-closed 合入终检、三层崩溃守护与 resume 语义

## 集成与适配

- [交付清单冻结与只读预览](./delivery-preview.md)：单项与三项示例、人工批准摘要、版本与路径冲突检查、独立验收清单、范围与依赖错误处理
- [Runner、SCM 适配与 Superpowers / CSR 嵌入](./runner-and-superpowers.md)：会话总览与项目视图、文本定位、Paseo 主仓归组、工作区绑定、派发核验与故障续接、GitHubAdapter 与 gist_git 证据上传、Superpowers/CSR 无头契约与多仓配置合并
- [业务仓定向 UI 视觉验收与交付](./ui-evidence.md)：协议 v1 的触发条件、旧命令迁移、场景与视口选择、逐图审查、定向补拍、离线验收、恢复和批准清单发布

## 工程与门禁

- [本地验证、双钩子与 CI 门禁](./verification-and-ci.md)：check.py / verify.py 验证体系、verify-pass-tree 印章、Git 双钩子、3 分钟 CI 预算、Paseo 隔离验收与 ACP 夹具、回调送达与分端导航核验、工作树创建凭证与恢复检查

## 常青契约与操作手册

- [开发宪章与架构红线](../../AGENTS.md)：L0–L4 分层地图、风险分级验证、标准命令入口与不可编码红线
- [项目总览与快速开始](../../README.md)：系统定位、安装配置、CLI 调用入口与常用维护命令
- [多仓默认配置模板](../../config/repos.example.json)：Runner、技能绑定、五路预算、红线与四仓命令配置模板
- [前台交付对接 Skill（factory-deliver）](../../skills/factory-deliver/SKILL.md)：前台需求对齐、设计冻结与后台投递、状态巡检与暂停恢复操作规程
