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
    amount: Optional[float]  # credit: the part left on udhaar; paid: money paid back; empty for "paid everything"
    item: Optional[str]      # everything they took, comma-separated, if said
    type: Optional[Literal["credit", "paid"]]  # credit = took on udhaar, paid = paid back; empty = not an entry
    paid_all: Optional[bool] = None  # true only when they clearly cleared the whole account
    bill: Optional[float] = None      # credit only: the total bill for what they took
    paid_now: Optional[float] = None  # credit only: what they paid on the spot


ENTRY_PROMPT = (
    "You read one sentence from a small shopkeeper's udhaar (credit) book. "
    "Fill these fields:\n"
    "- name: the customer's name written in English (Latin) letters, never in Devanagari "
    "(रमेश -> Ramesh, सुनीता -> Sunita), or empty if none.\n"
    "- type: 'credit' if the customer took something or money on udhaar (now owes more); "
    "'paid' if the customer paid money back or cleared the account; "
    "empty if the sentence is not a credit or payment entry at all.\n"
    "- item: everything that was bought, in English, separated by commas, or empty.\n"
    "- bill: for a 'credit' entry, the total bill / price of everything taken, as a number, "
    "or empty if no total was said.\n"
    "- paid_now: for a 'credit' entry, the money paid on the spot, as a number; 0 if they clearly "
    "paid nothing; empty if not said.\n"
    "- amount: for a 'credit' entry, only the part still unpaid (left on udhaar); "
    "for a 'paid' entry, the money paid back. Empty if none was said.\n"
    "- paid_all: true only if the customer clearly paid back everything they owed "
    "(सगळे पैसे दिले, poora hisaab clear); otherwise false.\n"
    "Numbers are rupees: paanch sau = 500, दोनशे = 200, barah sau sattar = 1270.\n"
    "Example: '1270 ka saaman liya, 600 diye' -> type credit, bill 1270, paid_now 600, amount 670.\n"
    "Do not guess missing values; leave them empty.\n\n"
)
MONEY_FIELDS = ("amount", "bill", "paid_now")


def extract_entry(original, english=None):
    # Gemini first (JSON mode), then Groq: the same fallback chain as the English step.
    # Callers pass only the raw transcript (english=None), so the amounts come from what was
    # actually said and never change with the English cleanup or its style.
    text = f"Sentence: {english}\nAs spoken: {original}" if english else f"As spoken: {original}"

    def by_gemini():
        return vaani.client.models.generate_content(
            model=vaani.MODEL,
            contents=ENTRY_PROMPT + text,
            config=types.GenerateContentConfig(
                response_mime_type="application/json", response_schema=Entry
            ),
        ).text

    def by_groq():
        return vaani.groq.chat.completions.create(
            model=vaani.GROQ_MODEL,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": ENTRY_PROMPT
                       + "Reply with only a JSON object with keys name, type, item, bill, paid_now, "
                       "amount, paid_all (use null for empty).\n\n" + text}],
        ).choices[0].message.content

    reply, _ = vaani.first_answer([("Gemini", by_gemini), ("Groq", by_groq)], "udhaar entry")
    return parse_entry(reply)


def parse_entry(reply):
    # Accept small differences like "Credit", "PAID", "500" or "" before checking the fields.
    try:
        data = json.loads(reply or "{}")
    except json.JSONDecodeError:
        return Entry(name=None, amount=None, item=None, type=None)
    data = {key: data.get(key) or None for key in ("name", "item", "type", "paid_all")} | {
        key: data.get(key) for key in MONEY_FIELDS}  # keep a real 0 (e.g. "paid nothing")
    if isinstance(data["paid_all"], str):
        data["paid_all"] = data["paid_all"].strip().lower() == "true"
    if isinstance(data["type"], str):
        data["type"] = data["type"].strip().lower()
        if data["type"] not in ("credit", "paid"):
            data["type"] = None
    for key in MONEY_FIELDS:
        if isinstance(data[key], str):
            data[key] = data[key].replace(",", "").replace("₹", "").replace("Rs", "").strip() or None
    try:
        entry = Entry(**data)
    except ValidationError:
        # Something (usually an amount) couldn't be read. Never guess with money:
        # keep the name and type but no amounts and no "paid everything", so it isn't saved.
        entry = Entry(name=data["name"] if isinstance(data["name"], str) else None,
                      amount=None, item=None,
                      type=data["type"] if data["type"] in ("credit", "paid") else None)
    return settle_amounts(entry)


def settle_amounts(entry):
    # Make bill, paid now and credit agree. Only plain subtraction, never a guess:
    # bill 1270, paid 600 -> credit 670. Anything that doesn't add up leaves the credit empty (not saved).
    if entry.type != "credit":
        entry.bill = entry.paid_now = None
        if entry.amount is not None and entry.amount <= 0:
            entry.amount = None
        return entry
    bill, paid, credit = entry.bill, entry.paid_now, entry.amount
    if bill is not None and paid is not None:
        credit = bill - paid
    elif bill is not None and credit is not None:
        paid = bill - credit
    elif bill is not None:
        paid, credit = 0.0, bill  # a bill with nothing said about paying: all of it on udhaar
    elif credit is not None:
        paid = paid or 0.0
        bill = credit + paid
    if any(value is not None and value < 0 for value in (bill, paid, credit)):
        bill = paid = credit = None
    entry.bill, entry.paid_now, entry.amount = bill, paid, credit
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


def book_names():
    # Customer names already in this shop's book, most recent first, as a hint for speech.
    # Read from the local udhaar.json only; an empty book gives an empty list.
    names = []
    for row in reversed(load_ledger()):
        if row.get("name") and row["name"] not in names:
            names.append(row["name"])
    return names[:vaani.MAX_NAMES]


def save_entry(entry, original):
    ledger = load_ledger()
    name = clean_name(entry.name, ledger)
    if entry.type == "paid" and name not in {row["name"] for row in ledger}:
        print(f"Note: {name} had no udhaar in the book yet. Saving the payment anyway.")
    ledger.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "name": name,
        "amount": entry.amount,      # credit: left on udhaar; paid: money paid back
        "bill": entry.bill,          # credit only: total bill
        "paid_now": entry.paid_now,  # credit only: paid on the spot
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
        result = vaani.run_once(book_names())
        if result is None:
            return
        original, _, english, _ = result
        entry = extract_entry(original)  # raw transcript only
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
    if entry.type == "credit" and entry.amount == 0:
        return "The whole bill was paid on the spot, so nothing is on udhaar. Nothing saved."
    if entry.type == "paid" and entry.amount is None and not entry.paid_all:
        return ("I heard a payment but no amount, and not that everything was paid. "
                "Nothing saved; please say it again with the amount.")
    return None


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "list":
        show_list()
    else:
        record_entry()
