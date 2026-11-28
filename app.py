"""Vaani web page: upload a short voice clip, get clean text, and track shop credit (udhaar).

Reuses the existing pipeline in transcribe.py (Sarvam -> Gemini -> Groq) and udhaar.py.
Run locally:  python app.py   then open http://localhost:3000
"""
import os
import subprocess
import tempfile
import traceback
import uuid
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, render_template, request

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


def env_has(name):
    # A key counts as set if it is not empty and not the placeholder from .env.example.
    value = os.getenv(name, "").strip()
    return bool(value) and not value.lower().startswith("your-")


def missing_keys(sent=None):
    # Keys set neither in .env nor sent by the browser (Keys panel) with this request.
    sent = sent or {}
    return [name for name in KEY_NAMES if not env_has(name) and not sent.get(KEY_FIELDS[name])]


def sent_keys():
    # Keys the browser sent from its Keys panel. Used for this request only:
    # never saved, never logged, never put back into the page.
    keys = {}
    for name, provider in KEY_FIELDS.items():
        value = request.form.get(f"{provider}_key", "").strip()
        if value and len(value) <= 300 and value.isprintable():
            keys[provider] = value
    return keys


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


def to_wav(upload):
    # Any audio the browser sends (wav, mp3, m4a, ogg, webm...) -> 16 kHz mono WAV, max 30 seconds.
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "upload")
        target = os.path.join(folder, "clip.wav")
        upload.save(source)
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


def process(upload):
    transcribe, udhaar = pipeline()
    wav_bytes = to_wav(upload)
    if wav_bytes is None:
        return {"error": "Couldn't read that file as audio. Try a WAV, MP3 or M4A voice clip."}
    if transcribe.is_silent(wav_bytes):
        return {"error": "I didn't hear anything in that clip. Please try another one."}

    names = udhaar.book_names()  # customer names from the local book, as a hint for speech
    original, languages, heard_by = transcribe.get_transcript(wav_bytes, names)
    if not original:
        return {"error": "I didn't hear any words in that clip. Please try another one."}
    english, english_by = transcribe.to_simple_english(original, names)
    result = {
        "original": original,
        "english": english,
        "languages": ", ".join(languages),
        # Who did each step. Sarvam is first choice for speech, Gemini for English;
        # anything else means that step fell back to its backup.
        "steps": [
            {"step": "Speech", "by": heard_by, "first": "Sarvam"},
            {"step": "English", "by": english_by, "first": "Gemini"},
        ],
    }
    result["fallbacks"] = [step for step in result["steps"] if step["by"] != step["first"]]
    result["id"] = uuid.uuid4().hex  # lets the browser keep each result in its history only once

    try:
        entry = udhaar.extract_entry(original, english)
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
    sent = sent_keys() if request.method == "POST" else {}
    missing = missing_keys(sent)
    result = None
    if request.method == "POST" and not missing:
        upload = request.files.get("audio")
        if not upload or not upload.filename:
            result = {"error": "Please choose an audio file first."}
        else:
            transcribe, _ = pipeline()
            try:
                with transcribe.using_keys(sent):
                    result = process(upload)
            except Exception as error:  # a web page must never crash on one bad request
                if isinstance(error, transcribe.PROVIDER_ERRORS):
                    # Never show raw provider errors; one friendly line instead.
                    app.logger.warning("All providers failed: %s", type(error).__name__)
                    result = {"error": transcribe.ALL_BUSY_MESSAGE}
                else:
                    # Where it failed, but not the error text: library messages can quote part of a key.
                    where = "".join(traceback.format_tb(error.__traceback__)[-3:])
                    app.logger.error("Processing failed: %s\n%s", type(error).__name__, where)
                    result = {"error": "Something went wrong while processing that clip. Please try again."}
    _, udhaar = pipeline()  # the credit book is local, so it shows with or without keys
    ledger, total = ledger_rows(udhaar)
    return render_template("index.html", missing=missing, result=result,
                           ledger=ledger, total=total)


@app.route("/history")
def history():
    # The page is empty here; its script fills it from this browser's own storage.
    return render_template("history.html")


@app.route("/keys")
def keys():
    # The Keys panel. Keys typed here stay in the browser (localStorage); the server only
    # says which keys .env already has (yes/no), never their values.
    return render_template("keys.html", providers=[
        {"field": KEY_FIELDS[name], "env": name, "in_env": env_has(name),
         "label": KEY_FIELDS[name].title(), "url": KEY_URLS[name]} for name in KEY_NAMES])


@app.route("/customer/<path:name>")
def customer(name):
    # One customer's entries, oldest first, with the running balance after each one.
    _, udhaar = pipeline()
    lines = statement(udhaar.load_ledger()).get(name, [])
    if not lines:
        return render_template("customer.html", name=name, lines=[]), 404
    totals = {"bill": sum(line["bill"] or 0 for line in lines),
              "paid": sum(line["paid"] for line in lines),
              "owes": lines[-1]["balance"]}
    return render_template("customer.html", name=name, lines=lines, totals=totals)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "3000")))
