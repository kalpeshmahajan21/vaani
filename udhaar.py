"""Udhaar book: speak a credit entry or a payment, keep a running balance per customer.

Run:  python udhaar.py        (record one entry)
      python udhaar.py list   (just show who owes how much)
"""
import json
import os
import sys
from datetime import datetime
from typing import Literal, Optional

from google.genai import errors, types
from pydantic import BaseModel, ValidationError

import transcribe as vaani  # reuse: record -> Sarvam/Gemini transcript -> clean English

LEDGER_FILE = os.path.join(vaani.FOLDER, "udhaar.json")
HONORIFICS = ("ji", "bhai", "bhau", "seth", "sheth", "tai", "kaka", "saheb", "sahab")


class Entry(BaseModel):
    name: Optional[str]      # customer name, in English letters
    amount: Optional[float]  # rupees; empty for "paid everything"
    item: Optional[str]      # what they took, if said
    type: Optional[Literal["credit", "paid"]]  # credit = took on udhaar, paid = paid back; empty = not an entry
    paid_all: Optional[bool] = None  # true only when they clearly cleared the whole account


ENTRY_PROMPT = (
    "You read one sentence from a small shopkeeper's udhaar (credit) book. "
    "Fill these fields:\n"
    "- name: the customer's name in English letters, or empty if none.\n"
    "- amount: the rupee amount as a number (paanch sau = 500, दोनशे = 200), or empty if none was said.\n"
    "- item: what was bought, in English, or empty.\n"
    "- type: 'credit' if the customer took something or money on udhaar (now owes more); "
    "'paid' if the customer paid money back or cleared the account; "
    "empty if the sentence is not a credit or payment entry at all.\n"
    "- paid_all: true only if the customer clearly paid back everything they owed "
    "(सगळे पैसे दिले, poora hisaab clear); otherwise false.\n"
    "If the customer bought something and paid part of the price on the spot, it is one 'credit' "
    "entry and amount is only the part still unpaid: the amount said to be left on udhaar, or else "
    "the price minus what was paid now (300 ka liya, 100 diye = 200). Never the full price.\n"
    "Do not guess missing values; leave them empty.\n\n"
)


def extract_entry(original, english):
    # Gemini first (JSON mode); if Gemini is busy, out of daily quota or silent, Groq once.
    text = f"Sentence: {english}\nAs spoken: {original}"
    reply = None
    try:
        reply = vaani.client.models.generate_content(
            model=vaani.MODEL,
            contents=ENTRY_PROMPT + text,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=Entry
            ),
        ).text
    except (errors.ServerError, errors.ClientError) as error:
        if isinstance(error, errors.ClientError) and error.code != 429:
            raise
        reason = "daily limit used up" if error.code == 429 else "busy"
        print(f"Gemini is {reason} ({error.code}). Reading the entry with Groq instead...")
    if not reply:
        reply = vaani.groq.chat.completions.create(
            model=vaani.GROQ_MODEL,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": ENTRY_PROMPT
                       + "Reply with only a JSON object with keys name, amount, item, type, "
                       "paid_all (use null for empty).\n\n" + text}],
        ).choices[0].message.content
    return parse_entry(reply)


def parse_entry(reply):
    # Accept small differences like "Credit", "PAID", "500" or "" before checking the fields.
    try:
        data = json.loads(reply or "{}")
    except json.JSONDecodeError:
        return Entry(name=None, amount=None, item=None, type=None)
    data = {key: data.get(key) or None for key in ("name", "amount", "item", "type", "paid_all")}
    if isinstance(data["paid_all"], str):
        data["paid_all"] = data["paid_all"].strip().lower() == "true"
    if isinstance(data["type"], str):
        data["type"] = data["type"].strip().lower()
        if data["type"] not in ("credit", "paid"):
            data["type"] = None
    if isinstance(data["amount"], str):
        data["amount"] = data["amount"].replace(",", "").replace("₹", "").replace("Rs", "").strip() or None
    try:
        entry = Entry(**data)
    except ValidationError:
        # Something (usually the amount) couldn't be read. Never guess with money:
        # keep the name and type but no amount and no "paid everything", so it isn't saved.
        entry = Entry(name=data["name"] if isinstance(data["name"], str) else None,
                      amount=None, item=None,
                      type=data["type"] if data["type"] in ("credit", "paid") else None)
    if entry.amount is not None and entry.amount <= 0:
        entry.amount = None
    return entry


def clean_name(name, ledger):
    # "Ramesh bhai", "Ramesh ji" and "ramesh" all become the "Ramesh" already in the book.
    # A name that only sounds like a known customer is NOT merged (Raju and Raja are two
    # people), but you get a warning so you can check.
    words = name.strip().title().split()
    while len(words) > 1 and words[-1].lower() in HONORIFICS:
        words.pop()
    name = " ".join(words)
    known_names = {row["name"] for row in ledger}
    for known in known_names:
        if known.lower() == name.lower():
            return known
    for known in known_names:
        if vaani.sound_skeleton(known) == vaani.sound_skeleton(name):
            print(f"Note: '{name}' sounds like '{known}', who is already in the book. "
                  "Saved as a separate customer; check if they are the same person.")
    return name


def load_ledger():
    if not os.path.exists(LEDGER_FILE):
        return []
    with open(LEDGER_FILE, encoding="utf-8") as file:
        return json.load(file)


def save_entry(entry, original):
    ledger = load_ledger()
    name = clean_name(entry.name, ledger)
    if entry.type == "paid" and name not in {row["name"] for row in ledger}:
        print(f"Note: {name} had no udhaar in the book yet. Saving the payment anyway.")
    ledger.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "name": name,
        "amount": entry.amount,
        "item": entry.item,
        "type": entry.type,
        "said": original,
    })
    with open(LEDGER_FILE, "w", encoding="utf-8") as file:
        json.dump(ledger, file, ensure_ascii=False, indent=2)
    return name


def balances(ledger):
    # credit adds to what the customer owes; paid subtracts, or clears it when no amount was said.
    owed = {}
    for row in ledger:
        name = row["name"]
        owed.setdefault(name, 0.0)
        if row["type"] == "credit":
            owed[name] += row["amount"] or 0
        elif row["amount"] is None:
            owed[name] = 0.0
        else:
            owed[name] -= row["amount"]
    return owed


def show_list():
    owed = balances(load_ledger())
    print("\n--- Udhaar list ---")
    if not owed:
        print("No entries yet.")
        return
    for name, amount in sorted(owed.items(), key=lambda pair: -pair[1]):
        if amount > 0:
            status = f"owes Rs {amount:,.0f}"
        elif amount < 0:
            status = f"paid Rs {-amount:,.0f} extra (advance)"
        else:
            status = "paid up"
        print(f"{name:<15} {status}")
    print(f"{'TOTAL OWED':<15} Rs {sum(max(a, 0) for a in owed.values()):,.0f}")


def record_entry():
    try:
        result = vaani.run_once()
        if result is None:
            return
        original, _, english, _ = result
        entry = extract_entry(original, english)
    except vaani.PROVIDER_ERRORS as error:
        message = vaani.explain_failure(error)
        if message is None:
            raise
        print(message)
        return
    print(f"\nEntry: {entry.model_dump()}")
    problem = entry_problem(entry)
    if problem:
        print(problem)
    else:
        name = save_entry(entry, original)
        print(f"Saved for {name} in {LEDGER_FILE}")
    show_list()


def entry_problem(entry):
    # Why this entry must not be saved, or None if it is fine. Never guess with money.
    if entry.type is None or not entry.name:
        return "This doesn't look like an udhaar entry (no customer or no credit/payment). Nothing saved."
    if entry.type == "credit" and entry.amount is None:
        return "I heard a credit entry but no amount. Nothing saved; please say it again with the amount."
    if entry.type == "paid" and entry.amount is None and not entry.paid_all:
        return ("I heard a payment but no amount, and not that everything was paid. "
                "Nothing saved; please say it again with the amount.")
    return None


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        show_list()
    else:
        record_entry()
