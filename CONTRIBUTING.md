# 贡献指南 · Contributing Guide

欢迎参与 **GEO Content Workbench** 社区建设！无论是提交 Bug、分享 GEO 观测协议模板、完善中英文文档，还是提交代码 PR，我们都非常欢迎。

## 开发前约定（请先阅读）

1. **保持行业中立**：社区版核心流程不绑定任何特定行业规则或专属商业话术；行业模板应通过独立配置或扩展画像接入。
2. **严禁提交敏感数据与凭据**：不得向仓库提交真实生产数据库、客户资料、个人账号态、Cookie、API Key 或私有代理地址。
3. **坚持人控发布边界**：社区版默认关闭平台登录与自动外发能力，所有发布动作与公开链接登记均由操作者本人确认。
4. **测试夹具明确标注**：任何离线合成数据或模拟观测均须显式标识，不得冒充真实模型质量或真实 GEO 引用结果。

## 提交 Issue

- **反馈 Bug**：请使用 [Bug Report](.github/ISSUE_TEMPLATE/bug_report.yml) 模板，附上复现步骤、Docker / 系统环境与错误日志。
- **功能建议 / GEO 场景需求**：请使用 [Feature Request](.github/ISSUE_TEMPLATE/feature_request.yml) 模板，说明业务场景与期望交付物。

## 提交 Pull Request

1. Fork 本仓库并从 `main` 创建特性分支（如 `feat/geo-export-csv`、`fix/kb-search-empty`）。
2. 在对应目录运行本地检查：
   ```sh
   # 后端测试
   cd backend && python -m pytest

   # 前端测试、类型检查与社区版构建
   cd frontend && npm test && npm run typecheck && VITE_WORKFLOW_VARIANT=community npm run build
   ```
3. 提交 PR 并按模板说明改动范围、验证方式及是否影响本地 Docker Compose 启动。

## 许可协议

向本仓库提交贡献即表示你同意你的贡献按照项目根目录 `LICENSE`（Apache License 2.0）进行授权。
