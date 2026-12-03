# 🛠️ Guide 01: Setting Up a Research Pipeline via Django Admin

This guide provides a comprehensive walkthrough for researchers, project leads, and innovation managers setting up a Systematic Literature Review (SLR) and competitive technology scouting project using the **Schwarz Research Intelligence (SRI) Admin Portal**.

---

## 🌐 Quick Access
* **Web Application**: [https://research-scanner.schwarz/](https://research-scanner.schwarz/) *(or [Cloud Foundry mirror](https://sri-prod.apps.01.cf.eu01.onstackit.cloud/))*
* **Admin Portal URL**: [https://research-scanner.schwarz/admin/](https://research-scanner.schwarz/admin/) *(or [Cloud Foundry mirror](https://sri-prod.apps.01.cf.eu01.onstackit.cloud/admin/))*
* **Credentials**: Use your assigned Enterprise Single Sign-On (SSO) or administrative credentials (`admin` / `schwarz123!`).

![SRI Admin Login Screen](./images/01_login_page.png)
*Figure 1: SRI Enterprise Single Sign-On and Administration Login Portal.*

---

## 🗺️ Setup Workflow Overview

Setting up a complete intelligence pipeline involves 6 straightforward steps:

```
┌───────────────────────────────────────────────────────────────────────────────────────────────────────┐
│                                 6-STEP PIPELINE CONFIGURATION IN ADMIN                                │
└───────────────────────────────────────────────────────────────────────────────────────────────────────┘

 ┌─────────────────────┐       ┌─────────────────────┐       ┌─────────────────────┐
 │  1. Create Workspace│ ────► │  2. Add Team & Subs │ ────► │  3. Set Scrapers    │
 │  • Set Project Name │       │  • Grant User Roles │       │  • Query ArXiv/Lens │
 │  • Dual Criteria    │       │  • Email Digests    │       │  • Set Fetch Limits │
 └─────────────────────┘       └─────────────────────┘       └─────────────────────┘
                                                                        │
                                                                        ▼
 ┌─────────────────────┐       ┌─────────────────────┐       ┌─────────────────────┐
 │  Ready for Launch!  │ ◄──── │  6. Export / Import │ ◄──── │  4. Define Targets  │
 │  • Launch Agent     │       │  • Sync Staging->Prd│       │  • Custom JSON Spec │
 │  • Realtime Tracker │ ◄──── │  • Overwrite Choice │ ◄──── │  • Exit Metrics     │
 └─────────────────────┘       └─────────────────────┘       └─────────────────────┘
                                          ▲                             ▲
                                          │     ┌─────────────────────┐ │
                                          └──── │  5. Scoring Formula │ ┘
                                                │  • Python AST Math  │
                                                └─────────────────────┘
```

![SRI Admin Dashboard](./images/02_admin_dashboard.png)
*Figure 2: Production Django Admin Dashboard highlighting Workspaces, Scrapers, Extraction Definitions, and Pipeline Runs.*

---

## 📋 Step 1: Create a Research Workspace

A **Workspace** is an isolated research initiative with dedicated inclusion/exclusion criteria, extraction rules, and signal scoring logic.

![Workspaces List View](./images/03_workspaces_list.png)
*Figure 3: Active Workspaces list in SRI Admin.*

1. Log into the [SRI Admin Portal](https://research-scanner.schwarz/admin/).
2. Under the **Research Intelligence** section, click **Workspaces** ➡️ **+ Add Workspace** (or edit an existing one).
3. Fill in the core project metadata:
   * **Name**: `Quantum Computing in Logistics & Supply Chain 2026`
   * **Reasoning Effort**: `medium` *(Chain of Thought thinking token budget for Gemini 3.8 Flash)*.

![Add Workspace Form](./images/04_add_workspace_form.png)
*Figure 4: Workspace creation form defining project scope and reasoning effort.*

![Workspace Detail & Criteria Configuration](./images/04_workspace_detail.png)
*Figure 5: Workspace configuration page with dual-stage screening criteria and Python signal score formula.*

### 🎯 Configuring Dual-Stage Screening Criteria
SRI uses a two-stage screening funnel to save time and compute costs.

#### A. Stage 1: Abstract Screening Criteria & Dynamic Prompting (Fast Filter)
Evaluated strictly against paper titles and abstracts before downloading PDFs.
* **Abstract Acceptance Criteria**:
  ```text
  Accept papers presenting quantum algorithms (VQE, QAOA, quantum annealing, or fault-tolerant gate-based approaches) applied to combinatorial optimization in supply chain, logistics, vehicle routing, or inventory management.
  ```
* **Abstract Rejection Criteria**:
  ```text
  Reject pure hardware physics papers without algorithmic application, purely classical heuristic benchmarks, survey papers with no novel methodology, or non-peer-reviewed opinion pieces.
  ```
* **Abstract Screening System Prompt** *(optional)*: Custom system instructions defining the AI screener's persona, strictness, and evaluation rules. If left blank, SRI uses the built-in screening system prompt.
* **Abstract Screening User Prompt Template** *(optional)*: Custom prompt template injected per candidate paper. Supports placeholders `{title}`, `{abstract}`, `{acceptance_criteria}`, and `{rejection_criteria}`. If left blank, the default template is used.
* **Abstract Screening Response Schema** *(optional)*: Custom JSON Schema enforcing structured output fields from the LLM (e.g., `passed` boolean, `decision_category`, `reasoning`, `confidence`). If left blank, the standard screening schema is used.
* **Abstract Screening Exit Metric** *(optional)*: Metric key (e.g., `abstract_score`) exposed from the Stage 1 screening JSON output for downstream `signal_score_code` formulas and matrix display.

#### B. Stage 2: Full-Text Screening Criteria & Dynamic Prompting (Deep Multimodal Verification)
Evaluated directly against the raw full-length PDF document (or extracted Markdown) using multimodal Gemini 3.8 Flash (or configured OpenRouter model).
* **Full-Text Acceptance Criteria**:
  ```text
  Accept only if the full paper provides explicit mathematical formulations of the problem, reports concrete quantum circuit depths or simulation benchmark results, and compares performance against classical state-of-the-art baselines.
  ```
* **Full-Text Rejection Criteria**:
  ```text
  Reject if the paper only mentions logistics as an abstract future possibility, lacks experimental or simulation data, or is behind an impenetrable paywall.
  ```
* **Full-Text Screening System Prompt** *(optional)*: Custom system instructions for deep full-text evaluation. Defaults to the built-in full-text screening system prompt if left blank.
* **Full-Text Screening User Prompt Template** *(optional)*: Custom prompt template for full-text evaluation. Supports placeholders `{title}`, `{abstract}`, `{full_text}`, `{acceptance_criteria}`, and `{rejection_criteria}`. Defaults to the built-in template if left blank.
* **Full-Text Screening Response Schema** *(optional)*: Custom JSON Schema defining the structured full-text screening output fields. Defaults to the standard full-text screening schema if left blank.
* **Full-Text Screening Exit Metric** *(optional)*: Metric key exposed from Stage 2 output for downstream `signal_score_code` calculations.

#### C. Engine, Provider & Processing Policies
* **LLM Provider**: `google` *(Default Google GenAI / Vertex AI)* or `openrouter` *(Multi-vendor model gateway supporting Gemini, Llama, Claude, GPT, DeepSeek, and Qwen)*.
* **Screening LLM Model**: `google/gemini-3.8-flash` *(Recommended default for ultra-fast, cost-effective multimodal analysis)*.
* **OCR Provider**: `None` *(Leave as `None` to pass native PDF binaries directly into Gemini's native multimodal visual reasoning engine; select `pypdf`, `mistral`, or `gemini` only if raw Markdown text layout is required)*.
* **Reprocess Existing**: `False` *(Default workspace policy. If checked/True, pipeline runs default to re-evaluating and re-screening existing workspace papers even if no new papers are found)*.
* **Skip Abstract Screening**: `False` *(If checked/True, bypasses Abstract Screening and routes all ingested candidate papers directly to deep Full-Text Screening)*.

#### D. Monthly Quotas & Budgets (Workspace-Level)
All quota limits are enforced at the **workspace level** (across all runs and team members in that workspace) rather than per individual user:
* **Monthly Token Limit**: Hard monthly ceiling on total LLM tokens (`tokens_in + tokens_out`) consumed across all runs in this workspace (e.g., `10000000`). When reached, new LLM calls are blocked until the next monthly reset.
* **Monthly USD Limit**: Hard monthly spending ceiling in USD (e.g., `50.00`). Costs are also converted and tracked in EUR in the usage ledger (`DailyExchangeRate`). When reached, new LLM calls are blocked until the next monthly reset.
* **Quota Reset Month & Usage Counters**: Read-only audit fields (`quota_reset_month`, `tokens_in_consumed_this_month`, `tokens_out_consumed_this_month`, `tokens_consumed_this_month`, `usd_spent_this_month`) automatically maintained by the ledger.

Click **Save and continue editing**.

---

## 👥 Step 2: User Management, MCP API Keys, Subscribers & Workflow Schedules

Manage platform users and permissions, issue scoped MCP API Keys, assign workspace roles, and establish automated recurring review schedules.

### Creating Users & Configuring Staff / Superuser Status
1. In the Admin sidebar under **Authentication and Authorization**, click **Users** ➡️ **+ Add User**.
2. Enter the **Username** and initial **Password**, then click **Save and continue editing**.
3. Scroll to the **Permissions** section to configure account privileges:
   * **Active**: Designates whether this account can log in. Uncheck to deactivate a user without deleting historical audit records.
   * **Staff status**: Grants permission to log into the **Django Admin Portal** (`/admin/`). Users without Staff status can only authenticate against the frontend web application and REST API.
   * **Superuser status**: Grants full, unrestricted administrative permissions across all workspaces, models, and **MCP API Keys** (`Api keys` is visible in Django Admin exclusively to Superusers).
     > **Security Recommendation:** Keep only **1–2 Superuser accounts** in production. For regular team members, grant workspace-scoped roles (`Admin`, `Manager`, `Researcher`) via **Workspace Members** below rather than Superuser status.

### Managing MCP API Keys (Superuser Only)
Programmatic clients (Claude Code, Cursor, Antigravity IDE, or custom FastMCP agents) authenticate against the FastMCP server (`/mcp/` / SSE) using scoped **API Keys**.

1. In the Admin sidebar under **Research Intelligence**, click **Api keys** ➡️ **+ Add api key** *(visible only to Superusers)*.
2. Configure the key fields:
   * **Name**: Descriptive label (e.g., `Quantum Lab MCP Client`).
   * **Key id**: Public API Key identifier (auto-generated on save if left blank).
   * **Is active**: Controls whether the key is accepted by the MCP server.
   * **Scopes**: JSON list of permitted MCP capabilities. Every MCP tool enforces `check_scope()` against this list. Below is the complete reference of all supported scope values:

     | Scope Value | Access Granted | Typical Use Case |
     | :--- | :--- | :--- |
     | `"*"` | Wildcard — unrestricted access to all MCP tools | Trusted internal IDE / admin automation |
     | `"workspaces:read"` | List workspaces, view scorecards, papers, extractions, chat, and activity logs | Read-only analyst / BI client |
     | `"workspaces:write"` | Create/update workspaces, manage members, extraction definitions, and scoring formulas | Workspace setup & configuration |
     | `"runs:read"` | Inspect pipeline run statuses, component runs, and agent process telemetry | Monitoring & observability dashboards |
     | `"runs:write"` | Trigger, pause, resume, or abort pipeline runs and individual stages | CI/CD or scheduled pipeline runner |
     | `"scrapers:read"` | List and inspect upstream literature scrapers | Configuration auditing |
     | `"scrapers:write"` | Create, update, and configure upstream literature scrapers | Automated source onboarding |
     | `"prompts:read"` | Read screening and narrative reporting prompt templates | Prompt review & versioning |
     | `"prompts:write"` | Update screening and narrative reporting prompt templates | Prompt tuning workflows |

     **Common Scope Examples:**
     * Full access (default):
       ```json
       ["*"]
       ```
     * Read-only research & monitoring client:
       ```json
       ["workspaces:read", "runs:read", "scrapers:read", "prompts:read"]
       ```
     * Pipeline runner (can inspect workspaces and trigger/monitor runs, without modifying prompts or scrapers):
       ```json
       ["workspaces:read", "runs:read", "runs:write"]
       ```
   * **User** & **Workspace**: Binds the key to an owning **User** (required) and an optional single **Workspace** (`ForeignKey`).
     * **Single workspace**: Select a specific **Workspace** in the dropdown to bind the key directly to that workspace as its default context.
     * **Multiple specific workspaces (subset of workspaces)**: The `APIKey` model supports only one optional `Workspace` field rather than a multi-select list. To grant a key access to **a specific subset of workspaces** (e.g., 2 or 3 workspaces, not 1 and not all):
       1. Create a dedicated service **User** (non-superuser) and add it via **Workspace Members** only to those target workspaces (with the desired `Admin`, `Manager`, or `Researcher` role).
       2. Create the **API Key** under that service **User** and leave the **Workspace** field blank (`---------`).
       3. Because every MCP tool enforces `check_workspace_access(user, workspace_id)`, the key can access all workspaces where its owning user is a member, and is blocked from all others.
     * **All workspaces**: Bind the key to a **Superuser** (or a user added to all workspaces) and leave **Workspace** blank. Alternatively, create separate API Keys when you need distinct secrets or scopes per workspace.
   * **New Secret Key** *(optional)*: Enter a custom secret or leave blank to auto-generate a cryptographically random secret on creation.
   * **Generate Secret (`⚡ Generate & Show New Secret`)**: Rotates an existing key's secret immediately.
3. Click **Save**.
   > **One-Time Secret Visibility:** Plaintext secrets are displayed **only once** in the confirmation banner upon creation or rotation and are stored solely as one-way SHA-256 hashes (`Hashed secret`). Store the secret immediately in your secret manager; if lost, use **Generate & Show New Secret** to rotate it, or select keys and run **Revoke selected API Keys** to disable compromised credentials.

### Adding Team Members to a Workspace
1. Scroll down to the **Workspace Members** inline table (or navigate to **Workspace Members** in the sidebar).
2. Click **+ Add another Workspace Member**:
   * **User**: Select the team member's username or email.
   * **Role**:
     * `Admin`: Full rights to modify criteria, delete runs, and manage members.
     * `Manager`: Can launch runs, edit scrapers, and update extraction definitions.
     * `Researcher`: Read-only access to scorecards, chat explorer, and downloads.

### Adding Notification Subscribers
Keep executive stakeholders informed automatically upon pipeline completion:
* In the **Workspace Subscribers** inline table, add the email addresses of stakeholders and choose their **Subscription Type**:
  * `Result Report (Scorecard & Findings)`: Receives parameter scorecards and top papers.
  * `Pipeline Errors (Failure Alerts)`: Receives alerts if an issue occurs.
  * `Pipeline Status (Execution Digest)`: Receives step progress reports.
  * `All Notifications (Full Broadcast)`: Full broadcast of all run events.

### Configuring Automated Workflow Schedules
Establish autonomous recurring runs:
* In the **Workflow Schedules** inline table, click **+ Add another Workflow Schedule**:
  * **Name**: e.g., `Daily 3pm Ingestion` or `Weekly Deep Tech Review`.
  * **Frequency**: `Daily`, `Weekdays (Mon-Fri)`, `Weekly`, `Monthly`, `Custom Cron`, or `One-Off`.
  * **Reprocess Existing**: Optionally enable reprocessing for this scheduled job.
  * **Limit & Date Range**: Restrict candidate paper count and publication date window per run.

---

## 🔍 Step 3: Configure Academic Scrapers

Scrapers define what academic databases to search and what query strings to execute during Step 1 of the pipeline.

![Scrapers List](./images/05_scrapers_list.png)
*Figure 6: Active Scrapers configured across ArXiv, OpenAlex, and Lens.*

1. In the Admin sidebar, click **Scrapers** ➡️ **+ Add Scraper** (or use the inline section on the Workspace page).

![Add Scraper Form](./images/05b_add_scraper_form.png)
*Figure 7: Scraper configuration form with query, candidate limits, lookback days, and provider selection.*

2. Set the configuration:
   * **Workspace**: Select your workspace.
   * **Provider**:
     * `arxiv` — ArXiv e-Prints (Physics, CS, Math, Quant-Bio).
     * `openalex` — Global bibliographic catalog across 250M+ scientific works.
     * `google_patents` — Global patent search and PDF/metadata retrieval via **SerpApi** (`google_patents` / `google_patents_details`).
     * `lens` — Scholarly literature and global patent databases.
   * **API Key** *(optional)*: Optional per-scraper API key (e.g., SerpApi key for `google_patents` or Lens API key); falls back to server environment configuration if omitted.
   * **Search Query**:
     * *For ArXiv*: `cat:quant-ph AND (all:"supply chain" OR all:"vehicle routing" OR all:"logistics")`
     * *For OpenAlex*: `quantum computing logistics vehicle routing optimization`
     * *For Google Patents*: `"quantum error correction" OR "surface code" OR "logical qubit"`
   * **Limit**: `100` *(Target number of candidates to fetch)*.
   * **N Last Days**: `7` *(Default lookback window in days when running search without explicit start/end dates. Defaults to 7)*.
   * **Extra N Days**: `0` *(Additional lookback days subtracted from `start_date` per scraper to compensate for provider indexing lag — e.g., set `75` or `90` for `google_patents` while keeping `n_last_days=7` for ArXiv/OpenAlex)*.
   * **Is Active**: `Checked` (True).
3. Click **Save**.

---

## 📊 Step 4: Define Dynamic Parameter Extraction Targets

Extraction definitions tell the AI what specific parameters, KPI values, and technology metrics to extract from full-text papers that pass dual-stage screening.

![Extraction Definitions List](./images/06_extraction_definitions_list.png)
*Figure 8: Extraction Definitions configured with exit metrics and custom LLM schemas.*

1. Navigate to **Extraction Definitions** ➡️ **+ Add Extraction Definition** (or edit an existing one).

![Add Extraction Definition Form](./images/06b_add_extraction_def_form.png)
*Figure 9: New Extraction Definition creation modal.*

![Extraction Definition Schema Editor](./images/06b_extraction_def_detail.png)
*Figure 10: JSON Schema and System Prompt editor for structured parameter extraction.*

2. Example Target 1 (Domain-Specific Example): **Strategic Fit & Application Scope**
   > **Note:** The `User Prompt Template` and `Response Schema` below are **domain-specific examples**. Extraction definitions are **universally customizable** for any research domain using the standard template placeholders (`{{paper_title}}`, `{{abstract}}`, `{{full_text}}`).
   * **Name**: `Schwarz Strategic Fit`
   * **Exit Metric**: `fit_score` *(Unique key for matrix display and scoring)*
   * **System Prompt**:
     ```text
     You are an expert technology scout for the Schwarz Group. Evaluate how directly applicable this research is to enterprise retail, supply chain logistics, and automated warehousing. Assign a fit_score from 1 (irrelevant) to 10 (immediately actionable).
     ```
   * **User Prompt Template**:
     ```text
     Evaluate the following paper for enterprise logistics application:
     Title: {{paper_title}}
     Abstract: {{abstract}}
     Full Text: {{full_text}}
     ```
   * **Response Schema (JSON Schema)**:
     ```json
     {
       "type": "object",
       "properties": {
         "fit_score": { "type": "number", "minimum": 1, "maximum": 10 },
         "primary_use_case": { "type": "string" },
         "algorithmic_family": { "type": "string", "enum": ["QAOA", "VQE", "Quantum Annealing", "Fault-Tolerant Gate", "Hybrid"] },
         "scalability_assessment": { "type": "string" },
         "verbatim_quote": { "type": "string" }
       },
       "required": ["fit_score", "primary_use_case", "algorithmic_family", "verbatim_quote"]
     }
     ```

3. Example Target 2: **Technology Readiness Level (TRL)**
   * **Name**: `TRL Assessment`
   * **Exit Metric**: `trl_level`
   * **Response Schema**:
     ```json
     {
       "type": "object",
       "properties": {
         "trl_level": { "type": "number", "minimum": 1, "maximum": 9 },
         "experimental_validation": { "type": "string" },
         "hardware_platform_used": { "type": "string" },
         "qubit_count": { "type": "integer" }
       },
       "required": ["trl_level", "experimental_validation"]
     }
     ```

---

## 🧮 Step 5: Configure Custom Python Signal Score Code

SRI enables you to write custom Python mathematical ranking formulas to prioritize papers automatically based on extracted parameters.

1. In your Workspace edit page, locate the **Signal Score Code** field.
2. Enter your custom mathematical AST formula. Extracted parameters are automatically exposed as sanitized `snake_case` variables:

```python
# Weighted composite calculation combining Strategic Fit, TRL, and Novelty
# Minimum TRL gating: Projects below TRL 2 receive zero priority
if trl_level < 2:
    return 0.0

# Base calculation
score = (0.5 * fit_score) + (0.3 * novelty_score) + (0.2 * (trl_level * 1.1))

# High-qubit bonus multiplier
if qubit_count and qubit_count >= 50:
    score *= 1.15

return round(min(10.0, score), 2)
```

3. Click **Save**.

---

## 📦 Step 6: Export & Import Configurations (Staging ➔ Production Sync)

When you design, test, and fine-tune a workspace on **Staging**, you can seamlessly export and import the entire configuration to **Production**:

### Exporting from Staging
1. On Staging Admin, go to **Workspaces**.
2. Check the box next to your workspace(s).
3. Under the **Action** dropdown, select **📦 Export Workspace Configuration (JSON)** and click **Go**.
4. A complete `.json` configuration file is downloaded to your computer containing:
   * Dual-stage screening criteria & dynamic prompts
   * All Extraction Definitions and JSON schemas
   * Scrapers and search queries
   * Subscribers and email alerts
   * Custom Python Signal Score AST formulas

### Importing to Production
1. On Production Admin, go to **Workspaces**.
2. Click the green **📥 Import Configuration** button in the top right.
3. Upload the `.json` file (or paste JSON content directly).
4. Choose the overwrite mode:
   * **YES — Overwrite & Fine-Tune Existing Items** *(Recommended)*: Updates existing workspace rules, criteria, and extraction definitions in-place without losing paper history or run data.
   * **NO — Do Not Overwrite (Skip Existing Items)**: Only creates new workspaces and items.
5. Click **📥 Import / Apply Configuration**.

---

## ⚡ Quick Actions Reference (Setup & Configuration Menus)

Each Django Admin changelist includes an **Action** dropdown for bulk operations on selected rows:

### Workspaces
| Quick Action | What It Does |
| :--- | :--- |
| **🚀 Launch Autonomous Agent (Standard - Skip Duplicates)** | Starts a new `ResearchAgentProcess` and `PipelineRun` for the selected workspace(s), automatically skipping papers already processed in prior runs. |
| **🔄 Launch Autonomous Agent (Reprocess All Workspace Papers)** | Launches a new run with `reprocess_existing=True`, re-evaluating all previously ingested papers against updated screening criteria or extraction schemas. |
| **📦 Export Workspace Configuration (JSON)** | Downloads a portable `.json` bundle containing workspace prompts, screening criteria, extraction definitions, scrapers, and signal score code. |
| **📥 Import Configuration (JSON File / Paste)** | Opens the configuration import form to create or overwrite workspaces from an exported `.json` bundle. |

### Extraction Definitions
| Quick Action | What It Does |
| :--- | :--- |
| **⬆️ Move selected definitions up** | Shifts the selected definition(s) one position earlier in the workspace's display and scoring order. |
| **⬇️ Move selected definitions down** | Shifts the selected definition(s) one position later in the workspace's display and scoring order. |

### Workflow Schedules
| Quick Action | What It Does |
| :--- | :--- |
| **🚀 Trigger Selected Schedules Now** | Immediately enqueues a pipeline run for each selected schedule without waiting for its next cron window. |
| **▶️ Activate / Resume Selected Schedules** | Sets `is_active=True` so Celery Beat resumes triggering the selected recurring schedules automatically. |
| **⏸️ Pause Selected Schedules** | Sets `is_active=False` to temporarily halt recurring scheduled runs without deleting the schedule configuration. |

### API Keys
| Quick Action | What It Does |
| :--- | :--- |
| **Revoke selected API Keys** | Immediately deactivates (`is_active=False`) the selected MCP/REST API keys so they can no longer authenticate requests. |

---

## 🎉 Workspace Ready for Ingestion!

Your workspace is now fully configured. Next steps:
* To run your first autonomous review from the UI, see **[Guide 03: Running Pipelines via Admin](./03_running_pipeline_admin.md)**.
* To launch and monitor reviews via Claude Code or MCP, see **[Guide 04: Running Pipelines via MCP](./04_running_pipeline_mcp.md)**.
