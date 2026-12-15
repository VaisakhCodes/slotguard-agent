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

