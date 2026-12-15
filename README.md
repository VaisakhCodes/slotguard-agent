# SlotGuard - Autonomous Receptionist Agent & 4-Part Stop Rule

An autonomous clinic reception scheduling agent that orchestrates multi-step tool calls (check_free_slots, book_slot, send_email) while enforcing deterministic circuit breakers and human-in-the-loop approval gates so the agent never loops infinitely or triggers side effects without consent.

- **Live Demo:** https://slotguard-agent-tygs.vercel.app *(No sign-up required - pre-seeded weekly schedule and 1-click demo tasks loaded)*
- **Source Code:** https://github.com/VaisakhCodes/slotguard-agent

## How It Works

Reception Request -> FastAPI + Gemini Tool-Use Loop (check_free_slots -> book_slot -> send_email) -> 4-Part Stop Rule & Trace Log (<= 8 Steps | <= .05/req | Human Confirm Gate + Mandatory Report)

## Key Safety & Engineering Guarantees

- **The Number:** max 8 steps | max .05 per request | confirm before email
- **1. Hard Step Counter (MAX_STEPS = 8):** Terminates the agent loop immediately at step 8 with a CIRCUIT_BREAKER_MAX_STEPS report.
- **2. Per-Request Spend Cap (MAX_COST_USD = 0.05):** Tracks prompt and candidate token usage on every Gemini turn and halts execution immediately if cumulative cost crosses .05.
- **3. Human-in-the-Loop (HITL) Email Gate:** send_email never dispatches autonomously; it pauses execution (AWAITING_CONFIRMATION), issues a signed draft receipt, and requires an explicit user click (Approve & Send Email) before recording the email in the outbox.
- **4. Mandatory Final Report & Full Execution Trace:** Every run outputs a Pydantic-validated DONE, FAILED, or AWAITING_CONFIRMATION report alongside step-by-step latency, token cost, and JSON input/output payloads.
- **Where It Breaks:** Multi-day bulk requests with verbose model reasoning can hit the .05 per-request token budget after 3-4 steps before finishing all open slots.
- **Next:** Add a batch-booking tool (book_multiple_slots) and prompt-context compaction across turns so multi-slot requests complete within 2 tool calls and <.015.

## Tech Stack

- **Backend:** Python 3.12, FastAPI, Pydantic v2, HTTPX (deployed as Vercel Serverless Functions)
- **Frontend:** React (Vite, plain .jsx), Plain Vanilla CSS (custom design tokens, zero CSS frameworks)
- **AI Model:** Google Gemini REST API with native functionDeclarations and per-IP sliding-window rate limiting
