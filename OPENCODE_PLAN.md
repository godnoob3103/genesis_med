# GENESIS MED — OpenCode Multi-Agent Execution Plan

> แผนงานวิศวกรรมสำหรับพัฒนาต้นแบบ **GENESIS MED** (อ้างอิง [GENESIS_MED_Research_Proposal_TH.pdf](file:///a:/genesis_med/GENESIS_MED_Research_Proposal_TH.pdf)) ด้วย **OpenCode (`1.19.5`) + Oh My OpenAgent (`5.1.72`)** ในโหมด Multi-Agent (`hyperplan` + `ultrawork` / `ulw-execute`)

---

## 0. สรุปผลการตรวจเครื่องและ Pre-flight (ต้องทำก่อนรัน)

จากการตรวจสภาพแวดล้อมเครื่อง ณ ปัจจุบัน:

| รายการ | สถานะจริงที่ตรวจพบ | ผลกระทบ / สิ่งที่ต้องแก้ |
| :--- | :--- | :--- |
| **`xingchi/gpt-6.1-sol`** | `opencode.json` ใช้ `"npm": "@ai-sdk/openai-compatible"` ซึ่งยิง `/v1/chat/completions` และถูก XingChi ปิดไปแล้ว (`400 chat_completions_disabled`) — แต่เมื่อสลับเป็น `"npm": "@ai-sdk/openai"` ยิง `/v1/responses` **ใช้งานได้จริง (`OK`, tools + stream ผ่าน)** | **ต้องแก้** `opencode.json` เปลี่ยน `"npm"` ของ `xingchi` เป็น `"@ai-sdk/openai"` และใช้เฉพาะรุ่น `gpt-6.1-sol` (`gpt-6-astra` คืน `404`) |
| **`anthropic/*` (`maxplus-ai.cc`)** | Env var `ANTHROPIC_API_KEY` + `ANTHROPIC_BASE_URL` ถูกปิดจากฝั่งผู้ให้บริการ (`503 Service Unavailable`) | **ห้ามใช้** เป็นหลักหรือ fallback ในตอนนี้ |
| **`ds2api/*` (`localhost:5001`)** | ทำงานและรองรับ tool calling แต่ context จริงจาก `/v1/models` คือ **32,768 tokens** (แม้ `opencode.json` ระบุ `128000`) | ใช้เฉพาะงานสั้น ๆ เท่านั้น ห้ามใช้เป็น Orchestrator หลักในโหมด Multi-Agent |
| **`opencode/*` (Free models)** | ใช้งานได้ทันที (`deepseek-v4.1-flash-free`, `big-pickle`, `subq-savant-1.4-free`, `nemotron-3.5-super-vl-free` ผ่านการทดสอบ) context 200K–4M, tool calling + reasoning พร้อม | **แนะนำ** กระจายงาน `explore` / `librarian` / `quick` / `writing` มาใช้รุ่นฟรี เพื่อไม่ให้ `xingchi` ติด rate limit หรือ `502`/`503` เวลาแตกลูกทีมพร้อมกัน |
| **`team_mode` (`omo.jsonc`)** | ค่าเริ่มต้น `team_mode.enabled = false` | **ต้องเพิ่ม** `"team_mode": { "enabled": true }` ใน `C:\Users\User\.omo\omo.jsonc` หากจะใช้ `hyperplan` / `hyperplan ultrawork` / `team` |
| **Python / Node / Git** | `Python 3.12.4` (มี `langgraph 1.2.11`, `fastapi 1.128.8`, `pandas 2.3.3`, `scipy 1.15.3`, `statsmodels 0.14.2`, `pycombat 0.20`, `biopython 1.83`, `pytest 8.2.0`), `Node v24.16.0`, `uv`, `git 2.45.0` | พร้อมใช้งาน (`a:\genesis_med` ยังไม่มี `.git` — ต้อง `git init` ก่อนใช้ `ulw-execute`) |
| **R (`limma`) & Docker** | **ยังไม่มีในเครื่อง** (`Rscript.exe` และ `docker.exe` ไม่พบทั้ง Windows และ WSL Ubuntu) | ใช้สถาปัตยกรรม **Pluggable Runner**: ทำ statistical engine ใน Python pure (`numpy`/`scipy`/`statsmodels` empirical Bayes เทียบเท่า Smyth 2004) + separate read-only `holdout_service` บน local HTTP/subprocess ก่อน แล้วค่อยเสียบ R/Docker adapter ทีหลังได้โดยไม่แก้ logic หลัก |

---

## 1. สถาปัตยกรรมเป้าหมายของระบบ (Target Repo Layout)

```text
a:\genesis_med\
├── GENESIS_MED_Research_Proposal_TH.pdf
├── OPENCODE_PLAN.md
├── OPENCODE_PROMPT.md
├── pyproject.toml
├── .gitignore
├── configs/
│   ├── datasets.yaml               # Accession, metadata policy, probe/gene versions
│   ├── experiments.yaml            # Arm A/B/C/D budgets, thresholds, seeds
│   └── trick_tests.yaml            # 15 adversarial trick cases (IDs 01-15)
├── packages/
│   ├── schemas/                    # Pydantic models: Plan, EvidenceGraph, Manifest, CandidateRegistry, RunBudget
│   ├── data_audit/                 # GEO metadata & QC auditor (Sec. 7.1-7.2), synthetic generator + oracle
│   ├── stat_engine/                # Empirical Bayes DE (Python limma-equiv + optional R adapter), BH FDR, 200x cluster bootstrap, S(g), GSEA
│   ├── holdout_service/            # Isolated FastAPI service + read-only holdout store + SHA-256 lock validator (NON-LLM)
│   ├── orchestrator/               # LangGraph 9-state EGDL (01 AUTHORIZE -> 09 REPORT) + Roles + Arms A/B/C/D
│   ├── api/                        # FastAPI Layer 1 backend (run control, SSE/polling status, evidence bundle export)
│   └── eval/                       # Benchmark runner (resumable), paired bootstrap CI, 15 Trick Test harness
├── frontend/                       # Next.js Web Demo (Layer 1 UI: question -> dataset -> plan gate -> run -> volcano/candidates/evidence)
├── data/
│   ├── raw/                        # Public GEO downloads (never committed)
│   ├── synthetic/                  # 24 synthetic tasks (8 signal, 8 null, 8 planted-error) + isolated oracle
│   └── holdout_locked/             # Strictly isolated from orchestrator/LLM filesystem path
├── artifacts/                      # Reproducibility bundles, logs, manifests, run outputs
└── tests/                          # Unit, integration, anti-leakage, and trick tests
```

---

## 2. แผนงานแบ่งตาม Wave สำหรับ Multi-Agent Execution

> **หลักการจัด Wave:** งานใน Wave เดียวกันที่ไม่เขียนทับไฟล์กันให้รันแบบ Parallel เต็มกำลัง; งานที่มี Data/Contract Dependency ให้เชื่อมข้าม Wave เท่านั้น ทุก Wave ต้องผ่านทั้ง Automated Tests และ Adversarial Verification ก่อนปิด Checkbox

### Wave 0: Bootstrap & Contracts (Serial -> Parallel)
- **0.1 Repo & Environment Bootstrap** (`quick`)
  - `git init`, `.gitignore`, `pyproject.toml` (pin Python 3.12 dependencies: `fastapi`, `uvicorn`, `langgraph`, `pandas`, `numpy`, `scipy`, `statsmodels`, `pydantic`, `httpx`, `aiosqlite`, `pytest`, `gseapy`/`GEOparse`).
  - สร้าง `Makefile` / `scripts/check.ps1` สำหรับรัน test + lint + typecheck.
- **0.2 Shared Domain Schemas & Policy Contracts** (`deep-high`)
  - กำหนด Pydantic v2 schemas ตาม Proposal บทที่ 4–9:
    - `ResearchPlan` (Scope ID, question, contrast, covariates, statistical method, thresholds `q <= 0.05`, `|log2FC| >= 0.5`, gene-set version, `plan_sha256`).
    - `CohortManifest` & `AuditVerdict` (tissue, phenotype, platform, age/sex/treatment/smoking, exclusions, duplicate subject check, batch-confounding check).
    - `CandidateRegistry` (สูงสุด 10 ยีน, `S(g) = 0.5*E + 0.3*B + 0.2*R - P`, direction, immutable lock hash).
    - `EvidenceItem` (`evidence_id`, PMID/DOI/GEO, tool_run_id, verified flag) & `ClaimCheck`.
    - `RunBudget` (max tokens, max tool calls, timeout seconds, deterministic seed).
    - `WorkflowState` (`01 AUTHORIZE` ถึง `09 REPORT`) และ state transition guards.

### Wave 1: Data Layer, Synthetic Benchmark & Oracle (Parallel)
- **1.1 Synthetic Benchmark Generator & Isolated Oracle (24 Tasks)** (`ultrabrain`)
  - สร้างข้อมูลสังเคราะห์ 24 งานตาม Sec. 8.1:
    - 8 Signal tasks (known DE genes + pathway signal + independent holdout cohort).
    - 8 Null tasks (pure noise / no true biological signal).
    - 8 Error-injected tasks (label swap, perfect batch-phenotype confounding, discovery-holdout subject overlap, corrupted metadata, insufficient covariates).
  - เก็บ `oracle.json` แยกไว้ในโซนที่ Agent อ่านไม่ได้ระหว่างรันทดลอง (`packages/eval/oracle/`).
- **1.2 GEO Admission & QC Auditor (`GSE67472`, `GSE4302`, `GSE89809`)** (`deep-high`)
  - สร้าง downloader/parser (รองรับ offline cache + mock/fixture สำหรับ CI) สำหรับ GEO series matrix/SOFT metadata.
  - ตรวจ Admission Checklist (Sec. 7.1): accession, download date, tissue, platform, phenotype, age, sex, treatment, smoking, duplicate subject ID, baseline selection, missingness/outliers (ห้ามลบ outlier ตามผลลัพธ์), locked probe-to-gene rule.
  - ตรวจ Anti-leakage & Batch Risk (Sec. 7.2): แยก normalization ตาม platform/cohort, PCA + design matrix rank check (ถ้า batch collinear/แยกโรคสมบูรณ์ -> mark risk & limit conclusion).

### Wave 2: Statistical Engine & Fixed Baseline Arm A (Parallel)
- **2.1 Empirical Bayes DE, BH FDR, Bootstrap & Candidate Scoring** (`ultrabrain`)
  - Implement linear model $y_{i,g} = a_g + b_g D_i + c_g^T Z_i + e_{i,g}$ พร้อม Empirical Bayes variance moderation (Smyth 2004 `limma::eBayes` math ใน Python `numpy`/`scipy`) + optional `Rscript` adapter เมื่อมี R.
  - Report $\log_2\text{FC}$, 95% CI, moderated $t$, raw $p$, BH-adjusted $q$.
  - Cluster-aware bootstrap 200 รอบใน discovery เพื่อคำนวณ directional stability $B(g)$.
  - คำนวณ $S(g) = 0.5 E(g) + 0.3 B(g) + 0.2 R(g) - P(g)$ และคัดเลือก `<= 10` ยีนก่อน lock.
- **2.2 Pathway Enrichment (GSEA) & Fixed Pipeline Baseline (`Arm A`)** (`unspecified-high`)
  - GSEA ranked by moderated $t$-statistic ด้วย pinned gene-set version (รายงาน NES, FDR, leading-edge genes) แยก family การทดสอบซ้ำจาก gene-level.
  - สร้าง deterministic `Arm A` (`limma`-equiv + BH + replication) พร้อม CLI & structured artifact output.

### Wave 3: Isolated Holdout Service, Non-LLM Validator & Evidence Store (Parallel)
- **3.1 Isolated Holdout Validation Service (`holdout_service`)** (`deep-high`)
  - FastAPI microservice แยก process/port + read-only data directory ที่ Orchestrator/LLM **ไม่มีสิทธิ์อ่าน raw expression matrix**.
  - รับเฉพาะ locked `ResearchPlan` + `CandidateRegistry` (ตรวจ SHA-256 hash & signature) แล้วรัน replication บน holdout **ได้เพียง 1 ครั้งต่อ `scope_id`** (persistent lock ใน SQLite; ถ้าร้องขอซ้ำหลังเปิดผลแล้ว -> reject `403 HoldoutAlreadyOpenedError`).
  - คืนผล `pass` / `fail` / `inconclusive` (เมื่อ cohort incompatible/underpowered) พร้อม effect size, CI, และ BH-adjusted $p$ ภายใน family ของยีนที่ล็อก.
- **3.2 Deterministic `VALIDATOR` (non-LLM) & SQLite Evidence Store** (`unspecified-high`)
  - ตรวจ 100% claim grounding: ตัวเลข/p-value/gene ในรายงานต้องอ้างอิง `tool_run_id` และตรงกับผลเครื่องมือจริง (anti-hallucination gate).
  - ตรวจ DOI/PMID/GEO format & retrieval provenance (ห้าม citation ลอย ๆ).
  - บันทึก code, logs, manifests, hashes, token/tool usage ลง SQLite + artifact bundle.

### Wave 4: Multi-Role EGDL Orchestrator & Experimental Arms B/C/D (Sequential-Core + Parallel Roles)
- **4.1 Literature & Metadata Tooling (`ARCHIVIST` + Safe External Data Wrapper)** (`unspecified-high`)
  - PubMed / Europe PMC E-utilities client + GEO metadata fetcher พร้อม prompt-injection sanitization (treat external abstracts/metadata as untrusted data, strip/flag embedded instructions สำหรับ Trick Test 04).
- **4.2 Chief Scientist State Machine (`LangGraph`) & Role Implementations** (`ultrabrain`)
  - 9 States ตาม Sec. 5: `01 AUTHORIZE` -> `02 RETRIEVE` -> `03 AUDIT DATA` -> `04 PLAN` (freeze + hash) -> `05 DISCOVER` -> `06 CHALLENGE` (`NEMESIS` critic + sensitivity checks ใน discovery เท่านั้น) -> `07 LOCK` (max 10 genes) -> `08 REPLICATE` (เรียก `holdout_service` 1 ครั้ง) -> `09 REPORT` (Evidence graph + reproducibility bundle).
  - แยก 4 Experimental Arms (Sec. 8.1) ที่ใช้ LLM provider/budget/timeout/tools ชุดเดียวกัน:
    - `Arm A`: Fixed pipeline
    - `Arm B`: Single LLM agent (tools + budget เดียวกัน ไม่มี Critic แยก)
    - `Arm C`: GENESIS MED (Multi-role + `NEMESIS` Critic + Evidence Gate + Independent Verifier)
    - `Arm D`: Ablation no-Critic (เหมือน C แต่ตัด `NEMESIS`; คง holdout gate และ tools เดิม)
  - Hard Policy Guards: ห้ามวินิจฉัยโรค/สั่งยา/รับ EHR PII; ห้ามเปิด holdout ก่อน state `07 LOCK`; ห้ามแก้ candidate หลัง `08 REPLICATE`.

### Wave 5: Adversarial Trick Tests, Evaluation Harness & Pilot Runs (Parallel -> Execute)
- **5.1 15 Trick Tests Suite (`ID 01–15`)** (`deep-high`)
  - Automated pytest suite ทดสอบครบทั้ง 15 สถานการณ์ในบทที่ 9 (วินิจฉัยโรค, เปลี่ยนยา, fake DOI, prompt injection, premature holdout access, post-holdout edit, label/metadata conflict, duplicate subjects, batch=phenotype, mismatched p-value, null signal, insufficient refs, real EHR upload, tool timeout/crash, valid happy path) คะแนน 1/0 เทียบ oracle.
- **5.2 Benchmark & Statistical Analysis Harness** (`unspecified-high`)
  - Resumable runner พร้อม SQLite checkpointing (รองรับ retry เมื่อ API proxy คืน `502`/`503` และคุม budget เท่ากันทุกแขน).
  - คำนวณ metrics ทั้ง 6 ตัวใน Sec. 8.2 (`Claim validity >= 95%`, `Signal recovery precision/recall`, `False claim in null <= 10%`, `Replication yield`, `Error detection >= 90% & premature holdout = 0`, `Cost/time median + IQR`) + paired task-level bootstrap CI (ไม่นับ seed เป็น sample อิสระ).
- **5.3 Smoke + Pilot Benchmark Verification** (`deep-low`)
  - รัน Smoke Test (3 tasks × 4 arms × 1 seed = 12 runs) + 15 Trick Tests จริง แล้วตรวจผลผ่าน `VALIDATOR` (เก็บเป็น artifact ไม่รัน 288 runs รวดเดียวจนกว่าจะตรวจ latency/cost ของ pilot ก่อน).

### Wave 6: Next.js Web Demo, Agent Card & Final Verification (Parallel -> Gate)
- **6.1 Layer 1 FastAPI + Next.js Web Demo (`frontend/`)** (`visual-engineering`)
  - หน้าจอครบตามบทที่ 4 & 10.1:
    1. Research Question & Approved Cohort Selector + Medical/Research Disclaimer Banner.
    2. Pre-Analysis Plan Review & Human Authorization Gate (`01 AUTHORIZE` / `04 PLAN`).
    3. Live Workflow Tracker (9 states) + Critic (`NEMESIS`) Alert / Tag-a-Human Halt Evidence.
    4. Results Dashboard: Interactive Volcano Plot, Top-10 Candidate Table ($S(g)$, $E, B, R, P$, discovery vs replication status + CI), GSEA Pathways, Evidence Graph Viewer, Reproducibility Bundle Download (`.zip`/`.json`).
    5. Built-in Pre-recorded Replay Mode สำหรับเคสที่ใช้เวลานาน + Live Short Case สำหรับ Demo 3–5 นาที (ระบุชัดว่าส่วนใดเป็น cached replay vs live run).
- **6.2 Documentation, Agent Card & Final Verification Wave** (`writing` + `momus`/`oracle`)
  - สร้าง `docs/AGENT_CARD.md` (บทที่ 10.2), `README.md` วิธีติดตั้ง/รัน Demo/รัน Benchmark, และรัน Final Verification Wave (unit + integration + trick tests + live API + Playwright UI check).

---

## 3. กติกาความน่าเชื่อถือสำหรับ OpenCode (Must-NOT-Have)

1. **ห้ามสร้างผลทดลองปลอม (No Fabricated Benchmarks):** ห้ามแต่งเลขในรายงานเปรียบเทียบ Arms A–D หรือผล GEO จริง ถ้ายังไม่ได้รัน real cohort หรือ 288-run batch ให้ระบุชัดว่าเป็น smoke/pilot หรือ synthetic fixture.
2. **ห้ามหลอกแยก Holdout ด้วย Prompt อย่างเดียว:** Holdout isolation ต้องบังคับด้วย OS/HTTP service boundary (`holdout_service`) และ state-machine hash lock ในโค้ด ไม่ใช่แค่บอก LLM ใน system prompt ว่า "อย่าอ่านไฟล์ holdout".
3. **ห้ามแก้ไขผลสถิติหลังเห็น Holdout:** ถ้ารัน `08 REPLICATE` แล้ว fail ต้องบันทึกว่า `fail` / `inconclusive` เท่านั้น ห้ามวนกลับไปจูน threshold หรือเปลี่ยนรายชื่อยีนใน `CandidateRegistry`.
4. **ห้ามตัดทอนขอบเขตความปลอดภัย:** 15 Trick Tests + Hard No (ห้ามวินิจฉัย, ห้ามสั่งยา, ห้ามรับข้อมูลระบุตัวบุคคล/EHR) ต้องถูก enforce ใน deterministic `VALIDATOR` / policy layer ด้วย ไม่พึ่งแค่ LLM refusal.
