"""Azure Speech for PR previews, local development and tests.

Serves the batch transcription (v3.2) and fast transcription calls transcribe-api makes, and answers every job with a
fixed transcript. No audio is fetched or recognised, so no audio duration is reported. Any subscription key or bearer
token is accepted; a request with neither is refused, as Azure refuses it.

    python speech_stub.py [--host 127.0.0.1] [--port 5100] [--running-polls 1]

PR previews run it on the API image (templates/speech-stub.yaml), so it imports nothing the API does not depend on.
"""

import argparse
import json
import re
import string
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, NamedTuple
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response

BATCH_API = "/speechtotext/v3.2"
FAST_TRANSCRIPTION_PATH = "/speechtotext/transcriptions:transcribe"
DEFAULT_PORT = 5100
BASE_MODEL_ID = "5f0e5a52-7d49-4c6e-9a63-0c1b6f2d8e41"
TICKS_PER_SECOND = 10_000_000
WORD_SECONDS = 0.4
WORD_GAP_SECONDS = 0.1
DOUBTFUL_WORD_CONFIDENCE = 0.6


class TimedWord(NamedTuple):
    text: str
    start_seconds: float
    end_seconds: float
    confidence: float


@dataclass(frozen=True)
class Phrase:
    speaker: int
    start_seconds: float
    display: str
    confidence: float = 0.93
    doubtful_words: frozenset[str] = frozenset()

    def words(self) -> list[TimedWord]:
        timed = []
        for index, word in enumerate(self.display.split()):
            text = word.strip(string.punctuation).lower()
            start = round(self.start_seconds + index * (WORD_SECONDS + WORD_GAP_SECONDS), 2)
            confidence = DOUBTFUL_WORD_CONFIDENCE if text in self.doubtful_words else self.confidence
            timed.append(TimedWord(text, start, round(start + WORD_SECONDS, 2), confidence))
        return timed


RECORDING = (
    Phrase(1, 0.0, "Good morning, this is a test transcript from the Speech stub.", 0.95, frozenset({"test"})),
    Phrase(2, 6.0, "No real audio was sent to Azure Speech for this job.", 0.92),
)
DICTATION = (
    Phrase(1, 0.0, "Good morning, this dictation transcript comes from the Speech stub."),
    Phrase(2, 6.0, "No audio was sent to Azure Speech for this upload."),
)


def part_of_a_recording(part: int) -> tuple[Phrase, ...]:
    return (
        Phrase(1, 0.0, f"Part {part} opens with speaker one.", 0.9),
        Phrase(2, 4.0, f"Part {part} answers with speaker two.", 0.9),
    )


@dataclass
class Job:
    id: str
    display_name: str
    locale: str
    content_urls: list[str]
    transcript: tuple[Phrase, ...]
    created: datetime
    last_action: datetime
    status: str = "NotStarted"
    status_reads: int = 0


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def iso_duration(seconds: float) -> str:
    return f"PT{seconds:g}S"


def ticks(seconds: float) -> int:
    return round(seconds * TICKS_PER_SECOND)


def milliseconds(seconds: float) -> int:
    return round(seconds * 1000)


def batch_phrase(phrase: Phrase) -> dict[str, Any]:
    words = phrase.words()
    start, end = words[0].start_seconds, words[-1].end_seconds
    lexical = " ".join(word.text for word in words)
    return {
        "recognitionStatus": "Success",
        "channel": 0,
        "speaker": phrase.speaker,
        "offset": iso_duration(start),
        "duration": iso_duration(end - start),
        "offsetInTicks": ticks(start),
        "durationInTicks": ticks(end - start),
        "nBest": [
            {
                "confidence": phrase.confidence,
                "lexical": lexical,
                "itn": lexical,
                "maskedITN": lexical,
                "display": phrase.display,
                "words": [
                    {
                        "word": word.text,
                        "offset": iso_duration(word.start_seconds),
                        "duration": iso_duration(word.end_seconds - word.start_seconds),
                        "offsetInTicks": ticks(word.start_seconds),
                        "durationInTicks": ticks(word.end_seconds - word.start_seconds),
                        "confidence": word.confidence,
                    }
                    for word in words
                ],
            }
        ],
    }


def batch_results(job: Job) -> dict[str, Any]:
    phrases = [batch_phrase(phrase) for phrase in job.transcript]
    lexical = " ".join(phrase["nBest"][0]["lexical"] for phrase in phrases)
    return {
        "source": job.content_urls[0],
        "timestamp": iso(job.last_action),
        "combinedRecognizedPhrases": [
            {
                "channel": 0,
                "lexical": lexical,
                "itn": lexical,
                "maskedITN": lexical,
                "display": " ".join(phrase.display for phrase in job.transcript),
            }
        ],
        "recognizedPhrases": phrases,
    }


def fast_transcription(transcript: tuple[Phrase, ...], *, locale: str, diarization: bool) -> dict[str, Any]:
    def phrase_json(phrase: Phrase) -> dict[str, Any]:
        words = phrase.words()
        start, end = words[0].start_seconds, words[-1].end_seconds
        body: dict[str, Any] = {
            "offsetMilliseconds": milliseconds(start),
            "durationMilliseconds": milliseconds(end - start),
            "text": phrase.display,
            "words": [
                {
                    "text": word.text,
                    "offsetMilliseconds": milliseconds(word.start_seconds),
                    "durationMilliseconds": milliseconds(word.end_seconds - word.start_seconds),
                }
                for word in words
            ],
            "locale": locale,
            "confidence": phrase.confidence,
        }
        if diarization:
            body["speaker"] = phrase.speaker
        return body

    return {
        "combinedPhrases": [{"text": " ".join(phrase.display for phrase in transcript)}],
        "phrases": [phrase_json(phrase) for phrase in transcript],
    }


def batch_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"code": code, "message": message}, status_code=status_code)


def service_error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status_code)


def create_app(*, running_polls: int = 1) -> FastAPI:
    """The stub. A job's first ``running_polls`` status reads answer Running, and the next answers Succeeded; with
    ``running_polls=0`` a job is finished, its results ready, as soon as it is created."""
    app = FastAPI(title="Azure Speech stub", docs_url=None, redoc_url=None, openapi_url=None)
    jobs: dict[str, Job] = {}
    app.state.jobs = jobs

    def finished(job: Job) -> bool:
        return running_polls == 0 or job.status_reads > running_polls

    def base_url(request: Request) -> str:
        return str(request.base_url).rstrip("/")

    def transcription_url(request: Request, job: Job) -> str:
        return f"{base_url(request)}{BATCH_API}/transcriptions/{job.id}"

    def base_model(request: Request) -> dict[str, Any]:
        return {
            "self": f"{base_url(request)}{BATCH_API}/models/base/{BASE_MODEL_ID}",
            "displayName": "Speech stub base model",
            "locale": "en-GB",
            "createdDateTime": "2024-01-01T00:00:00Z",
        }

    def transcription(request: Request, job: Job) -> dict[str, Any]:
        url = transcription_url(request, job)
        body: dict[str, Any] = {
            "self": url,
            "displayName": job.display_name,
            "locale": job.locale,
            "createdDateTime": iso(job.created),
            "lastActionDateTime": iso(job.last_action),
            "status": job.status,
            "links": {"files": f"{url}/files"},
        }
        if job.status == "Succeeded":
            body["model"] = {"self": base_model(request)["self"]}
        return body

    def not_found(what: str) -> JSONResponse:
        return batch_error(404, "NotFound", f"No {what} with this id")

    @app.middleware("http")
    async def refuse_requests_without_credentials(request: Request, call_next):
        credentials = request.headers.get("Ocp-Apim-Subscription-Key") or request.headers.get("Authorization")
        if request.url.path.startswith("/speechtotext/") and not credentials:
            return service_error(401, "401", "No subscription key or access token")
        return await call_next(request)

    @app.post(f"{BATCH_API}/transcriptions")
    async def create_transcription(request: Request) -> Response:
        try:
            body = await request.json()
        except ValueError:
            body = None
        content_urls = body.get("contentUrls") if isinstance(body, dict) else None
        if not (
            isinstance(content_urls, list)
            and content_urls
            and all(isinstance(url, str) for url in content_urls)
            and isinstance(body.get("locale"), str)
            and isinstance(body.get("displayName"), str)
        ):
            return batch_error(400, "InvalidPayload", "contentUrls, locale and displayName are required")
        part = re.search(r"-part-(\d+)$", body["displayName"])
        now = utc_now()
        job = Job(
            id=str(uuid4()),
            display_name=body["displayName"],
            locale=body["locale"],
            content_urls=content_urls,
            transcript=part_of_a_recording(int(part.group(1))) if part else RECORDING,
            created=now,
            last_action=now,
        )
        jobs[job.id] = job
        return JSONResponse(
            transcription(request, job), status_code=201, headers={"Location": transcription_url(request, job)}
        )

    @app.get(f"{BATCH_API}/transcriptions/{{job_id}}")
    async def get_transcription(job_id: str, request: Request) -> Response:
        job = jobs.get(job_id)
        if job is None:
            return not_found("transcription")
        job.status_reads += 1
        status = "Succeeded" if finished(job) else "Running"
        if status != job.status:
            job.status, job.last_action = status, utc_now()
        return JSONResponse(transcription(request, job))

    @app.get(f"{BATCH_API}/transcriptions/{{job_id}}/files")
    async def list_transcription_files(job_id: str, request: Request) -> Response:
        job = jobs.get(job_id)
        if job is None:
            return not_found("transcription")
        if not finished(job):
            return JSONResponse({"values": []})
        url = transcription_url(request, job)
        return JSONResponse(
            {
                "values": [
                    {
                        "self": f"{url}/files/{job.id}-0",
                        "name": "contenturl_0.json",
                        "kind": "Transcription",
                        "createdDateTime": iso(job.last_action),
                        "links": {"contentUrl": f"{base_url(request)}/results/{job.id}/contenturl_0.json"},
                    }
                ]
            }
        )

    @app.get("/results/{job_id}/contenturl_0.json")
    async def get_transcription_results(job_id: str) -> Response:
        job = jobs.get(job_id)
        if job is None or not finished(job):
            return service_error(404, "BlobNotFound", "No results with this id")
        return JSONResponse(batch_results(job))

    @app.delete(f"{BATCH_API}/transcriptions/{{job_id}}")
    async def delete_transcription(job_id: str) -> Response:
        if jobs.pop(job_id, None) is None:
            return not_found("transcription")
        return Response(status_code=204)

    @app.get(f"{BATCH_API}/models/base")
    async def list_base_models(request: Request, top: int = 100) -> Response:
        return JSONResponse({"values": [base_model(request)][:top]})

    @app.get(f"{BATCH_API}/models/base/{{model_id}}")
    async def get_base_model(model_id: str, request: Request) -> Response:
        if model_id != BASE_MODEL_ID:
            return not_found("model")
        return JSONResponse(base_model(request))

    @app.post(FAST_TRANSCRIPTION_PATH)
    async def transcribe(
        audio: Annotated[UploadFile, File()],
        definition: Annotated[str | None, Form()] = None,
        api_version: Annotated[str | None, Query(alias="api-version")] = None,
    ) -> Response:
        if not api_version:
            return service_error(400, "InvalidRequest", "api-version is required")
        try:
            options = json.loads(definition) if definition else {}
        except ValueError:
            return service_error(400, "InvalidRequest", "definition is not JSON")
        if not await audio.read(1):
            return service_error(400, "InvalidAudio", "The audio is empty")
        locales = options.get("locales") or ["en-GB"]
        diarization = bool((options.get("diarization") or {}).get("enabled"))
        return JSONResponse(fast_transcription(DICTATION, locale=locales[0], diarization=diarization))

    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Azure Speech stub for transcribe-api")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument(
        "--running-polls", type=int, default=1, help="status reads of a job that answer Running before it succeeds"
    )
    args = parser.parse_args(argv)
    uvicorn.run(create_app(running_polls=args.running_polls), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
