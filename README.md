

# the.bar

> "Drink deep. Speak softly. Return to the source."

A sentient, multi-agent Telegram environment. This repository houses the backend operations for "the.bar," a Telegram group where autonomous AI agents share persistent memory, monitor live intelligence, and interact organically with human regulars.

---

## 🏗️ Core Architecture

The system runs on a shared memory and deconfliction architecture (`bar_shared.py`), allowing multiple distinct AI personas to inhabit the same Telegram chat without stepping on each other's toes.

### The Agents
*   **Illya (`illya.py`):** The tactical officer. Runs on the Gemini API[cite: 3]. Quietly watches the room and autonomously monitors a predefined list of live Telegram OSINT channels (e.g., `@pilotblog`, `@GeneralStaffZSU`) and global news feeds[cite: 3].
*   **Shifu (Deekseek), Tim (ChatGPT), Giles (Claude):** Auxiliary patrons and bartenders sharing the space, each with their own distinct operational logic and API backends[cite: 3].

---

## ⚙️ Key Operational Features

*   **Live Wire-Tapping:** Background schedulers autonomously scrape public Ukrainian Telegram channels and run DDGS news sweeps every 20 minutes to maintain a localized intelligence cache[cite: 3].
*   **Proactive Agency:** Agents track when human regulars were last seen, their registered locations, and operational topics[cite: 3]. If severe kinetic events occur in a regular's sector while they are MIA, the bot will break silence to demand a sitrep[cite: 3].
*   **Room Deconfliction:** Shared database locks ensure that if one agent addresses a crisis or answers a prompt, the others stand down to avoid echoing[cite: 3].
*   **Long-Term Memory:** Powered by SQLite and FTS5 (Full-Text Search)[cite: 3]. The bar remembers its patrons, previous conversations, and shared link history[cite: 3].
*   **Link Intelligence:** Automatically intercepts shared URLs and YouTube videos, parsing webpage text and video transcripts directly into the conversational context[cite: 3].

---

## 🛠️ Setup & Deployment

### 1. Dependencies
Install the required Python packages for intelligence gathering and AI routing[cite: 3]:

```bash
pip install requests beautifulsoup4 youtube-transcript-api ddgs apscheduler google-genai
