import hmac
import json
import os
import re
from collections import OrderedDict, deque
from datetime import UTC, datetime
from ipaddress import ip_address
from math import ceil
from threading import Lock
from time import monotonic, perf_counter
from typing import Annotated, Any, Literal
from uuid import uuid4

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints
from pydantic import ValidationError, field_validator, model_validator


ON_VERCEL = os.environ.get("VERCEL") == "1"
if not ON_VERCEL:
    load_dotenv()

CLINIC_DAYS = ("Monday", "Tuesday", "Wednesday")
CLINIC_TIMES = ("09:00", "10:00", "11:00", "13:00", "14:00", "15:00", "16:00")
SEED_BOOKINGS = {
    ("Monday", "09:00"): ("Arjun Menon", "General Checkup"),
    ("Tuesday", "11:00"): ("Sneha Nair", "Dental Review"),
    ("Wednesday", "14:00"): ("Karthik Das", "Lab Consultation"),
}
MAX_STEPS = 8
MAX_COST_USD = 0.05
# Integer microdollars make the spend-cap comparison exact.
MICRODOLLARS_PER_USD = 1_000_000
PROMPT_TOKEN_COST = 15
CANDIDATE_TOKEN_COST = 60
STEP_LIMIT_REASON = "CIRCUIT_BREAKER_MAX_STEPS: Reached hard limit of 8 tool steps."
COST_LIMIT_REASON = "CIRCUIT_BREAKER_COST_CAP: Reached $0.05 per-request spend cap."
APPROVAL_GATE = "HUMAN_APPROVAL_GATE"
DEFAULT_MODEL = "gemini-3.5-flash-lite"
FALLBACK_MODEL = "gemini-3.5-flash-lite"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models"
RATE_LIMIT = 12
RATE_WINDOW = 60

NonBlank = Annotated[str, StringConstraints(pattern=r"\S")]
NonNegativeInt = Annotated[int, Field(ge=0)]
NonNegativeFloat = Annotated[float, Field(ge=0)]
JsonObject = dict[str, JsonValue]


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class SlotItem(StrictModel):
    id: NonBlank
    day: str
    time: str
    status: Literal["OPEN", "BOOKED"]
    client_name: NonBlank | None = None
    topic: NonBlank | None = None

    @model_validator(mode="after")
    def validate_slot(self) -> "SlotItem":
        if self.day not in CLINIC_DAYS or self.time not in CLINIC_TIMES:
            raise ValueError("Slot is outside the clinic schedule.")
        if self.status == "BOOKED" and (self.client_name is None or self.topic is None):
            raise ValueError("Booked slots require a client name and topic.")
        if self.status == "OPEN" and (self.client_name is not None or self.topic is not None):
            raise ValueError("Open slots cannot contain booking details.")
        return self


class PendingEmail(StrictModel):
    to: NonBlank
    subject: NonBlank
    body: NonBlank


class OutboxItem(PendingEmail):
    id: NonBlank
    sent_at: str
    approved_by_human: bool

    @field_validator("sent_at")
    @classmethod
    def validate_timestamp(cls, value: str) -> str:
        if datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("The sent timestamp requires a timezone.")
        return value


class TraceStep(StrictModel):
    step: Annotated[int, Field(ge=1, le=MAX_STEPS)]
    tool_name: NonBlank
    stop_reason: NonBlank
    input_args: JsonObject
    output_result: JsonObject
    latency_ms: NonNegativeFloat
    prompt_tokens: NonNegativeInt
    candidates_tokens: NonNegativeInt
    step_cost_usd: NonNegativeFloat
    cumulative_cost_usd: NonNegativeFloat


class FinalReport(StrictModel):
    status: Literal["DONE", "FAILED", "AWAITING_CONFIRMATION"]
    reason: NonBlank
    summary: NonBlank


class ReceptionState(StrictModel):
    calendar_state: list[SlotItem]
    outbox_state: list[OutboxItem]

    @field_validator("calendar_state")
    @classmethod
    def validate_calendar(cls, slots: list[SlotItem]) -> list[SlotItem]:
        coordinates = {(slot.day, slot.time) for slot in slots}
        if len(coordinates) != len(slots) or len({slot.id for slot in slots}) != len(slots):
            raise ValueError("Calendar slots must have unique positions and IDs.")
        return slots


class AgentRequest(ReceptionState):
    prompt: Annotated[NonBlank, Field(max_length=500)]


class RunState(ReceptionState):
    trace: Annotated[list[TraceStep], Field(max_length=MAX_STEPS)]
    total_steps: Annotated[int, Field(ge=0, le=MAX_STEPS)]
    total_cost_usd: NonNegativeFloat
    total_tokens: NonNegativeInt
    model_used: NonBlank


class AgentResponse(RunState):
    final_report: FinalReport
    pending_email: PendingEmail | None


class ConfirmEmailRequest(RunState):
    approve: bool
    pending_email: PendingEmail


def seed_calendar() -> list[SlotItem]:
    slots = []
    for day in CLINIC_DAYS:
        for time in CLINIC_TIMES:
            client_name, topic = SEED_BOOKINGS.get((day, time), (None, None))
            slots.append(SlotItem(
                id=f"{day.lower()}-{time}",
                day=day,
                time=time,
                status="BOOKED" if client_name else "OPEN",
                client_name=client_name,
                topic=topic,
            ))
    return slots


def tool_error(code: str, message: str) -> JsonObject:
    return {"ok": False, "error": code, "message": message}


def check_free_slots(day: str, *, calendar_state: list[SlotItem]) -> JsonObject:
    if day not in CLINIC_DAYS:
        return tool_error("INVALID_DAY", "The clinic opens Monday through Wednesday.")
    open_slots = [slot.time for slot in calendar_state if slot.day == day and slot.status == "OPEN"]
    return {"ok": True, "day": day, "open_slots": sorted(open_slots)}


def book_slot(
    day: str, time: str, client_name: str, topic: str, *, calendar_state: list[SlotItem]
) -> JsonObject:
    slot = next((slot for slot in calendar_state if (slot.day, slot.time) == (day, time)), None)
    if slot is None:
        return tool_error("INVALID_SLOT", "That appointment is outside the clinic calendar.")
    if slot.status == "BOOKED":
        return tool_error("SLOT_CONFLICT", "That appointment is already booked.")
    slot.status = "BOOKED"
    slot.client_name = client_name
    slot.topic = topic
    return {"ok": True, "slot": slot.model_dump(mode="json")}


def send_email(to: str, subject: str, body: str) -> PendingEmail:
    return PendingEmail(to=to, subject=subject, body=body)


class CheckSlotsArgs(StrictModel):
    day: NonBlank


class BookSlotArgs(CheckSlotsArgs):
    time: NonBlank
    client_name: NonBlank
    topic: NonBlank


TOOL_ARGUMENTS = {
    "check_free_slots": CheckSlotsArgs,
    "book_slot": BookSlotArgs,
    "send_email": PendingEmail,
}
TOOL_DESCRIPTIONS = {
    "check_free_slots": "List the open appointment times for a clinic weekday.",
    "book_slot": "Reserve a single clinic appointment. Provide time in HH:MM format.",
    "send_email": "Prepare one email draft and pause for human approval.",
}
FUNCTION_DECLARATIONS = [
    {
        "name": name,
        "description": TOOL_DESCRIPTIONS[name],
        "parameters": {
            "type": "OBJECT",
            "properties": {field: {"type": "STRING"} for field in args_model.model_fields},
            "required": list(args_model.model_fields),
        },
    }
    for name, args_model in TOOL_ARGUMENTS.items()
]
SYSTEM_INSTRUCTION = (
    "You are the SlotGuard Receptionist Agent. The demo calendar represents one weekly "
    f"clinic schedule on {', '.join(CLINIC_DAYS)} at {', '.join(CLINIC_TIMES)}. "
    "Always check free slots before booking unless the exact slot has already been confirmed. "
    "Use canonical weekday names and HH:MM times. Respect tool errors. Recover by choosing "
    "an appropriate available slot or reporting the issue. Avoid repeated failed calls. "
    "When asked to send an email, complete any necessary scheduling first, invoke send_email "
    "once, and stop. Never claim an action succeeded unless a tool confirmed it. Finish with "
    "a concise user-facing summary of what happened."
)


def execute_tool(
    name: str, arguments: JsonObject, calendar_state: list[SlotItem]
) -> tuple[JsonObject, PendingEmail | None]:
    args_model = TOOL_ARGUMENTS.get(name)
    if args_model is None:
        return tool_error("UNKNOWN_TOOL", "The requested tool is unavailable."), None
    try:
        args = args_model.model_validate(arguments).model_dump()
    except ValidationError:
        return tool_error("INVALID_ARGUMENTS", "The tool arguments did not match its schema."), None

    if name == "check_free_slots":
        return check_free_slots(**args, calendar_state=calendar_state), None
    if name == "book_slot":
        return book_slot(**args, calendar_state=calendar_state), None
    return {"ok": True, "status": "AWAITING_CONFIRMATION"}, send_email(**args)


class GeminiUsage(BaseModel):
    model_config = ConfigDict(strict=True)

    promptTokenCount: NonNegativeInt = 0
    candidatesTokenCount: NonNegativeInt = 0


class GeminiFunctionCall(BaseModel):
    model_config = ConfigDict(strict=True)

    name: NonBlank
    args: JsonObject = Field(default_factory=dict)
    id: str | None = None


class GeminiPart(BaseModel):
    model_config = ConfigDict(strict=True)

    functionCall: GeminiFunctionCall | None = None
    text: str = ""
    thought: bool = False


class GeminiCandidate(BaseModel):
    model_config = ConfigDict(strict=True)

    content: dict[str, Any] = Field(default_factory=dict)
    finishReason: str | None = None


def approval_signature(api_key: str, email: PendingEmail, receipt_id: str) -> str:
    # Bind the draft to a server-issued receipt that survives a Vercel cold start.
    payload = json.dumps(email.model_dump(mode="json"), sort_keys=True)
    message = f"slotguard-email-v1:{receipt_id}:{payload}"
    return hmac.digest(api_key.encode(), message.encode(), "sha256").hex()


def issue_receipt(api_key: str, email: PendingEmail) -> str:
    receipt_id = uuid4().hex
    return f"{receipt_id}.{approval_signature(api_key, email, receipt_id)}"


async def generate_content(
    client: httpx.AsyncClient, model: str, payload: dict[str, Any]
) -> httpx.Response:
    return await client.post(f"{GEMINI_URL}/{model}:generateContent", json=payload)


async def run_agent(state: AgentRequest) -> AgentResponse:
    calendar = [slot.model_copy() for slot in state.calendar_state]
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    trace: list[TraceStep] = []
    total_tokens = 0
    spend = 0

    def finish(
        status: Literal["DONE", "FAILED", "AWAITING_CONFIRMATION"],
        reason: str,
        summary: str,
        pending_email: PendingEmail | None = None,
    ) -> AgentResponse:
        return AgentResponse(
            final_report=FinalReport(status=status, reason=reason, summary=summary),
            trace=trace,
            total_steps=len(trace),
            total_cost_usd=spend / MICRODOLLARS_PER_USD,
            total_tokens=total_tokens,
            pending_email=pending_email,
            calendar_state=calendar,
            outbox_state=state.outbox_state,
            model_used=model,
        )

    if not api_key:
        return finish("FAILED", "GEMINI_NOT_CONFIGURED", "The model API key is missing.")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", model):
        return finish("FAILED", "GEMINI_NOT_CONFIGURED", "The model identifier is invalid.")

    contents = [{"role": "user", "parts": [{"text": state.prompt}]}]
    payload = {
        "systemInstruction": {"parts": [{"text": SYSTEM_INSTRUCTION}]},
        "tools": [{"functionDeclarations": FUNCTION_DECLARATIONS}],
        "contents": contents,
    }
    try:
        async with httpx.AsyncClient(headers={"x-goog-api-key": api_key}, timeout=20) as client:
            while True:
                started = perf_counter()
                response = await generate_content(client, model, payload)
                if response.status_code in (429, 503) and model != FALLBACK_MODEL:
                    model = FALLBACK_MODEL
                    response = await generate_content(client, model, payload)
                response.raise_for_status()
                data = response.json()
                usage = GeminiUsage.model_validate(data.get("usageMetadata", {}))
                turn_cost = (
                    usage.promptTokenCount * PROMPT_TOKEN_COST
                    + usage.candidatesTokenCount * CANDIDATE_TOKEN_COST
                )
                spend += turn_cost
                total_tokens += usage.promptTokenCount + usage.candidatesTokenCount
                if spend >= MAX_COST_USD * MICRODOLLARS_PER_USD:
                    return finish("FAILED", COST_LIMIT_REASON, "No further tools ran after the spend cap.")

                candidates = data.get("candidates")
                if not candidates:
                    return finish("FAILED", "GEMINI_NO_CANDIDATE", "Gemini returned no usable response.")
                candidate = GeminiCandidate.model_validate(candidates[0])
                if candidate.finishReason not in (None, "STOP"):
                    return finish(
                        "FAILED", "GEMINI_RESPONSE_STOPPED", "Gemini stopped before completing the request."
                    )
                parts = [GeminiPart.model_validate(part) for part in candidate.content.get("parts", [])]
                calls = [part.functionCall for part in parts if part.functionCall is not None]
                if not calls:
                    summary = "\n".join(part.text for part in parts if not part.thought).strip()
                    if not summary:
                        return finish("FAILED", "GEMINI_EMPTY_RESPONSE", "Gemini produced no final summary.")
                    return finish("DONE", "MODEL_FINISHED", summary)

                model_latency = perf_counter() - started
                results = []
                for index, call in enumerate(calls):
                    tool_started = perf_counter()
                    result, pending = execute_tool(call.name, call.args, calendar)
                    step = len(trace) + 1
                    stop_reason = "TOOL_EXECUTED" if result["ok"] else "TOOL_ERROR"
                    if step == MAX_STEPS:
                        stop_reason = STEP_LIMIT_REASON
                        if pending is not None:
                            result = tool_error("CIRCUIT_BREAKER_MAX_STEPS", STEP_LIMIT_REASON)
                    elif pending is not None:
                        stop_reason = APPROVAL_GATE
                        result["approval_receipt"] = issue_receipt(api_key, pending)

                    # A batch shares one Gemini bill. Attribute it to the first tool only.
                    latency = perf_counter() - tool_started + (model_latency if index == 0 else 0)
                    trace.append(TraceStep(
                        step=step,
                        tool_name=call.name,
                        stop_reason=stop_reason,
                        input_args=call.args,
                        output_result=result,
                        latency_ms=round(latency * 1_000, 2),
                        prompt_tokens=usage.promptTokenCount if index == 0 else 0,
                        candidates_tokens=usage.candidatesTokenCount if index == 0 else 0,
                        step_cost_usd=turn_cost / MICRODOLLARS_PER_USD if index == 0 else 0,
                        cumulative_cost_usd=spend / MICRODOLLARS_PER_USD,
                    ))
                    if step == MAX_STEPS:
                        return finish("FAILED", STEP_LIMIT_REASON, "The tool step budget is exhausted.")
                    if pending is not None:
                        return finish(
                            "AWAITING_CONFIRMATION", APPROVAL_GATE, "An email draft is ready for review.", pending
                        )

                    function_response = {"name": call.name, "response": result}
                    if call.id is not None:
                        function_response["id"] = call.id
                    results.append({"functionResponse": function_response})

                # Preserve the original parts, including any Gemini thought signatures.
                contents.append({**candidate.content, "role": "model"})
                contents.append({"role": "user", "parts": results})
    except httpx.HTTPError:
        return finish("FAILED", "GEMINI_REQUEST_FAILED", "The model service could not complete the request.")
    except (ValueError, KeyError, TypeError, AttributeError):
        return finish("FAILED", "GEMINI_INVALID_RESPONSE", "The model service returned an invalid response.")


app = FastAPI()
ip_requests: OrderedDict[str, deque[float]] = OrderedDict()
rate_lock = Lock()


def error_response(status_code: int, reason: str, summary: str, **kwargs: Any) -> JSONResponse:
    report = FinalReport(status="FAILED", reason=reason, summary=summary)
    return JSONResponse(status_code=status_code, content={"final_report": report.model_dump()}, **kwargs)


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    forwarded = request.headers.get("x-vercel-forwarded-for") if ON_VERCEL else None
    if forwarded:
        try:
            return str(ip_address(forwarded.strip()))
        except ValueError:
            pass
    return host


def retry_after(ip: str) -> int | None:
    with rate_lock:
        now = monotonic()
        cutoff = now - RATE_WINDOW
        while ip_requests and next(iter(ip_requests.values()))[-1] <= cutoff:
            ip_requests.popitem(last=False)
        timestamps = ip_requests.setdefault(ip, deque())
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()
        if len(timestamps) >= RATE_LIMIT:
            return ceil(timestamps[0] + RATE_WINDOW - now)
        timestamps.append(now)
        ip_requests.move_to_end(ip)
        return None


@app.middleware("http")
async def guard_api(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.method != "OPTIONS":
        wait = retry_after(client_ip(request))
        if wait is not None:
            return error_response(
                429, "RATE_LIMITED", "Too many requests. Try again after the rate window resets.",
                headers={"Retry-After": str(wait)},
            )
    try:
        return await call_next(request)
    except Exception:
        return error_response(500, "INTERNAL_ERROR", "The API could not complete the request.")


app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"http://(?:localhost|127\.0\.0\.1)(?::[0-9]+)?",
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, _error: RequestValidationError) -> JSONResponse:
    return error_response(422, "INVALID_REQUEST", "The request body did not match the expected schema.")


@app.get("/api/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/seed")
async def seed() -> ReceptionState:
    return ReceptionState(calendar_state=seed_calendar(), outbox_state=[])


@app.post("/api/agent")
async def agent(request: AgentRequest) -> AgentResponse:
    return await run_agent(request)


@app.post("/api/confirm-email")
async def confirm_email(request: ConfirmEmailRequest) -> AgentResponse:
    last_step = request.trace[-1] if request.trace else None
    receipt = last_step.output_result.get("approval_receipt") if last_step else None
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    outbox = request.outbox_state.copy()
    if (
        not api_key
        or last_step is None
        or last_step.tool_name != "send_email"
        or last_step.stop_reason != APPROVAL_GATE
        or not isinstance(receipt, str)
        or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}", receipt)
    ):
        report = FinalReport(
            status="FAILED", reason="INVALID_APPROVAL", summary="No valid pending email receipt was supplied."
        )
    else:
        receipt_id, signature = receipt.split(".")
        if not hmac.compare_digest(signature, approval_signature(api_key, request.pending_email, receipt_id)):
            report = FinalReport(
                status="FAILED", reason="INVALID_APPROVAL", summary="The email draft failed receipt verification."
            )
        elif request.approve:
            if not any(item.id == receipt_id for item in outbox):
                outbox.append(OutboxItem(
                    **request.pending_email.model_dump(),
                    id=receipt_id,
                    sent_at=datetime.now(UTC).isoformat(),
                    approved_by_human=True,
                ))
            report = FinalReport(
                status="DONE", reason="EMAIL_APPROVED", summary="The approved email is recorded in the demo outbox."
            )
        else:
            report = FinalReport(
                status="FAILED", reason="EMAIL_REJECTED", summary="The user rejected the email draft."
            )
    return AgentResponse(
        **request.model_dump(exclude={"approve", "pending_email", "outbox_state"}),
        final_report=report,
        pending_email=None,
        outbox_state=outbox,
    )
