# Demo walkthrough: the seven stories in screenshots

A backup for presenting without a laptop. Each screenshot is the business view (`/`) at the end of a story,
and each image is a separate file in [`screenshots/demo/`](screenshots/demo/), ready to open on a phone or put in slides.

All customers, accounts, card numbers and amounts are synthetic. This is a prototype: production-shaped, not production-ready.

**How to read every screen**

- **Top card:** the story step, with the business point in green.
- **Left, "What the customer sees":** the bank app, chat, call or email as the customer experiences it.
- **Right, "What the specialist sees" or "What the bank sees":** the specialist's desktop, or the decisions the bank's systems made.
- **Outcome tiles:** what changed for the customer and the bank.
- **Badge, top right:** *Live AI · Gemini + Memory Bank* means real Google calls; *Rehearsal mode · stand-in AI* means the offline stand-in.

Stories 1–6 were captured live on Gemini and Agent Platform Memory Bank. Story 7 was captured in rehearsal mode,
because Gemini was refusing calls on the project at capture time (403, billing eligibility). The memory logic it shows,
the queue during the outage and catch-up afterwards, is the same code on both backends.

![The business view before a story starts](screenshots/demo/00-overview.png)

---

## Customer journeys

### 1. Pay, ask, and get a fee waived (Maya · Private client · app → phone)

Maya's card payment is due. The app assistant offers to pay it, she confirms, asks which fees were charged, then asks
to waive a late fee. Waivers need a specialist, so the assistant saves the conversation and she taps *Call now*. The
fees specialist answers already knowing why she's calling and what she did in the app, with no security questions.
After the fee is waived, the outcome is logged to the CRM and shown in the app the next time she opens it.

**Why it matters:** one contact instead of three, zero repetition, closed loop back to the digital channel.

![Pay, ask, and get a fee waived](screenshots/demo/01-pay-ask-and-get-a-fee-waived.png)

### 2. Unrecognized charge, app to live chat (Daniel · Retail)

Daniel reports a charge he doesn't recognize. The assistant finds his July statement and lists the candidates. He asks
for a person, and the chat moves to the fraud and disputes team with everything gathered so far. The agent greets him
with the reason and suggested next steps.

**Why it matters:** right team first time, no security questions, no repeating the problem.

![Unrecognized charge, app to live chat](screenshots/demo/02-unrecognized-charge-app-to-live-chat.png)

### 3. Unrecognized charge, app to phone (Daniel · Retail)

Same problem, but Daniel would rather call. The call button carries a one-time link to his context, and a quick risk
check passes (known phone, fresh link, low-risk request). The screenshot shows the final step: someone tries to reuse
the same link and is **refused**. Each link works once and expires after 15 minutes.

**Why it matters:** context follows the customer across channels without opening a fraud path.

![Unrecognized charge, app to phone](screenshots/demo/03-unrecognized-charge-app-to-phone.png)

### 4. Fee waived, then the right offer (Arjun · Retail · app → live chat)

The assistant predicts why Arjun opened the app (a fee waiver) and waives the fee itself, within its authority.
Then it makes a next-best offer: he is pre-qualified for a travel rewards card. He's interested and the chat moves to
a sales specialist, who starts with the offer and already knows the fee was waived.

**Why it matters:** service turns into a well-timed sales conversation, with full context for the specialist.

![Fee waived, then the right offer](screenshots/demo/04-fee-waived-then-the-right-offer.png)

---

## Trust and safety

### 5. Calls from a new phone (Maya)

Maya calls from a number the bank doesn't know: nothing is shared and no memory is read. She gives her account
number and a one-time code goes to the phone **already on file**, never to the calling phone. Once verified, the new
number is linked (flagged as a new device for 30 days) and the call continues with her history. Later, a request to
change her phone number on a voice-only check is **refused**, because caller ID can be faked.

**Why it matters:** no data before verification, and a classic account-takeover route is closed.

![Calls from a new phone](screenshots/demo/05-calls-from-a-new-phone.png)

### 6. Information is always current (Maya)

Memory says Maya's hotel dispute is open. The cards system then resolves it and publishes an update event, which
replaces the old fact in memory. The next day she emails, and the reply reflects the resolution and the $412.80 credit,
not the old memory.

**Why it matters:** the system of record always wins; no channel gives an outdated answer.

![Information is always current](screenshots/demo/06-information-is-always-current.png)

### 7. Keeps working during an outage (Maya) · rehearsal mode

We simulate a full outage of the memory service. Maya tells the chat about a trip: she still gets an answer, and the
new fact is held in a queue. When the service comes back, held updates are delivered automatically. Later she calls,
and the trip she mentioned during the outage is remembered.

**Why it matters:** zero failed conversations, zero lost updates, automatic recovery.

![Keeps working during an outage](screenshots/demo/07-keeps-working-during-an-outage.png)
