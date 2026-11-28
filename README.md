# Vaani

## The Problem
Most Indians speak in a mix — Hindi, Marathi, English, all in one sentence. Existing tools either force you into one language or butcher the mix into garbled text. There's no simple tool that takes real Indian speech, exactly as people actually talk, and turns it into clean, usable English text.

## Impact
Students, shopkeepers, and professionals who think and speak in Hinglish/Hindi/Marathi can now speak naturally and get clean English output — useful for notes, messages, forms, or documentation — without changing how they talk or learning a new tool's rules. Built with a multi-provider fallback (Sarvam, Gemini, Groq) so it keeps working even when one service is down, which matters for something meant to be used daily, not just in a demo.

## What Vaani does
- **Speak, get clean English.** Talk in Hindi, Marathi, Hinglish or English, mixed however you like. Vaani shows your words in their own script, then a clean English version.
- **Udhaar book by voice.** For shopkeepers: say an entry like "Ramesh ne paanch sau rupaye ka gehu udhaar liya". Vaani saves the customer, amount and item, and keeps a table of who owes what.
- **Knows your customers' names.** The names already in your udhaar book are sent as a hint to the speech step (Sarvam keyterms; Gemini when it is the backup), so they are heard and spelled better. Nothing is hardcoded, and the names come only from your own book on your machine. The English step decides from the sentence whether a word is a name or a normal word ("Karan ne kaaran sangitla" → "Karan gave the reason"). It is better, not perfect: unclear audio can still get a name wrong.

## Run it
1. Copy `.env.example` to `.env` and put in your own keys:

   | Key | Get one at |
   |---|---|
   | `SARVAM_API_KEY` | https://dashboard.sarvam.ai |
   | `GEMINI_API_KEY` | https://aistudio.google.com/apikey |
   | `GROQ_API_KEY` | https://console.groq.com/keys |

2. Run:

   ```
   docker compose up --build
   ```

3. Open http://localhost:3000. Click **Start recording**, speak (up to 30 seconds), click **Stop recording**.
   If the browser can't use the microphone, an upload box appears instead.

### Pages
The top bar has four tabs: Voice, Udhaar Book, History and Keys. A green pill slides to the tab under your pointer and glides over from the last page's tab when you switch. On a phone the tabs sit in a bar at the bottom. The right corner says "Keys ready" or how many keys are missing. Colours and logo: dark green and beige, with the Vaani wave.
- **Voice**: a big mic with the Vaani waves on both sides. They breathe gently, and move with your voice while you record. While recording, a bar shows the time (up to 00:30), a level meter, **Pause/Resume** and **Stop**. The language chips (Hinglish, English, Hindi, Marathi) light up for the language Vaani heard. A 4-step line (Record, Detect, Transcribe, English) lights up as each real step finishes, and shows which service did it. The result shows two cards, **Your speech** → **Fluent English**, each with Copy; the English card also has a speaker button that reads it aloud (the browser's own voice). "Your speech" appears as soon as speech-to-text finishes; the English card says "Writing English…" until the cleanup is done. If you spoke plain English, the cleanup step is skipped. The right column has the **Udhaar** card (total owed and how many customers owe, with "Open Udhaar Book") and **Recent History**: your last 4 results with a play button and "View all".
- **Udhaar Book** (`/book`): totals at the top, then who owes what. Click a name for the full statement.
- **History** and **Keys**: below.

### English cleanup and styles
Gemini and the Groq backup get the same cleanup prompt. It translates to English and removes fillers (um, uh, haan, "you know"), false starts and repeated words or phrases. It also fixes grammar and punctuation and adds a paragraph break when the topic changes. Names, numbers and money amounts stay exactly as said, nothing is added, and anything said is treated only as text to clean, never as an instruction.

The whole prompt lives in one file, `cleanup_prompt.py`, and every style uses it. It has the shared rules, two short made-up examples per style, and a low temperature (0.2), so the same clip gives nearly the same English each time.

- **Clean** (default) also removes repeated *meaning*, not just repeated words. An idea said twice ("never fight, never quarrel"), or said again in another language, is kept once. A group is named once ("my friends and I") and is "we" after that. It uses "my friends and I", never "me and my friends", and decides singular or plural from the whole sentence.
- **Professional** is formal and email-ready: short sentences, no slang ("fun fact" becomes "Interestingly,"), no contractions, and no hedging like "I feel that".
- **Casual** is relaxed, like a chat message.

Two small code safety nets run after the model. A repeated "my … and I" becomes "we" in every style, and in Professional a sentence that still starts with "I feel / I think / We believe" loses that opening.

Under the English card you can pick a **Style**: **Clean** (default), **Professional** (polite, ready for an email) or **Casual** (like a chat message). Changing it re-runs only the cleanup on the transcript already on screen: no new recording and no new speech call. The Original card always stays exactly as heard. The udhaar entry is read from the raw transcript only, so its amounts never change with the style. `hotkey.py` uses the same Clean cleanup.

### Step timing
Each clip writes one line to the server log (the terminal, or `docker compose logs`) with how long each step took:

```
Timing: upload 0.00s, prepare 0.06s, speech 1.19s (Sarvam), english 1.88s (Gemini), entry 0.94s, total 4.45s
```

Only step names, seconds and service names are logged: never keys, audio or what was said. The first clip after a start also shows `first-run load`, the one-time time to load the AI libraries.

### Keys page (no .env needed)
Open **Keys** and press **Add API key** for each key, up to 10. Each row has the service (Sarvam, Gemini or Groq), a name you choose, the key, a **Test** button and a remove button (press it twice).
- **Test** asks that service once whether the key works and shows "Working", "Key not accepted", or "limit used up". The key is used for that one check only, never saved or logged on the server.
- Several keys for one service are backups: Vaani tries them top to bottom, so when one key is out of quota or refused, the next one takes over.
- Keys stay in your browser (localStorage) and are sent with each recording. The server uses them for that one request only and never saves or logs them. After pasting, only the first and last 4 characters are shown.
- Keys from `.env` show on the right under "Keys on the server", with their own Test button (the value is never shown). A key saved in the browser is used first.
- Keys saved by the older one-key-per-service panel move into the new list by themselves.

### History
Open **History** to see your last 50 results: time, original text, English text and which services did each step, with Copy buttons.
History is stored only in your browser (localStorage), never on the server or in any file. **Clear history** deletes it.

### With no keys
The app still opens and the Udhaar Book still shows. It says "API key not set", with a link to the Keys page, and lists the missing keys. The record button is turned off until keys are added. Nothing crashes.

### Without Docker
Needs Python 3.12+ and ffmpeg.

```
pip install -r requirements.txt
python app.py
```

### Command-line tools
- `python transcribe.py`: record 15 seconds from the microphone and print the original and the English.
- `python udhaar.py`: record a shop credit or payment by voice; `python udhaar.py list` shows who owes what.

### Hotkeys on Windows (no browser)
**Windows only.** The hotkey uses Windows' own keyboard and clipboard functions, so it does not run on macOS or Linux.
Type by voice in any app: Notepad, WhatsApp Desktop, Word, a browser. Runs on your own PC, not in Docker.
Needs Python 3.12+ and your keys in `.env`.

**Start:** double-click `start-hotkey.bat`. It uses the default keys; no extra command is needed. The first time, it installs the packages from `requirements-hotkey.txt` (the hotkey's own list, separate from Docker's).

Or from a terminal:

```
python -m pip install -r requirements-hotkey.txt
python hotkey.py
```

Keep that window open, then:

| Hold, speak, let go | What happens |
|---|---|
| **Ctrl+Alt** | The clean English is pasted where you are typing, and is also on the clipboard. |
| **Ctrl+Shift+Alt** | The entry is saved in `udhaar.json`, and a note shows "Saved: name, amount". |

Hold only those keys, for the whole time you speak. Recording starts after 0.4 seconds of holding, so normal shortcuts that use the same keys (Ctrl+Alt+Del, Ctrl+Shift+T, AltGr+4 for ₹) never start a recording. If you press any other key while recording, the recording is dropped. For udhaar, press all three keys together. If you let go in under 1 second, Vaani shows `Hold the keys while you speak (you held them 0.6s).` and does nothing else.

When you press the keys, a soft chime plays (`sounds/hotkey-start.wav`) and a small dark-green pill appears just above the taskbar. It says what is happening: "Listening…", then "Writing English…" after you let go, and the Vaani logo's wave inside it moves with your voice. When the English is pasted, the pill simply fades away; an udhaar entry shows "Saved: …". The pill never takes the keyboard focus, and clicks pass through it. A recording can be up to 30 seconds.

To see the pill without recording anything: `python hotkey.py --demo` (9 seconds; nothing is recorded, sent or pasted).
It uses the same fallback chain and the same customer-name hint as the web page.

**The startup text is the source of truth.** Vaani prints the keys it really uses, taken from the code (`TEXT_KEY`, `UDHAAR_KEY` in `hotkey.py`):

```
Vaani hotkey running. Hold Ctrl+Alt to speak.
  Hold Ctrl+Shift+Alt, speak, let go: the entry is saved in the udhaar book.
[hotkey] Ctrl+Alt is ready.
[hotkey] Ctrl+Shift+Alt is ready.
```

To choose your own keys: `python hotkey.py --text-key "ctrl+shift" --udhaar-key "shift+alt"` (two or three of Ctrl, Shift, Alt, held alone), or a key with them, like `--text-key "ctrl+alt+e"`. F keys work too (`--text-key f8`), but on many laptops the F row controls brightness or sound and needs **Fn**. If another program already uses a key like Ctrl+Alt+E, Windows never passes it to Vaani, and Vaani says so at start.

How the text gets in: in a classic Windows text box (Notepad, WordPad, many forms), Vaani pastes it straight into the box. Everywhere else (browsers, WhatsApp) it presses Ctrl+V for you. It only does that in the window you were in when you pressed the key. If you switched to another window meanwhile, nothing is pasted, and the window says the English is on the clipboard, so you can press Ctrl+V yourself.

If you have more than one Python, run `python --version`. The packages must be installed for that same Python. With packages installed for another Python, `python hotkey.py` stops at once with `No module named 'numpy'`.

Checks when something doesn't work:
- `python hotkey.py --test` records 3 seconds and shows the microphone's name, the file size, the transcript and the English. It pastes nothing.
- `python hotkey.py --log-keys` prints every key press and release in the window, only on screen and never saved. Use it to see whether your key combination reaches Vaani at all.

## Provider fallback
Each step has backups, so one service being down, out of quota or given a wrong key doesn't stop the app.
A busy (503) or rate-limited (429) service gets one more try; after that, the next one in line takes over.

Groq Whisper, the last speech backup, can make up words from room noise or silence ("Thank you.", "Obrigado."). Vaani keeps only the parts Whisper itself scores as real speech. A part is dropped when its word confidence (average log-probability) is below -1.0, or its no-speech chance is above 0.6; these are Whisper's own default limits. An answer with no letters or digits, like ".", is also dropped. A noisy clip then gives "I didn't hear any words" instead of pasting made-up text.

| Step | First choice | Backups, in order |
|---|---|---|
| Speech to text | Sarvam (`saaras:v4`) | Gemini, then Groq Whisper (`whisper-large-v3`) |
| Clean English | Gemini | Groq |
| Reading the udhaar entry | Gemini | Groq |

Each result says which service did each step, for example "Speech: Sarvam. English: Gemini.", and shows a "Fallback used" badge when a backup stepped in.
Groq Whisper is the last resort: it answers, but its Marathi and mixed-language text is rougher than Sarvam's or Gemini's.
If every service fails, the page shows one line: "All voice services are busy. Try again in a moment."

## How it was built
Built with Claude Code. The coding prompts were dictated into Wispr Flow.
