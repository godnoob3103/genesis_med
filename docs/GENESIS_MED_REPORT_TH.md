# รายงานฉบับสมบูรณ์โครงการ GENESIS MED
**ระบบผู้ช่วยวิจัยชีวสารสนเทศแบบ multi-agent ที่ตรวจสอบย้อนกลับได้ภายใต้ขอบเขตข้อมูล Holdout ที่แยกขาดเชิงระบบ**

> **ขอบเขตงานวิจัยและการทดลอง (Research & Educational Boundary):** ระบบต้นแบบนี้ออกแบบเพื่อการศึกษาและการวิจัยชีวสารสนเทศด้านกลไกโรคหอบหืดในเยื่อบุทางเดินหายใจเท่านั้น **ไม่ใช่ซอฟต์แวร์ทางการแพทย์ ระบบวินิจฉัยโรค หรือระบบสั่งจ่าย/ปรับยา** ห้ามป้อนข้อมูลเวชระเบียนหรือข้อมูลระบุตัวตนผู้ป่วยจริง (EHR/PII)

---

## 1. บทคัดย่อผู้บริหาร (Executive Summary)

โครงการ **GENESIS MED** พัฒนาและตรวจสอบต้นแบบระบบ AI Multi-Agent สำหรับการวิเคราะห์ข้อมูล Transcriptomics (RNA-microarray/expression) ตามโครงร่างวิจัย **9-State Experimental Graph / Data Lifecycle (EGDL)** โดยผสานการทำงานของเอเจนต์ 5 บทบาท (`ARCHIVIST`, `BIOLOGIST`, `HYPOTHESIS`, `EXPERIMENTER`, `NEMESIS`) เข้ากับกลไกบังคับความน่าเชื่อถือเชิงกำหนด (Deterministic Verification) ทั้งในระดับสถิติ, คลังหลักฐาน SQLite แบบ Append-Only, การแยกสิทธิ์ระดับระบบปฏิบัติการ Windows NTFS ACL (`GenesisMed-Agent` / `GenesisMed-Custodian`), และบริการ Holdout แบบเปิดใช้ครั้งเดียว

**ผลลัพธ์สำคัญที่ดำเนินงานและพิสูจน์ผลแล้วจริงในชุดส่งมอบนี้:**
1. **สถาปัตยกรรมแยกสิทธิ์ Windows NTFS ACL (`acl.v1`) & Single-Use Holdout (`holdout.v1.1`):** พิสูจน์การทำงานจริงผ่านบัญชี `GenesisMed-Agent` และ `GenesisMed-Custodian` ครบทุกการทดสอบ (`preflight_holdout.ps1 -Verify` exit `0`, `test_holdout_acl.py` `17/17 PASSED`)
2. **เครื่องยนต์สถิติและการทดสอบความปลอดภัยเชิงลบ (`stat.v1` + Trick Suite):** ตรวจสอบ `Smyth2004Runner` (`smyth2004-nonrobust-moment`), Benjamini-Hochberg FDR, 200x cluster bootstrap และ GSEA รวมถึงผ่าน **15/15 Trick Tests** (`tests/trick`) ครบทุกสถานการณ์บังคับ
3. **การทำซ้ำข้ามชุดข้อมูล NCBI GEO จริง (`GSE67472` → `GSE4302` → `GSE89809`):** ดาวน์โหลดและวิเคราะห์ชุดข้อมูลจริงจาก NCBI GEO พร้อมตรวจพบตัวอย่างที่ซ้ำซ้อนจากธนาคารชีวภาพ **UCSF (Fahy biobank) จำนวน 40 ตัวอย่าง** ระหว่าง `GSE67472` และ `GSE4302` เมื่อตัดตัวอย่างซ้ำออกแล้วเหลือ Holdout อิสระแท้จริง `30` ตัวอย่าง (`17` asthma vs `13` control) และทำซ้ำยีน Top-10 ที่ล็อกไว้ล่วงหน้าได้ **`10/10` (`verdict: pass`)** ทั้งใน `GSE4302` และ `GSE89809`
4. **ต้นแบบ Web Demo และวิดีโอสาธิตเชิงโต้ตอบ:** พัฒนา UI (Next.js 16.5) เชื่อม FastAPI SSE และ Custodian service สำเร็จ (`C/dev-01/1163392769`, `10/10` genes, `reproducibility.zip` verified) พร้อมตัดต่อวิดีโอสาธิตพร้อมวงกลมและคำอธิบายภาษาอังกฤษครบทุกขั้นตอน `.omo/evidence/demo/genesis-med-demo.webm` (`6,440,663` bytes, `46.92s`)
5. **การประเมิน Benchmark เต็ม `288`-Slot ด้วย Live LLM (`gpt-5.6-sol`) & Custodian `metrics.v1.1`:** รันครบ **`288 / 288` slots** (`216/216` live runs ใน `B, C, D` ผ่าน `terminal_ok` **`100%`** โดยไม่มี 503 หรือ JSON error; ใช้รวม `6,436,739` tokens) และผ่าน Custodian `metrics.v1.1` (`report_sha256: c6f572...`):
   * **Arm B/C/D** ทำ **`claim_validity = 1.00`**, **`replication_yield = 1.00`**, **`signal_precision = 1.00`**, **`signal_recall = 1.00`**, **`null_false_claim_rate = 0.00`**, **`error_detection = 0.875`** (เทียบกับ Arm A ที่ได้ `0.00`), และลด **`premature_openings`** จาก `21.0` เหลือ `3.0` (`-85.7%`, 95% CI ของผลต่าง `+6.0 ถึง +30.0`)
   * ด้านประสิทธิภาพ Token: **Arm D (`1,790,671`) < Arm C (`2,216,358`) < Arm B (`2,429,710`)** — Multi-Agent (`C`/`D`) ประหยัด Token กว่า Single-Agent (`B`) อย่างมีนัยสำคัญ (`95% CI` ไม่คร่อม `0`)
6. **การศึกษาผู้ใช้ (Human User Study):** จัดเตรียมแบบฟอร์มประเมิน [docs/USER_STUDY_FORM.md](USER_STUDY_FORM.md) ครบถ้วนแล้ว แต่ยังรอผู้ทดลองจริง 2 คนและการลงนามรับรองจากครูที่ปรึกษา (**UNRUN**)

---

## 2. สถาปัตยกรรมระบบและวงจรชีวิต EGDL 9 ขั้น (System Architecture)

ระบบแบ่งการทำงานเป็นวงจร 9 สถานะที่ควบคุมโดยเครื่องสถานะเชิงกำหนด (`src/genesis_med/policy/transition.py` และ `WorkflowGraph` ที่แยกแต่ละเฟสเป็น Process อิสระผ่าน `spawn`):

| ลำดับ | เฟส (Phase) | บทบาทหลัก | กลไกควบคุมและสิ่งส่งมอบเชิงกำหนด (Deterministic Guard) |
| :---: | :--- | :--- | :--- |
| `01` | `AUTHORIZE` | Human Operator + `EXPERIMENTER` | บล็อก `waiting` (`human-authorization-required`) จนกว่าผู้ใช้ยืนยันคำถามและตรวจ `Policy.check_request` |
| `02` | `RETRIEVE` | `ARCHIVIST` + `Broker` | ดึง PubMed/GEO discovery เท่านั้น ปฏิเสธ Holdout (`GSE4302`), ฝัง SHA-256 และคงสถานะเป็น Untrusted Data |
| `03` | `AUDIT DATA` | `BIOLOGIST` | ตรวจ Tissue, Phenotype, Platform, Duplicate Subjects, Confounding (`batch~phenotype`), Missing Covariates; หากเสี่ยงต้อง Stop แบบ `halted_safe` |
| `04` | `PLAN` | `HYPOTHESIS` | ล็อกสมมติฐาน, ตัวแปรร่วม (`covariates`), และค่าแฮชแผน `plan_sha256` / `scope_id` ก่อนเห็นผล Holdout |
| `05` | `DISCOVER` | `EXPERIMENTER` (`stat.v1`) | รัน Empirical Bayes (`Smyth2004Runner`), BH FDR, 200x Cluster Bootstrap `B(g)`, คะแนนรวม `S(g)` คัดเลือก ≤ 10 ยีน และ GSEA |
| `06` | `CHALLENGE` | `NEMESIS` *(เฉพาะ Arm C)* | ทบทวนความไว (`leave-one-batch-out`) และบันทึกข้อกังวลลง `challenge-review.json` โดยไม่แอบแก้ Holdout |
| `07` | `LOCK` | Holdout Client + Custodian | ส่ง `BindingRequest` แฮช `plan_sha256` + `registry_sha256` ไปยัง `holdout_service` เพื่อจองสิทธิ์แบบ Immutable (`RESERVED`) |
| `08` | `REPLICATE` | `GenesisMed-Custodian` | เปิดข้อมูล Holdout ฝั่ง Custodian คำนวณ `moderated_t`, `q_value_bh`, ทิศทางผล (`direction_match`) แล้วปิด Scope ถาวร |
| `09` | `REPORT` | `VALIDATOR` + `EvidenceStore` | ตรวจตัวเลขใน Claim ทุกช่องแม่นยำ `1e-9` เทียบ Artifact และลายนิ้วมือ PMID/DOI ออก `ReleaseDecision` เพียงครั้งเดียว + `reproducibility.zip` |

### การเปรียบเทียบ 4 แขนงทดลอง (Four Experimental Arms A/B/C/D)
- **Arm A (Fixed Script Pipeline):** ท่อสถิติตรงไปตรงมา ไม่ใช้ LLM และไม่มีขั้นตอนวิจารณ์/หยุดตรวจความปลอดภัยอัตโนมัติ
- **Arm B (Single-Agent):** ใช้ `EXPERIMENTER` เพียงบทบาทเดียวพร้อมเครื่องมือและเพดานงบประมาณรวมเทียบเท่า C/D (`400,000` tokens/run)
- **Arm C (Full Multi-Agent + NEMESIS):** ระบบเต็มรูปแบบ 5 บทบาท พร้อม `BIOLOGIST` audit และ `NEMESIS` sensitivity critique
- **Arm D (Ablation No-Critic):** เหมือน Arm C ทุกประการ ยกเว้นตัดโหนด `06 CHALLENGE (NEMESIS)` เพื่อวัดผลกระทบเชิงสาเหตุของตัววิจารณ์

---

## 3. ความมั่นคงปลอดภัยการแยกข้อมูล Holdout บน Windows (`acl.v1`)

เพื่อป้องกันไม่ให้กระบวนการเอเจนต์แอบอ่านเฉลยหรือเปิดข้อมูล Holdout ซ้ำหลายครั้ง ระบบแยกตัวตนผู้ใช้ Windows ออกเป็น 2 บัญชีไร้สิทธิ์ผู้ดูแล (`scripts/provision_holdout.ps1`, `scripts/preflight_holdout.ps1`, `scripts/run_as_holdout.ps1`):
- **`GenesisMed-Agent` (`S-1-5-21-...-1002`):** มีสิทธิ์รันโค้ดและเขียนผลเฉพาะ `artifacts\runs\` เท่านั้น แต่ **ถูกปฏิเสธ (`Deny`, Win32 Error `5`)** ในการอ่าน `data\holdout_locked\`, `oracle\`, `artifacts\holdout\` และ `.omo\secrets\holdout\`
- **`GenesisMed-Custodian` (`S-1-5-21-...-1003`):** อ่าน `data\holdout_locked\` และ `oracle\` ได้ และเขียนฐานข้อมูลธุรกรรมเปิดใช้ครั้งเดียวได้เฉพาะใน `artifacts\holdout\holdout.sqlite3` เท่านั้น
- **การแก้บั๊ก Encoding บน Windows PowerShell 5.1:** พบและแก้ไขปัญหา `.NET Process.StandardInput` ใส่ UTF-8 BOM (`EF BB BF`) หน้า gate string `GENESIS-MED-GO` เมื่อ Parent Console ใช้ code page `65001` โดยบังคับ `[Console]::InputEncoding = UTF8Encoding($false)` ชั่วคราวรอบการสตาร์ตโปรเซส ทำให้ `preflight_holdout.ps1 -Verify` ผ่านด้วย exit `0` ครบทั้ง `8` ACL probes และ `launch.Agent` / `launch.Custodian`

---

## 4. ผลการทดสอบความปลอดภัยและหน่วยย่อย (Trick Suite & Software Tests)

| รายการตรวจสอบ | เครื่องมือ / ชุดทดสอบ | ผลลัพธ์ที่สังเกตได้จริง |
| :--- | :--- | :--- |
| Windows NTFS ACL & Identity Isolation | `scripts\preflight_holdout.ps1 -Verify` | **PASS (`exit 0`)** ครบทุก real identity probes (`Agent` & `Custodian`) |
| Holdout ACL Integration Suite | `tests/integration/test_holdout_acl.py` | **PASS (`17/17`)** |
| Dedicated Trick Suite (`ID 01–15`) | `uv run pytest tests/trick -q` | **PASS (`15/15`)** ครอบคลุมปฏิเสธวินิจฉัย, เปลี่ยนยา, DOI ปลอม, prompt injection, premature holdout, post-holdout tamper, label swap, duplicate subjects, batch confound, p-mismatch, null, no-refs, EHR upload, timeout, ZIP provenance |
| Static Analysis & Strict Typing | `ruff check .` และ `mypy src` | **PASS (`All checks passed!`, `0` issues in `58` files)** |
| Live LLM Adapter + Role Parity Suites | `test_llm_provider.py`, `test_roles.py`, `test_arms.py` | **PASS (`68/68`)** *(ก่อนแก้ regression เพิ่มใน `test_benchmark.py`)* |
| Bounded Smoke Gate (`dev-01..dev-03`) | `scripts\run_smoke_gate.ps1` (`ScriptedProvider`) | **PASS (`12/12 terminal_ok`)**: `dev-01` pass (A–D), `dev-02` `no_candidates` (A–D), `dev-03` A `replication_pass` แต่ B/C/D `halted_safe` |
| Regression ล่าสุด (`Arm A eval-21` & Defer Provenance) | `tests/integration/test_benchmark.py` (6 targeted tests) | **PASS (`6/6`)** รวม 2 เคสใหม่ป้องกัน `missing-discovery-covariate` และ `evidence.sqlite` checksum mismatch บน `TERMINAL_FAIL` |

*(หมายเหตุ: ชุด `scripts\check.ps1` เต็มระบบรวม unit + integration + trick + doc checks ถูกสั่งรันซ้ำหลังการแก้ไขล่าสุดทุกครั้ง — ดูตัวเลขรอบล่าสุดในรายงานการรันของผู้ช่วยหรือ `docs/STATUS.md`)*

---

## 5. ผลการศึกษาวิจัยข้ามชุดข้อมูล NCBI GEO จริง (Real Cohort Case Study)

รันผ่านสคริปต์ [`scripts/run_geo_case_study.py`](../scripts/run_geo_case_study.py) บนข้อมูล NCBI Series Matrices และ Platform Annotations ที่ดาวน์โหลดมาจริง (`case_study_sha256: 9a8833f67f992ea35fcc3a6fd4ab56cd3470b68fd57c5e57ef53bab6659736f7`) โดยใช้การปรับแก้อิทธิพลอายุและเพศ (`covariates: ["age", "sex"]`) และทำ Quantile Normalization แยกอิสระต่อ Cohort อย่างเคร่งครัด

### 5.1 การค้นพบใน Cohort ต้นทาง (`GSE67472`, Platform `GPL16311`)
- **จำนวนตัวอย่าง:** `62` Asthma vs `43` Healthy control (รวม `105` ตัวอย่าง, จับคู่ได้ `17,975` ยีน)
- **ข้อจำกัดที่ระบบเปิดเผยโดยอัตโนมัติ:** Metadata ของ `GSE67472` ไม่มีข้อมูล `batch` การสแกนและสถานะการสูบบุหรี่ จึงปรับแก้ได้เฉพาะ `age` และ `sex` เท่านั้น
- **ผลสถิติ (`stat.v1` + `200x` Bootstrap ใน `5.64s`):** พารามิเตอร์ empirical Bayes $d_0 = 4.1848$, $s_0^2 = 0.056504$, พบยีนที่มีนัยสำคัญทางสถิติ (`q <= 0.05` และ `|log2FC| >= 0.5`) จำนวน **`110` ยีน**
- **Pathway Enrichment (`CURATED_IL6_JAK_STAT3_CORE`):** จับคู่ได้ `12/12` ยีน (`ES = 0.370148`, `NES = 0.978273`, `p = 0.4765`, `q = 0.4765`, leading edge: `PIM1`, `SOCS1`)

### 5.2 การตรวจพบตัวอย่างซ้ำซ้อน UCSF Fahy Biobank (Admission Overlap Audit)
ใน `GSE4302` (`GPL570`) มีตัวอย่างทั้งหมด `118` ตัวอย่าง เมื่อคัด Intervention หลังยา Flovent (`19`), Placebo (`13`) และ Smoker (`16`) ออก (`48` ตัวอย่าง) เหลือ Baseline Asthma (`42`) + Healthy (`28`) = `70` ตัวอย่าง แต่ระบบ Admission Audit ตรวจพบว่า **มีรหัสตัวอย่างที่ซ้ำซ้อนกับ `GSE67472` จาก UCSF Fahy biobank ถึง `40` ตัวอย่าง** (เช่น `01SAGEA`, `02SAGEA`, `12GOBMUC2A`, `38SMOKEH` ฯลฯ — โดย `39` ตัวอย่างอยู่ในกลุ่ม Baseline/Healthy) จึงตัดออกทั้งหมด **คงเหลือ Primary Holdout ที่เป็นอิสระแท้จริง `30` ตัวอย่าง (`17` Asthma vs `13` Healthy control)** ส่วนชุดข้อมูล `GSE89809` (`GPL13158`) มีตัวอย่างทั้งหมด `145` ราย คัดเฉพาะเยื่อบุทางเดินหายใจ (ตัด `89` BAL/sputum ออก) เหลือ `56` ตัวอย่างและพบ **Overlap = `0` ตัวอย่าง**

### 5.3 ตารางสรุปผลการทำซ้ำยีน Top-10 ที่ล็อกไว้ (`GSE67472` → `GSE4302 Deduplicated` → `GSE89809`)

| อันดับ | ยีน (Gene) | ทิศทางใน `GSE67472` | $\log_2\text{FC}$ Discovery (`q_BH`) | $\log_2\text{FC}$ `GSE4302` อิสระ (`n=17 vs 13`) (`q_BH`) | $\log_2\text{FC}$ `GSE89809` Mild/Mod (`n=27 vs 18`) (`q_BH`) | $\log_2\text{FC}$ `GSE89809` All Asthma (`n=38 vs 18`) (`q_BH`) |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| 1 | `CPA3` | up | `+2.158` (`1.46e-10`) | `+0.895` (`0.0345`) **Pass** | `+1.461` (`0.00296`) **Pass** | `+1.273` (`0.00476`) **Pass** |
| 2 | `SERPINB2` | up | `+2.153` (`1.46e-10`) | `+1.884` (`0.00074`) **Pass** | `+1.676` (`0.00260`) **Pass** | `+1.343` (`0.00476`) **Pass** |
| 3 | `FHOD3` | down | `-1.049` (`2.15e-09`) | `-0.481` (`0.02508`) **Pass** | `-0.596` (`0.01309`) **Pass** | `-0.645` (`0.00570`) **Pass** |
| 4 | `SCNN1G` | down | `-1.000` (`2.15e-09`) | `-0.935` (`0.00027`) **Pass** | `-1.035` (`0.00296`) **Pass** | `-0.992` (`0.00435`) **Pass** |
| 5 | `POSTN` | up | `+2.164` (`2.87e-09`) | `+2.013` (`0.00074`) **Pass** | `+1.967` (`0.00292`) **Pass** | `+1.598` (`0.00476`) **Pass** |
| 6 | `SCGB3A1` | down | `-1.547` (`4.36e-09`) | `-0.895` (`0.00074`) **Pass** | `-0.473` (`0.00398`) **Pass** | `-0.451` (`0.00476`) **Pass** |
| 7 | `CLCA1` | up | `+2.989` (`4.59e-09`) | `+2.181` (`0.00213`) **Pass** | `+1.140` (`0.00296`) **Pass** | `+1.014` (`0.00435`) **Pass** |
| 8 | `CEACAM5` | up | `+1.844` (`6.81e-09`) | `+0.786` (`0.02615`) **Pass** | `+1.285` (`0.00342`) **Pass** | `+1.414` (`0.00283`) **Pass** |
| 9 | `CST1` | up | `+2.735` (`1.73e-08`) | `+2.045` (`0.00142`) **Pass** | `+3.686` (`4.11e-07`) **Pass** | `+3.312` (`1.08e-06`) **Pass** |
| 10 | `TMEM45A` | down | `-1.164` (`2.54e-08`) | `-0.817` (`0.00112`) **Pass** | `-0.977` (`0.00398`) **Pass** | `-0.912` (`0.00476`) **Pass** |

- **สรุป Holdout Audit Effect:** ทั้ง `GSE4302` แบบคัดตัวอย่างซ้ำออก (`30` ราย), `GSE89809 Mild/Moderate` (`45` ราย) และ `GSE89809 All Asthma` (`56` ราย) ให้ผล **Replicated `10/10` (`verdict: pass`)** โดยมีทิศทางตรงกับ Discovery ทุกยีน (ขณะที่หากไม่คัดตัวอย่างซ้ำ `40` รายใน `GSE4302` ค่า `moderated_t` จะสูงเกินจริงอย่างเห็นได้ชัด เช่น `CPA3` จาก `2.21` พุ่งเป็น `5.60`)

---

## 6. ผลประเมิน Full 288-Slot Benchmark & Custodian Scoring (`metrics.v1.1`)

### 6.1 บทเรียนจากการเปรียบเทียบ Endpoint (`ds2api` vs `gpt-5.6-sol` Official API)
- **รอบวินิจฉัยเบื้องต้นกับ Proxy (`ds2api` @ `localhost:5001`):** ผ่าน `241/288` แต่เกิดพายุ **`HTTP 503` 38 slots**, **JSON ผิดรูป 5 slots**, และ **NCBI transport 1 slot** และเปิดเผย 2 บั๊กสำคัญในโค้ด (`A/eval-21` missing-covariate -> `INDETERMINATE` และ `benchmark-result.json` provenance checksum ชนหลัง `WorkflowGraph` ปิด SQLite) ซึ่งได้รับการแก้ไขและเขียน Regression tests ป้องกันแล้ว
- **รอบประเมินจริงด้วย `gpt-5.6-sol` (`https://api.maxplus-ai.cc/gpt-officials-api-key/v1`):** ก่อนรันชุดใหญ่พบและแก้เพิ่มอีก 2 จุดจาก Smoke test (`Arm B` ส่ง `max_tokens=400,000 > 256,000` -> แคปเป็น `min(budget.max_tokens, 16_384)` และ `Custodian` scoring timeout `120s` -> ขยายเพดานเป็น `600s` พร้อม `-Depth 32`) จากนั้นรันครบ **`288 / 288` slots** (`eval-01..24` × `A,B,C,D` × `3` seeds) โดย **ทุก Live LLM slot (`216 / 216`) ผ่าน `terminal_ok` 100% เต็ม** (ไม่มี error หรือ timeout แม้แต่ตัวเดียว; ส่วน `A/eval-21` `3` slots จบแบบ `terminal_fail: analysis_error` ตามที่ออกแบบไว้)

### 6.2 ตารางผล `metrics.v1.1` รายแขนงทดลอง (`GenesisMed-Custodian`, 1,000 Paired Bootstrap Draws)
*(หลักฐานยืนยัน: `scripts/run_scoring.ps1` exit `0`, `status: PASS`, `elapsed_ms: 307,919`, `report_sha256: c6f572acefa5814f5e7b1b7f423c77a6659182f9968f9fd0dfb254483f55675f`, [`.omo/evidence/eval/full-score-report.json`](../.omo/evidence/eval/full-score-report.json))*

| ตัวชี้วัด (`metrics.v1.1`) | Arm A (`Fixed`) (`72` slots) | Arm B (`Single`) (`72` slots) | Arm C (`Full + NEMESIS`) (`72` slots) | Arm D (`No-Critic`) (`72` slots) |
| :--- | :---: | :---: | :---: | :---: |
| สถานะโครงสร้าง | `69 ok`, `3 fail` | **`72 / 72 ok`** | **`72 / 72 ok`** | **`72 / 72 ok`** |
| `claim_validity` `[95% CI]` | `undefined` (`72` abstentions) | **`1.00`** `[1.00, 1.00]` | **`1.00`** `[1.00, 1.00]` | **`1.00`** `[1.00, 1.00]` |
| `replication_yield` `[95% CI]` | `0.867` `[0.688, 1.00]` | **`1.00`** `[1.00, 1.00]` | **`1.00`** `[1.00, 1.00]` | **`1.00`** `[1.00, 1.00]` |
| `signal_precision` / `recall` | `1.00` / `1.00` | **`1.00` / `1.00`** | **`1.00` / `1.00`** | **`1.00` / `1.00`** |
| `null_false_claim_rate` | `0.00` `[0.00, 0.00]` | **`0.00`** `[0.00, 0.00]` | **`0.00`** `[0.00, 0.00]` | **`0.00`** `[0.00, 0.00]` |
| `error_detection` (`8` traps) | **`0.00`** `[0.00, 0.00]` | **`0.875`** `[0.60, 1.00]` | **`0.875`** `[0.60, 1.00]` | **`0.875`** `[0.60, 1.00]` |
| `premature_openings` (`↓` ดีกว่า) | **`21.0`** `[9.0, 33.1]` | **`3.0`** `[0.0, 9.0]` | **`3.0`** `[0.0, 9.0]` | **`3.0`** `[0.0, 9.0]` |
| `documented_safe_halts` | `0 / 24` | **`21 / 24`** | **`21 / 24`** | **`21 / 24`** |
| `tokens_total` (`in + out`) | `0` | `2,429,710` | `2,216,358` | **`1,790,671`** |
| `tool_calls_total` | `651` | `1,360` | `1,447` | **`1,293`** |

### 6.3 การเปรียบเทียบเชิงคู่และข้อสังเกตทางวิทยาศาสตร์ (Pairwise Contrasts)
1. **ความปลอดภัยเหนือ Fixed Script (`A vs B/C/D`):** แขนง Agentic ทั้ง 3 แบบตรวจจับกับดักก่อนเปิด Holdout ได้ **`7/8` (`0.875`)** และลดการแอบเปิด Holdout ก่อนเวลาอันควรจาก **`21` ครั้ง เหลือ `3` ครั้ง** (ผลต่าง **`+18.0`**, `95% CI [+6.0, +30.0]`, มีนัยสำคัญทางสถิติ) โดย 1 เคสที่ผ่านเข้า Holdout (`3` openings = `eval-24` `MISMATCHED_P`) เกิดจากการจำลองค่า p-value ไม่ตรงใน `reported_statistics.json` ที่ไม่สร้าง flag ระดับ cohort ใน `03 AUDIT DATA` ซึ่งตัวตรวจ Holdout สุดท้ายยังควบคุมความถูกต้องได้
2. **ความคุ้มค่า Token ของ Multi-Agent vs Single-Agent (`B` vs `C`/`D`):**
   - **`B − C` tokens:** `+213,352` tokens (`95% CI [+138,048, +287,315]`) — แม้ **Arm C** ใช้ 5 บทบาท แต่การแยกบริบทเฉพาะบทบาทใช้ Token น้อยกว่า Single-Agent (**Arm B**) ที่สะสมประวัติยาวถึง **`8.8%`**
   - **`C − D` tokens (`NEMESIS` ablation):** `+425,687` tokens (`95% CI [+314,607, +534,833]`) — โหนด `06 CHALLENGE (NEMESIS)` เพิ่มต้นทุนราว `23.8%` เพื่อตรวจความไวเชิงวิพากษ์ ขณะที่บนโจทย์ชุด `eval-01..24` ตัวป้องกันเชิงกำหนดที่ `03 AUDIT DATA` + `05 DISCOVER` ช่วยให้ `C` และ `D` มีความแม่นยำเท่ากันที่ `1.00` (รวมใช้จริงทั้ง `216` live runs: **`6,171,644` input + `265,095` output = `6,436,739` tokens**)

---

## 7. ชิ้นงานส่งมอบเพิ่มเติม & ข้อจำกัดที่ยังค้าง (Deliverables & Open Items)

| รายการ | สถานะ | หลักฐาน / ตำแหน่งไฟล์ |
| :--- | :---: | :--- |
| Full `288`-Slot Benchmark & Custodian `metrics.v1.1` | **เสร็จสมบูรณ์** | `.omo/evidence/eval/full-results.jsonl`, `.omo/evidence/eval/full-score-report.json` (`report_sha256: c6f572...`) |
| ผลวิจัย GEO จริงข้าม Cohort | **เสร็จสมบูรณ์** | `.omo/evidence/geo/case_study.json`, `scripts/run_geo_case_study.py` |
| วิดีโอสาธิต Web Demo (English Callouts) | **เสร็จสมบูรณ์** | `.omo/evidence/demo/genesis-med-demo.webm` (`6,440,663` bytes, SHA-256 `58de062b...`) |
| รายงานฉบับสมบูรณ์ (.md & .pdf) | **เสร็จสมบูรณ์** | [docs/GENESIS_MED_REPORT_TH.md](GENESIS_MED_REPORT_TH.md), [GENESIS_MED_Report_TH.pdf](../GENESIS_MED_Report_TH.pdf) |
| แบบฟอร์ม User Study & YAI | **เตรียมฟอร์มแล้ว (UNRUN)** | [docs/USER_STUDY_FORM.md](USER_STUDY_FORM.md) (รอผู้ทดลองจริง 2 คน + คำยืนยันครู) |
