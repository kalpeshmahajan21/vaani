# Vaani

## The Problem
Most Indians speak in a mix — Hindi, Marathi, English, all in one sentence. Existing tools either force you into one language or butcher the mix into garbled text. There's no simple tool that takes real Indian speech, exactly as people actually talk, and turns it into clean, usable English text.

## Impact
Students, shopkeepers, and professionals who think and speak in Hinglish/Hindi/Marathi can now speak naturally and get clean English output — useful for notes, messages, forms, or documentation — without changing how they talk or learning a new tool's rules. Built with a multi-provider fallback (Sarvam, Gemini, Groq) so it keeps working even when one service is down, which matters for something meant to be used daily, not just in a demo.

## Run it

### 1. Add your API keys
Copy `.env.example` to `.env` and replace the placeholders with your own keys:

| Key | Get one at |
|---|---|
| `SARVAM_API_KEY` | https://dashboard.sarvam.ai |
| `GEMINI_API_KEY` | https://aistudio.google.com/apikey |
| `GROQ_API_KEY` | https://console.groq.com/keys |

Without keys the page still opens and tells you which ones are missing.

### 2. Start the web page
With Docker:

```
docker compose up --build
```

Then open http://localhost:3000, click **Start recording**, speak (up to 30 seconds), and click **Stop recording**.
If the browser can't use the microphone, an upload box appears instead so you can send a voice clip.
You get the original words in their own script, clean English, and, for shop sentences like
"Ramesh ne paanch sau rupaye ka gehu udhaar liya", the credit entry and the updated credit book.

Without Docker (Python 3.12+ and ffmpeg installed):

```
pip install -r requirements.txt
python app.py
```

### Command-line tools
- `python transcribe.py`: record 15 seconds from the microphone and print the original and the English.
- `python udhaar.py`: record a shop credit or payment by voice; `python udhaar.py list` shows who owes what.
