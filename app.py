"""Vaani web page: upload a short voice clip, get clean text, and track shop credit (udhaar).

Reuses the existing pipeline in transcribe.py (Sarvam -> Gemini -> Groq) and udhaar.py.
Run locally:  python app.py   then open http://localhost:3000
"""
import json
import logging
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, Response, render_template, request, stream_with_context

FOLDER = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(FOLDER, ".env"))
KEY_NAMES = ["SARVAM_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"]
KEY_FIELDS = {"SARVAM_API_KEY": "sarvam", "GEMINI_API_KEY": "gemini", "GROQ_API_KEY": "groq"}
KEY_URLS = {"SARVAM_API_KEY": "https://dashboard.sarvam.ai",
            "GEMINI_API_KEY": "https://aistudio.google.com/apikey",
            "GROQ_API_KEY": "https://console.groq.com/keys"}
DATA_DIR = os.getenv("VAANI_DATA_DIR", os.path.join(FOLDER, "web_data"))
MAX_SECONDS = 30  # Sarvam's quick API takes clips under 30 seconds

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB upload limit

# One line per clip with how long each step took. Only step names, seconds and provider
# names are logged: never keys, audio or what was said.
timing_log = logging.getLogger("vaani.timing")
if not timing_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    timing_log.addHandler(_handler)
    timing_log.setLevel(logging.INFO)
    timing_log.propagate = False

# Romanized Hindi/Marathi words that a speech service may still label "English" (Hinglish).
# If one shows up, the English cleanup step still runs.
NOT_ENGLISH_WORDS = {
    "ne", "ka", "ki", "ke", "hai", "hain", "nahi", "nahin", "liya", "liye", "diya", "diye", "rupaye",
    "rupaya", "rupay", "sau", "hazaar", "hazar", "aur", "mein", "ko", "se", "tha", "thi", "aaj", "kal",
    "udhaar", "udhar", "paise", "bhi", "kya", "gaya", "gayi", "wala", "wali", "mera", "meri", "abhi",
    "aahe", "ahe", "ani", "dila", "dile", "ghetla", "ghetle", "tyani", "tine", "kiti", "baki", "baaki",
}


FILLERS = re.compile(r"\b(um+|uh+|ah+|er+|hmm+|haan|you know|i mean)\b")


def has_repeats(words):
    # A word or a phrase of up to 4 words said twice in a row: "I paid I paid", "the the".
    for size in (1, 2, 3, 4):
        for start in range(len(words) - 2 * size + 1):
            if words[start:start + size] == words[start + size:start + 2 * size]:
                return True
    return False


def is_plain_english(text, languages):
    # True only when the speech step heard English alone, in plain Latin letters, with no
    # Hinglish words, and with no fillers or repeats to remove. Then the cleanup step is skipped.
    if [language.lower() for language in languages] != ["english"]:
        return False
    if any(ord(char) > 127 and char.isalpha() for char in text):
        return False
    lowered = text.lower()
    words = re.findall(r"[a-z']+", lowered)
    return (bool(words) and not any(word in NOT_ENGLISH_WORDS for word in words)
            and not FILLERS.search(lowered) and not has_repeats(words))


def env_has(name):
    # A key counts as set if it is not empty and not the placeholder from .env.example.
    value = os.getenv(name, "").strip()
    return bool(value) and not value.lower().startswith("your-")


def missing_keys(sent=None):
    # Keys set neither in .env nor sent by the browser (Keys panel) with this request.
    sent = sent or {}
    return [name for name in KEY_NAMES if not env_has(name) and not sent.get(KEY_FIELDS[name])]


@app.context_processor
def server_key_flags():
    # Every page's header shows whether keys are ready. Only yes/no per service: never a key.
    return {"server_keys": {KEY_FIELDS[name]: env_has(name) for name in KEY_NAMES}}


MAX_KEYS = 10  # the Keys panel holds up to 10 keys in all


def good_key(value):
    return bool(value) and len(value) <= 300 and value.isprintable()


def sent_keys():
    # Keys the browser sent from its Keys panel, in order: several keys for one service are
    # backups for each other. Used for this request only: never saved, never logged,
    # never put back into the page.
    keys, count = {}, 0
    for provider in KEY_FIELDS.values():
        for value in request.form.getlist(f"{provider}_key"):
            value = value.strip()
            if good_key(value) and count < MAX_KEYS:
                keys.setdefault(provider, []).append(value)
                count += 1
    return keys


KEY_CHECK_MESSAGES = {
    "ok": "Working",
    "invalid": "Key not accepted. Check that you copied all of it.",
    "limit": "Key is valid, but its limit is used up for now.",
    "offline": "Couldn't reach {service}. Check the internet connection.",
    "error": "{service} gave an unexpected answer. Try again in a minute.",
}


def check_key(transcribe, provider, key):
    # One small call that needs a valid key: Gemini model info, the Groq model list, and
    # Sarvam's language check on one word. Returns ("ok" | "invalid" | ..., HTTP code or None).
    made = transcribe.make_client(provider, key)
    try:
        if provider == "gemini":
            made.models.get(model=transcribe.MODEL)
        elif provider == "groq":
            made.models.list()
        else:
            made.text.identify_language(input="namaste")
        return "ok", None
    except Exception as error:
        code = transcribe.status_of(error)
        text = type(error).__name__ + " " + str(getattr(error, "message", "") or "")
        if code in (401, 403) or (code == 400 and "API key" in str(error)):
            return "invalid", code
        if code == 429:
            return "limit", code
        if code is None and any(word in text for word in ("Connect", "Timeout", "Network")):
            return "offline", None
        return "error", code


_pipeline = None


def pipeline():
    # The pipeline is imported on first use; its API clients are only made when a key is used.
    global _pipeline
    if _pipeline is None:
        import transcribe
        import udhaar
        os.makedirs(DATA_DIR, exist_ok=True)
        udhaar.LEDGER_FILE = os.path.join(DATA_DIR, "udhaar.json")  # web ledger, separate from the CLI one
        _pipeline = (transcribe, udhaar)
    return _pipeline


def to_wav(audio):
    # Any audio the browser sends (wav, mp3, m4a, ogg, webm...) -> 16 kHz mono WAV, max 30 seconds.
    # audio: the raw bytes of the upload.
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "upload")
        target = os.path.join(folder, "clip.wav")
        with open(source, "wb") as file:
            file.write(audio)
        result = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", source, "-t", str(MAX_SECONDS),
             "-ac", "1", "-ar", "16000", "-f", "wav", target],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            return None
        with open(target, "rb") as file:
            return file.read()


def show_date(stamp):
    try:
        return datetime.strptime(stamp, "%Y-%m-%d %H:%M").strftime("%d %b %Y, %H:%M")
    except (TypeError, ValueError):
        return stamp or "—"


def statement(book):
    # Every entry with its bill, paid, credit and the customer's balance after it, grouped by customer.
    # Same rules as udhaar.balances(): credit adds, a payment subtracts, "paid everything" clears.
    # Entries saved before bills were recorded count their credit as the bill, with nothing paid.
    customers = {}
    for row in book:
        lines = customers.setdefault(row["name"], [])
        before = lines[-1]["balance"] if lines else 0.0
        if row["type"] == "credit":
            credit = row["amount"] or 0.0
            paid = row.get("paid_now") or 0.0
            bill = row["bill"] if row.get("bill") is not None else credit + paid
            balance = before + credit
        else:
            credit, bill = 0.0, None
            paid = row["amount"] if row["amount"] is not None else max(before, 0.0)
            balance = before - row["amount"] if row["amount"] is not None else 0.0
        lines.append({"date": show_date(row.get("time")), "type": row["type"], "goods": row.get("item"),
                      "bill": bill, "paid": paid, "credit": credit, "balance": balance,
                      "said": row.get("said")})
    return customers


def ledger_rows(udhaar):
    # One short row per customer for the home page: total bills, total paid, and what they owe now.
    rows = []
    for name, lines in statement(udhaar.load_ledger()).items():
        rows.append({"name": name, "entries": len(lines), "owes": lines[-1]["balance"],
                     "took": sum(line["bill"] or 0 for line in lines),
                     "paid": sum(line["paid"] for line in lines)})
    rows.sort(key=lambda row: -row["owes"])
    total = sum(max(row["owes"], 0) for row in rows)
    return rows, total


def no_progress(step, **info):
    pass


class Stopwatch:
    # Times named steps: with watch("speech"): ...  Results land in watch.seconds.
    def __init__(self):
        self.seconds = {}

    def __call__(self, name):
        watch = self

        class Lap:
            def __enter__(self):
                self.start = time.perf_counter()

            def __exit__(self, *exc):
                watch.seconds[name] = time.perf_counter() - self.start

        return Lap()


def process(audio, progress=no_progress, watch=None):
    # The whole pipeline for one clip. progress(step, **info) is called as each real step
    # finishes ("detect", "transcribe", "english"), so the page can show live progress.
    # watch (a Stopwatch) records how long each step took.
    watch = watch or Stopwatch()
    transcribe, udhaar = pipeline()
    with watch("prepare"):  # convert to 16 kHz WAV and check for silence
        wav_bytes = to_wav(audio)
        silent = wav_bytes is not None and transcribe.is_silent(wav_bytes)
    if wav_bytes is None:
        return {"error": "Couldn't read that file as audio. Try a WAV, MP3 or M4A voice clip.",
                "failed": "detect"}
    if silent:
        return {"error": "I didn't hear anything in that clip. Please try another one.", "failed": "detect"}
    progress("detect")

    names = udhaar.book_names()  # customer names from the local book, as a hint for speech
    with watch("speech"):
        original, languages, heard_by = transcribe.get_transcript(wav_bytes, names)
    if not original:
        return {"error": "I didn't hear any words in that clip. Please try another one.", "failed": "transcribe"}
    watch.speech_by = heard_by
    progress("transcribe", by=heard_by, languages=languages, original=original)

    if is_plain_english(original, languages):
        english, english_by, english_first = original, "Not needed (already English)", None
        watch.seconds["english"] = 0.0
    else:
        try:
            with watch("english"):
                english, english_by = transcribe.to_simple_english(original, names)
        except transcribe.PROVIDER_ERRORS:
            # Every English service is busy: keep the original text on screen.
            return {"error": transcribe.ALL_BUSY_MESSAGE, "failed": "english",
                    "original": original, "language_list": languages}
        english_first = "Gemini"
    watch.english_by = english_by
    progress("english", by=english_by, english=english)
    result = {
        "original": original,
        "english": english,
        "languages": ", ".join(languages),
        "language_list": languages,
        # Who did each step. Sarvam is first choice for speech, Gemini for English;
        # anything else means that step fell back to its backup.
        "steps": [
            {"step": "Speech", "by": heard_by, "first": "Sarvam"},
            {"step": "English", "by": english_by, "first": english_first or english_by},
        ],
    }
    result["fallbacks"] = [step for step in result["steps"] if step["by"] != step["first"]]
    result["id"] = uuid.uuid4().hex  # lets the browser keep each result in its history only once

    try:
        with watch("entry"):
            entry = udhaar.extract_entry(original)  # raw transcript only
    except transcribe.AllBusyError:
        # Keep the transcript on screen; only the udhaar reading is skipped.
        result["entry_note"] = "Couldn't read a shop entry right now, so nothing was saved."
        return result
    if entry.type is not None:  # it looks like a shop transaction
        problem = udhaar.entry_problem(entry)
        result["entry"] = entry.model_dump()
        if problem:
            result["entry_note"] = problem
        else:
            name = udhaar.save_entry(entry, original)
            result["entry"]["name"] = name
            result["entry_note"] = f"Saved for {name}."
            result["saved"] = True
    return result


@app.route("/", methods=["GET", "POST"])
def index():
    # missing: keys not in .env (and, on a POST, not sent by the browser either). On a GET the
    # page's script hides the notice if this browser has those keys saved in its Keys panel.
    started = time.perf_counter()
    sent = sent_keys() if request.method == "POST" else {}
    missing = missing_keys(sent)
    result = None
    if request.method == "POST" and not missing:
        upload = request.files.get("audio")
        if not upload or not upload.filename:
            result = {"error": "Please choose an audio file first."}
        else:
            result = run_safely(upload.read(), sent, upload_seconds=time.perf_counter() - started)
    return render_template("index.html", missing=missing, result=result, page="voice",
                           summary=book_summary())


def book_summary():
    # For the Udhaar card on the Voice page: customers who owe, and the total owed.
    # None while the libraries are still loading (just after a start), so the page never waits.
    if _pipeline is None:
        return None
    _, udhaar = _pipeline
    ledger, total = ledger_rows(udhaar)
    return {"owing": sum(1 for row in ledger if row["owes"] > 0), "customers": len(ledger), "total": total}


def log_timing(watch, upload_seconds, total, result):
    # e.g. "Timing: upload 0.05s, prepare 0.31s, speech 1.62s (Sarvam), english 1.80s (Gemini),
    #       entry 1.20s, total 4.98s"
    parts = [f"upload {upload_seconds:.2f}s"]
    if watch.seconds.get("load", 0) >= 0.05:
        parts.append(f"first-run load {watch.seconds['load']:.2f}s")
    for name in ("prepare", "speech", "english", "entry"):
        if name in watch.seconds:
            by = getattr(watch, f"{name}_by", None)
            if name == "english" and watch.seconds[name] == 0:
                parts.append("english skipped (already English)")
                continue
            parts.append(f"{name} {watch.seconds[name]:.2f}s" + (f" ({by})" if by else ""))
    parts.append(f"total {total:.2f}s")
    outcome = f" [failed: {result.get('failed') or 'error'}]" if result.get("error") else ""
    timing_log.info("Timing: %s%s", ", ".join(parts), outcome)


def run_safely(audio, sent, progress=no_progress, upload_seconds=0.0):
    # process(), but a web page must never crash on one bad request, and never shows raw errors.
    # Logs how long each step took, whatever the outcome.
    watch, started = Stopwatch(), time.perf_counter()
    with watch("load"):  # only slow on the first clip after start: loads the AI libraries
        transcribe, _ = pipeline()
    result = {"error": "unknown"}
    try:
        with transcribe.using_keys(sent):
            result = process(audio, progress, watch)
            return result
    except Exception as error:
        result = {"error": type(error).__name__}
        return handle_error(error, transcribe)
    finally:
        log_timing(watch, upload_seconds, upload_seconds + time.perf_counter() - started, result)


def handle_error(error, transcribe):
    if isinstance(error, transcribe.PROVIDER_ERRORS):
        app.logger.warning("All providers failed: %s", type(error).__name__)
        return {"error": transcribe.ALL_BUSY_MESSAGE}
    # Where it failed, but not the error text: library messages can quote part of a key.
    where = "".join(traceback.format_tb(error.__traceback__)[-3:])
    app.logger.error("Processing failed: %s\n%s", type(error).__name__, where)
    return {"error": "Something went wrong while processing that clip. Please try again."}


@app.route("/process", methods=["POST"])
def process_live():
    # Same work as posting the form, but streamed: one JSON line per finished pipeline step,
    # then a last line with the finished result, so the page shows real progress as it happens.
    started = time.perf_counter()
    sent = sent_keys()  # reading the form waits for the whole upload to arrive
    missing = missing_keys(sent)
    upload = request.files.get("audio")
    if missing or not upload or not upload.filename:
        message = ("API key not set. Add your keys in the Keys panel." if missing
                   else "Please choose an audio file first.")
        result = {"error": message, "failed": "detect"}
        return Response(json.dumps({"result": result, "html": render_template("_result.html", result=result)})
                        + "\n", mimetype="application/x-ndjson")
    audio = upload.read()
    upload_seconds = time.perf_counter() - started
    events = queue.Queue()

    def work():
        result = run_safely(audio, sent, lambda step, **info: events.put({"step": step, **info}),
                            upload_seconds)
        events.put({"result": result})

    threading.Thread(target=work, daemon=True).start()

    def stream():
        while True:
            event = events.get()
            if "result" in event:
                result = event["result"]
                summary = {key: result.get(key) for key in ("error", "failed")}
                yield json.dumps({"result": summary,
                                  "html": render_template("_result.html", result=result)}) + "\n"
                return
            if event.get("step") == "transcribe":
                # Show the Original text now; the English card waits for the cleanup step.
                early = {"original": event["original"], "language_list": event["languages"],
                         "pending_english": True}
                event["html"] = render_template("_result.html", result=early)
            yield json.dumps(event) + "\n"

    return Response(stream_with_context(stream()), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.route("/restyle", methods=["POST"])
def restyle():
    # Re-runs ONLY the English cleanup, in another style, on the transcript already on screen.
    # No audio, no speech call, and no udhaar entry: the book is never touched from here.
    transcribe, udhaar = pipeline()
    sent = sent_keys()
    style = request.form.get("style", "clean")
    original = request.form.get("text", "").strip()
    if style not in transcribe.STYLES or not original or len(original) > 5000:
        return {"error": "Nothing to rewrite."}, 400
    if [name for name in missing_keys(sent) if name != "SARVAM_API_KEY"]:
        return {"error": "API key not set. Add your keys in the Keys panel."}, 400
    started = time.perf_counter()
    try:
        with transcribe.using_keys(sent):
            english, by = transcribe.to_simple_english(original, udhaar.book_names(), style)
    except Exception as error:
        return {"error": handle_error(error, transcribe)["error"]}, 503
    timing_log.info("Timing: restyle %s %.2fs (%s)", style, time.perf_counter() - started, by)
    return {"english": english, "by": by, "style": style}


@app.errorhandler(413)
def too_big(error):
    # Over the 10 MB upload limit: a friendly message in the page, not the server's raw error page.
    result = {"error": "That file is too big (over 10 MB). Please use a shorter clip, under 30 seconds.",
              "failed": "detect"}
    if request.path == "/process":
        return Response(json.dumps({"result": result, "html": render_template("_result.html", result=result)})
                        + "\n", mimetype="application/x-ndjson")
    return render_template("index.html", missing=[], result=result, page="voice", summary=book_summary()), 413


@app.route("/book")
def book():
    # The udhaar book: one row per customer. Local data, so it shows with or without keys.
    _, udhaar = pipeline()
    ledger, total = ledger_rows(udhaar)
    return render_template("book.html", ledger=ledger, total=total, page="book")


@app.route("/history")
def history():
    # The page is empty here; its script fills it from this browser's own storage.
    return render_template("history.html", page="history")


@app.route("/hotkey")
def hotkey_guide():
    # Step-by-step guide for the Windows desktop hotkey (hotkey.py). A plain page, no keys needed.
    return render_template("hotkey.html", page="hotkey")


@app.route("/check-key", methods=["POST"])
def check_key_route():
    # The Keys panel's Test button. The key is used for this one call only: never saved or logged.
    # With no key sent, the server's own .env key for that service is tested.
    provider = request.form.get("provider", "")
    key = request.form.get("key", "").strip()
    if provider not in KEY_FIELDS.values() or (key and not good_key(key)):
        return {"state": "error", "message": "Pick a service and paste a key."}, 400
    env_name = next(name for name, field in KEY_FIELDS.items() if field == provider)
    if not key and not env_has(env_name):
        return {"state": "missing", "message": "No key to test. Paste one first."}
    transcribe, _ = pipeline()
    state, code = check_key(transcribe, provider, key or None)
    message = KEY_CHECK_MESSAGES[state].format(service=provider.title())
    if state == "error" and code:
        message += f" (code {code})"
    timing_log.info("Key check: %s %s", provider, state)  # never the key itself
    return {"state": state, "message": message}


@app.route("/keys")
def keys():
    # The Keys panel. Keys typed here stay in the browser (localStorage); the server only
    # says which keys .env already has (yes/no), never their values.
    return render_template("keys.html", page="keys", providers=[
        {"field": KEY_FIELDS[name], "env": name, "in_env": env_has(name),
         "label": KEY_FIELDS[name].title(), "url": KEY_URLS[name]} for name in KEY_NAMES])


@app.route("/customer/<path:name>")
def customer(name):
    # One customer's entries, oldest first, with the running balance after each one.
    _, udhaar = pipeline()
    lines = statement(udhaar.load_ledger()).get(name, [])
    if not lines:
        return render_template("customer.html", name=name, lines=[], page="book"), 404
    totals = {"bill": sum(line["bill"] or 0 for line in lines),
              "paid": sum(line["paid"] for line in lines),
              "owes": lines[-1]["balance"]}
    return render_template("customer.html", name=name, lines=lines, totals=totals, page="book")


# Load the AI libraries in the background as soon as the server starts, so neither the
# first page nor the first clip waits for them. Needs no keys.
threading.Thread(target=pipeline, daemon=True).start()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "3000")))
