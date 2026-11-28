"""Vaani web page: upload a short voice clip, get clean text, and track shop credit (udhaar).

Reuses the existing pipeline in transcribe.py (Sarvam -> Gemini -> Groq) and udhaar.py.
Run locally:  python app.py   then open http://localhost:3000
"""
import os
import subprocess
import tempfile
from datetime import datetime

from dotenv import load_dotenv
from flask import Flask, render_template, request

FOLDER = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(FOLDER, ".env"))
KEY_NAMES = ["SARVAM_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY"]
DATA_DIR = os.getenv("VAANI_DATA_DIR", os.path.join(FOLDER, "web_data"))
MAX_SECONDS = 30  # Sarvam's quick API takes clips under 30 seconds

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024  # 10 MB upload limit


def missing_keys():
    # A key counts as missing if it is empty or still the placeholder from .env.example.
    missing = []
    for name in KEY_NAMES:
        value = os.getenv(name, "").strip()
        if not value or value.lower().startswith("your-"):
            missing.append(name)
    return missing


_pipeline = None


def pipeline():
    # Import the real pipeline only once all keys exist: the Gemini client refuses to start without one.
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
    missing = missing_keys()
    result = None
    if request.method == "POST" and not missing:
        upload = request.files.get("audio")
        if not upload or not upload.filename:
            result = {"error": "Please choose an audio file first."}
        else:
            try:
                result = process(upload)
            except Exception as error:  # a web page must never crash on one bad request
                transcribe, _ = pipeline()
                if isinstance(error, transcribe.PROVIDER_ERRORS):
                    # Never show raw provider errors; one friendly line instead.
                    app.logger.warning("All providers failed: %s", type(error).__name__)
                    result = {"error": transcribe.ALL_BUSY_MESSAGE}
                else:
                    app.logger.exception("Processing failed")
                    result = {"error": "Something went wrong while processing that clip. Please try again."}
    ledger, total = ([], 0)
    if not missing:  # the credit book is always shown, after any recording or none
        _, udhaar = pipeline()
        ledger, total = ledger_rows(udhaar)
    return render_template("index.html", missing=missing, result=result,
                           ledger=ledger, total=total)


@app.route("/customer/<path:name>")
def customer(name):
    # One customer's entries, oldest first, with the running balance after each one.
    missing = missing_keys()
    lines = []
    if not missing:
        _, udhaar = pipeline()
        lines = statement(udhaar.load_ledger()).get(name, [])
    if not lines:
        return render_template("customer.html", name=name, lines=[], missing=missing), 404
    totals = {"bill": sum(line["bill"] or 0 for line in lines),
              "paid": sum(line["paid"] for line in lines),
              "owes": lines[-1]["balance"]}
    return render_template("customer.html", name=name, lines=lines, totals=totals, missing=missing)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "3000")))
