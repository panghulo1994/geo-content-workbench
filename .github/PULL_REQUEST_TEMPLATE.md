## 改动说明 / Summary

- 说明本次 PR 解决的问题或新增的能力。

## 验证清单 / Checklist

- [ ] 未引入真实生产数据、客户资料、个人账号态或 API Key
- [ ] 保持行业中立与人控发布边界（不自动登录/外发）
- [ ] 已运行本地测试并通过：
  - `cd backend && python -m pytest`
  - `cd frontend && npm test && npm run typecheck && VITE_WORKFLOW_VARIANT=community npm run build`
