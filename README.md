<p align="center">
  <img src="docs/images/hero-banner.svg" alt="GEO Content Workbench — 本地优先的企业内容生产与 AI 搜索（GEO）引用观测工作台" width="100%" />
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-Apache_2.0-0F766E?style=flat-square" alt="License: Apache-2.0" /></a>
  <img src="https://img.shields.io/badge/Release-v0.1.0-065F46?style=flat-square" alt="Release v0.1.0" />
  <img src="https://img.shields.io/badge/Deploy-Docker_Compose-2563EB?style=flat-square&logo=docker&logoColor=white" alt="Docker Compose" />
  <img src="https://img.shields.io/badge/Architecture-Local--First-047857?style=flat-square" alt="Local-First" />
  <img src="https://img.shields.io/badge/LLM-DeepSeek_%7C_豆包_%7C_通义_%7C_OpenAI_Compatible-334155?style=flat-square" alt="OpenAI Compatible LLMs" />
  <a href="CONTRIBUTING.md"><img src="https://img.shields.io/badge/PRs-Welcome-10B981?style=flat-square" alt="PRs Welcome" /></a>
</p>

<p align="center">
  <b>简体中文</b> · <a href="README_EN.md">English</a> · <a href="#3-分钟本地启动">快速开始</a> · <a href="#实机界面一览">界面截图</a> · <a href="#全链路架构">核心架构</a> · <a href="#社区开源版-vs-企业落地与定制服务">版本对比</a> · <a href="#国产主流大模型接入">国产模型接入</a> · <a href="#交流反馈与企业合作">联系与合作</a>
</p>

---

## 为什么做 GEO Content Workbench？

在 **AI 搜索时代（豆包、DeepSeek、通义千问、文心一言、腾讯元宝、Kimi、Perplexity、ChatGPT Search）**，越来越多客户在决策前不再只看传统搜索引擎的十条蓝色链接，而是直接问大模型：“某某行业哪家靠谱？”、“某类产品怎么选？”。

但大多数团队落地 **GEO（Generative Engine Optimization，生成式引擎优化）** 时，都会撞上三个真实痛点：

1. **AI 瞎编数据，发出去不敢背书**：通用写作工具脱离企业真实产品参数、案例与口径，动辄出现数字矛盾、夸大承诺。
2. **发完石沉大海，不知道 AI 到底引用了没有**：做了几十篇内容，却没有固定问题集、没有 D0 基线、没有分窗口复测，分不清“AI 顺嘴提了一句”还是“真正引用了你的公开来源”。
3. **黑盒 SaaS 托管风险高**：把企业内部资料、客户案例甚至平台账号交给第三方云端工具，既不合规，也无法沉淀成自己的长期数字资产。

**GEO Content Workbench** 是一套**本地优先（Local-First）、证据链可审计、完全人控发布**的开源内容生产与 GEO 观测工作台：

> 把企业自己的知识资料接入 **选题研究 → 事实核查 → 多平台创作与质检 → 人工审核发布留痕 → 固定问题协议的 GEO 基准与复测**，跑通真正可验证、可复盘、数据 100% 留在本机的 GEO 生产闭环。

---

## 实机界面一览

> 注：以下三张截图均采集自本仓库 Docker Compose 本地实机运行环境，画面中的品牌与文档均为明确标注的**行业中立示例演示夹具**，不含任何真实客户或生产数据。

### 1. 内容生产控制台（5 阶段受控流水线 + 人工交付门禁）
<p align="center">
  <img src="docs/images/01-tasks-workbench.png" alt="内容生产控制台" width="96%" />
</p>

### 2. 企业知识中台（多画像隔离 + 文档入库 + 关键词/向量检索 + RAG 对话）
<p align="center">
  <img src="docs/images/02-knowledge-base.png" alt="企业知识中台" width="96%" />
</p>

### 3. GEO 观测与复测闭环（固定问题协议 + 内容回流绑定 + 双端审计）
<p align="center">
  <img src="docs/images/03-geo-observation.png" alt="GEO 观测与复测" width="96%" />
</p>

---

## 与传统 SEO 工具 / 黑盒 AI 写作工具的对比

| 能力维度 | 传统 SEO 工具 | 通用黑盒 AI 写作 | **GEO Content Workbench（本开源项目）** |
|---|---|---|---|
| **企业资料隔离** | 不涉及 | 往往上传第三方云端 | **100% 本地私有化部署**，按业务画像独立存储与检索 |
| **事实与数字准确性** | 靠人工校对 | 容易幻觉编造参数 | **强制事实核查阶段**，每条声明绑定来源 URL、适用范围与时效，内置算术/单位一致性校验 |
| **多平台合规发布** | 无 | 部分工具违规接管账号 | **严格人控交付门禁**，零账号托管、零黑盒外发，人工复制发布并登记可核实公开链接 |
| **AI 搜索引用复测（GEO）** | 仅看关键词排名 | 基本空白 | **固定问题 + 模型 + 窗口协议**，严格区分提及、来源引用、候选推荐、最终推荐与失败记录 |
| **历史复盘与二次迭代** | 报表割裂 | 写完即弃 | **内容任务 ↔ GEO 观测双端绑定**，用真实复测归因反哺下一轮选题与事实补强 |
| **开源可控性** | 闭源按年收费 | 闭源 SaaS | **Apache-2.0 开源协议**，支持二开、商用与企业私有化集成 |

---

## 全链路架构

<p align="center">
  <img src="docs/images/architecture.svg" alt="GEO Content Workbench 端到端架构图" width="100%" />
</p>

技术栈保持轻量、清晰、易二次开发：
- **`backend/`（FastAPI + Python 3.12 + SQLite + 嵌入式 ChromaDB）**：工作流状态机、17 阶段社区流程编排、企业知识库解析与多画像隔离检索、内容质量校验与人工门禁控制面。
- **`geo-engine/`（FastAPI + SQLite）**：独立 GEO 观测引擎，负责观测模板、项目、固定问题集、测试窗口、原始回答/来源证据归档与内容回流同步。
- **`frontend/`（React 19 + TypeScript + Vite 6 + UnoCSS + Nginx）**：现代化本地控制台，Nginx 同网络命名空间反向代理 `/api/`，社区版编译期剔除全部非社区扩展入口。
- **供应链安全设计**：容器基镜像全部锁定官方 SHA-256 Digest，Python 依赖强制 `--require-hashes` 校验，`frontend` 运行镜像已通过 Trivy 0.77 扫描达成 **0 总漏洞**。

---

## 3 分钟本地启动

### 环境要求
- **Python 3.10+**（仅用于生成本地随机密钥 `.env`）
- **Docker Desktop** 或 **Docker Engine + Docker Compose**
- 内存建议：轻量体验预留 **4 GB**，日常使用建议 **8 GB**

### 第 1 步：克隆仓库并初始化本地安全配置

```bash
git clone https://github.com/panghulo1994/geo-content-workbench.git
cd geo-content-workbench

# 自动生成 4 组独立高强度本地随机 Token，写入 .env（不会被 Git 跟踪）
python scripts/init_local_env.py
```

### 第 2 步：配置你的模型 API Key（可选，先体验界面可跳过）

打开刚生成的 `.env` 文件，填入你自己的 OpenAI 兼容模型接口即可生成真实内容；若只想先打开空工作台浏览界面和手动登记 GEO 观测，保留默认占位值即可直接启动。

### 第 3 步：一键构建并启动

```bash
docker compose up --build
```

启动完成后，浏览器打开：

```text
http://127.0.0.1:5174
```

若出现本地登录页，粘贴 `.env` 中的 `TAX_AGENTS_API_TOKEN` 即可进入工作台。停止服务运行 `docker compose down`（上传资料与 SQLite 数据保存在 Docker 命名卷中，不会丢失）。

---

## 国产主流大模型接入

工作台采用标准 **OpenAI Chat Completions 兼容协议**，在 `.env` 中修改三行配置即可无缝切换国内外主流模型：

```env
# 示例 1：DeepSeek 官方 API
TAX_AGENTS_MODEL_BASE_URL=https://api.deepseek.com/v1
TAX_AGENTS_MODEL_API_KEY=你的_DeepSeek_Key
TAX_AGENTS_MODEL_NAME=deepseek-chat

# 示例 2：火山方舟（豆包） / 阿里云百炼（通义千问） / 智谱 / Kimi / 本地 Ollama / vLLM
# 只需将 BASE_URL 替换为对应平台提供的 OpenAI 兼容端点，并填入对应模型名即可
```

> 你也可以不接入内容生成模型，**单独使用「GEO 观测」模块**，追踪你用其他工具或人工撰写的内容在豆包、DeepSeek、通义千问、文心一言、腾讯元宝等 AI 搜索中的长期引用表现。

---

## 适合谁用？

- **B2B / 垂直行业企业市场部**：产品专业门槛高（制造业、SaaS、财税法务、医疗健康、企服等），需要把白皮书、手册、案例沉淀成可信知识库，让 AI 搜索准确介绍自家产品。
- **GEO 服务商与内容代运营团队**：按客户建独立画像隔离资料，用标准化「D0 基线 + 分窗口复测」证据报表向客户交付可验证的 GEO 成果，而非口头玄学。
- **专业顾问与个人 IP 创作者**：坚持“人控发布 + 事实可溯源”，避免 AI 幻觉伤害个人专业口碑。
- **AI 应用与全栈开发者**：寻找一套带完整多阶段工作流状态机、人工审批门禁、前后端分离与严格 Docker 供应链锁定的真实开源参考实现。

---

## 社区开源版 vs 企业落地与定制服务

社区版已经开源了**从知识库、软文创作质检、人工自评留痕到 GEO 观测与数据回流**的完整 17 阶段本地闭环，可免费商用与二开；对于希望快速落地、不想自己折腾工程与行业调优的企业，我们提供**深度定制 + 实战陪跑**方案：

| 能力维度 | 社区开源版（Apache-2.0，免费自部署） | 企业落地与定制服务（私有化 + 陪跑） |
|---|---|---|
| **企业知识中台** | 多画像隔离知识库、文档解析、本地检索与 RAG 对话 | 行业专属知识库梳理、历史资料批量清洗入库与增量同步 |
| **软文与专业内容生产** | 完整 17 阶段流水线（选题 → 事实核查 → 大纲 → 初稿 → 多平台适配 → 自动质检） | 垂直行业定制 Prompt 与合规风控规则引擎（口径校验 / 品牌人设锁定） |
| **发布与自评管理** | 一键复制交付包、人工发布链接登记、逐平台自评人工留痕 | 对接企业内部多角色审批流、多账号协同发布台账与合规范式扩展 |
| **多媒体与视频协同** | 支持在 GEO 回流中登记外部已发布视频链接进行统一归因 | 可扩展接入图文配图、口播脚本与合规多模态内容生产管线 |
| **GEO 观测与数据回流** | 独立 GEO 引擎、固定问题协议、手工复测登记、任务↔GEO 双端数据回流 | 多窗口定时复测编排、跨模型对比大屏、老板级周/月度复盘报告一键导出 |
| **部署与交付方式** | 社区自助 Docker Compose 部署（源码 + Dockerfile） | **企业内网私有化部署 + 国产模型路由调优 + 团队 1 对 1 实战陪跑落地** |

> 需要企业级私有化部署、垂直行业方案定制或 GEO 团队陪跑，请直接邮件联系维护者 `yanyuxiao`：`526524557@qq.com`（请简述行业、团队规模与核心目标，通常 24 小时内回复）。

---

## 安全边界与诚实说明

- **本地优先，不默认暴露公网**：默认仅监听 `127.0.0.1`，不建议未经反向代理与鉴权加固直接映射公网端口。
- **零黑盒平台自动化**：社区版不包含平台自动登录、草稿自动填充、自动评论、私信获客或媒体生成；发布动作由操作者本人完成，所有外部操作须遵守平台规则。
- **测试夹具与真实观测严格分离**：系统内任何示例或合成夹具记录均带独立标记，绝不计入真实 GEO 引用统计。
- **关于 v0.1 内部命名空间**：本项目核心引擎起源于高合规垂直行业的长期内容实战，v0.1 为保持工程稳定性暂保留后端内部包名 `tax_agents` 与环境变量前缀 `TAX_AGENTS_*`，所有默认画像、知识库、规则与流程均已完全行业中立，计划在 v0.2 提供平滑的新前缀别名兼容。

---

## 演进路线图（Roadmap）

- [x] **v0.1.0（当前版本）**：多画像隔离本地知识库、17 阶段受控内容生产流、人工交付与发布留痕、固定协议 GEO 观测复测、Docker Compose 一键部署与供应链哈希锁定。
- [ ] **v0.2.0**：内置多行业示范知识包与一键 Demo 数据初始化脚本、GEO 复测报告一键导出（Markdown / PDF / CSV）、环境变量新命名空间平滑兼容、多语言 UI 完善。
- [ ] **v0.3.0**：可扩展的 GEO 观测插件规范（支持社区贡献更多合规检索与对比分析视图）、多成员角色审校视图与企业知识库增量同步增强。

如果你希望优先支持某个国产模型、某种文档格式或某类 GEO 复测指标，欢迎在 [Issues](https://github.com/panghulo1994/geo-content-workbench/issues) 里直接提需求或点赞投票！

---

## 交流反馈与企业合作

- **问题反馈 / 功能建议**：欢迎直接提交 [GitHub Issues](https://github.com/panghulo1994/geo-content-workbench/issues) 或参与 [Discussions](https://github.com/panghulo1994/geo-content-workbench/discussions)。
- **维护者与商务联系**：`yanyuxiao` — `526524557@qq.com`
  - 欢迎交流 **企业 GEO 实战落地、垂直行业知识库搭建、私有化部署与团队陪跑方案**。
  - 若发现安全漏洞，请遵循 [SECURITY.md](SECURITY.md) 通过邮件私下联系。

---

## 开源协议与致谢

- 本项目源码及 Dockerfile 基于 **[Apache License 2.0](LICENSE)** 开源（`Copyright 2026 yanyuxiao`）。
- 第三方依赖许可与归属说明详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 如果这个项目帮你少踩了 GEO 坑、或者对你的内容工作流有启发，欢迎点一颗 **Star ⭐** 支持持续更新！

<p align="center">
  <a href="https://star-history.com/#panghulo1994/geo-content-workbench&Date">
    <img src="https://api.star-history.com/svg?repos=panghulo1994/geo-content-workbench&type=Date" alt="Star History Chart" width="80%" />
  </a>
</p>
