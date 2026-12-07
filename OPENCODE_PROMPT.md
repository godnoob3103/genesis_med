# GENESIS MED — Prompts สำหรับ OpenCode + Oh My OpenAgent (Multi-Agent ขั้นสูง)

---

## ส่วนที่ 1: เช็กลิสต์ตั้งค่าก่อนเปิด OpenCode (ทำครั้งเดียว)

### 1.1 แก้ `C:\Users\User\.config\opencode\opencode.json` (บังคับ — ไม่งั้น `xingchi/gpt-6.1-sol` จะ Error)
ใน `provider.xingchi` ให้เปลี่ยน `"npm"` จาก `"@ai-sdk/openai-compatible"` เป็น `"@ai-sdk/openai"` (เพราะ XingChi API ปิด `/v1/chat/completions` แล้ว ต้องเรียก `/v1/responses` เท่านั้น) และตัด `gpt-6-astra` ที่ไม่มีจริงออก:

```json
    "xingchi": {
      "npm": "@ai-sdk/openai",
      "name": "XingChi API",
      "options": {
        "baseURL": "https://api.xingchiapi.com/v1",
        "apiKey": "<คง apiKey เดิมของคุณไว้>"
      },
      "models": {
        "gpt-6.1-sol": {
          "name": "GPT-6.1 Sol",
          "limit": {
            "context": 200000,
            "output": 32768
          }
        }
      }
    }
```

> **หมายเหตุสำคัญ:** อย่าสลับ Orchestrator ไปใช้ `ds2api/*` (`localhost:5001`) ในโหมด Multi-Agent เพราะ context จริงมีเพียง `32,768` tokens

### 1.2 ปรับ `C:\Users\User\.omo\omo.jsonc` ให้รองรับ Multi-Agent ขั้นสูง (`hyperplan ultrawork` + ไม่ชน Rate Limit)
เพิ่ม `"team_mode": { "enabled": true }` ใน `[opencode]` และแนะนำให้กระจายตัวลูกที่เน้นค้นไฟล์/อ่านเอกสาร/งานย่อย (`explore`, `librarian`, `quick`, `writing`) ไปที่โมเดลฟรีที่ทดสอบแล้วว่าทำงานเร็ว (`opencode/deepseek-v4.1-flash-free` หรือ `opencode/big-pickle`) เพื่อลดโอกาส `xingchi` คืน `502`/`503` เวลาเรียกหลาย agent พร้อมกัน:

```jsonc
{
  "[opencode]": {
    "$schema": "https://raw.githubusercontent.com/code-yeongyu/oh-my-openagent/dev/assets/omo.schema.json",
    "team_mode": {
      "enabled": true,
      "max_parallel_members": 4
    },
    "agents": {
      "sisyphus": { "model": "xingchi/gpt-6.1-sol" },
      "hephaestus": { "model": "xingchi/gpt-6.1-sol" },
      "oracle": { "model": "xingchi/gpt-6.1-sol" },
      "prometheus": { "model": "xingchi/gpt-6.1-sol" },
      "metis": { "model": "xingchi/gpt-6.1-sol" },
      "momus": { "model": "xingchi/gpt-6.1-sol" },
      "atlas": { "model": "xingchi/gpt-6.1-sol" },
      "sisyphus-junior": { "model": "xingchi/gpt-6.1-sol" },
      "librarian": { "model": "opencode/deepseek-v4.1-flash-free" },
      "explore": { "model": "opencode/deepseek-v4.1-flash-free" },
      "multimodal-looker": { "model": "opencode/nemotron-3.5-super-vl-free" }
    },
    "categories": {
      "ultrabrain": { "model": "xingchi/gpt-6.1-sol" },
      "deep-high": { "model": "xingchi/gpt-6.1-sol" },
      "deep-low": { "model": "xingchi/gpt-6.1-sol" },
      "unspecified-high": { "model": "xingchi/gpt-6.1-sol" },
      "visual-engineering": { "model": "xingchi/gpt-6.1-sol" },
      "artistry": { "model": "xingchi/gpt-6.1-sol" },
      "unspecified-low": { "model": "opencode/big-pickle" },
      "quick": { "model": "opencode/deepseek-v4.1-flash-free" },
      "writing": { "model": "opencode/big-pickle" }
    }
  },
  "_migrations": [
    "2026-08-reasoning-unification"
  ]
}
```

### 1.3 เตรียมโฟลเดอร์ `a:\genesis_med`
รันใน PowerShell ก่อนเข้า `opencode`:

```powershell
cd a:\genesis_med
git init
opencode
```

---

## ส่วนที่ 2: Prompt แนะนำสูงสุด — โหมด 2 ขั้น (`hyperplan ultrawork` -> `$ulw-execute`)

วิธีนี้ใช้ความสามารถสูงสุดของ `oh-my-openagent 5.1.72` โดยให้ **ทีม Adversarial Team** (`hyperplan ultrawork`) ถกเถียงออกแบบ 3 รอบ + ให้ `plan` agent + `momus`/`oracle` ตรวจแผนจนได้ `.omo/plans/genesis-med.md` ก่อน แล้วค่อยสั่ง `$ulw-execute` รันทุก Wave แบบ Parallel พร้อม `AdversarialVerify` แยกอิสระต่อทุกงาน

### ขั้นที่ 1: Prompt สำหรับวางแผนขั้นสูง (`hyperplan ultrawork` + `high accuracy`)
คัดลอกข้อความด้านล่างนี้ไปวางใน OpenCode:

```text
hyperplan ultrawork high accuracy

อ่านเอกสารข้อเสนอโครงการ GENESIS_MED_Research_Proposal_TH.pdf และแผนโครงสร้างตั้งต้น OPENCODE_PLAN.md ใน workspace นี้ให้ครบถ้วน

เป้าหมาย:
สร้างแผนงานระดับ decision-complete ลงใน .omo/plans/genesis-med.md เพื่อพัฒนาต้นแบบระบบ GENESIS MED ให้ครบทุกองค์ประกอบใน Proposal (Layer 1 Next.js Demo, Layer 2 LangGraph EGDL 9-state orchestrator + 6 roles, Layer 3 isolated holdout_service + non-LLM validator + SQLite evidence store, statistical engine, 24 synthetic benchmark tasks + isolated oracle, Arms A/B/C/D ablation framework, และ 15 adversarial Trick Tests)

ข้อเท็จจริงของเครื่องที่ต้องยึดตามในการวางแผน:
1. เครื่องนี้มี Python 3.12 (langgraph, fastapi, pandas, scipy, statsmodels, pycombat, biopython, pytest พร้อมแล้ว) และ Node v24 + git 2.45 แต่ยังไม่มี Rscript (R/limma) และ Docker Desktop
2. ให้วางแผน statistical engine ด้วย Python empirical Bayes (Smyth 2004 limma eBayes math + BH FDR + 200x cluster bootstrap + S(g) + GSEA) เป็น core runner ทันที และออกแบบ interface แบบ pluggable ให้เสียบ R/limma + Docker isolation เพิ่มทีหลังได้โดยไม่รื้อ core
3. การแยก holdout dataset ต้องเป็น process/service isolation จริง (separate FastAPI holdout_service + read-only store + single-use SHA-256 plan/candidate lock) ห้ามอาศัยแค่ prompt instruction
4. สำหรับการทดลอง benchmark 24 งาน x 4 แขน x 3 seed = 288 การรัน ให้วางแผนเป็น resumable runner พร้อม checkpoint/retry และรันเฉพาะ Smoke Test (3 tasks) + 15 Trick Tests เป็น gate สุดท้าย (อย่าบังคับรัน 288 live LLM calls ภายใน execution loop รวดเดียว)
5. ห้ามสร้างผลทดลองปลอม ห้ามปรับผลหลังเปิด holdout และห้ามทำ clinical diagnosis/prescribing/EHR PII

ให้ทีม adversarial cross-critique ตรวจสอบช่องโหว่ด้าน data leakage, statistical validity, budget fairness ระหว่าง Arms A/B/C/D, และ Windows compatibility ให้ครบก่อนส่งต่อให้ plan agent และ high-accuracy review (momus + oracle)
```

*(เมื่อ `hyperplan` ถามยืนยัน/อนุมัติแผน หรือสร้าง `.omo/plans/genesis-med.md` เสร็จ ให้ตรวจแผนแล้วเริ่มขั้นตอนที่ 2 ใน session ใหม่หรือตามคำแนะนำ)*

---

### ขั้นที่ 2: Prompt สำหรับลงมือสร้างจริงแบบ Parallel + Adversarial Verification (`/ulw-execute`)
เมื่อมี `.omo/plans/genesis-med.md` แล้ว ให้รันคำสั่งนี้ (ใช้ `/ulw-execute` ซึ่งเป็น builtin command ของ OpenCode + `oh-my-openagent`):

```text
/ulw-execute genesis-med ultrawork — ยึดกฎการรันอย่างเคร่งครัด: (1) ห้ามเขียนโค้ดหรือแก้ไฟล์เองโดยตรงใน root session ให้ delegate ทุก task ตาม category ในแผนแบบ maximum safe parallelism และตรวจด้วย independent AdversarialVerify ทุก checkbox (2) ทุก statistical claim, formula (limma eBayes, BH FDR, 200x cluster bootstrap, S(g) = 0.5E + 0.3B + 0.2R - P, GSEA) และ anti-leakage boundary ต้องมี automated pytest + manual-QA artifact จริง (curl / CLI output / Playwright UI check) (3) รัน unit/integration/15 trick tests และ Smoke Benchmark (3 synthetic tasks x 4 arms) ให้ผ่านจริงทั้งหมด พร้อมจัดเตรียม script แบบ resumable สำหรับรัน 288-run full benchmark และ real GEO cohort (GSE67472, GSE4302) แยกไว้ให้พร้อมกดรันต่อ (4) หาก provider คืน 502/503 หรือ timeout ให้ retry/backoff หรือสลับเฉพาะ worker ที่ติดขัดโดยไม่ลดทอน acceptance criteria หรือปลอมผลทดสอบ
```

---

## ส่วนที่ 3: Prompt ทางเลือกแบบรวดเดียว (กรณีต้องการข้าม `hyperplan` ไปรัน `ultrawork` ทันที)

หากไม่อยากรอคุยรอบวางแผน `hyperplan` แยก สามารถใช้คำสั่งนี้เพื่อเข้าโหมด `ultrawork` แล้วให้ agent ตรวจสภาพเครื่องและลงมือสร้างตามแผน `OPENCODE_PLAN.md` ทันที:

```text
ultrawork

ใช้แนวทางใน @GENESIS_MED_Research_Proposal_TH.pdf และ @OPENCODE_PLAN.md เป็นสเปกหลักในการสร้างระบบ GENESIS MED ใน a:\genesis_med

ก่อนเริ่มเขียนโค้ด ให้ใช้ explore + metis ตรวจสภาพแวดล้อมจริง (`python`, `node`, `git`, ไม่มี `R`/`Docker`) แล้วแตกงานทุก Wave (Wave 0 ถึง Wave 6) แบบ parallel maximum safety:
- Backend & Statistical Engine: Python 3.12 + FastAPI + LangGraph (9 states: 01 AUTHORIZE ถึง 09 REPORT) + Empirical Bayes DE + BH FDR + 200x cluster bootstrap + GSEA + SQLite evidence store
- Isolated Holdout Service: Separate FastAPI service + read-only holdout path + SHA-256 single-use lock (ห้าม orchestrator อ่านข้อมูล holdout โดยตรง)
- Evaluation & Safety: 24 synthetic tasks + isolated oracle, Arms A/B/C/D ablation under equal budget, 15 Trick Tests (ID 01-15), resumable benchmark harness + paired bootstrap CI
- Web Demo: Next.js UI (Research Question, Cohort Selector, Plan Freeze Approval, 9-State Tracker, Volcano Plot, Top-10 Candidate Table, Critic Halt Evidence, Evidence Bundle Download, Pre-recorded Replay + Live Short Case)

ข้อกำหนดบังคับ:
- ห้ามเขียนผลทดลองปลอมเด็ดขาด
- ทุกโมดูลต้องมี automated pytest + real-surface verification (HTTP curl, CLI run, และ headless browser check สำหรับ Next.js Demo) ก่อนถือว่าเสร็จ
```
