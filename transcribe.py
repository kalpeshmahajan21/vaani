import contextlib
import contextvars
import csv
import io
import json
import os
import re
import sys
import tempfile
import time
import wave
from datetime import datetime
from difflib import SequenceMatcher

import numpy as np
import openai
import sounddevice as sd
from dotenv import load_dotenv
from google import genai
from google.genai import errors, types
from openai import OpenAI
from pydantic import BaseModel

import cleanup_prompt
from sarvamai import SarvamAI

SECONDS = 15
SAMPLE_RATE = 16000
MODEL = "gemini-3.5-flash-lite"
SARVAM_MODEL = "saaras:v4"  # v4 is the only Sarvam model that accepts the names list
SARVAM_MODE = "codemix"  # English words in English letters, Hindi/Marathi in Devanagari
GROQ_MODEL = "openai/gpt-oss-120b"  # llama-3.3-70b-versatile is no longer offered on this Groq key
GROQ_WHISPER_MODEL = "whisper-large-v3"  # last-resort speech-to-text; the turbo model misheard Marathi
BUSY_CODES = {429, 503}  # "too many requests" / "busy": worth one more try before moving on
RETRY_WAIT_SECONDS = 2
ALL_BUSY_MESSAGE = "All voice services are busy. Try again in a moment."
LANGUAGE_NAMES = {
    "hi-IN": "Hindi", "mr-IN": "Marathi", "en-IN": "English", "te-IN": "Telugu",
    "ta-IN": "Tamil", "kn-IN": "Kannada", "ml-IN": "Malayalam", "gu-IN": "Gujarati",
    "bn-IN": "Bengali", "pa-IN": "Punjabi", "ur-IN": "Urdu",
}
NAMES_HINT = ""  # names/terms that may come up, e.g. "Name One, Name Two"; "" turns it off
TRIES = 1  # with_retry() adds the one retry on 503/429; more waits here would stack
WAIT_SECONDS = 5
ROUNDS = 5
SILENCE_PEAK = 300  # loudest sample below this (out of 32767) counts as silence; no API calls are made
FOLDER = os.path.dirname(os.path.abspath(__file__))  # files are always saved next to this script
RESULTS_FILE = os.path.join(FOLDER, "accuracy_results.csv")
TRANSCRIPTS_FILE = os.path.join(FOLDER, "transcripts.txt")
LAST_RECORDING = os.path.join(FOLDER, "last_recording.wav")  # overwritten on every run
MARKS = {"c": "correct", "p": "partly", "w": "wrong"}
NAME_CLOSENESS = 0.8  # how alike (0 to 1) a heard word must sound to a list name to be replaced
DEVANAGARI_SOUNDS = {
    "क": "k", "ख": "kh", "ग": "g", "घ": "gh", "ङ": "n", "च": "ch", "छ": "chh", "ज": "j",
    "झ": "jh", "ञ": "n", "ट": "t", "ठ": "th", "ड": "d", "ढ": "dh", "ण": "n", "त": "t",
    "थ": "th", "द": "d", "ध": "dh", "न": "n", "प": "p", "फ": "ph", "ब": "b", "भ": "bh",
    "म": "m", "य": "y", "र": "r", "ल": "l", "ळ": "l", "व": "v", "श": "sh", "ष": "sh",
    "स": "s", "ह": "h",
    # letters with a dot (nukta), when stored as one character
    "क़": "k", "ख़": "kh", "ग़": "g", "ज़": "z",  # क़ ख़ ग़ ज़
    "ड़": "d", "ढ़": "dh", "फ़": "f", "य़": "y",  # ड़ ढ़ फ़ य़
}
LIMIT_MESSAGE = ("\nGemini's free daily limit for this model is used up. "
                 "Try again tomorrow, or change MODEL at the top of this file.")


class AllBusyError(Exception):
    """Every provider for a step failed. The user only ever sees ALL_BUSY_MESSAGE."""


class Transcript(BaseModel):
    text: str
    languages: list[str]


sys.stdout.reconfigure(encoding="utf-8")
load_dotenv(os.path.join(FOLDER, ".env"))
def make_client(provider, key):
    # One API client. key=None means "use the key from .env".
    if provider == "gemini":
        options = types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1))
        return genai.Client(api_key=key, http_options=options) if key else genai.Client(http_options=options)
    if provider == "sarvam":
        return SarvamAI(api_subscription_key=key or os.getenv("SARVAM_API_KEY", "").strip())
    return OpenAI(api_key=key or os.getenv("GROQ_API_KEY", "").strip(),
                  base_url="https://api.groq.com/openai/v1")


# Keys a web visitor typed into the Keys panel, for the current request only. A ContextVar is
# separate for every request thread, so one visitor's keys are never used for another's.
# They live in memory for that one request: never written to a file, never logged.
_request_clients = contextvars.ContextVar("vaani_request_clients", default=None)
# Which of a provider's keys is in use right now (0 = the first). Set by first_answer().
_key_choice = contextvars.ContextVar("vaani_key_choice", default=None)


class CurrentClient:
    # Stands in for one provider's client: this request's own key if it sent one,
    # otherwise the .env key (that client is made on first use, so no key is needed to start).
    def __init__(self, provider):
        self._provider = provider
        self._default = None

    def __getattr__(self, attribute):
        own = (_request_clients.get() or {}).get(self._provider)
        if own:
            index = (_key_choice.get() or {}).get(self._provider, 0)
            return getattr(own[min(index, len(own) - 1)], attribute)
        if self._default is None:
            self._default = make_client(self._provider, None)
        return getattr(self._default, attribute)


client, sarvam, groq = CurrentClient("gemini"), CurrentClient("sarvam"), CurrentClient("groq")


def key_count(provider):
    # How many keys this request has for a provider (at least 1: the .env key).
    return len((_request_clients.get() or {}).get(provider) or []) or 1


@contextlib.contextmanager
def using_keys(keys):
    # keys: {"sarvam": "..." or ["key 1", "key 2"], ...}. Several keys for one provider are
    # backups, tried in order. Providers without a key fall back to .env.
    clients = {}
    for provider, value in keys.items():
        values = [value] if isinstance(value, str) else list(value or [])
        made = [make_client(provider, key) for key in values if key]
        if made:
            clients[provider] = made
    token = _request_clients.set(clients)
    try:
        yield
    finally:
        _request_clients.reset(token)


def status_of(error):
    # The HTTP status of a provider error (Gemini, Groq/OpenAI or Sarvam), or None.
    for attribute in ("code", "status_code"):
        value = getattr(error, attribute, None)
        if isinstance(value, int):
            return value
    return None


def with_retry(call):
    # One more try after a short wait if the provider is busy (503) or rate-limited (429).
    try:
        return call()
    except Exception as error:
        if status_of(error) not in BUSY_CODES:
            raise
        print(f"Busy ({status_of(error)}). Trying once more in {RETRY_WAIT_SECONDS} seconds...")
        time.sleep(RETRY_WAIT_SECONDS)
        return call()


def first_answer(steps, what):
    # Ask each provider in turn until one answers. steps: [(name, call), ...]; a call returns
    # its answer, or something empty for "answered, but heard/wrote nothing".
    # Returns (answer, provider name). If every provider failed, raises AllBusyError.
    # If they answered but found nothing, returns the last empty answer.
    # A provider with several keys (from the Keys panel) tries each key before the next provider.
    empty = None
    for name, call in steps:
        provider, keys = name.lower(), key_count(name.lower())
        for index in range(keys):
            token = _key_choice.set({**(_key_choice.get() or {}), provider: index})
            try:
                answer = with_retry(call)
            except Exception as error:
                code = status_of(error)
                which = f" with key {index + 1} of {keys}" if keys > 1 else ""
                more = "the next key" if index + 1 < keys else "the next one"
                print(f"{name} failed for {what}{which} ({type(error).__name__}{f' {code}' if code else ''}). "
                      f"Trying {more}...")
                continue
            finally:
                _key_choice.reset(token)
            if answer and (not isinstance(answer, tuple) or answer[0]):
                return answer, name
            print(f"{name} returned no {what}. Trying the next one...")
            empty = (answer, name)
            break  # it answered, so another key of the same provider would hear the same
    if empty is not None:
        return empty
    raise AllBusyError(ALL_BUSY_MESSAGE)


def ask_gemini(contents, config=None):
    for attempt in range(1, TRIES + 1):
        try:
            return client.models.generate_content(model=MODEL, contents=contents, config=config).text
        except errors.ServerError as error:
            if error.code != 503 or attempt == TRIES:
                raise
            print(f"Gemini is busy (try {attempt} of {TRIES}). Waiting {WAIT_SECONDS} seconds...")
            time.sleep(WAIT_SECONDS)


def record_wav():
    print(f"Recording for {SECONDS} seconds... speak now.")
    audio = sd.rec(SECONDS * SAMPLE_RATE, samplerate=SAMPLE_RATE, channels=1, dtype="int16")
    sd.wait()
    print("Done recording. Transcribing...")

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(audio.tobytes())
    return buffer.getvalue()


def transcribe(wav_bytes, hint=""):
    prompt = (
        "Transcribe this audio exactly. "
        "The speaker may mix Marathi, Hindi, English or other Indian languages, "
        "even inside one sentence. Write each word as it was spoken, in its own script: "
        "Marathi and Hindi words in Devanagari, English words in English letters, "
        "and any other language in its own native script. "
        "Do not translate, romanize or transliterate. "
        "Listen carefully to long and short vowels, because they change the word: "
        "for example कारण (long 'aa', means 'because') and करण (short 'a', a person's name). "
        "In 'text', put only the spoken words, or an empty string if nothing was said. "
        "In 'languages', list every language that was spoken, the main one first."
    )
    if hint:
        prompt += (
            f" These customer names may appear in the audio: {hint}. "
            "They are listed in English letters only for reference: keep writing Marathi and "
            "Hindi in Devanagari, names included. Some of these names are also normal words "
            "(for example दीपक is also 'lamp', आशा is also 'hope'): decide from the sentence "
            "whether the word is used as a person or as a normal word. "
            "Use one of these names only when the spoken word sounds the same as it, "
            "with the same syllables, and was just unclear or hard to hear. "
            "If the speaker said a different name or word that only sounds similar, "
            "such as one with a different ending or an extra or missing syllable, "
            "write what was actually said. Never change a word just to match this list."
        )
    reply = ask_gemini(
        [
            prompt,
            types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
        ],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=Transcript,
        ),
    )
    if not reply:  # Gemini sometimes sends back nothing at all
        return "", []
    result = json.loads(reply)
    return result["text"].strip(), result["languages"]


def is_silent(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes)) as wav:
        samples = np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
    return samples.size == 0 or int(np.abs(samples.astype(np.int32)).max()) < SILENCE_PEAK


def sound_skeleton(word):
    # Turn a word into its consonant sounds, the same for Devanagari and English letters:
    # "रमेश" and "Ramesh" both become "rmsh"; "रोहन" becomes "rhn", "Rohit" becomes "rht".
    skeleton = ""
    for char in word.lower():
        if char in DEVANAGARI_SOUNDS:
            skeleton += DEVANAGARI_SOUNDS[char]
        elif char.isascii() and char.isalpha() and char not in "aeiouy":
            skeleton += "v" if char == "w" else char
    return skeleton


MAX_NAMES = 50  # Sarvam takes up to 50 keyterms, each up to 64 characters


def hint_names(names=()):
    # The names to listen for: customer names passed in (from the udhaar book) plus any in
    # NAMES_HINT. Nothing is hardcoded; with an empty book and NAMES_HINT = "" this is [].
    found = []
    for name in list(names) + NAMES_HINT.split(","):
        name = " ".join(str(name).split())[:64]
        if name and name.lower() not in {seen.lower() for seen in found}:
            found.append(name)
    return found[:MAX_NAMES]


def check_names(plain, hinted, heard_is_right, hint=""):
    # Keep the hinted text, but where the hint put a list name and the plain
    # transcription heard a clearly different word, ask heard_is_right(heard, changed)
    # which one was really spoken. Either transcription can be the wrong one.
    # Each word of each name counts, so "Ram Kumar" gives "rm" and "kmr".
    names = {sound_skeleton(word) for word in (hint or NAMES_HINT).replace(",", " ").split()}
    names = {name for name in names if len(name) >= 2}  # too-short sounds would match almost any word
    plain_words, hinted_words = plain.split(), hinted.split()
    matcher = SequenceMatcher(None, [sound_skeleton(w) for w in plain_words],
                              [sound_skeleton(w) for w in hinted_words])
    result, undone = [], []
    for step, p1, p2, h1, h2 in matcher.get_opcodes():
        heard, changed = plain_words[p1:p2], hinted_words[h1:h2]
        changed_sounds = sound_skeleton("".join(changed))  # joined, so two-word names count too
        has_name = any(name in changed_sounds for name in names)
        if step == "replace" and has_name:
            closeness = SequenceMatcher(None, sound_skeleton("".join(heard)),
                                        sound_skeleton("".join(changed))).ratio()
            if closeness < NAME_CLOSENESS and heard_is_right(" ".join(heard), " ".join(changed)):
                result += heard
                undone.append(f"{' '.join(changed)} -> {' '.join(heard)}")
                continue
        result += changed
    return " ".join(result), undone


class WordChoice(BaseModel):
    spoken: str


def listen_again(wav_bytes, sentence):
    # Returns a function that plays the audio to Gemini once more and asks which of two
    # words was actually said. Used only when the two transcriptions disagree on a name.
    def heard_is_right(heard, changed):
        heard, changed = bare(heard), bare(changed)
        try:
            reply = ask_gemini(
                [
                    f"Here is a transcript of this audio: {sentence}\n"
                    f"Two transcriptions disagree about one word. It was either \"{heard}\" "
                    f"or \"{changed}\". Listen carefully to that part of the audio and decide "
                    "which one the speaker actually said, from the sound alone. "
                    "In 'spoken', reply with exactly one of the two, spelled as given.",
                    types.Part.from_bytes(data=wav_bytes, mime_type="audio/wav"),
                ],
                config=types.GenerateContentConfig(
                    response_mime_type="application/json", response_schema=WordChoice,
                ),
            )
            spoken = bare(json.loads(reply)["spoken"]) if reply else ""
        except errors.APIError as error:
            print(f"Names check: couldn't listen again ({error.code}), keeping what was heard.")
            return True
        print(f"Names check: listened again, '{heard}' or '{changed}'? Gemini says '{spoken}'")
        return spoken.lower() != changed.lower()  # if the answer is unclear, keep what was heard
    return heard_is_right


def bare(text):
    # The word without surrounding punctuation, so "Ramesh," and "Ramesh" count as the same.
    return text.strip().strip(".,!?;:'\"।()-").strip()


def transcribe_sarvam(wav_path, names=()):
    # Sarvam speech-to-text. Returns the raw transcript and the language it detected.
    keyterms = hint_names(names) or None
    if SARVAM_MODEL != "saaras:v4":
        keyterms = None  # Sarvam only accepts a names list on saaras:v4; Gemini gets it instead
    with open(wav_path, "rb") as audio:
        response = sarvam.speech_to_text.transcribe(
            file=audio, model=SARVAM_MODEL, mode=SARVAM_MODE, keyterms=keyterms
        )
    language = LANGUAGE_NAMES.get(response.language_code, response.language_code or "unknown")
    return (response.transcript or "").strip(), [language]


def transcribe_gemini(wav_bytes, names=()):
    # The earlier Gemini audio method, now the backup. Uses the names check when there are names.
    hint = ", ".join(hint_names(names))
    original, languages = transcribe(wav_bytes, hint)
    if hint and original:
        plain, _ = transcribe(wav_bytes)
        original, undone = check_names(plain, original, listen_again(wav_bytes, original), hint)
        for change in undone:
            print(f"Names check: kept what was heard, not the list name ({change})")
    return original, languages


# Whisper makes up words from room noise or silence ("Thank you.", "Obrigado."). Each piece of
# its answer has scores; these are Whisper's own default limits for "this is not real speech".
WHISPER_MIN_LOGPROB = -1.0   # below this, Whisper was only guessing the words
WHISPER_MAX_NO_SPEECH = 0.6  # above this, the piece was probably not speech at all


def segment_value(segment, key):
    value = segment.get(key) if isinstance(segment, dict) else getattr(segment, key, None)
    return value if isinstance(value, (int, float)) else None


def is_real_speech(segment):
    logprob = segment_value(segment, "avg_logprob")
    no_speech = segment_value(segment, "no_speech_prob")
    return not ((logprob is not None and logprob < WHISPER_MIN_LOGPROB)
                or (no_speech is not None and no_speech > WHISPER_MAX_NO_SPEECH))


def transcribe_groq(wav_bytes):
    # Groq Whisper: the last resort for speech. Rougher than Sarvam on mixed speech, but it answers.
    reply = groq.audio.transcriptions.create(file=("clip.wav", wav_bytes), model=GROQ_WHISPER_MODEL,
                                             response_format="verbose_json")
    language = (getattr(reply, "language", None) or "unknown").title()
    segments = getattr(reply, "segments", None) or (getattr(reply, "model_extra", None) or {}).get("segments")
    if not segments:
        return words_only(reply.text), [language]
    kept = [segment for segment in segments if is_real_speech(segment)]
    if len(kept) < len(segments):
        print(f"Whisper: left out {len(segments) - len(kept)} of {len(segments)} part(s) "
              "that sounded like noise, not speech.")
    text = " ".join(str((segment.get("text") if isinstance(segment, dict) else segment.text) or "").strip()
                    for segment in kept)
    return words_only(text), [language]


def words_only(text):
    # An answer with no letters or digits at all (".", "...", "♪") means nothing was said.
    text = (text or "").strip()
    return text if re.search(r"\w", text) else ""


def get_transcript(wav_bytes, names=()):
    # Speech chain: Sarvam, then Gemini audio, then Groq Whisper. Each gets one retry when busy.
    # names: customer names to listen for (from the local udhaar book), sent as a hint.
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as file:
        file.write(wav_bytes)
    try:
        (original, languages), heard_by = first_answer([
            ("Sarvam", lambda: transcribe_sarvam(file.name, names)),
            ("Gemini", lambda: transcribe_gemini(wav_bytes, names)),
            ("Groq", lambda: transcribe_groq(wav_bytes)),
        ], "transcript")
    finally:
        os.remove(file.name)
    return original, languages, heard_by


STYLES = cleanup_prompt.STYLES


def to_simple_english(text, names=(), style="clean"):
    # English chain: Gemini, then Groq, both with the same prompt. Each gets one retry when busy.
    prompt = english_prompt(text, hint_names(names), style)
    return first_answer([
        ("Gemini", lambda: cleanup_prompt.finish(tidy_reply(gemini_english(prompt)), style)),
        ("Groq", lambda: cleanup_prompt.finish(tidy_reply(groq_english(prompt)), style)),
    ], "English")


def tidy_reply(english):
    # Plain text only: drop markdown a model may add anyway (**bold**, # headings, "- " bullets)
    # and keep at most one blank line between paragraphs.
    english = re.sub(r"\*\*|__|^#+\s*|^\s*[-*•]\s+", "", english, flags=re.MULTILINE)
    english = re.sub(r"[ \t]+\n", "\n", english.strip())
    english = re.sub(r"\n\s*\n\s*", "\n\n", english)
    return english


def gemini_english(prompt):
    english = (client.models.generate_content(
        model=MODEL, contents=prompt,
        config=types.GenerateContentConfig(temperature=cleanup_prompt.TEMPERATURE),
    ).text or "").strip()
    if not english:  # an empty answer is treated like "busy", so Groq gets a turn
        raise errors.ServerError(503, {"error": {"code": 503, "message": "empty reply",
                                                  "status": "UNAVAILABLE"}})
    return english


def groq_english(prompt):
    reply = groq.chat.completions.create(
        model=GROQ_MODEL, messages=[{"role": "user", "content": prompt}],
        temperature=cleanup_prompt.TEMPERATURE,
    )
    return (reply.choices[0].message.content or "").strip()


def english_prompt(text, names=(), style="clean"):
    # The one shared cleanup prompt lives in cleanup_prompt.py: Gemini and Groq both get it.
    return cleanup_prompt.build(text, names, style)


def run_once(names=()):
    # Returns (original, languages, english, providers), or None if nothing was heard.
    wav_bytes = record_wav()
    with open(LAST_RECORDING, "wb") as file:  # kept so a bad result can be replayed and checked
        file.write(wav_bytes)
    if is_silent(wav_bytes):
        print("I didn't hear anything, please try again")
        return None
    original, languages, heard_by = get_transcript(wav_bytes, names)
    if not original:
        print("I didn't hear anything, please try again")
        return None
    english, english_by = to_simple_english(original, names)
    providers = f"transcript by {heard_by}, English by {english_by}"
    print(f"\nProviders: {providers}")
    print("\nLanguages:")
    print(", ".join(languages))
    print("\nOriginal:")
    print(original)
    print("\nSimple English:")
    print(english)
    return original, languages, english, providers


def ask_mark():
    while True:
        answer = input("\nMark it: c = correct, p = partly, w = wrong: ").strip().lower()
        if answer in MARKS:
            return MARKS[answer]
        print("Please type c, p or w.")


def save_results(rows):
    new_file = not os.path.exists(RESULTS_FILE)
    with open(RESULTS_FILE, "a", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        if new_file:
            writer.writerow(["time", "round", "original", "english", "mark"])
        writer.writerows(rows)


def save_transcript(original, languages, english, providers):
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    with open(TRANSCRIPTS_FILE, "a", encoding="utf-8") as file:
        file.write(f"--- {now} ---\n")
        file.write(f"Providers: {providers}\n")
        file.write(f"Languages: {', '.join(languages)}\n\n")
        file.write(f"Original:\n{original}\n\n")
        file.write(f"Simple English:\n{english}\n\n")
    print(f"\nSaved to {TRANSCRIPTS_FILE}")


def accuracy_test():
    started = datetime.now().strftime("%Y-%m-%d %H:%M")
    rows = []
    round_number = 1
    try:
        while round_number <= ROUNDS:
            input(f"\nRound {round_number} of {ROUNDS}. Press Enter, then read your sentence.")
            try:
                result = run_once()
            except PROVIDER_ERRORS as error:
                message = explain_failure(error)
                if message is None:
                    raise
                print(message)
                if message == LIMIT_MESSAGE:
                    break
                print("This round doesn't count; let's redo it.")
                continue
            if result is None:
                print("This round doesn't count; let's redo it.")
                continue
            original, _, english, _ = result
            rows.append([started, round_number, original, english, ask_mark()])
            round_number += 1
    except KeyboardInterrupt:
        print("\nStopped. Saving the rounds you finished.")

    if not rows:
        return
    save_results(rows)
    marks = [row[4] for row in rows]
    print(f"\nScore: {marks.count('correct')} of {len(rows)} correct "
          f"({marks.count('partly')} partly, {marks.count('wrong')} wrong).")
    print(f"Saved to {RESULTS_FILE}")


PROVIDER_ERRORS = (AllBusyError, errors.APIError, openai.APIError, sd.PortAudioError)


def explain_failure(error):
    # A plain-English message for the failures we expect, or None for real bugs.
    if isinstance(error, AllBusyError):
        return "\n" + ALL_BUSY_MESSAGE
    if isinstance(error, errors.ClientError) and error.code == 429:
        return LIMIT_MESSAGE
    if isinstance(error, errors.ServerError):
        return "\nGemini's server is busy right now and the backup couldn't help. Try again in a minute."
    if isinstance(error, openai.APIError):
        return (f"\nGemini was busy and the Groq backup failed too ({type(error).__name__}). "
                "Try again in a minute.")
    if isinstance(error, sd.PortAudioError):
        return f"\nCouldn't use the microphone ({error}). Check it is plugged in and allowed."
    return None


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        accuracy_test()
        return
    print("\n=== Vaani ===")
    print("Speak naturally in Hindi, Marathi or English. Mixing languages is fine.")
    print(f"You will have {SECONDS} seconds. Recording starts when you press Enter.")
    try:
        input("\nPress Enter when you're ready to speak...")
        result = run_once()
    except KeyboardInterrupt:
        print("\nCancelled.")
        return
    except PROVIDER_ERRORS as error:
        message = explain_failure(error)
        if message is None:
            raise
        print(message)
        return
    if result is not None:
        save_transcript(*result)


if __name__ == "__main__":
    main()
