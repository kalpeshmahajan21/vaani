"""Vaani web page: upload a short voice clip, get clean text, and track shop credit (udhaar).

Reuses the existing pipeline in transcribe.py (Sarvam -> Gemini -> Groq) and udhaar.py.
Run locally:  python app.py   then open http://localhost:3000
"""
import os
import subprocess
import tempfile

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


def ledger_rows(udhaar):
    # One row per customer: what they took, what they paid back, and what they owe now.
    book = udhaar.load_ledger()
    owed = udhaar.balances(book)
    rows = {name: {"name": name, "took": 0.0, "paid": 0.0, "owes": amount, "entries": 0, "last": ""}
            for name, amount in owed.items()}
    for line in book:
        row = rows[line["name"]]
        row["entries"] += 1
        row["last"] = line.get("item") or row["last"]
        if line["type"] == "credit":
            row["took"] += line["amount"] or 0
        else:
            row["paid"] += line["amount"] if line["amount"] is not None else max(row["took"] - row["paid"], 0)
    ordered = sorted(rows.values(), key=lambda row: -row["owes"])
    total = sum(max(row["owes"], 0) for row in ordered)
    return ordered, total


def process(upload):
    transcribe, udhaar = pipeline()
    wav_bytes = to_wav(upload)
    if wav_bytes is None:
        return {"error": "Couldn't read that file as audio. Try a WAV, MP3 or M4A voice clip."}
    if transcribe.is_silent(wav_bytes):
        return {"error": "I didn't hear anything in that clip. Please try another one."}

    original, languages, heard_by = transcribe.get_transcript(wav_bytes)
    if not original:
        return {"error": "I didn't hear any words in that clip. Please try another one."}
    english, english_by = transcribe.to_simple_english(original)
    result = {
        "original": original,
        "english": english,
        "languages": ", ".join(languages),
        "providers": f"transcript by {heard_by}, English by {english_by}",
    }

    entry = udhaar.extract_entry(original, english)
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
                message = transcribe.explain_failure(error)
                app.logger.exception("Processing failed")
                result = {"error": (message or "Something went wrong while processing that clip. "
                                    "Check that your API keys are valid, then try again.").strip()}
    ledger, total = ([], 0)
    if not missing:  # the credit book is always shown, after any recording or none
        _, udhaar = pipeline()
        ledger, total = ledger_rows(udhaar)
    return render_template("index.html", missing=missing, result=result,
                           ledger=ledger, total=total)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "3000")))
