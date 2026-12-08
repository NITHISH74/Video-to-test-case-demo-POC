# Connecting Azure AI Video Indexer to VS Code — Access Analysis

Research date: **2026-11-25**. Every Azure statement below is from Microsoft Learn; links at
the end. Code shipped alongside this document: `video_indexer.py`, `vi_insights.py`.

---

## The short answer first

**There is no API key for a Video Indexer resource.** No key, no endpoint string, no connection
string. That is the single most useful thing to know, and it explains most of the confusion.

VI needs **two credential hops**:

```
you (VS Code)
   │  hop 1: Microsoft Entra ID identity        <- az login, or an app registration
   ▼
ARM control plane (management.azure.com)
   │  hop 2: short-lived VI access token        <- POST .../generateAccessToken
   ▼
VI data plane (api.videoindexer.ai)             <- upload, poll, fetch insights
```

Microsoft's own words:

> "AVI requires a short-lived access token on every data-plane call. The token is **not
> directly retrievable from Microsoft Entra ID**. An intermediate exchange against the Azure
> Resource Manager (ARM) control plane is required."

And on the older flow:

> "You cannot get the token using the subscription key." — Microsoft Q&A, VI resource question

---

## The blocker you need to hear plainly

**If your manager cannot grant you access, no amount of VS Code configuration will make this
work.** That is not a tooling limitation I can code around, and it is better you know now than
after a week of fighting 403s.

Here is why. Hop 1 authenticates **you** — `az login` proves who you are. It does not grant you
anything. What you may do is decided by **RBAC on the resource**, and that permission lives
entirely on the resource side. If your identity has no role:

| What you try | What you get |
|---|---|
| `az login` then generate a token | **403** on `generateAccessToken` |
| `DefaultAzureCredential` (the same thing) | **403** |
| The developer-portal subscription key | **`ARM_ACCOUNT_MUST_BE_MANAGED_BY_ARM`** |
| Any client-side trick | **403**, consistently |

The developer-portal key error is worth memorising, because it is the trap most people fall
into. It means: *this resource was created in the portal, so it is ARM-managed; the classic
API-Management auth path does not apply to it.* Subscription keys belong to classic accounts,
and classic accounts were retired on **30 June 2024**.

So the honest framing is: **"no portal access" is not the problem. "No role on the resource"
is the problem, and only the resource owner can fix it.**

---

## What actually unblocks you — ranked by how little your manager has to do

Each of these is something your manager **can** do even if they cannot give you portal access
as a human. Send them this list.

### Option 1 — a pre-generated access token (2 minutes, no portal access needed)

The resource Overview blade has a **Management API** tab:

> "Use the **Management API** tab to manually generate access tokens for the account. This
> token can be used to authenticate API calls for this account. **Each token is valid for one
> hour.**" — Create a VI account

They pick `Contributor` + scope `Account`, click Generate, and paste you the string.

You set one variable and you are unblocked immediately:

```bash
AZURE_VI_ACCESS_TOKEN=<paste>
```

**Catch:** it expires in 1 hour. Fine for developing and testing the integration today, useless
for a pipeline. Ask for one now so you can build, and ask for Option 2 or 3 for the long term.

### Option 2 — Reader role on the resource (the proper fix, 1 minute for them)

> "Ask them to go to the Video Indexer resource → **Access control (IAM)** → **Add role
> assignment** → **Reader** → assign to your email."

This requires `Owner` or `User Access Administrator` on the resource. If your manager created
it, they have it. Note the portal's **Video Indexer "invite users"** feature does **not** work
for ARM accounts — it was disabled when accounts moved to ARM. RBAC is the only path.

With Reader in place, `az login` + the ARM exchange works, and tokens auto-renew.

### Option 3 — an app registration with client credentials (best for a service)

> "an app registration with Video Indexer API permission (client credentials)"
> — the supported non-interactive path

Your manager creates an app registration, grants it the Video Indexer API permission, and gives
you three values: tenant ID, client ID, client secret. No human identity, no hourly expiry, and
it keeps working after you leave the team.

**This is the one to ask for if this goes to production.** It also matches how Tensai will run
on Vertex with a service-account JSON — same pattern, different cloud.

### Option 4 — full access (if the refusal is a misunderstanding)

Your manager may believe adding you to the *subscription* is required. It is not:

> Prerequisites for **creating** a VI resource are Owner, or Contributor + User Access
> Administrator — **at subscription level**.

That is for **creating** resources. For **using** one, a Reader assignment **on the resource
itself** is sufficient. If they said no because they thought it meant subscription-level access,
this distinction resolves it.

---

## What you can build today, with none of the above

You do not have to sit idle. Two paths:

### Path A — the trial account (works right now, no manager involved)

VI includes a free trial that needs no Azure subscription:

> "Azure AI Video Indexer includes a trial offering that provides you with **2,400 free
> indexing minutes**. You can use them with the VI website or the VI API (see developer
> portal)."

Sign in at `www.videoindexer.ai` with a **personal** Microsoft/Google account, subscribe at
`api-portal.videoindexer.ai`, and you get a subscription key + account ID with `location=trial`.

**This is your development environment.** You can build and test the entire integration
tonight against the trial account, then swap four environment variables for the real resource
once access arrives. The data-plane code is identical — same endpoints, same response schema.

**Honest limits:** trial accounts have no SLA, capped minutes, and no production support. Good
for development, not for shipping.

### Path B — build against the response schema with no service at all

`vi_insights.build_digest()` is already written and tested against
`tests/fixtures/vi_insights_sample.json`. You can develop and unit-test everything downstream
of the index — the prompt construction, the LLM call, the `TestSuite` normalisation, the UI —
using a saved JSON fixture. When access lands, only the fetch step is new.

---

## What VS Code actually needs

Not a key. **Five strings**, of which two matter most.

| Variable | What it is | Where it comes from |
|---|---|---|
| `AZURE_VI_ACCOUNT_ID` | The **VI account GUID** | Resource **Overview** blade → "Account ID" |
| `AZURE_VI_LOCATION` | Region, lowercase no spaces: `eastus` | Resource Overview (e.g. "East US" → `eastus`) |
| `AZURE_SUBSCRIPTION_ID` | Subscription GUID | Resource Overview / portal |
| `AZURE_VI_RESOURCE_GROUP` | Resource group name | Resource Overview |
| `AZURE_VI_ACCOUNT_NAME` | The **resource name** | The name your manager gave the resource |

**The one thing that trips everyone up:** `AZURE_VI_ACCOUNT_ID` is **not** the resource name.
It is a GUID that appears on the resource's Overview blade. They look nothing alike, and
swapping them produces confusing 404s.

For the local-auth path you also need the Azure CLI:

```bash
# install once
az login          # sign in with the account that has a role on the resource
az account show   # confirm the right subscription is selected
```

`DefaultAzureCredential` in the code picks that login up automatically — no secrets in files.

---

## How the pipeline actually works (and one hard limit)

Your app now runs a **two-stage** pipeline for the Azure backend:

```
video.mp4
   │
   ├─ stage 1: upload to VI  ─────────────►  index JSON
   │   (transcript + speaker, OCR at native
   │    resolution, scenes/shots, keywords)     │
   │                                            ▼
   └─ stage 2: digest → prompt ──────────►  Gemini → TestSuite
```

You cannot skip stage 2. VI's taxonomy has **no concept of "step", "expected result" or
"precondition"** — it returns a timestamped index. An LLM has to turn that into test cases, so
the Azure backend still calls Gemini for the reasoning and you pay both bills.

That is why `_run_video_indexer` in `models_registry.py` demands a `GEMINI_API_KEY` even when
the backend says "Azure".

**What VI genuinely gives you** that Gemini alone does not:

- **OCR at native resolution.** Gemini reads on-screen text too, but only well at
  `media_resolution=HIGH`; VI's OCR is not downscaled at all.
- **16-speaker diarization** and 50+ language support — useful for narrated enterprise demos
  with more than one presenter.
- **Deterministic, traceable insights.** Each finding is reproducible and tied to a timestamp,
  which matters for a regulated client audit.

**What neither gives you:** whether a button was *disabled*. OCR returns the string `Save`;
a disabled and an enabled button carry the same text. This is the gap the Feature-2 action log
closes, and it is cloud-independent.

---

## Step-by-step: what to do tomorrow

1. **Today** — sign up for the **trial account** at `www.videoindexer.ai`. Build against it.
   Nothing is blocked.
2. **Send your manager Option 2** (Reader role on the resource, resource → IAM → Add role
   assignment → Reader → your email). One minute of their time. Frame it as "resource-scoped,
   not subscription-scoped" — that is usually the misunderstanding.
3. **Ask for Option 1 in the same message** — a one-hour token from the Management API tab.
   That unblocks you the moment they read it, even if the RBAC request goes into a queue.
4. **Ask for Option 3** if this is going to production, so the pipeline is not dependent on a
   human's login.
5. **If all three are refused**, that is a governance decision above your manager's pay grade —
   escalate in writing rather than working around it. Do not attempt to obtain or borrow
   credentials you were not granted.

---

## One thing to double-check with your manager

You said you cannot see the resource. Before assuming a permissions problem, confirm two
things — both are common false alarms:

1. **Different subscription or tenant.** The resource may live in a subscription your account
   is not a member of. Your manager can see it; you cannot, and that is by design.
2. **Different directory.** If your company has more than one Entra tenant, you may be signed
   into the wrong one. Check the account name in the top-right of the Azure portal.

Neither changes the advice above, but knowing which one it is makes the conversation shorter.

---

## Sources

- [Use the Azure AI Video Indexer APIs](https://learn.microsoft.com/en-us/azure/azure-video-indexer/video-indexer-use-apis)
  — "You can't use the API with a trial account" (for paid), developer-portal keys
- [Create an Azure AI Video Indexer account](https://learn.microsoft.com/en-us/azure/azure-video-indexer/create-account)
  — prerequisites (Owner / Contributor + User Access Administrator at subscription level),
  Management API tab, "each token is valid for one hour"
- [Video Indexer accounts overview](https://learn.microsoft.com/en-us/azure/azure-video-indexer/accounts-overview)
  — "paid accounts are ARM-based", "You can't create a classic account. Classic accounts
  retired on June 30, 2024"
- [Generate access token REST API](https://learn.microsoft.com/en-us/rest/api/videoindexer/generate/access-token)
  — `POST .../generateAccessToken`, `permissionType` + `scope`, AAD OAuth2
- [Connect a classic account to ARM](https://learn.microsoft.com/en-us/azure/azure-video-indexer/connect-classic-account-to-arm)
  — "After the transition state ends, users will only be able to generate a valid access token
  through ARM, making Azure RBAC the exclusive way to manage role-based access control"
- [VI FAQ](https://learn.microsoft.com/en-us/azure/azure-video-indexer/faq) — 2,400 free trial
  minutes; "Access tokens expire every hour"
- [Microsoft Q&A: cannot get token with subscription key](https://learn.microsoft.com/en-us/answers/questions/1725586/video-indexer-auth-token)
  — "You cannot get the token using the subscription key"
- [Microsoft Q&A: ARM_ACCOUNT_MUST_BE_MANAGED_BY_ARM](https://learn.microsoft.com/en-us/answers/questions/1691201/errortype-arm-account-must-be-managed-by-arm-while)
  — the exact error class and why it happens
- [Wipro: building on Azure AI Video Indexer](https://wiprotechblogs.medium.com/building-custom-video-intelligence-applications-on-azure-ai-video-indexer-17d0ff44831c)
  — the ARM token-exchange sequence and the "token is not directly retrievable from Entra ID"
  formulation
