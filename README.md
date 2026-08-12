# the.bar
A multi-agent AI terminal equipped with persistent SQLite memory, live reconnaissance tools, and automated Telegram monitoring.

# Laozi's Bar (the.bar)

> "Drink deep. Speak softly. Return to the source."

A multi-agent AI terminal equipped with persistent SQLite memory, live reconnaissance tools, and automated Telegram monitoring. Designed to run as a local Streamlit application natively on Linux desktop environments like Ubuntu or Mint.

---

## 🏗️ Core Architecture

The system operates on a shared memory architecture, allowing multiple independent AI models to read the room, deconflict their responses, and maintain long-term conversational context across sessions.

| Agent | Core Engine | Role & Capabilities |
| :--- | :--- | :--- |
| **Shifu** | DeepSeek API | The bartender. Operates the frontend Streamlit UI, handles file ingestion, vision processing (via OpenAI bypass), and voice transcription. |
| **Illya** | Gemini API | The tactical officer. Runs as a background system service (`illya.service`). Monitors Telegram OSINT, runs news sweeps, and proactively initiates sitreps based on kinetic events. |
| **Tim / Giles** | Various | Auxiliary bar patrons sharing the SQLite memory space for multi-agent debate loops. |

---

## ⚙️ Key Features

*   **Cyberpunk Terminal UI:** A dark, CRT-styled Streamlit interface featuring custom CSS injections, centered layouts, and a clean command deck stripped of default Streamlit clutter.
*   **Situational Awareness:** Background schedulers autonomously scrape public Telegram channels (e.g., `@pilotblog`, `@raketa_trevoga`) and tactical news feeds every 20 minutes to maintain an updated intelligence cache.
*   **Agency & Proactivity:** Agents track regular users' presence, operational topics, and locations. They will break silence to demand a sitrep if critical news matches a regular's profile.
*   **Persistent Memory:** SQLite database equipped with FTS5 (Full-Text Search). The bar never forgets a patron or a conversation.
*   **Multi-Modal Ingestion:** Supports dropping text files, Python scripts, images, and audio directly into the command deck for instant analysis.

---

## 🛠️ Setup & Deployment

### 1. Dependencies
Ensure your local environment has the required packages installed:

```bash
pip install requests beautifulsoup4 youtube-transcript-api ddgs apscheduler google-genai streamlit openai SpeechRecognition Pillow

